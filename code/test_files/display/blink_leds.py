"""Cycle the four indicator LEDs until the operator stops the bench check."""

import time


def main():
    # Import the Pi driver only for an explicit hardware run.
    import RPi.GPIO as GPIO

    # Use BCM identifiers and preserve the physical indicator sequence.
    pins = (4, 17, 18, 26)
    GPIO.setmode(GPIO.BCM)
    try:
        for pin in pins:
            GPIO.setup(pin, GPIO.OUT)

        # Light one LED for half a second, then switch it off before advancing.
        while True:
            for pin in pins:
                GPIO.output(pin, True)
                time.sleep(0.5)
                GPIO.output(pin, False)
    except KeyboardInterrupt:
        # Ctrl-C is the expected way to finish this continuous check.
        pass
    finally:
        # Release the pins even if the sequence was interrupted with one LED still lit.
        GPIO.cleanup()


# Discovery or inspection on a workstation must not start the hardware loop.
if __name__ == "__main__":
    main()
