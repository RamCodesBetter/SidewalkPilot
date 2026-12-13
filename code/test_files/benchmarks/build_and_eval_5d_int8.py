#!/usr/bin/env python3
"""Build and evaluate a TensorRT 10.3 INT8 engine for SidewalkPilot-v5.D on Jetson Orin Nano.

Zero extra dependencies beyond Jetson Orin Nano's existing .venv + JetPack system TensorRT
and libcudart.so (no PyTorch CUDA and no pycuda required).

Typical workflow on Jetson Orin Nano:
  1) Build SidewalkPilot-v5.Dq.engine (INT8 + FP16 mixed precision):
       python3 build_and_eval_5d_int8.py --mode build

     If pure INT8 drops sidewalk IoU / curb edges, rebuild with FP16 guardrails on
     stem conv, LayerNorm/GroupNorm/GELU/reduce ops, and the final logit head:
       python3 build_and_eval_5d_int8.py --mode build --precision-mode int8-guarded --rebuild-cache

  2) Evaluate FP32 (5.D) vs FP16 (5.Dt) vs INT8 (5.Dq) on all 52 reference-masked frames
     (10 untouched val/test + 42 train, 0 overlap with the 127 calibration images):
       python3 build_and_eval_5d_int8.py --mode eval --models 5.D,5.Dt,5.Dq --out bench_5d_precision_eval.json
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

# Ensure sibling benchmark helpers are importable regardless of cwd.
THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from benchmark_pi_vs_jetson import (  # noqa: E402
    DEFAULT_MODELS_DIR,
    REPO_ROOT,
    TensorRTEngineRunner,
    _import_tensorrt,
    _load_cudart,
    load_runner,
    preprocess_frame,
    summarize_ms,
)

REVIEWS_DIR = REPO_ROOT / "code" / "ai_models_datasets" / "series_5" / "reviews"
MODEL_VIEWER_DIR = REVIEWS_DIR / "model-viewer"
DEFERRED_DIR = REVIEWS_DIR / "temp-deferred-128" / "images"

INPUT_HW = (540, 960)
IOU_DROP_GATE_PCT = 0.5
MASK_AGREE_GATE_PCT = 99.0


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def load_model_viewer_manifest() -> dict[str, Any]:
    manifest_path = MODEL_VIEWER_DIR / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing model-viewer manifest: {manifest_path}")
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def collect_calibration_images(
    calib_dir: Path | None,
    max_calib: int,
) -> tuple[list[Path], dict[str, Any]]:
    """Collect real sidewalk calibration frames with zero overlap against val/test (and ref eval)."""
    manifest = load_model_viewer_manifest()
    val_test_hashes: set[str] = set()
    ref_hashes: set[str] = set()
    for frame in manifest.get("frames", []):
        img_path = MODEL_VIEWER_DIR / frame["image"]
        if not img_path.is_file():
            continue
        digest = frame.get("source_sha256") or _sha256_file(img_path)
        role = (frame.get("split_roles") or {}).get("5.D", "")
        if role in ("validation", "test"):
            val_test_hashes.add(digest)
        if frame.get("reference"):
            ref_hashes.add(digest)

    chosen: list[Path] = []
    seen_hashes: set[str] = set()
    sources: dict[str, int] = {}

    if calib_dir is not None:
        root = calib_dir.expanduser().resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"Calibration directory not found: {root}")
        exts = {".jpg", ".jpeg", ".png"}
        all_files = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in exts)
        skipped_val_test = 0
        for p in all_files:
            digest = _sha256_file(p)
            if digest in val_test_hashes or digest in seen_hashes:
                if digest in val_test_hashes:
                    skipped_val_test += 1
                continue
            seen_hashes.add(digest)
            chosen.append(p)
        if max_calib > 0 and len(chosen) > max_calib:
            # Uniformly stride across sorted paths to preserve temporal/run diversity.
            idx = np.linspace(0, len(chosen) - 1, num=max_calib, dtype=int)
            chosen = [chosen[int(i)] for i in idx]
        sources[str(root)] = len(chosen)
        meta = {
            "mode": "custom_dir",
            "count": len(chosen),
            "skipped_val_test": skipped_val_test,
            "sources": sources,
        }
        return chosen, meta

    # Default: use non-reference, non-val/test real sidewalk frames already synced in the repo.
    mv_added = 0
    for frame in manifest.get("frames", []):
        role = (frame.get("split_roles") or {}).get("5.D", "")
        if role in ("validation", "test") or frame.get("reference"):
            continue
        img_path = MODEL_VIEWER_DIR / frame["image"]
        if not img_path.is_file():
            continue
        digest = _sha256_file(img_path)
        if digest in val_test_hashes or digest in ref_hashes or digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        chosen.append(img_path)
        mv_added += 1
    sources["model-viewer (not-in-split, no ref)"] = mv_added

    def_added = 0
    if DEFERRED_DIR.is_dir():
        for img_path in sorted(DEFERRED_DIR.glob("*.jpg")):
            digest = _sha256_file(img_path)
            if digest in val_test_hashes or digest in ref_hashes or digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            chosen.append(img_path)
            def_added += 1
    sources["temp-deferred-128 (unique)"] = def_added

    if max_calib > 0 and len(chosen) > max_calib:
        idx = np.linspace(0, len(chosen) - 1, num=max_calib, dtype=int)
        chosen = [chosen[int(i)] for i in idx]

    meta = {
        "mode": "repo_default_disjoint",
        "count": len(chosen),
        "overlap_with_ref_eval": 0,
        "overlap_with_val_test": 0,
        "sources": sources,
    }
    return chosen, meta


def _make_calibrator_class(trt: Any, kind: str) -> type:
    base = trt.IInt8MinMaxCalibrator if kind == "minmax" else trt.IInt8EntropyCalibrator2

    class SidewalkCalibrator(base):
        _H2D = 1

        def __init__(self, image_paths: list[Path], cache_path: Path, rebuild_cache: bool):
            super().__init__()
            self.image_paths = list(image_paths)
            self.cache_path = cache_path
            self.rebuild_cache = rebuild_cache
            self.index = 0
            self.cudart = _load_cudart()
            self.cudart.cudaMemcpy.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_int,
            ]
            self.cudart.cudaMemcpy.restype = ctypes.c_int

            h, w = INPUT_HW
            self.nbytes = 1 * 3 * h * w * np.dtype(np.float32).itemsize
            self.dev_ptr = ctypes.c_void_p()
            err = self.cudart.cudaMalloc(ctypes.byref(self.dev_ptr), self.nbytes)
            if err != 0:
                raise RuntimeError(f"cudaMalloc({self.nbytes}) failed with cudaError={err}")

        def get_batch_size(self) -> int:
            return 1

        def get_batch(self, names: list[str]) -> list[int] | None:
            while self.index < len(self.image_paths):
                path = self.image_paths[self.index]
                self.index += 1
                frame = cv2.imread(str(path), cv2.IMREAD_COLOR)
                if frame is None:
                    continue
                arr = np.ascontiguousarray(preprocess_frame(frame, "5.D", INPUT_HW), dtype=np.float32)
                if arr.nbytes != self.nbytes:
                    raise RuntimeError(f"Unexpected tensor size {arr.nbytes} != {self.nbytes}")
                err = self.cudart.cudaMemcpy(
                    self.dev_ptr,
                    ctypes.c_void_p(arr.ctypes.data),
                    arr.nbytes,
                    self._H2D,
                )
                if err != 0:
                    raise RuntimeError(f"cudaMemcpy(H2D) failed with cudaError={err}")
                if self.index == 1 or self.index % 20 == 0 or self.index == len(self.image_paths):
                    print(f"[calib] {self.index}/{len(self.image_paths)} ({path.name})", flush=True)
                return [int(self.dev_ptr.value)]
            return None

        def read_calibration_cache(self) -> bytes | None:
            if not self.rebuild_cache and self.cache_path.is_file():
                print(f"[calib] reusing cache: {self.cache_path}", flush=True)
                return self.cache_path.read_bytes()
            return None

        def write_calibration_cache(self, cache: Any) -> None:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_bytes(bytes(cache))
            print(f"[calib] wrote cache: {self.cache_path} ({self.cache_path.stat().st_size} bytes)", flush=True)

        def free(self) -> None:
            if getattr(self, "dev_ptr", None) and self.dev_ptr.value:
                self.cudart.cudaFree(self.dev_ptr)
                self.dev_ptr = ctypes.c_void_p()

        def __del__(self) -> None:
            try:
                self.free()
            except Exception:
                pass

    return SidewalkCalibrator


def _apply_guarded_fp16_constraints(trt: Any, network: Any) -> int:
    """Pin sensitive ConvNeXt + U-Net layers (stem, norms, activations, logit head) to FP16."""
    conv_indices = [
        i for i in range(network.num_layers)
        if network.get_layer(i).type == trt.LayerType.CONVOLUTION
    ]
    edge_convs = set()
    if conv_indices:
        edge_convs.add(conv_indices[0])
        edge_convs.add(conv_indices[-1])

    sensitive_types = {
        trt.LayerType.REDUCE,
        trt.LayerType.UNARY,
        trt.LayerType.SOFTMAX,
    }
    if hasattr(trt.LayerType, "NORMALIZATION"):
        sensitive_types.add(trt.LayerType.NORMALIZATION)
    if hasattr(trt.LayerType, "ACTIVATION"):
        sensitive_types.add(trt.LayerType.ACTIVATION)

    skip_types = {
        trt.LayerType.CONSTANT,
        trt.LayerType.SHAPE,
        trt.LayerType.SHUFFLE,
        trt.LayerType.GATHER,
        trt.LayerType.SLICE,
    }
    if hasattr(trt.LayerType, "CAST"):
        skip_types.add(trt.LayerType.CAST)

    name_tokens = ("layernorm", "groupnorm", "norm", "gelu", "head", "classifier")
    pinned = 0

    for i in range(network.num_layers):
        layer = network.get_layer(i)
        if layer.type in skip_types:
            continue
        lname = (layer.name or "").lower()
        is_sensitive = (
            i in edge_convs
            or layer.type in sensitive_types
            or any(tok in lname for tok in name_tokens)
        )
        if not is_sensitive:
            continue
        # Only constrain layers whose outputs are all floating-point tensors.
        out_dtypes = [layer.get_output(o).dtype for o in range(layer.num_outputs)]
        if not out_dtypes or not all(dt in (trt.float32, trt.float16) for dt in out_dtypes):
            continue
        layer.precision = trt.DataType.HALF
        for o in range(layer.num_outputs):
            layer.set_output_type(o, trt.DataType.HALF)
        pinned += 1

    return pinned


def build_int8_engine(
    onnx_path: Path,
    output_path: Path,
    calib_dir: Path | None,
    max_calib: int,
    calibrator_kind: str,
    precision_mode: str,
    cache_path: Path,
    rebuild_cache: bool,
    workspace_mb: int,
) -> None:
    if not onnx_path.is_file():
        raise FileNotFoundError(f"ONNX model not found: {onnx_path}")

    calib_images, calib_meta = collect_calibration_images(calib_dir, max_calib)
    if not calib_images:
        raise RuntimeError("No calibration images found")

    print(
        f"[build] ONNX={onnx_path.name} -> {output_path.name}  "
        f"calibrator={calibrator_kind}  precision={precision_mode}  "
        f"calib_frames={calib_meta['count']} ({calib_meta['sources']})",
        flush=True,
    )

    trt = _import_tensorrt()
    logger = trt.Logger(trt.Logger.WARNING)
    builder = trt.Builder(logger)

    flags = 0
    if hasattr(trt.NetworkDefinitionCreationFlag, "EXPLICIT_BATCH"):
        flags = 1 << int(trt.NetworkDefinitionCreationFlag.EXPLICIT_BATCH)
    network = builder.create_network(flags)
    parser = trt.OnnxParser(network, logger)

    if not parser.parse_from_file(str(onnx_path)):
        errors = [str(parser.get_error(i)) for i in range(parser.num_errors)]
        raise RuntimeError("ONNX parse failed:\n" + "\n".join(errors))

    config = builder.create_builder_config()
    config.set_memory_pool_limit(trt.MemoryPoolType.WORKSPACE, workspace_mb * (1 << 20))
    config.set_flag(trt.BuilderFlag.FP16)
    config.set_flag(trt.BuilderFlag.INT8)

    if precision_mode == "int8-guarded":
        pinned = _apply_guarded_fp16_constraints(trt, network)
        if hasattr(trt.BuilderFlag, "PREFER_PRECISION_CONSTRAINTS"):
            config.set_flag(trt.BuilderFlag.PREFER_PRECISION_CONSTRAINTS)
        elif hasattr(trt.BuilderFlag, "OBEY_PRECISION_CONSTRAINTS"):
            config.set_flag(trt.BuilderFlag.OBEY_PRECISION_CONSTRAINTS)
        print(f"[build] int8-guarded: pinned {pinned}/{network.num_layers} sensitive layers to FP16", flush=True)

    calibrator_cls = _make_calibrator_class(trt, calibrator_kind)
    calibrator = calibrator_cls(calib_images, cache_path, rebuild_cache)
    config.int8_calibrator = calibrator

    t0 = time.perf_counter()
    try:
        serialized = builder.build_serialized_network(network, config)
    finally:
        calibrator.free()
    elapsed_s = time.perf_counter() - t0

    if serialized is None:
        raise RuntimeError("TensorRT build_serialized_network returned None")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(bytes(serialized))
    size_mib = output_path.stat().st_size / (1024 * 1024)
    print(
        f"[build] SUCCESS: {output_path} ({size_mib:.2f} MiB) built in {elapsed_s:.1f}s "
        f"(TensorRT {trt.__version__})",
        flush=True,
    )


def _resize_logits_to_mask(logits_2hw: np.ndarray, target_hw: tuple[int, int]) -> np.ndarray:
    """Resize 2-channel float32 logits onto the native image grid BEFORE argmax (AGENTS.md contract)."""
    th, tw = target_hw
    ch0 = cv2.resize(logits_2hw[0], (tw, th), interpolation=cv2.INTER_LINEAR)
    ch1 = cv2.resize(logits_2hw[1], (tw, th), interpolation=cv2.INTER_LINEAR)
    return (ch1 > ch0).astype(np.uint8)


def _confusion_metrics(tp: int, fp: int, fn: int, tn: int) -> dict[str, float]:
    iou = tp / max(1, tp + fp + fn)
    prec = tp / max(1, tp + fp)
    rec = tp / max(1, tp + fn)
    bg_fpr = fp / max(1, fp + tn)
    return {
        "sidewalk_iou_pct": round(100.0 * iou, 4),
        "precision_pct": round(100.0 * prec, 4),
        "recall_pct": round(100.0 * rec, 4),
        "bg_false_positive_pct": round(100.0 * bg_fpr, 4),
    }


def eval_models(
    models_dir: Path,
    model_versions: list[str],
    ref_version: str,
    warmup: int,
    out_path: Path | None,
) -> None:
    manifest = load_model_viewer_manifest()
    eval_items: list[dict[str, Any]] = []
    for frame in manifest.get("frames", []):
        if not frame.get("reference"):
            continue
        img_path = MODEL_VIEWER_DIR / frame["image"]
        ref_path = MODEL_VIEWER_DIR / frame["reference"]["path"]
        if not img_path.is_file() or not ref_path.is_file():
            continue
        bgr = cv2.imread(str(img_path), cv2.IMREAD_COLOR)
        ref_mask = cv2.imread(str(ref_path), cv2.IMREAD_UNCHANGED)
        if bgr is None or ref_mask is None:
            continue
        arr = preprocess_frame(bgr, "5.D", INPUT_HW)
        eval_items.append({
            "id": frame["id"],
            "role": (frame.get("split_roles") or {}).get("5.D", "unknown"),
            "run": frame.get("recording_run", ""),
            "tensor": arr,
            "ref_mask": ref_mask,
            "native_hw": ref_mask.shape[:2],
        })

    if not eval_items:
        raise RuntimeError("No reference-masked frames found in model-viewer")

    n_valtest = sum(1 for item in eval_items if item["role"] in ("validation", "test"))
    print(
        f"[eval] loaded {len(eval_items)} reference-masked frames "
        f"({n_valtest} untouched val+test, {len(eval_items) - n_valtest} train; 0 calibration overlap)",
        flush=True,
    )

    ordered_versions = [ref_version] + [v for v in model_versions if v != ref_version]
    ref_logits_list: list[np.ndarray] = []
    ref_pred_masks: list[np.ndarray] = []
    ref_iou_all: float | None = None
    ref_iou_vt: float | None = None

    report_rows: list[dict[str, Any]] = []

    for ver in ordered_versions:
        prov, runner, _ = load_runner(ver, models_dir, "CUDAExecutionProvider")
        is_trt = isinstance(runner, TensorRTEngineRunner)
        in_name = None if is_trt else runner.get_inputs()[0].name

        # Warm up GPU kernels on frame 0 before timing.
        x0 = eval_items[0]["tensor"]
        for _ in range(warmup):
            if is_trt:
                runner.run_preprocessed(x0)
            else:
                runner.run(None, {in_name: x0})

        infer_ms: list[float] = []
        cm_all = [0, 0, 0, 0]  # tp, fp, fn, tn
        cm_vt = [0, 0, 0, 0]
        agree_px_all = 0
        total_px_all = 0
        agree_px_vt = 0
        total_px_vt = 0
        logit_abs_sum = 0.0
        logit_elem_cnt = 0
        logit_abs_max = 0.0

        for idx, item in enumerate(eval_items):
            x = item["tensor"]
            t0 = time.perf_counter()
            if is_trt:
                out = runner.run_preprocessed(x)
            else:
                out = runner.run(None, {in_name: x})[0]
            infer_ms.append((time.perf_counter() - t0) * 1000.0)

            logits = out[0]  # [2, 540, 960] float32
            pred_mask = _resize_logits_to_mask(logits, item["native_hw"])

            ref_m = item["ref_mask"]
            valid = ref_m != 255
            gt_pos = ref_m == 1
            gt_neg = ref_m == 0
            pr_pos = pred_mask == 1
            pr_neg = pred_mask == 0

            tp = int(np.sum(valid & gt_pos & pr_pos))
            fp = int(np.sum(valid & gt_neg & pr_pos))
            fn = int(np.sum(valid & gt_pos & pr_neg))
            tn = int(np.sum(valid & gt_neg & pr_neg))

            cm_all[0] += tp
            cm_all[1] += fp
            cm_all[2] += fn
            cm_all[3] += tn
            is_vt = item["role"] in ("validation", "test")
            if is_vt:
                cm_vt[0] += tp
                cm_vt[1] += fp
                cm_vt[2] += fn
                cm_vt[3] += tn

            if ver == ref_version:
                ref_logits_list.append(logits.astype(np.float32, copy=True))
                ref_pred_masks.append(pred_mask)
            else:
                diff = np.abs(logits.astype(np.float32) - ref_logits_list[idx])
                logit_abs_sum += float(np.sum(diff))
                logit_elem_cnt += int(diff.size)
                logit_abs_max = max(logit_abs_max, float(np.max(diff)))
                eq = int(np.sum(pred_mask == ref_pred_masks[idx]))
                agree_px_all += eq
                total_px_all += int(pred_mask.size)
                if is_vt:
                    agree_px_vt += eq
                    total_px_vt += int(pred_mask.size)

        del runner
        gc.collect()

        m_all = _confusion_metrics(*cm_all)
        m_vt = _confusion_metrics(*cm_vt)
        lat = summarize_ms(infer_ms)

        if ver == ref_version:
            ref_iou_all = m_all["sidewalk_iou_pct"]
            ref_iou_vt = m_vt["sidewalk_iou_pct"]
            agree_all_pct = 100.0
            agree_vt_pct = 100.0
            mean_ldiff = 0.0
            max_ldiff = 0.0
            iou_drop_all = 0.0
            iou_drop_vt = 0.0
            gate_status = "REF"
        else:
            agree_all_pct = round(100.0 * agree_px_all / max(1, total_px_all), 4)
            agree_vt_pct = round(100.0 * agree_px_vt / max(1, total_px_vt), 4)
            mean_ldiff = round(logit_abs_sum / max(1, logit_elem_cnt), 5)
            max_ldiff = round(logit_abs_max, 5)
            iou_drop_all = round((ref_iou_all or 0.0) - m_all["sidewalk_iou_pct"], 4)
            iou_drop_vt = round((ref_iou_vt or 0.0) - m_vt["sidewalk_iou_pct"], 4)
            passed = (
                iou_drop_all <= IOU_DROP_GATE_PCT
                and iou_drop_vt <= IOU_DROP_GATE_PCT
                and agree_all_pct >= MASK_AGREE_GATE_PCT
                and agree_vt_pct >= MASK_AGREE_GATE_PCT
            )
            gate_status = "PASS" if passed else "FAIL"

        row = {
            "model": ver,
            "provider": prov,
            "frames_all": len(eval_items),
            "frames_val_test": n_valtest,
            "gpu_infer": lat,
            "all_52": m_all,
            "val_test_10": m_vt,
            "parity_vs_ref": {
                "ref_model": ref_version,
                "mask_agree_all_pct": agree_all_pct,
                "mask_agree_val_test_pct": agree_vt_pct,
                "iou_drop_all_pct": iou_drop_all,
                "iou_drop_val_test_pct": iou_drop_vt,
                "logit_mean_abs_diff": mean_ldiff,
                "logit_max_abs_diff": max_ldiff,
            },
            "gate": gate_status,
        }
        report_rows.append(row)
        print(
            f"[eval] v{ver:4s} ({prov:18s})  "
            f"GPU p50={lat['p50_ms']:6.2f} ms (p99={lat['p99_ms']:6.2f}, {lat['fps_p50']:5.1f} FPS) | "
            f"IoU(val+test)={m_vt['sidewalk_iou_pct']:6.2f}%  IoU(all52)={m_all['sidewalk_iou_pct']:6.2f}%  "
            f"BG-FPR(vt)={m_vt['bg_false_positive_pct']:5.2f}% | "
            f"agree(vt/all)={agree_vt_pct:6.2f}%/{agree_all_pct:6.2f}% | {gate_status}",
            flush=True,
        )

    print("\n### Series 5.D Precision Comparison (Native 1280x720 Mask Evaluation)")
    print(
        "| Model | Provider | GPU p50 / p99 (ms) | FPS | IoU val+test (10) | IoU all (52) | "
        "BG FPR (vt) | Agree vs 5.D (vt / all) | Logit diff (mean / max) | Gate |"
    )
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for r in report_rows:
        lat = r["gpu_infer"]
        vt = r["val_test_10"]
        a52 = r["all_52"]
        p = r["parity_vs_ref"]
        print(
            f"| v{r['model']} | {r['provider']} | {lat['p50_ms']:.2f} / {lat['p99_ms']:.2f} | "
            f"{lat['fps_p50']:.1f} | {vt['sidewalk_iou_pct']:.2f}% | {a52['sidewalk_iou_pct']:.2f}% | "
            f"{vt['bg_false_positive_pct']:.2f}% | {p['mask_agree_val_test_pct']:.2f}% / {p['mask_agree_all_pct']:.2f}% | "
            f"{p['logit_mean_abs_diff']:.4f} / {p['logit_max_abs_diff']:.4f} | **{r['gate']}** |"
        )

    if out_path is not None:
        payload = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "ref_model": ref_version,
            "gates": {
                "max_iou_drop_pct": IOU_DROP_GATE_PCT,
                "min_mask_agree_pct": MASK_AGREE_GATE_PCT,
            },
            "results": report_rows,
        }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\n[eval] saved report -> {out_path}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", required=True, choices=["build", "eval"])
    ap.add_argument("--models-dir", default=str(DEFAULT_MODELS_DIR))
    ap.add_argument("--onnx", default=str(DEFAULT_MODELS_DIR / "SidewalkPilot-v5.D.onnx"))
    ap.add_argument("--output", default=str(DEFAULT_MODELS_DIR / "SidewalkPilot-v5.Dq.engine"))
    ap.add_argument("--calib-dir", default=None, help="Optional custom folder of training frames (defaults to 127 disjoint repo frames)")
    ap.add_argument("--max-calib", type=int, default=500, help="Max calibration frames to use (default: 500)")
    ap.add_argument("--calibrator", choices=["entropy", "minmax"], default="entropy")
    ap.add_argument("--precision-mode", choices=["int8", "int8-guarded"], default="int8")
    ap.add_argument("--cache", default=None, help="Calibration cache path (default: /tmp/SidewalkPilot-v5.D_<calibrator>.cache)")
    ap.add_argument("--rebuild-cache", action="store_true", help="Ignore any existing calibration cache")
    ap.add_argument("--workspace-mb", type=int, default=1024, help="TensorRT builder workspace MiB (default: 1024)")
    ap.add_argument("--models", default="5.D,5.Dt,5.Dq", help="Comma-separated models for --mode eval")
    ap.add_argument("--ref", default="5.D", help="FP32 reference model for --mode eval (default: 5.D)")
    ap.add_argument("--warmup", type=int, default=5, help="Warmup passes per model for --mode eval")
    ap.add_argument("--out", default=None, help="Optional JSON output path for --mode eval")
    args = ap.parse_args()

    if args.mode == "build":
        cache_path = Path(args.cache) if args.cache else Path(f"/tmp/SidewalkPilot-v5.D_{args.calibrator}.cache")
        build_int8_engine(
            onnx_path=Path(args.onnx),
            output_path=Path(args.output),
            calib_dir=Path(args.calib_dir) if args.calib_dir else None,
            max_calib=args.max_calib,
            calibrator_kind=args.calibrator,
            precision_mode=args.precision_mode,
            cache_path=cache_path,
            rebuild_cache=args.rebuild_cache,
            workspace_mb=args.workspace_mb,
        )
        return 0

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    eval_models(
        models_dir=Path(args.models_dir),
        model_versions=models,
        ref_version=args.ref.strip(),
        warmup=args.warmup,
        out_path=Path(args.out) if args.out else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
