import RPi.GPIO as GPIO
import time

# Set up GPIO
# GPIO is the Raspberry Pi pin API; BCM selects the Broadcom numbering scheme for every pin below.
# GPIO.setup configures direction, while GPIO.output later sets a level. Selecting the numbering
# mode alone does not turn on any LEDs.
GPIO.setmode(GPIO.BCM)
# These numbers refer to BCM GPIO identifiers, not the physical header pin positions.
led_pins = [4, 17, 18, 26]
for pin in led_pins:
    GPIO.setup(pin, GPIO.OUT)

# Blink LEDs
try:
    while True:
        for pin in led_pins:
            GPIO.output(pin, True)
            time.sleep(0.5)
            GPIO.output(pin, False)
except KeyboardInterrupt:
    GPIO.cleanup()
