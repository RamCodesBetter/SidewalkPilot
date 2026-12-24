#!/usr/bin/env python3
"""Live Series 5 perception-to-control pipeline for Jetson Orin Nano ("Jon").

Runs a Series 5 segmentation model (preferring TensorRT `.engine` such as
`SidewalkPilot-v5.Dq.engine`, with ONNX fallback for bench/Mac testing) followed by:
  1. Logit decoding & conservative sidewalk cleanup (`step1_decode`)
  2. Calibrated metric BEV projection & free-space inflation (`step2_bev`)
  3. Continuity-aware clearance planner + 2D corner fallback (`step3_planner`)
  4. Pure Pursuit steering & adaptive normalized throttle (`step4_control`)

Emits `(logical_steering_deg, adaptive_norm_throttle, telemetry_9f)` over the existing
60-byte TCP `>15f` reply contract without altering Series 1-4 models.
"""
from __future__ import annotations

import ctypes
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

import cv2
import numpy as np

_RC_CAR_APP_DIR = Path(__file__).resolve().parent
DEFAULT_CAMERA_CALIBRATION_PATH = _RC_CAR_APP_DIR / "camera_ground_calibration.json"

try:
    from .segmentation_decode import (
        DEFAULT_INPUT_SIZE,
        CleanupConfig,
        Series5OnnxRunner,
        clean_sidewalk_mask_fast,
        decode_raw_mask_and_diff,
    )
    from .bev_projection import BevGridSpec, BevProjector
    from .bev_path_planner import PlannerConfig, plan_bev_path
    from .pure_pursuit_control import ControllerConfig, Step4Controller
except ImportError:
    from segmentation_decode import (
        DEFAULT_INPUT_SIZE,
        CleanupConfig,
        Series5OnnxRunner,
        clean_sidewalk_mask_fast,
        decode_raw_mask_and_diff,
    )
    from bev_projection import BevGridSpec, BevProjector
    from bev_path_planner import PlannerConfig, plan_bev_path
    from pure_pursuit_control import ControllerConfig, Step4Controller

_IMAGENET_MEAN_RGB_255 = (0.485 * 255.0, 0.456 * 255.0, 0.406 * 255.0)
_IMAGENET_INV_STD_255 = (
    1.0 / (np.array([0.229, 0.224, 0.225], dtype=np.float32) * 255.0)
)[None, :, None, None]


# Packed into the 9 spare float32 slots of the existing >15f Jon -> Pi reply.
S5_TELEMETRY_VALID = 0
S5_TELEMETRY_CURVATURE_RAD_M = 1
S5_TELEMETRY_MIN_EDGE_BUFFER_M = 2
S5_TELEMETRY_PATH_LENGTH_M = 3
S5_TELEMETRY_MEAN_PROB = 4
S5_TELEMETRY_MODEL_MS = 5
S5_TELEMETRY_BEV_MS = 6
S5_TELEMETRY_PLAN_MS = 7
S5_TELEMETRY_PLANNER_MODE = 8  # 1=forward_slice, 2=corner_dp_2d, 10..16=invalid reason codes

S5_INVALID_REASON_CODES = {
    "no_safe_space": 10.0,
    "no_start_corridor": 11.0,
    "path_too_short": 12.0,
    "low_clearance": 13.0,
    "low_conf": 14.0,
    "high_curv": 15.0,
    "geom_invalid": 16.0,
}


def _encode_invalid_reason_id(plan: dict[str, Any], control: dict[str, Any]) -> float:
    reason = str(plan.get("invalid_reason") or control.get("stop_reason") or "").lower()
    if "no_safe_free_space" in reason:
        return S5_INVALID_REASON_CODES["no_safe_space"]
    if "no_safe_corridor" in reason or "no_reachable_start" in reason:
        return S5_INVALID_REASON_CODES["no_start_corridor"]
    if "path_too_short" in reason or "reachable_length" in reason:
        return S5_INVALID_REASON_CODES["path_too_short"]
    if "clearance_below_minimum" in reason:
        return S5_INVALID_REASON_CODES["low_clearance"]
    if "low_path_confidence" in reason:
        return S5_INVALID_REASON_CODES["low_conf"]
    if "excessive_curvature" in reason:
        return S5_INVALID_REASON_CODES["high_curv"]
    if "geometry_invalid" in reason:
        return S5_INVALID_REASON_CODES["geom_invalid"]
    return 0.0


def _import_tensorrt() -> Any:
    try:
        import tensorrt as trt
        return trt
    except ImportError:
        for sys_dist in (
            f"/usr/lib/python{sys.version_info.major}.{sys.version_info.minor}/dist-packages",
            "/usr/lib/python3/dist-packages",
        ):
            if Path(sys_dist).is_dir() and sys_dist not in sys.path:
                sys.path.append(sys_dist)
        import tensorrt as trt
        return trt


def _load_cudart() -> ctypes.CDLL:
    candidates = [
        "libcudart.so",
        "libcudart.so.12",
        "libcudart.so.11.0",
        "/usr/local/cuda/lib64/libcudart.so",
        "/usr/local/cuda-12.6/lib64/libcudart.so",
    ]
    last_err: Exception | None = None
    for cand in candidates:
        try:
            lib = ctypes.CDLL(cand)
            lib.cudaMalloc.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_size_t]
            lib.cudaMalloc.restype = ctypes.c_int
            lib.cudaFree.argtypes = [ctypes.c_void_p]
            lib.cudaFree.restype = ctypes.c_int
            lib.cudaMemcpyAsync.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_size_t,
                ctypes.c_int,
                ctypes.c_void_p,
            ]
            lib.cudaMemcpyAsync.restype = ctypes.c_int
            lib.cudaStreamCreate.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
            lib.cudaStreamCreate.restype = ctypes.c_int
            lib.cudaStreamSynchronize.argtypes = [ctypes.c_void_p]
            lib.cudaStreamSynchronize.restype = ctypes.c_int
            lib.cudaStreamDestroy.argtypes = [ctypes.c_void_p]
            lib.cudaStreamDestroy.restype = ctypes.c_int
            return lib
        except OSError as exc:
            last_err = exc
    raise RuntimeError(f"Could not load CUDA runtime library (libcudart.so): {last_err}")


class TensorRTLogitRunner:
    """Minimal TensorRT `.engine` runner via ctypes `libcudart` (no pycuda/PyTorch CUDA)."""

    _H2D = 1
    _D2H = 2

    def __init__(self, engine_path: Path):
        self.engine_path = Path(engine_path)
        self.cudart = _load_cudart()
        self.trt = _import_tensorrt()
        self.dev_buffers: dict[str, ctypes.c_void_p] = {}
        self.stream = ctypes.c_void_p()
        self._cuda_check(self.cudart.cudaStreamCreate(ctypes.byref(self.stream)), "cudaStreamCreate")

        logger = self.trt.Logger(self.trt.Logger.WARNING)
        runtime = self.trt.Runtime(logger)
        self.engine = runtime.deserialize_cuda_engine(self.engine_path.read_bytes())
        if self.engine is None:
            raise RuntimeError(f"Failed to deserialize TensorRT engine: {self.engine_path}")
        self.context = self.engine.create_execution_context()
        self.backend = f"tensorrt:{self.trt.__version__}"
        self.use_v3 = hasattr(self.engine, "num_io_tensors")

        self.input_names: list[str] = []
        self.output_names: list[str] = []
        self.shapes: dict[str, tuple[int, ...]] = {}
        self.dtypes: dict[str, np.dtype] = {}
        self.host_outputs: dict[str, np.ndarray] = {}

        if self.use_v3:
            for idx in range(self.engine.num_io_tensors):
                name = self.engine.get_tensor_name(idx)
                shape = tuple(int(d) for d in self.engine.get_tensor_shape(name))
                dtype = self._trt_to_np_dtype(self.engine.get_tensor_dtype(name))
                is_in = self.engine.get_tensor_mode(name) == self.trt.TensorIOMode.INPUT
                self._alloc_tensor(name, shape, dtype, is_in)
        else:
            for idx in range(self.engine.num_bindings):
                name = self.engine.get_binding_name(idx)
                shape = tuple(int(d) for d in self.engine.get_binding_shape(idx))
                dtype = self._trt_to_np_dtype(self.engine.get_binding_dtype(idx))
                self._alloc_tensor(name, shape, dtype, bool(self.engine.binding_is_input(idx)))

        in_shape = self.shapes[self.input_names[0]]  # [1, 3, H, W]
        self.input_size = (int(in_shape[3]), int(in_shape[2]))  # (W, H)

    @staticmethod
    def _cuda_check(err: int, op: str) -> None:
        if err != 0:
            raise RuntimeError(f"{op} failed with cudaError={err}")

    def _trt_to_np_dtype(self, trt_dtype: Any) -> np.dtype:
        trt = self.trt
        if hasattr(trt, "nptype"):
            return np.dtype(trt.nptype(trt_dtype))
        mapping = {
            trt.float32: np.float32,
            trt.float16: np.float16,
            trt.int32: np.int32,
            trt.int8: np.int8,
            trt.bool: np.bool_,
        }
        return np.dtype(mapping.get(trt_dtype, np.float32))

    def _alloc_tensor(self, name: str, shape: tuple[int, ...], dtype: np.dtype, is_input: bool) -> None:
        self.shapes[name] = shape
        self.dtypes[name] = dtype
        nbytes = int(np.prod(shape)) * dtype.itemsize
        dev_ptr = ctypes.c_void_p()
        self._cuda_check(self.cudart.cudaMalloc(ctypes.byref(dev_ptr), nbytes), f"cudaMalloc({name})")
        self.dev_buffers[name] = dev_ptr
        if is_input:
            self.input_names.append(name)
        else:
            self.output_names.append(name)
            self.host_outputs[name] = np.empty(shape, dtype=dtype)

    def infer_logits_from_blob(self, blob: np.ndarray) -> np.ndarray:
        in_name = self.input_names[0]
        out_name = self.output_names[0]
        host_in = np.ascontiguousarray(blob, dtype=self.dtypes[in_name])
        self._cuda_check(
            self.cudart.cudaMemcpyAsync(
                self.dev_buffers[in_name],
                ctypes.c_void_p(host_in.ctypes.data),
                host_in.nbytes,
                self._H2D,
                self.stream,
            ),
            "cudaMemcpyAsync(H2D)",
        )
        stream_handle = int(self.stream.value or 0)
        if self.use_v3:
            for name, dev_ptr in self.dev_buffers.items():
                self.context.set_tensor_address(name, int(dev_ptr.value))
            ok = self.context.execute_async_v3(stream_handle=stream_handle)
        else:
            bindings = [
                int(self.dev_buffers[self.engine.get_binding_name(i)].value)
                for i in range(self.engine.num_bindings)
            ]
            ok = self.context.execute_async_v2(bindings=bindings, stream_handle=stream_handle)
        if not ok:
            raise RuntimeError("TensorRT execute_async failed")

        host_out = self.host_outputs[out_name]
        self._cuda_check(
            self.cudart.cudaMemcpyAsync(
                ctypes.c_void_p(host_out.ctypes.data),
                self.dev_buffers[out_name],
                host_out.nbytes,
                self._D2H,
                self.stream,
            ),
            "cudaMemcpyAsync(D2H)",
        )
        self._cuda_check(self.cudart.cudaStreamSynchronize(self.stream), "cudaStreamSynchronize")
        arr = np.asarray(host_out, dtype=np.float32)
        if arr.ndim == 4:
            arr = arr[0]
        return arr

    def close(self) -> None:
        cudart = getattr(self, "cudart", None)
        if cudart is None:
            return
        for ptr in list(getattr(self, "dev_buffers", {}).values()):
            if ptr and ptr.value:
                cudart.cudaFree(ptr)
        self.dev_buffers = {}
        stream = getattr(self, "stream", None)
        if stream and stream.value:
            cudart.cudaStreamDestroy(stream)
            self.stream = ctypes.c_void_p()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def preprocess_bgr_for_series5(
    frame_bgr: np.ndarray,
    input_size: tuple[int, int] = DEFAULT_INPUT_SIZE,
) -> np.ndarray:
    """Convert BGR frame to ImageNet-normalized [1, 3, H, W] FP32 RGB tensor."""
    in_w, in_h = input_size
    if frame_bgr.shape[1] != in_w or frame_bgr.shape[0] != in_h:
        resized = cv2.resize(frame_bgr, (in_w, in_h), interpolation=cv2.INTER_LINEAR)
    else:
        resized = frame_bgr
    # Single C++ OpenCV pass: BGR->RGB + float32 + ImageNet mean*255 + HWC->NCHW
    blob = cv2.dnn.blobFromImage(
        resized,
        scalefactor=1.0,
        mean=_IMAGENET_MEAN_RGB_255,
        swapRB=True,
        crop=False,
    )
    blob *= _IMAGENET_INV_STD_255
    return np.ascontiguousarray(blob, dtype=np.float32)


class Series5LivePipeline:
    """Full live Series 5 stack: TensorRT/ONNX -> Step 1 -> Step 2 -> Step 3 -> Step 4."""

    def __init__(
        self,
        model_path: str | Path,
        calibration_path: str | Path = DEFAULT_CAMERA_CALIBRATION_PATH,
        cleanup_config: CleanupConfig = CleanupConfig(),
        grid_spec: BevGridSpec = BevGridSpec(),
        planner_config: PlannerConfig = PlannerConfig(),
        controller_config: ControllerConfig = ControllerConfig(throttle_mode="adaptive"),
    ):
        self.model_path = Path(model_path)
        self.calibration_path = Path(calibration_path)
        if not self.calibration_path.is_file():
            raise FileNotFoundError(f"Camera ground calibration not found: {self.calibration_path}")

        self.calibration = json.loads(self.calibration_path.read_text())
        self.cleanup_config = cleanup_config
        self.planner_config = planner_config
        self.projector = BevProjector(self.calibration, grid=grid_spec)
        self.controller = Step4Controller(config=controller_config, calibration=self.calibration)
        self._last_infer_ts: float | None = None

        if self.model_path.suffix.lower() == ".engine":
            self._trt_runner: TensorRTLogitRunner | None = TensorRTLogitRunner(self.model_path)
            self._onnx_runner: Series5OnnxRunner | None = None
            self.input_size = self._trt_runner.input_size
            self.backend = self._trt_runner.backend
        else:
            self._trt_runner = None
            self._onnx_runner = Series5OnnxRunner(self.model_path, input_size=DEFAULT_INPUT_SIZE)
            self.input_size = self._onnx_runner.input_size
            self.backend = self._onnx_runner.backend

        self.width, self.height = self.input_size
        self._live_cleanup_config = self.cleanup_config.scaled(
            float(self.width) / float(self.projector.image_w),
            float(self.height) / float(self.projector.image_h),
        )
        # Pre-warm scaled BEV LUT at startup (avoids first-frame allocation)
        self.projector._maps_for_shape((self.height, self.width))

    def reset(self) -> None:
        """Reset rate-limiting steering state between autonomous runs or client reconnects."""
        self.controller.reset()
        self._last_infer_ts = None

    def close(self) -> None:
        if self._trt_runner is not None:
            self._trt_runner.close()

    def _infer_logits(self, frame_bgr: np.ndarray) -> np.ndarray:
        blob = preprocess_bgr_for_series5(frame_bgr, input_size=self.input_size)
        if self._trt_runner is not None:
            return self._trt_runner.infer_logits_from_blob(blob)
        assert self._onnx_runner is not None
        if self._onnx_runner._ort_session is not None:
            out = self._onnx_runner._ort_session.run(None, {self._onnx_runner._ort_input_name: blob})[0]
        else:
            assert self._onnx_runner._cv_net is not None
            self._onnx_runner._cv_net.setInput(blob)
            out = self._onnx_runner._cv_net.forward()
        arr = np.asarray(out, dtype=np.float32)
        if arr.ndim == 4:
            arr = arr[0]
        return arr

    def infer(self, frame_bgr: np.ndarray) -> tuple[float, float, np.ndarray]:
        """Run full Series 5 stack on one BGR frame.

        Returns `(logical_steering_deg, adaptive_norm_throttle, telemetry_9f)`.
        """
        now = time.perf_counter()
        if self._last_infer_ts is None:
            dt_s = 0.033
        else:
            dt_s = max(0.01, min(0.25, now - self._last_infer_ts))
        self._last_infer_ts = now

        native_h, native_w = frame_bgr.shape[:2]
        t_model0 = time.perf_counter()
        logits = self._infer_logits(frame_bgr)
        model_ms = (time.perf_counter() - t_model0) * 1000.0

        # Decode & clean directly on native model logit grid (960x540 -> 44% fewer pixels,
        # zero 960x540->1280x720 upsample); BevProjector scales LUTs to match calibration.
        logit_h, logit_w = int(logits.shape[1]), int(logits.shape[2])
        raw_mask, logit_diff = decode_raw_mask_and_diff(logits, target_size=(logit_w, logit_h))
        cleanup_cfg = (
            self._live_cleanup_config
            if (logit_w == self.width and logit_h == self.height)
            else self.cleanup_config.scaled(
                float(logit_w) / float(self.projector.image_w),
                float(logit_h) / float(self.projector.image_h),
            )
        )
        cleaned_mask = clean_sidewalk_mask_fast(raw_mask, config=cleanup_cfg)
        bev = self.projector.project_step1_to_bev(cleaned_mask, logit_diff, p_is_logit_diff=True)
        plan = plan_bev_path(bev, self.calibration, config=self.planner_config, live_minimal=True)
        control = self.controller.compute(plan, dt_s=dt_s, apply_rate_limit=True)

        steer = float(control["steering"]["logical_deg"])
        valid = bool(control["valid"]) and not bool(control["stop_requested"])
        throttle = float(control["throttle"]["normalized_throttle"]) if valid else 0.0
        if not math.isfinite(steer):
            steer = 90.0
            valid = False
            throttle = 0.0
        steer = max(0.0, min(180.0, steer))
        throttle = max(0.0, min(1.0, throttle if math.isfinite(throttle) else 0.0))

        metrics = plan.get("metrics", {})
        mode_name = str(plan.get("planner_mode", ""))
        if valid:
            mode_id = 1.0 if mode_name == "forward_slice" else (2.0 if mode_name == "corner_dp_2d" else 0.0)
        else:
            mode_id = _encode_invalid_reason_id(plan, control)
        telemetry = np.array(
            [
                1.0 if valid else 0.0,
                float(control["steering"].get("curvature_inv_m", 0.0) or 0.0),
                float(metrics.get("min_edge_buffer_m", 0.0) or 0.0),
                float(metrics.get("path_length_m", 0.0) or 0.0),
                float(metrics.get("mean_p_sidewalk", 0.0) or 0.0),
                float(model_ms),
                float(bev["stats"].get("bev_stage_ms", 0.0) or 0.0),
                float(metrics.get("planner_stage_ms", 0.0) or 0.0),
                float(mode_id),
            ],
            dtype=np.float32,
        )
        telemetry = np.where(np.isfinite(telemetry), telemetry, 0.0).astype(np.float32)
        return steer, throttle, telemetry
