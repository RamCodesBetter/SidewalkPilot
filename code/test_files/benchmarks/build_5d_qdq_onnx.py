#!/usr/bin/env python3
"""Build a TensorRT 10.3 Explicit Q/DQ INT8 ONNX model (SidewalkPilot-v5.Dq.onnx) from v5.D.

Places symmetric INT8 QuantizeLinear/DequantizeLinear (Q/DQ) nodes around heavy
Conv/MatMul/Gemm layers while keeping fragile layers (stem conv, final 2-class
logit head, optional 7x7 depthwise convs, LayerNorm, GroupNorm, GELU, Resize) in
FP16. TensorRT 10.3 fuses Q -> DQ -> Conv2d directly into INT8 Tensor Core
kernels (int8 x int8 -> int32 accumulate -> scale -> + bias -> FP16 GELU/Norm).

Backends:
  --backend auto      Uses nvidia-modelopt if installed (preferred on RTX PC),
                      otherwise falls back to onnxruntime.quantization QDQ
                      (streaming CalibrationDataReader, low RAM, works on PC/Jetson/Mac).
  --backend modelopt  Force NVIDIA ModelOpt (pip install nvidia-modelopt[onnx]).
  --backend ort       Force onnxruntime.quantization with TRT-10 symmetric Q/DQ options.

Typical workflow:
  1) Inspect which layers in v5.D.onnx will be quantized vs kept FP16:
       python3 build_5d_qdq_onnx.py --inspect-only

  2) Generate portable SidewalkPilot-v5.Dq.onnx (on RTX PC or Jetson Orin Nano):
       python3 build_5d_qdq_onnx.py
       # Or with a larger PC calibration folder (up to 500 disjoint frames):
       python3 build_5d_qdq_onnx.py --calib-dir /path/to/5d_train_images --max-calib 500

  3) Copy SidewalkPilot-v5.Dq.onnx to Jetson Orin Nano (/nvme/rc_car_code/code/ai_models/),
     then compile its native Orin TensorRT engine (never transfer .engine across GPUs!):
       /usr/src/tensorrt/bin/trtexec \\
         --onnx=/nvme/rc_car_code/code/ai_models/SidewalkPilot-v5.Dq.onnx \\
         --saveEngine=/nvme/rc_car_code/code/ai_models/SidewalkPilot-v5.Dq.engine \\
         --fp16 --int8 --warmUp=2000 --iterations=50

  4) Evaluate FP32 (5.D) vs FP16 (5.Dt) vs Explicit INT8 (5.Dq) on all 52 real frames:
       python3 build_and_eval_5d_int8.py --mode eval --models 5.D,5.Dt,5.Dq --out bench_5d_precision_eval.json
"""

from __future__ import annotations

import argparse
import gc
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

# Ensure sibling benchmark helpers are importable regardless of cwd.
THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

from benchmark_pi_vs_jetson import (  # noqa: E402
    DEFAULT_MODELS_DIR,
    preprocess_frame,
)
from build_and_eval_5d_int8 import (  # noqa: E402
    INPUT_HW,
    collect_calibration_images,
)

QUANT_OP_TYPES = ("Conv", "Gemm", "MatMul")


def _get_conv_group(node: Any) -> int:
    for attr in node.attribute:
        if attr.name == "group":
            return int(attr.i)
    return 1


def _get_conv_kernel(node: Any) -> tuple[int, ...]:
    for attr in node.attribute:
        if attr.name == "kernel_shape":
            return tuple(int(v) for v in attr.ints)
    return ()


def inspect_quant_targets(
    onnx_path: Path,
    *,
    keep_stem_fp16: bool = True,
    keep_head_fp16: bool = True,
    skip_depthwise: bool = True,
) -> dict[str, Any]:
    """Classify Conv/Gemm/MatMul nodes in v5.D.onnx into INT8 Q/DQ targets vs FP16 exclusions."""
    import onnx

    model = onnx.load(str(onnx_path), load_external_data=False)
    graph = model.graph
    output_names = {out.name for out in graph.output}

    conv_nodes = [n for n in graph.node if n.op_type == "Conv"]
    quant_candidates = [n for n in graph.node if n.op_type in QUANT_OP_TYPES]
    if not conv_nodes:
        raise RuntimeError(f"No Conv nodes found in {onnx_path}")

    stem_name = conv_nodes[0].name
    # Final logit head: conv writing directly to graph output, or last Conv in topological order.
    head_nodes = [n.name for n in conv_nodes if any(o in output_names for o in n.output)]
    head_name = head_nodes[-1] if head_nodes else conv_nodes[-1].name

    excluded: list[str] = []
    excluded_reasons: dict[str, str] = {}
    quantized: list[str] = []
    depthwise_count = 0

    for node in quant_candidates:
        name = node.name
        if not name:
            continue
        if keep_stem_fp16 and name == stem_name:
            excluded.append(name)
            excluded_reasons[name] = "stem_conv"
            continue
        if keep_head_fp16 and name == head_name:
            excluded.append(name)
            excluded_reasons[name] = "logit_head"
            continue
        if node.op_type == "Conv":
            grp = _get_conv_group(node)
            if grp > 1:
                depthwise_count += 1
                if skip_depthwise:
                    excluded.append(name)
                    excluded_reasons[name] = f"depthwise_group={grp}_k={_get_conv_kernel(node)}"
                    continue
        quantized.append(name)

    return {
        "opset": [imp.version for imp in model.opset_import if imp.domain in ("", "ai.onnx")],
        "input_name": graph.input[0].name,
        "output_name": graph.output[0].name,
        "total_nodes": len(graph.node),
        "total_conv_gemm_matmul": len(quant_candidates),
        "depthwise_conv_count": depthwise_count,
        "stem_node": stem_name,
        "head_node": head_name,
        "quantized_nodes": quantized,
        "excluded_nodes": excluded,
        "excluded_reasons": excluded_reasons,
    }


def _load_bgr_frame(path: Path) -> np.ndarray:
    import cv2

    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError(f"Failed to read calibration image: {path}")
    return img


def quantize_with_ort(
    onnx_path: Path,
    output_path: Path,
    calib_images: list[Path],
    *,
    input_name: str,
    nodes_to_exclude: list[str],
    calibrator: str,
) -> None:
    """Build Explicit Q/DQ ONNX via onnxruntime.quantization with TensorRT-10 symmetric settings."""
    from onnxruntime.quantization import (
        CalibrationDataReader,
        CalibrationMethod,
        QuantFormat,
        QuantType,
        quantize_static,
    )

    class _SidewalkDataReader(CalibrationDataReader):
        def __init__(self, paths: list[Path], in_name: str):
            self._paths = paths
            self._in_name = in_name
            self._idx = 0

        def get_next(self) -> dict[str, np.ndarray] | None:
            if self._idx >= len(self._paths):
                return None
            p = self._paths[self._idx]
            self._idx += 1
            if self._idx == 1 or self._idx % 25 == 0 or self._idx == len(self._paths):
                print(f"[calib:ort] {self._idx}/{len(self._paths)} ({p.name})", flush=True)
            tensor = preprocess_frame(_load_bgr_frame(p), "5.D", INPUT_HW)
            return {self._in_name: tensor}

        def rewind(self) -> None:
            self._idx = 0

    method = CalibrationMethod.MinMax if calibrator == "minmax" else CalibrationMethod.Entropy
    reader = _SidewalkDataReader(calib_images, input_name)

    # TensorRT 10.3 requirements for clean INT8 Tensor Core Conv fusion:
    # - Symmetric INT8 (zero_point = 0) on both activations and weights
    # - Explicit Q/DQ pairs on weights and dedicated Q/DQ per branch (critical for U-Net skips)
    # - Keep biases in FP32 (TensorRT 10.3 rejects INT32 DequantizeLinear on bias tensors)
    extra_options = {
        "ActivationSymmetric": True,
        "WeightSymmetric": True,
        "AddQDQPairToWeight": True,
        "DedicatedQDQPair": True,
        "QuantizeBias": False,
        "QDQOpTypePerChannelSupportToAxis": {"Conv": 0},
    }

    quantize_static(
        model_input=str(onnx_path),
        model_output=str(output_path),
        calibration_data_reader=reader,
        quant_format=QuantFormat.QDQ,
        op_types_to_quantize=list(QUANT_OP_TYPES),
        per_channel=True,
        activation_type=QuantType.QInt8,
        weight_type=QuantType.QInt8,
        nodes_to_exclude=nodes_to_exclude,
        calibrate_method=method,
        extra_options=extra_options,
    )


def quantize_with_modelopt(
    onnx_path: Path,
    output_path: Path,
    calib_images: list[Path],
    *,
    input_name: str,
    nodes_to_exclude: list[str],
    calibrator: str,
    use_external_data: bool = False,
) -> None:
    """Build Explicit Q/DQ ONNX via NVIDIA ModelOpt (preferred on RTX workstation PC)."""
    import inspect
    from modelopt.onnx.quantization import quantize as mo_quantize

    print(f"[calib:modelopt] loading {len(calib_images)} preprocessed 960x540 frames...", flush=True)
    batches = []
    for idx, p in enumerate(calib_images, start=1):
        if idx == 1 or idx % 50 == 0 or idx == len(calib_images):
            print(f"[calib:modelopt] {idx}/{len(calib_images)} ({p.name})", flush=True)
        batches.append(preprocess_frame(_load_bgr_frame(p), "5.D", INPUT_HW))
    calib_array = np.concatenate(batches, axis=0)  # [N, 3, 540, 960] float32
    del batches
    gc.collect()

    mo_method = "max" if calibrator == "minmax" else "entropy"
    sig = inspect.signature(mo_quantize)
    kwargs: dict[str, Any] = {
        "onnx_path": str(onnx_path),
        "quantize_mode": "int8",
        "calibration_data": {input_name: calib_array},
        "calibration_method": mo_method,
        "output_path": str(output_path),
        "op_types_to_quantize": list(QUANT_OP_TYPES),
        "nodes_to_exclude": nodes_to_exclude,
        "use_external_data_format": use_external_data,
    }
    if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
    mo_quantize(**kwargs)


def fix_trt_qdq_compatibility(onnx_path: Path) -> dict[str, int]:
    """Patch an Explicit Q/DQ ONNX graph in-place for TensorRT 10.3 compatibility:
    1) Fold any INT32-input DequantizeLinear nodes (quantized Conv biases) back into FP32 initializers,
       since TensorRT 10.3 rejects IDequantizeLayer on INT32 tensors.
    2) Cast any all-zero UINT8 zero_point initializers on Q/DQ nodes to INT8.
    """
    import onnx
    from onnx import TensorProto, numpy_helper

    model = onnx.load(str(onnx_path))
    graph = model.graph
    init_map = {init.name: init for init in graph.initializer}

    folded_biases = 0
    cast_uint8_zps = 0
    nodes_to_remove = []
    used_replaced_inits: set[str] = set()

    for node in graph.node:
        if node.op_type == "DequantizeLinear" and len(node.input) >= 2:
            x_name = node.input[0]
            s_name = node.input[1]
            zp_name = node.input[2] if len(node.input) >= 3 else ""
            if x_name in init_map and s_name in init_map:
                x_init = init_map[x_name]
                if x_init.data_type == TensorProto.INT32:
                    x_arr = numpy_helper.to_array(x_init).astype(np.float64)
                    s_arr = numpy_helper.to_array(init_map[s_name]).astype(np.float64)
                    if zp_name and zp_name in init_map:
                        zp_arr = numpy_helper.to_array(init_map[zp_name]).astype(np.float64)
                    else:
                        zp_arr = 0.0
                    fp32_arr = ((x_arr - zp_arr) * s_arr).astype(np.float32)
                    out_name = node.output[0]
                    new_init = numpy_helper.from_array(fp32_arr, name=out_name)
                    graph.initializer.append(new_init)
                    init_map[out_name] = new_init
                    nodes_to_remove.append(node)
                    used_replaced_inits.add(x_name)
                    used_replaced_inits.add(s_name)
                    if zp_name:
                        used_replaced_inits.add(zp_name)
                    folded_biases += 1

    for node in nodes_to_remove:
        graph.node.remove(node)

    # Remove orphaned bias quantization initializers no longer referenced by any remaining node
    if used_replaced_inits:
        still_used = {inp for n in graph.node for inp in n.input}
        for init in list(graph.initializer):
            if init.name in used_replaced_inits and init.name not in still_used:
                graph.initializer.remove(init)
                init_map.pop(init.name, None)

    # Ensure Q/DQ zero_point initializers are INT8 (not UINT8) when value is all zeros
    zp_names = {
        node.input[2]
        for node in graph.node
        if node.op_type in ("QuantizeLinear", "DequantizeLinear") and len(node.input) >= 3 and node.input[2]
    }
    for zp_name in zp_names:
        init = init_map.get(zp_name)
        if init is not None and init.data_type == TensorProto.UINT8:
            arr = numpy_helper.to_array(init)
            if not np.any(arr != 0):
                replacement = numpy_helper.from_array(arr.astype(np.int8), name=zp_name)
                graph.initializer.remove(init)
                graph.initializer.append(replacement)
                init_map[zp_name] = replacement
                cast_uint8_zps += 1

    if folded_biases or cast_uint8_zps:
        onnx.save(model, str(onnx_path))

    return {"folded_int32_biases": folded_biases, "cast_uint8_zero_points": cast_uint8_zps}


def verify_qdq_onnx(output_path: Path) -> dict[str, Any]:
    """Verify the exported Explicit Q/DQ ONNX graph has symmetric INT8 Q/DQ nodes."""
    import onnx
    from onnx import TensorProto, numpy_helper

    model = onnx.load(str(output_path), load_external_data=False)
    graph = model.graph
    q_nodes = [n for n in graph.node if n.op_type == "QuantizeLinear"]
    dq_nodes = [n for n in graph.node if n.op_type == "DequantizeLinear"]
    if not q_nodes or not dq_nodes:
        raise RuntimeError(
            f"Exported model has Q={len(q_nodes)}, DQ={len(dq_nodes)} — expected Explicit Q/DQ nodes!"
        )

    init_map = {init.name: init for init in graph.initializer}
    nonzero_zp = 0
    int32_dq = 0
    for node in q_nodes:
        if len(node.input) >= 3 and node.input[2] in init_map:
            arr = numpy_helper.to_array(init_map[node.input[2]])
            if np.any(arr != 0):
                nonzero_zp += 1
    for node in dq_nodes:
        if node.input and node.input[0] in init_map:
            if init_map[node.input[0]].data_type == TensorProto.INT32:
                int32_dq += 1

    size_mib = output_path.stat().st_size / (1024.0 * 1024.0)
    return {
        "file_size_mib": round(size_mib, 2),
        "quantize_linear_nodes": len(q_nodes),
        "dequantize_linear_nodes": len(dq_nodes),
        "nonzero_zero_points": nonzero_zp,
        "int32_dq_nodes": int32_dq,
    }


def detect_backend(requested: str) -> str:
    if requested != "auto":
        return requested
    try:
        import modelopt.onnx.quantization  # noqa: F401
        return "modelopt"
    except ImportError:
        return "ort"


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--models-dir",
        default=str(DEFAULT_MODELS_DIR),
        help="Directory holding SidewalkPilot-v5.D.onnx (default: code/ai_models)",
    )
    ap.add_argument("--onnx", default=None, help="Explicit input ONNX path (default: SidewalkPilot-v5.D.onnx)")
    ap.add_argument(
        "--output",
        default=None,
        help="Output Explicit Q/DQ ONNX path (default: SidewalkPilot-v5.Dq.onnx in --models-dir)",
    )
    ap.add_argument(
        "--backend",
        choices=("auto", "modelopt", "ort"),
        default="auto",
        help="Quantization backend (default: auto -> nvidia-modelopt if installed, else onnxruntime QDQ)",
    )
    ap.add_argument(
        "--calibrator",
        choices=("entropy", "minmax"),
        default="entropy",
        help="Calibration histogram method (default: entropy)",
    )
    ap.add_argument(
        "--calib-dir",
        default=None,
        help="Optional calibration image folder (defaults to 127 disjoint repo frames)",
    )
    ap.add_argument("--max-calib", type=int, default=500, help="Max calibration images (default: 500)")
    ap.add_argument(
        "--quantize-depthwise",
        action="store_true",
        help="Also place Q/DQ on ConvNeXt 7x7 depthwise convs (default keeps depthwise FP16 for Ampere TRT)",
    )
    ap.add_argument(
        "--quantize-stem",
        action="store_true",
        help="Also place Q/DQ on the first stem conv (default keeps stem FP16)",
    )
    ap.add_argument(
        "--quantize-head",
        action="store_true",
        help="Also place Q/DQ on the final 2-class logit head (default keeps head FP16)",
    )
    ap.add_argument(
        "--inspect-only",
        action="store_true",
        help="Only inspect the v5.D.onnx graph and calibration image count, then exit",
    )
    ap.add_argument(
        "--fix-existing",
        action="store_true",
        help="Patch an already-exported SidewalkPilot-v5.Dq.onnx in-place for TRT 10.3 (folds INT32 bias DQ nodes to FP32)",
    )
    args = ap.parse_args()

    models_dir = Path(args.models_dir).expanduser().resolve()
    onnx_path = Path(args.onnx).expanduser().resolve() if args.onnx else (models_dir / "SidewalkPilot-v5.D.onnx")
    output_path = Path(args.output).expanduser().resolve() if args.output else (models_dir / "SidewalkPilot-v5.Dq.onnx")

    if args.fix_existing:
        if not output_path.is_file():
            raise FileNotFoundError(f"Existing Q/DQ ONNX not found: {output_path}")
        fixes = fix_trt_qdq_compatibility(output_path)
        v = verify_qdq_onnx(output_path)
        print(
            f"[ok] Patched {output_path.name} ({v['file_size_mib']} MiB) | "
            f"folded_int32_biases={fixes['folded_int32_biases']}  "
            f"cast_uint8_zp={fixes['cast_uint8_zero_points']} | "
            f"Q={v['quantize_linear_nodes']}  DQ={v['dequantize_linear_nodes']}  "
            f"int32_dq={v['int32_dq_nodes']}  nonzero_zp={v['nonzero_zero_points']}",
            flush=True,
        )
        return 0

    if not onnx_path.is_file():
        raise FileNotFoundError(f"Input ONNX not found: {onnx_path}")

    calib_dir = Path(args.calib_dir).expanduser().resolve() if args.calib_dir else None
    calib_images, calib_meta = collect_calibration_images(calib_dir, args.max_calib)
    if not calib_images:
        raise RuntimeError("No calibration images found!")

    info = inspect_quant_targets(
        onnx_path,
        keep_stem_fp16=not args.quantize_stem,
        keep_head_fp16=not args.quantize_head,
        skip_depthwise=not args.quantize_depthwise,
    )
    backend = detect_backend(args.backend)

    print("=== SidewalkPilot-v5.Dq Explicit Q/DQ ONNX Plan ===", flush=True)
    print(f"Input ONNX:      {onnx_path} (opset {info['opset']})", flush=True)
    print(f"Output ONNX:     {output_path}", flush=True)
    print(f"Backend:         {backend}  |  Calibrator: {args.calibrator}", flush=True)
    print(f"Calibration set: {len(calib_images)} images ({calib_meta})", flush=True)
    print(
        f"Graph summary:   {info['total_nodes']} total nodes | "
        f"{len(info['quantized_nodes'])}/{info['total_conv_gemm_matmul']} Conv/MatMul -> INT8 Q/DQ | "
        f"{len(info['excluded_nodes'])} excluded to FP16 "
        f"(stem={info['stem_node']}, head={info['head_node']}, depthwise={info['depthwise_conv_count']})",
        flush=True,
    )

    if args.inspect_only:
        return 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    if backend == "modelopt":
        quantize_with_modelopt(
            onnx_path,
            output_path,
            calib_images,
            input_name=info["input_name"],
            nodes_to_exclude=info["excluded_nodes"],
            calibrator=args.calibrator,
        )
    else:
        quantize_with_ort(
            onnx_path,
            output_path,
            calib_images,
            input_name=info["input_name"],
            nodes_to_exclude=info["excluded_nodes"],
            calibrator=args.calibrator,
        )
    elapsed = time.perf_counter() - t0

    fixes = fix_trt_qdq_compatibility(output_path)
    v = verify_qdq_onnx(output_path)
    print(
        f"\n[ok] Built {output_path.name} ({v['file_size_mib']} MiB) in {elapsed:.1f}s | "
        f"folded_int32_biases={fixes['folded_int32_biases']}  "
        f"Q={v['quantize_linear_nodes']}  DQ={v['dequantize_linear_nodes']}  "
        f"int32_dq={v['int32_dq_nodes']}  nonzero_zp={v['nonzero_zero_points']}",
        flush=True,
    )
    if v["nonzero_zero_points"] > 0:
        print(
            "[warn] Some Q nodes have non-zero zero_point; TensorRT prefers symmetric INT8 (zp=0).",
            flush=True,
        )

    print(
        "\nNext on Jetson Orin Nano (after copying SidewalkPilot-v5.Dq.onnx to code/ai_models/):\n"
        "  1) Compile native Orin TensorRT 10.3 engine:\n"
        "       /usr/src/tensorrt/bin/trtexec \\\n"
        "         --onnx=/nvme/rc_car_code/code/ai_models/SidewalkPilot-v5.Dq.onnx \\\n"
        "         --saveEngine=/nvme/rc_car_code/code/ai_models/SidewalkPilot-v5.Dq.engine \\\n"
        "         --fp16 --int8 --warmUp=2000 --iterations=50\n"
        "  2) Evaluate FP32 vs FP16 vs Explicit INT8 on all 52 real sidewalk frames:\n"
        "       python3 build_and_eval_5d_int8.py --mode eval --models 5.D,5.Dt,5.Dq --out bench_5d_precision_eval.json",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
