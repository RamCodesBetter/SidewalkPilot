// mg24_yaw_firmware.ino — stream the 6-axis IMU's gyro (deg/s) over USB
//
// Board:   Seeed Studio XIAO MG24 Sense (built-in 6-axis IMU).
// Purpose: read the gyro, subtract the resting bias, and print all 3 axes as
//          CSV over USB serial so the Pi can (a) see which axis is YAW and
//          (b) read the live yaw rate for steering correction.
//
// SETUP in Arduino IDE (confirmed from Seeed's XIAO MG24 wiki):
//   1. Settings -> "Additional boards manager URLs", add:
//        https://siliconlabs.github.io/arduino/package_arduinosilabs_index.json
//      then Tools -> Boards Manager -> search "Silicon Labs" -> Install.
//   2. Tools -> Board -> select the "XIAO MG24" variant.
//   3. Install the IMU library "Seeed_Arduino_LSM6DS3" — the MG24 Sense IMU is
//      an LSM6DS3TR-C at I2C 0x6A. It's NOT in Library Manager by default: get
//      the ZIP from github.com/Seeed-Studio/Seeed_Arduino_LSM6DS3 and add via
//      Sketch -> Include Library -> Add .ZIP Library. (This sketch already uses
//      its API: LSM6DS3 / readFloatGyroX/Y/Z.)
//   4. Select the port, Upload. Serial Monitor @ 115200 to verify.
//
// NOTE: the MG24 Sense POWER-GATES the IMU on pin PB1 — setup() drives PB1 HIGH
// to turn the IMU on (the wiki's deep-sleep demo drives it LOW to power down).
//
// GPIO/UART wiring to the Pi (this sketch streams on Serial1 = D6 TX0 / D7 RX0,
// and mirrors to USB Serial so the Arduino Serial Monitor still works):
//   MG24 D6 (TX0) ─► Pi UART RX        MG24 D7 (RX0) ◄─ Pi UART TX
//   MG24 GND ◄─► Pi GND                MG24 3V3/5V ◄─ Pi 3V3/5V
//   Both 3.3V logic — wire directly, no level shifter.
//
// IMPORTANT: keep the board STILL for ~1 second after it powers on — that's the
// gyro-bias calibration window.
//
// Output line (100 Hz):   gx,gy,gz      (deg/s, bias-corrected)

#include "Wire.h"
#include <LSM6DS3.h> // Seeed_Arduino_LSM6DS3 (install via .ZIP — see header)

LSM6DS3 imu(I2C_MODE, 0x6A); // MG24 Sense IMU = LSM6DS3TR-C at I2C 0x6A

float bias_x = 0.0, bias_y = 0.0, bias_z = 0.0;

void setup() {
  Serial.begin(115200);  // USB CDC — for the Arduino Serial Monitor while testing
  Serial1.begin(115200); // GPIO UART on D6 (TX0) / D7 (RX0) — this goes to the Pi
  unsigned long t0 = millis();
  while (!Serial && millis() - t0 < 3000) {
  } // wait up to 3s for USB (fine if no USB)

  // The MG24 Sense power-gates the IMU on PB1 (wiki deep-sleep demo pulls it LOW
  // to power down). Drive HIGH so the IMU is powered before we talk to it.
  pinMode(PB1, OUTPUT);
  digitalWrite(PB1, HIGH);
  delay(50);

  if (imu.begin() != 0) {
    while (1) {
      Serial.println("ERR,imu_init_failed");
      Serial1.println("ERR,imu_init_failed");
      delay(500);
    }
  }

  // A stationary gyro should read zero angular velocity. Average its residual
  // readings per axis here and subtract them in loop(). Moving during this
  // interval would make real rotation look like sensor bias.
  const int N = 300;
  for (int i = 0; i < N; i++) {
    bias_x += imu.readFloatGyroX();
    bias_y += imu.readFloatGyroY();
    bias_z += imu.readFloatGyroZ();
    delay(3);
  }
  bias_x /= N;
  bias_y /= N;
  bias_z /= N;
  Serial.println("READY");
  Serial1.println("READY"); // the Pi can wait for this line
}

// Subtract the measured resting offset from the gyro readings. The resulting stream is angular
// rate, not an absolute compass heading.
void loop() {
  float gx = imu.readFloatGyroX() - bias_x; // deg/s
  float gy = imu.readFloatGyroY() - bias_y;
  float gz = imu.readFloatGyroZ() - bias_z;

  // stream to BOTH: USB (debug on the Mac) + GPIO UART (the Pi reads this one)
  // For a floating-point value the second argument is the number of decimal places to print. This
  // writes text, not a two-byte binary gyro value. The comma writes separate fields so the Pi can
  // split a line into three axis readings.
  Serial.print(gx, 2);
  Serial.print(',');
  Serial.print(gy, 2);
  Serial.print(',');
  Serial.println(gz, 2);
  Serial1.print(gx, 2);
  Serial1.print(',');
  Serial1.print(gy, 2);
  Serial1.print(',');
  Serial1.println(gz, 2);

  delay(10); // 100 Hz
}
