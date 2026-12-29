# USB-C transport prototype

## What the cable can and cannot do

The current Safari client cannot receive the display over USB directly. iPadOS does not expose a generic USB network interface to a Safari page. USB-C is only the physical link; an application-level channel is still required.

A technically viable path for a native iPad client is Apple's USB multiplexing service (`usbmux`):

1. The native iPad app opens a TCP listener on a fixed device port with `Network.framework` (`NWListener`). When the connection reaches `.ready`, iPad sends framed type 0 with UTF-8 payload `ready`. Swift Playgrounds supports the `.incomingNetworkConnections()` app capability; the app also needs `.localNetwork(...)` for its Wi-Fi mode.
2. Windows runs `iproxy.exe`, which forwards a local TCP port through Apple's `usbmux` service to the iPad app's listener port.
3. The Windows host connects to the local forwarded port and sends frames and input messages over a framed, bidirectional TCP protocol. For reliable reconnect, the protocol needs a version preface, frame lengths, and heartbeats.

This means USB mode requires the native Swift client. It cannot be added to the existing Safari-only path just by changing the cable or URL. It also requires Apple's Windows mobile-device support plus a trusted USB pairing. The open-source `libusbmuxd` project documents both the Windows dependency on Apple's Mobile Device Support and `iproxy`'s local-port-to-device-port forwarding behavior.

## Windows machine inspection (2026-11-05)

- `AppleMobileDeviceService` is not installed (`sc.exe query` reports no service).
- `C:\Program Files\Common Files\Apple\Mobile Device Support` is absent.
- No `iproxy.exe`, Node.js/npm, or Apple device-management executable is on `PATH`.
- PnP inventory has old Apple device entries (`USB\VID_05AC...`) with status `Unknown`; `pnputil /enum-devices /connected` shows no connected Apple device. That is not evidence that an iPad is currently plugged in.

So the USB forwarder cannot be started or hardware-verified on this PC yet. No drivers or third-party programs were installed for this inspection.

## Minimal forwarding launcher

`start-usb-forward.ps1` is a thin manual launcher for `iproxy`. The integrated `USBBridge` can start `iproxy` itself when given its executable path. Once Apple Mobile Device Support and a trusted iPad are available, obtain a Windows build of `iproxy` from the upstream `libusbmuxd` project, then run:

```powershell
 powershell -ExecutionPolicy Bypass -File .\ipad-native\start-usb-forward.ps1 `
   -IproxyPath 'C:\path\to\iproxy.exe' -DevicePort 8766
```

The Swift client now has a USB-C mode button. It starts `USBTransportListener` on device port 8766 and waits for the host. A TCP connection to `127.0.0.1:8766` only proves that iproxy accepted a local socket. The host must wait for the iPad's framed `ready` message before sending video. `USBBridge.connected` means the app handshake completed; `transport_connected` reports the local socket only. The receive socket is idle-safe and does not use a one-second timeout. `-Udid` is optional when there is only one connected device.

## Host integration API

The standalone module is `host/usb_bridge.py`. The intended `host/server.py` integration is:

```python
from usb_bridge import USBBridge

usb_bridge = USBBridge(
    iproxy_path=ROOT / "iproxy.exe",
    on_touch=handle_usb_touch,
    on_state=lambda message: print(message, flush=True),
    udid=None,  # optional, when more than one iPad is paired
)
usb_bridge.start()
```

After each screen JPEG is encoded, call `usb_bridge.send_frame(jpeg)`. It queues and sends frames only after the device handshake and clears any pending frame on disconnect. `handle_usb_touch(message)` receives dictionaries shaped like `{"type":"down|move|up|cancel","id":1,"x":0.5,"y":0.5}`; the host must map normalized coordinates to the selected virtual monitor and call its existing Windows touch-injection routine. Call `usb_bridge.close()` at host shutdown. The bridge starts `iproxy.exe` itself by default; set `launch_iproxy=False` if `start-usb-forward.ps1` is already running.

On iPad, `MonitorLinkModel.startUSB()` starts the listener. Type-1 messages decode as JPEG images for the existing touch-capable viewer; touch events from its multi-touch UIKit surface are serialized as JSON and sent as type 2. About once per second the iPad sends type 3 JSON (`{"fps":...,"decodeMs":...}`), where FPS counts accepted/display-updated frames and `decodeMs` measures `UIImage.preparingForDisplay()` time. The host `on_stats` callback receives that dictionary.

## Required next implementation work

- Route the host's actual screen-capture loop and Windows touch-injection callback through `USBBridge` in `host/server.py`.
- Bundle or install `iproxy.exe` and its runtime dependencies; Apple Mobile Device Support must be installed on Windows.
- Add an `iproxy` lifecycle manager to the Windows host (start, detect disconnect, restart, stop cleanly).
- Test with the actual iPad attached, tap **Trust This Computer**, and run the Swift Playgrounds app in foreground. USB forwarding cannot be verified from this Windows workspace without the required Apple service/device and the native app running on the iPad.

## Primary references

- Apple `NWListener` API: https://developer.apple.com/documentation/network/nwlistener
- Apple Swift Playgrounds app capabilities (including Local Network): https://developer.apple.com/documentation/swift-playgrounds/project-capabilities
- `libusbmuxd` upstream README and `iproxy` usage: https://github.com/libimobiledevice/libusbmuxd
- `iproxy` upstream implementation/options: https://github.com/libimobiledevice/libusbmuxd/blob/master/tools/iproxy.c
