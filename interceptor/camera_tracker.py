#!/usr/bin/env python3
"""Onboard Gazebo gimbal camera capture and HSV target detector.

Subscribes directly to Gazebo Transport gz.msgs.Image (640x480 RGB_INT8 @ 10 Hz)
and detects the high-visibility red/orange target drone using OpenCV HSV
segmentation. Outputs pixel centroid, bounding box, camera-frame azimuth/elevation
angles, and annotated frames.
"""
import argparse
import math
import threading
import time
from dataclasses import dataclass

import cv2
import numpy as np
from gz.msgs.image_pb2 import Image
from gz.transport import Node

DEFAULT_CAMERA_TOPIC = (
    "/world/iris_runway/model/iris_with_gimbal/model/gimbal/link/pitch_link/sensor/camera/image"
)
DEFAULT_ZOOM_TOPIC = (
    "/model/iris_with_gimbal/model/gimbal/link/pitch_link/sensor/camera/zoom/cmd_zoom"
)
DEFAULT_HFOV_RAD = 2.0
DEFAULT_IMG_W = 640
DEFAULT_IMG_H = 480
# Verified from /.../camera/camera_info on iris_with_gimbal at zoom=1.0
DEFAULT_FX = 205.4696
DEFAULT_FY = 205.4697
DEFAULT_CX = 320.0
DEFAULT_CY = 240.0
TARGET_SPAN_M = 1.45


def focal_length_for_zoom(zoom: float, width: int = DEFAULT_IMG_W, ref_hfov_rad: float = DEFAULT_HFOV_RAD) -> float:
    """Exact pinhole fx/fy matching ArduPilot CameraZoomPlugin (hfov = ref_hfov / zoom)."""
    hfov = ref_hfov_rad / max(zoom, 0.5)
    return (0.5 * width) / math.tan(0.5 * hfov)


def set_gazebo_camera_zoom(zoom: float, zoom_topic: str = DEFAULT_ZOOM_TOPIC, settle_s: float = 0.0) -> None:
    """Publish zoom command (gz.msgs.Double) to ArduPilot's CameraZoomPlugin."""
    from gz.msgs.double_pb2 import Double

    node = Node()
    pub = node.advertise(zoom_topic, Double)
    time.sleep(0.25)
    msg = Double()
    msg.data = float(zoom)
    for _ in range(4):
        pub.publish(msg)
        time.sleep(0.1)
    if settle_s > 0:
        time.sleep(settle_s)


class AdaptiveZoomController:
    """Maintains persistent zoom publisher and tracks exact CameraZoomPlugin HFOV slew.

    High zoom when far/searching (instant long-range lock), smoothly zooming out
    when close or when the target nears the frame edge (holds lock during crossings).
    """

    def __init__(
        self,
        zoom_topic: str = DEFAULT_ZOOM_TOPIC,
        min_zoom: float = 1.0,
        max_zoom: float = 2.8,
        slew_rate_rad_s: float = 0.425,
        ref_hfov_rad: float = DEFAULT_HFOV_RAD,
    ):
        from gz.msgs.double_pb2 import Double

        self._Double = Double
        self.min_zoom = min_zoom
        self.max_zoom = max_zoom
        self.slew_rate = slew_rate_rad_s
        self.ref_hfov = ref_hfov_rad
        self.current_hfov = ref_hfov_rad
        self.goal_zoom = 1.0
        self._last_t = time.monotonic()

        self._node = Node()
        self._pub = self._node.advertise(zoom_topic, Double)
        time.sleep(0.15)

    def command_zoom(self, zoom: float) -> None:
        z = max(self.min_zoom, min(self.max_zoom, float(zoom)))
        if abs(z - self.goal_zoom) > 0.05:
            self.goal_zoom = z
            msg = self._Double()
            msg.data = z
            self._pub.publish(msg)

    def step_hfov(self, now: float | None = None) -> float:
        now = time.monotonic() if now is None else now
        dt = max(min(now - self._last_t, 1.0), 0.0)
        self._last_t = now
        goal_hfov = self.ref_hfov / self.goal_zoom
        diff = goal_hfov - self.current_hfov
        max_step = self.slew_rate * dt
        if abs(diff) <= max_step:
            self.current_hfov = goal_hfov
        else:
            self.current_hfov += math.copysign(max_step, diff)
        return self.current_hfov

    @property
    def current_zoom(self) -> float:
        return self.ref_hfov / max(self.current_hfov, 0.05)

    @property
    def current_fx(self) -> float:
        return (0.5 * DEFAULT_IMG_W) / math.tan(0.5 * self.current_hfov)

    def choose_target_zoom(self, det_found: bool, est_range_m: float, abs_az_deg: float) -> float:
        if not det_found:
            # Widen slightly during active search to sweep faster, keep some zoom for range
            return 1.6
        if abs_az_deg > 12.0 or est_range_m < 14.0:
            return 1.0
        if est_range_m < 24.0:
            return 1.7
        return self.max_zoom


@dataclass
class Detection:
    found: bool
    cx: float = 0.0
    cy: float = 0.0
    bbox: tuple[int, int, int, int] = (0, 0, 0, 0)  # (x, y, w, h)
    area_px: float = 0.0
    az_rad: float = 0.0  # +right in image (yaw right / East when facing North)
    el_rad: float = 0.0  # +up in image (pitch up)
    est_range_m: float = 0.0
    timestamp: float = 0.0


def _bbox_to_detection(
    ucx: float,
    ucy: float,
    x: int,
    y: int,
    w: int,
    h: int,
    area: float,
    fx: float,
    fy: float,
    cx: float,
    cy: float,
) -> Detection:
    az = math.atan2(ucx - cx, fx)
    el = math.atan2(cy - ucy, fy)
    est_range = (fx * TARGET_SPAN_M) / max(float(w), 1.0)
    return Detection(
        found=True,
        cx=ucx,
        cy=ucy,
        bbox=(x, y, w, h),
        area_px=area,
        az_rad=az,
        el_rad=el,
        est_range_m=est_range,
    )


class HSVDetector:
    """Fast CPU HSV segmentation detector for the high-visibility target drone."""

    def __init__(
        self,
        fx: float = DEFAULT_FX,
        fy: float = DEFAULT_FY,
        cx: float = DEFAULT_CX,
        cy: float = DEFAULT_CY,
        min_area_px: float = 6.0,
    ):
        self.fx = fx
        self.fy = fy
        self.cx = cx
        self.cy = cy
        self.min_area_px = min_area_px
        self._kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))

    def detect(self, bgr: np.ndarray) -> Detection:
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        m1 = cv2.inRange(hsv, np.array([0, 120, 80]), np.array([16, 255, 255]))
        m2 = cv2.inRange(hsv, np.array([165, 120, 80]), np.array([180, 255, 255]))
        mask = cv2.bitwise_or(m1, m2)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self._kernel)
        mask = cv2.dilate(mask, self._kernel, iterations=1)

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            return Detection(found=False)

        best = max(contours, key=cv2.contourArea)
        area = float(cv2.contourArea(best))
        if area < self.min_area_px:
            return Detection(found=False)

        x, y, w, h = cv2.boundingRect(best)
        moments = cv2.moments(best)
        if moments["m00"] > 0:
            ucx = moments["m10"] / moments["m00"]
            ucy = moments["m01"] / moments["m00"]
        else:
            ucx = x + 0.5 * w
            ucy = y + 0.5 * h
        return _bbox_to_detection(ucx, ucy, x, y, w, h, area, self.fx, self.fy, self.cx, self.cy)


class ONNXDetector:
    """OpenCV DNN ONNX detector backend (works with YOLO-exported .onnx weights)."""

    def __init__(
        self,
        model_path: str,
        fx: float = DEFAULT_FX,
        fy: float = DEFAULT_FY,
        cx: float = DEFAULT_CX,
        cy: float = DEFAULT_CY,
        conf_thresh: float = 0.35,
        nms_thresh: float = 0.45,
        input_size: int = 640,
        target_class_ids: tuple[int, ...] | None = None,
        exclude_top_frac: float = 0.14,
    ):
        self.net = cv2.dnn.readNetFromONNX(model_path)
        self.fx = fx
        self.fy = fy
        self.cx = cx
        self.cy = cy
        self.conf_thresh = conf_thresh
        self.nms_thresh = nms_thresh
        self.input_size = input_size
        self.target_class_ids = target_class_ids
        self.exclude_top_frac = exclude_top_frac

    def detect(self, bgr: np.ndarray) -> Detection:
        h, w = bgr.shape[:2]
        blob = cv2.dnn.blobFromImage(
            bgr, 1.0 / 255.0, (self.input_size, self.input_size), swapRB=True, crop=False
        )
        self.net.setInput(blob)
        out = np.squeeze(self.net.forward())
        if out.ndim != 2:
            return Detection(found=False)
        # Support YOLOv8/v11 output layout (4+C, N) -> transpose to (N, 4+C)
        if out.shape[0] < out.shape[1] and out.shape[0] <= 128:
            out = out.T
        if out.shape[1] < 5:
            return Detection(found=False)

        boxes, scores = [], []
        sx = w / float(self.input_size)
        sy = h / float(self.input_size)
        for row in out:
            cls_scores = row[4:]
            cls_id = int(np.argmax(cls_scores))
            conf = float(cls_scores[cls_id])
            if conf < self.conf_thresh:
                continue
            if self.target_class_ids is not None and cls_id not in self.target_class_ids:
                continue
            xc, yc, bw, bh = row[:4]
            # Ignore interceptor's own rotor blades peeking into top edge
            if (yc * sy) < (h * self.exclude_top_frac):
                continue
            bw_px, bh_px = bw * sx, bh * sy
            # Reject full-frame false positives (e.g., ground/horizon texture at low conf)
            if bw_px > 0.65 * w or bh_px > 0.65 * h or bw_px < 4 or bh_px < 4:
                continue
            x1 = int((xc - 0.5 * bw) * sx)
            y1 = int((yc - 0.5 * bh) * sy)
            boxes.append([x1, y1, int(bw_px), int(bh_px)])
            scores.append(conf)

        if not boxes:
            return Detection(found=False)
        idxs = cv2.dnn.NMSBoxes(boxes, scores, self.conf_thresh, self.nms_thresh)
        if len(idxs) == 0:
            return Detection(found=False)
        best_idx = int(np.array(idxs).flatten()[0])
        x, y, bw, bh = boxes[best_idx]
        return _bbox_to_detection(
            x + 0.5 * bw, y + 0.5 * bh, x, y, max(bw, 1), max(bh, 1),
            float(bw * bh), self.fx, self.fy, self.cx, self.cy,
        )


class YOLODetector:
    """Optional Ultralytics YOLO detector backend (requires `pip install ultralytics`)."""

    def __init__(
        self,
        model_path: str = "yolo11n.pt",
        fx: float = DEFAULT_FX,
        fy: float = DEFAULT_FY,
        cx: float = DEFAULT_CX,
        cy: float = DEFAULT_CY,
        conf_thresh: float = 0.25,
    ):
        try:
            from ultralytics import YOLO  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "ultralytics is not installed. Use --detector hsv or export a model to ONNX "
                "and use --detector onnx --detector-model path/to/model.onnx."
            ) from exc
        self.model = YOLO(model_path)
        self.fx = fx
        self.fy = fy
        self.cx = cx
        self.cy = cy
        self.conf_thresh = conf_thresh

    def detect(self, bgr: np.ndarray) -> Detection:
        results = self.model.predict(bgr, conf=self.conf_thresh, verbose=False)
        if not results or results[0].boxes is None or len(results[0].boxes) == 0:
            return Detection(found=False)
        boxes = results[0].boxes
        best = int(np.argmax(boxes.conf.cpu().numpy()))
        x1, y1, x2, y2 = boxes.xyxy[best].cpu().numpy()
        bw, bh = max(int(x2 - x1), 1), max(int(y2 - y1), 1)
        return _bbox_to_detection(
            0.5 * (x1 + x2), 0.5 * (y1 + y2), int(x1), int(y1), bw, bh,
            float(bw * bh), self.fx, self.fy, self.cx, self.cy,
        )


class CameraTracker:
    """Thread-safe Gazebo camera subscriber + pluggable target detector."""

    def __init__(
        self,
        topic: str = DEFAULT_CAMERA_TOPIC,
        fx: float = DEFAULT_FX,
        fy: float = DEFAULT_FY,
        cx: float = DEFAULT_CX,
        cy: float = DEFAULT_CY,
        min_area_px: float = 6.0,
        detector=None,
    ):
        self.topic = topic
        self.fx = fx
        self.fy = fy
        self.cx = cx
        self.cy = cy
        self.detector = detector if detector is not None else HSVDetector(fx, fy, cx, cy, min_area_px)

        self._lock = threading.Lock()
        self._latest_bgr: np.ndarray | None = None
        self._latest_det: Detection = Detection(found=False)
        self._frame_count = 0

        self._node = Node()
        if not self._node.subscribe(Image, self.topic, self._on_image):
            raise RuntimeError(f"Failed to subscribe to camera topic: {self.topic}")

    def set_focal_length(self, fx: float, fy: float | None = None) -> None:
        self.fx = float(fx)
        self.fy = float(fx if fy is None else fy)
        if hasattr(self.detector, "fx"):
            self.detector.fx = self.fx
        if hasattr(self.detector, "fy"):
            self.detector.fy = self.fy

    def _on_image(self, msg: Image) -> None:
        if msg.width == 0 or msg.height == 0 or not msg.data:
            return
        arr = np.frombuffer(msg.data, dtype=np.uint8)
        expected = msg.height * msg.width * 3
        if arr.size < expected:
            return
        rgb = arr[:expected].reshape((msg.height, msg.width, 3))
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        det = self.detect(bgr)
        det.timestamp = time.monotonic()

        with self._lock:
            self._latest_bgr = bgr
            self._latest_det = det
            self._frame_count += 1

    def detect(self, bgr: np.ndarray) -> Detection:
        return self.detector.detect(bgr)

    def get_latest(self) -> tuple[np.ndarray | None, Detection, int]:
        with self._lock:
            frame = None if self._latest_bgr is None else self._latest_bgr.copy()
            return frame, self._latest_det, self._frame_count

    def wait_for_frame(self, timeout_s: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with self._lock:
                if self._frame_count > 0:
                    return True
            time.sleep(0.05)
        return False

    def close(self) -> None:
        try:
            self._node.unsubscribe(self.topic)
        except Exception:
            pass

    @staticmethod
    def annotate(
        bgr: np.ndarray,
        det: Detection,
        hud_lines: list[str] | None = None,
    ) -> np.ndarray:
        out = bgr.copy()
        h, w = out.shape[:2]
        # Center boresight crosshair
        cv2.line(out, (w // 2 - 14, h // 2), (w // 2 + 14, h // 2), (200, 200, 200), 1)
        cv2.line(out, (w // 2, h // 2 - 14), (w // 2, h // 2 + 14), (200, 200, 200), 1)

        if det.found:
            x, y, bw, bh = det.bbox
            cv2.rectangle(out, (x - 4, y - 4), (x + bw + 4, y + bh + 4), (0, 255, 0), 2)
            cv2.circle(out, (int(det.cx), int(det.cy)), 3, (0, 255, 255), -1)
            cv2.line(out, (w // 2, h // 2), (int(det.cx), int(det.cy)), (0, 255, 0), 1)
            label = (
                f"LOCK az={math.degrees(det.az_rad):+.1f}d "
                f"el={math.degrees(det.el_rad):+.1f}d r~{det.est_range_m:.1f}m"
            )
            cv2.putText(out, label, (max(4, x - 4), max(18, y - 10)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.48, (0, 255, 0), 1, cv2.LINE_AA)
        else:
            cv2.putText(out, "SEARCHING", (12, h - 18),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 140, 255), 2, cv2.LINE_AA)

        if hud_lines:
            bar_h = 10 + 20 * len(hud_lines)
            overlay = out.copy()
            cv2.rectangle(overlay, (6, 6), (min(w - 6, 460), 6 + bar_h), (0, 0, 0), -1)
            cv2.addWeighted(overlay, 0.55, out, 0.45, 0, out)
            for idx, line in enumerate(hud_lines):
                cv2.putText(out, line, (12, 24 + idx * 20),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.50, (255, 255, 255), 1, cv2.LINE_AA)
        return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture and preview Gazebo gimbal camera target detection.")
    parser.add_argument("--topic", default=DEFAULT_CAMERA_TOPIC)
    parser.add_argument("--save", default=None, help="Save one annotated snapshot to this path and exit")
    parser.add_argument("--show", action="store_true", help="Display live OpenCV preview window")
    parser.add_argument("--duration", type=float, default=0.0, help="Run for N seconds (0 = until Ctrl+C)")
    args = parser.parse_args()

    tracker = CameraTracker(topic=args.topic)
    print(f"Subscribed to {args.topic}; waiting for first frame...", flush=True)
    if not tracker.wait_for_frame(5.0):
        print("ERROR: No frames received from Gazebo camera.")
        return 1

    t0 = time.monotonic()
    last_print = 0.0
    try:
        while True:
            frame, det, fcount = tracker.get_latest()
            if frame is None:
                time.sleep(0.05)
                continue
            hud = [f"Frame #{fcount}  area={det.area_px:.0f}px"]
            annotated = tracker.annotate(frame, det, hud)

            if args.save:
                cv2.imwrite(args.save, annotated)
                print(
                    f"Saved {args.save} | found={det.found} "
                    f"az={math.degrees(det.az_rad):+.1f}deg el={math.degrees(det.el_rad):+.1f}deg "
                    f"est_range={det.est_range_m:.1f}m area={det.area_px:.0f}px",
                    flush=True,
                )
                return 0

            if args.show:
                cv2.imshow("Interceptor Gimbal Camera", annotated)
                if (cv2.waitKey(30) & 0xFF) == ord("q"):
                    break
            else:
                time.sleep(0.1)

            now = time.monotonic()
            if now - last_print >= 1.0:
                last_print = now
                print(
                    f"[f={fcount}] found={det.found} az={math.degrees(det.az_rad):+.1f}d "
                    f"el={math.degrees(det.el_rad):+.1f}d r~{det.est_range_m:.1f}m area={det.area_px:.0f}px",
                    flush=True,
                )
            if args.duration > 0 and (now - t0) >= args.duration:
                break
    except KeyboardInterrupt:
        pass
    finally:
        tracker.close()
        if args.show:
            cv2.destroyAllWindows()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
