#!/usr/bin/env python3
import sys
import unittest
from pathlib import Path

import numpy as np
import torch

SERIES4_DIR = Path(__file__).resolve().parents[2] / "ai_models_datasets" / "series_3_and_4"
sys.path.insert(0, str(SERIES4_DIR))

import series_4_common as s4  # noqa: E402


def frame(index, run, timestamp, steering):
    return s4.FrameRecord(
        index = index,
        path = Path(f"/{run}__photo_20260714_120000_{index:06d}.jpg"),
        steering = float(steering),
        source = "real",
        run_key = run,
        timestamp = float(timestamp),
    )


class Series4TemporalTests(unittest.TestCase):
    def test_photo_identity_uses_run_and_microsecond_timestamp(self):
        root = Path("/dataset")
        path = root / "run_a__photo_20260714_120001_250000.jpg"
        run_key, timestamp = s4.parse_photo_identity(path, root)
        self.assertTrue(run_key.endswith("::run_a"))
        self.assertAlmostEqual(timestamp % 1.0, 0.25, places = 4)

    def test_temporal_samples_stay_inside_run_and_split(self):
        frames = []

        for run_index, run_name in enumerate(("run_train", "run_val")):
            for offset in range(8):
                frames.append(
                    frame(len(frames), run_name, run_index * 100 + offset * 0.1, 80 + offset)
                )

        split = {item.index: ("train" if item.run_key == "run_train" else "val") for item in frames}
        samples, stats = s4.build_temporal_samples(frames, split, 2, 2, max_gap_sec = 0.25)
        self.assertEqual(stats["train"], 4)
        self.assertEqual(stats["val"], 4)

        for sample in samples:
            self.assertEqual(len(sample.history), 2)
            self.assertEqual(len(sample.targets), 3)
            self.assertEqual(
                sample.anchor.run_key, "run_train" if sample.split == "train" else "run_val"
            )

    def test_temporal_samples_reject_split_crossing_and_timestamp_gap(self):
        # Consecutive records are valid temporal neighbors only if they are in the same partition and close enough in capture time.
        frames = [frame(i, "mixed_run", i * 0.1, 90 + i) for i in range(10)]
        frames += [frame(10 + i, "clean_val_run", 20 + i * 0.1, 80 + i) for i in range(6)]
        gap_times = (30.0, 30.1, 31.0, 31.1, 31.2, 31.3)
        frames += [
            frame(16 + i, "gap_train_run", stamp, 70 + i) for i, stamp in enumerate(gap_times)
        ]

        # Put one drive entirely in validation and split another to exercise mixed-run handling.
        split = {
            item.index: (
                "val"
                if item.run_key == "clean_val_run"
                or (item.run_key == "mixed_run" and item.index >= 5)
                else "train"
            )
            for item in frames
        }
        samples, stats = s4.build_temporal_samples(frames, split, 1, 1, max_gap_sec = 0.25)
        self.assertGreater(stats["rejected_split"], 0)
        self.assertGreater(stats["rejected_gap"], 0)

    def test_mirror_applies_to_every_temporal_angle(self):
        # Flipping an image reverses left and right for the whole sequence.
        # Flipping only the current target would teach inconsistent steering history.
        values = np.asarray([10.0, 80.0, 90.0, 140.0, 180.0], dtype = np.float32)
        np.testing.assert_allclose(s4.mirror_angles(values), [170.0, 100.0, 90.0, 40.0, 0.0])

    def test_contract_output_shapes(self):
        image = torch.zeros(2, 3, 64, 64)
        pc = s4.SidewalkPilotV4(history_steps = 3, future_steps = 0).eval()
        cf = s4.SidewalkPilotV4(history_steps = 0, future_steps = 3).eval()
        pcf = s4.SidewalkPilotV4(history_steps = 3, future_steps = 3).eval()
        history = torch.full((2, 3), 90.0)

        # Inside this block PyTorch does not build the gradient graph for normal tensor operations.
        # The forward calculation still runs; disabling gradients and changing dropout or normalization behavior are separate choices.
        with torch.no_grad():
            self.assertEqual(tuple(pc(image, history).shape), (2, 1, 18))
            self.assertEqual(tuple(cf(image).shape), (2, 4, 18))
            self.assertEqual(tuple(pcf(image, history).shape), (2, 4, 18))

    def test_robust_pc_uses_motion_not_absolute_history(self):
        model = s4.SidewalkPilotV4(
            history_steps = 3,
            future_steps = 0,
            history_representation = "delta_motion",
            history_fusion_mode = "bounded_residual",
        ).eval()
        image = torch.randn(2, 3, 64, 64)
        flat_low = torch.full((2, 3), 30.0)
        flat_high = torch.full((2, 3), 150.0)

        with torch.no_grad():
            low_output = model(image, flat_low)
            high_output = model(image, flat_high)

        # Compare tensor values using allowed numerical error.
        # Matching dimensions alone would miss a wrong prediction, while exact bit equality can be too strict for floating-point implementations.
        torch.testing.assert_close(low_output, high_output, rtol = 0.0, atol = 0.0)

    def test_robust_pc_history_influence_is_bounded(self):
        residual_scale = 0.35
        model = s4.SidewalkPilotV4(
            history_steps = 3,
            future_steps = 0,
            history_representation = "delta_motion",
            history_fusion_mode = "bounded_residual",
            history_logit_residual_scale = residual_scale,
            history_offset_residual_scale = residual_scale,
        ).eval()
        image = torch.randn(2, 3, 64, 64)
        rising = torch.tensor([[60.0, 75.0, 90.0]] * 2)
        falling = torch.tensor([[120.0, 105.0, 90.0]] * 2)

        with torch.no_grad():
            difference = (model(image, rising) - model(image, falling)).abs()

        self.assertLessEqual(float(difference.max()), 2.0 * residual_scale + 1e-6)

    def test_robust_pc_checkpoint_records_architecture_contract(self):
        model = s4.SidewalkPilotV4(
            history_steps = 3,
            future_steps = 0,
            history_representation = "delta_motion",
            history_fusion_mode = "bounded_residual",
        )
        args = type("Args", (), {"width": 320, "height": 180})()
        config = s4.checkpoint_payload(model, "4.1pr", "pc", args)["series4_config"]
        self.assertEqual(config["history_representation"], "delta_motion")
        self.assertEqual(config["history_fusion_mode"], "bounded_residual")
        self.assertEqual(config["history_steps"], 3)
        self.assertEqual(config["future_steps"], 0)

    def test_robust_pcf_combines_bounded_history_and_future_heads(self):
        residual_scale = 0.35
        model = s4.SidewalkPilotV4(
            history_steps = 3,
            future_steps = 3,
            history_representation = "delta_motion",
            history_fusion_mode = "bounded_residual",
            history_logit_residual_scale = residual_scale,
            history_offset_residual_scale = residual_scale,
        ).eval()
        image = torch.randn(2, 3, 64, 64)
        flat_low = torch.full((2, 3), 30.0)
        flat_high = torch.full((2, 3), 150.0)

        with torch.no_grad():
            low_output = model(image, flat_low)
            high_output = model(image, flat_high)

        self.assertEqual(tuple(low_output.shape), (2, 4, 18))
        torch.testing.assert_close(low_output, high_output, rtol = 0.0, atol = 0.0)

    def test_temporal_loss_and_decode_cover_all_horizons(self):
        output = torch.randn(4, 4, 18, requires_grad = True)
        targets = torch.tensor(
            [[90.0, 100.0, 110.0, 120.0]] * 4,
            dtype = torch.float32,
        )
        loss, details = s4.temporal_hybrid_loss(output, targets, None, 1.0, 1.5, 0.7)
        # Differentiate this scalar loss with respect to the trainable tensors used to compute it.
        # PyTorch accumulates the results in each parameter's .grad; this call does not itself change a weight.
        loss.backward()
        self.assertTrue(torch.isfinite(loss))
        self.assertGreater(details["class_loss"], 0.0)
        self.assertEqual(tuple(s4.decode_hybrid(output.detach()).shape), (4, 4))

    def test_trajectory_loss_covers_future_horizon_deltas(self):
        output = torch.randn(4, 4, 18, requires_grad = True)
        targets = torch.tensor(
            [[70.0, 80.0, 95.0, 110.0]] * 4,
            dtype = torch.float32,
        )
        loss = s4.temporal_trajectory_loss(output, targets)
        loss.backward()
        self.assertTrue(torch.isfinite(loss))
        self.assertGreater(float(output.grad.abs().sum()), 0.0)

    def test_trajectory_loss_is_zero_for_current_only_contract(self):
        output = torch.randn(2, 1, 18, requires_grad = True)
        targets = torch.full((2, 1), 90.0)
        loss = s4.temporal_trajectory_loss(output, targets)
        self.assertEqual(float(loss.detach()), 0.0)

    def test_evaluation_bucket_metrics_include_all_nine_classes(self):
        class FixedModel(torch.nn.Module):
            def forward(self, images, history):
                batch_size = images.shape[0]
                output = torch.full((batch_size, 1, 18), -20.0, device = images.device)
                classes = images[:, 0, 0, 0].to(torch.long)
                output[torch.arange(batch_size, device = images.device), 0, classes] = 20.0
                return output

        classes = torch.arange(s4.NUM_STEER_CLASSES, dtype = torch.float32)
        images = torch.zeros(s4.NUM_STEER_CLASSES, 3, 8, 8)
        images[:, 0, 0, 0] = classes
        history = torch.empty(s4.NUM_STEER_CLASSES, 0)
        targets = torch.tensor(
            [[(low + high) / 2.0] for _, low, high in s4.S3.STEER_CLASS_BINS],
            dtype = torch.float32,
        )
        loader = [(images, history, targets)]
        args = type(
            "Args",
            (),
            {"offset_loss_weight": 1.0, "focal_gamma": 1.5, "horizon_decay": 0.7},
        )()

        metrics = s4.evaluate(FixedModel(), loader, torch.ones(9, device = s4.DEVICE), args)

        self.assertEqual(metrics["predicted_bucket_counts"], [1] * 9)
        self.assertEqual(metrics["target_bucket_counts"], [1] * 9)
        self.assertEqual(metrics["bucket_recalls"], [1.0] * 9)
        self.assertAlmostEqual(metrics["balanced_9"], 1.0)

        payload = {}
        s4.add_wandb_bucket_metrics(payload, metrics)

        for bucket_name, _, _ in s4.S3.STEER_CLASS_BINS:
            self.assertEqual(payload[f"bucket_{bucket_name}"], 1)
            self.assertEqual(payload[f"target_bucket_{bucket_name}"], 1)
            self.assertEqual(payload[f"recall_{bucket_name}"], 1.0)


if __name__ == "__main__":
    unittest.main()
