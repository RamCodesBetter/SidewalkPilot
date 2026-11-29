# SidewalkPilot model development

## Finishing a change

- Save and test each completed change. Review the diff and commit only the files that belong to that change on the active project branch.
- Push the commit to the matching GitHub branch, then fast-forward the Mac's `~/Desktop/rc_car_code` checkout. Preserve unrelated and uncommitted work; do not force-push or reset the Mac to resolve conflicts.
- Verify that the workstation, the GitHub branch, and the Mac checkout point to the same commit. Report the commit ID, or say explicitly which step is still pending and why.

## Source readability

When editing first-party code, use explicit names and separate logical steps with a blank line.
Use spaced Python assignments and named arguments (`target = 1`, `dtype = torch.float32`).
Every logical block of first-party code must have a leading comment. Put the blank line
*before* the comment, then keep the comment directly against the code it explains.
Keep each explanatory thought on one physical comment line. Put the explanation before
the whole statement, even when a single call or comprehension spans multiple lines.
Prefer a shorter, specific sentence to wrapping prose or placing a generic API note between arguments.
A block is a group of statements doing one job. If a function loads inputs, validates them,
and computes a result, those are three blocks; one function-level explanation is not enough.
A nested branch or loop that introduces a separate decision needs its own comment too.

Explain why the block exists or what its input becomes. For an unfamiliar API, identify
the object, the important arguments and their units or shapes, and what the call returns.
For example, write `# Exclude 255 from the loss: it means the reviewer was unsure, not background.`
rather than `# Make a mask.` Keep existing accurate comments instead of duplicating them.
Leave generated assets, archived run snapshots, and third-party code out of formatting passes.

For new or substantially revised Python interfaces, annotate parameters and return values.
At data boundaries, document units, tensor axes/dtype, dictionary keys and validity rules.
Explain aliasing versus copying when it affects a caller; annotations alone neither copy
an object nor validate its contents. Keep provenance and schema metadata with the artifact
they describe; never silently rewrite a historical run to match a newer schema.

## Model contracts

- Series 1 and 2 predict a continuous steering target from a camera frame. Preserve the preprocessing, output scale and steering convention of the specific export.
- Series 3.0 predicts steering and throttle. Later Series 3 networks emit steering-class logits, within-class offsets and throttle. Decode these outputs before comparing steering angles.
- Series 4 predicts hybrid steering targets without throttle. Its input history and number of output horizons depend on the variant; do not interchange model signatures.
- Series 5 performs pixel classification, not direct steering. The A/B binary baselines use MobileNetV3-Large with LR-ASPP. C/E use FP32 ConvNeXt-Tiny with a U-Net-style decoder. Preserve RGB normalization, class IDs, the ignore value and the spatial alignment between logits and reference masks.
