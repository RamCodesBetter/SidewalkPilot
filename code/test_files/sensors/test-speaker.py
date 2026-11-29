import RPi.GPIO as GPIO
import time

# BCM numbering identifies GPIO21, not physical header pin 21.
GPIO.setmode(GPIO.BCM)
GPIO.setup(21, GPIO.OUT)

# The requested PWM frequency is 440 Hz, but the duty cycle below is 100%.
# That holds the output high rather than generating a 440 Hz square wave.
pwm = GPIO.PWM(21, 440)
# start() takes a duty cycle in percent, not a frequency.
# At 100 the output is continuously high; 50 would spend half each cycle high.
# Frequency was supplied separately when constructing
# GPIO.PWM.
pwm.start(100)

try:
    time.sleep(2)
finally:
    pwm.stop()
    GPIO.cleanup()
