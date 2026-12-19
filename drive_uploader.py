"""Silent background Google Drive uploader with LIFO fast photo lane, rclone rcd, and latency tracking."""

from __future__ import annotations

import json
import mimetypes
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Deque, Dict, List, Optional, Tuple

import requests

import config


_VALID_MEDIA_EXTS = {".jpg", ".jpeg", ".mp4"}
_PHOTO_EXTS = {".jpg", ".jpeg"}
_TEMP_SUFFIXES = (".vid.mp4", ".stab.mp4", ".aud.wav", ".trf")


def _is_final_media_file(path: Path) -> bool:
    if not path.is_file():
        return False
    name_lower = path.name.lower()
    if any(name_lower.endswith(suffix) for suffix in _TEMP_SUFFIXES):
        return False
    return path.suffix.lower() in _VALID_MEDIA_EXTS


def _is_photo_file(path: Path) -> bool:
    return path.suffix.lower() in _PHOTO_EXTS


class DriveUploader:
    """Uploads captured photos/videos silently via persistent rclone rcd + dual-lane LIFO queue."""

    def __init__(
        self,
        captures_dir: Path = config.CAPTURES_DIR,
        folder_id: str = config.DRIVE_FOLDER_ID,
        state_path: Path = config.DRIVE_STATE_PATH,
        token_path: Path = config.DRIVE_TOKEN_PATH,
        rclone_remote: str = config.DRIVE_RCLONE_REMOTE,
        rcd_port: int = config.DRIVE_RCD_PORT,
        max_workers: int = config.DRIVE_MAX_WORKERS,
    ) -> None:
        self.captures_dir = Path(captures_dir)
        self.folder_id = folder_id
        self.state_path = Path(state_path)
        self.token_path = Path(token_path)
        self.rclone_remote = rclone_remote
        self.rcd_port = int(rcd_port)
        self.max_workers = max(1, int(max_workers))

        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._photo_wakeup = threading.Event()
        self._stop = False
        self._state: Dict[str, object] = self._load_state()
        self._active_paths: set[str] = set()
        self._in_flight: set[str] = set()
        self._priority_names: Deque[str] = deque()
        self._capture_meta: Dict[str, Tuple[float, float]] = {}

        self._access_token: Optional[str] = None
        self._token_expiry: float = 0.0
        self._rcd_lock = threading.Lock()
        self._rcd_proc: Optional[subprocess.Popen[bytes]] = None
        self._rcd_ready = False
        self._rcd_disabled_until = 0.0
        self._tls = threading.local()
        self._threads: List[threading.Thread] = []

        if config.ENABLE_DRIVE_UPLOAD:
            self._start_workers()

    def _get_session(self) -> requests.Session:
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            self._tls.session = sess
        return sess

    def _load_state(self) -> Dict[str, object]:
        if self.state_path.exists():
            try:
                with self.state_path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict) and isinstance(data.get("uploaded"), dict):
                    return data
            except Exception:
                pass
        return {"uploaded": {}, "last_upload_at": None}

    def _save_state(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(self._state, fh, indent=2)
            tmp.replace(self.state_path)
        except Exception as exc:
            print(f"[DriveUploader] Failed to save state: {exc}")

    def mark_active_file(self, path: Optional[Path], active: bool) -> None:
        """Prevent uploading a video file before recording/stabilization finishes."""
        if path is None:
            return
        with self._lock:
            key = str(path.resolve())
            if active:
                self._active_paths.add(key)
            else:
                self._active_paths.discard(key)

    def notify_capture(self, path: Path, captured_at: Optional[float] = None) -> None:
        """Wake uploader immediately after a photo or video is finalized."""
        ready_at = time.time()
        if captured_at is None:
            try:
                captured_at = path.stat().st_mtime
            except OSError:
                captured_at = ready_at
        self.mark_active_file(path, active=False)
        with self._lock:
            self._capture_meta[path.name] = (float(captured_at), float(ready_at))
            try:
                self._priority_names.remove(path.name)
            except ValueError:
                pass
            self._priority_names.append(path.name)
        if _is_photo_file(path):
            self._photo_wakeup.set()
        self._wakeup.set()

    def _detect_backend(self) -> Optional[str]:
        if shutil.which("rclone") is not None:
            try:
                res = subprocess.run(
                    ["rclone", "listremotes"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                target = f"{self.rclone_remote}:"
                if any(line.strip() == target for line in res.stdout.splitlines()):
                    return "rclone"
            except Exception:
                pass
        if self.token_path.exists():
            return "oauth"
        return None

    def _start_workers(self) -> None:
        backend = self._detect_backend()
        if backend:
            if backend == "rclone":
                self._ensure_rcd()
            print(
                f"[DriveUploader] Background sync enabled "
                f"(backend={backend}, rcd={self._rcd_ready}, lanes={self.max_workers}, folder={self.folder_id})"
            )
        else:
            print(
                "[DriveUploader] No Drive credentials configured yet "
                f"(configure rclone remote '{self.rclone_remote}:' or {self.token_path.name}). "
                "Captures will sync once configured."
            )

        if self.max_workers >= 2:
            t_photo = threading.Thread(target=self._worker_loop, args=(True,), daemon=True)
            t_backlog = threading.Thread(target=self._worker_loop, args=(False,), daemon=True)
            self._threads = [t_photo, t_backlog]
        else:
            t_main = threading.Thread(target=self._worker_loop, args=(False,), daemon=True)
            self._threads = [t_main]

        for t in self._threads:
            t.start()
        self._photo_wakeup.set()
        self._wakeup.set()

    def _ensure_rcd(self) -> bool:
        """Start or verify persistent local rclone rcd daemon for zero-startup uploads."""
        if self.rcd_port <= 0 or shutil.which("rclone") is None:
            return False
        now = time.monotonic()
        with self._rcd_lock:
            if now < self._rcd_disabled_until:
                return False
            if self._rcd_proc is not None and self._rcd_proc.poll() is None and self._rcd_ready:
                return True
            self._stop_rcd_locked()
            cmd = [
                "rclone",
                "rcd",
                f"--rc-addr=127.0.0.1:{self.rcd_port}",
                "--rc-no-auth",
                "--no-traverse",
                "--no-check-dest",
                f"--drive-root-folder-id={self.folder_id}",
                "--contimeout=10s",
                "--timeout=45s",
                "--retries=2",
                "--low-level-retries=5",
            ]
            try:
                self._rcd_proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as exc:
                print(f"[DriveUploader] rclone rcd start failed ({exc}); using copyto fallback.")
                self._rcd_disabled_until = time.monotonic() + 60.0
                return False

            sess = self._get_session()
            url = f"http://127.0.0.1:{self.rcd_port}/rc/noop"
            for _ in range(30):
                if self._rcd_proc.poll() is not None:
                    break
                try:
                    resp = sess.post(url, json={}, timeout=0.5)
                    if resp.status_code == 200:
                        self._rcd_ready = True
                        return True
                except Exception:
                    time.sleep(0.1)

            self._stop_rcd_locked()
            self._rcd_disabled_until = time.monotonic() + 60.0
            print("[DriveUploader] rclone rcd did not respond; using copyto fallback.")
            return False

    def _stop_rcd_locked(self) -> None:
        self._rcd_ready = False
        proc = self._rcd_proc
        self._rcd_proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _pending_files(self) -> List[Path]:
        if not self.captures_dir.exists():
            return []
        with self._lock:
            uploaded: Dict[str, object] = self._state.get("uploaded", {})  # type: ignore[assignment]
            active = set(self._active_paths)
            in_flight = set(self._in_flight)

        candidates = sorted(
            (p for p in self.captures_dir.iterdir() if _is_final_media_file(p)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        pending: List[Path] = []
        for path in candidates:
            if str(path.resolve()) in active or path.name in in_flight:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size <= 0:
                continue
            prev = uploaded.get(path.name)
            if isinstance(prev, dict) and prev.get("size") == size:
                continue
            pending.append(path)
        return pending

    def _next_pending_file(self, photos_only: bool = False) -> Optional[Path]:
        """Atomically claim newest eligible file (LIFO priority, photos ahead of videos)."""
        pending = self._pending_files()
        if not pending:
            with self._lock:
                if not self._in_flight:
                    self._priority_names.clear()
            return None

        by_name = {p.name: p for p in pending}
        with self._lock:
            # 1. Serve newest priority shots first (LIFO from right of deque)
            for name in reversed(self._priority_names):
                cand = by_name.get(name)
                if cand is None or cand.name in self._in_flight:
                    continue
                if photos_only and not _is_photo_file(cand):
                    continue
                try:
                    self._priority_names.remove(name)
                except ValueError:
                    pass
                self._in_flight.add(cand.name)
                return cand

            # 2. Otherwise pick newest pending photo first, or video if allowed
            for cand in pending:
                if cand.name in self._in_flight:
                    continue
                if _is_photo_file(cand):
                    self._in_flight.add(cand.name)
                    return cand

            if not photos_only:
                for cand in pending:
                    if cand.name not in self._in_flight:
                        self._in_flight.add(cand.name)
                        return cand
        return None

    def _release_in_flight(self, name: str) -> None:
        with self._lock:
            self._in_flight.discard(name)

    def _upload_via_rcd(self, file_path: Path) -> Optional[bool]:
        """Return True on success, False on network failure, None if rcd unavailable."""
        if not self._ensure_rcd():
            return None
        sess = self._get_session()
        url = f"http://127.0.0.1:{self.rcd_port}/operations/copyfile"
        payload = {
            "srcFs": str(file_path.parent),
            "srcRemote": file_path.name,
            "dstFs": f"{self.rclone_remote}:",
            "dstRemote": file_path.name,
        }
        try:
            resp = sess.post(url, json=payload, timeout=90.0)
            if resp.status_code == 200:
                return True
            err = resp.text.strip()
            print(f"[DriveUploader] rclone rcd upload deferred ({file_path.name}): HTTP {resp.status_code} {err}")
            return False
        except requests.ConnectionError:
            with self._rcd_lock:
                self._stop_rcd_locked()
            return None
        except Exception as exc:
            print(f"[DriveUploader] rclone rcd upload deferred ({file_path.name}): {exc}")
            return False

    def _upload_via_rclone(self, file_path: Path) -> bool:
        rcd_res = self._upload_via_rcd(file_path)
        if rcd_res is not None:
            return rcd_res

        cmd = [
            "rclone",
            "copyto",
            str(file_path),
            f"{self.rclone_remote}:{file_path.name}",
            "--drive-root-folder-id",
            self.folder_id,
            "--no-traverse",
            "--no-check-dest",
            "--contimeout",
            "10s",
            "--timeout",
            "45s",
            "--retries",
            "2",
            "--low-level-retries",
            "5",
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=90.0, check=False)
            if res.returncode == 0:
                return True
            err = (res.stderr or res.stdout).strip()
        except Exception as exc:
            err = str(exc)
        print(f"[DriveUploader] rclone upload deferred ({file_path.name}): {err}")
        return False

    def _refresh_oauth_token(self) -> Optional[str]:
        if self._access_token and time.monotonic() < (self._token_expiry - 60):
            return self._access_token
        try:
            with self.token_path.open("r", encoding="utf-8") as fh:
                tok = json.load(fh)
            client_id = tok.get("client_id")
            client_secret = tok.get("client_secret")
            refresh_token = tok.get("refresh_token")
            token_uri = tok.get("token_uri", "https://oauth2.googleapis.com/token")
            if not (client_id and client_secret and refresh_token):
                return tok.get("token") or tok.get("access_token")
            resp = self._get_session().post(
                token_uri,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
                timeout=10.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            self._access_token = payload["access_token"]
            self._token_expiry = time.monotonic() + float(payload.get("expires_in", 3600))
            return self._access_token
        except Exception as exc:
            print(f"[DriveUploader] OAuth refresh deferred: {exc}")
            return None

    def _upload_via_oauth(self, file_path: Path) -> bool:
        token = self._refresh_oauth_token()
        if not token:
            return False
        mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        file_size = file_path.stat().st_size
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(file_size),
        }
        metadata = {"name": file_path.name, "parents": [self.folder_id]}
        sess = self._get_session()
        try:
            init_resp = sess.post(
                "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&supportsAllDrives=true",
                headers=headers,
                json=metadata,
                timeout=15.0,
            )
            init_resp.raise_for_status()
            upload_url = init_resp.headers["Location"]

            with file_path.open("rb") as fh:
                put_resp = sess.put(
                    upload_url,
                    headers={"Content-Type": mime_type, "Content-Length": str(file_size)},
                    data=fh,
                    timeout=180.0,
                )
            put_resp.raise_for_status()
            return True
        except Exception as exc:
            print(f"[DriveUploader] Upload deferred ({file_path.name}): {exc}")
            return False

    def _record_success(
        self,
        file_path: Path,
        size: int,
        mtime: float,
        upload_start: float,
        upload_done: float,
    ) -> None:
        with self._lock:
            cap_start, ready_at = self._capture_meta.pop(file_path.name, (mtime, mtime))
            capture_sec = round(max(0.0, ready_at - cap_start), 3)
            queue_sec = round(max(0.0, upload_start - ready_at), 3)
            upload_sec = round(max(0.0, upload_done - upload_start), 3)
            total_sec = round(max(0.0, upload_done - cap_start), 3)

            uploaded = self._state.setdefault("uploaded", {})
            assert isinstance(uploaded, dict)
            now_iso = datetime.fromtimestamp(upload_done, tz=timezone.utc).isoformat()
            uploaded[file_path.name] = {
                "size": size,
                "uploaded_at": now_iso,
                "capture_sec": capture_sec,
                "queue_sec": queue_sec,
                "upload_sec": upload_sec,
                "total_sec": total_sec,
            }
            self._state["last_upload_at"] = now_iso
            self._save_state()

        print(
            f"[DriveUploader] Uploaded {file_path.name} "
            f"(cap={capture_sec:.2f}s q={queue_sec:.2f}s up={upload_sec:.2f}s total={total_sec:.2f}s)"
        )

    def _worker_loop(self, photos_only: bool = False) -> None:
        wait_event = self._photo_wakeup if photos_only else self._wakeup
        while not self._stop:
            wait_event.wait(timeout=config.DRIVE_RETRY_INTERVAL)
            wait_event.clear()
            if self._stop:
                break

            backend = self._detect_backend()
            if backend is None:
                continue

            while not self._stop:
                file_path = self._next_pending_file(photos_only=photos_only)
                if file_path is None:
                    break
                try:
                    st = file_path.stat()
                    size = st.st_size
                    mtime = st.st_mtime
                except OSError:
                    self._release_in_flight(file_path.name)
                    continue

                upload_start = time.time()
                try:
                    ok = (
                        self._upload_via_rclone(file_path)
                        if backend == "rclone"
                        else self._upload_via_oauth(file_path)
                    )
                finally:
                    self._release_in_flight(file_path.name)

                if ok:
                    self._record_success(file_path, size, mtime, upload_start, time.time())
                else:
                    # Offline or transient failure: stop sweep and retry next interval
                    break

    def close(self) -> None:
        self._stop = True
        self._photo_wakeup.set()
        self._wakeup.set()
        for t in self._threads:
            if t.is_alive():
                t.join(timeout=2.0)
        with self._rcd_lock:
            self._stop_rcd_locked()
