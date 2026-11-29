"""Train the unfrozen Series 5.D model on the expanded, frozen campaign split."""

from series_5_sidewalkpilot_trainer import run_fixed_experiment

if __name__ == "__main__":
    # Follow run_training() in the common trainer: the RGB photo is the model input;
    # the paired mask supplies loss targets (0 background, 1 sidewalk, 255 ignored).
    # CampaignSampler shuffles the training rows each epoch, not the frozen split.
    # D expands the training pool. It does not redefine the held-out C/E frames to make room for
    # new training examples.
    run_fixed_experiment("5.D")
