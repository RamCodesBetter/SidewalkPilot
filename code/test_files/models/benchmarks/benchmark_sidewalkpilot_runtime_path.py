#!/usr/bin/env python3
"""Benchmark SidewalkPilot's production JPEG/TCP inference request path.

``run`` launches the production server on loopback for a single-device benchmark.
``remote`` runs on the Raspberry Pi 5 against the live Jetson Orin Nano server so the
real Ethernet path is included. Both modes exclude camera capture, controller/PWM
scheduling, and physical steering-servo movement.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[3]
SERVER = REPO_ROOT / "code" / "controller" / "current" / "rc_car_app" / "jetson_inference_server.py"
CLIENT_DIR = SERVER.parent
DEFAULT_IMAGES = SCRIPT_DIR.parent / "mini_test_dataset"
DEFAULT_MODEL_DIRS = [
    REPO_ROOT / "code" / "ai_models",
]
MODEL_RE = re.compile(r"^SidewalkPilot-v(?P<version>\d+\.\d+[a-z]?)\.onnx$")

sys.path.insert(0, str(CLIENT_DIR))
from jetson_client import JetsonSteeringClient  # noqa: E402


def _version_key(version: str) -> tuple[int, int, str]:
    # Require the entire string to satisfy the pattern. A substring match would allow trailing or leading text that does not belong to the expected identifier.
    match = re.fullmatch(r"(\d+)\.(\d+)([a-z]?)", version)

    if match is None:
        raise ValueError(version)

    return int(match.group(1)), int(match.group(2)), match.group(3)


def _sha256(path: Path) -> str:
    # Build a SHA-256 digest from bytes.
    # The digest identifies the exact byte sequence, not visual similarity: re-encoding the same photograph can change the hash.
    digest = hashlib.sha256()

    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def _discover_models(model_dirs: list[Path]) -> dict[str, Path]:
    models: dict[str, Path] = {}

    for directory in model_dirs:
        if not directory.is_dir():
            continue
        for path in directory.glob("SidewalkPilot-v*.onnx"):
            match = MODEL_RE.fullmatch(path.name)
            if match:
                models[match.group("version")] = path.resolve()

    return models


def _mini_dataset_hash(records: list[dict[str, Any]], image_dir: Path) -> str:
    # Bind a benchmark to its input set. A change in workload could otherwise look like a change in runtime speed.
    digest = hashlib.sha256()

    for record in records:
        digest.update(str(record["file"]).encode("utf-8"))
        with (image_dir / str(record["file"])).open("rb") as handle:
            digest.update(handle.read())

    return digest.hexdigest()


def _load_frames(image_dir: Path) -> tuple[list[np.ndarray], str]:
    # Parse JSON text into Python values: objects become dictionaries and arrays become lists. A filename string inside the result is still just a string; parsing the manifest does not open the referenced file.
    manifest = json.loads((image_dir / "manifest.json").read_text(encoding = "utf-8"))
    records = manifest.get("records", [])

    if not records:
        raise SystemExit(f"No mini test dataset records in {image_dir / 'manifest.json'}")

    frames = []

    for record in records:
        frame = cv2.imread(str(image_dir / str(record["file"])), cv2.IMREAD_COLOR)

        if frame is None:
            raise SystemExit(f"Could not decode mini test dataset image {record['file']}")

        # Resample pixels onto a new grid.
        # OpenCV's explicit size tuple is (width, height), whereas image.shape starts with (height, width).
        # Swapping them changes which geometry the model sees.
        frames.append(cv2.resize(frame, (1280, 720), interpolation = cv2.INTER_CUBIC))

    return frames, _mini_dataset_hash(records, image_dir)


def _wait_for_server(port: int, process: subprocess.Popen[Any], timeout: float) -> None:
    # Separate server readiness from inference timing. A startup delay is not a representative per-frame latency.
    deadline = time.monotonic() + timeout

    # This clock is for elapsed intervals: subtract two readings to get seconds.
    # Its origin is unspecified, so do not interpret a reading as a date or compare it to a wall-clock timestamp.
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Inference server exited with code {process.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout = 0.1):
                return
        except OSError:
            time.sleep(0.05)

    raise TimeoutError(f"Inference server did not listen on 127.0.0.1:{port}")


def _percentile(values: list[float], percentile: float) -> float:
    # A percentile summarizes a position in the sorted latency samples; it is not the fraction of time the GPU was busy.
    return float(np.percentile(np.asarray(values, dtype = np.float64), percentile))


def _stats(values: list[float]) -> dict[str, float]:
    return {
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "p95": _percentile(values, 95.0),
        "p99": _percentile(values, 99.0),
        "min": min(values),
        "max": max(values),
    }


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    model_dirs = [path.expanduser().resolve() for path in args.models_dir]
    models = _discover_models(model_dirs)
    released_models_dir = (REPO_ROOT / "code" / "ai_models").resolve()
    extra_model_dirs = [directory for directory in model_dirs if directory != released_models_dir]

    if len(extra_model_dirs) > 1:
        raise SystemExit(
            "The production inference server accepts one extra model directory; "
            f"received {extra_model_dirs}"
        )

    if args.versions.strip().lower() == "all":
        versions = sorted(models, key = _version_key)
    else:
        versions = [value.strip() for value in args.versions.split(",") if value.strip()]

    missing = [version for version in versions if version not in models]

    if missing:
        raise SystemExit(f"Missing ONNX models: {missing}")

    frames, fixture_hash = _load_frames(args.images.expanduser().resolve())

    with tempfile.NamedTemporaryFile(
        prefix = "sidewalkpilot-runtime-server-", suffix = ".log", mode = "w+"
    ) as server_log:
        command = [
            sys.executable,
            str(SERVER),
            "--model",
            "highest",
            "--host",
            "127.0.0.1",
            "--port",
            str(args.port),
        ]

        if extra_model_dirs:
            command.extend(["--models-dir", str(extra_model_dirs[0])])

        process = subprocess.Popen(
            command,
            stdout = server_log,
            stderr = subprocess.STDOUT,
            text = True,
        )
        client = JetsonSteeringClient(
            "127.0.0.1",
            port = args.port,
            jpeg_quality = 80,
            timeout = args.timeout,
        )

        try:
            _wait_for_server(args.port, process, args.timeout)
            reports = []

            for model_index, version in enumerate(versions, start = 1):
                print(f"[{model_index:02d}/{len(versions):02d}] runtime path v{version}")
                history = [90.0, 90.0, 90.0]

                for index in range(args.warmup):
                    result = client.infer(
                        frames[index % len(frames)],
                        model_version = version,
                        target_history = history,
                    )

                    if result is None:
                        raise RuntimeError(f"Warm-up request failed for v{version}")

                    history = (history + [float(result[0])])[-3:]

                encode_ms: list[float] = []
                socket_ms: list[float] = []
                server_ms: list[float] = []
                total_ms: list[float] = []

                for index in range(args.runs):
                    result = client.infer(
                        frames[index % len(frames)],
                        model_version = version,
                        target_history = history,
                    )

                    if result is None:
                        raise RuntimeError(f"Measured request failed for v{version}")

                    history = (history + [float(result[0])])[-3:]
                    encode_ms.append(client.jpeg_encode_ms)
                    socket_ms.append(client.socket_round_trip_ms)
                    server_ms.append(client.infer_ms)
                    total_ms.append(client.inference_request_ms)

                reports.append(
                    {
                        "version": version,
                        "series": int(version.split(".", 1)[0]),
                        "model_path": str(models[version]),
                        "model_sha256": _sha256(models[version]),
                        "model_size_mib": models[version].stat().st_size / (1024.0 * 1024.0),
                        "warmup_runs": args.warmup,
                        "measured_runs": args.runs,
                        "input_bgr_shape": [1, 720, 1280, 3],
                        "jpeg_quality": 80,
                        "jpeg_encode_ms": _stats(encode_ms),
                        "socket_round_trip_ms": _stats(socket_ms),
                        "server_preprocess_and_model_ms": _stats(server_ms),
                        "total_inference_request_ms": _stats(total_ms),
                        "sequential_request_ips": 1000.0 / statistics.fmean(total_ms),
                    }
                )
        except Exception:
            server_log.flush()
            server_log.seek(0)
            print(server_log.read(), file = sys.stderr)
            raise
        finally:
            client.close()
            process.terminate()

            try:
                process.wait(timeout = 5.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout = 2.0)

    report = {
        "schema_version": 1,
        "benchmark": "SidewalkPilot-loopback-runtime-inference-path-v1",
        "label": args.label,
        "timestamp_local": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "scope": (
            "1280x720 BGR -> JPEG quality 80 -> loopback TCP -> server JPEG decode -> "
            "model preprocessing -> batch-one inference -> reply. Excludes camera, "
            "controller/PWM scheduling, and physical servo response."
        ),
        "fixture_count": len(frames),
        "fixture_sha256": fixture_hash,
        "model_count": len(reports),
        "models": reports,
    }
    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents = True, exist_ok = True)
    # Serialize Python values to JSON text.
    # This returns a string; writing bytes to a file or a socket is a separate operation.
    output.write_text(json.dumps(report, indent = 2, sort_keys = True) + "\n", encoding = "utf-8")
    print(f"Saved runtime-path report: {output}")
    return report


def run_remote_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    if args.runs <= 0 or args.warmup < 0:
        raise SystemExit("--runs must be positive and --warmup cannot be negative")

    if args.status_runs <= 0 or args.status_warmup < 0:
        raise SystemExit("--status-runs must be positive and --status-warmup cannot be negative")

    if args.target_hz <= 0.0:
        raise SystemExit("--target-hz must be positive")

    versions = [value.strip() for value in args.versions.split(",") if value.strip()]

    # Reject version strings that cannot produce a recognized deployment artifact name.
    invalid_versions = [
        version
        for version in versions
        if MODEL_RE.fullmatch(f"SidewalkPilot-v{version}.onnx") is None
    ]

    if not versions or invalid_versions:
        raise SystemExit("--versions must be a comma-separated list such as 3.4,4.1a")

    frames, fixture_hash = _load_frames(args.images.expanduser().resolve())
    client = JetsonSteeringClient(
        args.host,
        port = args.port,
        jpeg_quality = 80,
        timeout = args.timeout,
    )
    status_ms: list[float] = []

    try:
        for index in range(args.status_warmup + args.status_runs):
            if not client.poll_status():
                raise RuntimeError(f"Status request failed for {args.host}:{args.port}")
            if index >= args.status_warmup:
                status_ms.append(client.status_round_trip_ms)
    finally:
        # Status requests reset temporal model state.
        # Start inference on a fresh connection after the status-only link measurement.
        client.close()

    target_period_ms = 1000.0 / args.target_hz
    reports = []
    client = JetsonSteeringClient(
        args.host,
        port = args.port,
        jpeg_quality = 80,
        timeout = args.timeout,
    )

    try:
        for model_index, version in enumerate(versions, start = 1):
            print(
                f"[{model_index:02d}/{len(versions):02d}] remote runtime path "
                f"v{version} -> {args.host}:{args.port}"
            )
            history = [90.0, 90.0, 90.0]

            for index in range(args.warmup):
                result = client.infer(
                    frames[index % len(frames)],
                    model_version = version,
                    target_history = history,
                )

                if result is None:
                    raise RuntimeError(f"Warm-up request failed for v{version}")

                history = (history + [float(result[0])])[-3:]

            encode_ms: list[float] = []
            socket_ms: list[float] = []
            server_ms: list[float] = []
            transport_decode_reply_ms: list[float] = []
            total_ms: list[float] = []
            jpeg_bytes: list[float] = []

            for index in range(args.runs):
                result = client.infer(
                    frames[index % len(frames)],
                    model_version = version,
                    target_history = history,
                )

                if result is None:
                    raise RuntimeError(f"Measured request failed for v{version}")

                history = (history + [float(result[0])])[-3:]
                encode_ms.append(client.jpeg_encode_ms)
                socket_ms.append(client.socket_round_trip_ms)
                server_ms.append(client.infer_ms)
                transport_decode_reply_ms.append(
                    max(0.0, client.socket_round_trip_ms - client.infer_ms)
                )
                total_ms.append(client.inference_request_ms)
                jpeg_bytes.append(float(len(client.last_jpeg or b"")))

            total_stats = _stats(total_ms)
            payload_stats = _stats(jpeg_bytes)
            sequential_ips = 1000.0 / statistics.fmean(total_ms)
            row = {
                "version": version,
                "series": int(version.split(".", 1)[0]),
                "warmup_runs": args.warmup,
                "measured_runs": args.runs,
                "input_bgr_shape": [1, 720, 1280, 3],
                "jpeg_quality": 80,
                "jpeg_payload_bytes": payload_stats,
                "jpeg_encode_ms": _stats(encode_ms),
                "socket_round_trip_ms": _stats(socket_ms),
                "server_preprocess_and_model_ms": _stats(server_ms),
                "transport_decode_and_reply_ms": _stats(transport_decode_reply_ms),
                "total_inference_request_ms": total_stats,
                "sequential_request_ips": sequential_ips,
                "payload_mbps_at_target_hz": (
                    payload_stats["mean"] * args.target_hz * 8.0 / 1_000_000.0
                ),
                "target_hz": args.target_hz,
                "target_period_ms": target_period_ms,
                "mean_deadline_met": total_stats["mean"] <= target_period_ms,
                "p95_deadline_met": total_stats["p95"] <= target_period_ms,
                "p99_deadline_met": total_stats["p99"] <= target_period_ms,
            }
            reports.append(row)
            print(
                f"  total p50/p95/p99: {total_stats['median']:.2f}/"
                f"{total_stats['p95']:.2f}/{total_stats['p99']:.2f} ms; "
                f"sequential cap: {sequential_ips:.1f} IPS; "
                f"{args.target_hz:.0f} Hz p95 deadline: "
                f"{'PASS' if row['p95_deadline_met'] else 'FAIL'}"
            )
    finally:
        client.close()

    report = {
        "schema_version": 1,
        "benchmark": "SidewalkPilot-remote-runtime-inference-path-v1",
        "label": args.label,
        "timestamp_local": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "host": args.host,
        "port": args.port,
        "scope": (
            "Raspberry Pi 5 1280x720 BGR -> JPEG quality 80 -> real Ethernet TCP "
            "-> Jetson server JPEG decode -> model preprocessing -> batch-one "
            "inference -> reply. Excludes camera capture, controller/PWM scheduling, "
            "and physical servo response. transport_decode_and_reply_ms is the "
            "measured socket round trip minus server-reported preprocess/model time; "
            "it is an upper bound, not pure Ethernet latency."
        ),
        "status_round_trip_ms": _stats(status_ms),
        "status_measured_runs": args.status_runs,
        "fixture_count": len(frames),
        "fixture_sha256": fixture_hash,
        "model_count": len(reports),
        "models": reports,
    }
    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents = True, exist_ok = True)
    output.write_text(json.dumps(report, indent = 2, sort_keys = True) + "\n", encoding = "utf-8")
    status = report["status_round_trip_ms"]
    print(
        f"Status RTT p50/p95/p99: {status['median']:.2f}/{status['p95']:.2f}/{status['p99']:.2f} ms"
    )
    print(f"Saved remote runtime-path report: {output}")
    return report


def _load_report(path: Path) -> dict[str, Any]:
    return json.loads(path.expanduser().resolve().read_text(encoding = "utf-8"))


def compare_reports(args: argparse.Namespace) -> None:
    first = _load_report(args.baseline)
    second = _load_report(args.comparison)

    if first.get("benchmark") != second.get("benchmark"):
        raise SystemExit("Runtime reports use different benchmark definitions")

    first_models = {row["version"]: row for row in first["models"]}
    second_models = {row["version"]: row for row in second["models"]}

    if set(first_models) != set(second_models):
        raise SystemExit("Runtime reports do not contain the same models")

    print(f"\nRuntime inference path: {first['label']} -> {second['label']}")
    print(
        f"{'Model':>7} {'Pi total':>10} {'Jet total':>10} {'Total -%':>9} "
        f"{'Pi server':>10} {'Jet server':>10} {'Server -%':>10}"
    )
    family: dict[str, list[tuple[float, float]]] = {"Series 1/2": [], "Series 3/4": []}

    for version in sorted(first_models, key = _version_key):
        left = first_models[version]
        right = second_models[version]

        if left["model_sha256"] != right["model_sha256"]:
            raise SystemExit(f"v{version} model hashes differ")

        pi_total = left["total_inference_request_ms"]["mean"]
        jet_total = right["total_inference_request_ms"]["mean"]
        pi_server = left["server_preprocess_and_model_ms"]["mean"]
        jet_server = right["server_preprocess_and_model_ms"]["mean"]
        total_reduction = 100.0 * (1.0 - jet_total / pi_total)
        server_reduction = 100.0 * (1.0 - jet_server / pi_server)
        print(
            f"{('v' + version):>7} {pi_total:10.2f} {jet_total:10.2f} "
            f"{total_reduction:9.1f} {pi_server:10.2f} {jet_server:10.2f} "
            f"{server_reduction:10.1f}"
        )
        group = "Series 1/2" if int(version.split(".", 1)[0]) <= 2 else "Series 3/4"
        family[group].append((total_reduction, server_reduction))

    print("\nFamily means (each model weighted equally)")

    for name, values in family.items():
        if not values:
            continue
        print(
            f"  {name}: total request latency "
            f"{statistics.fmean(v[0] for v in values):.1f}% "
            f"lower; server preprocess+model latency "
            f"{statistics.fmean(v[1] for v in values):.1f}% lower"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description = __doc__)
    commands = parser.add_subparsers(dest = "command", required = True)
    run = commands.add_parser("run")
    run.add_argument("--models-dir", action = "append", type = Path, default = None)
    run.add_argument("--images", type = Path, default = DEFAULT_IMAGES)
    run.add_argument("--versions", default = "4.1a", help = "comma list or 'all'")
    run.add_argument("--warmup", type = int, default = 10)
    run.add_argument("--runs", type = int, default = 100)
    run.add_argument("--port", type = int, default = 18770)
    run.add_argument("--timeout", type = float, default = 30.0)
    run.add_argument("--label", required = True)
    run.add_argument("--output", type = Path, required = True)
    remote = commands.add_parser("remote")
    remote.add_argument("--host", required = True)
    remote.add_argument("--port", type = int, default = 8770)
    remote.add_argument("--images", type = Path, default = DEFAULT_IMAGES)
    remote.add_argument("--versions", default = "4.1a", help = "comma-separated versions")
    remote.add_argument("--warmup", type = int, default = 10)
    remote.add_argument("--runs", type = int, default = 200)
    remote.add_argument("--status-warmup", type = int, default = 5)
    remote.add_argument("--status-runs", type = int, default = 50)
    remote.add_argument("--target-hz", type = float, default = 50.0)
    remote.add_argument("--timeout", type = float, default = 30.0)
    remote.add_argument("--label", required = True)
    remote.add_argument("--output", type = Path, required = True)
    compare = commands.add_parser("compare")
    compare.add_argument("baseline", type = Path)
    compare.add_argument("comparison", type = Path)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "run":
        args.models_dir = args.models_dir or DEFAULT_MODEL_DIRS
        run_benchmark(args)
    elif args.command == "remote":
        run_remote_benchmark(args)
    else:
        compare_reports(args)


if __name__ == "__main__":
    main()
