from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3] / "ai_models_datasets/series_5/tools"
sys.path.insert(0, str(ROOT))
from workspace import activate, source_path

activate()
from label_grounded_sam2 import DEFAULT_SOURCE


class WorkspaceTests(unittest.TestCase):
    def test_entry_points_work_from_an_unrelated_directory(self):
        # Import paths should be relative to the tool location. A successful run from inside its
        # own folder would not detect a working-directory dependency.
        paths = [ROOT.parent / f"series_5_{name}_sidewalkpilot_trainer.py" for name in "ABCDE"]
        paths += [
            source_path(f"{name}.py")
            for name in (
                "convert_series5_checkpoint_to_onnx",
                "screen_full_inventory",
                "screen_deferred_proposals",
                "trace_deferred_corridor",
                "replay_deferred_pilot",
                "build_5d_dataset",
                "package_model_lab",
                "serve_df_history",
                "prepare_series5_pseudo_dataset",
            )
        ]
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        # Create an isolated directory for the lifetime of the context. Files left inside are
        # cleaned up at exit, so a result meant to survive must be moved or copied out first.
        with tempfile.TemporaryDirectory() as directory:
            for path in paths:
                with self.subTest(script = path.name):
                    result = subprocess.run(
                        [sys.executable, str(path), "--help"],
                        cwd = directory,
                        env = env,
                        capture_output = True,
                        text = True,
                        timeout = 60,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("usage:", result.stdout.lower())

    def test_moved_labeler_still_finds_original_dataset(self):
        self.assertEqual(DEFAULT_SOURCE, ROOT.parents[1] / "series_3_and_4/sidewalkpilot_dataset")

    def test_source_lookup_rejects_paths_and_missing_files(self):
        for name in ("../workspace.py", "review/index.html", "a\\b.py"):
            # Associate a case label with an individual trial inside one test. A failure
            # identifies the particular inputs rather than only the enclosing test method.
            with self.subTest(name = name), self.assertRaises(ValueError):
                source_path(name)
        with self.assertRaises(FileNotFoundError):
            source_path("missing-source-file.py")

    def test_every_source_has_an_unambiguous_lookup(self):
        for path in ROOT.rglob("*"):
            if path.suffix in (".py", ".json") and "__pycache__" not in path.parts:
                with self.subTest(path = path):
                    self.assertEqual(source_path(path.name), path)

    def test_viewer_resource_lookup(self):
        # These pages are templates, not Python imports; moving them must not
        # break the offline packagers or the dashboard's startup template.
        from serve_df_history import TEMPLATE

        self.assertEqual(TEMPLATE, source_path("campaign-history.html"))
        for name in ("deferred-diagnostics.html", "beta.html", "model_metrics.js", "lucide.min.js"):
            self.assertTrue(source_path(name).is_file())


if __name__ == "__main__":
    unittest.main()
