"""Train the unfrozen Series 5.D model on the expanded, frozen campaign split."""

# This import binds a name to the shared trainer function; importing does not run the recipe. When
# Python executes this file directly, __name__ is "__main__", so the call below passes the string
# "5.D" to the dispatcher. Follow that function to run_convnext("5.D") for the implementation.
from series_5_sidewalkpilot_trainer import run_fixed_experiment

if __name__ == "__main__":
    # Follow run_training() in the common trainer: the RGB photo is the model input;
    # the paired mask supplies loss targets (0 background, 1 sidewalk, 255 ignored).
    # CampaignSampler shuffles the training rows each epoch, not the frozen split.
    # D expands the training pool. It does not redefine the held-out C/E frames to make room for
    # new training examples.
    run_fixed_experiment("5.D")
