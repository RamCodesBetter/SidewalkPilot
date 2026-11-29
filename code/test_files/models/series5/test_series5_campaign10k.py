from pathlib import Path
import sys
import unittest

sys.path.insert(
    0, str(Path(__file__).resolve().parents[3] / "ai_models_datasets/series_5/tools")
)
import workspace

workspace.activate()
from campaign10k import allocate
from series_5_sidewalkpilot_trainer import CampaignSampler


class CampaignTests(unittest.TestCase):
    def test_exact_sizes_and_pinned_group(self):
        groups = {i: list(range(100)) for i in range(100)}
        # Each entry of groups represents frames that must stay together. The set {3, 6} contains
        # group IDs forced into training; 7 is the seed for the allocator, not a request for seven
        # partitions.
        parts = allocate(groups, {3, 6}, 7)
        self.assertEqual(
            [len(parts[k]) * 100 for k in ("train", "validation", "test")], [8000, 1000, 1000]
        )
        self.assertTrue({3, 6} <= parts["train"])
        self.assertEqual(len(set.union(*parts.values())), 100)
        self.assertEqual(allocate(groups, {3, 6}, 7), parts)

    def test_epoch_visits_each_image_once(self):
        # Changing the epoch order should shuffle existing training members, not duplicate some
        # and skip others.
        sampler = CampaignSampler(list(range(17)), 8, 42)
        first = list(sampler)
        self.assertEqual(sorted(i for b in first for i, _ in b), list(range(17)))
        self.assertEqual(len(first), len(sampler))
        sampler.epoch += 1
        self.assertNotEqual(first, list(sampler))
