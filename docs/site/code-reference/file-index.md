# Repository Reference

This index maps current repository areas to their responsibilities. Generated data and public model or dataset cards are intentionally separated from source code.

| Path | Responsibility | Notes |
|---|---|---|
| `code/controller/current/` | Live Jetson Orin Nano, Raspberry Pi 5, and Zero 2 W software | Field runtime |
| `code/controller/current/rc_car.py` | Minimal Raspberry Pi 5 controller entrypoint | Model selection is on-device; no runtime `--model` flag |
| `code/controller/current/rc_car_app/` | Control loop, hardware, vision client, LiDAR, GPS, logging, dashboard sender | Raspberry Pi 5-owned package |
| `code/controller/current/rc_car_app/jetson_inference_server.py` | Unified steering-model inference server | Runs Series 1/2 with PyTorch CUDA and Series 3/4 with ONNX Runtime CUDA on Jetson Orin Nano |
| `code/controller/current/z2w_dashboard.py` | HUB75 dashboard receiver/renderer | Runs on Zero 2 W |
| `code/ai_models/` | Local/Hugging Face PTH and ONNX models | Binary model files are ignored by Git; preserve version names |
| `code/ai_models_datasets/series_1_and_2/` | Early direct-regression trainer and metadata | 200x66 family |
| `code/ai_models_datasets/series_3_and_4/` | Series 3 trainer, six Series 4 wrappers, shared temporal code | 320x180 families |
| `code/ai_models_datasets/series_5/` | Lettered recipe entry points and one shared segmentation trainer | Outputs pixel scores, not servo commands |
| `code/test_files/models/evaluate_sidewalkpilot_models.py` | Common 52-checkpoint evaluator | Produces JSON/PDF report |
| `code/test_files/models/evaluate_series5_models.py` | Segmentation evaluator | Compares pixel predictions with reference masks |
| `code/test_files/` | Bench, calibration, setup, and regression utilities | Not the live control loop |
| `docs/site/` | MkDocs source | Edit this tree, not generated `site/` |
| `docs/steering_model_report.pdf` | Generated comparison report | 52 checkpoints |
| `docs/steering_eval_current_labels.json` | Machine-readable report data | Same evaluation run as PDF |

Large image datasets, generated archives, model cards, and dataset cards are not tracked as ordinary GitHub source. Published models and datasets live on Hugging Face.

## Runtime Starting Points

| Need | Start with |
|---|---|
| Control ownership and arbitration | `rc_car_app/runtime.py` |
| Pins, thresholds, calibration | `rc_car_app/config.py` |
| GPIO/PWM/PCA9685 writes | `rc_car_app/hardware.py` |
| Model registry and Raspberry Pi 5 preprocessing | `rc_car_app/vision.py` |
| Raspberry Pi 5 inference client and temporal-history state | `rc_car_app/jetson_client.py` |
| Model loading and output decoding | `rc_car_app/jetson_inference_server.py` |
| LiDAR packet parsing | `rc_car_app/lidar.py` |
| LiDAR slowdown/brake policy | `rc_car_app/lidar_avoidance.py` |
| GPS and graph routing | `rc_car_app/navigation.py` |
| Dashboard telemetry | `rc_car_app/hub75_dashboard.py`, `z2w_dashboard.py` |

## Verification

### Trace a Series 5 training example

Open `code/ai_models_datasets/series_5/series_5_sidewalkpilot_trainer.py`. Follow these symbols in order:

| Symbol | What to look for |
|---|---|
| `TrainingFrame` | A type description for a normal dictionary. Its `image` and `mask` strings are filenames, not arrays. |
| `SidewalkDataset.__getitem__` | Opens those files and returns four objects: normalized photo tensor, integer mask tensor, supervision flag, row index. Only the photo is passed into the network. |
| `ConvNeXtEncoder.forward` | Builds a list of four feature tensors. Appending a tensor retains a reference to it; it does not copy the feature grid. |
| `SkipBlock.forward` | Resizes a decoder grid to match an encoder grid. `torch.cat(..., dim=1)` creates a **new** tensor by joining the channels; it does not add the values or join the photos end to end. |
| `ConvNeXtTinyUNet.forward` | Returns a dictionary. `output["out"][0, 1, 10, 20]` is the sidewalk score for the first photo at row 10, column 20. It is not a probability. |
| `ReviewedFocalLoss.__call__` | Uses both class scores and the separate target. ID 255 means unknown, not background. A hard mask from `argmax(dim=1)` is useful for evaluation, but discards score differences needed for training. |

**Metadata versus data:** for new runs, `runtime.json` records the tensor axes, normalization, class IDs, library versions and dataset/split hashes.
It describes how to interpret and reproduce the run. It contains neither the photo pixels nor the learned weights.
Changing a Python type hint helps an IDE explain a value; it does not cast that value or copy it.

**Check your understanding:** If two adjacent pixels both select class 1, can they still have different losses?
Yes. With target 1 at both pixels, a narrow win over class 0 and a confident win have the same predicted class but different focal losses.

### Check the runtime source

```bash
python3 -m py_compile code/controller/current/rc_car.py code/controller/current/z2w_dashboard.py
python3 -m compileall code/controller/current/rc_car_app
```

## Configuration, Functions, and Flags

`config.py` is the source of truth for pins, thresholds, controller indices, model defaults, telemetry, and logging. `runtime.py` owns state and arbitration; `hardware.py` owns physical writes; `vision.py` owns camera/model selection and Raspberry Pi 5 preprocessing; `jetson_client.py` owns asynchronous inference requests and Series 4 steering history; `lidar.py` parses scans; `lidar_avoidance.py` computes longitudinal policy; `navigation.py` owns GPS/graph routing.

Do not treat a named constant as active without finding its current call site. Do not change a hardware mapping in a model, trainer, or dashboard layer. Public code-reference claims should name the owning file/function and be rechecked after refactors.

See [Runtime Code](../runtime-code/runtime-loop.md), [Training Pipeline](../ai-and-models/training-pipeline/overview.md), and [Test Files](test-files.md).
