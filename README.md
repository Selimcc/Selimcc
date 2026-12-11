# Phone Mouse

Use your phone as an air mouse: aim it to move your computer's cursor, click with its buttons.

- `phone_mouse.py` runs on the computer (Windows, macOS, Linux/X11) and moves the real cursor.
- Any phone can open the web page it serves (on-screen buttons, nothing to install).
- The iPhone app in `ios/` adds the hardware buttons: **Vol+ = left click, Vol− = right click** (to drag, hold L on
  the screen).

## 1. Computer

```
pip install aiohttp pynput cryptography qrcode
python phone_mouse.py
```

On Windows you can simply double-click `phone_mouse.bat`: it installs what's missing and starts the server.

Phone and computer must be on the same Wi-Fi. School or office Wi-Fi often blocks devices from talking to each
other: use your home Wi-Fi or your phone's hotspot. Windows asks to let Python through the firewall: allow it.

## 2. iPhone app (volume buttons)

### Build it on GitHub (no Mac needed)

1. Push this folder to a GitHub repository.
2. The **iPhone app** workflow runs by itself on every push (Actions tab, about 2 minutes). It puts the result on
   the `phone-mouse-ipa` branch: download `PhoneMouse.ipa` from there (it is also attached to each run as the
   **PhoneMouse-ipa** artifact).

### Install it with Sideloadly (Windows)

1. If iTunes or iCloud came from the Microsoft Store, uninstall them first.
2. iTunes: https://www.apple.com/itunes/download/win64 (file `iTunes64Setup.exe`)
3. iCloud: https://updates.cdn-apple.com/2020/windows/001-39935-20200911-1A70AA56-F448-11EA-8CC0-99D41950005E/iCloudSetup.exe (file `iCloudSetup.exe`)
4. Sideloadly: https://sideloadly.io/SideloadlySetup64.exe (file `SideloadlySetup64.exe`)
5. Plug the iPhone in with a cable, unlock it and tap **Trust**. In Sideloadly, drop `PhoneMouse.ipa` in,
   enter your Apple ID and click **Start**.
6. On the iPhone: Settings > Privacy & Security > **Developer Mode** > On (the phone restarts), then
   Settings > General > **VPN & Device Management** > your Apple ID > **Trust**.

With a free Apple ID the app stops opening after 7 days: install it again, or turn on Sideloadly's auto-refresh.

### Use it

Start `phone_mouse.py`, open the app and scan the QR code. Hold the phone like a TV remote (or upright like a
camera) and turn it to move the cursor.

- Vol+ = left click, Vol− = right click. The line under the status shows how many presses the app received and
  by which route (camera or volume): if both stay at 0, iOS isn't passing the buttons to the app.
- On screen: L / R buttons, a scroll strip, Air/Table mode, Pause motion, Speed, Flip (if an axis feels reversed),
  Pair (scan again)
- Table mode: lay the phone flat and slide it like a mouse (forward = up, back = down, sideways, diagonals); lift it
  to reposition. With no sensor that sees the table, the slide is estimated from the accelerometer and the
  gyroscope: clear moves work best, very slow creeping is less precise. Turning the phone while it slides is
  handled. A case with a flat back helps: without one, the phone rocks on its camera bump.
- iOS gives apps no direct access to the volume buttons. The app tries two routes at once: Apple's camera-button
  API (it needs the camera running, hence the small preview at the top) and watching the system volume (the app
  plays silence so that the buttons set its volume, then puts the volume back). The power button can't be used by
  any app.

### How the app and the computer share the work

The app only streams the phone's sensors (100 samples a second) and the clicks; `phone_mouse.py` works out the
cursor moves (air mode with hand-shake smoothing, table mode) and steadies the clicks. So the pointing can be tuned
by changing `phone_mouse.py`, without reinstalling the app. Next to the script it keeps:

- `phone_mouse.log`: connections and what the app reports (camera, sound, volume buttons seen);
- `recordings/session-*.csv`: the raw sensors and what the cursor did, one file per connection (the 8 newest are
  kept, 15 minutes at most each).

### Tuning the table mode on real data

In the web page (Safari), switch to Table mode and tap **Record**: a 40-second guided sequence (slide right, left,
forward, back, diagonal, slowly, zig-zag, lift, taps...) records the phone's raw motion. The computer saves it as a
CSV in a `recordings` folder next to `phone_mouse.py`.
