#!/usr/bin/env python3
"""Take off, fly out a given distance at constant altitude, return home, and land.

Connects to ArduPilot SITL over MAVLink (default tcp:127.0.0.1:5762 so MAVProxy
stays free on 5760/14550).
"""
import argparse
import math
import re
import subprocess
import sys
import time
from pymavlink import mavutil

EARTH_RADIUS_M = 6378137.0


def read_gz_pose(world: str, model: str) -> tuple[float, float, float] | None:
    try:
        out = subprocess.check_output(
            ["gz", "topic", "-e", "-t", f"/world/{world}/dynamic_pose/info", "-n", "1"],
            text=True,
            timeout=3.0,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return None
    m = re.search(
        rf'name:\s*"{re.escape(model)}"\s+id:\s*\d+\s+position\s*\{{([^}}]+)\}}',
        out,
        re.S,
    )
    if not m:
        return None
    coords = dict(re.findall(r'([xyz]):\s*([-+0-9.eE]+)', m.group(1)))
    if not all(k in coords for k in ("x", "y", "z")):
        return None
    return float(coords["x"]), float(coords["y"]), float(coords["z"])


def offset_latlon(lat_deg: float, lon_deg: float, dist_m: float, bearing_deg: float) -> tuple[float, float]:
    ang = dist_m / EARTH_RADIUS_M
    brng = math.radians(bearing_deg)
    lat1 = math.radians(lat_deg)
    lon1 = math.radians(lon_deg)
    lat2 = math.asin(
        math.sin(lat1) * math.cos(ang) + math.cos(lat1) * math.sin(ang) * math.cos(brng)
    )
    lon2 = lon1 + math.atan2(
        math.sin(brng) * math.sin(ang) * math.cos(lat1),
        math.cos(ang) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), math.degrees(lon2)


def haversine_m(lat1_deg: float, lon1_deg: float, lat2_deg: float, lon2_deg: float) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1_deg, lon1_deg, lat2_deg, lon2_deg))
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def drain_statustext(master):
    while True:
        msg = master.recv_match(type="STATUSTEXT", blocking=False)
        if msg is None:
            break
        print(f"[FC] {msg.text}", flush=True)


def wait_for_home(master, timeout_s: float = 30.0) -> tuple[float, float, float]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        msg = master.recv_match(type="GLOBAL_POSITION_INT", blocking=True, timeout=1.0)
        if msg and (msg.lat != 0 or msg.lon != 0):
            return msg.lat / 1e7, msg.lon / 1e7, msg.alt / 1e3
    raise TimeoutError("Timed out waiting for valid GPS position")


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
        if hb and mavutil.mode_string_v10(hb) == mode_name:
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


def upload_mission(master, items: list[tuple]) -> None:
    master.mav.mission_clear_all_send(master.target_system, master.target_component)
    # Wait briefly for clear ack
    master.recv_match(type="MISSION_ACK", blocking=True, timeout=2.0)

    count = len(items)
    master.mav.mission_count_send(master.target_system, master.target_component, count)

    sent = set()
    deadline = time.time() + 20.0
    while time.time() < deadline:
        msg = master.recv_match(
            type=["MISSION_REQUEST_INT", "MISSION_REQUEST", "MISSION_ACK"],
            blocking=True,
            timeout=1.0,
        )
        if msg is None:
            continue
        mtype = msg.get_type()
        if mtype in ("MISSION_REQUEST_INT", "MISSION_REQUEST"):
            seq = msg.seq
            frame, command, current, autocontinue, p1, p2, p3, p4, lat_deg, lon_deg, alt_m = items[seq]
            master.mav.mission_item_int_send(
                master.target_system,
                master.target_component,
                seq,
                frame,
                command,
                current,
                autocontinue,
                p1,
                p2,
                p3,
                p4,
                int(round(lat_deg * 1e7)),
                int(round(lon_deg * 1e7)),
                float(alt_m),
                mavutil.mavlink.MAV_MISSION_TYPE_MISSION,
            )
            sent.add(seq)
        elif mtype == "MISSION_ACK":
            if msg.type != mavutil.mavlink.MAV_MISSION_ACCEPTED:
                raise RuntimeError(f"Mission rejected with ACK type={msg.type}")
            print(f"Mission uploaded ({len(sent)}/{count} items accepted).", flush=True)
            return
    raise TimeoutError("Timed out uploading mission")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fly out, return home, and land via MAVLink.")
    parser.add_argument("--connection", default="tcp:127.0.0.1:5762")
    parser.add_argument("--alt", type=float, default=5.0, help="Target relative altitude (m)")
    parser.add_argument("--distance", type=float, default=5000.0, help="One-way distance (m)")
    parser.add_argument("--bearing", type=float, default=0.0, help="Outbound bearing (deg, 0=North)")
    parser.add_argument("--speed", type=float, default=None, help="Optional cruise speed (m/s)")
    parser.add_argument("--log-interval", type=float, default=5.0, help="Telemetry print interval (s)")
    parser.add_argument("--monitor-only", action="store_true", help="Attach and monitor active mission without re-uploading")
    parser.add_argument("--gz-world", default=None, help="Optional Gazebo world name to log live pose alongside MAVLink")
    parser.add_argument("--gz-model", default="iris_with_gimbal", help="Gazebo model name (used with --gz-world)")
    args = parser.parse_args()

    print(f"Connecting to {args.connection}...", flush=True)
    master = mavutil.mavlink_connection(args.connection)
    hb = master.wait_heartbeat(timeout=15)
    if hb is None:
        print("ERROR: No heartbeat received.", file=sys.stderr)
        return 1
    master.target_system = hb.get_srcSystem()
    master.target_component = hb.get_srcComponent() or mavutil.mavlink.MAV_COMP_ID_AUTOPILOT1
    is_armed = bool(hb.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
    print(
        f"Connected (sys={master.target_system}, comp={master.target_component}, "
        f"mode={mavutil.mode_string_v10(hb)}, armed={is_armed})",
        flush=True,
    )

    master.mav.request_data_stream_send(
        master.target_system,
        master.target_component,
        mavutil.mavlink.MAV_DATA_STREAM_ALL,
        2,
        1,
    )

    if args.monitor_only:
        # Use Gazebo iris_runway home coordinates if already in flight
        home_lat, home_lon = -35.3632621, 149.1652374
        home_msg = master.recv_match(type="HOME_POSITION", blocking=True, timeout=2.0)
        if home_msg:
            home_lat, home_lon = home_msg.latitude / 1e7, home_msg.longitude / 1e7
        else:
            master.mav.command_long_send(
                master.target_system,
                master.target_component,
                mavutil.mavlink.MAV_CMD_GET_HOME_POSITION,
                0, 0, 0, 0, 0, 0, 0, 0,
            )
            home_msg = master.recv_match(type="HOME_POSITION", blocking=True, timeout=2.0)
            if home_msg:
                home_lat, home_lon = home_msg.latitude / 1e7, home_msg.longitude / 1e7
        print(f"Monitor-only attached (home={home_lat:.7f}, {home_lon:.7f}).", flush=True)
    else:
        home_lat, home_lon, home_amsl = wait_for_home(master)
        target_lat, target_lon = offset_latlon(home_lat, home_lon, args.distance, args.bearing)
        print(f"Home:   lat={home_lat:.7f}, lon={home_lon:.7f}, amsl={home_amsl:.1f}m", flush=True)
        print(
            f"Target: lat={target_lat:.7f}, lon={target_lon:.7f} "
            f"({args.distance:.0f}m @ bearing {args.bearing:.1f} deg, alt={args.alt:.1f}m)",
            flush=True,
        )

        # Build mission:
        # 0: Home
        # 1: Takeoff to alt
        # 2: Outbound waypoint (distance m away at alt)
        # 3: Return waypoint (home at alt)
        # 4: Land at home
        items = [
            (mavutil.mavlink.MAV_FRAME_GLOBAL, mavutil.mavlink.MAV_CMD_NAV_WAYPOINT, 0, 1, 0, 0, 0, 0, home_lat, home_lon, home_amsl),
            (mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT, mavutil.mavlink.MAV_CMD_NAV_TAKEOFF, 0, 1, 0, 0, 0, 0, home_lat, home_lon, args.alt),
            (mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT, mavutil.mavlink.MAV_CMD_NAV_WAYPOINT, 0, 1, 0, 5, 0, 0, target_lat, target_lon, args.alt),
            (mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT, mavutil.mavlink.MAV_CMD_NAV_WAYPOINT, 0, 1, 0, 3, 0, 0, home_lat, home_lon, args.alt),
            (mavutil.mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT, mavutil.mavlink.MAV_CMD_NAV_LAND, 0, 1, 0, 0, 0, 0, home_lat, home_lon, 0.0),
        ]
        upload_mission(master, items)

        if args.speed is not None:
            res = send_cmd_and_ack(
                master,
                mavutil.mavlink.MAV_CMD_DO_CHANGE_SPEED,
                [1, float(args.speed), -1, 0, 0, 0, 0],
            )
            print(f"DO_CHANGE_SPEED ({args.speed} m/s) result={res}", flush=True)

        # Check if already armed & airborne at target altitude
        cur_pos = master.recv_match(type="GLOBAL_POSITION_INT", blocking=True, timeout=3.0)
        cur_rel_alt = (cur_pos.relative_alt / 1000.0) if cur_pos else 0.0

        if is_armed and cur_rel_alt >= args.alt * 0.8:
            print(f"Already armed and airborne at {cur_rel_alt:.2f}m; skipping takeoff.", flush=True)
        else:
            # Switch to GUIDED, arm, and take off to target altitude
            set_mode(master, "GUIDED")
            if not is_armed:
                print("Arming...", flush=True)
                deadline = time.time() + 45.0
                armed = False
                while time.time() < deadline:
                    res = send_cmd_and_ack(
                        master,
                        mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                        [1, 0, 0, 0, 0, 0, 0],
                        timeout_s=5.0,
                    )
                    if res == mavutil.mavlink.MAV_RESULT_ACCEPTED:
                        master.motors_armed_wait()
                        armed = True
                        print("Armed!", flush=True)
                        break
                    print(f"Arm attempt returned result={res}, retrying in 2s...", flush=True)
                    time.sleep(2.0)
                if not armed:
                    print("ERROR: Failed to arm vehicle.", file=sys.stderr)
                    return 1

            print(f"Taking off to {args.alt:.1f}m...", flush=True)
            res = send_cmd_and_ack(
                master,
                mavutil.mavlink.MAV_CMD_NAV_TAKEOFF,
                [0, 0, 0, 0, 0, 0, args.alt],
            )
            if res != mavutil.mavlink.MAV_RESULT_ACCEPTED:
                print(f"ERROR: Takeoff rejected (result={res})", file=sys.stderr)
                return 1

            # Wait until reaching target altitude
            t_takeoff = time.time()
            while time.time() - t_takeoff < 60.0:
                msg = master.recv_match(type=["GLOBAL_POSITION_INT", "STATUSTEXT"], blocking=True, timeout=1.0)
                if msg is None:
                    continue
                if msg.get_type() == "STATUSTEXT":
                    print(f"[FC] {msg.text}", flush=True)
                else:
                    rel_alt = msg.relative_alt / 1000.0
                    print(f"  Climbing... alt={rel_alt:.2f}m", flush=True)
                    if rel_alt >= args.alt * 0.9:
                        break
            else:
                print("WARNING: Did not reach target altitude within 60s, proceeding carefully.", flush=True)

        # Start AUTO mission at waypoint 2 (5 km outbound -> return home -> land)
        master.mav.mission_set_current_send(master.target_system, master.target_component, 2)
        set_mode(master, "AUTO")
        print("AUTO mission started: outbound -> return -> land.", flush=True)

    # Monitor until disarmed after landing
    last_log = 0.0
    max_dist = 0.0
    wp_seq = 2
    mode = "AUTO"
    gspd = 0.0
    rel_alt = args.alt
    dist_home = 0.0

    while True:
        msg = master.recv_match(
            type=["GLOBAL_POSITION_INT", "VFR_HUD", "MISSION_CURRENT", "HEARTBEAT", "STATUSTEXT"],
            blocking=True,
            timeout=1.0,
        )
        if msg is None:
            continue
        mtype = msg.get_type()
        if mtype == "STATUSTEXT":
            print(f"[FC] {msg.text}", flush=True)
            continue
        if mtype == "GLOBAL_POSITION_INT":
            lat = msg.lat / 1e7
            lon = msg.lon / 1e7
            rel_alt = msg.relative_alt / 1000.0
            dist_home = haversine_m(home_lat, home_lon, lat, lon)
            max_dist = max(max_dist, dist_home)
        elif mtype == "VFR_HUD":
            gspd = msg.groundspeed
        elif mtype == "MISSION_CURRENT":
            wp_seq = msg.seq
        if mtype == "HEARTBEAT":
            if msg.get_srcSystem() != master.target_system or msg.get_srcComponent() != master.target_component:
                continue
            mode = mavutil.mode_string_v10(msg)
            is_armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
            if not is_armed and max_dist > args.distance * 0.5:
                print(
                    f"Mission complete! Landed and disarmed. "
                    f"Final dist_home={dist_home:.2f}m, max_dist={max_dist:.1f}m, alt={rel_alt:.2f}m",
                    flush=True,
                )
                return 0
            if not is_armed and mode == "LAND":
                print(f"Disarmed in LAND mode. dist_home={dist_home:.2f}m, alt={rel_alt:.2f}m", flush=True)
                return 0

        now = time.time()
        if now - last_log >= args.log_interval:
            last_log = now
            gz_info = ""
            if args.gz_world:
                pose = read_gz_pose(args.gz_world, args.gz_model)
                if pose is not None:
                    gz_info = f" gz=({pose[0]:.2f}, {pose[1]:.2f}, {pose[2]:.2f})"
                else:
                    gz_info = " gz=N/A"
            print(
                f"[{mode}] wp={wp_seq} alt={rel_alt:.2f}m dist_home={dist_home:.1f}m "
                f"max_dist={max_dist:.1f}m spd={gspd:.1f}m/s{gz_info}",
                flush=True,
            )


if __name__ == "__main__":
    raise SystemExit(main())
