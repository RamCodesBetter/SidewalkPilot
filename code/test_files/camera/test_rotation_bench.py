"""Offline contract checks for the Pi camera orientation command."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import check_camera_rotation as bench


class RotationBenchTests(unittest.TestCase):
    def test_capture_and_write_outcomes(self) -> None:
        # Exercise capture success and both image I/O failures without loading a Pi driver.
        for readable, writable, expected in ((True, True, 0), (False, True, 1), (True, False, 1)):
            with self.subTest(readable = readable, writable = writable), TemporaryDirectory() as root:
                camera = Mock()
                cv = Mock()
                pixels = object()
                cv.imread.return_value = pixels if readable else None
                cv.imwrite.return_value = writable
                drivers = {"cv2": cv, "picamera2": SimpleNamespace(Picamera2 = lambda: camera)}

                # Replace hardware, disk destination and warm-up time; exercise the real command flow.
                with (
                    patch.dict("sys.modules", drivers),
                    patch.object(bench, "PHOTO_DIR", Path(root)),
                    patch.object(bench.time, "sleep"),
                    patch.object(bench.traceback, "print_exc"),
                ):
                    self.assertEqual(bench.main(), expected)

                # Every outcome must close the stream, including a failed JPEG decode or disk write.
                camera.stop.assert_called_once()
                camera.close.assert_called_once()
                if readable:
                    cv.flip.assert_called_once_with(pixels, -1)
                else:
                    cv.imwrite.assert_not_called()
