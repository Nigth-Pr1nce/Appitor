"""Automated smoke tests for the MonitorLink host server and modules."""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
import unittest
from pathlib import Path

import numpy as np
from aiohttp.test_utils import AioHTTPTestCase

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))

import native_video  # noqa: E402
import server  # noqa: E402
import usb_bridge  # noqa: E402


class HostServerTestCase(AioHTTPTestCase):
    async def get_application(self):
        return server.create_app()

    async def test_static_routes_return_200(self):
        for path in ("/", "/app.js", "/style.css", "/download/MonitorLink-iPad.swiftpm.zip"):
            async with self.client.get(path) as resp:
                self.assertEqual(resp.status, 200, f"GET {path} returned {resp.status}")

    async def test_control_state_requires_header(self):
        async with self.client.get("/api/control/state") as resp:
            self.assertEqual(resp.status, 403)
        async with self.client.get(
            "/api/control/state",
            headers={"X-MonitorLink-Control": "local-panel"},
        ) as resp:
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            for key in ("url", "pairCode", "displays", "nativeStreams", "usbTransport"):
                self.assertIn(key, data)

    async def test_control_window_rejects_non_dict_json(self):
        async with self.client.post(
            "/api/control/window",
            headers={"X-MonitorLink-Control": "local-panel"},
            json=[],
        ) as resp:
            self.assertEqual(resp.status, 400)

    async def test_auth_rejections(self):
        async with self.client.post("/api/pair", json={"code": "000000"}) as resp:
            self.assertEqual(resp.status, 401)
        async with self.client.get("/api/session/invalid-token") as resp:
            self.assertEqual(resp.status, 401)
        async with self.client.post(
            "/api/webrtc/offer",
            json={"token": "bad", "display": 1, "sdp": "v=0", "type": "offer"},
        ) as resp:
            self.assertEqual(resp.status, 401)


class HostLogicTestCase(unittest.TestCase):
    def test_choose_ipad_air_mode(self):
        self.assertEqual(
            server.choose_ipad_air_mode({"width": 1180, "height": 820, "pixelRatio": 2}),
            (2360, 1640),
        )
        self.assertEqual(
            server.choose_ipad_air_mode({"width": 1366, "height": 1024, "pixelRatio": 2}),
            (2732, 2048),
        )
        self.assertIsNone(server.choose_ipad_air_mode(None))
        self.assertIsNone(server.choose_ipad_air_mode({"width": -10, "height": 800, "pixelRatio": 2}))
        self.assertIsNone(server.choose_ipad_air_mode({"width": float("nan"), "height": 800, "pixelRatio": 2}))

    def test_adapt_profile_idle_does_not_degrade(self):
        profile = server._default_stream_profile(True)
        initial_bitrate = profile["videoBitrate"]
        initial_quality = profile["quality"]
        initial_fps = profile["frameRate"]
        for t in range(1, 6):
            server.adapt_profile(profile, fps=1.0, decode_ms=2.0, now=float(t), packet_loss=0.0)
        self.assertGreaterEqual(profile["videoBitrate"], initial_bitrate)
        self.assertGreaterEqual(profile["quality"], initial_quality)
        self.assertGreaterEqual(profile["frameRate"], initial_fps)

    def test_adapt_profile_degrades_on_overload(self):
        profile = server._default_stream_profile(True)
        initial_bitrate = profile["videoBitrate"]
        initial_quality = profile["quality"]
        server.adapt_profile(profile, fps=30.0, decode_ms=60.0, now=1.0, packet_loss=0.0)
        self.assertLess(profile["videoBitrate"], initial_bitrate)
        self.assertLess(profile["quality"], initial_quality)

    def test_usb_bridge_h264_handshake_and_framing(self):
        received: list[tuple[int, bytes]] = []
        done = threading.Event()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        def accept_loop():
            srv.settimeout(3.0)
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(3.0)
                ready = json.dumps({"video": "h264"}).encode("utf-8")
                conn.sendall(bytes([usb_bridge.TYPE_READY]) + len(ready).to_bytes(4, "big") + ready)
                header = b""
                while len(header) < 5:
                    chunk = conn.recv(5 - len(header))
                    if not chunk:
                        return
                    header += chunk
                msg_type = header[0]
                length = int.from_bytes(header[1:5], "big")
                payload = b""
                while len(payload) < length:
                    chunk = conn.recv(length - len(payload))
                    if not chunk:
                        return
                    payload += chunk
                received.append((msg_type, payload))
                done.set()

        listener_thread = threading.Thread(target=accept_loop, daemon=True)
        listener_thread.start()

        bridge = usb_bridge.USBBridge(
            iproxy_path=ROOT / "vendor" / "iproxy" / "iproxy.exe",
            on_touch=lambda _msg: None,
            local_port=port,
            device_port=port,
            launch_iproxy=False,
        )
        try:
            bridge.start()
            deadline = time.monotonic() + 3.0
            while not bridge.connected and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(bridge.connected)
            self.assertEqual(bridge.video_codec, "h264")
            sample_payload = (123456).to_bytes(8, "big") + b"\x00\x00\x00\x01\x65\x88\x84"
            bridge.send_video(sample_payload, keyframe=True)
            self.assertTrue(done.wait(3.0))
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0][0], usb_bridge.TYPE_H264_FRAME)
            self.assertEqual(received[0][1], sample_payload)
        finally:
            bridge.close()
            srv.close()
            listener_thread.join(timeout=2.0)

    def test_native_video_encoder_bgra(self):
        enc = native_video.NativeVideoEncoder(fps=60, bitrate=8_000_000)
        frame = np.zeros((360, 640, 4), dtype=np.uint8)
        frame[:, :, 3] = 255
        result = enc.encode_bgra(frame, force_keyframe=True)
        self.assertIsNotNone(result)
        payload, keyframe = result
        self.assertTrue(keyframe)
        self.assertGreater(len(payload), 8)
        self.assertIn(enc.name, ("h264_nvenc", "libx264"))


if __name__ == "__main__":
    unittest.main()
