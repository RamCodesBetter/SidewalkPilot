# SidewalkPilot model development

## CPS: commit, push, sync

CPS is the default for every completed repository change, including small fixes and documentation edits. Do not wait for a reminder. If the user says not to CPS, or asks to skip a particular step, honor that exception for the requested work.

Commit only the intended files, push the current branch to its matching branch on `origin`, then fast-forward the Mac checkout. Verify the PC, remote branch, and Mac commit IDs match before reporting CPS complete. If a step fails, say which one; do not force-push or overwrite unrelated work. Transfer model binaries directly to the Mac, not through Git.

## Model contracts

- Series 1 and 2 predict a continuous steering target from a camera frame. Preserve the preprocessing, output scale and steering convention of the specific export.
- Series 3.0 predicts steering and throttle. Later Series 3 networks emit steering-class logits, within-class offsets and throttle. Decode these outputs before comparing steering angles.
- Series 4 predicts hybrid steering targets without throttle. Its input history and number of output horizons depend on the variant; do not interchange model signatures.
- Series 5 performs pixel classification, not direct steering. The A/B binary baselines use MobileNetV3-Large with LR-ASPP. C/E use FP32 ConvNeXt-Tiny with a U-Net-style decoder. Preserve RGB normalization, class IDs, the ignore value and the spatial alignment between logits and reference masks.
