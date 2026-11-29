"""Encode class-ID masks in the offline viewers' row-major [value, count] format."""

import numpy as np


def encode_labels(mask):
    flat = np.asarray(mask).ravel()

    if not len(flat) or not np.isin(flat, (0, 1, 255)).all():
        raise ValueError("Expected binary labels and optional uncertainty")

    # A run starts at pixel zero and at each class change after flattening. Consecutive start
    # positions tell us how many times to repeat each class ID.
    starts = np.r_[0, np.flatnonzero(flat[1:] != flat[:-1]) + 1]
    # Append the total pixel count as a final endpoint, then subtract neighboring start offsets.
    # For starts [0,3] and five pixels total, the differences are [3,2]; even the last run now has
    # a length.
    lengths = np.diff(np.r_[starts, len(flat)])
    return np.column_stack((flat[starts], lengths)).ravel().tolist()
