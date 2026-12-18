"""Main event loop and state machine for Retro Pi 5 Camera."""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np
from PIL import Image

import config
from camera_manager import CameraManager, _center_crop_and_resize
from display_manager import DisplayManager
from drive_uploader import DriveUploader
from frame_engine import FrameEngine
from input_handler import InputHandler
from preset_engine import Preset, PresetEngine
from ui_renderer import UIRenderer, UIState


def detect_audio_device() -> Optional[str]:
    """Return ALSA plughw:C,D for the connected USB mic (or None if unavailable)."""
    if not config.ENABLE_VIDEO_AUDIO:
        return None
    if config.AUDIO_DEVICE and config.AUDIO_DEVICE != "auto":
        return config.AUDIO_DEVICE
    if shutil.which("arecord") is None:
        return None
    try:
        res = subprocess.run(
            ["arecord", "-l"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        matches = re.findall(
            r"card\s+(\d+):.*?,\s*device\s+(\d+):\s*(.*)",
            res.stdout,
            flags=re.IGNORECASE,
        )
        if not matches:
            return None
        for card, dev, desc in matches:
            if "usb" in desc.lower():
                return f"plughw:{card},{dev}"
        card, dev, _ = matches[0]
        return f"plughw:{card},{dev}"
    except Exception:
        return None


class VideoRecorder:
    """Encodes live video frames via ffmpeg + gap-free USB mic WAV via arecord."""

    def __init__(self, out_path: Path, size: tuple[int, int], raw_yuv420: bool = False) -> None:
        self.out_path = out_path
        self.size = size
        self.raw_yuv420 = raw_yuv420
        self.audio_device = detect_audio_device() if shutil.which("arecord") else None
        self.start_time = time.monotonic()
        self.frame_count = 0
        self._tmp_vid = out_path.with_name(f"{out_path.stem}.vid.mp4")
        self._tmp_wav = out_path.with_name(f"{out_path.stem}.aud.wav")
        self._queue: queue.Queue[Optional[tuple[np.ndarray, Optional[Preset]]]] = queue.Queue(maxsize=4)
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._audio_proc: Optional[subprocess.Popen[bytes]] = None
        self._thread: Optional[threading.Thread] = None
        self._active = False

    def start(self) -> bool:
        if shutil.which("ffmpeg") is None:
            print("[Video] ffmpeg not found; cannot record video.")
            return False
        w, h = self.size
        in_pix_fmt = "yuv420p" if self.raw_yuv420 else "rgb24"
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-thread_queue_size",
            "16",
            "-f",
            "rawvideo",
            "-pix_fmt",
            in_pix_fmt,
            "-s",
            f"{w}x{h}",
            "-use_wallclock_as_timestamps",
            "1",
            "-i",
            "-",
            "-fps_mode",
            "vfr",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-g",
            "30",
            "-pix_fmt",
            "yuv420p",
            str(self._tmp_vid),
        ]
        try:
            self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, bufsize=0)
        except Exception as exc:
            print(f"[Video] Failed to start ffmpeg: {exc}")
            return False

        if self.audio_device:
            try:
                self._audio_proc = subprocess.Popen(
                    [
                        "arecord",
                        "-q",
                        "-D",
                        self.audio_device,
                        "-f",
                        "S16_LE",
                        "-r",
                        str(config.AUDIO_SAMPLE_RATE),
                        "-c",
                        str(config.AUDIO_CHANNELS),
                        "-t",
                        "wav",
                        str(self._tmp_wav),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                )
            except Exception as exc:
                print(f"[Video] Audio capture unavailable ({exc}); recording video only.")
                self._audio_proc = None

        self._active = True
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()
        print(
            f"[Video] Recording started -> {self.out_path.name} "
            f"({w}x{h}, fmt={in_pix_fmt}, audio={self.audio_device if self._audio_proc else 'none'})"
        )
        return True

    def push_frame(self, frame: np.ndarray, preset: Optional[Preset]) -> None:
        if not self._active:
            return
        if self._proc is not None and self._proc.poll() is not None:
            self._active = False
            return
        try:
            self._queue.put_nowait((frame, preset))
        except queue.Full:
            pass

    def _worker(self) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        stdin = self._proc.stdin
        target_w, target_h = self.size
        while True:
            item = self._queue.get()
            if item is None:
                break
            frame, preset = item
            try:
                if self.raw_yuv420 or preset is None:
                    out_arr = frame
                else:
                    if frame.shape[1] != target_w or frame.shape[0] != target_h:
                        frame = _center_crop_and_resize(frame, self.size)
                    out_arr = preset.apply(frame, is_capture=False)
                mv = memoryview(np.ascontiguousarray(out_arr, dtype=np.uint8)).cast("B")
                written = 0
                total = len(mv)
                while written < total:
                    n = stdin.write(mv[written:])
                    if n is None or n <= 0:
                        raise BrokenPipeError("Pipe write returned 0")
                    written += n
                self.frame_count += 1
            except Exception as exc:
                print(f"[Video] Write error: {exc}")
                self._active = False
                break

    def stop(self) -> tuple[Path, int]:
        self._active = False
        while True:
            try:
                self._queue.put_nowait(None)
                break
            except queue.Full:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    pass
        if self._thread is not None:
            self._thread.join(timeout=4.0)
            if self._thread.is_alive() and self._proc is not None:
                self._proc.terminate()
                self._thread.join(timeout=2.0)
                if self._thread.is_alive():
                    self._proc.kill()
                    self._thread.join(timeout=1.0)
        if self._audio_proc is not None:
            try:
                self._audio_proc.send_signal(signal.SIGINT)
                self._audio_proc.wait(timeout=3.0)
            except Exception:
                self._audio_proc.kill()
                self._audio_proc.wait(timeout=2.0)

        if self._proc is not None:
            if self._proc.stdin is not None:
                try:
                    self._proc.stdin.close()
                except Exception:
                    pass
            try:
                self._proc.wait(timeout=8.0)
            except Exception:
                self._proc.kill()
                self._proc.wait(timeout=2.0)

        try:
            has_vid = self._tmp_vid.exists() and self._tmp_vid.stat().st_size > 100
            has_wav = self._tmp_wav.exists() and self._tmp_wav.stat().st_size > 44
            if has_vid and has_wav:
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-loglevel",
                        "error",
                        "-i",
                        str(self._tmp_vid),
                        "-i",
                        str(self._tmp_wav),
                        "-c:v",
                        "copy",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "128k",
                        "-shortest",
                        "-movflags",
                        "+faststart",
                        str(self.out_path),
                    ],
                    check=True,
                )
            elif has_vid:
                os.replace(self._tmp_vid, self.out_path)
        except Exception as exc:
            print(f"[Video] Mux failed ({exc}); saving video stream only.")
            if self._tmp_vid.exists():
                os.replace(self._tmp_vid, self.out_path)
        finally:
            for tmp in (self._tmp_vid, self._tmp_wav):
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass

        print(f"[Video] Saved {self.out_path.name} ({self.frame_count} frames)")
        return self.out_path, self.frame_count


class RetroCameraApp:
    """Coordinates camera capture, preset filtering, UI rendering, and display output."""

    def __init__(self, interactive: bool = True, enable_hdmi: bool = config.ENABLE_HDMI_DISPLAY) -> None:
        config.CAPTURES_DIR.mkdir(parents=True, exist_ok=True)

        self.preset_engine = PresetEngine()
        self.frame_engine = FrameEngine()
        self.camera = CameraManager()
        self.display = DisplayManager(enable_hdmi=enable_hdmi)
        self.renderer = UIRenderer()
        self.input_handler = InputHandler(
            enable_keyboard=interactive,
            enable_gpio=interactive and config.ENABLE_GPIO_BUTTONS,
        )
        self.uploader: Optional[DriveUploader] = DriveUploader() if interactive else None

        self._running = True
        self._preset_idx = 0
        self._minimal_hud = False
        self._show_grid = config.DEFAULT_SHOW_GRID
        self._gallery_mode = False
        self._video_menu_mode = False
        self._video_menu_row = 0
        self._video_quality = config.DEFAULT_VIDEO_QUALITY
        self._video_fps = config.DEFAULT_VIDEO_FPS
        self._video_filter = config.DEFAULT_VIDEO_FILTER
        self._video_stab = config.DEFAULT_VIDEO_STABILIZATION
        self._frame_mode = self.frame_engine.frame_paths[0].name if (config.DEFAULT_FRAMES_ENABLED and self.frame_engine.has_frames) else "off"
        self._frame_select_mode = False
        self._frame_cursor = 0
        self._load_setup_state()
        self._stabilizing = False
        self._stab_thread: Optional[threading.Thread] = None

        self._flash_until = 0.0
        self._saved_until = 0.0
        self._badge_text = "SAVED"
        self._pill_until = 0.0
        self._pill_text: Optional[str] = None

        self._capture_lock = threading.Lock()
        self._capture_busy = False
        self._recorder: Optional[VideoRecorder] = None
        self._gallery_files = self._list_captures()
        self._gallery_idx = max(0, len(self._gallery_files) - 1)
        self._last_capture_path: Optional[Path] = self._gallery_files[-1] if self._gallery_files else None
        self._last_gallery_thumb: Optional[np.ndarray] = None
        self._shots_taken = len(self._gallery_files)

    @staticmethod
    def _list_captures() -> list[Path]:
        if not config.CAPTURES_DIR.exists():
            return []
        return sorted(
            (p for p in config.CAPTURES_DIR.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg"}),
            key=lambda p: p.stat().st_mtime,
        )

    @property
    def _frames_enabled(self) -> bool:
        return self._frame_mode != "off" and self.frame_engine.has_frames

    @_frames_enabled.setter
    def _frames_enabled(self, value: bool) -> None:
        if value and self.frame_engine.has_frames:
            if self._frame_mode == "off":
                self._frame_mode = self.frame_engine.frame_paths[0].name
        else:
            self._frame_mode = "off"

    def _frame_options_count(self) -> int:
        return 1 + self.frame_engine.count

    def _frame_mode_to_cursor(self) -> int:
        if self._frame_mode == "off":
            return 0
        for idx, path in enumerate(self.frame_engine.frame_paths):
            if path.name == self._frame_mode:
                return 1 + idx
        return 0

    def _cursor_to_frame_mode(self, cursor: int) -> str:
        if cursor <= 0 or not self.frame_engine.frame_paths:
            return "off"
        idx = cursor - 1
        if 0 <= idx < len(self.frame_engine.frame_paths):
            return self.frame_engine.frame_paths[idx].name
        return "off"

    def _label_for_cursor(self, cursor: int) -> str:
        if cursor <= 0 or not self.frame_engine.frame_paths:
            return "OFF"
        idx = cursor - 1
        if 0 <= idx < len(self.frame_engine.frame_paths):
            return self.frame_engine.label_for(self.frame_engine.frame_paths[idx])
        return "OFF"

    def _current_frame_label(self) -> str:
        if self._frame_mode == "off":
            return "OFF"
        fp = self.frame_engine.find_by_name(self._frame_mode)
        if fp is not None:
            return self.frame_engine.label_for(fp)
        return "OFF"

    def _load_setup_state(self) -> None:
        if not config.SETUP_STATE_PATH.exists():
            return
        try:
            with config.SETUP_STATE_PATH.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return
            if data.get("video_quality") in config.VIDEO_QUALITY_OPTIONS:
                self._video_quality = data["video_quality"]
            if data.get("video_fps") in config.VIDEO_FPS_OPTIONS:
                self._video_fps = data["video_fps"]
            if isinstance(data.get("video_filter"), bool):
                self._video_filter = data["video_filter"]
            if isinstance(data.get("video_stab"), bool):
                self._video_stab = data["video_stab"]
            if isinstance(data.get("frame_mode"), str):
                mode = data["frame_mode"]
                if mode == "off" or self.frame_engine.find_by_name(mode) is not None:
                    self._frame_mode = mode
                else:
                    self._frame_mode = "off"
            elif isinstance(data.get("frames_enabled"), bool):
                self._frames_enabled = data["frames_enabled"]
        except Exception as exc:
            print(f"[Setup] Failed to load {config.SETUP_STATE_PATH.name}: {exc}")

    def _save_setup_state(self) -> None:
        payload = {
            "video_quality": self._video_quality,
            "video_fps": self._video_fps,
            "video_filter": self._video_filter,
            "video_stab": self._video_stab,
            "frame_mode": self._frame_mode,
            "frames_enabled": self._frames_enabled,
        }
        tmp = config.SETUP_STATE_PATH.with_suffix(".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            tmp.replace(config.SETUP_STATE_PATH)
        except Exception as exc:
            print(f"[Setup] Failed to save {config.SETUP_STATE_PATH.name}: {exc}")

    @property
    def active_preset(self) -> Preset:
        return self.preset_engine.presets[self._preset_idx]

    def _build_ui_state(self, now: float) -> UIState:
        shots_remaining = max(0, config.SHOT_COUNTER_MAX - self._shots_taken)
        if self._gallery_files and 0 <= self._gallery_idx < len(self._gallery_files):
            gallery_label = f"{self._gallery_idx + 1}/{len(self._gallery_files)}"
        else:
            gallery_label = "EMPTY"
        is_rec = self._recorder is not None
        rec_elapsed = (now - self._recorder.start_time) if self._recorder is not None else 0.0
        return UIState(
            preset_name=self.active_preset.name,
            preset_index=self._preset_idx,
            preset_count=len(self.preset_engine.presets),
            shots_remaining=shots_remaining,
            minimal_hud=self._minimal_hud,
            show_grid=self._show_grid,
            gallery_mode=self._gallery_mode,
            gallery_label=gallery_label,
            shutter_flash=now < self._flash_until,
            saved_badge=now < self._saved_until,
            badge_text=self._badge_text,
            preset_pill=self._pill_text if now < self._pill_until else None,
            is_recording=is_rec,
            record_elapsed=rec_elapsed,
            video_menu_mode=self._video_menu_mode,
            video_menu_row=self._video_menu_row,
            video_quality=self._video_quality,
            video_fps=self._video_fps,
            video_filter=self._video_filter,
            video_stab=self._video_stab,
            is_stabilizing=self._stabilizing,
            frames_enabled=self._frames_enabled,
            frames_count=self.frame_engine.count,
            frames_label=self._current_frame_label(),
            frame_select_mode=self._frame_select_mode,
            frame_select_label=self._label_for_cursor(self._frame_cursor),
            frame_select_index=self._frame_cursor,
            frame_select_total=self._frame_options_count(),
        )

    @staticmethod
    def _fit_gallery_thumb(rgb: np.ndarray, size: tuple[int, int]) -> np.ndarray:
        """Cover-fit landscape captures and contain-fit portrait framed captures for gallery."""
        h, w = rgb.shape[:2]
        tw, th = size
        if h <= w:
            return _center_crop_and_resize(rgb, size)
        scale = min(tw / w, th / h)
        rw, rh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
        resized = Image.fromarray(rgb, mode="RGB").resize((rw, rh), Image.Resampling.BILINEAR)
        canvas = Image.new("RGB", (tw, th), config.COLOR_CANVAS)
        canvas.paste(resized, ((tw - rw) // 2, (th - rh) // 2))
        return np.asarray(canvas, dtype=np.uint8)

    def _load_gallery_thumbnail(self) -> np.ndarray:
        if self._last_gallery_thumb is not None:
            return self._last_gallery_thumb
        if self._last_capture_path is not None and self._last_capture_path.exists():
            try:
                with Image.open(self._last_capture_path) as img:
                    rgb = np.asarray(img.convert("RGB"), dtype=np.uint8)
                self._last_gallery_thumb = self._fit_gallery_thumb(rgb, config.VIEWFINDER_SIZE)
                return self._last_gallery_thumb
            except Exception:
                pass
        # Empty gallery placeholder
        w, h = config.VIEWFINDER_SIZE
        blank = np.full((h, w, 3), config.COLOR_CANVAS, dtype=np.uint8)
        return blank

    def _trigger_shutter(self) -> None:
        with self._capture_lock:
            if self._capture_busy:
                return
            self._capture_busy = True

        now = time.monotonic()
        shutter_wall_ts = time.time()
        self._flash_until = now + config.SHUTTER_FLASH_DURATION
        preset = self.active_preset
        frame_mode = self._frame_mode
        apply_frame = (frame_mode != "off") and self.frame_engine.has_frames

        def _worker() -> None:
            try:
                raw_full = self.camera.capture_full_res()
                filtered_full = preset.apply(raw_full, is_capture=True)

                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                safe_name = "".join(
                    c if c.isalnum() or c in ("-", "_") else "_"
                    for c in preset.name.lower()
                ).strip("_") or "preset"
                out_path = config.CAPTURES_DIR / f"IMG_{stamp}_{safe_name}.jpg"

                Image.fromarray(filtered_full, mode="RGB").save(
                    out_path,
                    format="JPEG",
                    quality=config.CAPTURE_JPEG_QUALITY,
                )
                print(f"[Capture] Saved original {out_path.name}")
                if self.uploader is not None:
                    self.uploader.notify_capture(out_path, captured_at=shutter_wall_ts)

                display_rgb = filtered_full
                display_path = out_path
                badge_text = "SAVED"

                if apply_frame:
                    chosen_path = self.frame_engine.find_by_name(frame_mode)
                    if chosen_path is not None:
                        framed_rgb = self.frame_engine.apply_frame(filtered_full, chosen_path)
                        if framed_rgb is not None:
                            frame_name = chosen_path.name
                            framed_path = config.CAPTURES_DIR / f"IMG_{stamp}_{safe_name}_framed.jpg"
                            Image.fromarray(framed_rgb, mode="RGB").save(
                                framed_path,
                                format="JPEG",
                                quality=config.CAPTURE_JPEG_QUALITY,
                            )
                            display_rgb = framed_rgb
                            display_path = framed_path
                            badge_text = "FRAMED"
                            print(f"[Capture] Saved framed {framed_path.name} (frame={frame_name})")
                            if self.uploader is not None:
                                self.uploader.notify_capture(framed_path, captured_at=shutter_wall_ts)

                self._last_capture_path = display_path
                self._last_gallery_thumb = self._fit_gallery_thumb(
                    display_rgb,
                    config.VIEWFINDER_SIZE,
                )
                self._shots_taken += 1
                self._badge_text = badge_text
                self._saved_until = time.monotonic() + config.SAVED_BADGE_DURATION
            except Exception as exc:
                print(f"[Capture] Failed: {exc}")
            finally:
                with self._capture_lock:
                    self._capture_busy = False

        threading.Thread(target=_worker, daemon=True).start()

    def _video_target_size(self) -> tuple[int, int]:
        return (1920, 1080) if self._video_quality == "1080P" else (1280, 720)

    def _effective_video_filter(self) -> bool:
        return self._video_filter and (self.active_preset.source_type != "raw")

    def _apply_video_stream_settings(self) -> None:
        vid_size = self._video_target_size()
        if self._effective_video_filter():
            self.camera.reconfigure_stream(
                main_size=config.CAPTURE_STREAM_SIZE,
                main_format="BGR888",
                fps=float(self._video_fps),
            )
        else:
            self.camera.reconfigure_stream(
                main_size=vid_size,
                main_format="YUV420",
                fps=float(self._video_fps),
            )

    def _cycle_video_menu_value(self) -> None:
        if self._video_menu_row == 0:
            self._frame_select_mode = True
            self._frame_cursor = self._frame_mode_to_cursor()
            return
        if self._video_menu_row == 1:
            opts = config.VIDEO_QUALITY_OPTIONS
            self._video_quality = opts[(opts.index(self._video_quality) + 1) % len(opts)]
        elif self._video_menu_row == 2:
            opts = config.VIDEO_FPS_OPTIONS
            self._video_fps = opts[(opts.index(self._video_fps) + 1) % len(opts)]
        elif self._video_menu_row == 3:
            self._video_filter = not self._video_filter
        elif self._video_menu_row == 4:
            self._video_stab = not self._video_stab
        self._save_setup_state()
        print(
            f"[Setup] quality={self._video_quality} fps={self._video_fps} "
            f"filter={'ON' if self._video_filter else 'OFF'} "
            f"stab={'ON' if self._video_stab else 'OFF'} "
            f"frames={self._current_frame_label()}"
        )

    def _start_recording(self) -> None:
        if self._recorder is not None or self._gallery_mode or self._video_menu_mode:
            return
        self._apply_video_stream_settings()
        use_filter = self._effective_video_filter()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if use_filter:
            safe_name = "".join(
                c if c.isalnum() or c in ("-", "_") else "_"
                for c in self.active_preset.name.lower()
            ).strip("_") or "preset"
        elif self._video_filter:
            safe_name = "raw"
        else:
            safe_name = "nofilter"
        out_path = config.CAPTURES_DIR / f"VID_{stamp}_{self._video_quality.lower()}_{safe_name}.mp4"
        use_raw_yuv = (not use_filter) and (self.camera.backend == "picamera2")
        recorder = VideoRecorder(
            out_path=out_path,
            size=self._video_target_size(),
            raw_yuv420=use_raw_yuv,
        )
        if recorder.start():
            self._recorder = recorder
            if self.uploader is not None:
                self.uploader.mark_active_file(out_path, active=True)

    def _stabilize_video_async(self, video_path: Path) -> None:
        """Run 2-pass ffmpeg vidstab EIS in a background thread and replace MP4 atomically."""
        if shutil.which("ffmpeg") is None or not video_path.exists():
            return
        self._stabilizing = True

        def _worker() -> None:
            trf_path = video_path.with_suffix(".trf")
            tmp_mp4 = video_path.with_name(f"{video_path.stem}.stab.mp4")
            try:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-i", str(video_path),
                        "-vf", f"vidstabdetect=shakiness=6:accuracy=9:result={trf_path}",
                        "-f", "null", "-",
                    ],
                    check=True,
                )
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-i", str(video_path),
                        "-vf", f"vidstabtransform=smoothing=12:zoom=4:optzoom=1:input={trf_path}",
                        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                        "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart",
                        str(tmp_mp4),
                    ],
                    check=True,
                )
                if tmp_mp4.exists() and tmp_mp4.stat().st_size > 1024:
                    os.replace(tmp_mp4, video_path)
                    self._badge_text = "STAB SAVED"
                    self._saved_until = time.monotonic() + config.SAVED_BADGE_DURATION
                    print(f"[Video] Stabilized {video_path.name}")
            except Exception as exc:
                print(f"[Video] Stabilization failed ({exc}); kept original clip.")
            finally:
                for tmp in (trf_path, tmp_mp4):
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
                self._stabilizing = False
                if self.uploader is not None:
                    self.uploader.notify_capture(video_path, captured_at=time.time())

        t = threading.Thread(target=_worker, daemon=True)
        self._stab_thread = t
        t.start()

    def _stop_recording(self) -> None:
        if self._recorder is None:
            return
        recorder = self._recorder
        self._recorder = None
        out_path, frame_count = recorder.stop()
        stop_wall_ts = time.time()
        self._badge_text = "REC SAVED"
        self._saved_until = time.monotonic() + config.SAVED_BADGE_DURATION
        if self._video_stab and frame_count >= 5:
            self._stabilize_video_async(out_path)
        elif self.uploader is not None:
            self.uploader.notify_capture(out_path, captured_at=stop_wall_ts)

    def _handle_action(self, action: str) -> None:
        now = time.monotonic()
        total = len(self.preset_engine.presets)

        if action == "quit":
            self._running = False
            return

        if action == "open_frame_picker":
            if self._recorder is not None or self._gallery_mode:
                return
            self._video_menu_mode = True
            self._video_menu_row = 0
            self._frame_select_mode = True
            self._frame_cursor = self._frame_mode_to_cursor()
            print(f"[Setup] Opened frame picker (current={self._current_frame_label()})")
            return

        if action in ("gallery_hold", "toggle_video_menu"):
            if self._recorder is not None:
                self._stop_recording()
            if self._video_menu_mode:
                if self._frame_select_mode:
                    self._frame_mode = self._cursor_to_frame_mode(self._frame_cursor)
                    self._save_setup_state()
                    self._frame_select_mode = False
                self._video_menu_mode = False
                self._apply_video_stream_settings()
                self._pill_text = f"FRAME: {self._current_frame_label()}"
                self._pill_until = now + 0.8
            else:
                self._gallery_mode = False
                self._video_menu_mode = True
                self._frame_select_mode = False
                self._video_menu_row = 0
                print(f"[Setup] Opened (frames={self._current_frame_label()})")
            return

        if self._video_menu_mode:
            if self._frame_select_mode:
                total_frames = self._frame_options_count()
                if action == "next_preset":
                    self._frame_cursor = (self._frame_cursor + 1) % total_frames
                elif action == "prev_preset":
                    self._frame_cursor = (self._frame_cursor - 1) % total_frames
                elif action == "shutter":
                    self._frame_mode = self._cursor_to_frame_mode(self._frame_cursor)
                    self._save_setup_state()
                    self._frame_select_mode = False
                    self._video_menu_mode = False
                    self._apply_video_stream_settings()
                    self._pill_text = f"FRAME: {self._current_frame_label()}"
                    self._pill_until = now + 0.8
                    print(f"[Setup] Selected frame -> {self._current_frame_label()} ({self._frame_mode})")
                elif action == "toggle_gallery":
                    self._frame_mode = self._cursor_to_frame_mode(self._frame_cursor)
                    self._save_setup_state()
                    self._frame_select_mode = False
                return

            if action == "next_preset":
                self._video_menu_row = (self._video_menu_row + 1) % 5
            elif action == "prev_preset":
                self._video_menu_row = (self._video_menu_row - 1) % 5
            elif action == "shutter":
                self._cycle_video_menu_value()
            elif action == "toggle_gallery":
                self._video_menu_mode = False
                self._apply_video_stream_settings()
                self._pill_text = f"FRAME: {self._current_frame_label()}"
                self._pill_until = now + 0.8
            return

        if action == "toggle_gallery":
            if self._recorder is not None:
                self._stop_recording()
            self._gallery_mode = not self._gallery_mode
            if self._gallery_mode:
                self._gallery_files = self._list_captures()
                self._gallery_idx = max(0, len(self._gallery_files) - 1)
                self._last_capture_path = self._gallery_files[self._gallery_idx] if self._gallery_files else None
                self._last_gallery_thumb = None
        elif action == "shutter_hold":
            if self._recorder is None and not self._gallery_mode:
                self._start_recording()
        elif action == "toggle_record":
            if self._recorder is not None:
                self._stop_recording()
            else:
                self._start_recording()
        elif action == "shutter":
            if self._recorder is not None:
                self._stop_recording()
            elif self._gallery_mode:
                self._gallery_mode = False
            else:
                self._trigger_shutter()
        elif action == "next_preset":
            if self._gallery_mode and self._gallery_files:
                self._gallery_idx = (self._gallery_idx + 1) % len(self._gallery_files)
                self._last_capture_path = self._gallery_files[self._gallery_idx]
                self._last_gallery_thumb = None
            elif not self._gallery_mode:
                self._preset_idx = (self._preset_idx + 1) % total
                self._pill_text = self.active_preset.name
                self._pill_until = now + config.PRESET_PILL_DURATION
        elif action == "prev_preset":
            if self._gallery_mode and self._gallery_files:
                self._gallery_idx = (self._gallery_idx - 1) % len(self._gallery_files)
                self._last_capture_path = self._gallery_files[self._gallery_idx]
                self._last_gallery_thumb = None
            elif not self._gallery_mode:
                self._preset_idx = (self._preset_idx - 1) % total
                self._pill_text = self.active_preset.name
                self._pill_until = now + config.PRESET_PILL_DURATION
        elif action == "toggle_hud":
            self._minimal_hud = not self._minimal_hud
        elif action == "toggle_grid":
            self._show_grid = not self._show_grid

    def render_debug_preview(self, preset_index: int = 0) -> Path:
        """Render one frame using the configured preset, push to ST7735, and save PNG."""
        if 0 <= preset_index < len(self.preset_engine.presets):
            self._preset_idx = preset_index

        raw_vf = self.camera.get_preview_frame(config.VIEWFINDER_SIZE)
        filtered_vf = self.active_preset.apply(raw_vf, is_capture=False)
        state = self._build_ui_state(time.monotonic())
        canvas = self.renderer.render_frame(filtered_vf, state)

        self.display.show(canvas, sync_spi=True)
        canvas.save(config.DEBUG_PREVIEW_PATH, format="PNG")
        print(
            f"[Preview] Saved {config.DEBUG_PREVIEW_PATH} "
            f"(preset='{self.active_preset.name}', camera={self.camera.backend}, "
            f"display_hw={self.display.hardware_ready})"
        )
        return config.DEBUG_PREVIEW_PATH

    def run(self) -> None:
        print(
            f"[RetroPiCam] Loaded {len(self.preset_engine.presets)} presets: "
            + ", ".join(p.name for p in self.preset_engine.presets)
        )
        print(f"[RetroPiCam] Loaded {self.frame_engine.count} frames from {config.FRAMES_DIR}")
        print("[RetroPiCam] Controls: SPACE/ENTER=Capture | v/Hold Shutter=Video | s/Hold Gallery=Setup | LEFT/RIGHT(a/d)=Preset | m=HUD | t=Grid | g=Gallery | q=Quit")

        # Boot splash (1.2s)
        splash = self.renderer.render_boot_splash()
        self.display.show(splash)
        splash_end = time.monotonic() + config.BOOT_SPLASH_DURATION
        while self._running and time.monotonic() < splash_end:
            for act in self.input_handler.poll_events() + self.display.poll_hdmi_events():
                if act == "quit":
                    self._running = False
            time.sleep(0.03)

        last_display_t = 0.0
        while self._running:
            t0 = time.monotonic()

            for act in self.input_handler.poll_events() + self.display.poll_hdmi_events():
                self._handle_action(act)
                if not self._running:
                    break
            if not self._running:
                break

            if self._recorder is not None and not self._recorder._active:
                self._stop_recording()

            now_pre = time.monotonic()
            need_display = self._recorder is None or (now_pre - last_display_t) >= 0.10
            vf_rgb: Optional[np.ndarray] = None

            if self._video_menu_mode and self._frame_select_mode:
                raw_vf = self.camera.get_preview_frame(config.VIEWFINDER_SIZE)
                filtered_vf = self.active_preset.apply(raw_vf, is_capture=False)
                if self._frame_cursor >= 1 and (self._frame_cursor - 1) < len(self.frame_engine.frame_paths):
                    fp = self.frame_engine.frame_paths[self._frame_cursor - 1]
                    framed_vf = self.frame_engine.render_preview_thumbnail(
                        filtered_vf,
                        fp,
                        config.VIEWFINDER_SIZE,
                    )
                    vf_rgb = framed_vf if framed_vf is not None else filtered_vf
                else:
                    vf_rgb = filtered_vf
            elif self._video_menu_mode:
                vf_rgb = np.zeros((config.VIEWFINDER_SIZE[1], config.VIEWFINDER_SIZE[0], 3), dtype=np.uint8)
            elif self._gallery_mode:
                vf_rgb = self._load_gallery_thumbnail()
            else:
                vid_size = self._video_target_size() if self._recorder is not None else None
                raw_vf, raw_vid = self.camera.get_dual_frames(
                    vf_size=config.VIEWFINDER_SIZE,
                    video_size=vid_size,
                    need_vf=need_display,
                )
                preset = self.active_preset
                if need_display and raw_vf is not None:
                    vf_rgb = preset.apply(raw_vf, is_capture=False)
                    if self._recorder is None and self._frame_mode != "off":
                        fp = self.frame_engine.find_by_name(self._frame_mode)
                        if fp is not None:
                            framed_vf = self.frame_engine.render_preview_thumbnail(
                                vf_rgb,
                                fp,
                                config.VIEWFINDER_SIZE,
                            )
                            if framed_vf is not None:
                                vf_rgb = framed_vf
                if self._recorder is not None and raw_vid is not None:
                    rec_preset = preset if self._effective_video_filter() else None
                    self._recorder.push_frame(raw_vid, rec_preset)

            if need_display and vf_rgb is not None:
                now_disp = time.monotonic()
                canvas = self.renderer.render_frame(vf_rgb, self._build_ui_state(now_disp))
                self.display.show(canvas, sync_spi=False)
                last_display_t = now_disp

            active_fps = max(config.TARGET_FPS, self._video_fps) if self._recorder is not None else config.TARGET_FPS
            frame_interval = 1.0 / max(1, active_fps)
            elapsed = time.monotonic() - t0
            sleep_for = frame_interval - elapsed
            if sleep_for > 0:
                time.sleep(sleep_for)

    def close(self) -> None:
        if self._recorder is not None:
            self._stop_recording()
        if self._stab_thread is not None and self._stab_thread.is_alive():
            self._stab_thread.join(timeout=15.0)
        if self.uploader is not None:
            self.uploader.close()
        self.input_handler.close()
        self.display.close()
        self.camera.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Retro Pi 5 Camera (1.8\" ST7735)")
    parser.add_argument(
        "--render-preview",
        action="store_true",
        help="Render a single test frame to the display and save debug_ui_preview.png, then exit.",
    )
    parser.add_argument(
        "--preset",
        type=int,
        default=1,
        help="Preset index to use with --render-preview (default: 1, first discovered LUT).",
    )
    parser.add_argument(
        "--no-hdmi",
        action="store_true",
        help="Disable HDMI pygame display mirror.",
    )
    args = parser.parse_args()

    enable_hdmi = False if (args.render_preview or args.no_hdmi) else config.ENABLE_HDMI_DISPLAY
    app = RetroCameraApp(interactive=not args.render_preview, enable_hdmi=enable_hdmi)

    def _sig_handler(_signum, _frame) -> None:
        app._running = False

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    try:
        if args.render_preview:
            app.render_debug_preview(preset_index=args.preset)
        else:
            app.run()
    finally:
        app.close()


if __name__ == "__main__":
    main()
