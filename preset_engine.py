"""Dynamic filter & preset engine for Retro Pi 5 Camera.

Scans presets/ recursively for .cube (3D LUT), .json (parametric filter), and
.py (custom Python hook) presets without modifying or overwriting presets/.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import config


_NATURAL_RE = re.compile(r"(\d+)")


def _natural_sort_key(path: Path) -> List[object]:
    parts = _NATURAL_RE.split(str(path).lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _format_preset_name(stem: str) -> str:
    """Normalize a filename stem into a clean uppercase ASCII label."""
    cleaned = re.sub(r"\s+", " ", stem).strip().upper()
    return cleaned or "PRESET"


# Precompute a deterministic tileable zero-mean film grain array in [-1, 1]
_RNG = np.random.default_rng(1984)
_GRAIN_TILE = _RNG.normal(loc=0.0, scale=1.0, size=(256, 256)).astype(np.float32)
_GRAIN_TILE = np.clip(_GRAIN_TILE / 3.0, -1.0, 1.0)
_LUT_POOL = ThreadPoolExecutor(max_workers=4)


def apply_film_grain(frame: np.ndarray, strength: float) -> np.ndarray:
    """Overlay precomputed tileable film grain onto an RGB uint8 frame."""
    if strength <= 0.0:
        return frame
    h, w = frame.shape[:2]
    tiles_y = (h + _GRAIN_TILE.shape[0] - 1) // _GRAIN_TILE.shape[0]
    tiles_x = (w + _GRAIN_TILE.shape[1] - 1) // _GRAIN_TILE.shape[1]
    noise = np.tile(_GRAIN_TILE, (tiles_y, tiles_x))[:h, :w]
    delta = (noise * (strength * 28.0))[:, :, None]
    out = frame.astype(np.float32) + delta
    return np.clip(out, 0, 255).astype(np.uint8)


def burn_date_stamp(frame: np.ndarray, dt: Optional[datetime] = None) -> np.ndarray:
    """Burn a classic amber/red retro date stamp ('YY MM DD) onto full-res RGB image."""
    stamp_dt = dt or datetime.now()
    text = stamp_dt.strftime("'%y %m %d")
    img = Image.fromarray(frame, mode="RGB")
    draw = ImageDraw.Draw(img)

    h, w = frame.shape[:2]
    font_size = max(16, int(h * 0.036))
    try:
        font = ImageFont.truetype(str(config.FONT_BOLD_PATH), font_size)
    except OSError:
        try:
            font = ImageFont.truetype(str(config.FONT_REGULAR_PATH), font_size)
        except OSError:
            font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    margin_x = max(16, int(w * 0.04))
    margin_y = max(14, int(h * 0.04))
    x = max(0, w - tw - margin_x)
    y = max(0, h - th - margin_y)

    # Subtle dark shadow behind amber ink for legibility on bright highlights
    shadow_offset = max(1, font_size // 14)
    draw.text((x + shadow_offset, y + shadow_offset), text, font=font, fill=(40, 12, 4))
    draw.text((x, y), text, font=font, fill=config.COLOR_DATE_STAMP)
    return np.asarray(img, dtype=np.uint8)


@dataclass
class CubeLUT:
    """Parsed 3D .cube LUT with fast Pillow C lookup + vectorized NumPy fallback."""

    size: int
    table: np.ndarray  # shape (N, N, N, 3) indexed [B, G, R]
    domain_min: np.ndarray
    domain_max: np.ndarray
    _pil_lut: Optional[ImageFilter.Color3DLUT] = None

    def __post_init__(self) -> None:
        if np.allclose(self.domain_min, 0.0) and np.allclose(self.domain_max, 1.0):
            try:
                self._pil_lut = ImageFilter.Color3DLUT(
                    self.size,
                    self.table.reshape(-1, 3).tolist(),
                    target_mode="RGB",
                )
            except Exception:
                self._pil_lut = None

    @classmethod
    def from_file(cls, path: Path) -> "CubeLUT":
        size = 0
        domain_min = np.array([0.0, 0.0, 0.0], dtype=np.float32)
        domain_max = np.array([1.0, 1.0, 1.0], dtype=np.float32)
        rows: List[List[float]] = []

        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                upper = line.upper()
                if upper.startswith("TITLE") or upper.startswith("LUT_1D_SIZE"):
                    continue
                if upper.startswith("LUT_3D_SIZE"):
                    size = int(line.split()[1])
                    continue
                if upper.startswith("DOMAIN_MIN"):
                    domain_min = np.array([float(x) for x in line.split()[1:4]], dtype=np.float32)
                    continue
                if upper.startswith("DOMAIN_MAX"):
                    domain_max = np.array([float(x) for x in line.split()[1:4]], dtype=np.float32)
                    continue

                parts = line.split()
                if len(parts) >= 3:
                    rows.append([float(parts[0]), float(parts[1]), float(parts[2])])

        if size <= 1:
            raise ValueError(f"Invalid or missing LUT_3D_SIZE in {path}")
        expected = size ** 3
        if len(rows) != expected:
            raise ValueError(f"Expected {expected} LUT rows in {path}, found {len(rows)}")

        table = np.asarray(rows, dtype=np.float32).reshape((size, size, size, 3))
        return cls(size=size, table=table, domain_min=domain_min, domain_max=domain_max)

    def apply(self, frame: np.ndarray) -> np.ndarray:
        """Apply 3D LUT using Pillow Color3DLUT (C, multithreaded for HD) or NumPy fallback."""
        if self._pil_lut is not None:
            h, w = frame.shape[:2]
            if h * w >= 500_000:
                pil_lut = self._pil_lut
                slices = np.array_split(frame, 4, axis=0)
                outs = list(
                    _LUT_POOL.map(
                        lambda s: np.asarray(Image.fromarray(s, mode="RGB").filter(pil_lut), dtype=np.uint8),
                        slices,
                    )
                )
                return np.vstack(outs)
            img = Image.fromarray(frame, mode="RGB").filter(self._pil_lut)
            return np.asarray(img, dtype=np.uint8)

        h, w = frame.shape[:2]
        flat = frame.reshape(-1, 3)
        n_pixels = flat.shape[0]
        out_flat = np.empty_like(flat, dtype=np.uint8)

        n = self.size
        span = np.maximum(self.domain_max - self.domain_min, 1e-6)
        scale = float(n - 1)
        lut = self.table
        chunk_size = 250_000

        for start in range(0, n_pixels, chunk_size):
            end = min(start + chunk_size, n_pixels)
            rgb = flat[start:end].astype(np.float32) / 255.0
            norm = np.clip((rgb - self.domain_min) / span, 0.0, 1.0)
            coords = norm * scale

            r = coords[:, 0]
            g = coords[:, 1]
            b = coords[:, 2]

            r0 = np.floor(r).astype(np.int32)
            g0 = np.floor(g).astype(np.int32)
            b0 = np.floor(b).astype(np.int32)

            r1 = np.minimum(r0 + 1, n - 1)
            g1 = np.minimum(g0 + 1, n - 1)
            b1 = np.minimum(b0 + 1, n - 1)

            fr = (r - r0)[:, None]
            fg = (g - g0)[:, None]
            fb = (b - b0)[:, None]

            c00 = lut[b0, g0, r0] * (1.0 - fr) + lut[b0, g0, r1] * fr
            c01 = lut[b0, g1, r0] * (1.0 - fr) + lut[b0, g1, r1] * fr
            c10 = lut[b1, g0, r0] * (1.0 - fr) + lut[b1, g0, r1] * fr
            c11 = lut[b1, g1, r0] * (1.0 - fr) + lut[b1, g1, r1] * fr

            c0 = c00 * (1.0 - fg) + c01 * fg
            c1 = c10 * (1.0 - fg) + c11 * fg
            mapped = c0 * (1.0 - fb) + c1 * fb

            out_flat[start:end] = np.clip(mapped * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)

        return out_flat.reshape((h, w, 3))


@dataclass
class JsonFilterParams:
    """Lightweight parametric retro filter configuration."""

    contrast: float = 1.0      # e.g. 0.8 .. 1.4
    saturation: float = 1.0    # 0.0 = B&W, 1.0 = normal
    warmth: float = 0.0        # -1.0 (cool) .. +1.0 (warm)
    tint: float = 0.0          # -1.0 (green) .. +1.0 (magenta)
    grain: float = 0.0         # 0.0 .. 1.0
    vignette: float = 0.0      # 0.0 .. 1.0
    fade: float = 0.0          # 0.0 .. 0.4 lifted blacks
    monochrome: bool = False
    date_stamp: bool = config.DEFAULT_DATE_STAMP

    @classmethod
    def from_dict(cls, data: dict) -> "JsonFilterParams":
        return cls(
            contrast=float(data.get("contrast", 1.0)),
            saturation=float(data.get("saturation", 1.0)),
            warmth=float(data.get("warmth", 0.0)),
            tint=float(data.get("tint", 0.0)),
            grain=float(data.get("grain", 0.0)),
            vignette=float(data.get("vignette", 0.0)),
            fade=float(data.get("fade", 0.0)),
            monochrome=bool(data.get("monochrome", False)),
            date_stamp=bool(data.get("date_stamp", config.DEFAULT_DATE_STAMP)),
        )

    def apply(self, frame: np.ndarray) -> np.ndarray:
        img = frame.astype(np.float32)

        # Warmth (R/B shift) & Tint (G shift)
        if self.warmth != 0.0:
            shift = self.warmth * 26.0
            img[:, :, 0] += shift
            img[:, :, 2] -= shift
        if self.tint != 0.0:
            img[:, :, 1] -= self.tint * 20.0

        # Saturation / Monochrome
        if self.monochrome or self.saturation != 1.0:
            luma = (
                0.299 * img[:, :, 0]
                + 0.587 * img[:, :, 1]
                + 0.114 * img[:, :, 2]
            )[:, :, None]
            sat = 0.0 if self.monochrome else self.saturation
            img = luma + (img - luma) * sat

        # Contrast around mid-gray
        if self.contrast != 1.0:
            img = (img - 127.5) * self.contrast + 127.5

        # Film fade (lift shadows)
        if self.fade > 0.0:
            lift = self.fade * 60.0
            img = img * (1.0 - self.fade * 0.25) + lift

        # Radial vignette
        if self.vignette > 0.0:
            h, w = img.shape[:2]
            yy = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
            xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
            radius2 = (xx * xx + yy * yy) * 0.5
            mask = np.clip(1.0 - self.vignette * 0.65 * radius2, 0.25, 1.0)[:, :, None]
            img *= mask

        out = np.clip(img, 0.0, 255.0).astype(np.uint8)
        if self.grain > 0.0:
            out = apply_film_grain(out, self.grain)
        return out


@dataclass
class Preset:
    """Unified preset wrapper exposed to the UI and camera pipeline."""

    name: str
    source_type: str
    apply_fn: Callable[[np.ndarray], np.ndarray]
    grain: float = 0.0
    date_stamp: bool = config.DEFAULT_DATE_STAMP

    def apply(self, frame: np.ndarray, is_capture: bool = False) -> np.ndarray:
        result = self.apply_fn(frame)
        if self.grain > 0.0 and self.source_type != "json":
            result = apply_film_grain(result, self.grain)
        if is_capture and self.date_stamp:
            result = burn_date_stamp(result)
        return result


class PresetEngine:
    """Discovers presets from presets/ and manages the active preset list."""

    def __init__(self, presets_dir: Path = config.PRESETS_DIR) -> None:
        self.presets_dir = Path(presets_dir)
        self.presets: List[Preset] = []
        self.reload()

    def reload(self) -> None:
        loaded: List[Preset] = [
            Preset(
                name="RAW",
                source_type="raw",
                apply_fn=lambda frame: frame,
                grain=0.0,
                date_stamp=config.DEFAULT_DATE_STAMP,
            )
        ]

        discovered: List[Preset] = []
        if self.presets_dir.exists():
            candidates = sorted(
                (
                    p
                    for p in self.presets_dir.rglob("*")
                    if p.is_file() and p.suffix.lower() in {".cube", ".json", ".py"}
                ),
                key=_natural_sort_key,
            )
            for path in candidates:
                preset = self._load_preset_file(path)
                if preset is not None:
                    discovered.append(preset)

        if discovered:
            loaded.extend(discovered)
        else:
            loaded.extend(self._builtin_fallbacks())

        self.presets = loaded

    def _load_preset_file(self, path: Path) -> Optional[Preset]:
        suffix = path.suffix.lower()
        name = _format_preset_name(path.stem)
        try:
            if suffix == ".cube":
                lut = CubeLUT.from_file(path)
                return Preset(
                    name=name,
                    source_type="cube",
                    apply_fn=lut.apply,
                    grain=0.0,
                    date_stamp=config.DEFAULT_DATE_STAMP,
                )
            if suffix == ".json":
                with path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
                params = JsonFilterParams.from_dict(data)
                custom_name = _format_preset_name(str(data.get("name", path.stem)))
                return Preset(
                    name=custom_name,
                    source_type="json",
                    apply_fn=params.apply,
                    grain=params.grain,
                    date_stamp=params.date_stamp,
                )
            if suffix == ".py":
                base_str = str(config.BASE_DIR)
                if base_str not in sys.path:
                    sys.path.insert(0, base_str)
                spec = importlib.util.spec_from_file_location(f"retro_preset_{path.stem}", path)
                if spec is None or spec.loader is None:
                    return None
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                fn = getattr(module, "apply", None)
                if not callable(fn):
                    return None
                custom_name = _format_preset_name(str(getattr(module, "NAME", path.stem)))
                date_stamp = bool(getattr(module, "DATE_STAMP", config.DEFAULT_DATE_STAMP))
                return Preset(
                    name=custom_name,
                    source_type="py",
                    apply_fn=fn,
                    grain=0.0,
                    date_stamp=date_stamp,
                )
        except Exception as exc:
            print(f"[PresetEngine] Skipping {path.name}: {exc}")
            return None
        return None

    @staticmethod
    def _builtin_fallbacks() -> List[Preset]:
        specs = [
            (
                "B&W FILM",
                JsonFilterParams(
                    contrast=1.25,
                    saturation=0.0,
                    grain=0.35,
                    vignette=0.35,
                    fade=0.08,
                    monochrome=True,
                ),
            ),
            (
                "WARM 90S",
                JsonFilterParams(
                    contrast=1.08,
                    saturation=1.12,
                    warmth=0.32,
                    tint=0.08,
                    grain=0.22,
                    vignette=0.22,
                    fade=0.14,
                ),
            ),
            (
                "LO-FI",
                JsonFilterParams(
                    contrast=1.18,
                    saturation=0.82,
                    warmth=0.15,
                    tint=-0.12,
                    grain=0.45,
                    vignette=0.50,
                    fade=0.22,
                ),
            ),
        ]
        return [
            Preset(
                name=label,
                source_type="builtin",
                apply_fn=params.apply,
                grain=params.grain,
                date_stamp=params.date_stamp,
            )
            for label, params in specs
        ]
