#!/usr/bin/python3
import errno
import time

from gpiozero import PWMOutputDevice, DigitalInputDevice
try:
    from gpiozero.pins.lgpio import LGPIOFactory
except Exception:
    LGPIOFactory = None

try:
    import board
    import busio
    from adafruit_servokit import ServoKit
except Exception:
    board = None
    busio = None
    ServoKit = None

from .config import (
    ENABLE_HALL_SENSOR,
    HALL_SENSOR_GPIO_PIN,
    MOTOR_LEFT_BWD_PIN,
    MOTOR_LEFT_FWD_PIN,
    MOTOR_RIGHT_BWD_PIN,
    MOTOR_RIGHT_FWD_PIN,
    PCA9685_FREQUENCY_HZ,
    PCA9685_I2C_ADDRESS,
    PCA9685_SERVO_CHANNEL,
    STEERING_SERVO_ACTUATION_RANGE_DEG,
    STEERING_SERVO_MAX_PULSE_US,
    STEERING_SERVO_MIN_PULSE_US,
    USE_PCA9685_SERVO,
)


class DummyPWM:
    def __init__(self, *args, **kwargs):
        self.value = 0.0

    def close(self):
        pass


class DummyDigitalInput:
    def __init__(self, *args, **kwargs):
        self.value = 0
        self.when_activated = None
        self.when_deactivated = None

    def close(self):
        pass


class DummyDigitalOutput:
    def __init__(self, *args, **kwargs):
        self.value = 0

    def on(self):
        self.value = 1

    def off(self):
        self.value = 0

    def close(self):
        pass


class DummyServo:
    def __init__(self, *args, **kwargs):
        self.value = 0.0

    def close(self):
        pass


class PCA9685SteeringServo:
    def __init__(
        self,
        channel: int,
        address: int,
        frequency_hz: int,
        min_pulse_us: int,
        max_pulse_us: int,
        actuation_range_deg: int,
    ):
        if ServoKit is None or busio is None or board is None:
            raise RuntimeError("PCA9685 servo dependencies are unavailable")
        self._i2c = busio.I2C(board.SCL, board.SDA)
        self._kit = ServoKit(channels=16, i2c=self._i2c, address=address, frequency=frequency_hz)
        self._servo = self._kit.servo[channel]
        self._servo.set_pulse_width_range(min_pulse_us, max_pulse_us)
        self._servo.actuation_range = actuation_range_deg
        self._value = self._servo.actuation_range / 2.0
        self.value = self._value

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, raw_value):
        clamped = max(0.0, min(float(self._servo.actuation_range), float(raw_value)))
        self._servo.angle = clamped
        self._value = clamped

    def close(self):
        try:
            self._servo.angle = None
        except Exception:
            pass


class Hardware:
    def __init__(self, pulse_callback):
        self.gpio_initialized = False
        self.pin_factory = None
        self.steering_servo = DummyServo()
        self.motor_left_fwd = DummyPWM()
        self.motor_left_bwd = DummyPWM()
        self.motor_right_fwd = DummyPWM()
        self.motor_right_bwd = DummyPWM()
        self.hall_sensor = DummyDigitalInput()
        try:
            if USE_PCA9685_SERVO:
                self.steering_servo = self._init_device(
                    "PCA9685 steering servo",
                    PCA9685_SERVO_CHANNEL,
                    lambda: PCA9685SteeringServo(
                        channel=PCA9685_SERVO_CHANNEL,
                        address=PCA9685_I2C_ADDRESS,
                        frequency_hz=PCA9685_FREQUENCY_HZ,
                        min_pulse_us=STEERING_SERVO_MIN_PULSE_US,
                        max_pulse_us=STEERING_SERVO_MAX_PULSE_US,
                        actuation_range_deg=STEERING_SERVO_ACTUATION_RANGE_DEG,
                    ),
                )
                print(
                    f"Using PCA9685 steering servo at 0x{PCA9685_I2C_ADDRESS:02x}, channel {PCA9685_SERVO_CHANNEL}."
                )
            self.motor_left_fwd = self._init_pwm("left motor forward", MOTOR_LEFT_FWD_PIN)
            self.motor_left_bwd = self._init_pwm("left motor backward", MOTOR_LEFT_BWD_PIN)
            self.motor_right_fwd = self._init_pwm("right motor forward", MOTOR_RIGHT_FWD_PIN)
            self.motor_right_bwd = self._init_pwm("right motor backward", MOTOR_RIGHT_BWD_PIN)

            if ENABLE_HALL_SENSOR:
                self.hall_sensor = self._init_device(
                    "hall sensor",
                    HALL_SENSOR_GPIO_PIN,
                    lambda: DigitalInputDevice(HALL_SENSOR_GPIO_PIN, pull_up=True),
                )
                self.hall_sensor.when_activated = pulse_callback
                self.hall_sensor.when_deactivated = pulse_callback
            else:
                self.hall_sensor = DummyDigitalInput()

            self.gpio_initialized = True
            print("GPIO devices initialized successfully.")
        except Exception as e:
            print(f"Error initializing GPIO: {e}. Running in simulation mode.")
            self.cleanup()
            self.steering_servo = DummyServo()
            self.motor_left_fwd = DummyPWM()
            self.motor_left_bwd = DummyPWM()
            self.motor_right_fwd = DummyPWM()
            self.motor_right_bwd = DummyPWM()
            self.hall_sensor = DummyDigitalInput()

    def _init_device(self, label, pin, factory):
        last_exc = None
        for attempt in range(4):
            try:
                return factory()
            except Exception as exc:
                last_exc = exc
                is_temporarily_busy = (
                    getattr(exc, "errno", None) == errno.EAGAIN
                    or "Resource temporarily unavailable" in str(exc)
                )
                if not is_temporarily_busy or attempt == 3:
                    break
                time.sleep(0.25)
        raise RuntimeError(f"{label} on {pin} failed: {last_exc}") from last_exc

    def _init_pwm(self, label, pin):
        return self._init_device(
            label,
            f"GPIO {pin}",
            lambda: PWMOutputDevice(pin, frequency=1000, initial_value=0),
        )

    def cleanup(self):
        for device in [
            self.motor_left_fwd,
            self.motor_left_bwd,
            self.motor_right_fwd,
            self.motor_right_bwd,
        ]:
            try:
                device.value = 0
                device.close()
            except Exception:
                pass
        for device in [self.hall_sensor]:
            try:
                device.close()
            except Exception:
                pass
        try:
            self.steering_servo.value = STEERING_SERVO_ACTUATION_RANGE_DEG / 2.0
            time.sleep(0.05)
            self.steering_servo.close()
        except Exception:
            pass
