# SidewalkPilot model development

## Finishing a change

- Save and test each completed change. Review the diff and commit only the files that belong to that change on the active project branch.
- Push the commit to the matching GitHub branch, then fast-forward the Mac's `~/Desktop/rc_car_code` checkout. Preserve unrelated and uncommitted work; do not force-push or reset the Mac to resolve conflicts.
- Verify that the workstation, the GitHub branch, and the Mac checkout point to the same commit. Report the commit ID, or say explicitly which step is still pending and why.

## Source readability

When editing first-party code, use explicit names and separate logical steps with a blank line.
Use spaced Python assignments and named arguments (`target = 1`, `dtype = torch.float32`).
Comment where data changes meaning: units, tensor axes, class IDs, thresholds, hardware
conventions, and failure or recovery decisions. Keep comments next to the relevant operation.
Leave generated assets, archived run snapshots, and third-party code out of formatting passes.

## Model contracts

- Series 1 and 2 predict a continuous steering target from a camera frame. Preserve the preprocessing, output scale and steering convention of the specific export.
- Series 3.0 predicts steering and throttle. Later Series 3 networks emit steering-class logits, within-class offsets and throttle. Decode these outputs before comparing steering angles.
- Series 4 predicts hybrid steering targets without throttle. Its input history and number of output horizons depend on the variant; do not interchange model signatures.
- Series 5 performs pixel classification, not direct steering. The A/B binary baselines use MobileNetV3-Large with LR-ASPP. C/E use FP32 ConvNeXt-Tiny with a U-Net-style decoder. Preserve RGB normalization, class IDs, the ignore value and the spatial alignment between logits and reference masks.
