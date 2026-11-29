"""Capture a still and save its 180-degree rotation for visual comparison on the Pi."""

from datetime import datetime
from pathlib import Path
import time
import traceback

PHOTO_DIR = Path("/home/Ram/Desktop/rc_car_media/test_photos")


def main():
    # Load device libraries only for a requested capture, not when inspecting the module.
    import cv2
    from picamera2 import Picamera2

    # Keep the original on-device destination and only create it during a bench run.
    PHOTO_DIR.mkdir(parents = True, exist_ok = True)
    camera = None
    try:
        # Warm up the still stream before comparing orientation; both outputs must show the same scene.
        camera = Picamera2()
        camera.configure(camera.create_still_configuration(main = {"size": (1280, 720)}))
        camera.start()
        time.sleep(2)

        # Pair the original and rotated image by their shared capture timestamp.
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        original = PHOTO_DIR / f"test_original_{timestamp}.jpg"
        rotated = PHOTO_DIR / f"test_flipped_{timestamp}.jpg"
        camera.capture_file(str(original))
        print(f"Original photo captured: {original}")

        # Negative flip code reverses both image axes; it does not swap color channels.
        pixels = cv2.imread(str(original))
        if pixels is None:
            raise OSError(f"Cannot decode captured JPEG: {original}")

        # OpenCV can report a failed write without raising an exception.
        if not cv2.imwrite(str(rotated), cv2.flip(pixels, -1)):
            raise OSError(f"Cannot save rotated JPEG: {rotated}")
        print(f"Flipped photo saved: {rotated}")
    except Exception:
        # A failed capture or write must not be reported as a successful bench run.
        traceback.print_exc()
        return 1
    finally:
        # Close the camera even if stopping an incompletely started stream raises.
        if camera is not None:
            try:
                camera.stop()
            finally:
                camera.close()
    return 0


# Importing a capture utility must not create files or open the camera.
if __name__ == "__main__":
    raise SystemExit(main())
