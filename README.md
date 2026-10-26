# Remote Desktop

Control your Windows PC, with all of its monitors, from a phone or tablet. It works like a lightweight Splashtop or TeamViewer.

- **Host agent** (`host/`) runs on the PC. It captures each monitor, streams it to the client, and injects mouse and keyboard input.
- **Client** (`client/`) is a web app served by the host. Open it in Safari or Chrome on iOS/Android and add it to your home screen.

## Quick start (Windows)

1. Install Python 3.10 or newer from python.org and tick "Add python.exe to PATH".
2. Double-click `host\start.bat`. The first run installs dependencies.
3. The window prints an address such as `https://192.168.1.20:8443` and a 6-digit **pairing PIN**.
   Allow access when Windows Firewall asks (Private networks).
4. On your phone or tablet, on the same Wi-Fi, open that address. Accept the certificate warning (the host uses its own
   self-signed certificate), enter the PIN, and you're in.
5. Optional: use **Share → Add to Home Screen** (iOS) or **Install app** (Android) to get a full-screen app.

Prefer a single file? Run `host\build_exe.bat` to produce `host\dist\RemoteDesktopHost.exe`, or download the
`RemoteDesktopHost-windows` artifact from the latest run of the **Windows host** GitHub Action.

Options: `--port 8443`, `--pin 123456` (fixed PIN, also via the `RD_PIN` environment variable), `--cert/--key` (your own
certificate), `--no-tls` (plain HTTP).

## Using it

| | Touch mode | Trackpad mode |
|---|---|---|
| Click | Tap where you want to click | Tap anywhere |
| Right-click | Long-press, or two-finger tap | Two-finger tap |
| Double-click | Double-tap | Double-tap |
| Drag | Touch and drag | Tap, then touch again and drag |
| Scroll | Two-finger swipe | Two-finger swipe |
| Zoom / pan | Pinch | Pinch (the view follows the pointer) |

- **Monitor bar** (`1`, `2`, … `All`): view one monitor at a time or the whole desktop. In Settings, turn on
  "Switch monitor when the cursor moves to it" to follow the pointer across screens.
- **⌨** opens the phone keyboard. **⌘** shows special keys: Esc, Tab, arrows, F1–F12, Ctrl/Alt/Shift/Win (tap once
  for the next key, double-tap to lock), Copy/Paste, Alt+Tab, Task Manager and more.
- **⋯** Settings: image quality, frame rate, resolution, trackpad speed, full screen, disconnect.
- A mouse and keyboard connected to the tablet also work.

## Security

- Every session needs the pairing PIN. After 5 wrong PINs, logins are locked for 60 seconds.
- Traffic is encrypted with TLS by default.
- The MVP is meant for your home network. Don't port-forward it to the internet; remote access over the internet is
  the next milestone (see below).

## Known limitations (MVP)

- Windows won't let a normal app see or control UAC prompts, the lock screen, or windows of apps running as
  administrator. Run the host as administrator to control elevated apps. UAC prompts and Ctrl+Alt+Del would need a
  Windows service, which is planned.
- Streaming uses JPEG frames, which is fine on Wi-Fi but uses more bandwidth than video. H.264 over WebRTC is planned.
- No audio and no clipboard sync yet.

## Roadmap

1. WebRTC video (H.264, hardware encoding) for lower latency and bandwidth.
2. Internet access: a small signaling server with STUN/TURN, so you can connect from anywhere without port forwarding.
3. Windows service for UAC/lock-screen control and start-on-boot.
4. Clipboard sync, audio, file transfer.

## Development

```
pip install -r host/requirements.txt
python host/server.py --no-tls
python tests/smoke.py        # starts the host, logs in, checks a frame arrives
```
