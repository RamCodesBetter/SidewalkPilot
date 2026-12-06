"""Step 1 of the Series 5 path-planning pipeline: logit decoding, uncertainty, and mask cleanup.

Decodes 2-class segmentation logits (background = 0, sidewalk = 1) from the fixed
SidewalkPilot-v5.D checkpoint into native-resolution logits, softmax probabilities,
raw argmax masks, Decision 11 uncertainty summaries, and a conservatively cleaned
sidewalk mask with an explicit per-rule audit trail.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)[:, None, None]
IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)[:, None, None]
DEFAULT_INPUT_SIZE = (960, 540)  # (width, height) for ConvNeXt-Tiny 5.D
DEFAULT_NATIVE_SIZE = (1280, 720)  # (width, height) Camera Module 3 Wide


@dataclass(frozen=True)
class CleanupConfig:
    """Explicit, inspectable thresholds for Step 1 sidewalk mask cleanup."""

    max_interior_hole_area: int = 4000
    min_joint_width_px: int = 120
    max_joint_mean_thickness_px: float = 28.0
    bottom_strip_max_height_px: int = 12
    bottom_blur_max_height_px: int = 80
    bottom_blur_max_area_px: int = 45000
    bottom_blur_min_above_sidewalk_frac: float = 0.65
    bottom_blur_min_median_prob: float = 0.08
    max_detached_speck_area_px: int = 2500
    max_detached_speck_ratio: float = 0.05


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Series5OnnxRunner:
    """Runs an exported Series 5 FP32 ONNX segmentation model using ORT or OpenCV DNN."""

    def __init__(self, onnx_path: Path, input_size: tuple[int, int] = DEFAULT_INPUT_SIZE):
        self.onnx_path = Path(onnx_path)
        self.input_size = tuple(input_size)
        self.sha256 = file_sha256(self.onnx_path)
        self.backend: str
        self._ort_session = None
        self._ort_input_name = None
        self._cv_net = None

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

    def preprocess(self, image_path: Path) -> tuple[np.ndarray, tuple[int, int]]:
        with Image.open(image_path) as im:
            native_size = im.size  # (width, height)
            rgb = im.convert("RGB").resize(self.input_size, Image.Resampling.BILINEAR)
            arr = np.asarray(rgb, dtype=np.float32) / 255.0
        chw = (arr.transpose(2, 0, 1) - IMAGENET_MEAN) / IMAGENET_STD
        return np.ascontiguousarray(chw[None, ...]), native_size

    def infer_logits(self, image_path: Path) -> tuple[np.ndarray, tuple[int, int]]:
        blob, native_size = self.preprocess(image_path)
        if self._ort_session is not None:
            out = self._ort_session.run(None, {self._ort_input_name: blob})[0]
        else:
            self._cv_net.setInput(blob)
            out = self._cv_net.forward()
        logits = np.asarray(out[0], dtype=np.float32)
        if logits.ndim != 3 or logits.shape[0] != 2 or not np.isfinite(logits).all():
            raise ValueError(f"Expected finite [2, H, W] logits, got {logits.shape}")
        return logits, native_size


def stable_softmax_2class(logits: np.ndarray) -> np.ndarray:
    """Compute per-pixel 2-class softmax probabilities along channel axis 0."""
    max_l = np.maximum(logits[0], logits[1])
    e0 = np.exp(logits[0] - max_l)
    e1 = np.exp(logits[1] - max_l)
    denom = e0 + e1
    return np.stack([e0 / denom, e1 / denom], axis=0).astype(np.float32)


def upsample_logits(logits: np.ndarray, target_size: tuple[int, int]) -> np.ndarray:
    """Bilinearly upsample [2, H_in, W_in] logits to (target_w, target_h)."""
    tw, th = target_size
    if logits.shape[1] == th and logits.shape[2] == tw:
        return logits.astype(np.float32, copy=False)
    l0 = cv2.resize(logits[0], (tw, th), interpolation=cv2.INTER_LINEAR)
    l1 = cv2.resize(logits[1], (tw, th), interpolation=cv2.INTER_LINEAR)
    return np.stack([l0, l1], axis=0).astype(np.float32)


def decode_logits(
    model_logits: np.ndarray,
    target_size: tuple[int, int] = DEFAULT_NATIVE_SIZE,
) -> dict[str, Any]:
    """Decode raw model logits into native-size logits, softmax, argmax, and uncertainty."""
    native_logits = upsample_logits(model_logits, target_size)
    probs = stable_softmax_2class(native_logits)
    p_bg, p_sw = probs[0], probs[1]
    raw_mask = (native_logits[1] > native_logits[0]).astype(np.uint8)

    max_conf = np.maximum(p_bg, p_sw)
    margin = np.abs(p_sw - p_bg)
    eps = np.float32(1e-7)
    entropy = -(
        np.clip(p_bg, eps, 1.0) * np.log(np.clip(p_bg, eps, 1.0))
        + np.clip(p_sw, eps, 1.0) * np.log(np.clip(p_sw, eps, 1.0))
    ).astype(np.float32)

    # 5px morphological boundary band around raw sidewalk mask for edge-confidence metrics.
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    boundary = (cv2.dilate(raw_mask, kernel) - cv2.erode(raw_mask, kernel)) > 0
    sw_pixels = raw_mask == 1
    borderline = (p_sw >= 0.35) & (p_sw <= 0.65)

    def _mean(arr: np.ndarray, mask: np.ndarray) -> float | None:
        return float(arr[mask].mean()) if bool(mask.any()) else None

    stats = {
        "native_size": [int(target_size[0]), int(target_size[1])],
        "model_logit_size": [int(model_logits.shape[2]), int(model_logits.shape[1])],
        "raw_sidewalk_pixels": int(sw_pixels.sum()),
        "raw_sidewalk_fraction": float(sw_pixels.mean()),
        "borderline_pixels_35_65": int(borderline.sum()),
        "frame_mean_confidence": float(max_conf.mean()),
        "frame_mean_margin": float(margin.mean()),
        "frame_mean_entropy_nats": float(entropy.mean()),
        "sidewalk_mean_prob": _mean(p_sw, sw_pixels),
        "sidewalk_mean_entropy_nats": _mean(entropy, sw_pixels),
        "boundary_mean_confidence": _mean(max_conf, boundary),
        "boundary_mean_margin": _mean(margin, boundary),
        "boundary_mean_entropy_nats": _mean(entropy, boundary),
    }

    return {
        "model_logits": model_logits,
        "native_logits": native_logits,
        "probs": probs,
        "p_sidewalk": p_sw,
        "raw_mask": raw_mask,
        "max_conf": max_conf,
        "margin": margin,
        "entropy": entropy,
        "stats": stats,
    }


def clean_sidewalk_mask(
    raw_mask: np.ndarray,
    p_sidewalk: np.ndarray,
    config: CleanupConfig = CleanupConfig(),
) -> dict[str, Any]:
    """Conservatively clean Step 1 sidewalk mask artifacts without altering 5.D weights.

    Rules (applied transparently and logged in audit):
      1. Interior enclosed holes <= max_interior_hole_area (tiny dropouts inside sidewalk).
      2. Thin horizontal enclosed expansion-joint slits (wide & thin, never tall obstacles).
      3. Thin bottom-border CNN/bilinear dropout strips (height <= bottom_strip_max_height_px)
         trapped beneath continuous sidewalk.
      4. Bottom-trapped foreground blur notches (touches bottom, does not connect to top/curb
         background, sidewalk directly above, height <= bottom_blur_max_height_px, and
         median P(sidewalk) >= bottom_blur_min_median_prob so high-confidence grass/curbs
         like viewer #67 are preserved as background).
      5. Tiny detached sidewalk specks (< max_detached_speck_area_px and < 5% of main area).
    """
    if raw_mask.ndim != 2 or p_sidewalk.shape != raw_mask.shape:
        raise ValueError("raw_mask and p_sidewalk must have identical 2D shape")

    h, w = raw_mask.shape
    cleaned = raw_mask.copy()
    audit_events: list[dict[str, Any]] = []
    counts = {
        "interior_holes_filled_px": 0,
        "expansion_joints_filled_px": 0,
        "bottom_strip_filled_px": 0,
        "bottom_blur_filled_px": 0,
        "specks_removed_px": 0,
    }

    # --- Background components: interior holes, expansion joints, bottom-trapped gaps ---
    num_bg, bg_cc, bg_stats, _ = cv2.connectedComponentsWithStats(
        (cleaned == 0).astype(np.uint8), connectivity=8
    )
    for i in range(1, num_bg):
        x, y, cw, ch, area = [int(v) for v in bg_stats[i]]
        touches_top = y == 0
        touches_bot = (y + ch) == h
        touches_left = x == 0
        touches_right = (x + cw) == w
        if touches_top:
            continue

        comp_mask = bg_cc == i
        med_p = float(np.median(p_sidewalk[comp_mask]))
        mean_thick = area / max(cw, 1)

        # Case 1 & 2: Fully enclosed interior background component
        if not (touches_bot or touches_left or touches_right):
            if area <= config.max_interior_hole_area:
                cleaned[comp_mask] = 1
                counts["interior_holes_filled_px"] += area
                audit_events.append({
                    "action": "fill_interior_hole",
                    "bbox": [x, y, cw, ch],
                    "area": area,
                    "median_p_sidewalk": round(med_p, 4),
                })
            elif cw >= config.min_joint_width_px and mean_thick <= config.max_joint_mean_thickness_px:
                cleaned[comp_mask] = 1
                counts["expansion_joints_filled_px"] += area
                audit_events.append({
                    "action": "fill_expansion_joint",
                    "bbox": [x, y, cw, ch],
                    "area": area,
                    "mean_thickness_px": round(mean_thick, 2),
                    "median_p_sidewalk": round(med_p, 4),
                })
            else:
                audit_events.append({
                    "action": "keep_large_interior_hole",
                    "bbox": [x, y, cw, ch],
                    "area": area,
                    "mean_thickness_px": round(mean_thick, 2),
                    "median_p_sidewalk": round(med_p, 4),
                })
            continue

        # Case 3 & 4: Bottom-trapped foreground gaps (do NOT connect to main top background)
        if touches_bot:
            above_row = max(0, y - 1)
            above_sw = float((raw_mask[above_row, x : x + cw] == 1).mean())
            if ch <= config.bottom_strip_max_height_px and above_sw >= config.bottom_blur_min_above_sidewalk_frac:
                cleaned[comp_mask] = 1
                counts["bottom_strip_filled_px"] += area
                audit_events.append({
                    "action": "fill_bottom_strip",
                    "bbox": [x, y, cw, ch],
                    "area": area,
                    "above_sidewalk_frac": round(above_sw, 3),
                    "median_p_sidewalk": round(med_p, 4),
                })
            elif (
                ch <= config.bottom_blur_max_height_px
                and area <= config.bottom_blur_max_area_px
                and above_sw >= config.bottom_blur_min_above_sidewalk_frac
            ):
                if med_p >= config.bottom_blur_min_median_prob:
                    cleaned[comp_mask] = 1
                    counts["bottom_blur_filled_px"] += area
                    audit_events.append({
                        "action": "fill_bottom_blur_notch",
                        "bbox": [x, y, cw, ch],
                        "area": area,
                        "above_sidewalk_frac": round(above_sw, 3),
                        "median_p_sidewalk": round(med_p, 4),
                    })
                else:
                    audit_events.append({
                        "action": "keep_confident_bottom_bg",
                        "bbox": [x, y, cw, ch],
                        "area": area,
                        "above_sidewalk_frac": round(above_sw, 3),
                        "median_p_sidewalk": round(med_p, 4),
                    })

    # --- Foreground components: remove tiny detached sidewalk specks ---
    num_sw, sw_cc, sw_stats, _ = cv2.connectedComponentsWithStats(
        (cleaned == 1).astype(np.uint8), connectivity=8
    )
    if num_sw > 2:
        areas = [int(sw_stats[i, cv2.CC_STAT_AREA]) for i in range(1, num_sw)]
        max_area = max(areas)
        for i in range(1, num_sw):
            x, y, cw, ch, area = [int(v) for v in sw_stats[i]]
            if area < config.max_detached_speck_area_px and area < config.max_detached_speck_ratio * max_area:
                cleaned[sw_cc == i] = 0
                counts["specks_removed_px"] += area
                audit_events.append({
                    "action": "remove_detached_speck",
                    "bbox": [x, y, cw, ch],
                    "area": area,
                    "median_p_sidewalk": round(float(np.median(p_sidewalk[sw_cc == i])), 4),
                })

    diff_mask = cleaned.astype(np.int8) - raw_mask.astype(np.int8)
    total_added = int((diff_mask == 1).sum())
    total_removed = int((diff_mask == -1).sum())

    return {
        "cleaned_mask": cleaned,
        "diff_mask": diff_mask,
        "config": asdict(config),
        "counts": {
            **counts,
            "total_added_px": total_added,
            "total_removed_px": total_removed,
            "cleaned_sidewalk_pixels": int((cleaned == 1).sum()),
            "cleaned_sidewalk_fraction": float((cleaned == 1).mean()),
        },
        "events": audit_events,
    }
