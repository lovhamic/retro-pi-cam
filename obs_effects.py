"""CPU-optimized Python/NumPy/Pillow ports of OBS Retro Effects for Raspberry Pi 5."""

from __future__ import annotations

import time
from functools import lru_cache
from typing import Tuple

import numpy as np
from PIL import Image, ImageFilter


_BAYER_4X4 = (
    np.array(
        [
            [0, 8, 2, 10],
            [12, 4, 14, 6],
            [3, 11, 1, 9],
            [15, 7, 13, 5],
        ],
        dtype=np.float32,
    )
    + 0.5
) / 16.0 - 0.5


@lru_cache(maxsize=8)
def _get_bayer_tile(h: int, w: int, scale: int = 1) -> np.ndarray:
    base = np.repeat(np.repeat(_BAYER_4X4, scale, axis=0), scale, axis=1)
    ty = (h + base.shape[0] - 1) // base.shape[0]
    tx = (w + base.shape[1] - 1) // base.shape[1]
    return np.tile(base, (ty, tx))[:h, :w]


@lru_cache(maxsize=8)
def _get_scanline_mask(h: int, pitch: int, darkness: float) -> np.ndarray:
    rows = np.arange(h, dtype=np.int32)
    mask = np.where((rows % pitch) < max(1, pitch // 2), 1.0, 1.0 - darkness).astype(np.float32)
    return mask[:, None, None]


@lru_cache(maxsize=8)
def _get_crt_tables(h: int, w: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Precompute barrel warp indices, vignette, and RGB phosphor grille mask."""
    yy = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
    xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
    r2 = xx * xx + yy * yy

    k = 0.14
    warp = 1.0 + k * r2
    src_x = np.clip(((xx * warp + 1.0) * 0.5) * (w - 1), 0, w - 1).astype(np.int32)
    src_y = np.clip(((yy * warp + 1.0) * 0.5) * (h - 1), 0, h - 1).astype(np.int32)

    vignette = np.clip(1.05 - 0.38 * r2, 0.22, 1.0)[:, :, None].astype(np.float32)

    # Subtle RGB phosphor subpixel columns + scanline modulation
    cols = np.arange(w, dtype=np.int32) % 3
    grille = np.full((1, w, 3), 0.86, dtype=np.float32)
    grille[0, cols == 0, 0] = 1.06
    grille[0, cols == 1, 1] = 1.06
    grille[0, cols == 2, 2] = 1.06

    pitch = 2 if h < 200 else 4
    scan = _get_scanline_mask(h, pitch, 0.28)
    mask = vignette * grille * scan
    return src_y, src_x, mask, (r2 <= 1.55)


def apply_posterize(frame: np.ndarray, levels: int = 4) -> np.ndarray:
    """OBS posterize.effect port: RGB quantization with mild contrast punch."""
    f = frame.astype(np.float32) / 255.0
    f = np.clip((f - 0.5) * 1.12 + 0.5, 0.0, 1.0)
    q = np.round(f * levels) / float(levels)
    return np.clip(q * 255.0, 0, 255).astype(np.uint8)


def apply_chromatic_aberration(frame: np.ndarray, zoom_delta: float = 0.018) -> np.ndarray:
    """OBS chromatic-aberration.effect (DrawLens) port: radial R/B fringe."""
    h, w = frame.shape[:2]
    r_pil = Image.fromarray(frame[:, :, 0], mode="L")
    b_pil = Image.fromarray(frame[:, :, 2], mode="L")

    # Zoom Red slightly outward (crop center and resize back)
    dx_r = max(1, int(round(w * zoom_delta)))
    dy_r = max(1, int(round(h * zoom_delta)))
    r_crop = r_pil.crop((dx_r, dy_r, max(dx_r + 2, w - dx_r), max(dy_r + 2, h - dy_r))).resize(
        (w, h), Image.Resampling.BILINEAR
    )

    # Shrink Blue slightly inward (resize smaller and paste into center)
    bw = max(2, w - 2 * dx_r)
    bh = max(2, h - 2 * dy_r)
    b_small = b_pil.resize((bw, bh), Image.Resampling.BILINEAR)
    b_canvas = b_pil.copy()
    b_canvas.paste(b_small, (dx_r, dy_r))

    out = frame.copy()
    out[:, :, 0] = np.asarray(r_crop, dtype=np.uint8)
    out[:, :, 2] = np.asarray(b_canvas, dtype=np.uint8)
    return out


def apply_dither(frame: np.ndarray, mono: bool = True) -> np.ndarray:
    """OBS dither-blue-noise.effect port: crisp ordered Bayer 4x4 dithering."""
    h, w = frame.shape[:2]
    scale = 1 if h < 240 else (2 if h < 720 else 3)
    bayer = _get_bayer_tile(h, w, scale=scale)

    if mono:
        luma = (
            0.299 * frame[:, :, 0]
            + 0.587 * frame[:, :, 1]
            + 0.114 * frame[:, :, 2]
        ).astype(np.float32) / 255.0
        luma = np.clip((luma - 0.5) * 1.18 + 0.5, 0.0, 1.0)
        bits = (luma + bayer * 0.85) >= 0.5
        out = np.empty_like(frame)
        out[bits] = (248, 248, 246)
        out[~bits] = (20, 20, 20)
        return out

    f = frame.astype(np.float32) / 255.0
    q = np.clip(np.round(f * 2.0 + bayer[:, :, None]) / 2.0, 0.0, 1.0)
    return (q * 255.0).astype(np.uint8)


def apply_scanlines(frame: np.ndarray, darkness: float = 0.34) -> np.ndarray:
    """OBS scan-lines.effect port: crisp horizontal raster scanlines."""
    h = frame.shape[0]
    pitch = 2 if h < 200 else 4
    mask = _get_scanline_mask(h, pitch, darkness)
    return np.clip(frame.astype(np.float32) * mask, 0, 255).astype(np.uint8)


def apply_bloom(frame: np.ndarray, threshold: int = 185, intensity: float = 0.55) -> np.ndarray:
    """OBS bloom-threshold + bloom-combine port: dreamy highlight halation."""
    h, w = frame.shape[:2]
    sw = max(16, w // 6)
    sh = max(12, h // 6)

    small_arr = np.asarray(
        Image.fromarray(frame, mode="RGB").resize((sw, sh), Image.Resampling.BILINEAR),
        dtype=np.float32,
    )
    hi = np.clip((small_arr - float(threshold)) * (255.0 / max(1, 255 - threshold)), 0.0, 255.0).astype(np.uint8)
    glow = Image.fromarray(hi, mode="RGB").filter(ImageFilter.GaussianBlur(radius=max(2, sw // 14)))
    glow_arr = np.asarray(glow.resize((w, h), Image.Resampling.BILINEAR), dtype=np.float32)

    # Warm filmic halation tint + screen blend
    glow_arr[:, :, 0] *= 1.12
    glow_arr[:, :, 2] *= 0.85
    a = frame.astype(np.float32) / 255.0
    b = np.clip((glow_arr / 255.0) * intensity, 0.0, 1.0)
    screen = 1.0 - (1.0 - a) * (1.0 - b)
    return np.clip(screen * 255.0, 0, 255).astype(np.uint8)


def apply_vhs(frame: np.ndarray) -> np.ndarray:
    """OBS vhs.effect port: head-switching skew, tape wrinkle band, tracking specks."""
    h, w = frame.shape[:2]
    out = frame.copy()

    # Soften & shift chroma horizontally like VHS tape bandwidth limit
    cw = max(8, w // 4)
    small = Image.fromarray(out, mode="RGB").resize((cw, h), Image.Resampling.BILINEAR)
    chroma_blur = np.asarray(small.resize((w, h), Image.Resampling.BILINEAR), dtype=np.uint8)
    shift_c = max(1, w // 120)
    out[:, shift_c:, 0] = chroma_blur[:, :-shift_c, 0]
    out[:, :-shift_c, 2] = chroma_blur[:, shift_c:, 2]

    # Tape wrinkle horizontal smear band
    t = time.monotonic()
    wrinkle_center = int(((0.76 + 0.08 * np.sin(t * 0.7)) % 0.88) * h)
    wrinkle_half = max(2, h // 32)
    y0 = max(0, wrinkle_center - wrinkle_half)
    y1 = min(h, wrinkle_center + wrinkle_half)
    if y1 > y0:
        for ry in range(y0, y1):
            offset = int(max(2, w // 35) * np.sin((ry - y0) * 0.9 + t * 8.0))
            out[ry] = np.roll(out[ry], offset, axis=0)

    # Bottom head-switching horizontal offset
    hs_h = max(2, h // 24)
    hs_shift = max(2, w // 40)
    out[h - hs_h :, hs_shift:] = out[h - hs_h :, :-hs_shift]
    out[h - hs_h :, :hs_shift] = 16

    # Sparse white tracking pop line
    rng = np.random.default_rng(int(t * 6) & 0xFFFF)
    pop_y = int(rng.integers(0, h))
    x_start = int(rng.integers(0, max(1, w // 2)))
    x_len = max(4, int(rng.integers(w // 8, max(w // 4, w // 8 + 1))))
    out[pop_y, x_start : min(w, x_start + x_len)] = 235

    return apply_scanlines(out, darkness=0.18)


def apply_interlace(frame: np.ndarray) -> np.ndarray:
    """OBS interlace.effect port: alternating field horizontal offset & dim."""
    h, w = frame.shape[:2]
    out = frame.copy()
    stride = 1 if h < 200 else 2
    shift = max(1, w // 110)

    # Shift odd field rows horizontally and dim slightly
    field_mask = (np.arange(h) // stride) % 2 == 1
    out[field_mask, shift:] = (out[field_mask, :-shift].astype(np.float32) * 0.84).astype(np.uint8)
    out[field_mask, :shift] = 18
    return out


def apply_analog_glitch(frame: np.ndarray) -> np.ndarray:
    """OBS analog-glitch.effect port: wave row displacement, desat, chroma drift."""
    h, w = frame.shape[:2]
    t = time.monotonic()
    out = frame.copy()

    # Wave-like row displacement bands
    y = np.linspace(0.0, 12.0, h, dtype=np.float32)
    wave = np.sin(y * 1.4 + t * 4.5) * np.cos(y * 3.1 - t * 2.3)
    active = np.abs(wave) > 0.42
    max_disp = max(2, w // 24)

    for ry in np.flatnonzero(active):
        dx = int(wave[ry] * max_disp)
        out[ry] = np.roll(out[ry], dx, axis=0)

    # Subtle desaturation + RGB channel drift on distorted bands
    drift = max(1, w // 64)
    out[active, drift:, 0] = out[active, :-drift, 0]
    out[active, :-drift, 2] = out[active, drift:, 2]

    # Subtle static line dimming
    out[:: (2 if h < 200 else 4)] = (out[:: (2 if h < 200 else 4)].astype(np.float32) * 0.82).astype(np.uint8)
    return out


def apply_digital_glitch(frame: np.ndarray) -> np.ndarray:
    """OBS digital-glitch.effect port: macroblock row shifts + RGB channel offset."""
    h, w = frame.shape[:2]
    out = frame.copy()
    rng = np.random.default_rng(int(time.monotonic() * 3.0) & 0xFFFF)

    n_blocks = 8
    block_h = max(2, h // 18)
    max_shift = max(3, w // 14)

    for _ in range(n_blocks):
        y0 = int(rng.integers(0, max(1, h - block_h)))
        y1 = min(h, y0 + int(rng.integers(max(1, block_h // 2), block_h + 1)))
        shift = int(rng.integers(-max_shift, max_shift + 1))
        ch = int(rng.integers(0, 4))
        if ch == 3:
            out[y0:y1] = np.roll(out[y0:y1], shift, axis=1)
        else:
            out[y0:y1, :, ch] = np.roll(out[y0:y1, :, ch], shift, axis=1)
    return out


def apply_retro_codec(frame: np.ndarray) -> np.ndarray:
    """OBS codec.effect (RPZA) port: 90s FMV block quantization + low bit depth."""
    h, w = frame.shape[:2]
    block = 2 if h < 200 else (5 if h < 800 else 8)
    sw = max(16, w // block)
    sh = max(12, h // block)

    small = Image.fromarray(frame, mode="RGB").resize((sw, sh), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32) / 255.0
    quant = (np.round(arr * 5.0) / 5.0 * 255.0).astype(np.uint8)
    up = Image.fromarray(quant, mode="RGB").resize((w, h), Image.Resampling.NEAREST)
    return np.asarray(up, dtype=np.uint8)


def apply_crt(frame: np.ndarray) -> np.ndarray:
    """OBS crt.effect port: cached barrel warp + phosphor grille + scanlines + vignette."""
    h, w = frame.shape[:2]
    src_y, src_x, mask, valid = _get_crt_tables(h, w)
    warped = frame[src_y, src_x].astype(np.float32) * mask
    warped[~valid] = 10.0
    out = np.clip(warped, 0, 255).astype(np.uint8)
    return apply_bloom(out, threshold=200, intensity=0.35)


def apply_ntsc(frame: np.ndarray) -> np.ndarray:
    """OBS ntsc-encode/decode.effect port: YIQ chroma horizontal bleed + luma noise."""
    h, w = frame.shape[:2]
    f = frame.astype(np.float32) / 255.0
    r, g, b = f[:, :, 0], f[:, :, 1], f[:, :, 2]

    y = 0.299 * r + 0.587 * g + 0.114 * b
    i_ch = 0.596 * r - 0.274 * g - 0.322 * b
    q_ch = 0.211 * r - 0.523 * g + 0.312 * b

    # Horizontal chroma lowpass bleed via fast Pillow resize
    cw = max(8, w // 6)
    iq_u8 = np.clip((np.stack([i_ch, q_ch], axis=-1) + 0.6) * (255.0 / 1.2), 0, 255).astype(np.uint8)
    iq_pad = np.zeros((h, w, 3), dtype=np.uint8)
    iq_pad[:, :, :2] = iq_u8
    iq_blur = np.asarray(
        Image.fromarray(iq_pad, mode="RGB")
        .resize((cw, h), Image.Resampling.BILINEAR)
        .resize((w, h), Image.Resampling.BILINEAR),
        dtype=np.float32,
    )
    i_b = (iq_blur[:, :, 0] * (1.2 / 255.0) - 0.6) * 1.22
    q_b = (iq_blur[:, :, 1] * (1.2 / 255.0) - 0.6) * 1.22

    # Subtle NTSC RF luma band noise
    band_y = int(((time.monotonic() * 0.35) % 1.0) * h)
    bh = max(2, h // 20)
    y[max(0, band_y - bh) : min(h, band_y + bh)] += 0.04

    ro = y + 0.956 * i_b + 0.621 * q_b
    go = y - 0.272 * i_b - 0.647 * q_b
    bo = y - 1.106 * i_b + 1.703 * q_b
    rgb = np.stack([ro, go, bo], axis=-1)
    return np.clip(rgb * 255.0, 0, 255).astype(np.uint8)
