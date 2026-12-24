#!/usr/bin/env python3
"""Live A/B speed benchmark: Pi 5 -> Jetson Orin Nano transport resize for Series 5.

Compares sending full 1280x720 JPEGs (Jon resizes to 960x540) against resizing to
960x540 on the Raspberry Pi 5 before JPEG encoding (Jon skips resize).

Run on the Raspberry Pi 5 while sidewalkpilot-jon-inference.service is running:
    python3 ~/rc_car_code/code/test_files/benchmarks/bench_s5_transport_resize.py
"""
from __future__ import annotations

import argparse
import socket
import struct
import sys
import time
from pathlib import Path

import cv2
import numpy as np


def _recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _send_and_recv(
    sock: socket.socket,
    jpeg_bytes: bytes,
    model_version: str,
) -> tuple[float, float, tuple[float, ...]]:
    vbytes = model_version.encode("utf-8")[:127]
    # v2 protocol: [1B 0x80|vlen][vbytes][1B history_count=0][4B jpeg_len][jpeg]
    packet = (
        bytes([0x80 | len(vbytes)])
        + vbytes
        + bytes([0])
        + struct.pack(">I", len(jpeg_bytes))
        + jpeg_bytes
    )
    sock.sendall(packet)
    reply = _recv_exact(sock, 60)
    if reply is None:
        raise RuntimeError("Short reply from Jetson (connection closed)")
    vals = struct.unpack(">15f", reply)
    return float(vals[0]), float(vals[1]), vals


def _make_realistic_frame(image_path: str | None) -> tuple[np.ndarray, str]:
    if image_path:
        p = Path(image_path).expanduser()
        img = cv2.imread(str(p))
        if img is None:
            raise SystemExit(f"Could not read image: {p}")
        if img.shape[:2] != (720, 1280):
            img = cv2.resize(img, (1280, 720), interpolation=cv2.INTER_LINEAR)
        return img, f"file:{p.name}"

    # Try capturing one real live frame from Pi Camera 0 if available
    try:
        from picamera2 import Picamera2

        cam = Picamera2(0)
        cfg = cam.create_video_configuration(
            main={"size": (1280, 720), "format": "RGB888"},
        )
        cam.configure(cfg)
        cam.start()
        time.sleep(0.35)
        frame = cam.capture_array("main")
        cam.stop()
        cam.close()
        if frame is not None and frame.shape[:2] == (720, 1280):
            return np.ascontiguousarray(frame), "picamera2:live_1280x720"
    except Exception:
        pass

    # Deterministic realistic textured synthetic 1280x720 sidewalk-like frame
    rng = np.random.default_rng(12345)
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    frame[:260, :] = (165, 140, 115)   # sky/foliage band
    frame[260:, :] = (70, 95, 65)      # grass shoulders
    pts = np.array([[470, 260], [810, 260], [1160, 719], [120, 719]], dtype=np.int32)
    cv2.fillPoly(frame, [pts], (175, 175, 178))  # concrete sidewalk
    noise = rng.integers(-18, 19, size=frame.shape, dtype=np.int16)
    frame = np.clip(frame.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    return frame, "synthetic:textured_1280x720"


def _connect_and_warmup(host: str, port: int, model: str, frame: np.ndarray, warmup: int) -> socket.socket:
    ok, jpg = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    assert ok
    jpeg_bytes = jpg.tobytes()

    # Model hot-swap on Jon can take ~1-3 s when loading a TensorRT engine
    for attempt in range(5):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(6.0)
        try:
            s.connect((host, port))
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            for _ in range(max(1, warmup)):
                _send_and_recv(s, jpeg_bytes, model)
            s.settimeout(2.0)
            return s
        except OSError:
            try:
                s.close()
            except OSError:
                pass
            if attempt == 4:
                raise
            time.sleep(0.5)
    raise RuntimeError("Failed to connect to Jetson")


def _run_case(
    sock: socket.socket,
    frame_720p: np.ndarray,
    model: str,
    target_wh: tuple[int, int] | None,
    jpeg_quality: int,
    iters: int,
    warmup: int,
) -> dict[str, float]:
    resize_ms: list[float] = []
    jpeg_ms: list[float] = []
    net_srv_ms: list[float] = []
    total_ms: list[float] = []
    jon_infer_ms: list[float] = []
    jon_model_ms: list[float] = []
    sizes_kb: list[float] = []
    steers: list[float] = []

    for i in range(warmup + iters):
        t0 = time.perf_counter()
        if target_wh is not None:
            img = cv2.resize(frame_720p, target_wh, interpolation=cv2.INTER_LINEAR)
        else:
            img = frame_720p
        t1 = time.perf_counter()
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), int(jpeg_quality)])
        if not ok:
            raise RuntimeError("cv2.imencode failed")
        jbytes = buf.tobytes()
        t2 = time.perf_counter()
        steer, _thr, vals = _send_and_recv(sock, jbytes, model)
        t3 = time.perf_counter()

        if i >= warmup:
            resize_ms.append((t1 - t0) * 1000.0)
            jpeg_ms.append((t2 - t1) * 1000.0)
            net_srv_ms.append((t3 - t2) * 1000.0)
            total_ms.append((t3 - t0) * 1000.0)
            jon_infer_ms.append(float(vals[5]))
            jon_model_ms.append(float(vals[11]))  # S5_TELEMETRY_MODEL_MS = extra[5] -> vals[6+5]
            sizes_kb.append(len(jbytes) / 1024.0)
            steers.append(steer)

    med_total = float(np.median(total_ms))
    return {
        "resize_p50": float(np.median(resize_ms)),
        "jpeg_p50": float(np.median(jpeg_ms)),
        "net_srv_p50": float(np.median(net_srv_ms)),
        "jon_infer_p50": float(np.median(jon_infer_ms)),
        "jon_model_p50": float(np.median(jon_model_ms)),
        "total_p50": med_total,
        "total_p95": float(np.percentile(total_ms, 95)),
        "ips": 1000.0 / med_total if med_total > 0 else 0.0,
        "kb": float(np.mean(sizes_kb)),
        "steer_mean": float(np.mean(steers)),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="10.42.0.2", help="Jetson host (default: 10.42.0.2)")
    ap.add_argument("--port", type=int, default=8770, help="Jetson port (default: 8770)")
    ap.add_argument("--model", default="5.Dq", help="Series 5 model version (default: 5.Dq)")
    ap.add_argument("--iters", type=int, default=80, help="Measured frames per case (default: 80)")
    ap.add_argument("--warmup", type=int, default=10, help="Warmup frames per case (default: 10)")
    ap.add_argument("--image", default=None, help="Optional 1280x720 image path (default: live Pi cam or synthetic)")
    args = ap.parse_args()

    frame, source = _make_realistic_frame(args.image)
    print(f"[bench] host={args.host}:{args.port} model={args.model} iters={args.iters} source={source}")
    sock = _connect_and_warmup(args.host, args.port, args.model, frame, warmup=5)

    cases = [
        ("A: 1280x720 q80 (Jon resize)", None, 80),
        ("B:  960x540 q80 (Pi  resize)", (960, 540), 80),
        ("C:  960x540 q85 (Pi  resize)", (960, 540), 85),
        ("D:  960x540 q75 (Pi  resize)", (960, 540), 75),
    ]
    results = []
    try:
        for label, wh, q in cases:
            r = _run_case(sock, frame, args.model, wh, q, args.iters, args.warmup)
            results.append((label, r))
    finally:
        sock.close()

    print()
    hdr = (
        f"{'Case':30s} | {'KB':>5s} | {'PiRes':>5s} | {'PiJpg':>5s} | "
        f"{'Net+S':>6s} | {'JInf':>5s} | {'JMod':>5s} | {'Tot50':>6s} | {'Tot95':>6s} | {'IPS':>5s} | {'Steer':>6s}"
    )
    print(hdr)
    print("-" * len(hdr))
    base_tot = results[0][1]["total_p50"]
    for label, r in results:
        delta = r["total_p50"] - base_tot
        print(
            f"{label:30s} | {r['kb']:5.1f} | {r['resize_p50']:5.2f} | {r['jpeg_p50']:5.2f} | "
            f"{r['net_srv_p50']:6.2f} | {r['jon_infer_p50']:5.1f} | {r['jon_model_p50']:5.1f} | "
            f"{r['total_p50']:6.2f} | {r['total_p95']:6.2f} | {r['ips']:5.2f} | {r['steer_mean']:6.2f}  ({delta:+.2f}ms)"
        )


if __name__ == "__main__":
    main()
