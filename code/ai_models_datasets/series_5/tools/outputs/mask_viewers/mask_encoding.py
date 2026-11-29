"""Encode class-ID masks in the offline viewers' row-major [value, count] format."""

import numpy as np
from numpy.typing import NDArray


def encode_labels(mask: NDArray[np.uint8]) -> list[int]:
    """Run-length encoding: [[0, 0, 1], [1, 1, 255]] becomes [0, 2, 1, 3, 255, 1]."""
    # Flatten in row-major order; a run can continue from the right edge into the next row.
    flat = np.asarray(mask).ravel(order = "C")

    # The viewer consumes class IDs, not RGB overlay colors or floating-point model logits.
    if not len(flat) or not np.isin(flat, (0, 1, 255)).all():
        raise ValueError("Expected binary labels and optional uncertainty")

    # Offset by one because comparing adjacent pixels yields the index immediately before a change.
    starts = np.r_[0, np.flatnonzero(flat[1:] != flat[:-1]) + 1]

    # Include the end offset: for six pixels and starts [0,2,5], the lengths are [2,3,1].
    lengths = np.diff(np.r_[starts, len(flat)])

    # Interleave class and length, then hand the JSON writer a plain Python list rather than an array.
    return np.column_stack((flat[starts], lengths)).ravel().tolist()
