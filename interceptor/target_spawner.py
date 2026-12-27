#!/usr/bin/env python3
"""Spawn and animate a moving target drone in Gazebo Jetty.

Supports straight-line, crossing, weaving, and circular trajectories in the
Gazebo ENU world frame (+X=East, +Y=North, +Z=Up).
"""
import argparse
import math
import pathlib
import sys
import time

from gz.msgs.boolean_pb2 import Boolean
from gz.msgs.entity_factory_pb2 import EntityFactory
from gz.msgs.entity_pb2 import Entity
from gz.msgs.pose_pb2 import Pose
from gz.transport import Node

DEFAULT_SDF = pathlib.Path(__file__).resolve().parent.parent / "models" / "target_drone" / "model.sdf"


def yaw_to_quat(yaw: float) -> tuple[float, float, float, float]:
    half = 0.5 * yaw
    return 0.0, 0.0, math.sin(half), math.cos(half)


def compute_target_state(
    t: float,
    pattern: str,
    speed: float,
    start: tuple[float, float, float],
    radius: float = 25.0,
    weave_amp: float = 12.0,
    weave_freq: float = 0.12,
    alt_amp: float = 0.0,
) -> tuple[float, float, float, float, float, float, float]:
    """Return (x, y, z, vx, vy, vz, yaw) in Gazebo ENU frame."""
    x0, y0, z0 = start
    if pattern == "hover":
        return x0, y0, z0, 0.0, 0.0, 0.0, 0.0

    if pattern == "crossing":
        # Flies East (+X) across the interceptor's forward (+Y) field of view
        x = x0 + speed * t
        y = y0
        z = z0 + alt_amp * math.sin(2.0 * math.pi * 0.08 * t)
        vx = speed
        vy = 0.0
        vz = alt_amp * (2.0 * math.pi * 0.08) * math.cos(2.0 * math.pi * 0.08 * t)
        return x, y, z, vx, vy, vz, math.atan2(vy, vx)

    if pattern == "receding":
        # Flies away North (+Y)
        x = x0
        y = y0 + speed * t
        z = z0 + alt_amp * math.sin(2.0 * math.pi * 0.08 * t)
        vx = 0.0
        vy = speed
        vz = alt_amp * (2.0 * math.pi * 0.08) * math.cos(2.0 * math.pi * 0.08 * t)
        return x, y, z, vx, vy, vz, math.atan2(vy, vx)

    if pattern == "weaving":
        # Flies East (+X) with lateral sinusoid in North (+Y) and optional climb/dive
        omega = 2.0 * math.pi * weave_freq
        x = x0 + speed * t
        y = y0 + weave_amp * math.sin(omega * t)
        z = z0 + alt_amp * math.sin(0.7 * omega * t)
        vx = speed
        vy = weave_amp * omega * math.cos(omega * t)
        vz = alt_amp * (0.7 * omega) * math.cos(0.7 * omega * t)
        return x, y, z, vx, vy, vz, math.atan2(vy, vx)

    if pattern == "circle":
        # Orbits around (x0, y0, z0)
        omega = speed / max(radius, 1e-3)
        ang = omega * t
        x = x0 + radius * math.cos(ang)
        y = y0 + radius * math.sin(ang)
        z = z0 + alt_amp * math.sin(0.5 * ang)
        vx = -radius * omega * math.sin(ang)
        vy = radius * omega * math.cos(ang)
        vz = alt_amp * 0.5 * omega * math.cos(0.5 * ang)
        return x, y, z, vx, vy, vz, math.atan2(vy, vx)

    raise ValueError(f"Unknown pattern: {pattern}")


class TargetDroneController:
    """Spawns, updates, and removes the target drone model in Gazebo."""

    def __init__(self, world: str = "iris_runway", name: str = "target_drone", sdf_path: pathlib.Path = DEFAULT_SDF):
        self.world = world
        self.name = name
        self.sdf_path = pathlib.Path(sdf_path)
        self.node = Node()
        self._create_srv = f"/world/{world}/create"
        self._remove_srv = f"/world/{world}/remove"
        self._set_pose_srv = f"/world/{world}/set_pose"

    def spawn(self, x: float, y: float, z: float, yaw: float = 0.0) -> bool:
        # Remove existing target first if left over from an earlier run
        self.remove()
        time.sleep(0.2)

        req = EntityFactory()
        req.sdf = self.sdf_path.read_text()
        req.name = self.name
        req.allow_renaming = False
        req.pose.position.x = x
        req.pose.position.y = y
        req.pose.position.z = z
        qx, qy, qz, qw = yaw_to_quat(yaw)
        req.pose.orientation.x = qx
        req.pose.orientation.y = qy
        req.pose.orientation.z = qz
        req.pose.orientation.w = qw

        ok, rep = self.node.request(self._create_srv, req, EntityFactory, Boolean, 3000)
        return bool(ok and rep.data)

    def set_pose(self, x: float, y: float, z: float, yaw: float = 0.0) -> bool:
        req = Pose()
        req.name = self.name
        req.position.x = x
        req.position.y = y
        req.position.z = z
        qx, qy, qz, qw = yaw_to_quat(yaw)
        req.orientation.x = qx
        req.orientation.y = qy
        req.orientation.z = qz
        req.orientation.w = qw

        ok, rep = self.node.request(self._set_pose_srv, req, Pose, Boolean, 500)
        return bool(ok and rep.data)

    def remove(self) -> bool:
        req = Entity()
        req.name = self.name
        req.type = Entity.MODEL
        ok, rep = self.node.request(self._remove_srv, req, Entity, Boolean, 2000)
        return bool(ok and rep.data)


def main() -> int:
    parser = argparse.ArgumentParser(description="Spawn and move a target drone in Gazebo.")
    parser.add_argument("--world", default="iris_runway")
    parser.add_argument("--name", default="target_drone")
    parser.add_argument("--pattern", choices=["hover", "crossing", "receding", "weaving", "circle"], default="circle")
    parser.add_argument("--speed", type=float, default=5.0, help="Target speed (m/s)")
    parser.add_argument("--start", type=float, nargs=3, default=[0.0, 40.0, 10.0], metavar=("X", "Y", "Z"))
    parser.add_argument("--radius", type=float, default=22.0, help="Circle radius (m)")
    parser.add_argument("--weave-amp", type=float, default=12.0, help="Weaving amplitude (m)")
    parser.add_argument("--weave-freq", type=float, default=0.10, help="Weaving frequency (Hz)")
    parser.add_argument("--alt-amp", type=float, default=2.0, help="Vertical oscillation amplitude (m)")
    parser.add_argument("--rate", type=float, default=20.0, help="Pose update rate (Hz)")
    parser.add_argument("--duration", type=float, default=0.0, help="Stop after N seconds (0 = forever)")
    parser.add_argument("--keep-on-exit", action="store_true", help="Do not remove model on exit")
    args = parser.parse_args()

    ctrl = TargetDroneController(world=args.world, name=args.name)
    x, y, z, _, _, _, yaw = compute_target_state(
        0.0, args.pattern, args.speed, tuple(args.start), args.radius, args.weave_amp, args.weave_freq, args.alt_amp
    )
    print(f"Spawning '{args.name}' in '{args.world}' at ({x:.1f}, {y:.1f}, {z:.1f}), pattern={args.pattern}, speed={args.speed:.1f} m/s", flush=True)
    if not ctrl.spawn(x, y, z, yaw):
        print("ERROR: Failed to spawn target drone in Gazebo.", file=sys.stderr)
        return 1

    dt = 1.0 / args.rate
    t0 = time.monotonic()
    last_log = 0.0
    try:
        while True:
            t = time.monotonic() - t0
            if args.duration > 0 and t >= args.duration:
                break
            x, y, z, vx, vy, vz, yaw = compute_target_state(
                t, args.pattern, args.speed, tuple(args.start), args.radius, args.weave_amp, args.weave_freq, args.alt_amp
            )
            ctrl.set_pose(x, y, z, yaw)
            if t - last_log >= 2.0:
                last_log = t
                print(f"[t={t:5.1f}s] target=({x:6.2f}, {y:6.2f}, {z:5.2f}) v=({vx:5.2f}, {vy:5.2f}, {vz:4.2f})", flush=True)
            time.sleep(dt)
    except KeyboardInterrupt:
        print("\nStopping target spawner.", flush=True)
    finally:
        if not args.keep_on_exit:
            ctrl.remove()
            print(f"Removed '{args.name}'.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
