#!/usr/bin/env python3
"""
Phone Mouse: use your phone (iPhone or Android) as an air mouse for this computer.

How it works
  This script serves a web page over your Wi-Fi. The phone opens it (nothing to
  install), the page reads the phone's motion sensors (gyroscope) and sends the
  movement back here, and this script moves the real cursor. Clicks and scroll
  are big buttons on the phone's screen.

Setup (once)   pip install aiohttp pynput cryptography qrcode
Run            python phone_mouse.py
Then scan the QR code with a phone on the same Wi-Fi network.

Options
  --port 8443        port to listen on
  --ip 192.168.1.20  address to put in the link, if the detected one is wrong
  --dry-run          print the mouse actions instead of performing them

Phones only give motion sensors to HTTPS pages, so the script makes its own
self-signed certificate: the phone warns about it on the first visit, which is
expected. A secret key in the link stops other people on the network from
taking over your mouse.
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
import secrets
import socket
import ssl
import sys
import time
from pathlib import Path

try:
    from aiohttp import web
except ImportError:
    sys.exit("Missing packages. Run:  pip install aiohttp pynput cryptography qrcode")

CONF_DIR = Path.home() / ".phone_mouse"
QUIET_RELEASE_S = 2.5  # release held buttons if the phone goes silent this long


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


class Bridge:
    """Turns the phone's messages into mouse actions."""

    # Windows accepts fractions of a wheel notch (smoother scrolling); macOS/Linux don't.
    SCROLL_STEP = 0.25 if sys.platform == "win32" else 1.0

    def __init__(self, mouse, buttons):
        self.mouse, self.buttons = mouse, buttons
        self.fx = self.fy = self.fs = 0.0  # sub-pixel / sub-notch remainders
        self.held = set()
        self.last_seen = time.monotonic()
        self.recorder = Recorder(Path(__file__).resolve().parent / "recordings")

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
        if kind == "m":  # move, in pixels (fractions are carried over)
            self.fx += num(item.get("dx"))
            self.fy += num(item.get("dy"))
            ix, iy = int(self.fx), int(self.fy)
            if ix or iy:
                self.fx -= ix
                self.fy -= iy
                self.mouse.move(ix, iy)
        elif kind in ("d", "u"):  # button down / up
            button = self.buttons.get(item.get("b"))
            if button is None:
                return
            if kind == "d":
                self.mouse.press(button)
                self.held.add(button)
            else:
                self.mouse.release(button)
                self.held.discard(button)
        elif kind == "s":  # scroll, in wheel notches (+ = up)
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


def ensure_certificate(ip):
    """Self-signed HTTPS certificate for this address, kept in ~/.phone_mouse and reused."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    cert_file, key_file = CONF_DIR / "cert.pem", CONF_DIR / "key.pem"
    now = datetime.datetime.now(datetime.timezone.utc)
    address = ipaddress.ip_address(ip)

    if cert_file.exists() and key_file.exists():
        try:
            cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            expires = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after.replace(
                tzinfo=datetime.timezone.utc)
            if address in san.get_values_for_type(x509.IPAddress) and expires - now > datetime.timedelta(days=7):
                return cert_file, key_file
        except Exception:
            pass  # unreadable, other address or expiring: make a new one

    private_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Phone Mouse {ip}")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=397))  # within Apple's limits for TLS certificates
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(address), x509.DNSName("localhost")]),
                       critical=False)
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


def print_banner(url, dry_run):
    print("\n  Phone Mouse is running" + ("  (dry run: the cursor won't move)" if dry_run else ""))
    print("  On your phone, on the same Wi-Fi, scan this code or open:\n")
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
    print("  Ctrl+C to stop.\n", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Use your phone as an air mouse for this computer.")
    parser.add_argument("--port", type=int, default=8443, help="port to listen on (default 8443)")
    parser.add_argument("--ip", help="address to put in the link (default: auto-detected)")
    parser.add_argument("--dry-run", action="store_true", help="print mouse actions instead of doing them")
    args = parser.parse_args()

    ip = args.ip or lan_ip()
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        sys.exit(f"--ip needs an IP address like 192.168.1.20, not {ip!r}")

    CONF_DIR.mkdir(parents=True, exist_ok=True)
    cert_file, key_file = ensure_certificate(ip)
    key = load_key()
    mouse, buttons = make_mouse(args.dry_run)

    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(cert_file, key_file)
    logging.getLogger("asyncio").setLevel(logging.CRITICAL)  # hide TLS noise while the phone shows its warning

    print_banner(f"https://{ip}:{args.port}/?k={key}", args.dry_run)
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
