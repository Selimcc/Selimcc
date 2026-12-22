#!/usr/bin/env python3
"""
Phone Mouse: use your phone (iPhone or Android) as an air mouse for this computer.

How it works
  This script serves a web page over your Wi-Fi. The phone opens it (nothing to
  install), the page reads the phone's motion sensors (gyroscope) and sends the
  movement back here, and this script moves the real cursor. Clicks and scroll
  are big buttons on the phone's screen. The iPhone app (see README) instead
  streams its raw sensors, and this script works out the cursor moves itself.

Setup (once)   pip install aiohttp pynput cryptography qrcode
Run            python phone_mouse.py
Then scan the QR code with a phone on the same Wi-Fi network.

Options
  --port 8443        port to listen on
  --ip 192.168.1.20  address to put in the link, if the detected one is wrong
  --tailscale        put this computer's Tailscale address (100.x.y.z) in the link
  --dry-run          print the mouse actions instead of performing them

Away from this Wi-Fi (Tailscale)
  With Tailscale connected on this computer and on the phone, run
  python phone_mouse.py --tailscale (on Windows: phone_mouse_tailscale.bat).
  The link and the QR code then use this computer's Tailscale address, so the
  phone reaches it from any network (mobile data, another Wi-Fi) with no port
  opened on your router. Scan the new code (iPhone app: tap Pair first). The
  same-Wi-Fi link keeps working at the same time. If Tailscale isn't installed
  or isn't connected, the script says so and stops.

Phones only give motion sensors to HTTPS pages, so the script makes its own
self-signed certificate: the phone warns about it on the first visit, which is
expected. It covers the local address and the Tailscale one; when one of them
is new, the certificate is made again and the browser warns once more. A secret
key in the link stops other people on the network from taking over your mouse.
"""
import argparse
import asyncio
import contextlib
import csv
import datetime
import ipaddress
import json
import logging
import math
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

try:
    from aiohttp import web
except ImportError:
    sys.exit("Missing packages. Run:  pip install aiohttp pynput cryptography qrcode")

CONF_DIR = Path.home() / ".phone_mouse"
QUIET_RELEASE_S = 2.5  # release held buttons if the phone goes silent this long
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")  # every Tailscale IPv4 address is in this range


# --------------------------------------------------------------------------- mouse

class PrintMouse:
    """Stand-in used with --dry-run: prints what would happen."""

    def move(self, dx, dy):
        print(f"move {dx:+d} {dy:+d}", flush=True)

    def press(self, button):
        print(f"press {button}", flush=True)

    def release(self, button):
        print(f"release {button}", flush=True)

    def scroll(self, dx, dy):
        print(f"scroll {dy:+g}", flush=True)


def make_mouse(dry_run):
    if dry_run:
        return PrintMouse(), {"l": "left", "r": "right"}
    if sys.platform == "win32":
        # Work in real pixels even when Windows display scaling is 125 % / 150 %.
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            with contextlib.suppress(Exception):
                ctypes.windll.user32.SetProcessDPIAware()
    try:
        from pynput.mouse import Button, Controller
        return Controller(), {"l": Button.left, "r": Button.right}
    except ImportError:
        sys.exit("Missing package. Run:  pip install pynput")
    except Exception as exc:
        sys.exit(f"Can't control the mouse on this system: {exc}")


def num(value, limit=5000.0):
    """Number sent by the phone, with junk (text, NaN, huge values) neutralised."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(-limit, min(limit, f)) if math.isfinite(f) else 0.0


class Recorder:
    """Saves the phone's raw motion data during the guided recording (Record button in table mode), so the table
    mode can be tuned on real data. One CSV per recording, in a "recordings" folder next to this script."""

    COLUMNS = ["t_ms", "step", "ax", "ay", "az", "gx", "gy", "gz", "rot_a", "rot_b", "rot_g", "beta", "gamma"]

    def __init__(self, folder):
        self.folder, self.file, self.writer, self.path = folder, None, None, None

    def write(self, rows):
        if not isinstance(rows, list):
            return
        if self.file is None:
            self.folder.mkdir(parents=True, exist_ok=True)
            self.path = self.folder / time.strftime("table-recording-%Y%m%d-%H%M%S.csv")
            self.file = open(self.path, "w", newline="")
            self.writer = csv.writer(self.file)
            self.writer.writerow(self.COLUMNS)
            print("Recording the phone's motion...", flush=True)
        for row in rows[:500]:
            if isinstance(row, list) and len(row) == len(self.COLUMNS):
                label = "".join(c for c in str(row[1]) if c.isalnum() or c in "-_")[:20]
                values = ["" if v is None else round(num(v, 1e7), 5) for v in row]
                self.writer.writerow([values[0], label] + values[2:])

    def close(self):
        if self.file:
            self.file.close()
            print(f"Recording saved: {self.path}", flush=True)
            self.file = None


# --------------------------------------------------------------------------- motion from the iPhone app
# The iPhone app only streams its raw sensors (100 samples a second); the pointing is worked out here, so it can be
# tuned in this file without reinstalling the app. (The web page still works it out itself, in its own script.)

def _norm(v):
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return (v[0] / n, v[1] / n, v[2] / n) if n > 1e-9 else (0.0, 0.0, 0.0)


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _alpha(cutoff, dt):
    """Weight of a new sample in a first-order low-pass filter with this cutoff (Hz)."""
    return 1.0 / (1.0 + 1.0 / (2 * math.pi * cutoff * dt))


class AirPointer:
    """Air mode: aim the phone at the screen (like a TV remote, or upright like a camera) and turn it; the cursor
    follows the turn of the aimed direction. The hand's shake is smoothed out: the aimed direction goes through a
    low-pass filter that is strong while the hand is nearly still and fades as it moves faster (a "1 euro" filter:
    steady cursor, no lag on quick moves). Slow hand drift barely moves the cursor; quick moves go farther."""

    MIN_CUTOFF = 0.7      # Hz: smoothing while nearly still (hand shake is 4-12 Hz)
    BETA = 0.06           # Hz per deg/s: less smoothing, so less lag, as the hand moves faster
    D_CUTOFF = 2.0        # Hz: smoothing of the speed estimate that drives the above
    SLOW = 1.2            # deg/s: below this the hand is drifting, the cursor doesn't follow
    PRECISE = 5.0         # deg/s: from here on, the normal (precise) gain
    LOW_GAIN = 0.25       # gain at precise speeds, as a share of the full gain
    FULL_RATE = 120.0     # deg/s: full gain from this speed
    PX_PER_DEG = 60.0     # full gain, before the Speed slider

    def __init__(self):
        self.reset()

    def reset(self):
        self.aim_top = None
        self.last = None
        self.ax = self.ay = 0.0          # aimed direction, integrated (deg): left / up
        self.fx = self.fy = None         # the same, smoothed
        self.sx = self.sy = 0.0          # smoothed angular speed (deg/s)

    def kinematics(self, g, r):
        """Angular speed of the aimed direction in deg/s (+ = left, + = up), or None if it can't be told."""
        up = _norm((-g[0], -g[1], -g[2]))                 # CoreMotion's gravity points down
        top, back = (0.0, 1.0, 0.0), (0.0, 0.0, -1.0)
        # Aim with whichever of the top edge and the back is nearer horizontal. Only switch once the current
        # one gets steep, so it doesn't flap when the phone is held at 45 degrees.
        steep_top, steep_back = abs(_dot(top, up)), abs(_dot(back, up))
        top_is_best = steep_top <= steep_back
        use_top = top_is_best if self.aim_top is None else self.aim_top
        steep_now = steep_top if use_top else steep_back
        steep_best = steep_top if top_is_best else steep_back
        if use_top != top_is_best and steep_now > 0.8 and steep_best < steep_now - 0.1:
            use_top = top_is_best
        self.aim_top = use_top
        aim = top if use_top else back
        left = _cross(up, aim)                              # horizontal, to the left of the aim
        d = _dot(up, aim)
        rise = (up[0] - d * aim[0], up[1] - d * aim[1], up[2] - d * aim[2])   # vertical, across the aim
        if _dot(left, left) <= 0.04 or _dot(rise, rise) <= 0.04:
            return None
        sweep = _cross(r, aim)                              # how fast the aimed point moves
        return _dot(sweep, _norm(left)) * 180 / math.pi, _dot(sweep, _norm(rise)) * 180 / math.pi

    def gain(self, rate):
        """Share of the full gain at this speed (deg/s): 0 while drifting, LOW_GAIN when precise, 1 when quick."""
        if rate <= self.SLOW:
            return 0.0
        if rate < self.PRECISE:
            x = (rate - self.SLOW) / (self.PRECISE - self.SLOW)
            return self.LOW_GAIN * x * x * (3 - 2 * x)
        return self.LOW_GAIN + (1 - self.LOW_GAIN) * min((rate - self.PRECISE) / (self.FULL_RATE - self.PRECISE), 1.0)

    def update(self, ts, g, r, speed=1.0):
        """ts: sample time (s); g: gravity (g units); r: rotation rate (rad/s), both in the phone's axes
        (x right, y towards the top edge, z out of the screen). Returns the cursor move (dx, dy) in pixels."""
        if self.last is None or not 0 < ts - self.last <= 0.1:   # first sample, or a gap: start afresh
            self.last = ts
            self.fx = None
            return 0.0, 0.0
        dt = max(ts - self.last, 0.004)
        self.last = ts
        k = self.kinematics(g, r)
        if k is None:
            return 0.0, 0.0
        h, v = k
        self.ax += h * dt
        self.ay += v * dt
        if self.fx is None:
            self.fx, self.fy, self.sx, self.sy = self.ax, self.ay, h, v
            return 0.0, 0.0
        a = _alpha(self.D_CUTOFF, dt)
        self.sx += a * (h - self.sx)
        self.sy += a * (v - self.sy)
        a = _alpha(self.MIN_CUTOFF + self.BETA * math.hypot(self.sx, self.sy), dt)
        dfx, dfy = a * (self.ax - self.fx), a * (self.ay - self.fy)
        self.fx += dfx
        self.fy += dfy
        k = self.PX_PER_DEG * speed * self.gain(math.hypot(dfx, dfy) / dt)
        return -dfx * k, -dfy * k


class TableTracker:
    """Table mode: the phone lies flat and slides like a mouse. With no sensor that sees the table, the slide is
    worked out from the accelerometer: acceleration is added up into a speed while the phone slides, and the speed
    is set back to exactly zero as soon as it rests. Tuned on a real recording (iPhone 15 without a case): the phone
    turns a lot while it slides, so the speed is turned along with it (gyroscope z); it rocks on its camera bump,
    and those jolts no longer cut the slide short; every stop blocks the opposite direction for a moment (no
    snap-back). Lifting it (to reposition, like a mouse) or tapping the screen moves nothing. The web page's script
    runs the same algorithm."""

    A_START = 0.25     # m/s2: push needed to start moving from rest
    A_RESTART = 0.9    # m/s2: push needed to go back the way you came, just after a stroke (stops snap-back)
    QUIET_A = 0.15     # m/s2: below this (and no rotation) for QUIET_S seconds = the phone is resting
    QUIET_ROT = 0.15   # rad/s
    QUIET_S = 0.08     # s (resting is confirmed faster when the phone was already slow)
    QUIET_S_FAST = 0.25  # s: a smooth slide at steady speed also looks quiet, so wait longer before stopping it
    BLOCK_S = 0.4      # s: after a stop, going the opposite way needs a real push (A_RESTART)
    TAP_AZ = 1.5       # m/s2: vertical jolt while resting = a tap on the screen
    TAP_S = 0.15       # s ignored after a tap (the finger nudges the phone)
    JOLT_S = 0.15      # s: a jolt while sliding (the phone rocking on its camera bump) shakes it this long
    FLAT = 0.966       # cos(15 deg): flatter than this counts as lying on the table
    NOISE0 = 0.03      # m/s2: typical resting sensor noise, refined while the phone rests
    DAMP_AFTER = 0.04  # s of calm before the speed starts fading
    DAMP_TAU = 0.15    # s: how fast it fades
    ONSET_TAU = 0.15   # s: memory of the push before it was strong enough to count (so a slide starts at its start)

    def __init__(self):
        self.vx = self.vy = 0.0
        self.ox = self.oy = 0.0          # speed gathered from the onset of a push, before it was strong enough
        self.peak = 0.0                  # top speed of the current stroke
        self.rx = self.ry = 0.0          # recent direction of travel (speed smoothed over ~0.1 s, turned with the phone)
        self.moving = False
        self.last_t = None
        self.quiet_since = None
        self.settle_until = 0.0
        self.block_until = 0.0
        self.bx = self.by = 0.0          # direction of the last stroke
        self.noise2 = self.NOISE0 ** 2   # resting noise level (variance per axis), learnt on the fly
        self.jolt_until = 0.0
        self.jx = self.jy = 0.0          # speed when the jolt hit (turned with the phone)

    def stop(self, t):
        recent = math.hypot(self.rx, self.ry)
        if self.peak > 0.02 and recent > 0:   # a real stroke just ended: don't let its braking start a move back
            self.bx, self.by = self.rx / recent, self.ry / recent
            self.block_until = t + self.BLOCK_S
        self.vx = self.vy = self.rx = self.ry = self.peak = 0.0
        self.ox = self.oy = 0.0
        self.jolt_until = 0.0
        self.moving = False

    def update(self, t, ax, ay, az, up_z, rot, speed=1.0, wz=0.0):
        """t: seconds. ax, ay, az: real acceleration in m/s2 in the phone's axes (x right, y towards the top
        edge, z out of the screen). up_z: z of the unit 'up' vector in those axes (1 = flat, screen up).
        rot: rotation speed in rad/s. wz: turn rate around z (rad/s, counter-clockwise seen from above).
        Returns the cursor move (dx, dy) in pixels."""
        dt = 0.0 if self.last_t is None else min(max(t - self.last_t, 0.004), 0.05)
        self.last_t = t

        if up_z < self.FLAT:                                                   # lifted or tilted
            self.stop(t)
            self.settle_until = t + 0.15
            self.quiet_since = None
            return 0.0, 0.0
        if t < self.settle_until:
            return 0.0, 0.0
        if abs(az) > self.TAP_AZ:
            if not self.moving:                                                 # a tap while resting
                self.settle_until = t + self.TAP_S
                return 0.0, 0.0
            if t >= self.jolt_until:                                            # a jolt while sliding
                self.jx, self.jy = self.vx, self.vy
            self.jolt_until = t + self.JOLT_S

        a = math.hypot(ax, ay)
        if not self.moving and a < 0.3 and rot < self.QUIET_ROT:   # learn (slowly) how noisy it is at rest
            self.noise2 += 0.004 * ((ax * ax + ay * ay) / 2 - self.noise2)
        sigma = min(math.sqrt(self.noise2), 0.08)          # thresholds scale with it (noisier phone/desk = higher)
        a_start, a_restart = max(self.A_START, 6 * sigma), max(self.A_RESTART, 10 * sigma)
        quiet_a = max(self.QUIET_A, 4 * sigma)

        if a < quiet_a and rot < self.QUIET_ROT:
            if self.quiet_since is None:
                self.quiet_since = t
            calm = t - self.quiet_since
            if calm >= self.DAMP_AFTER:                    # calm: let the speed fade (limits overshoot at stops)
                fade = math.exp(-dt / self.DAMP_TAU)
                self.vx *= fade
                self.vy *= fade
            wait = self.QUIET_S if math.hypot(self.vx, self.vy) < 0.03 else self.QUIET_S_FAST
            if calm >= wait:                                                    # resting: speed is exactly 0
                if self.moving:
                    self.stop(t)
                return 0.0, 0.0
        else:
            self.quiet_since = None

        if not self.moving:
            # remember the beginning of the push (it fades, so resting noise adds up to nothing)
            fade = math.exp(-dt / self.ONSET_TAU)
            self.ox = self.ox * fade + ax * dt
            self.oy = self.oy * fade + ay * dt
            if a < quiet_a:
                self.ox = self.oy = 0.0
            backwards = t < self.block_until and ax * self.bx + ay * self.by < 0
            if a < (a_restart if backwards else a_start):
                return 0.0, 0.0
            self.moving = True
            if self.ox * ax + self.oy * ay > 0:          # the slide started a little earlier: count that part
                self.vx, self.vy = self.ox - ax * dt, self.oy - ay * dt

        # Speed in the phone's frame: add the push, and turn the speed the other way when the phone turns.
        turn = wz * dt
        c, s = math.cos(turn), math.sin(turn)
        ox, oy = c * self.vx + s * self.vy, -s * self.vx + c * self.vy
        self.vx, self.vy = ox + ax * dt, oy + ay * dt
        if t < self.jolt_until:          # shaken: its ups and downs cancel out, so just keep adding them up
            self.jx, self.jy = c * self.jx + s * self.jy, -s * self.jx + c * self.jy
            stopped = False
        elif self.jolt_until > 0:        # shaking over: going against the speed it had before = stopped meanwhile
            stopped = self.vx * self.jx + self.vy * self.jy < 0
            self.jolt_until = 0.0
        else:                            # the speed went through zero: braking overshot, stroke over
            stopped = self.vx * ox + self.vy * oy < 0
        if stopped:
            self.stop(t)
            return 0.0, 0.0
        mix = min(dt / 0.1, 1.0)
        self.rx, self.ry = c * self.rx + s * self.ry, -s * self.rx + c * self.ry
        self.rx += mix * (self.vx - self.rx)
        self.ry += mix * (self.vy - self.ry)
        self.peak = max(self.peak, math.hypot(self.vx, self.vy))

        mm_s = math.hypot(self.vx, self.vy) * 1000
        k = 10 * speed * (0.6 + 0.8 * min(mm_s / 300, 1))                       # pixels per mm, faster = farther
        return self.vx * dt * 1000 * k, -self.vy * dt * 1000 * k


class SessionLog:
    """Everything the app streams, one CSV per connection in the "recordings" folder (raw sensors, what the cursor
    did, button events), to tune the pointing on real use. Capped at 15 minutes a file; the 8 newest are kept."""

    COLUMNS = ["ms", "ts", "gx", "gy", "gz", "ux", "uy", "uz", "rx", "ry", "rz", "mode", "dx", "dy", "event"]
    MAX_ROWS, KEEP = 15 * 60 * 100, 8

    def __init__(self, folder):
        self.start = time.monotonic()
        self.rows = 0
        self.file = None
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for old in sorted(folder.glob("session-*.csv"))[:-(self.KEEP - 1)]:
                with contextlib.suppress(OSError):
                    old.unlink()
            self.path = folder / time.strftime("session-%Y%m%d-%H%M%S.csv")
            self.file = open(self.path, "w", newline="")
            self.writer = csv.writer(self.file)
            self.writer.writerow(self.COLUMNS)
        except OSError as exc:
            print(f"Can't write the session log: {exc}")

    def row(self, sample=None, mode="", dx=0.0, dy=0.0, event=""):
        if self.file is None or self.rows >= self.MAX_ROWS:
            return
        self.rows += 1
        ms = round((time.monotonic() - self.start) * 1000, 1)
        values = [round(v, 5) for v in sample] if sample else [""] * 10
        self.writer.writerow([ms] + values + [mode, round(dx, 2), round(dy, 2), event])

    def close(self):
        if self.file:
            self.file.close()
            self.file = None


class Motion:
    """Turns the app's raw sensor stream into cursor moves, in air or table mode, and steadies clicks."""

    UNDO_S, UNDO_PX = 0.15, 80.0     # a click puts back the cursor's last moves (pressing wobbles the phone)
    PRESS_FREEZE_S, RELEASE_FREEZE_S, SCROLL_FREEZE_S = 0.15, 0.08, 0.15

    def __init__(self, move, folder):
        self.move, self.folder = move, folder
        self.active = False
        self.mode, self.paused, self.speed, self.flip_x, self.flip_y = "air", False, 1.0, False, False
        self.air, self.table = AirPointer(), TableTracker()
        self.frozen_until = 0.0
        self.recent = []                 # (time, dx, dy) of the latest cursor moves
        self.log = None
        self.last_ts = None

    def start(self):
        self.stop()
        self.active = True
        self.air.reset()
        self.table = TableTracker()
        self.frozen_until = 0.0
        self.recent.clear()
        self.log = SessionLog(self.folder)

    def stop(self):
        self.active = False
        if self.log:
            self.log.close()
            self.log = None

    def configure(self, item):
        mode = "table" if item.get("mode") == "table" else "air"
        if mode != self.mode:
            self.air.reset()
            self.table = TableTracker()
        self.mode = mode
        self.paused = bool(item.get("paused"))
        self.speed = max(0.1, min(5.0, num(item.get("speed"), 5) or 1.0))
        self.flip_x, self.flip_y = bool(item.get("fx")), bool(item.get("fy"))
        self.event(f"cfg {mode}{' paused' if self.paused else ''} speed {self.speed:.2f}"
                   f"{' flipx' if self.flip_x else ''}{' flipy' if self.flip_y else ''}")

    def event(self, text):
        if self.log:
            self.log.row(event=text)

    def sample(self, s):
        if not isinstance(s, list) or len(s) != 10:
            return
        ts, gx, gy, gz, ux, uy, uz, rx, ry, rz = (num(v, 1e9) for v in s)
        if self.last_ts is not None and not 0 < ts - self.last_ts <= 0.2:   # a gap (paused, scanning...)
            self.air.reset()
            self.table = TableTracker()
        self.last_ts = ts
        if self.mode == "table":
            g = math.sqrt(gx * gx + gy * gy + gz * gz) or 1.0
            # CoreMotion reports acceleration the other way round (lying still, gravity reads -1 on z): the
            # phone's real acceleration is minus userAcceleration. Converted from g to m/s2.
            dx, dy = self.table.update(ts, -ux * 9.81, -uy * 9.81, -uz * 9.81, -gz / g,
                                       math.sqrt(rx * rx + ry * ry + rz * rz), self.speed, rz)
        else:
            dx, dy = self.air.update(ts, (gx, gy, gz), (rx, ry, rz), self.speed)
        if self.flip_x:
            dx = -dx
        if self.flip_y:
            dy = -dy
        now = time.monotonic()
        if self.paused or now < self.frozen_until:
            dx = dy = 0.0
        if self.log:
            self.log.row([ts, gx, gy, gz, ux, uy, uz, rx, ry, rz], self.mode, dx, dy)
        if dx or dy:
            self.move(dx, dy)
            self.recent.append((now, dx, dy))
            if len(self.recent) > 60:
                del self.recent[:30]

    def freeze(self, seconds):
        self.frozen_until = max(self.frozen_until, time.monotonic() + seconds)

    def before_press(self, button):
        """Pressing wobbles the phone a split second before the press registers. If the cursor only moved a little
        in that moment, put it back, so the click lands where you were pointing."""
        now = time.monotonic()
        sx = sum(dx for t, dx, dy in self.recent if now - t <= self.UNDO_S)
        sy = sum(dy for t, dx, dy in self.recent if now - t <= self.UNDO_S)
        self.recent.clear()
        if (sx or sy) and math.hypot(sx, sy) <= self.UNDO_PX:
            self.move(-sx, -sy)
        self.freeze(self.PRESS_FREEZE_S)
        self.event(f"press {button}")

    def before_release(self, button):
        self.freeze(self.RELEASE_FREEZE_S)
        self.event(f"release {button}")

    def scrolled(self, notches):
        self.freeze(self.SCROLL_FREEZE_S)
        self.event(f"scroll {notches:+.2f}")


class Bridge:
    """Turns the phone's messages into mouse actions."""

    # Windows accepts fractions of a wheel notch (smoother scrolling); macOS/Linux don't.
    SCROLL_STEP = 0.25 if sys.platform == "win32" else 1.0

    def __init__(self, mouse, buttons):
        self.mouse, self.buttons = mouse, buttons
        self.fx = self.fy = self.fs = 0.0  # sub-pixel / sub-notch remainders
        self.held = set()
        self.last_seen = time.monotonic()
        here = Path(__file__).resolve().parent
        self.recorder = Recorder(here / "recordings")
        self.motion = Motion(self.move_by, here / "recordings")
        self.log_path = here / "phone_mouse.log"
        with contextlib.suppress(OSError):
            if self.log_path.stat().st_size > 2_000_000:
                self.log_path.replace(here / "phone_mouse.old.log")

    def note(self, text):
        """Printed, and kept in phone_mouse.log next to this script (what the app reports, connections...)."""
        print(text, flush=True)
        with contextlib.suppress(OSError):
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S.%f}"[:-3] + f"  {text}\n")

    def move_by(self, dx, dy):
        """Moves the cursor; fractions of a pixel are carried over."""
        self.fx += dx
        self.fy += dy
        ix, iy = int(self.fx), int(self.fy)
        if ix or iy:
            self.fx -= ix
            self.fy -= iy
            self.mouse.move(ix, iy)

    def handle(self, raw):
        self.last_seen = time.monotonic()
        try:
            items = json.loads(raw)
        except ValueError:
            return
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            return
        for item in items[:500]:
            if isinstance(item, dict):
                try:
                    self.apply(item)
                except Exception as exc:  # one bad event must not kill the connection
                    print(f"Ignored {item!r}: {exc}")

    def apply(self, item):
        kind = item.get("t")
        if kind == "i":  # raw sensor sample from the iPhone app
            self.motion.sample(item.get("s"))
        elif kind == "m":  # move, in pixels, worked out by the web page
            self.move_by(num(item.get("dx")), num(item.get("dy")))
        elif kind in ("d", "u"):  # button down / up
            button = self.buttons.get(item.get("b"))
            if button is None:
                return
            if self.motion.active:   # the app leaves steadying the click to this side
                (self.motion.before_press if kind == "d" else self.motion.before_release)(item.get("b"))
            if kind == "d":
                self.mouse.press(button)
                self.held.add(button)
            else:
                self.mouse.release(button)
                self.held.discard(button)
        elif kind == "s":  # scroll, in wheel notches (+ = up)
            if self.motion.active:
                self.motion.scrolled(num(item.get("n"), 50))
            self.fs += num(item.get("n"), 50)
            steps = int(self.fs / self.SCROLL_STEP)
            if steps:
                amount = steps * self.SCROLL_STEP
                self.fs -= amount
                self.mouse.scroll(0, amount if self.SCROLL_STEP < 1 else int(amount))
        elif kind == "rec":  # raw motion rows from the guided recording
            self.recorder.write(item.get("rows"))
        elif kind == "rec_end":
            self.recorder.close()
        elif kind == "hi":  # the iPhone app introduces itself
            self.motion.start()
            self.note(f"iPhone app connected (version {str(item.get('v'))[:12]})")
        elif kind == "cfg":  # the app's settings: mode, pause, speed, flips
            self.motion.configure(item)
        elif kind == "log":  # what the app reports (volume buttons, camera, sound...)
            text = "".join(c if c.isprintable() else " " for c in str(item.get("m")))[:400]
            self.note(f"app: {text}")
            self.motion.event(f"log {text[:80]}")
        # "p" is a keep-alive ping: nothing to do

    def release_all(self):
        for button in list(self.held):
            with contextlib.suppress(Exception):
                self.mouse.release(button)
        self.held.clear()


# --------------------------------------------------------------------------- server

def build_app(bridge, key):
    def authorized(request):
        return secrets.compare_digest(request.query.get("k", "").encode(), key.encode())

    async def page(request):
        if not authorized(request):
            return web.Response(status=403, text="Wrong or missing key: open the exact link printed by phone_mouse.py")
        return web.Response(text=PAGE, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def websocket(request):
        if not authorized(request):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(max_msg_size=1 << 16)
        await ws.prepare(request)
        print(f"Phone connected ({request.remote})")
        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    bridge.handle(msg.data)
        finally:
            bridge.release_all()
            if bridge.motion.active:
                bridge.motion.stop()
                bridge.note("iPhone app disconnected")
            else:
                print("Phone disconnected")
        return ws

    seen_http = set()

    async def api(request):  # fallback for browsers that refuse the WebSocket
        if not authorized(request):
            raise web.HTTPForbidden()
        if request.remote not in seen_http:
            seen_http.add(request.remote)
            print(f"Phone connected ({request.remote}, HTTP fallback)")
        bridge.handle(await request.text())
        return web.json_response({"ok": True})

    async def watchdog(app):
        async def loop():
            while True:
                await asyncio.sleep(0.5)
                if bridge.held and time.monotonic() - bridge.last_seen > QUIET_RELEASE_S:
                    print("Phone went quiet: releasing held buttons")
                    bridge.release_all()

        task = asyncio.create_task(loop())
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        bridge.release_all()

    app = web.Application(client_max_size=1 << 16)
    app.add_routes([web.get("/", page), web.get("/ws", websocket), web.post("/api", api)])
    app.cleanup_ctx.append(watchdog)
    return app


def lan_ip():
    """This computer's address on the local network (the interface that reaches the internet)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("8.8.8.8", 80))  # no packet is actually sent
            return s.getsockname()[0]
        except OSError:
            pass
    with contextlib.suppress(OSError):
        return socket.gethostbyname(socket.gethostname())
    return "127.0.0.1"


def tailscale_ip():
    """This computer's Tailscale address (100.x.y.z), for a phone on another network. Returns (ip, None), or
    (None, why) when Tailscale isn't installed or isn't connected."""
    cli = shutil.which("tailscale")
    if not cli and sys.platform == "win32":  # the installer's folder, in case it isn't in the PATH
        for folder in filter(None, (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"),
                                    r"C:\Program Files")):
            exe = Path(folder) / "Tailscale" / "tailscale.exe"
            if exe.is_file():
                cli = str(exe)
                break
    why = "Tailscale wasn't found on this computer (get it from https://tailscale.com/download)"
    if cli:
        try:
            done = subprocess.run([cli, "ip", "-4"], capture_output=True, text=True, errors="replace", timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            why = f"the tailscale command didn't answer ({exc})"
        else:
            for word in done.stdout.split():
                with contextlib.suppress(ValueError):
                    if ipaddress.ip_address(word).version == 4:
                        return word, None
            said = (done.stderr.strip() or done.stdout.strip()).splitlines()
            why = "Tailscale is installed but not connected" + (f" ({said[-1].strip()[:120]})" if said else "")
    # No answer from the command: see which local address would be used to reach Tailscale's own range.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        with contextlib.suppress(OSError, ValueError):
            s.connect(("100.100.100.100", 80))  # Tailscale's service address; no packet is actually sent
            ip = s.getsockname()[0]
            if ipaddress.ip_address(ip) in TAILSCALE_NET:
                return ip, None
    return None, why


def ensure_certificate(ips):
    """Self-signed HTTPS certificate for these addresses, kept in ~/.phone_mouse and reused."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    cert_file, key_file = CONF_DIR / "cert.pem", CONF_DIR / "key.pem"
    now = datetime.datetime.now(datetime.timezone.utc)
    addresses = list(dict.fromkeys(ipaddress.ip_address(ip) for ip in ips))  # no duplicates, same order

    if cert_file.exists() and key_file.exists():
        try:
            cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            known = san.get_values_for_type(x509.IPAddress)
            expires = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after.replace(
                tzinfo=datetime.timezone.utc)
            if all(a in known for a in addresses) and expires - now > datetime.timedelta(days=7):
                return cert_file, key_file
            # A new one is needed (new local address, or expiring). Keep the Tailscale address the old one had,
            # which doesn't change: if Tailscale is off right now, turning it back on won't need yet another one.
            addresses += [a for a in known if a in TAILSCALE_NET and a not in addresses]
        except Exception:
            pass  # unreadable, other address or expiring: make a new one

    private_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Phone Mouse {addresses[0]}")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=397))  # within Apple's limits for TLS certificates
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(a) for a in addresses]
                                                   + [x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(private_key, hashes.SHA256())
    )
    key_file.write_bytes(private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_file, key_file


def load_key():
    """Secret part of the link, kept between runs so a bookmark keeps working."""
    key_path = CONF_DIR / "link_key.txt"
    with contextlib.suppress(OSError):
        key = key_path.read_text().strip()
        if len(key) >= 10:
            return key
    key = secrets.token_urlsafe(9)
    key_path.write_text(key)
    return key


def print_banner(url, dry_run, tailscale=False, tip=""):
    print("\n  Phone Mouse is running" + ("  (dry run: the cursor won't move)" if dry_run else ""))
    where = "with Tailscale connected (any Wi-Fi or mobile data)" if tailscale else "on the same Wi-Fi"
    print(f"  On your phone, {where}, scan this code or open:\n")
    print("  " + url + "\n")
    try:
        import qrcode
        qr = qrcode.QRCode(border=2)
        qr.add_data(url)
        qr.print_ascii(invert=True)
    except ImportError:
        print("  (pip install qrcode to show a QR code here)")
    except UnicodeEncodeError:
        pass
    print("  First visit: the phone warns about the certificate. It's this script's own, so continue")
    print("  anyway (iPhone: Show Details > visit this website. Android: Advanced > Proceed).")
    if tip:
        print("  " + tip)
    print("  Ctrl+C to stop.\n", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Use your phone as an air mouse for this computer.")
    parser.add_argument("--port", type=int, default=8443, help="port to listen on (default 8443)")
    parser.add_argument("--ip", help="address to put in the link (default: auto-detected)")
    parser.add_argument("--tailscale", action="store_true",
                        help="put this computer's Tailscale address in the link, to connect from any network")
    parser.add_argument("--dry-run", action="store_true", help="print mouse actions instead of doing them")
    args = parser.parse_args()

    ip = args.ip or lan_ip()
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        sys.exit(f"--ip needs an IP address like 192.168.1.20, not {ip!r}")
    ts_ip, ts_problem = tailscale_ip()
    if args.tailscale and not ts_ip:
        sys.exit(f"--tailscale: {ts_problem}.\n"
                 "Install or open Tailscale on this computer, connect it, then run this again"
                 " (to check: tailscale ip -4).\n"
                 "Without --tailscale, Phone Mouse still works on the same Wi-Fi.")

    CONF_DIR.mkdir(parents=True, exist_ok=True)
    cert_file, key_file = ensure_certificate([ip, ts_ip] if ts_ip else [ip])  # so both links work at once
    key = load_key()
    mouse, buttons = make_mouse(args.dry_run)

    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(cert_file, key_file)
    logging.getLogger("asyncio").setLevel(logging.CRITICAL)  # hide TLS noise while the phone shows its warning

    host, tip = ip, ""
    if args.tailscale:
        host = ts_ip
    elif ts_ip and ts_ip != ip:
        tip = "Tailscale found: use --tailscale (or phone_mouse_tailscale.bat) when away from this Wi-Fi."
    print_banner(f"https://{host}:{args.port}/?k={key}", args.dry_run, args.tailscale, tip)
    try:
        web.run_app(build_app(Bridge(mouse, buttons), key), host="0.0.0.0", port=args.port,
                    ssl_context=tls, print=None)
    except OSError as exc:
        sys.exit(f"Can't listen on port {args.port} ({exc}). Try another one, e.g. --port 8444")


# --------------------------------------------------------------------------- phone page

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="theme-color" content="#0a0f1e">
<title>Phone Mouse</title>
<style>
  :root { --bg:#0a0f1e; --panel:#131b31; --edge:#24314f; --text:#e7ecf8; --muted:#8a95b6; --accent:#4b86ff; }
  * { box-sizing:border-box; margin:0; -webkit-tap-highlight-color:transparent; -webkit-user-select:none;
      user-select:none; -webkit-touch-callout:none; }
  html, body { height:100%; background:var(--bg); color:var(--text); overflow:hidden; overscroll-behavior:none;
               font:15px/1.35 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  body { position:fixed; inset:0; display:flex; flex-direction:column; gap:10px; touch-action:none;
         padding:max(14px, env(safe-area-inset-top)) 12px max(14px, env(safe-area-inset-bottom)); }
  button { font:inherit; color:inherit; background:var(--panel); border:1px solid var(--edge); border-radius:18px;
           touch-action:none; }
  header { display:flex; align-items:center; gap:8px; font-size:13px; color:var(--muted); min-height:20px; }
  #dot { width:9px; height:9px; border-radius:50%; background:#c4493f; flex:none; }
  #dot.on { background:#3cc27e; }
  #warn { margin-left:auto; color:#f0a35e; text-align:right; }
  #pad { flex:1; min-height:0; display:grid; grid-template-columns:1fr 60px 1fr; gap:8px; }
  .btn { font-size:22px; font-weight:600; color:var(--muted); }
  .btn.on { background:var(--accent); border-color:var(--accent); color:#fff; }
  #wheel { border:1px dashed var(--edge); border-radius:18px; display:flex; align-items:center; justify-content:center;
           color:var(--muted); font-size:12px; letter-spacing:.12em; writing-mode:vertical-rl; }
  #wheel.on { border-color:var(--accent); color:var(--text); }
  #row { flex:none; display:flex; gap:8px; height:17vh; min-height:72px; }
  #row button { flex:1; font-size:16px; line-height:1.3; }
  #row small { display:block; font-size:12px; color:var(--muted); }
  #mode.table { border-color:var(--accent); }
  #pause.paused { background:#2b2112; border-color:#8a6630; }
  footer { display:flex; align-items:center; gap:8px; font-size:13px; color:var(--muted); }
  footer input { flex:1; min-width:60px; accent-color:var(--accent); }
  .chip { padding:9px 11px; border-radius:11px; font-size:13px; color:var(--muted); }
  .chip.on { border-color:var(--accent); color:var(--text); }
  #start { position:fixed; inset:0; z-index:9; background:var(--bg); display:flex; flex-direction:column;
           align-items:center; justify-content:center; gap:18px; padding:28px; text-align:center; }
  #start h1 { font-size:24px; font-weight:650; }
  #start p { color:var(--muted); max-width:310px; }
  #go { padding:16px 52px; font-size:18px; font-weight:600; background:var(--accent); border-color:var(--accent);
        color:#fff; }
  #msg { color:#ff8c7c; min-height:1.4em; }
  #rec { display:none; }
  body.table #rec { display:inline-block; }
  #recbox { position:fixed; inset:0; z-index:8; background:var(--bg); display:none; flex-direction:column;
            align-items:center; justify-content:center; gap:16px; padding:28px; text-align:center; }
  #recstep { font-size:13px; color:var(--muted); }
  #recsay { font-size:24px; font-weight:650; line-height:1.3; }
  #recbar { width:80%; height:6px; border-radius:3px; background:var(--edge); overflow:hidden; }
  #recbar div { height:100%; width:0; background:var(--accent); }
  #recstop { padding:12px 32px; }
</style>
</head>
<body>
<header><span id="dot"></span><span id="status">Not connected</span><span id="warn"></span></header>
<section id="pad">
  <button class="btn" id="left">L</button>
  <div id="wheel">SCROLL</div>
  <button class="btn" id="right">R</button>
</section>
<div id="row"><button id="mode"></button><button id="pause">Pause motion</button></div>
<footer>
  <span>Speed</span><input id="speed" type="range" min="0.3" max="3" step="0.1">
  <button class="chip" id="flipx">Flip &harr;</button><button class="chip" id="flipy">Flip &varr;</button>
  <button class="chip" id="rec">Record</button>
</footer>
<div id="recbox">
  <p id="recstep"></p>
  <p id="recsay"></p>
  <div id="recbar"><div></div></div>
  <button id="recstop">Cancel</button>
</div>
<div id="start">
  <h1>Phone Mouse</h1>
  <p>Air mouse: hold the phone like a TV remote and turn it. Table mouse: lay it flat on the table and slide it.</p>
  <button id="go">Start</button>
  <p id="msg"></p>
</div>
<script>
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const params = new URLSearchParams(location.search);
  const KEY = params.get('k') || '';
  const D = Math.PI / 180;

  // ---- settings, remembered on this phone ----
  const saved = (k, d) => { try { const v = localStorage.getItem('pm_' + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } };
  const save = (k, v) => { try { localStorage.setItem('pm_' + k, JSON.stringify(v)); } catch (e) {} };
  const S = { speed: saved('speed', 1), flipx: saved('flipx', false), flipy: saved('flipy', false), paused: false,
               pointing: saved('pointing', 'air') };    // 'air' (aim the phone) or 'table' (slide it like a mouse)

  // ---- link to the computer: WebSocket, or plain HTTPS requests if the browser refuses it ----
  let ws = null, mode = params.get('t') === 'http' ? 'http' : 'ws', wsWorked = false, wsFails = 0;
  let httpOk = true, busy = false, queue = [];

  function status(text, on) { $('status').textContent = text; $('dot').classList.toggle('on', !!on); }
  const linked = () => (ws && ws.readyState === 1) || (mode === 'http' && httpOk);

  function connect() {
    if (mode === 'http') { ping(); return; }
    let opened = false;
    status('Connecting…');
    try { ws = new WebSocket('wss://' + location.host + '/ws?k=' + encodeURIComponent(KEY)); }
    catch (e) { useHttp(); return; }
    const timer = setTimeout(() => { if (!opened && ws) ws.close(); }, 3000);
    ws.onopen = () => { opened = wsWorked = true; clearTimeout(timer); status('Connected', true); flush(); };
    ws.onclose = () => {
      clearTimeout(timer); ws = null;
      // Fall back only if this browser never managed a WebSocket (not when the computer just restarted).
      if (!opened && !wsWorked && ++wsFails >= 2) { useHttp(); return; }
      status('Reconnecting…'); setTimeout(connect, 1000);
    };
  }
  function useHttp() { mode = 'http'; ws = null; ping(); }

  function send(item) {
    if (!linked() && item.t !== 'u') return;          // drop input while offline, but never a button release
    const last = queue[queue.length - 1];
    if (last && last.t === item.t && item.t === 'm') { last.dx += item.dx; last.dy += item.dy; }
    else if (last && last.t === item.t && item.t === 's') { last.n += item.n; }
    else queue.push(item);
    flush();
  }
  function flush() {
    if (!queue.length) return;
    if (ws && ws.readyState === 1) { ws.send(JSON.stringify(queue)); queue = []; return; }
    if (mode !== 'http' || busy) return;
    const batch = queue; queue = []; busy = true;
    fetch('/api?k=' + encodeURIComponent(KEY), { method: 'POST', body: JSON.stringify(batch), cache: 'no-store',
                                                headers: { 'Content-Type': 'application/json' } })
      .then(r => { httpOk = r.ok; status(r.ok ? 'Connected (HTTP)' : 'Refused by the computer (' + r.status + ')', r.ok); })
      .catch(() => { httpOk = false; queue = batch.filter(i => i.t === 'u').concat(queue); status('Computer unreachable, retrying…'); })
      .finally(() => { busy = false; if (httpOk) flush(); });
  }
  function ping() {
    if (ws && ws.readyState === 1) ws.send('[{"t":"p"}]');
    else if (mode === 'http') { if (!queue.length) queue.push({ t: 'p' }); flush(); }
  }

  // ---- motion -> cursor ----
  // Orientation angles follow the W3C convention: device-to-world rotation R = Rz(alpha)·Rx(beta)·Ry(gamma).
  // From R we get where the top edge (+Y) and the back (-Z) of the phone point (world x east, y north, z up).
  function aims(alpha, beta, gamma) {
    const a = alpha * D, b = beta * D, g = gamma * D;
    const ca = Math.cos(a), sa = Math.sin(a), cb = Math.cos(b), sb = Math.sin(b), cg = Math.cos(g), sg = Math.sin(g);
    return {
      top:  [-sa * cb, ca * cb, sb],
      back: [-(ca * sg + sa * sb * cg), -(sa * sg - ca * sb * cg), -cb * cg]
    };
  }

  let axis = null, prev = null, freezeUntil = 0, sensorSeen = false, upZ = 1, beta = null, gamma = null;
  let recording = null;                                        // guided recording in progress (see Record)

  // Every cursor move goes through here, so a click can undo the last few pixels (see undoWobble).
  const recent = [];
  function move(dx, dy) {
    if (recording) return;                                     // the cursor stays put during a recording
    const now = performance.now();
    recent.push([now, dx, dy]);
    while (recent.length && now - recent[0][0] > 200) recent.shift();
    send({ t: 'm', dx, dy });
  }
  // Pressing a button nudges the phone a split second before the press registers. If the cursor only moved a
  // little in that moment, put it back, so the click lands where you were pointing.
  function undoWobble() {
    const now = performance.now();
    let sx = 0, sy = 0;
    for (const [t, dx, dy] of recent) if (now - t <= 150) { sx += dx; sy += dy; }
    recent.length = 0;
    if ((sx || sy) && Math.hypot(sx, sy) <= 80) send({ t: 'm', dx: -sx, dy: -sy });
  }

  function onOrientation(e) {
    if (e.alpha == null || e.beta == null || e.gamma == null) return;
    sensorSeen = true;
    upZ = Math.cos(e.beta * D) * Math.cos(e.gamma * D);       // 1 = lying flat, screen up (used by table mode)
    beta = e.beta; gamma = e.gamma;
    const now = performance.now();
    const v = aims(e.alpha, e.beta, e.gamma);
    // Aim with the top edge when the phone is held flat, with the back when it's held upright: whichever is
    // nearer horizontal. Switch only once the current one gets steep, so it doesn't flap in between.
    const steep = { top: Math.abs(v.top[2]), back: Math.abs(v.back[2]) };
    const best = steep.top <= steep.back ? 'top' : 'back';
    if (!axis || (best !== axis && steep[axis] > 0.8 && steep[best] < steep[axis] - 0.1)) { axis = best; prev = null; }
    const p = v[axis];
    const yaw = Math.atan2(p[1], p[0]) / D;
    const pitch = Math.asin(Math.max(-1, Math.min(1, p[2]))) / D;
    const last = prev;
    prev = { yaw, pitch, t: now };
    if (!last || S.paused || now < freezeUntil || S.pointing !== 'air') return;

    let dYaw = yaw - last.yaw;
    dYaw -= 360 * Math.round(dYaw / 360);                     // wrap around +-180 degrees
    const h = dYaw * Math.cos(pitch * D);                      // horizontal angle actually swept
    const vt = pitch - last.pitch;
    const dt = Math.min(Math.max(now - last.t, 4), 100) / 1000;
    const speed = Math.hypot(h, vt) / dt;                      // degrees per second
    if (speed < 1.5) return;                                   // ignore hand tremor and slow drift
    // Pixels per degree grow with speed: slow = precise, a quick flick crosses the screen.
    const k = 60 * S.speed * (0.25 + 0.75 * Math.min(speed / 120, 1));
    move((S.flipx ? h : -h) * k, (S.flipy ? vt : -vt) * k);
  }

  // ---- table mode: the phone lies flat and slides like a mouse ----
  // Unlike a mouse, a phone has no sensor that sees the table, so the slide is worked out from the accelerometer:
  // acceleration is added up into a speed while the phone slides, and the speed is set back to exactly zero as
  // soon as the phone rests. Tuned on a real recording: the phone turns a lot while it slides, so the speed is
  // turned along with it (gyroscope z); it rocks on its camera bump, and those jolts no longer cut the slide short.
  // Lifting it (to reposition, like a mouse) or tapping the screen moves nothing. Thresholds follow the noise
  // measured while the phone rests.
  const TT = { A_START: 0.25, A_RESTART: 0.9, QUIET_A: 0.15, QUIET_ROT: 0.15, QUIET_S: 0.08, QUIET_S_FAST: 0.25,
               BLOCK_S: 0.4, TAP_AZ: 1.5, TAP_S: 0.15, JOLT_S: 0.15, FLAT: 0.966, NOISE0: 0.03, DAMP_AFTER: 0.04,
               DAMP_TAU: 0.15, ONSET_TAU: 0.15 };
  const newSlide = () => ({ vx: 0, vy: 0, ox: 0, oy: 0, peak: 0, rx: 0, ry: 0, moving: false, last: null,
                            quietSince: null, settleUntil: 0, blockUntil: 0, bx: 0, by: 0,
                            noise2: TT.NOISE0 * TT.NOISE0, joltUntil: 0, jx: 0, jy: 0 });
  function slideStop(s, t) {
    const recent = Math.hypot(s.rx, s.ry);
    if (s.peak > 0.02 && recent > 0) {      // a real stroke just ended: its braking must not start a move back
      s.bx = s.rx / recent; s.by = s.ry / recent; s.blockUntil = t + TT.BLOCK_S;
    }
    s.vx = s.vy = s.rx = s.ry = s.peak = s.ox = s.oy = s.joltUntil = 0; s.moving = false;
  }
  // t in s; ax, ay, az: real acceleration in m/s2 (x right, y towards the top edge, z out of the screen);
  // upZ: 1 when flat; rot: rotation speed in rad/s; wz: turn rate around z in rad/s (counter-clockwise seen from
  // above). Returns the cursor move in pixels.
  function slideUpdate(s, t, ax, ay, az, upZ, rot, wz, speed) {
    const dt = s.last === null ? 0 : Math.min(Math.max(t - s.last, 0.004), 0.05);
    s.last = t;
    if (upZ < TT.FLAT) {                                                        // lifted or tilted
      slideStop(s, t); s.settleUntil = t + 0.15; s.quietSince = null; return [0, 0];
    }
    if (t < s.settleUntil) return [0, 0];
    if (Math.abs(az) > TT.TAP_AZ) {
      if (!s.moving) { s.settleUntil = t + TT.TAP_S; return [0, 0]; }           // a tap while resting
      if (t >= s.joltUntil) { s.jx = s.vx; s.jy = s.vy; }                       // a jolt while sliding
      s.joltUntil = t + TT.JOLT_S;
    }
    const a = Math.hypot(ax, ay);
    if (!s.moving && a < 0.3 && rot < TT.QUIET_ROT) s.noise2 += 0.004 * ((ax * ax + ay * ay) / 2 - s.noise2);
    const sigma = Math.min(Math.sqrt(s.noise2), 0.08);           // thresholds scale with it (noisier = higher)
    const aStart = Math.max(TT.A_START, 6 * sigma), aRestart = Math.max(TT.A_RESTART, 10 * sigma);
    const quietA = Math.max(TT.QUIET_A, 4 * sigma);
    if (a < quietA && rot < TT.QUIET_ROT) {
      if (s.quietSince === null) s.quietSince = t;
      const calm = t - s.quietSince;
      if (calm >= TT.DAMP_AFTER) {                               // calm: let the speed fade (limits overshoot)
        const fade = Math.exp(-dt / TT.DAMP_TAU); s.vx *= fade; s.vy *= fade;
      }
      const wait = Math.hypot(s.vx, s.vy) < 0.03 ? TT.QUIET_S : TT.QUIET_S_FAST;
      if (calm >= wait) { if (s.moving) slideStop(s, t); return [0, 0]; }        // resting: speed is exactly 0
    } else s.quietSince = null;
    if (!s.moving) {
      const fade = Math.exp(-dt / TT.ONSET_TAU);                  // remember the beginning of the push
      s.ox = s.ox * fade + ax * dt; s.oy = s.oy * fade + ay * dt;
      if (a < quietA) s.ox = s.oy = 0;
      const backwards = t < s.blockUntil && ax * s.bx + ay * s.by < 0;
      if (a < (backwards ? aRestart : aStart)) return [0, 0];
      s.moving = true;
      if (s.ox * ax + s.oy * ay > 0) { s.vx = s.ox - ax * dt; s.vy = s.oy - ay * dt; }  // it started a bit earlier
    }
    // Speed in the phone's frame: add the push, and turn the speed the other way when the phone turns.
    const c = Math.cos(wz * dt), sn = Math.sin(wz * dt);
    const qx = c * s.vx + sn * s.vy, qy = -sn * s.vx + c * s.vy;
    s.vx = qx + ax * dt; s.vy = qy + ay * dt;
    let stopped;
    if (t < s.joltUntil) {              // shaken: its ups and downs cancel out, so just keep adding them up
      const jx = c * s.jx + sn * s.jy; s.jy = -sn * s.jx + c * s.jy; s.jx = jx; stopped = false;
    } else if (s.joltUntil > 0) {       // shaking over: going against the speed it had before = stopped meanwhile
      stopped = s.vx * s.jx + s.vy * s.jy < 0; s.joltUntil = 0;
    } else stopped = s.vx * qx + s.vy * qy < 0;  // the speed went through zero: braking overshot, stroke over
    if (stopped) { slideStop(s, t); return [0, 0]; }
    const mix = Math.min(dt / 0.1, 1);
    const rx = c * s.rx + sn * s.ry; s.ry = -sn * s.rx + c * s.ry; s.rx = rx;
    s.rx += mix * (s.vx - s.rx); s.ry += mix * (s.vy - s.ry);
    s.peak = Math.max(s.peak, Math.hypot(s.vx, s.vy));
    const mmS = Math.hypot(s.vx, s.vy) * 1000;
    const k = 10 * speed * (0.6 + 0.8 * Math.min(mmS / 300, 1));                 // pixels per mm, faster = farther
    return [s.vx * dt * 1000 * k, -s.vy * dt * 1000 * k];
  }

  let slide = newSlide(), gravitySign = 0, gravityEst = null;
  function onMotion(e) {
    const aig = e.accelerationIncludingGravity;
    if (recording) {
      const acc = e.acceleration || {}, g = aig || {}, rr = e.rotationRate || {};
      recording.rows.push([Math.round(performance.now() - recording.start), recording.label, acc.x, acc.y, acc.z,
                           g.x, g.y, g.z, rr.alpha, rr.beta, rr.gamma, beta, gamma]);
    }
    if (S.pointing !== 'table') return;
    if (aig && aig.z != null) {
      // Browsers disagree on the sign of these readings (iPhones report them inverted). Lying flat, screen up,
      // gravity has to read +9.8 on z: that tells which way round this browser reports them.
      if (upZ > TT.FLAT && Math.abs(aig.z) > 8) gravitySign = Math.sign(aig.z);
      const g = [aig.x, aig.y, aig.z];
      gravityEst = gravityEst ? gravityEst.map((v, i) => v + 0.03 * (g[i] - v)) : g;
    }
    if (!gravitySign) return;
    let ax, ay, az;
    const acc = e.acceleration;
    if (acc && acc.x != null) { ax = acc.x; ay = acc.y; az = acc.z; }
    else if (aig && gravityEst) { ax = aig.x - gravityEst[0]; ay = aig.y - gravityEst[1]; az = aig.z - gravityEst[2]; }
    else return;
    const rr = e.rotationRate;
    const rot = rr ? Math.hypot(rr.alpha || 0, rr.beta || 0, rr.gamma || 0) * D : 0;
    // Turning on the table. iPhones (the ones reporting inverted readings) give the rotation rates around x, y, z
    // as alpha, beta, gamma, so the turn is gamma; the standard order is z, x, y, so elsewhere it's alpha.
    const wz = rr ? ((gravitySign < 0 ? rr.gamma : rr.alpha) || 0) * D : 0;
    const [dx, dy] = slideUpdate(slide, performance.now() / 1000, gravitySign * ax, gravitySign * ay,
                                 gravitySign * az, upZ, rot, wz, S.speed);
    if ((!dx && !dy) || S.paused || performance.now() < freezeUntil) return;
    move(S.flipx ? -dx : dx, S.flipy ? -dy : dy);
  }

  // ---- left / right buttons (hold = drag) ----
  const held = {};
  function mouseButton(el, b) {
    el.addEventListener('pointerdown', e => {
      e.preventDefault();
      try { el.setPointerCapture(e.pointerId); } catch (_) {}
      if (held[b]) return;
      held[b] = true; el.classList.add('on');
      undoWobble();
      freezeUntil = performance.now() + 150;                   // pressing wobbles the phone: don't let that move the cursor
      send({ t: 'd', b });
      if (navigator.vibrate) navigator.vibrate(8);
    });
    const up = () => {
      if (!held[b]) return;
      held[b] = false; el.classList.remove('on');
      freezeUntil = performance.now() + 80;
      send({ t: 'u', b });
    };
    ['pointerup', 'pointercancel', 'lostpointercapture'].forEach(n => el.addEventListener(n, up));
  }
  mouseButton($('left'), 'l');
  mouseButton($('right'), 'r');
  function releaseAll() {
    for (const b of Object.keys(held)) if (held[b]) { held[b] = false; send({ t: 'u', b }); }
    document.querySelectorAll('.btn.on').forEach(x => x.classList.remove('on'));
  }

  // ---- scroll strip: drag like on a touchscreen ----
  const wheel = $('wheel');
  let lastY = null;
  wheel.addEventListener('pointerdown', e => {
    e.preventDefault();
    try { wheel.setPointerCapture(e.pointerId); } catch (_) {}
    lastY = e.clientY; wheel.classList.add('on'); freezeUntil = Infinity;
  });
  wheel.addEventListener('pointermove', e => {
    if (lastY === null) return;
    const d = e.clientY - lastY; lastY = e.clientY;
    if (d) send({ t: 's', n: d / 22 });                        // finger down = content follows it (scroll up)
  });
  const stopWheel = () => {
    if (lastY === null) return;
    lastY = null; wheel.classList.remove('on'); freezeUntil = performance.now() + 120;
  };
  ['pointerup', 'pointercancel', 'lostpointercapture'].forEach(n => wheel.addEventListener(n, stopWheel));

  // ---- pause, speed, flips ----
  const pause = $('pause');
  pause.addEventListener('click', () => {
    S.paused = !S.paused; prev = null;
    pause.textContent = S.paused ? 'Resume motion' : 'Pause motion';
    pause.classList.toggle('paused', S.paused);
  });
  const modeButton = $('mode');
  function showMode() {
    const table = S.pointing === 'table';
    document.body.classList.toggle('table', table);
    modeButton.innerHTML = table ? 'Table mouse<small>slide it flat on the table</small>'
                                 : 'Air mouse<small>aim it at the screen</small>';
    modeButton.classList.toggle('table', table);
  }
  modeButton.addEventListener('click', () => {
    S.pointing = S.pointing === 'air' ? 'table' : 'air';
    save('pointing', S.pointing);
    prev = null; slide = newSlide();
    showMode();
  });
  showMode();
  const speed = $('speed');
  speed.value = S.speed;
  speed.addEventListener('input', () => { S.speed = +speed.value; save('speed', S.speed); });
  for (const key of ['flipx', 'flipy']) {
    const el = $(key);
    el.classList.toggle('on', S[key]);
    el.addEventListener('click', () => { S[key] = !S[key]; save(key, S[key]); el.classList.toggle('on', S[key]); });
  }

  // ---- guided recording: raw motion data saved on the computer, to tune the table mode on real data ----
  const STEPS = [
    ['rest', 'Lay the phone flat on the table and let go', 4],
    ['right', 'Slide it RIGHT about 10 cm, then stop', 3],
    ['left', 'Slide it LEFT about 10 cm, then stop', 3],
    ['forward', 'Slide it FORWARD (away from you) about 10 cm', 3],
    ['back', 'Slide it BACK (towards you) about 10 cm', 3],
    ['diagonal', 'Slide it diagonally: forward and to the right', 3],
    ['slow', 'Slide it SLOWLY to the right: 10 cm in 2 seconds', 4],
    ['zigzag', 'Quick small moves: right, left, right, left', 4],
    ['turn', 'Slide it to the right while turning it a little', 3],
    ['lift', 'Lift it, move it in the air, put it back down', 4],
    ['taps', 'Tap the screen a few times', 3],
    ['rest2', "Let go and don't touch it", 3],
  ];
  const TOTAL = STEPS.reduce((sum, st) => sum + st[2], 0);
  function stopRecording(done) {
    if (!recording) return;
    clearInterval(recording.timer);
    if (recording.rows.length) send({ t: 'rec', rows: recording.rows });
    send({ t: 'rec_end' });
    recording = null; slide = newSlide();
    if (done) {
      $('recstep').textContent = 'Done';
      $('recsay').textContent = 'Saved on the computer, in the "recordings" folder next to phone_mouse.py';
      $('recstop').textContent = 'Close';
    } else $('recbox').style.display = 'none';
  }
  $('rec').addEventListener('click', () => {
    if (!started) return;
    $('recbox').style.display = 'flex'; $('recstop').textContent = 'Cancel';
    recording = { start: performance.now(), label: STEPS[0][0], rows: [], timer: 0, sent: 0 };
    const tick = () => {
      const elapsed = (performance.now() - recording.start) / 1000;
      if (elapsed >= TOTAL) { stopRecording(true); return; }
      let t = elapsed, i = 0;
      while (t >= STEPS[i][2]) { t -= STEPS[i][2]; i++; }
      recording.label = STEPS[i][0];
      $('recstep').textContent = 'Step ' + (i + 1) + ' of ' + STEPS.length + ' · ' + Math.ceil(STEPS[i][2] - t) + ' s';
      $('recsay').textContent = STEPS[i][1];
      $('recbar').firstElementChild.style.width = (100 * elapsed / TOTAL) + '%';
      if (performance.now() - recording.sent > 300 && recording.rows.length) {      // stream it in small batches
        send({ t: 'rec', rows: recording.rows }); recording.rows = []; recording.sent = performance.now();
      }
    };
    tick();
    recording.timer = setInterval(tick, 100);
  });
  $('recstop').addEventListener('click', () => {
    if (recording) stopRecording(false); else $('recbox').style.display = 'none';
  });

  // ---- start: needs a tap (the iPhone asks for motion access) and keeps the screen awake ----
  let started = false;
  async function keepAwake() {
    try { if (navigator.wakeLock && document.visibilityState === 'visible') await navigator.wakeLock.request('screen'); } catch (e) {}
  }
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') { if (started) keepAwake(); }
    else releaseAll();
  });

  $('go').addEventListener('click', async () => {
    const msg = $('msg');
    msg.textContent = '';
    if (!window.isSecureContext) { msg.textContent = 'Open this page with the https:// link printed on the computer.'; return; }
    try {
      // iPhone: ask for motion access (both calls must happen right inside the tap).
      const asks = [window.DeviceOrientationEvent, window.DeviceMotionEvent]
        .filter(C => C && typeof C.requestPermission === 'function').map(C => C.requestPermission());
      if ((await Promise.all(asks)).some(r => r !== 'granted')) throw 0;
    } catch (e) {
      msg.textContent = 'Motion access was refused. Reload and tap Allow (on iPhone, close and reopen Safari first).';
      return;
    }
    started = true;
    $('start').style.display = 'none';
    window.addEventListener('deviceorientation', onOrientation);
    window.addEventListener('devicemotion', onMotion);
    keepAwake();
    connect();
    setInterval(ping, 1000);
    setTimeout(() => { if (!sensorSeen) $('warn').textContent = 'No motion sensor data'; }, 2000);
  });
})();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
