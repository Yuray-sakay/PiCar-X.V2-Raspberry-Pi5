"""Control AVAIR from the focused VS Code Remote-SSH terminal.

Run on AVAIR with: python3 customized/3.keyboard_control.py
W/S drive, A/D steer, Space stops, I/K/J/L move the camera, Ctrl+C exits.

Terminal input supplies characters, without key-release events. Each direction
expires after INPUT_TIMEOUT unless refreshed by keyboard repeat. Recently typed
keys can combine, but true simultaneous held-key tracking is unavailable.
The initial keyboard-repeat delay can cause a pause. Space stops immediately.
"""

import argparse
import os
import select
import signal
import sys
import termios
import tty
from contextlib import contextmanager
from time import monotonic

FORWARD_SPEED = 50
REVERSE_SPEED = 40
TURN_ANGLE = 30
ACCELERATION = 50        # Speed command units per second.
DECELERATION = 100
STEERING_RATE = 90       # Degrees per second.
CAMERA_RATE = 30
REVERSE_PAUSE = 0.15     # Pause at zero before changing motor direction.
INPUT_TIMEOUT = 0.5      # Maximum age of an individual control key.
LOOP_INTERVAL = 0.02
ALLOWED_KEYS = frozenset('wasdikjl')


def approach(current, target, step):
    """Move toward a target without overshooting."""
    return current + max(-step, min(step, target - current))


def targets(keys):
    drive = int('w' in keys) - int('s' in keys)
    steering = int('d' in keys) - int('a' in keys)
    return drive * (FORWARD_SPEED if drive > 0 else REVERSE_SPEED), steering * TURN_ANGLE


class Controller:
    def __init__(self, car):
        self.car = car
        self.speed = self.steering = self.pan = self.tilt = 0.0
        self.last_direction = 0
        self.zero_since = monotonic()
        self.car.stop()
        self.car.set_dir_servo_angle(0)
        self.car.set_cam_pan_angle(0)
        self.car.set_cam_tilt_angle(0)

    def tick(self, keys, emergency, dt, now):
        target_speed, target_steering = targets(keys)
        old_speed = self.speed
        if emergency:
            # Space and expired input bypass the ramp.
            self.speed = 0.0
            self.car.stop()
            target_steering = 0
        else:
            desired_direction = (target_speed > 0) - (target_speed < 0)
            if desired_direction and self.last_direction and desired_direction != self.last_direction:
                if self.speed or now - self.zero_since < REVERSE_PAUSE:
                    target_speed = 0
            rate = ACCELERATION if abs(target_speed) > abs(self.speed) else DECELERATION
            self.speed = approach(self.speed, target_speed, rate * dt)

        if old_speed and not self.speed:
            self.zero_since = now
        if self.speed:
            self.last_direction = 1 if self.speed > 0 else -1
        self.steering = approach(self.steering, target_steering, STEERING_RATE * dt)
        self.car.set_dir_servo_angle(self.steering)
        if self.speed > 0:
            self.car.forward(self.speed)
        elif self.speed < 0:
            self.car.backward(-self.speed)
        elif old_speed and not emergency:
            self.car.stop()

        if not emergency:
            self.tilt = max(-30, min(30, self.tilt + ('i' in keys) * CAMERA_RATE * dt - ('k' in keys) * CAMERA_RATE * dt))
            self.pan = max(-30, min(30, self.pan + ('l' in keys) * CAMERA_RATE * dt - ('j' in keys) * CAMERA_RATE * dt))
            self.car.set_cam_tilt_angle(self.tilt)
            self.car.set_cam_pan_angle(self.pan)


class TerminalInput:
    """Keep individual key deadlines and discard terminal escape sequences."""

    def __init__(self):
        self.pressed_at = {}
        self.escape = None

    def feed(self, data, now):
        # Stop wins over every other character in this input batch.
        if any(value in data for value in (b'\x03', b'\x04')):
            raise KeyboardInterrupt
        if b' ' in data:
            self.pressed_at.clear()
            self.escape = None
            return True
        for value in data:
            if value == 27:
                self.escape = 'start'
                continue
            if self.escape == 'start':
                self.escape = 'sequence' if value in (ord('['), ord('O')) else None
                continue
            if self.escape == 'sequence':
                if 0x40 <= value <= 0x7e:
                    self.escape = None
                continue
            key = chr(value).lower()
            if key in ALLOWED_KEYS:
                self.pressed_at[key] = now
        return False

    def snapshot(self, now):
        expired = {key for key, stamp in self.pressed_at.items()
                   if now - stamp >= INPUT_TIMEOUT}
        for key in expired:
            del self.pressed_at[key]
        keys = frozenset(self.pressed_at)
        # Steering/camera repeats must not prolong expired motor commands.
        drive_expired = bool(expired & {'w', 's'}) and not keys & {'w', 's'}
        return keys, not keys or drive_expired


@contextmanager
def terminal_mode(fd):
    previous = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        settings = termios.tcgetattr(fd)
        settings[0] &= ~(termios.IXON | termios.IXOFF)
        termios.tcsetattr(fd, termios.TCSANOW, settings)
        termios.tcflush(fd, termios.TCIFLUSH)
        yield
    finally:
        # A disconnected terminal may no longer accept settings.
        try:
            termios.tcsetattr(fd, termios.TCSANOW, previous)
        except termios.error:
            pass


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    if not sys.stdin.isatty():
        raise SystemExit('Run this script in an interactive AVAIR terminal.')
    fd = sys.stdin.fileno()
    if os.tcgetpgrp(fd) != os.getpgrp():
        raise SystemExit('Run this script in the foreground of the AVAIR terminal.')
    car = None
    old_handlers = {}

    def terminate(signum, frame):
        raise KeyboardInterrupt

    try:
        # Exit cleanly on terminal hangup and suspend requests as well as Ctrl+C.
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP,
                    signal.SIGQUIT, signal.SIGTSTP):
            old_handlers[sig] = signal.signal(sig, terminate)
        with terminal_mode(fd):
            try:
                from picarx import Picarx
                car = Picarx()
                controller = Controller(car)
                keyboard = TerminalInput()
                print('AVAIR terminal control — keep this terminal focused.')
                print('W/S drive; A/D steer; I/K/J/L camera; Space stops; Ctrl+C exits.')
                print(f'Each key expires after {INPUT_TIMEOUT:g}s without repeat.')
                print('Combinations use recent key events. Release detection is unavailable.', flush=True)
                previous = monotonic()
                while True:
                    if os.tcgetpgrp(fd) != os.getpgrp():
                        raise RuntimeError('Control terminal is no longer in the foreground.')
                    ready, _, _ = select.select([fd], [], [], LOOP_INTERVAL)
                    emergency = False
                    if ready:
                        data = os.read(fd, 256)
                        if not data:
                            break  # Terminal closed / end of input.
                        emergency = keyboard.feed(data, monotonic())
                        if emergency:
                            # Discard queued characters so Space cannot be undone by a backlog.
                            termios.tcflush(fd, termios.TCIFLUSH)
                    now = monotonic()
                    keys, expired = keyboard.snapshot(now)
                    controller.tick(keys, emergency or expired,
                                    min(now - previous, 0.05), now)
                    previous = now
            finally:
                # Stop before restoring terminal settings or reporting exceptions.
                if car is not None:
                    car.stop()
                    car.set_dir_servo_angle(0)
                    car.set_cam_tilt_angle(0)
                    car.set_cam_pan_angle(0)
    except KeyboardInterrupt:
        pass
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)


if __name__ == '__main__':
    main()
