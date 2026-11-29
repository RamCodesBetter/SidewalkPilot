#!/usr/bin/python3
import json
import socket
import time
from typing import Dict, List

try:
    import serial
except Exception:
    serial = None


class Hub75DashboardSender:
    def __init__(
        self,
        transport: str,
        baud_rate: int,
        send_interval_sec: float = 0.1,
        serial_port: str | None = None,
        udp_host: str | None = None,
        udp_port: int | None = None,
    ):
        self.transport = str(transport).strip().lower()
        self.baud_rate = baud_rate
        self.send_interval_sec = send_interval_sec
        self.serial_port = serial_port
        self.udp_host = udp_host
        self.udp_port = udp_port
        self.serial_handle = None
        self.socket_handle = None
        self.udp_target = None
        self.last_send_time = 0.0
        self.last_connect_attempt = 0.0
        self.connect_retry_sec = 2.0
        self.import_error_reported = False
        self.pending_notifications: List[Dict[str, object]] = []

    def _ensure_connected(self):
        if self.transport == "serial" and self.serial_handle is not None:
            return True

        if (
            self.transport == "udp"
            and self.socket_handle is not None
            and self.udp_target is not None
        ):
            return True

        # This clock is for elapsed intervals: subtract two readings to get seconds. Its origin is
        # unspecified, so do not interpret a reading as a date or compare it to a wall-clock
        # timestamp.
        now = time.monotonic()

        if now - self.last_connect_attempt < self.connect_retry_sec:
            return False

        self.last_connect_attempt = now

        if self.transport == "udp":
            if not self.udp_host or self.udp_port is None:
                if not self.import_error_reported:
                    print("Hub75 dashboard telemetry disabled: UDP host/port not configured.")
                    self.import_error_reported = True
                return False
            try:
                addrinfo = socket.getaddrinfo(
                    self.udp_host,
                    self.udp_port,
                    type = socket.SOCK_DGRAM,
                )
                family, socktype, proto, _, sockaddr = addrinfo[0]
                self.socket_handle = socket.socket(family, socktype, proto)
                self.udp_target = sockaddr
                print(f"Hub75 dashboard telemetry sending UDP to {self.udp_host}:{self.udp_port}.")
                return True
            except Exception as exc:
                print(
                    f"Hub75 dashboard telemetry UDP setup failed for {self.udp_host}:{self.udp_port}: {exc}"
                )
                self.socket_handle = None
                self.udp_target = None
                return False

        if self.transport != "serial":
            if not self.import_error_reported:
                print(
                    f"Hub75 dashboard telemetry disabled: unsupported transport '{self.transport}'."
                )
                self.import_error_reported = True
            return False

        if serial is None:
            if not self.import_error_reported:
                print("Hub75 dashboard telemetry disabled: missing dependency 'pyserial'.")
                self.import_error_reported = True
            return False

        try:
            # Open a serial-port connection. The device identifies the endpoint and the baud rate
            # sets the bit rate; a successful open does not prove that incoming bytes are
            # complete, valid sensor packets.
            self.serial_handle = serial.Serial(
                self.serial_port, self.baud_rate, timeout = 0, write_timeout = 0
            )
            print(f"Hub75 dashboard telemetry connected on {self.serial_port} @ {self.baud_rate}.")
            return True
        except Exception as exc:
            print(f"Hub75 dashboard telemetry connect failed on {self.serial_port}: {exc}")
            self.serial_handle = None
            return False

    def send(
        self,
        speed_mph: float,
        gear: str,
        left_signal_visible: bool,
        right_signal_visible: bool,
        dashboard_alert: str,
        brightness_percent: int,
        dashboard_page: int = 1,
        dashboard_page_transition: str = "",
        servo_deg: float = 90.0,
        throttle_percent: int = 0,
        brake_percent: int = 0,
        drive_mode: str = "MAN",
        lidar_points: List[List[float]] | None = None,
        model_choice: str = "",
        camera_confidence_percent: int = 0,
        cpu_temp_c: float = 0.0,
        camera_pixels: List[str] | None = None,
    ):
        now = time.monotonic()

        if now - self.last_send_time < self.send_interval_sec:
            return False

        if not self._ensure_connected():
            return False

        payload = {
            "speed_mph": round(max(0.0, float(speed_mph)), 2),
            "gear": str(gear),
            "left_signal_visible": bool(left_signal_visible),
            "right_signal_visible": bool(right_signal_visible),
            "dashboard_alert": str(dashboard_alert)[:4],
            "brightness_percent": max(0, min(100, int(brightness_percent))),
            "dashboard_page": max(1, min(5, int(dashboard_page))),
            "dashboard_page_transition": str(dashboard_page_transition)[:8],
            "servo_deg": round(max(0.0, min(180.0, float(servo_deg))), 1),
            "throttle_percent": max(0, min(100, int(throttle_percent))),
            "brake_percent": max(0, min(100, int(brake_percent))),
            "drive_mode": str(drive_mode)[:3],
            "lidar_points": lidar_points or [],
            "model_choice": str(model_choice)[:4],
            "camera_confidence_percent": max(0, min(100, int(camera_confidence_percent))),
            "cpu_temp_c": round(max(0.0, min(99.0, float(cpu_temp_c))), 1),
            "camera_pixels": camera_pixels or [],
            "timestamp": time.time(),
        }
        notification_sent = False

        if self.pending_notifications:
            payload["dashboard_notification"] = self.pending_notifications[0]

        if self._write_payload(payload, now):
            notification_sent = "dashboard_notification" in payload

        if notification_sent:
            self.pending_notifications.pop(0)

        return True

    def send_shutdown(self):
        if not self._ensure_connected():
            return
        try:
            self._write_payload({"shutdown": True, "timestamp": time.time()}, time.monotonic())
        except Exception as exc:
            print(f"Hub75 dashboard telemetry shutdown write failed: {exc}")
            self.close()

    def queue_notification(self, cells: List[str], duration_sec: float = 2.0):
        # Queue transient messages separately from the normal dashboard readings so a later
        # telemetry update can still carry them.
        normalized_cells = [str(cell)[:2] for cell in cells[:8]]

        if len(normalized_cells) < 8:
            normalized_cells.extend([""] * (8 - len(normalized_cells)))

        self.pending_notifications.append(
            {
                "cells": normalized_cells,
                "duration_sec": max(0.1, float(duration_sec)),
            }
        )

    def _write_payload(self, payload, send_time_monotonic: float) -> bool:
        try:
            # Serialize Python values to JSON text. This returns a string; writing bytes to a file
            # or a socket is a separate operation.
            encoded = (json.dumps(payload) + "\n").encode("utf-8")

            if self.transport == "udp":
                if self.socket_handle is None or self.udp_target is None:
                    return False
                self.socket_handle.sendto(encoded, self.udp_target)
            else:
                if self.serial_handle is None:
                    return False
                self.serial_handle.write(encoded)

            self.last_send_time = send_time_monotonic
            return True
        except Exception as exc:
            print(f"Hub75 dashboard telemetry write failed: {exc}")
            self.close()
            return False

    def close(self):
        if self.serial_handle is not None:
            try:
                self.serial_handle.close()
            except Exception:
                pass
            self.serial_handle = None
        if self.socket_handle is not None:
            try:
                self.socket_handle.close()
            except Exception:
                pass

            self.socket_handle = None
            self.udp_target = None
