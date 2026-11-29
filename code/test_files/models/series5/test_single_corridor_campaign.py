from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "ai_models_datasets/series_5/tools"))
import workspace

workspace.activate()
from run_single_corridor_campaign import instance


class SingleCorridorTests(unittest.TestCase):
    def setUp(self):
        self.mask = np.zeros((72, 128), bool)
        self.mask[20:, 25:100] = True

    def test_duplicate_masks_are_one_proposal(self):
        best, reason = instance([self.mask, self.mask], [0.69, 0.88], 0.65)
        self.assertIsNone(reason)
        self.assertEqual(best[0], 0.88)
        # Require the computed entries to match the expected array exactly. For discrete class
        # IDs, even a one-pixel discrepancy is meaningful; there is no floating-point tolerance
        # here.
        np.testing.assert_array_equal(best[1], self.mask)

    def test_competing_anchored_corridors_defer(self):
        # Two plausible near-camera regions need not describe the same path. This case should be
        # deferred rather than resolved by proposal order.
        other = self.mask.copy()
        other[:, 25:50] = False
        self.assertEqual(
            instance([self.mask, other], [0.9, 0.8], 0.65)[1], "competing_sidewalk_instances"
        )

    def test_low_score_fragment_and_empty_defer(self):
        fragmented = self.mask.copy()
        fragmented[:8, :8] = True

        for masks, scores in (([self.mask], [0.4]), ([fragmented], [0.95]), ([], [])):
            self.assertIsNone(instance(masks, scores, 0.65)[0])
