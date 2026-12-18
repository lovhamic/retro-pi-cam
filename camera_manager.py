"""Dual-stream camera manager with picamera2, OpenCV USB, and synthetic fallbacks."""

from __future__ import annotations

import threading
import time
from typing import Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw

import config


def _center_crop_and_resize(frame: np.ndarray, target_size: Tuple[int, int]) -> np.ndarray:
    """Aspect-preserving center crop and resize to (width, height) RGB uint8."""
    target_w, target_h = target_size
    h, w = frame.shape[:2]
    if (w, h) == (target_w, target_h):
        return frame

    target_aspect = target_w / float(target_h)
    src_aspect = w / float(h)

    if src_aspect > target_aspect:
        new_w = int(round(h * target_aspect))
        x0 = max(0, (w - new_w) // 2)
        cropped = frame[:, x0 : x0 + new_w]
    else:
        new_h = int(round(w / target_aspect))
        y0 = max(0, (h - new_h) // 2)
        cropped = frame[y0 : y0 + new_h, :]

    pil_img = Image.fromarray(cropped, mode="RGB").resize(
        (target_w, target_h),
        Image.Resampling.BILINEAR,
    )
    return np.asarray(pil_img, dtype=np.uint8)


class CameraManager:
    """Provides low-latency viewfinder frames and high-resolution captures."""

    def __init__(self) -> None:
        self.backend = "synthetic"
        self._picam2 = None
        self._cv2 = None
        self._cv_cap = None
        self._main_size = config.CAPTURE_STREAM_SIZE
        self._main_format = "BGR888"
        self._stream_fps = float(config.TARGET_FPS)
        self._lock = threading.Lock()
        self._start_time = time.monotonic()
        self._init_backend()

    def _init_backend(self) -> None:
        # 1. Primary: Raspberry Pi 5 picamera2 dual-stream
        try:
            from picamera2 import Picamera2  # type: ignore

            picam2 = Picamera2()
            # In picamera2/libcamera, BGR888 yields RGB byte order in NumPy arrays.
            cam_config = picam2.create_preview_configuration(
                main={"size": config.CAPTURE_STREAM_SIZE, "format": "BGR888"},
                lores={"size": config.PREVIEW_STREAM_SIZE, "format": "BGR888"},
                transform=self._build_transform(),
                controls={"FrameRate": float(config.TARGET_FPS)},
                buffer_count=4,
            )
            picam2.configure(cam_config)
            picam2.start()
            self._picam2 = picam2
            self.backend = "picamera2"
            af_status = self._configure_autofocus(picam2)
            print(
                f"[CameraManager] Initialized picamera2 "
                f"(lores={config.PREVIEW_STREAM_SIZE}, main={config.CAPTURE_STREAM_SIZE}, "
                f"rot={config.CAMERA_ROTATION}, {af_status})"
            )
            return
        except Exception as exc:
            print(f"[CameraManager] picamera2 unavailable ({exc}); checking USB fallback.")

        # 2. Fallback: OpenCV USB webcam
        try:
            import cv2  # type: ignore

            cap = cv2.VideoCapture(config.USB_CAMERA_INDEX)
            if cap is not None and cap.isOpened():
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, config.CAPTURE_STREAM_SIZE[0])
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, config.CAPTURE_STREAM_SIZE[1])
                ok, _ = cap.read()
                if ok:
                    self._cv2 = cv2
                    self._cv_cap = cap
                    self.backend = "opencv"
                    print(f"[CameraManager] Initialized OpenCV USB camera #{config.USB_CAMERA_INDEX}")
                    return
                cap.release()
        except Exception as exc:
            print(f"[CameraManager] OpenCV fallback unavailable ({exc}); using synthetic pattern.")

        # 3. Fallback: Synthetic test pattern for headless/SSH verification
        self.backend = "synthetic"
        print("[CameraManager] Using synthetic retro test pattern generator.")

    @staticmethod
    def _build_transform():
        from libcamera import Transform  # type: ignore

        if config.CAMERA_ROTATION == 180:
            return Transform(hflip=1, vflip=1)
        return Transform()

    @staticmethod
    def _configure_autofocus(picam2) -> str:
        """Enable continuous PDAF if supported by the connected sensor."""
        if not config.ENABLE_AUTOFOCUS:
            return "af=disabled"
        if "AfMode" not in getattr(picam2, "camera_controls", {}):
            return "af=unsupported"
        try:
            from libcamera import controls  # type: ignore

            af_controls = {"AfMode": controls.AfModeEnum.Continuous}
            if "AfSpeed" in picam2.camera_controls:
                af_controls["AfSpeed"] = (
                    controls.AfSpeedEnum.Fast
                    if config.AUTOFOCUS_FAST
                    else controls.AfSpeedEnum.Normal
                )
            picam2.set_controls(af_controls)
            return "af=continuous"
        except Exception as exc:
            return f"af=error({exc})"

    def get_preview_frame(self, size: Tuple[int, int] = config.VIEWFINDER_SIZE) -> np.ndarray:
        """Return a centered, resized RGB uint8 frame for the viewfinder."""
        vf_frame, _ = self.get_dual_frames(vf_size=size, video_size=None)
        return vf_frame

    def get_dual_frames(
        self,
        vf_size: Tuple[int, int] = config.VIEWFINDER_SIZE,
        video_size: Optional[Tuple[int, int]] = None,
        need_vf: bool = True,
    ) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
        """Capture viewfinder frame and optional video frame from a single camera read."""
        if self.backend == "picamera2" and self._picam2 is not None:
            with self._lock:
                req = self._picam2.capture_request()
                try:
                    lores = req.make_array("lores") if need_vf else None
                    main = req.make_array("main").copy() if video_size is not None else None
                finally:
                    req.release()
            vf = _center_crop_and_resize(lores, vf_size) if lores is not None else None
            return vf, main

        if self.backend == "opencv" and self._cv_cap is not None and self._cv2 is not None:
            with self._lock:
                ok, bgr = self._cv_cap.read()
            if ok and bgr is not None:
                rgb = self._cv2.cvtColor(bgr, self._cv2.COLOR_BGR2RGB)
                vf = _center_crop_and_resize(rgb, vf_size)
                vid = _center_crop_and_resize(rgb, video_size) if video_size is not None else None
                return vf, vid

        if video_size is not None:
            vid = self._generate_synthetic_frame(video_size)
            vf = _center_crop_and_resize(vid, vf_size)
            return vf, vid
        return self._generate_synthetic_frame(vf_size), None

    def reconfigure_stream(
        self,
        main_size: Tuple[int, int] = config.CAPTURE_STREAM_SIZE,
        main_format: str = "BGR888",
        fps: float = float(config.TARGET_FPS),
    ) -> None:
        """Reconfigure picamera2 main stream resolution, pixel format, and target FPS."""
        if (
            main_size == self._main_size
            and main_format == self._main_format
            and abs(fps - self._stream_fps) < 0.1
        ):
            return
        self._main_size = main_size
        self._main_format = main_format
        self._stream_fps = float(fps)

        if self.backend != "picamera2" or self._picam2 is None:
            return
        with self._lock:
            self._picam2.stop()
            cam_config = self._picam2.create_preview_configuration(
                main={"size": main_size, "format": main_format},
                lores={"size": config.PREVIEW_STREAM_SIZE, "format": "BGR888"},
                transform=self._build_transform(),
                controls={"FrameRate": float(fps)},
                buffer_count=6 if fps > 30 else 4,
            )
            self._picam2.configure(cam_config)
            self._picam2.start()
            af_status = self._configure_autofocus(self._picam2)
            print(
                f"[CameraManager] Reconfigured stream "
                f"(main={main_size} {main_format}, fps={fps:.0f}, {af_status})"
            )

    def start_fast_h264(self, stdin_pipe, fps: int, bitrate: int = 10_000_000) -> object:
        """Start picamera2 LibavH264Encoder writing directly to ffmpeg stdin."""
        from picamera2.encoders import H264Encoder  # type: ignore
        from picamera2.outputs import FileOutput  # type: ignore

        encoder = H264Encoder(bitrate=bitrate, framerate=fps)
        output = FileOutput(stdin_pipe)
        with self._lock:
            self._picam2.start_recording(encoder, output)
        return encoder

    def stop_fast_h264(self) -> None:
        """Stop picamera2 H264Encoder cleanly."""
        if self.backend == "picamera2" and self._picam2 is not None:
            with self._lock:
                self._picam2.stop_recording()

    def capture_full_res(self) -> np.ndarray:
        """Capture a high-resolution RGB uint8 frame from the main stream."""
        if self.backend == "picamera2" and self._picam2 is not None:
            with self._lock:
                req = self._picam2.capture_request()
                try:
                    main = req.make_array("main").copy()
                finally:
                    req.release()
            if self._main_format == "YUV420":
                import av  # type: ignore

                return av.VideoFrame.from_ndarray(main, format="yuv420p").to_ndarray(format="rgb24")
            return main

        if self.backend == "opencv" and self._cv_cap is not None and self._cv2 is not None:
            with self._lock:
                ok, bgr = self._cv_cap.read()
            if ok and bgr is not None:
                return self._cv2.cvtColor(bgr, self._cv2.COLOR_BGR2RGB)

        return self._generate_synthetic_frame(config.CAPTURE_STREAM_SIZE)

    def _generate_synthetic_frame(self, size: Tuple[int, int]) -> np.ndarray:
        """Generate a clean retro color-bar + gradient test scene for headless testing."""
        w, h = size
        t = time.monotonic() - self._start_time

        x = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
        y = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]

        # Warm architectural gradient sky + horizon + retro color stripes
        r = np.clip(0.88 - 0.35 * y + 0.10 * np.sin(2.0 * np.pi * x + t * 0.6), 0.0, 1.0)
        g = np.clip(0.76 - 0.25 * y + 0.08 * np.cos(2.0 * np.pi * y), 0.0, 1.0)
        b = np.clip(0.62 + 0.22 * (1.0 - y) - 0.12 * x, 0.0, 1.0)

        # Lower third dark studio ground plane
        ground = y > 0.62
        r = np.where(ground, 0.22 + 0.14 * x, r)
        g = np.where(ground, 0.21 + 0.10 * (1.0 - x), g)
        b = np.where(ground, 0.20 + 0.08 * np.sin(x * 6.0), b)

        arr = (np.stack([r, g, b], axis=-1) * 255.0).astype(np.uint8)
        img = Image.fromarray(arr, mode="RGB")
        draw = ImageDraw.Draw(img)

        # Classic Braun/film calibration swatches along bottom-left
        swatches = [
            (230, 57, 40),
            (242, 169, 59),
            (66, 135, 118),
            (46, 86, 134),
            (244, 242, 236),
            (28, 28, 28),
        ]
        sw_w = max(8, w // 14)
        sw_h = max(6, h // 10)
        x0 = max(14, w // 9)
        y0 = h - sw_h - max(12, h // 7)
        for idx, col in enumerate(swatches):
            sx = x0 + idx * (sw_w + 2)
            draw.rectangle([sx, y0, sx + sw_w, y0 + sw_h], fill=col)

        # Centered geometric subject silhouette for framing check
        cx, cy = w // 2, int(h * 0.44)
        rad = max(10, min(w, h) // 5)
        draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=(248, 248, 246), width=max(1, h // 90))
        inner = max(4, rad // 2)
        draw.ellipse([cx - inner, cy - inner, cx + inner, cy + inner], fill=(230, 57, 40))

        return np.asarray(img, dtype=np.uint8)

    def close(self) -> None:
        if self._picam2 is not None:
            try:
                self._picam2.stop()
                self._picam2.close()
            except Exception:
                pass
            self._picam2 = None
        if self._cv_cap is not None:
            try:
                self._cv_cap.release()
            except Exception:
                pass
            self._cv_cap = None
