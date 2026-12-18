"""Silent background Google Drive uploader with offline queue & catch-up sync."""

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
from typing import Deque, Dict, List, Optional

import requests

import config


_VALID_MEDIA_EXTS = {".jpg", ".jpeg", ".mp4"}
_TEMP_SUFFIXES = (".vid.mp4", ".stab.mp4", ".aud.wav", ".trf")


def _is_final_media_file(path: Path) -> bool:
    if not path.is_file():
        return False
    name_lower = path.name.lower()
    if any(name_lower.endswith(suffix) for suffix in _TEMP_SUFFIXES):
        return False
    return path.suffix.lower() in _VALID_MEDIA_EXTS


class DriveUploader:
    """Uploads captured photos/videos silently in the background with offline retry."""

    def __init__(
        self,
        captures_dir: Path = config.CAPTURES_DIR,
        folder_id: str = config.DRIVE_FOLDER_ID,
        state_path: Path = config.DRIVE_STATE_PATH,
        token_path: Path = config.DRIVE_TOKEN_PATH,
        rclone_remote: str = config.DRIVE_RCLONE_REMOTE,
    ) -> None:
        self.captures_dir = Path(captures_dir)
        self.folder_id = folder_id
        self.state_path = Path(state_path)
        self.token_path = Path(token_path)
        self.rclone_remote = rclone_remote

        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop = False
        self._state: Dict[str, object] = self._load_state()
        self._active_paths: set[str] = set()
        self._priority_names: Deque[str] = deque()
        self._access_token: Optional[str] = None
        self._token_expiry: float = 0.0
        self._thread: Optional[threading.Thread] = None

        if config.ENABLE_DRIVE_UPLOAD:
            self._start_worker()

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

    def notify_capture(self, path: Path) -> None:
        """Wake uploader immediately after a photo or video is finalized."""
        self.mark_active_file(path, active=False)
        with self._lock:
            if path.name not in self._priority_names:
                self._priority_names.append(path.name)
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

    def _start_worker(self) -> None:
        backend = self._detect_backend()
        if backend:
            print(f"[DriveUploader] Background sync enabled (backend={backend}, folder={self.folder_id})")
        else:
            print(
                "[DriveUploader] No Drive credentials configured yet "
                f"(configure rclone remote '{self.rclone_remote}:' or {self.token_path.name}). "
                "Captures will sync once configured."
            )
        self._thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._thread.start()
        self._wakeup.set()

    def _pending_files(self) -> List[Path]:
        if not self.captures_dir.exists():
            return []
        with self._lock:
            uploaded: Dict[str, object] = self._state.get("uploaded", {})  # type: ignore[assignment]
            active = set(self._active_paths)

        candidates = sorted(
            (p for p in self.captures_dir.iterdir() if _is_final_media_file(p)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        pending: List[Path] = []
        for path in candidates:
            if str(path.resolve()) in active:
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

    def _next_pending_file(self) -> Optional[Path]:
        """Return newest/priority pending file so fresh shots upload ahead of backlog."""
        pending = self._pending_files()
        if not pending:
            with self._lock:
                self._priority_names.clear()
            return None
        by_name = {p.name: p for p in pending}
        with self._lock:
            while self._priority_names:
                name = self._priority_names.popleft()
                if name in by_name:
                    return by_name[name]
        return pending[0]

    def _upload_via_rclone(self, file_path: Path) -> bool:
        cmd = [
            "rclone",
            "copyto",
            str(file_path),
            f"{self.rclone_remote}:{file_path.name}",
            "--drive-root-folder-id",
            self.folder_id,
            "--no-traverse",
            "--contimeout",
            "10s",
            "--timeout",
            "45s",
            "--retries",
            "1",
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
            resp = requests.post(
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
        try:
            init_resp = requests.post(
                "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&supportsAllDrives=true",
                headers=headers,
                json=metadata,
                timeout=15.0,
            )
            init_resp.raise_for_status()
            upload_url = init_resp.headers["Location"]

            with file_path.open("rb") as fh:
                put_resp = requests.put(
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

    def _worker_loop(self) -> None:
        while not self._stop:
            self._wakeup.wait(timeout=config.DRIVE_RETRY_INTERVAL)
            self._wakeup.clear()
            if self._stop:
                break

            backend = self._detect_backend()
            if backend is None:
                continue

            while not self._stop:
                file_path = self._next_pending_file()
                if file_path is None:
                    break
                try:
                    size = file_path.stat().st_size
                except OSError:
                    continue

                ok = (
                    self._upload_via_rclone(file_path)
                    if backend == "rclone"
                    else self._upload_via_oauth(file_path)
                )
                if ok:
                    with self._lock:
                        uploaded = self._state.setdefault("uploaded", {})
                        assert isinstance(uploaded, dict)
                        now_iso = datetime.now(timezone.utc).isoformat()
                        uploaded[file_path.name] = {"size": size, "uploaded_at": now_iso}
                        self._state["last_upload_at"] = now_iso
                        self._save_state()
                    print(f"[DriveUploader] Uploaded {file_path.name}")
                else:
                    # Offline or transient failure: stop sweep and retry next interval
                    break

    def close(self) -> None:
        self._stop = True
        self._wakeup.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
