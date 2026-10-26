# Remote Desktop

Control your Windows PC, with all of its monitors, from a phone or tablet. It works like a lightweight Splashtop or TeamViewer.

- **Host agent** (`host/`) runs on the PC. It captures each monitor, streams it to the client, and injects mouse and keyboard input.
- **Client** (`client/`) is a web app served by the host. Open it in Safari or Chrome on iOS/Android and add it to your home screen.

## Quick start (Windows)

1. Download **RemoteDesktopHost.exe** from the [latest release](../../releases/latest) and double-click it.
   Windows SmartScreen may warn because the app isn't signed: click **More info → Run anyway**.
   Allow it when Windows Firewall asks.
2. A window opens with a QR code, the address, and your **PIN** (you can change it with **Change PIN**; it stays the
   same across restarts). Tick **Start with Windows** so it's always available.
3. Scan the QR code with your phone camera (or type the address), enter the PIN, and you're in.
4. Add it to your home screen: **Share → Add to Home Screen** (iPhone/iPad) or **⋮ → Add to Home screen** (Android).

### Connecting when you're away from home (Tailscale)

1. Install [Tailscale](https://tailscale.com/download) on the PC and on your phone, and sign in to both with the same
   account. Leave it switched on.
2. Restart Remote Desktop on the PC. The window now has an **Away from home (Tailscale)** QR code. Scan that one on
   your phone and add it to your home screen. It works both at home and away.
3. Optional, removes the certificate warning: in the [Tailscale admin console](https://login.tailscale.com/admin/dns)
   turn on **MagicDNS** and **HTTPS Certificates**, then restart Remote Desktop. The address becomes
   `https://your-pc.your-tailnet.ts.net:8443` with a trusted certificate.

### Running from source

```
pip install -r host/requirements.txt
python host/server.py            # window with QR code
python host/server.py --headless # console only
```

Options: `--port 8443`, `--pin 123456`, `--minimized`, `--cert/--key` (your own certificate), `--no-tls` (plain HTTP),
`--no-persist` (don't read or save settings).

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

- Every connection asks for the PIN, unless you tick **Remember this device** on that phone.
  **Forget remembered devices** in the PC window revokes them all. After 5 wrong PINs, logins pause for 60 seconds.
- Traffic is always encrypted (TLS, and also Tailscale's WireGuard encryption when away from home).
- Never port-forward the app on your router. Use Tailscale for access from outside: only your own signed-in devices
  can reach the PC.

## Known limitations (MVP)

- Windows won't let a normal app see or control UAC prompts, the lock screen, or windows of apps running as
  administrator. Run the host as administrator to control elevated apps. UAC prompts and Ctrl+Alt+Del would need a
  Windows service, which is planned.
- Streaming uses JPEG frames, which is fine on Wi-Fi but uses more bandwidth than video. H.264 over WebRTC is planned.
- No audio and no clipboard sync yet.

## Roadmap

1. WebRTC video (H.264, hardware encoding) for lower latency and bandwidth on mobile data.
2. Windows service for UAC/lock-screen control.
3. Clipboard sync, audio, file transfer.

## Development

```
pip install -r host/requirements.txt
python tests/smoke.py        # starts the host, logs in, checks a frame arrives
```

Every merge to `main` builds the .exe on GitHub Actions and publishes it as the latest release.
