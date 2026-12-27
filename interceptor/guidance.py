"""3D interception guidance laws: Pure Pursuit, True PN, and Optical Seeker PN.

All vectors are in NED frame: (North, East, Down) in meters and m/s.
"""
import math
import numpy as np


def body_cam_bearing_to_ned_los(
    az_rad: float,
    el_rad: float,
    roll_rad: float,
    pitch_rad: float,
    yaw_rad: float,
) -> np.ndarray:
    """Convert camera bearing (+az right, +el up) to a unit LOS vector in NED.

    Uses standard ZYX aerospace rotation (yaw -> pitch -> roll) from body FRD
    (+X forward, +Y right, +Z down) to world NED.
    """
    # Unit ray in body FRD frame
    ce = math.cos(el_rad)
    ray_body = np.array([
        ce * math.cos(az_rad),
        ce * math.sin(az_rad),
        -math.sin(el_rad),
    ], dtype=float)

    cr, sr = math.cos(roll_rad), math.sin(roll_rad)
    cp, sp = math.cos(pitch_rad), math.sin(pitch_rad)
    cy, sy = math.cos(yaw_rad), math.sin(yaw_rad)

    rot_ned_from_body = np.array([
        [cp * cy, sr * sp * cy - cr * sy, cr * sp * cy + sr * sy],
        [cp * sy, sr * sp * sy + cr * cy, cr * sp * sy - sr * cy],
        [-sp,     sr * cp,                cr * cp],
    ], dtype=float)
    los = rot_ned_from_body @ ray_body
    norm = np.linalg.norm(los)
    return los / norm if norm > 1e-9 else np.array([1.0, 0.0, 0.0])


def clamp_vector(v: np.ndarray, max_norm: float) -> np.ndarray:
    n = float(np.linalg.norm(v))
    if n > max_norm and n > 1e-9:
        return v * (max_norm / n)
    return v


def pure_pursuit(
    interceptor_pos: np.ndarray,
    target_pos: np.ndarray,
    chase_speed: float,
) -> tuple[np.ndarray, float]:
    """Command velocity straight along the current line of sight."""
    r = target_pos - interceptor_pos
    dist = float(np.linalg.norm(r))
    if dist < 1e-3:
        return np.zeros(3), 0.0
    v_cmd = (r / dist) * chase_speed
    return v_cmd, dist


def proportional_navigation(
    interceptor_pos: np.ndarray,
    interceptor_vel: np.ndarray,
    target_pos: np.ndarray,
    target_vel: np.ndarray,
    chase_speed: float,
    nav_gain: float = 4.0,
    max_accel: float = 12.0,
    dt: float = 0.1,
) -> tuple[np.ndarray, float, float]:
    """3D True Proportional Navigation (PN) velocity command.

    Computes LOS rotation vector Omega = (r x v_rel) / |r|^2 and lateral
    acceleration a_pn = N * V_c * (Omega x r_hat), then combines with a
    closing velocity command so the interceptor leads moving targets.

    Returns (v_cmd_ned, distance_m, los_rate_rad_s).
    """
    r = target_pos - interceptor_pos
    dist = float(np.linalg.norm(r))
    if dist < 1e-3:
        return np.zeros(3), 0.0, 0.0

    r_hat = r / dist
    v_rel = target_vel - interceptor_vel
    closing_vel = float(-np.dot(r_hat, v_rel))
    # Ensure effective closing speed stays positive when overtaking/starting
    vc_eff = max(closing_vel, 0.6 * chase_speed)

    omega = np.cross(r, v_rel) / (dist * dist)
    los_rate = float(np.linalg.norm(omega))

    a_pn = nav_gain * vc_eff * np.cross(omega, r_hat)
    a_pn = clamp_vector(a_pn, max_accel)

    # Blend closing velocity along LOS with PN lead correction
    v_base = interceptor_vel + a_pn * dt
    # Always maintain strong component toward target so drone accelerates cleanly
    v_chase = r_hat * chase_speed + np.cross(omega, r_hat) * min(dist, 25.0) * (nav_gain * 0.18)
    # Use a weighted combination that guarantees rapid closing and smooth lead
    if closing_vel < 0.3 * chase_speed:
        v_cmd = v_chase
    else:
        v_cmd = 0.55 * v_base + 0.45 * v_chase
    v_cmd = clamp_vector(v_cmd, chase_speed)
    return v_cmd, dist, los_rate


def shortest_path_intercept(
    interceptor_pos: np.ndarray,
    target_pos: np.ndarray,
    target_vel: np.ndarray,
    chase_speed: float,
    max_tgo_s: float = 120.0,
) -> tuple[np.ndarray, float, float, np.ndarray]:
    """Globally shortest straight-line constant-speed intercept (collision course).

    Solves ||r + v_t * t||^2 = (v_i * t)^2 for the smallest positive time-to-go t*,
    then flies directly along the straight line to p_int = p_t + v_t * t*.

    Falls back to pure pursuit if the target is moving faster than `chase_speed`
    on a non-closing geometry (no positive real root).

    Returns (v_cmd_ned, distance_m, t_go_s, intercept_point_ned).
    """
    r = target_pos - interceptor_pos
    dist = float(np.linalg.norm(r))
    if dist < 1e-3:
        return np.zeros(3, dtype=float), 0.0, 0.0, target_pos.copy()

    a = float(np.dot(target_vel, target_vel) - chase_speed * chase_speed)
    b = 2.0 * float(np.dot(r, target_vel))
    c = float(np.dot(r, r))

    t_go: float | None = None
    if abs(a) < 1e-6:
        # Equal speeds: linear equation b*t + c = 0
        if b < -1e-6:
            t_cand = -c / b
            if t_cand > 0.0:
                t_go = t_cand
    else:
        disc = b * b - 4.0 * a * c
        if disc >= 0.0:
            sqrt_d = math.sqrt(disc)
            roots = [(-b - sqrt_d) / (2.0 * a), (-b + sqrt_d) / (2.0 * a)]
            pos_roots = [rt for rt in roots if rt > 1e-4]
            if pos_roots:
                t_go = min(pos_roots)

    if t_go is None or t_go > max_tgo_s:
        # Uninterceptable with constant speed (e.g., target faster & receding):
        # command maximum-speed pursuit directly along LOS.
        v_cmd = (r / dist) * chase_speed
        return v_cmd, dist, float("inf"), target_pos.copy()

    p_int = target_pos + target_vel * t_go
    v_cmd = (p_int - interceptor_pos) / t_go
    v_cmd = clamp_vector(v_cmd, chase_speed)
    return v_cmd, dist, t_go, p_int


class OpticalSeekerPN:
    """Bearing-only 3D Proportional Navigation using onboard camera LOS rays."""

    def __init__(self, nav_gain: float = 4.0, smoothing: float = 0.35, max_accel: float = 12.0):
        self.nav_gain = nav_gain
        self.smoothing = smoothing
        self.max_accel = max_accel
        self._prev_los: np.ndarray | None = None
        self._prev_t: float | None = None
        self._omega_filt = np.zeros(3, dtype=float)

    def reset(self) -> None:
        self._prev_los = None
        self._prev_t = None
        self._omega_filt[:] = 0.0

    def update(
        self,
        los_ned: np.ndarray,
        interceptor_vel: np.ndarray,
        chase_speed: float,
        timestamp: float,
    ) -> tuple[np.ndarray, float]:
        """Return (v_cmd_ned, los_rate_rad_s) from unit LOS vector only."""
        los = los_ned / max(float(np.linalg.norm(los_ned)), 1e-9)

        if self._prev_los is not None and self._prev_t is not None:
            dt = timestamp - self._prev_t
            if 0.02 <= dt <= 1.0:
                los_dot = (los - self._prev_los) / dt
                omega_raw = np.cross(los, los_dot)
                # Clamp outlier spikes from noisy detections
                omega_raw = clamp_vector(omega_raw, 1.5)
                self._omega_filt = (1.0 - self.smoothing) * self._omega_filt + self.smoothing * omega_raw
        else:
            dt = 0.1

        self._prev_los = los.copy()
        self._prev_t = timestamp

        los_rate = float(np.linalg.norm(self._omega_filt))
        a_pn = self.nav_gain * chase_speed * np.cross(self._omega_filt, los)
        a_pn = clamp_vector(a_pn, self.max_accel)

        # Combine forward closing along optical LOS with lateral PN lead acceleration
        v_cmd = los * chase_speed + a_pn * max(dt, 0.25)
        # Re-normalize to chase speed while keeping lateral lead dominant when LOS rotates
        v_norm = float(np.linalg.norm(v_cmd))
        if v_norm > 1e-6:
            v_cmd = v_cmd * (chase_speed / v_norm)
        return v_cmd, los_rate
