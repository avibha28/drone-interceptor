"""3D constant-velocity Kalman filter for vision-based target tracking.

Fuses onboard camera bearing angles (az, el) + pinhole range estimate with the
interceptor's position & attitude to maintain a smooth NED state estimate:
    x = [n, e, d, vn, ve, vd]^T

Handles noisy measurements, sudden evasive maneuvers (via tunable process noise),
and short camera occlusions by predicting forward when detections drop out.
"""
import numpy as np


class TargetKalmanFilter:
    """Linear 3D constant-velocity Kalman filter in world NED coordinates."""

    def __init__(
        self,
        process_accel_std: float = 2.5,
        meas_pos_std: float = 2.5,
        range_std_ratio: float = 0.22,
    ):
        self.q_accel = process_accel_std
        self.r_base = meas_pos_std
        self.range_std_ratio = range_std_ratio

        self.x: np.ndarray | None = None  # (6,)
        self.P: np.ndarray | None = None  # (6, 6)
        self.last_t: float | None = None
        self.last_meas_t: float | None = None

    @property
    def initialized(self) -> bool:
        return self.x is not None

    @property
    def position(self) -> np.ndarray:
        if self.x is None:
            return np.zeros(3, dtype=float)
        return self.x[:3].copy()

    @property
    def velocity(self) -> np.ndarray:
        if self.x is None:
            return np.zeros(3, dtype=float)
        return self.x[3:].copy()

    def time_since_measurement(self, now: float) -> float:
        if self.last_meas_t is None:
            return float("inf")
        return now - self.last_meas_t

    def reset(self) -> None:
        self.x = None
        self.P = None
        self.last_t = None
        self.last_meas_t = None

    def predict(self, now: float) -> tuple[np.ndarray, np.ndarray]:
        """Propagate state forward to `now` (works during camera occlusions)."""
        if self.x is None or self.P is None or self.last_t is None:
            raise RuntimeError("Kalman filter not initialized")

        dt = max(min(now - self.last_t, 1.0), 0.0)
        self.last_t = now
        if dt <= 1e-6:
            return self.position, self.velocity

        F = np.eye(6, dtype=float)
        F[0, 3] = dt
        F[1, 4] = dt
        F[2, 5] = dt

        # Discrete white-noise acceleration process covariance
        q = self.q_accel ** 2
        dt2 = dt * dt
        dt3 = dt2 * dt
        dt4 = dt3 * dt
        Q = np.zeros((6, 6), dtype=float)
        for i in range(3):
            Q[i, i] = 0.25 * dt4 * q
            Q[i, i + 3] = 0.5 * dt3 * q
            Q[i + 3, i] = 0.5 * dt3 * q
            Q[i + 3, i + 3] = dt2 * q

        self.x = F @ self.x
        self.P = F @ self.P @ F.T + Q
        return self.position, self.velocity

    def update_from_bearing_range(
        self,
        interceptor_pos_ned: np.ndarray,
        los_ned: np.ndarray,
        est_range_m: float,
        now: float,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Update with a camera-derived 3D target pseudo-measurement."""
        # Clamp unrealistic pinhole range spikes when target is very small or clipped
        r_clamped = float(np.clip(est_range_m, 1.5, 90.0))
        los_unit = los_ned / max(float(np.linalg.norm(los_ned)), 1e-9)
        z = interceptor_pos_ned + r_clamped * los_unit

        if self.x is None or self.P is None:
            self.x = np.array([z[0], z[1], z[2], 0.0, 0.0, 0.0], dtype=float)
            self.P = np.diag([25.0, 25.0, 25.0, 36.0, 36.0, 16.0])
            self.last_t = now
            self.last_meas_t = now
            return self.position, self.velocity

        self.predict(now)

        # Measurement uncertainty grows with range (bearing/scale error scales with distance)
        r_std = max(self.r_base, self.range_std_ratio * r_clamped)
        R = np.eye(3, dtype=float) * (r_std ** 2)
        H = np.zeros((3, 6), dtype=float)
        H[0, 0] = 1.0
        H[1, 1] = 1.0
        H[2, 2] = 1.0

        y = z - (H @ self.x)
        S = H @ self.P @ H.T + R
        K = self.P @ H.T @ np.linalg.inv(S)

        self.x = self.x + K @ y
        I_KH = np.eye(6, dtype=float) - K @ H
        # Joseph-form covariance update for numerical stability
        self.P = I_KH @ self.P @ I_KH.T + K @ R @ K.T
        self.last_meas_t = now
        return self.position, self.velocity
