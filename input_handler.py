"""Non-blocking dual-mode input handler (SSH keyboard + Pi 5 GPIO buttons)."""

from __future__ import annotations

import queue
import select
import sys
import threading
from typing import List, Optional

import config

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - non-POSIX fallback
    termios = None
    tty = None


class InputHandler:
    """Collects non-blocking keyboard events over SSH and optional GPIO buttons."""

    def __init__(self, enable_keyboard: bool = True, enable_gpio: bool = config.ENABLE_GPIO_BUTTONS) -> None:
        self._events: queue.Queue[str] = queue.Queue()
        self._stop_event = threading.Event()
        self._stdin_fd: Optional[int] = None
        self._orig_termios = None
        self._kb_thread: Optional[threading.Thread] = None
        self._buttons: List[object] = []

        if enable_keyboard:
            self._init_keyboard()
        if enable_gpio:
            self._init_gpio()

    def _init_keyboard(self) -> None:
        if termios is None or tty is None or not sys.stdin.isatty():
            return
        try:
            fd = sys.stdin.fileno()
            self._orig_termios = termios.tcgetattr(fd)
            tty.setcbreak(fd)
            self._stdin_fd = fd
            self._kb_thread = threading.Thread(target=self._keyboard_loop, daemon=True)
            self._kb_thread.start()
        except Exception as exc:
            print(f"[InputHandler] Keyboard cbreak init skipped: {exc}")
            self._stdin_fd = None

    def _init_gpio(self) -> None:
        try:
            from gpiozero import Button  # type: ignore

            self._shutter_held = False
            shutter_btn = Button(
                config.BUTTON_SHUTTER_PIN,
                pull_up=True,
                bounce_time=config.BUTTON_BOUNCE_TIME,
                hold_time=config.SHUTTER_HOLD_TIME,
                hold_repeat=False,
            )

            def _on_shutter_press() -> None:
                self._shutter_held = False

            def _on_shutter_hold() -> None:
                self._shutter_held = True
                print(f"[InputHandler] GPIO{config.BUTTON_SHUTTER_PIN} -> shutter_hold")
                self._events.put("shutter_hold")

            def _on_shutter_release() -> None:
                if not self._shutter_held:
                    print(f"[InputHandler] GPIO{config.BUTTON_SHUTTER_PIN} -> shutter")
                    self._events.put("shutter")
                self._shutter_held = False

            shutter_btn.when_pressed = _on_shutter_press
            shutter_btn.when_held = _on_shutter_hold
            shutter_btn.when_released = _on_shutter_release
            self._buttons.append(shutter_btn)

            self._next_held = False
            next_btn = Button(
                config.BUTTON_NEXT_PRESET_PIN,
                pull_up=True,
                bounce_time=config.BUTTON_BOUNCE_TIME,
                hold_time=config.GALLERY_HOLD_TIME,
                hold_repeat=False,
            )

            def _on_next_press() -> None:
                self._next_held = False

            def _on_next_hold() -> None:
                self._next_held = True
                print(f"[InputHandler] GPIO{config.BUTTON_NEXT_PRESET_PIN} -> open_frame_picker")
                self._events.put("open_frame_picker")

            def _on_next_release() -> None:
                if not self._next_held:
                    print(f"[InputHandler] GPIO{config.BUTTON_NEXT_PRESET_PIN} -> next_preset")
                    self._events.put("next_preset")
                self._next_held = False

            next_btn.when_pressed = _on_next_press
            next_btn.when_held = _on_next_hold
            next_btn.when_released = _on_next_release
            self._buttons.append(next_btn)

            prev_btn = Button(
                config.BUTTON_PREV_PRESET_PIN,
                pull_up=True,
                bounce_time=config.BUTTON_BOUNCE_TIME,
            )

            def _on_prev_press() -> None:
                print(f"[InputHandler] GPIO{config.BUTTON_PREV_PRESET_PIN} -> prev_preset")
                self._events.put("prev_preset")

            prev_btn.when_pressed = _on_prev_press
            self._buttons.append(prev_btn)

            self._gallery_held = False
            gallery_btn = Button(
                config.BUTTON_GALLERY_PIN,
                pull_up=True,
                bounce_time=config.BUTTON_BOUNCE_TIME,
                hold_time=config.GALLERY_HOLD_TIME,
                hold_repeat=False,
            )

            def _on_gallery_press() -> None:
                self._gallery_held = False

            def _on_gallery_hold() -> None:
                self._gallery_held = True
                print(f"[InputHandler] GPIO{config.BUTTON_GALLERY_PIN} -> gallery_hold")
                self._events.put("gallery_hold")

            def _on_gallery_release() -> None:
                if not self._gallery_held:
                    print(f"[InputHandler] GPIO{config.BUTTON_GALLERY_PIN} -> toggle_gallery")
                    self._events.put("toggle_gallery")
                self._gallery_held = False

            gallery_btn.when_pressed = _on_gallery_press
            gallery_btn.when_held = _on_gallery_hold
            gallery_btn.when_released = _on_gallery_release
            self._buttons.append(gallery_btn)

            print(
                f"[InputHandler] GPIO buttons active "
                f"(Shutter=GPIO{config.BUTTON_SHUTTER_PIN}[hold={config.SHUTTER_HOLD_TIME}s], "
                f"Next=GPIO{config.BUTTON_NEXT_PRESET_PIN}, "
                f"Prev=GPIO{config.BUTTON_PREV_PRESET_PIN}, "
                f"Gallery=GPIO{config.BUTTON_GALLERY_PIN}[hold={config.GALLERY_HOLD_TIME}s])"
            )
        except Exception as exc:
            print(f"[InputHandler] GPIO buttons unavailable ({exc}); keyboard mode active.")

    def _keyboard_loop(self) -> None:
        if self._stdin_fd is None:
            return
        while not self._stop_event.is_set():
            try:
                readable, _, _ = select.select([sys.stdin], [], [], 0.05)
                if not readable:
                    continue
                ch = sys.stdin.read(1)
                if not ch:
                    continue
                if ch == "\x1b":
                    # Check for ANSI arrow key sequence (\x1b[C / \x1b[D)
                    r2, _, _ = select.select([sys.stdin], [], [], 0.02)
                    if r2:
                        seq = sys.stdin.read(2)
                        if seq == "[C":
                            self._events.put("next_preset")
                        elif seq == "[D":
                            self._events.put("prev_preset")
                    continue

                if ch in (" ", "\r", "\n"):
                    self._events.put("shutter")
                elif ch in ("d", "D"):
                    self._events.put("next_preset")
                elif ch in ("a", "A"):
                    self._events.put("prev_preset")
                elif ch in ("m", "M"):
                    self._events.put("toggle_hud")
                elif ch in ("t", "T"):
                    self._events.put("toggle_grid")
                elif ch in ("g", "G"):
                    self._events.put("toggle_gallery")
                elif ch in ("s", "S"):
                    self._events.put("toggle_video_menu")
                elif ch in ("f", "F"):
                    self._events.put("open_frame_picker")
                elif ch in ("v", "V"):
                    self._events.put("toggle_record")
                elif ch in ("q", "Q", "\x03"):
                    self._events.put("quit")
            except Exception:
                break

    def poll_events(self) -> List[str]:
        """Drain and return all pending input action strings."""
        actions: List[str] = []
        while True:
            try:
                actions.append(self._events.get_nowait())
            except queue.Empty:
                break
        return actions

    def close(self) -> None:
        self._stop_event.set()
        if self._kb_thread is not None and self._kb_thread.is_alive():
            self._kb_thread.join(timeout=0.2)
        if self._stdin_fd is not None and self._orig_termios is not None and termios is not None:
            try:
                termios.tcsetattr(self._stdin_fd, termios.TCSADRAIN, self._orig_termios)
            except Exception:
                pass
            self._stdin_fd = None
        for btn in self._buttons:
            try:
                btn.close()
            except Exception:
                pass
        self._buttons.clear()
