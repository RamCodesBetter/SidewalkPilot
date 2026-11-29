import RPi.GPIO as GPIO
import time

# BCM numbering identifies GPIO21, not physical header pin 21.
GPIO.setmode(GPIO.BCM)
GPIO.setup(21, GPIO.OUT)

# The requested PWM frequency is 440 Hz, but the duty cycle below is 100%.
# That holds the output high rather than generating a 440 Hz square wave.
pwm = GPIO.PWM(21, 440)
pwm.start(100)

try:
    time.sleep(2)
finally:
    pwm.stop()
    GPIO.cleanup()
