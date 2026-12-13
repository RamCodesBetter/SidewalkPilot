#!/usr/bin/env python3
"""Read-only tabletop latency benchmark: Raspberry Pi 5 CPU vs. Jetson Orin Nano GPU (+ Ethernet).

Measures real end-to-end latency (p50, p95, p99, mean ms, and effective FPS) across
representative SidewalkPilot ONNX models from Series 1 through Series 5 on port 8770
without touching GPIO, servos, motors, or live autonomous driving controls.

Simple tabletop workflow (with car + dash running in MANUAL mode on Raspberry Pi 5):

  1) Stop the normal inference server on Jetson Orin Nano, then start the single
     benchmark server on port 8770 (serves Series 1–5 on Jetson GPU):
       python3 benchmark_pi_vs_jetson.py --mode jetson-server

  2) On Raspberry Pi 5 (while car + dash run in manual mode):
       python3 benchmark_pi_vs_jetson.py --mode local-cpu --out bench_pi_cpu.json
       python3 benchmark_pi_vs_jetson.py --mode jetson-ethernet --out bench_jetson_eth.json
       python3 benchmark_pi_vs_jetson.py --mode compare --pi-json bench_pi_cpu.json --jetson-json bench_jetson_eth.json

  3) Ctrl+C the benchmark server on Jetson Orin Nano and restart your normal server.
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

try:
    import cv2
except ImportError:
    cv2 = None

try:
    import onnxruntime as ort
except ImportError:
    ort = None

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2]
DEFAULT_MODELS_DIR = REPO_ROOT / "code" / "ai_models"

DEFAULT_MODELS = ("1.9", "2.4", "3.4", "4.0f", "5.D")
DEFAULT_PORT = 8770
BENCH_MAGIC = 0x42  # 'B' — distinct from live car client's 0x80 high-bit v2 header

IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)[:, None, None]
IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)[:, None, None]


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    pos = (len(ordered) - 1) * max(0.0, min(100.0, float(pct))) / 100.0
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] + frac * (ordered[hi] - ordered[lo])


def summarize_ms(values: list[float]) -> dict[str, float]:
    if not values:
        return {
            "mean_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0,
            "min_ms": 0.0, "max_ms": 0.0, "fps_p50": 0.0,
        }
    p50 = percentile(values, 50.0)
    return {
        "mean_ms": round(sum(values) / len(values), 3),
        "p50_ms": round(p50, 3),
        "p95_ms": round(percentile(values, 95.0), 3),
        "p99_ms": round(percentile(values, 99.0), 3),
        "min_ms": round(min(values), 3),
        "max_ms": round(max(values), 3),
        "fps_p50": round(1000.0 / p50, 2) if p50 > 0.0 else 0.0,
    }


def is_series5(version: str) -> bool:
    return version.strip().lower().startswith("5.")


def resolve_onnx_path(version: str, models_dir: Path) -> Path:
    candidate = Path(version).expanduser()
    if candidate.is_file():
        return candidate
    path = models_dir / f"SidewalkPilot-v{version}.onnx"
    if not path.is_file():
        raise FileNotFoundError(f"ONNX model not found: {path}")
    return path


def load_test_frame(image_path: str | None) -> np.ndarray:
    if cv2 is None:
        raise RuntimeError("opencv-python (cv2) is required to run this benchmark")
    if image_path:
        frame = cv2.imread(str(Path(image_path).expanduser()), cv2.IMREAD_COLOR)
        if frame is None:
            raise RuntimeError(f"Could not read image: {image_path}")
        if frame.shape[1] != 1280 or frame.shape[0] != 720:
            frame = cv2.resize(frame, (1280, 720), interpolation=cv2.INTER_AREA)
        return frame
    # Deterministic textured 1280x720 BGR frame so JPEG size (~50-80 KB) matches real camera frames
    rng = np.random.default_rng(42)
    y = np.linspace(0, 255, 720, dtype=np.float32)[:, None]
    x = np.linspace(0, 255, 1280, dtype=np.float32)[None, :]
    base = np.stack([
        (0.5 * y + 0.5 * x) % 255,
        (0.7 * y + 0.3 * np.sin(x / 20.0) * 127 + 128) % 255,
        (0.4 * x + 0.6 * np.cos(y / 25.0) * 127 + 128) % 255,
    ], axis=2)
    noise = rng.normal(0.0, 18.0, size=(720, 1280, 3)).astype(np.float32)
    return np.clip(base + noise, 0, 255).astype(np.uint8)


def preprocess_frame(frame_bgr: np.ndarray, version: str, input_hw: tuple[int, int]) -> np.ndarray:
    h, w = input_hw
    if is_series5(version):
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        resized = cv2.resize(rgb, (w, h), interpolation=cv2.INTER_LINEAR)
        arr = resized.astype(np.float32) / 255.0
        chw = (arr.transpose(2, 0, 1) - IMAGENET_MEAN) / IMAGENET_STD
        return np.ascontiguousarray(chw[None, ...], dtype=np.float32)
    resized = cv2.resize(frame_bgr, (w, h), interpolation=cv2.INTER_AREA)
    arr = (resized.astype(np.float32) / 255.0 - 0.5) / 0.5
    chw = arr.transpose(2, 0, 1)
    return np.ascontiguousarray(chw[None, ...], dtype=np.float32)


def make_ort_session(onnx_path: Path, provider: str) -> Any:
    if ort is None:
        raise RuntimeError("onnxruntime is required for inference benchmarks")
    providers = [provider] if provider == "CPUExecutionProvider" else ["CUDAExecutionProvider"]
    available = ort.get_available_providers()
    if providers[0] not in available:
        raise RuntimeError(f"Requested provider {providers[0]} not available (found: {available})")
    sess_opts = ort.SessionOptions()
    return ort.InferenceSession(str(onnx_path), sess_options=sess_opts, providers=providers)


def build_inputs(session: Any, frame_bgr: np.ndarray, version: str) -> dict[str, np.ndarray]:
    img_in = session.get_inputs()[0]
    shape = img_in.shape
    h = int(shape[2]) if isinstance(shape[2], int) else (540 if is_series5(version) else 180)
    w = int(shape[3]) if isinstance(shape[3], int) else (960 if is_series5(version) else 320)
    feed = {img_in.name: preprocess_frame(frame_bgr, version, (h, w))}
    for extra in session.get_inputs()[1:]:
        es = [1 if not isinstance(d, int) else int(d) for d in extra.shape]
        feed[extra.name] = np.zeros(es, dtype=np.float32)
    return feed


def bench_local(models: list[str], models_dir: Path, frame_bgr: np.ndarray, provider: str,
                warmup: int, runs: int, s5_runs: int) -> list[dict[str, Any]]:
    results = []
    for ver in models:
        path = resolve_onnx_path(ver, models_dir)
        sess = make_ort_session(path, provider)
        in_shape = sess.get_inputs()[0].shape
        n_runs = s5_runs if is_series5(ver) else runs
        for _ in range(warmup):
            sess.run(None, build_inputs(sess, frame_bgr, ver))
        total_ms: list[float] = []
        infer_only_ms: list[float] = []
        for _ in range(n_runs):
            t0 = time.perf_counter()
            feed = build_inputs(sess, frame_bgr, ver)
            t1 = time.perf_counter()
            sess.run(None, feed)
            t2 = time.perf_counter()
            total_ms.append((t2 - t0) * 1000.0)
            infer_only_ms.append((t2 - t1) * 1000.0)
        row = {
            "model": ver,
            "input_shape": [d if isinstance(d, int) else str(d) for d in in_shape],
            "provider": sess.get_providers()[0],
            "runs": n_runs,
            "total": summarize_ms(total_ms),
            "infer_only": summarize_ms(infer_only_ms),
        }
        results.append(row)
        print(
            f"[local:{row['provider']}] v{ver:5s}  "
            f"total p50={row['total']['p50_ms']:7.2f} ms (p95={row['total']['p95_ms']:7.2f}, p99={row['total']['p99_ms']:7.2f})  "
            f"FPS={row['total']['fps_p50']:6.1f}",
            flush=True,
        )
    return results


def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


_TEMP_LOCK = threading.Lock()
_TEMP_CACHE = {"t": 0.0, "cpu": 0.0, "gpu": 0.0}


def _read_tegra_temps() -> tuple[float, float]:
    import glob
    with _TEMP_LOCK:
        now = time.time()
        if now - _TEMP_CACHE["t"] < 2.0:
            return _TEMP_CACHE["cpu"], _TEMP_CACHE["gpu"]
        cpu = gpu = 0.0
        try:
            for zone in glob.glob("/sys/class/thermal/thermal_zone*"):
                try:
                    ztype = Path(zone, "type").read_bytes().decode("utf-8", errors="ignore").strip().lower()
                    raw = Path(zone, "temp").read_bytes().decode("utf-8", errors="ignore").strip()
                    if not raw:
                        continue
                    c = float(raw) / 1000.0
                except Exception:
                    continue
                if "cpu" in ztype:
                    cpu = max(cpu, c)
                elif "gpu" in ztype:
                    gpu = max(gpu, c)
        except Exception:
            pass
        _TEMP_CACHE.update({"t": now, "cpu": cpu, "gpu": gpu})
        return cpu, gpu


def run_jetson_bench_server(models_dir: Path, host: str, port: int, provider: str) -> None:
    """Unified read-only benchmark server on port 8770 for Series 1–5 on Jetson GPU.

    Handles multiple concurrent TCP clients cleanly:
      - Benchmark packets (0x42 magic byte): loads/caches the requested Series 1–5 ONNX
        model on GPU, runs preprocess + session.run, and returns (infer_ms, server_total_ms).
      - Live car status pings (0x80 high-bit v2 header with 0-byte JPEG): replies with a
        valid 60-byte idle status packet so car + dash can stay open in manual mode without
        blocking the benchmark.
    """
    if cv2 is None:
        raise RuntimeError("opencv-python (cv2) is required on the benchmark server")

    gpu_lock = threading.Lock()
    state: dict[str, Any] = {"version": None, "session": None}

    def get_session(ver: str) -> Any:
        if state["version"] != ver or state["session"] is None:
            path = resolve_onnx_path(ver, models_dir)
            print(f"[jetson-bench-server] loading {path.name} on {provider} ...", flush=True)
            # Release previous model before loading the next (especially before heavy 5.D)
            state["session"] = None
            state["version"] = None
            sess = make_ort_session(path, provider)
            state["session"] = sess
            state["version"] = ver
            print(f"[jetson-bench-server] ready: v{ver} ({sess.get_providers()[0]})", flush=True)
        return state["session"]

    def handle_client(conn: socket.socket, addr: tuple[str, int]) -> None:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        print(f"[jetson-bench-server] connected: {addr}", flush=True)
        try:
            while True:
                b0 = recv_exact(conn, 1)
                if b0 is None:
                    break
                tag = b0[0]

                if tag == BENCH_MAGIC:
                    vlen_b = recv_exact(conn, 1)
                    if vlen_b is None:
                        break
                    vlen = vlen_b[0]
                    vbytes = recv_exact(conn, vlen) if vlen else b""
                    if vbytes is None:
                        break
                    ver = vbytes.decode("utf-8", errors="replace").strip()
                    hdr = recv_exact(conn, 4)
                    if hdr is None:
                        break
                    (jpg_len,) = struct.unpack(">I", hdr)
                    jpg_bytes = recv_exact(conn, jpg_len)
                    if jpg_bytes is None:
                        break

                    t0 = time.perf_counter()
                    jcpu, jgpu = _read_tegra_temps()
                    frame = cv2.imdecode(np.frombuffer(jpg_bytes, np.uint8), cv2.IMREAD_COLOR)
                    if frame is None:
                        break
                    with gpu_lock:
                        sess = get_session(ver)
                        t_inf = time.perf_counter()
                        feed = build_inputs(sess, frame, ver)
                        out = sess.run(None, feed)[0]
                        _ = float(out.flat[0])  # ensure GPU output is synchronized
                        infer_ms = (time.perf_counter() - t_inf) * 1000.0
                    server_total_ms = (time.perf_counter() - t0) * 1000.0
                    # Match the real 60-byte '>15f' live telemetry reply size (includes CPU/GPU temps)
                    conn.sendall(struct.pack(">15f", infer_ms, server_total_ms, jcpu, jgpu, *([0.0] * 11)))

                elif tag & 0x80:
                    # Live car v2 packet (e.g. idle status ping while car runs in manual mode)
                    vlen = tag & 0x7F
                    if vlen and recv_exact(conn, vlen) is None:
                        break
                    hcnt_b = recv_exact(conn, 1)
                    if hcnt_b is None:
                        break
                    hcnt = hcnt_b[0]
                    if hcnt and recv_exact(conn, 4 * hcnt) is None:
                        break
                    hdr = recv_exact(conn, 4)
                    if hdr is None:
                        break
                    (jpg_len,) = struct.unpack(">I", hdr)
                    if jpg_len and recv_exact(conn, jpg_len) is None:
                        break
                    jcpu, jgpu = _read_tegra_temps()
                    conn.sendall(struct.pack(">15f", 90.0, 0.0, jcpu, jgpu, 0.0, 0.0, *([0.0] * 9)))
                else:
                    break
        except (OSError, FileNotFoundError, RuntimeError) as exc:
            print(f"[jetson-bench-server] client {addr} ended: {exc}", flush=True)
        finally:
            conn.close()
            print(f"[jetson-bench-server] disconnected: {addr}", flush=True)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(4)
    print(f"[jetson-bench-server] listening on {host}:{port} (Series 1–5 on {provider}; Ctrl+C to stop)", flush=True)
    try:
        while True:
            conn, addr = srv.accept()
            t = threading.Thread(target=handle_client, args=(conn, addr), daemon=True)
            t.start()
    except KeyboardInterrupt:
        print("\n[jetson-bench-server] stopped.")
    finally:
        srv.close()


def bench_jetson_ethernet(models: list[str], frame_bgr: np.ndarray, host: str, port: int,
                          jpeg_quality: int, warmup: int, runs: int, s5_runs: int) -> list[dict[str, Any]]:
    results = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(30.0)
    sock.connect((host, port))
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        for ver in models:
            vbytes = ver.encode("utf-8")[:127]
            n_runs = s5_runs if is_series5(ver) else runs
            e2e_ms, enc_ms, rtt_ms, j_inf_ms, eth_ms = [], [], [], [], []
            last_jpeg_len = 0
            for i in range(warmup + n_runs):
                t0 = time.perf_counter()
                ok, jpg = cv2.imencode(".jpg", frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), jpeg_quality])
                if not ok:
                    raise RuntimeError("JPEG encode failed")
                data = jpg.tobytes()
                last_jpeg_len = len(data)
                t1 = time.perf_counter()
                sock.sendall(
                    bytes([BENCH_MAGIC, len(vbytes)])
                    + vbytes
                    + struct.pack(">I", len(data))
                    + data
                )
                reply = recv_exact(sock, 60)
                t2 = time.perf_counter()
                if reply is None:
                    raise RuntimeError(f"Benchmark server disconnected during model v{ver}")
                vals = struct.unpack(">15f", reply)
                infer_ms, _srv_tot_ms, jcpu, jgpu = vals[0], vals[1], vals[2], vals[3]
                if i >= warmup:
                    enc = (t1 - t0) * 1000.0
                    rtt = (t2 - t1) * 1000.0
                    e2e_ms.append((t2 - t0) * 1000.0)
                    enc_ms.append(enc)
                    rtt_ms.append(rtt)
                    j_inf_ms.append(float(infer_ms))
                    eth_ms.append(max(0.0, rtt - float(infer_ms)))
            row = {
                "model": ver,
                "runs": n_runs,
                "jpeg_bytes": last_jpeg_len,
                "jetson_cpu_temp_c": round(float(jcpu), 1),
                "jetson_gpu_temp_c": round(float(jgpu), 1),
                "total_e2e": summarize_ms(e2e_ms),
                "jpeg_encode": summarize_ms(enc_ms),
                "ethernet_plus_decode": summarize_ms(eth_ms),
                "jetson_infer": summarize_ms(j_inf_ms),
            }
            results.append(row)
            print(
                f"[jetson-eth] v{ver:5s}  "
                f"e2e p50={row['total_e2e']['p50_ms']:6.2f} ms (p95={row['total_e2e']['p95_ms']:6.2f}, p99={row['total_e2e']['p99_ms']:6.2f}, FPS={row['total_e2e']['fps_p50']:5.1f}) | "
                f"jpeg={row['jpeg_encode']['p50_ms']:4.2f} ms  eth+dec={row['ethernet_plus_decode']['p50_ms']:5.2f} ms  "
                f"gpu={row['jetson_infer']['p50_ms']:6.2f} ms  temp={row['jetson_cpu_temp_c']:.0f}/{row['jetson_gpu_temp_c']:.0f}C",
                flush=True,
            )
    finally:
        sock.close()
    return results


def compare_reports(pi_path: Path, jetson_path: Path) -> None:
    pi_data = json.loads(pi_path.read_text(encoding="utf-8"))
    jn_data = json.loads(jetson_path.read_text(encoding="utf-8"))
    pi_map = {r["model"]: r for r in pi_data.get("results", [])}
    jn_map = {r["model"]: r for r in jn_data.get("results", [])}
    models = list(dict.fromkeys([*pi_map.keys(), *jn_map.keys()]))

    print("\n| Model | Pi 5 p50 (ms) | Pi 5 p99 (ms) | Pi 5 FPS | Jetson+Eth p50 (ms) | Jetson+Eth p99 (ms) | Jetson FPS | Eth+JPEG (ms) | GPU Only (ms) | Speedup |")
    print("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for m in models:
        pr = pi_map.get(m)
        jr = jn_map.get(m)
        pi_ms = pr["total"]["p50_ms"] if pr else None
        pi_p99 = pr["total"].get("p99_ms") if pr else None
        pi_fps = pr["total"]["fps_p50"] if pr else None
        jn_ms = jr["total_e2e"]["p50_ms"] if jr else None
        jn_p99 = jr["total_e2e"].get("p99_ms") if jr else None
        jn_fps = jr["total_e2e"]["fps_p50"] if jr else None
        ov_ms = (jr["jpeg_encode"]["p50_ms"] + jr["ethernet_plus_decode"]["p50_ms"]) if jr else None
        gpu_ms = jr["jetson_infer"]["p50_ms"] if jr else None
        spd = (pi_ms / jn_ms) if (pi_ms and jn_ms and jn_ms > 0) else None
        print(
            f"| v{m} | "
            f"{f'{pi_ms:.1f}' if pi_ms is not None else '—'} | "
            f"{f'{pi_p99:.1f}' if pi_p99 is not None else '—'} | "
            f"{f'{pi_fps:.1f}' if pi_fps is not None else '—'} | "
            f"{f'{jn_ms:.1f}' if jn_ms is not None else '—'} | "
            f"{f'{jn_p99:.1f}' if jn_p99 is not None else '—'} | "
            f"{f'{jn_fps:.1f}' if jn_fps is not None else '—'} | "
            f"{f'{ov_ms:.1f}' if ov_ms is not None else '—'} | "
            f"{f'{gpu_ms:.1f}' if gpu_ms is not None else '—'} | "
            f"{f'{spd:.1f}x' if spd is not None else '—'} |"
        )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", required=True, choices=["local-cpu", "local-gpu", "jetson-server", "jetson-ethernet", "compare"])
    ap.add_argument("--models", default=",".join(DEFAULT_MODELS), help="Comma-separated model versions (default: 1.9,2.4,3.4,4.0f,5.D)")
    ap.add_argument("--models-dir", default=str(DEFAULT_MODELS_DIR))
    ap.add_argument("--image", default=None, help="Optional 1280x720 test image path (defaults to deterministic textured frame)")
    ap.add_argument("--host", default="10.42.0.2", help="Jetson IP for jetson-ethernet (default: 10.42.0.2) or bind addr for jetson-server")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="TCP port (default: 8770)")
    ap.add_argument("--jpeg-quality", type=int, default=80)
    ap.add_argument("--warmup", type=int, default=5)
    ap.add_argument("--runs", type=int, default=30, help="Timed iterations for Series 1–4 (default: 30)")
    ap.add_argument("--s5-runs", type=int, default=10, help="Timed iterations for Series 5 (default: 10)")
    ap.add_argument("--out", default=None, help="Optional JSON output path")
    ap.add_argument("--pi-json", default=None, help="Pi 5 local-cpu JSON path (for --mode compare)")
    ap.add_argument("--jetson-json", default=None, help="Jetson jetson-ethernet JSON path (for --mode compare)")
    args = ap.parse_args()

    if args.mode == "compare":
        if not args.pi_json or not args.jetson_json:
            ap.error("--mode compare requires --pi-json and --jetson-json")
        compare_reports(Path(args.pi_json), Path(args.jetson_json))
        return 0

    models_dir = Path(args.models_dir).expanduser().resolve()
    if args.mode == "jetson-server":
        bind_host = "0.0.0.0" if args.host == "10.42.0.2" else args.host
        run_jetson_bench_server(models_dir, bind_host, args.port, "CUDAExecutionProvider")
        return 0

    frame = load_test_frame(args.image)
    models = [m.strip() for m in args.models.split(",") if m.strip()]

    if args.mode in ("local-cpu", "local-gpu"):
        provider = "CPUExecutionProvider" if args.mode == "local-cpu" else "CUDAExecutionProvider"
        rows = bench_local(models, models_dir, frame, provider, args.warmup, args.runs, args.s5_runs)
    else:
        rows = bench_jetson_ethernet(
            models, frame, args.host, args.port,
            args.jpeg_quality, args.warmup, args.runs, args.s5_runs,
        )

    payload = {
        "mode": args.mode,
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "jpeg_quality": args.jpeg_quality,
        "results": rows,
    }
    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Saved benchmark JSON -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
