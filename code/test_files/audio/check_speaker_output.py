"""Hold the bench speaker output high for two seconds on BCM GPIO21."""

import time


def main():
    # Import the Pi driver only on a machine explicitly running the bench check.
    import RPi.GPIO as GPIO

    # BCM21 names a GPIO signal, not physical pin 21 on the header.
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(21, GPIO.OUT)

    # Preserve the original electrical test: 100% duty holds high, not an audible 440 Hz square wave.
    pwm = GPIO.PWM(21, 440)
    pwm.start(100)
    try:
        time.sleep(2)
    finally:
        # Stop driving the pin on completion or interruption.
        pwm.stop()
        GPIO.cleanup()


# Importing this module must never energize a GPIO pin.
if __name__ == "__main__":
    main()
