"""Live Series 5 segmentation logit decoding and geometric sidewalk mask cleanup.

Production counterpart to `code/ai_models_datasets/series_5/tools/planning/step1_decode.py`.
Keeps the exact mathematical decode and 5-stage geometric cleanup contract while removing
offline-viewer-only calculations (per-pixel entropy logs, 11x11 boundary morphology,
audit-trail medians, and startup SHA256 hashing) so Jetson Orin Nano runs at live rates.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)[:, None, None]
IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)[:, None, None]
DEFAULT_INPUT_SIZE = (960, 540)   # (width, height) for ConvNeXt-Tiny 5.D / 5.Dq
DEFAULT_NATIVE_SIZE = (1280, 720)  # (width, height) Camera Module 3 Wide


@dataclass(frozen=True)
class CleanupConfig:
    """Geometric thresholds for live sidewalk mask cleanup (identical to step1_decode)."""

    bottom_strip_max_height_px: int = 12
    max_interior_hole_area: int = 12000
    max_interior_hole_height_px: int = 120
    min_joint_width_px: int = 120
    max_joint_mean_thickness_px: float = 28.0
    side_joint_max_height_px: int = 140
    side_joint_max_area_px: int = 20000
    side_joint_min_neighbor_sidewalk_frac: float = 0.70
    bottom_fg_max_height_px: int = 180
    bottom_fg_max_area_px: int = 55000
    bottom_fg_min_above_sidewalk_frac: float = 0.70
    vehicle_anchor_height_px: int = 120
    vehicle_anchor_x_min_frac: float = 0.25
    vehicle_anchor_x_max_frac: float = 0.75

    def scaled(self, scale_x: float, scale_y: float) -> "CleanupConfig":
        """Return an equivalent geometric CleanupConfig for a resized image grid."""
        sx = float(scale_x)
        sy = float(scale_y)
        if abs(sx - 1.0) < 1e-6 and abs(sy - 1.0) < 1e-6:
            return self
        area_s = sx * sy
        return CleanupConfig(
            bottom_strip_max_height_px=max(1, int(round(self.bottom_strip_max_height_px * sy))),
            max_interior_hole_area=max(1, int(round(self.max_interior_hole_area * area_s))),
            max_interior_hole_height_px=max(1, int(round(self.max_interior_hole_height_px * sy))),
            min_joint_width_px=max(1, int(round(self.min_joint_width_px * sx))),
            max_joint_mean_thickness_px=float(self.max_joint_mean_thickness_px * sy),
            side_joint_max_height_px=max(1, int(round(self.side_joint_max_height_px * sy))),
            side_joint_max_area_px=max(1, int(round(self.side_joint_max_area_px * area_s))),
            side_joint_min_neighbor_sidewalk_frac=self.side_joint_min_neighbor_sidewalk_frac,
            bottom_fg_max_height_px=max(1, int(round(self.bottom_fg_max_height_px * sy))),
            bottom_fg_max_area_px=max(1, int(round(self.bottom_fg_max_area_px * area_s))),
            bottom_fg_min_above_sidewalk_frac=self.bottom_fg_min_above_sidewalk_frac,
            vehicle_anchor_height_px=max(1, int(round(self.vehicle_anchor_height_px * sy))),
            vehicle_anchor_x_min_frac=self.vehicle_anchor_x_min_frac,
            vehicle_anchor_x_max_frac=self.vehicle_anchor_x_max_frac,
        )


class Series5OnnxRunner:
    """ONNX Runtime / OpenCV DNN fallback runner for Series 5 segmentation models."""

    def __init__(self, onnx_path: Path, input_size: tuple[int, int] = DEFAULT_INPUT_SIZE):
        self.onnx_path = Path(onnx_path)
        self.input_size = tuple(input_size)
        self.backend: str
        self._ort_session: Any = None
        self._ort_input_name: str | None = None
        self._cv_net: Any = None

        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 4
            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
            available = set(ort.get_available_providers())
            chosen = [p for p in providers if p in available] or ["CPUExecutionProvider"]
            self._ort_session = ort.InferenceSession(str(self.onnx_path), sess_options=opts, providers=chosen)
            self._ort_input_name = self._ort_session.get_inputs()[0].name
            self.backend = f"onnxruntime:{self._ort_session.get_providers()[0]}"
        except ImportError:
            self._cv_net = cv2.dnn.readNetFromONNX(str(self.onnx_path))
            self.backend = f"opencv-dnn:{cv2.__version__}"


def decode_raw_mask_and_diff(
    model_logits: np.ndarray,
    target_size: tuple[int, int] = DEFAULT_NATIVE_SIZE,
) -> tuple[np.ndarray, np.ndarray]:
    """Decode [2, H_in, W_in] logits into native-size `(raw_mask, logit_diff)`.

    Deferring the sigmoid `exp()` until after the 250x250 BEV remap cuts `exp()`
    evaluations by ~15x (62,500 BEV cells vs 921,600 720p pixels).
    """
    tw, th = int(target_size[0]), int(target_size[1])
    diff_small = np.subtract(model_logits[1], model_logits[0], dtype=np.float32)
    if diff_small.shape[0] != th or diff_small.shape[1] != tw:
        diff = cv2.resize(diff_small, (tw, th), interpolation=cv2.INTER_LINEAR)
    else:
        diff = diff_small
    raw_mask = (diff > 0.0).astype(np.uint8)
    return raw_mask, diff


def decode_logits_fast(
    model_logits: np.ndarray,
    target_size: tuple[int, int] = DEFAULT_NATIVE_SIZE,
) -> tuple[np.ndarray, np.ndarray]:
    """Decode [2, H_in, W_in] logits into native-size `(raw_mask, p_sidewalk)`.

    Uses the exact linear identity:
      resize(l1) - resize(l0) == resize(l1 - l0)
      softmax_1(l0, l1) == 1 / (1 + exp(-(l1 - l0)))
    so only one float32 channel is bilinearly upsampled and one `exp` is evaluated.
    """
    raw_mask, diff = decode_raw_mask_and_diff(model_logits, target_size=target_size)
    # Clamped single-exp sigmoid matches 2-class float32 softmax without overflow.
    neg_diff = np.clip(-diff, -80.0, 80.0)
    np.exp(neg_diff, out=neg_diff)
    neg_diff += 1.0
    p_sidewalk = np.reciprocal(neg_diff, out=neg_diff)
    return raw_mask, p_sidewalk


def clean_sidewalk_mask_fast(
    raw_mask: np.ndarray,
    config: CleanupConfig = CleanupConfig(),
) -> np.ndarray:
    """Vectorized, bbox-sliced 5-stage geometric sidewalk mask cleanup.

    Produces the exact same binary `uint8` cleaned mask as `step1_decode.clean_sidewalk_mask`
    without computing offline viewer audit trails, per-component medians, or diff stats.
    """
    if raw_mask.ndim != 2:
        raise ValueError("raw_mask must be a 2D array")

    h, w = raw_mask.shape
    cleaned = raw_mask.copy()

    # Stage 1: 1D column-wise bottom-border strip repair (vectorized)
    max_strip = int(config.bottom_strip_max_height_px)
    if max_strip > 0 and h > 1:
        row_start = max(0, h - max_strip - 1)
        band = cleaned[row_start:h, :]
        bot_zero = band[-1, :] == 0
        if np.any(bot_zero):
            rev = band[::-1, :]
            has_one = np.any(rev == 1, axis=0) & bot_zero
            if np.any(has_one):
                gap = np.argmax(rev == 1, axis=0)
                fill_cols = has_one & (gap > 0) & (gap <= max_strip)
                if np.any(fill_cols):
                    b_rows = band.shape[0]
                    row_idx = np.arange(b_rows)[:, None]
                    last_one_local = (b_rows - 1) - gap[None, :]
                    band[(row_idx > last_one_local) & fill_cols[None, :]] = 1

    # Stages 2-4: Background connected components (bbox-sliced writes only)
    num_bg, bg_cc, bg_stats, _ = cv2.connectedComponentsWithStats(
        (cleaned == 0).astype(np.uint8), connectivity=8
    )
    for i in range(1, num_bg):
        x = int(bg_stats[i, cv2.CC_STAT_LEFT])
        y = int(bg_stats[i, cv2.CC_STAT_TOP])
        cw = int(bg_stats[i, cv2.CC_STAT_WIDTH])
        ch = int(bg_stats[i, cv2.CC_STAT_HEIGHT])
        area = int(bg_stats[i, cv2.CC_STAT_AREA])
        if y == 0:  # touches top
            continue

        touches_bot = (y + ch) == h
        touches_left = x == 0
        touches_right = (x + cw) == w

        fill = False
        if not (touches_bot or touches_left or touches_right):
            if area <= config.max_interior_hole_area and ch <= config.max_interior_hole_height_px:
                fill = True
            elif cw >= config.min_joint_width_px and (area / max(cw, 1)) <= config.max_joint_mean_thickness_px:
                fill = True
        elif (touches_left or touches_right) and not touches_bot:
            if ch <= config.side_joint_max_height_px and area <= config.side_joint_max_area_px:
                above_sw = float((cleaned[max(0, y - 1), x : x + cw] == 1).mean())
                below_sw = float((cleaned[min(h - 1, y + ch), x : x + cw] == 1).mean())
                if (
                    above_sw >= config.side_joint_min_neighbor_sidewalk_frac
                    and below_sw >= config.side_joint_min_neighbor_sidewalk_frac
                ):
                    fill = True
        elif touches_bot:
            if ch <= config.bottom_fg_max_height_px and area <= config.bottom_fg_max_area_px:
                above_sw = float((cleaned[max(0, y - 1), x : x + cw] == 1).mean())
                if above_sw >= config.bottom_fg_min_above_sidewalk_frac:
                    fill = True

        if fill:
            roi_cc = bg_cc[y : y + ch, x : x + cw]
            roi_cln = cleaned[y : y + ch, x : x + cw]
            roi_cln[roi_cc == i] = 1

    # Stage 5: Keep only the single main sidewalk component anchored to the vehicle
    num_sw, sw_cc, sw_stats, _ = cv2.connectedComponentsWithStats(cleaned, connectivity=8)
    if num_sw > 2:
        ay0 = max(0, h - config.vehicle_anchor_height_px)
        ax0 = int(round(w * config.vehicle_anchor_x_min_frac))
        ax1 = int(round(w * config.vehicle_anchor_x_max_frac))
        anchor_counts = np.bincount(sw_cc[ay0:h, ax0:ax1].ravel(), minlength=num_sw)
        best_id = max(
            range(1, num_sw),
            key=lambda cid: (int(anchor_counts[cid]), int(sw_stats[cid, cv2.CC_STAT_AREA])),
        )
        cleaned = (sw_cc == best_id).astype(np.uint8)

    return cleaned
