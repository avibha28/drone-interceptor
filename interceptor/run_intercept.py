#!/usr/bin/env python3
"""End-to-end closed-loop drone interceptor runner (Gazebo Jetty + ArduPilot SITL).

Ties together:
  1. Moving red/orange target drone in Gazebo (target_spawner.py)
  2. Live onboard gimbal camera capture & HSV detection (camera_tracker.py)
  3. 3D guidance law: vision_pn | pn | pure_pursuit (guidance.py)
  4. ArduPilot SITL GUIDED velocity+yaw control over MAVLink
"""
import argparse
import csv
import math
import pathlib
import re
import sys
import threading
import time

import cv2
import numpy as np
from gz.msgs.clock_pb2 import Clock
from gz.msgs.pose_v_pb2 import Pose_V
from gz.transport import Node
from pymavlink import mavutil

# Allow running either as `python3 -m interceptor.run_intercept` or direct script
if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from interceptor.camera_tracker import (
    AdaptiveZoomController,
    CameraTracker,
    HSVDetector,
    ONNXDetector,
    YOLODetector,
    focal_length_for_zoom,
    set_gazebo_camera_zoom,
)
import interceptor.camera_tracker as cam_mod
from interceptor.guidance import (
    OpticalSeekerPN,
    body_cam_bearing_to_ned_los,
    clamp_vector,
    proportional_navigation,
    pure_pursuit,
    shortest_path_intercept,
)
from interceptor.kalman_tracker import TargetKalmanFilter
from interceptor.target_spawner import TargetDroneController, compute_target_state

GROUND_Z_OFFSET = 0.195  # iris_with_gimbal landing gear height in iris_runway.sdf
# Ignore pos (0-2), accel (6-8), yaw_rate (11); use vx,vy,vz (3-5) and yaw (10)
TYPE_MASK_VEL_YAW = 0b0000101111000111


def enu_to_ned(x_e: float, y_n: float, z_u: float) -> np.ndarray:
    return np.array([y_n, x_e, -(z_u - GROUND_Z_OFFSET)], dtype=float)


class GzPoseMonitor:
    """Subscribes to Gazebo dynamic_pose/info and /clock for sim-time evaluation."""

    def __init__(self, world: str, interceptor_name: str, target_name: str):
        self.interceptor_name = interceptor_name
        self.target_name = target_name
        self._lock = threading.Lock()
        self._poses: dict[str, tuple[np.ndarray, float]] = {}
        self._sim_time: float | None = None
        self._node = Node()
        self._topic = f"/world/{world}/dynamic_pose/info"
        self._clock_topic = f"/world/{world}/clock"
        if not self._node.subscribe(Pose_V, self._topic, self._on_poses):
            raise RuntimeError(f"Failed to subscribe to {self._topic}")
        if not self._node.subscribe(Clock, self._clock_topic, self._on_clock):
            raise RuntimeError(f"Failed to subscribe to {self._clock_topic}")

    def close(self) -> None:
        try:
            self._node.unsubscribe(self._topic)
            self._node.unsubscribe(self._clock_topic)
        except Exception:
            pass

    def _on_clock(self, msg: Clock) -> None:
        with self._lock:
            self._sim_time = float(msg.sim.sec) + float(msg.sim.nsec) * 1e-9

    def sim_time(self) -> float:
        with self._lock:
            return self._sim_time if self._sim_time is not None else time.monotonic()

    def _on_poses(self, msg: Pose_V) -> None:
        now = time.monotonic()
        with self._lock:
            for p in msg.pose:
                if p.name in (self.interceptor_name, self.target_name):
                    self._poses[p.name] = (
                        np.array([p.position.x, p.position.y, p.position.z], dtype=float),
                        now,
                    )

    def get_enu(self, name: str) -> np.ndarray | None:
        with self._lock:
            entry = self._poses.get(name)
            return None if entry is None else entry[0].copy()


class TargetMotionThread(threading.Thread):
    """Continuously animates the target drone in Gazebo using simulation time."""

    def __init__(
        self,
        ctrl: TargetDroneController,
        pose_mon: GzPoseMonitor,
        pattern: str,
        speed: float,
        start_enu: tuple[float, float, float],
        radius: float,
        weave_amp: float,
        weave_freq: float,
        alt_amp: float,
        rate_hz: float = 20.0,
    ):
        super().__init__(daemon=True)
        self.ctrl = ctrl
        self.pose_mon = pose_mon
        self.pattern = pattern
        self.speed = speed
        self.start_enu = start_enu
        self.radius = radius
        self.weave_amp = weave_amp
        self.weave_freq = weave_freq
        self.alt_amp = alt_amp
        self.dt = 1.0 / rate_hz
        self._stop_evt = threading.Event()
        self._lock = threading.Lock()
        self._state = compute_target_state(
            0.0, pattern, speed, start_enu, radius, weave_amp, weave_freq, alt_amp
        )

    def get_state_enu(self) -> tuple[np.ndarray, np.ndarray]:
        with self._lock:
            x, y, z, vx, vy, vz, _ = self._state
            return np.array([x, y, z], dtype=float), np.array([vx, vy, vz], dtype=float)

    def stop(self) -> None:
        self._stop_evt.set()

    def run(self) -> None:
        t0 = self.pose_mon.sim_time()
        while not self._stop_evt.is_set():
            t = max(self.pose_mon.sim_time() - t0, 0.0)
            st = compute_target_state(
                t,
                self.pattern,
                self.speed,
                self.start_enu,
                self.radius,
                self.weave_amp,
                self.weave_freq,
                self.alt_amp,
            )
            with self._lock:
                self._state = st
            self.ctrl.set_pose(st[0], st[1], st[2], st[6])
            self._stop_evt.wait(self.dt)


def set_mode(master, mode_name: str, timeout_s: float = 10.0) -> None:
    mode_id = master.mode_mapping().get(mode_name)
    if mode_id is None:
        raise RuntimeError(f"Unknown mode: {mode_name}")
    master.mav.set_mode_send(
        master.target_system,
        mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
        mode_id,
    )
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        hb = master.recv_match(type="HEARTBEAT", blocking=True, timeout=1.0)
        if (
            hb
            and hb.get_srcSystem() == master.target_system
            and hb.get_srcComponent() == master.target_component
            and mavutil.mode_string_v10(hb) == mode_name
        ):
            print(f"Mode changed to {mode_name}", flush=True)
            return
    raise TimeoutError(f"Timed out switching to mode {mode_name}")


def send_cmd_and_ack(master, command: int, params: list[float], timeout_s: float = 10.0) -> int:
    master.mav.command_long_send(
        master.target_system,
        master.target_component,
        command,
        0,
        *params,
    )
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        msg = master.recv_match(type=["COMMAND_ACK", "STATUSTEXT"], blocking=True, timeout=0.5)
        if msg is None:
            continue
        if msg.get_type() == "STATUSTEXT":
            print(f"[FC] {msg.text}", flush=True)
        elif msg.command == command:
            return msg.result
    raise TimeoutError(f"Timed out waiting for COMMAND_ACK for cmd {command}")


def send_velocity_yaw(master, vn: float, ve: float, vd: float, yaw_rad: float) -> None:
    master.mav.set_position_target_local_ned_send(
        0,
        master.target_system,
        master.target_component,
        mavutil.mavlink.MAV_FRAME_LOCAL_NED,
        TYPE_MASK_VEL_YAW,
        0.0, 0.0, 0.0,
        float(vn), float(ve), float(vd),
        0.0, 0.0, 0.0,
        float(yaw_rad), 0.0,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Closed-loop drone interceptor in Gazebo + ArduPilot SITL.")
    parser.add_argument("--connection", default="tcp:127.0.0.1:5762")
    parser.add_argument("--world", default="iris_runway")
    parser.add_argument("--interceptor-model", default="iris_with_gimbal")
    parser.add_argument("--target-model", default="target_drone")
    parser.add_argument(
        "--mode",
        choices=["lead_intercept", "vision_kf_lead", "vision_pn", "vision_kf_pn", "pn", "pure_pursuit"],
        default="lead_intercept",
    )
    parser.add_argument("--confirm-frames", type=int, default=2,
                        help="Consecutive camera detections required before locking onto a new track")
    parser.add_argument("--detector", choices=["hsv", "onnx", "yolo"], default="hsv")
    parser.add_argument("--detector-model", default=None, help="Path to ONNX or YOLO model weights")
    parser.add_argument("--simulate-occlusion", type=float, nargs=2, default=None, metavar=("START_S", "END_S"),
                        help="Drop camera detections during [START_S, END_S] to test Kalman coasting")
    parser.add_argument("--zoom", type=float, default=1.0,
                        help="Gazebo gimbal camera zoom factor (e.g., 2.0 narrows HFOV from 115deg to 57deg)")
    parser.add_argument("--adaptive-zoom", action="store_true",
                        help="Start zoomed in for long-range lock and zoom out automatically as target closes")
    parser.add_argument("--target-sdf", default=None,
                        help="Optional path to custom target drone SDF (e.g., models/target_drone_realistic/model.sdf)")
    parser.add_argument("--target-span", type=float, default=None,
                        help="Expected target physical width in meters for pinhole range estimation")
    parser.add_argument("--onnx-conf", type=float, default=0.25, help="Confidence threshold for ONNX/YOLO detector")
    parser.add_argument("--pattern", choices=["hover", "crossing", "receding", "weaving", "circle"], default="crossing")
    parser.add_argument("--target-speed", type=float, default=3.0, help="Target speed (m/s)")
    parser.add_argument("--target-start", type=float, nargs=3, default=[-15.0, 35.0, 8.0], metavar=("X", "Y", "Z"))
    parser.add_argument("--radius", type=float, default=18.0)
    parser.add_argument("--weave-amp", type=float, default=10.0)
    parser.add_argument("--weave-freq", type=float, default=0.08)
    parser.add_argument("--alt-amp", type=float, default=0.0)
    parser.add_argument("--takeoff-alt", type=float, default=8.0)
    parser.add_argument("--chase-speed", type=float, default=9.0, help="Max interceptor speed (m/s)")
    parser.add_argument("--nav-gain", type=float, default=4.0, help="PN navigation constant N")
    parser.add_argument("--intercept-radius", type=float, default=2.5, help="Distance threshold for intercept (m)")
    parser.add_argument("--timeout", type=float, default=60.0, help="Max pursuit duration (s)")
    parser.add_argument("--rate", type=float, default=10.0, help="Guidance loop rate (Hz)")
    parser.add_argument("--post-action", choices=["rtl", "land", "hold"], default="rtl")
    parser.add_argument("--log-dir", default=None, help="Directory for CSV log and annotated camera frames")
    parser.add_argument("--show", action="store_true", help="Show live OpenCV window during pursuit")
    args = parser.parse_args()

    ts_label = time.strftime("%Y%m%d_%H%M%S")
    log_dir = pathlib.Path(args.log_dir) if args.log_dir else (
        pathlib.Path(__file__).resolve().parent.parent / "logs" / f"intercept_{args.mode}_{args.pattern}_{ts_label}"
    )
    log_dir.mkdir(parents=True, exist_ok=True)
    csv_path = log_dir / "telemetry.csv"

    print(f"=== Drone Interceptor: mode={args.mode}, target={args.pattern} ({args.target_speed:.1f} m/s) ===", flush=True)
    print(f"Log directory: {log_dir}", flush=True)

    # 1. Start Gazebo pose monitor and camera tracker
    pose_mon = GzPoseMonitor(args.world, args.interceptor_model, args.target_model)
    target_sdf = pathlib.Path(args.target_sdf) if args.target_sdf else (
        pathlib.Path(__file__).resolve().parent.parent / "models" / "target_drone" / "model.sdf"
    )
    if args.target_span is not None:
        cam_mod.TARGET_SPAN_M = float(args.target_span)
    elif "realistic" in str(target_sdf):
        cam_mod.TARGET_SPAN_M = 0.95
    else:
        cam_mod.TARGET_SPAN_M = 1.45

    init_zoom = 2.8 if args.adaptive_zoom else args.zoom
    zoom_ctrl: AdaptiveZoomController | None = None
    fx = focal_length_for_zoom(init_zoom)
    if args.adaptive_zoom:
        zoom_ctrl = AdaptiveZoomController(max_zoom=init_zoom)
        print(f"Adaptive zoom enabled (start={init_zoom:.2f}x, fx={fx:.1f}, min=1.0x).", flush=True)
        zoom_ctrl.command_zoom(init_zoom)
        settle = min(max(abs(2.0 - 2.0 / init_zoom) / 0.425, 0.5), 4.5)
        time.sleep(settle)
        zoom_ctrl.step_hfov()
        fx = zoom_ctrl.current_fx
    elif abs(init_zoom - 1.0) > 1e-3:
        print(f"Setting Gazebo camera zoom to {init_zoom:.2f}x (fx=fy={fx:.1f}, HFOV={math.degrees(2.0/init_zoom):.1f} deg)...", flush=True)
        settle = min(max(abs(2.0 - 2.0 / init_zoom) / 0.425, 0.5), 4.5)
        set_gazebo_camera_zoom(init_zoom, settle_s=settle)
    if args.detector == "hsv":
        detector = HSVDetector(fx=fx, fy=fx)
    elif args.detector == "onnx":
        if not args.detector_model:
            print("ERROR: --detector onnx requires --detector-model path/to/model.onnx", file=sys.stderr)
            return 1
        detector = ONNXDetector(args.detector_model, fx=fx, fy=fx, conf_thresh=args.onnx_conf)
    else:
        detector = YOLODetector(args.detector_model or "yolo11n.pt", fx=fx, fy=fx, conf_thresh=args.onnx_conf)
    cam = CameraTracker(fx=fx, fy=fx, detector=detector)
    if not cam.wait_for_frame(5.0):
        print("ERROR: No frames received from Gazebo gimbal camera.", file=sys.stderr)
        return 1
    print(f"Gazebo camera stream active (detector={args.detector}, zoom={init_zoom:.2f}x, adaptive={args.adaptive_zoom}).", flush=True)

    # 2. Spawn target drone (stationary until takeoff completes so geometry stays clean)
    target_ctrl = TargetDroneController(world=args.world, name=args.target_model, sdf_path=target_sdf)
    x0, y0, z0, _, _, _, yaw0 = compute_target_state(
        0.0, args.pattern, args.target_speed, tuple(args.target_start),
        args.radius, args.weave_amp, args.weave_freq, args.alt_amp,
    )
    if not target_ctrl.spawn(x0, y0, z0, yaw0):
        print("ERROR: Failed to spawn target drone in Gazebo.", file=sys.stderr)
        return 1
    print(f"Spawned '{args.target_model}' at ENU ({x0:.1f}, {y0:.1f}, {z0:.1f}).", flush=True)

    target_thread: TargetMotionThread | None = None
    master = None
    try:
        # 3. Connect MAVLink
        print(f"Connecting to {args.connection}...", flush=True)
        master = mavutil.mavlink_connection(args.connection)
        hb = None
        t_hb = time.monotonic()
        while time.monotonic() - t_hb < 15.0:
            msg = master.recv_match(type="HEARTBEAT", blocking=True, timeout=1.0)
            if msg and msg.get_srcComponent() == mavutil.mavlink.MAV_COMP_ID_AUTOPILOT1:
                hb = msg
                break
        if hb is None:
            print("ERROR: No autopilot MAVLink heartbeat (comp=1).", file=sys.stderr)
            return 1
        master.target_system = hb.get_srcSystem()
        master.target_component = hb.get_srcComponent()
        is_armed = bool(hb.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
        print(f"Connected (sys={master.target_system}, comp={master.target_component}, armed={is_armed})", flush=True)

        master.mav.request_data_stream_send(
            master.target_system,
            master.target_component,
            mavutil.mavlink.MAV_DATA_STREAM_ALL,
            10,
            1,
        )

        # 4. Arm & take off in GUIDED (or reuse current hover if already airborne)
        set_mode(master, "GUIDED")
        cur_pos = master.recv_match(type="GLOBAL_POSITION_INT", blocking=True, timeout=2.0)
        cur_alt = (cur_pos.relative_alt / 1000.0) if cur_pos else 0.0
        roll = pitch = yaw = 0.0
        vel_ned = np.zeros(3, dtype=float)

        if is_armed and cur_alt >= args.takeoff_alt * 0.75:
            print(f"Already armed and airborne at {cur_alt:.2f} m; skipping takeoff.", flush=True)
        else:
            if not is_armed:
                print("Arming...", flush=True)
                res = send_cmd_and_ack(
                    master, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, [1, 0, 0, 0, 0, 0, 0]
                )
                if res != mavutil.mavlink.MAV_RESULT_ACCEPTED:
                    print(f"ERROR: Arm rejected (result={res})", file=sys.stderr)
                    return 1
                master.motors_armed_wait()
                print("Armed!", flush=True)

            print(f"Taking off to {args.takeoff_alt:.1f} m...", flush=True)
            res = send_cmd_and_ack(
                master, mavutil.mavlink.MAV_CMD_NAV_TAKEOFF, [0, 0, 0, 0, 0, 0, args.takeoff_alt]
            )
            if res != mavutil.mavlink.MAV_RESULT_ACCEPTED:
                print(f"ERROR: Takeoff rejected (result={res})", file=sys.stderr)
                return 1

            t_climb = time.monotonic()
            while time.monotonic() - t_climb < 60.0:
                msg = master.recv_match(
                    type=["GLOBAL_POSITION_INT", "ATTITUDE", "LOCAL_POSITION_NED"],
                    blocking=True,
                    timeout=1.0,
                )
                if msg is None:
                    continue
                mt = msg.get_type()
                if mt == "ATTITUDE":
                    roll, pitch, yaw = msg.roll, msg.pitch, msg.yaw
                elif mt == "GLOBAL_POSITION_INT":
                    ralt = msg.relative_alt / 1000.0
                    if ralt >= args.takeoff_alt * 0.88:
                        print(f"Reached takeoff alt: {ralt:.2f} m", flush=True)
                        break

        # Point nose & camera toward initial target position before starting motion
        i_enu = pose_mon.get_enu(args.interceptor_model)
        if i_enu is None:
            i_enu = np.array([0.0, 0.0, args.takeoff_alt + GROUND_Z_OFFSET])
        t_enu0 = np.array([x0, y0, z0])
        init_yaw = math.atan2(t_enu0[0] - i_enu[0], t_enu0[1] - i_enu[1])  # NED: atan2(E, N)
        print(f"Pointing toward target (yaw={math.degrees(init_yaw):+.1f} deg)...", flush=True)
        t_yaw = time.monotonic()
        while time.monotonic() - t_yaw < 25.0:
            send_velocity_yaw(master, 0.0, 0.0, 0.0, init_yaw)
            t_wait = time.monotonic()
            while time.monotonic() - t_wait < 0.15:
                m = master.recv_match(type="ATTITUDE", blocking=False)
                if m:
                    roll, pitch, yaw = m.roll, m.pitch, m.yaw
            yaw_err = math.atan2(math.sin(init_yaw - yaw), math.cos(init_yaw - yaw))
            if abs(yaw_err) < math.radians(6.0):
                print(f"Yaw aligned (err={math.degrees(yaw_err):+.1f} deg).", flush=True)
                break

        # 5. Start moving the target drone and launch closed-loop interception!
        target_thread = TargetMotionThread(
            target_ctrl,
            pose_mon,
            args.pattern,
            args.target_speed,
            tuple(args.target_start),
            args.radius,
            args.weave_amp,
            args.weave_freq,
            args.alt_amp,
        )
        target_thread.start()
        print("Target motion started (sim-clock synced) — ENGAGING INTERCEPT!", flush=True)

        seeker_pn = OpticalSeekerPN(nav_gain=args.nav_gain)
        kf = TargetKalmanFilter(process_accel_std=3.0, meas_pos_std=2.0, range_std_ratio=0.22)
        confirm_streak = 0
        last_los_ned: np.ndarray | None = None
        last_seen_t = -1e9
        min_dist = float("inf")
        intercepted = False
        saved_initial = False
        saved_mid = False
        saved_final = False
        last_log = 0.0
        dt = 1.0 / args.rate
        t_start_sim = pose_mon.sim_time()

        with csv_path.open("w", newline="") as fcsv:
            writer = csv.writer(fcsv)
            writer.writerow([
                "t_s", "dist_m", "cam_found", "cam_az_deg", "cam_el_deg", "los_rate_rad_s",
                "int_n", "int_e", "int_d", "tgt_n", "tgt_e", "tgt_d",
                "cmd_vn", "cmd_ve", "cmd_vd", "cmd_yaw_deg", "kf_est_n", "kf_est_e", "kf_est_d",
            ])

            while True:
                loop_t0 = time.monotonic()
                sim_now = pose_mon.sim_time()
                t = max(sim_now - t_start_sim, 0.0)
                if t > args.timeout:
                    print(f"Pursuit timeout reached ({args.timeout:.0f}s sim). min_dist={min_dist:.2f} m", flush=True)
                    break

                # Drain latest MAVLink attitude & velocity
                while True:
                    m = master.recv_match(
                        type=["ATTITUDE", "LOCAL_POSITION_NED"],
                        blocking=False,
                    )
                    if m is None:
                        break
                    mt = m.get_type()
                    if mt == "ATTITUDE":
                        roll, pitch, yaw = m.roll, m.pitch, m.yaw
                    elif mt == "LOCAL_POSITION_NED":
                        vel_ned = np.array([m.vx, m.vy, m.vz], dtype=float)

                # Ground-truth poses (always used for distance metric / intercept check)
                i_enu = pose_mon.get_enu(args.interceptor_model)
                t_enu, t_vel_enu = target_thread.get_state_enu()
                if i_enu is None:
                    time.sleep(0.05)
                    continue
                i_ned = enu_to_ned(i_enu[0], i_enu[1], i_enu[2])
                t_ned = enu_to_ned(t_enu[0], t_enu[1], t_enu[2])
                t_vel_ned = np.array([t_vel_enu[1], t_vel_enu[0], -t_vel_enu[2]], dtype=float)
                dist = float(np.linalg.norm(t_ned - i_ned))
                min_dist = min(min_dist, dist)

                # Onboard camera detection
                frame, det, _ = cam.get_latest()
                if zoom_ctrl is not None:
                    zoom_ctrl.step_hfov(loop_t0)
                    cam.set_focal_length(zoom_ctrl.current_fx)
                occluded = (
                    args.simulate_occlusion is not None
                    and args.simulate_occlusion[0] <= t <= args.simulate_occlusion[1]
                )
                det_found = det.found and not occluded
                if zoom_ctrl is not None:
                    desired_z = zoom_ctrl.choose_target_zoom(
                        det_found, det.est_range_m, abs(math.degrees(det.az_rad))
                    )
                    zoom_ctrl.command_zoom(desired_z)
                los_rate = 0.0
                cmd_yaw = yaw
                kf_pos = np.full(3, float("nan"))

                if args.mode == "pure_pursuit":
                    v_cmd, _ = pure_pursuit(i_ned, t_ned, args.chase_speed)
                    r = t_ned - i_ned
                    cmd_yaw = math.atan2(r[1], r[0])
                elif args.mode == "lead_intercept":
                    v_cmd, _, t_go, p_int = shortest_path_intercept(
                        i_ned, t_ned, t_vel_ned, args.chase_speed
                    )
                    if np.linalg.norm(v_cmd[:2]) > 0.2:
                        cmd_yaw = math.atan2(v_cmd[1], v_cmd[0])
                    else:
                        r = t_ned - i_ned
                        cmd_yaw = math.atan2(r[1], r[0])
                    # Record residual LOS rate for comparison charts
                    r_now = t_ned - i_ned
                    d2 = float(np.dot(r_now, r_now))
                    if d2 > 1e-3:
                        los_rate = float(np.linalg.norm(np.cross(r_now, t_vel_ned - vel_ned)) / d2)
                elif args.mode == "pn":
                    v_cmd, _, los_rate = proportional_navigation(
                        i_ned, vel_ned, t_ned, t_vel_ned,
                        chase_speed=args.chase_speed, nav_gain=args.nav_gain, dt=dt,
                    )
                    r = t_ned - i_ned
                    cmd_yaw = math.atan2(r[1], r[0])
                elif args.mode in ("vision_kf_pn", "vision_kf_lead"):
                    if det_found:
                        confirm_streak += 1
                    else:
                        confirm_streak = 0

                    # Require consecutive detections before initializing a brand-new KF track
                    accept_meas = det_found and (kf.initialized or confirm_streak >= args.confirm_frames)
                    if accept_meas:
                        los_ned = body_cam_bearing_to_ned_los(det.az_rad, det.el_rad, roll, pitch, yaw)
                        kf_pos, kf_vel = kf.update_from_bearing_range(i_ned, los_ned, det.est_range_m, sim_now)
                        last_los_ned = los_ned
                        last_seen_t = sim_now
                    elif kf.initialized and kf.time_since_measurement(sim_now) <= 4.0:
                        kf_pos, kf_vel = kf.predict(sim_now)
                    else:
                        kf_vel = np.zeros(3, dtype=float)

                    if kf.initialized and kf.time_since_measurement(sim_now) <= 4.0:
                        if args.mode == "vision_kf_lead":
                            v_cmd, _, _, _ = shortest_path_intercept(
                                i_ned, kf_pos, kf_vel, args.chase_speed
                            )
                            r_est = kf_pos - i_ned
                            d2 = float(np.dot(r_est, r_est))
                            if d2 > 1e-3:
                                los_rate = float(np.linalg.norm(np.cross(r_est, kf_vel - vel_ned)) / d2)
                            # Keep camera aimed toward estimated target position (not only lead heading)
                            cmd_yaw = math.atan2(r_est[1], r_est[0])
                        else:
                            v_cmd, _, los_rate = proportional_navigation(
                                i_ned, vel_ned, kf_pos, kf_vel,
                                chase_speed=args.chase_speed, nav_gain=args.nav_gain, dt=dt,
                            )
                            r_est = kf_pos - i_ned
                            cmd_yaw = math.atan2(r_est[1], r_est[0])
                    else:
                        v_cmd = np.zeros(3, dtype=float)
                        cmd_yaw = yaw + 0.45
                else:
                    # vision_pn: uses ONLY camera pixel bearings + drone attitude!
                    if det_found:
                        los_ned = body_cam_bearing_to_ned_los(det.az_rad, det.el_rad, roll, pitch, yaw)
                        v_cmd, los_rate = seeker_pn.update(los_ned, vel_ned, args.chase_speed, sim_now)
                        cmd_yaw = math.atan2(los_ned[1], los_ned[0])
                        last_los_ned = los_ned
                        last_seen_t = sim_now
                    elif last_los_ned is not None and (sim_now - last_seen_t) <= 1.2:
                        # Short coast along last optical LOS
                        v_cmd = last_los_ned * (0.65 * args.chase_speed)
                        cmd_yaw = math.atan2(last_los_ned[1], last_los_ned[0])
                    else:
                        # Slow horizontal yaw scan to re-acquire target
                        v_cmd = np.zeros(3, dtype=float)
                        cmd_yaw = yaw + 0.45

                # Progressive altitude floor: prevent downward dives from hitting ground
                alt_agl = -i_ned[2]
                if alt_agl < 2.0:
                    v_cmd[2] = min(v_cmd[2], -1.5)  # actively climb back above 2.0 m
                elif alt_agl < 3.5 and v_cmd[2] > 0.0:
                    v_cmd[2] = 0.0  # stop descending below 3.5 m
                v_cmd = clamp_vector(v_cmd, args.chase_speed)

                send_velocity_yaw(master, v_cmd[0], v_cmd[1], v_cmd[2], cmd_yaw)

                writer.writerow([
                    f"{t:.3f}", f"{dist:.3f}", int(det_found),
                    f"{math.degrees(det.az_rad):.2f}", f"{math.degrees(det.el_rad):.2f}",
                    f"{los_rate:.4f}",
                    f"{i_ned[0]:.2f}", f"{i_ned[1]:.2f}", f"{i_ned[2]:.2f}",
                    f"{t_ned[0]:.2f}", f"{t_ned[1]:.2f}", f"{t_ned[2]:.2f}",
                    f"{v_cmd[0]:.2f}", f"{v_cmd[1]:.2f}", f"{v_cmd[2]:.2f}",
                    f"{math.degrees(cmd_yaw):.1f}",
                    f"{kf_pos[0]:.2f}" if not math.isnan(kf_pos[0]) else "",
                    f"{kf_pos[1]:.2f}" if not math.isnan(kf_pos[1]) else "",
                    f"{kf_pos[2]:.2f}" if not math.isnan(kf_pos[2]) else "",
                ])

                # Save key annotated onboard camera snapshots
                if frame is not None:
                    hud = [
                        f"MODE: {args.mode.upper()} ({args.detector.upper()}) t={t:.1f}s dist={dist:.1f}m",
                        f"v=({v_cmd[0]:+.1f},{v_cmd[1]:+.1f},{v_cmd[2]:+.1f}) w={los_rate:.3f}r/s z={zoom_ctrl.current_zoom if zoom_ctrl else init_zoom:.1f}x",
                    ]
                    if not saved_initial and det.found and t >= 0.4:
                        cv2.imwrite(str(log_dir / "cam_01_lock.png"), cam.annotate(frame, det, hud))
                        saved_initial = True
                    if not saved_mid and dist <= 16.0 and det.found:
                        cv2.imwrite(str(log_dir / "cam_02_mid.png"), cam.annotate(frame, det, hud))
                        saved_mid = True
                    if dist <= args.intercept_radius and not saved_final:
                        cv2.imwrite(str(log_dir / "cam_03_intercept.png"), cam.annotate(frame, det, hud))
                        saved_final = True
                    if args.show:
                        cv2.imshow("Interceptor Camera", cam.annotate(frame, det, hud))
                        if (cv2.waitKey(1) & 0xFF) == ord("q"):
                            break

                if loop_t0 - last_log >= 1.0:
                    last_log = loop_t0
                    lock_s = f"LOCK az={math.degrees(det.az_rad):+.1f}d el={math.degrees(det.el_rad):+.1f}d" if det.found else "SEARCH"
                    print(
                        f"[t={t:4.1f}s] dist={dist:5.2f}m (min={min_dist:4.2f}m) "
                        f"alt={-i_ned[2]:4.1f}m {lock_s} w={los_rate:.3f}r/s "
                        f"v=({v_cmd[0]:+4.1f},{v_cmd[1]:+4.1f},{v_cmd[2]:+4.1f})",
                        flush=True,
                    )

                if dist <= args.intercept_radius:
                    intercepted = True
                    print(
                        f"*** INTERCEPT! dist={dist:.2f} m (min={min_dist:.2f} m) at t={t:.2f} s ***",
                        flush=True,
                    )
                    # Brief brake/hover so user sees intercept clearly
                    for _ in range(10):
                        send_velocity_yaw(master, 0.0, 0.0, 0.0, cmd_yaw)
                        time.sleep(0.1)
                    break

                elapsed = time.monotonic() - loop_t0
                if elapsed < dt:
                    time.sleep(dt - elapsed)

        # Post-intercept action
        if args.post_action == "rtl":
            set_mode(master, "RTL")
        elif args.post_action == "land":
            set_mode(master, "LAND")
        else:
            send_velocity_yaw(master, 0.0, 0.0, 0.0, yaw)

        print(f"Saved telemetry CSV: {csv_path}", flush=True)
        return 0 if intercepted else 2

    except KeyboardInterrupt:
        print("\nAborted by user.", flush=True)
        if master is not None:
            try:
                set_mode(master, "LOITER")
            except Exception:
                pass
        return 130
    finally:
        if args.show:
            cv2.destroyAllWindows()
        if target_thread is not None:
            target_thread.stop()
            target_thread.join(timeout=2.0)
        target_ctrl.remove()
        if args.adaptive_zoom or abs(args.zoom - 1.0) > 1e-3:
            try:
                set_gazebo_camera_zoom(1.0)
            except Exception:
                pass
        cam.close()
        pose_mon.close()
        print("Target drone removed.", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
