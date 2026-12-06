# SidewalkPilot model development

## CPS: commit, push, sync

CPS is the default for every completed repository change, including small fixes and documentation edits. Do not wait for a reminder. If the user says not to CPS, or asks to skip a particular step, honor that exception for the requested work.

Commit only the intended files, push the current branch to its matching branch on `origin`, then fast-forward the Mac checkout. Verify the PC, remote branch, and Mac commit IDs match before reporting CPS complete. If a step fails, say which one; do not force-push or overwrite unrelated work. Transfer model binaries directly to the Mac, not through Git.

## Model contracts

- Series 1 and 2 predict a continuous steering target from a camera frame. Preserve the preprocessing, output scale and steering convention of the specific export.
- Series 3.0 predicts steering and throttle. Later Series 3 networks emit steering-class logits, within-class offsets and throttle. Decode these outputs before comparing steering angles.
- Series 4 predicts hybrid steering targets without throttle. Its input history and number of output horizons depend on the variant; do not interchange model signatures.
- Series 5 performs pixel classification, not direct steering. The A/B binary baselines use MobileNetV3-Large with LR-ASPP. C/E use FP32 ConvNeXt-Tiny with a U-Net-style decoder. Preserve RGB normalization, class IDs, the ignore value and the spatial alignment between logits and reference masks.

## Series 5 handoff

- Use the final 5.D checkpoint as the current offline perception baseline, not a new release alias. Keep it fixed for planner comparisons. Defer 5.G until repeated perception failures justify a new experiment. Do not change vehicle defaults or enable motion because a mask looks good.
- Start in `code/ai_models_datasets/series_5/`. Lettered trainer entry points select recipes; inspect the common trainer and the saved run configuration for the actual architecture, loss coefficients, active supervision branches and optimizer. A logged loss name does not establish that its term was active.
- C/E share the fixed 10,000-image experiment (8,000 train, 1,000 validation, 1,000 test). D/F use the larger accepted cohort, not every frame in the source archive. D trains the encoder from the beginning; F starts with two frozen-encoder epochs. The decoder still learns during the freeze. Check manifest and split identities before comparing runs.
- Unsuffixed, b and s identify final, validation sidewalk-IoU-selected and safety-aware-selected checkpoints, respectively, for runs with those variants. They are not three independently trained networks. Read the checkpoint metadata for epoch and selection details.
- For D/F, feed normalized RGB images in batch/channel/height/width order. The manifest locates files; it is not a neural-network input. Read the two per-pixel class logits from `model(images)["out"]`. Resize logits onto the intended image grid before class selection when reproducing native-resolution viewer masks. Background = 0, sidewalk = 1; 255 in a training target is ignored, not background. Blue is display color, not a stored class ID.
- Distinguish SAM proposals, automatically screened labels, human ratings and manually corrected reference masks. Do not promote a deferred mask or overwrite the original based on its overlay color, confidence, or a detached-component cleanup alone.
- Use the run-balanced model viewer for visual inspection, not as an untouched test set. Record frame ID, source run, checkpoint and whether evidence is a visual rating or a pixel metric. Agreement between D and F ratings does not prove their masks are identical.
- Separate mask errors from planner errors using the same frame, mask and candidate path. A plausible offline path is not a field test. Keep the self-driving and later measurement/data-collection milestones distinct.
- Keep review bundles under the family's reviews directory, private teaching materials and research notebook outside the repo. Do not publish raw frames, reviews, private research plans or notebook entries in the public site. Explain substantial proposed changes and obtain approval unless already told to proceed.
