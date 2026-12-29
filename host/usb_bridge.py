"""Low-latency TCP transport over an iproxy USB port forward.

The iPad native app must listen on DEVICE_PORT using USBTransportListener.
The host calls send_frame(jpeg_bytes) for legacy clients or send_video() for
negotiated H.264, and supplies on_touch(dict) for input from the iPad.
"""

from __future__ import annotations

import json
import queue
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable


MAX_PAYLOAD = 16 * 1024 * 1024
TYPE_JPEG_FRAME = 1
TYPE_TOUCH_JSON = 2
TYPE_READY = 0
TYPE_H264_FRAME = 4


class USBBridge:
    """Forward JPEG/H.264 frames and touch JSON through Apple's usbmux service.

    This class deliberately does not capture screens or inject Windows touch;
    those remain the host application's responsibilities.
    """

    def __init__(
        self,
        *,
        iproxy_path: str | Path,
        on_touch: Callable[[dict], None],
        on_stats: Callable[[dict], None] | None = None,
        on_state: Callable[[str], None] | None = None,
        udid: str | None = None,
        local_port: int = 8766,
        device_port: int = 8766,
        launch_iproxy: bool = True,
    ) -> None:
        self.iproxy_path = Path(iproxy_path)
        self.on_touch = on_touch
        self.on_stats = on_stats or (lambda _stats: None)
        self.on_state = on_state or (lambda _message: None)
        self.udid = udid
        self.local_port = local_port
        self.device_port = device_port
        self.launch_iproxy = launch_iproxy

        self._stop = threading.Event()
        self._connected = threading.Event()
        self._device_ready = threading.Event()
        self._sock_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._video_codec = "jpeg"
        self._video_keyframe_needed = True
        self._connection_generation = 0
        self._connection: socket.socket | None = None
        self._iproxy: subprocess.Popen | None = None
        self._iproxy_exit_reported = False
        self._next_iproxy_restart = 0.0
        self._transport_wait_reported = False
        self._latest_frames: queue.Queue[tuple[int, bytes, int]] = queue.Queue(maxsize=1)
        self._threads: list[threading.Thread] = []

    @property
    def connected(self) -> bool:
        """True only after the native app has completed its USB ready handshake."""
        return self._device_ready.is_set()

    @property
    def transport_connected(self) -> bool:
        """True when iproxy has accepted a local TCP socket, even before the iPad is ready."""
        return self._connected.is_set()

    @property
    def video_codec(self) -> str:
        with self._frame_lock:
            return self._video_codec

    @property
    def video_keyframe_needed(self) -> bool:
        with self._frame_lock:
            return self._video_keyframe_needed

    def start(self) -> None:
        if self._threads:
            return
        if self.launch_iproxy:
            self._start_iproxy()
        self._threads = [
            threading.Thread(target=self._connect_loop, name="MonitorLinkUSBConnect", daemon=True),
            threading.Thread(target=self._send_loop, name="MonitorLinkUSBSend", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def close(self) -> None:
        self._stop.set()
        self._connected.set()
        self._device_ready.set()
        self._drop_connection()
        if self._iproxy and self._iproxy.poll() is None:
            self._iproxy.terminate()
            try:
                self._iproxy.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._iproxy.kill()
        self._iproxy = None
        for thread in self._threads:
            thread.join(timeout=1)
        self._threads.clear()

    def send_frame(self, jpeg: bytes) -> None:
        """Queue the newest JPEG; stale unsent frames are replaced."""
        if self._stop.is_set() or not self._device_ready.is_set() or not jpeg or len(jpeg) > MAX_PAYLOAD:
            return
        with self._frame_lock:
            self._discard_queued_frames()
            self._latest_frames.put_nowait((TYPE_JPEG_FRAME, jpeg, self._connection_generation))

    def send_video(self, payload: bytes, keyframe: bool) -> None:
        """Queue a timestamped Annex B access unit without breaking its references.

        Once an unsent frame is dropped, dependent frames are rejected until
        the encoder supplies a new IDR (including SPS/PPS).
        """
        if self._stop.is_set() or not self.connected or len(payload) <= 8 or len(payload) > MAX_PAYLOAD:
            return
        with self._frame_lock:
            if self._video_codec != "h264":
                return
            if self._video_keyframe_needed and not keyframe:
                return
            try:
                self._latest_frames.put_nowait((TYPE_H264_FRAME, payload, self._connection_generation))
            except queue.Full:
                self._discard_queued_frames()
                self._video_keyframe_needed = True
                if not keyframe:
                    return
                self._latest_frames.put_nowait((TYPE_H264_FRAME, payload, self._connection_generation))
            if keyframe:
                self._video_keyframe_needed = False

    def request_keyframe(self) -> None:
        with self._frame_lock:
            self._discard_queued_frames()
            self._video_keyframe_needed = True

    def send_control(self, payload: dict) -> None:
        self._send_message(5, json.dumps(payload, ensure_ascii=False).encode('utf-8'))

    def _discard_queued_frames(self) -> None:
        """Caller holds _frame_lock; the consumer may concurrently dequeue."""
        while True:
            try:
                message_type, _, _ = self._latest_frames.get_nowait()
                if message_type == TYPE_H264_FRAME:
                    self._video_keyframe_needed = True
            except queue.Empty:
                return

    def _start_iproxy(self) -> None:
        if not self.iproxy_path.is_file():
            raise FileNotFoundError(f"iproxy.exe was not found: {self.iproxy_path}")
        args = [str(self.iproxy_path)]
        if self.udid:
            args.extend(["-u", self.udid])
        args.append(f"{self.local_port}:{self.device_port}")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._iproxy = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        self.on_state("USB: iproxy запущен; ожидаем iPad listener")

    def _connect_loop(self) -> None:
        while not self._stop.is_set():
            with self._sock_lock:
                connected = self._connection is not None
            if connected:
                time.sleep(0.1)
                continue
            try:
                sock = socket.create_connection(("127.0.0.1", self.local_port), timeout=1.0)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 128 * 1024)
                # Bound connection establishment, then allow an idle-ready socket.
                sock.settimeout(None)
                with self._sock_lock:
                    if self._stop.is_set():
                        sock.close()
                        return
                    self._connection = sock
                    self._connected.set()
                    self._device_ready.clear()
                if not self._transport_wait_reported:
                    self.on_state("USB: локальный порт iproxy открыт; ожидаем handshake iPad")
                    self._transport_wait_reported = True
                self._receive_loop(sock)
                self._stop.wait(.25)
            except OSError:
                if self.launch_iproxy and self._iproxy and self._iproxy.poll() is not None:
                    now = time.monotonic()
                    if not self._iproxy_exit_reported:
                        self.on_state("USB: iproxy завершился; перезапуск… проверьте Apple Devices/iTunes и доверие iPad")
                        self._iproxy_exit_reported = True
                    if now >= self._next_iproxy_restart:
                        self._next_iproxy_restart = now + 2.5
                        try:
                            self._start_iproxy()
                            self._iproxy_exit_reported = False
                        except OSError:
                            pass
                time.sleep(0.4)

    def _receive_loop(self, sock: socket.socket) -> None:
        try:
            while not self._stop.is_set():
                header = self._recv_exact(sock, 5)
                if header is None:
                    break
                message_type = header[0]
                length = int.from_bytes(header[1:5], "big")
                if length > MAX_PAYLOAD:
                    self.on_state("USB: отклонено слишком большое сообщение")
                    break
                payload = self._recv_exact(sock, length)
                if payload is None:
                    break
                if message_type == TYPE_READY:
                    codec = "jpeg"
                    valid = payload == b"ready"
                    if not valid:
                        try:
                            capabilities = json.loads(payload.decode("utf-8"))
                            valid = isinstance(capabilities, dict) and capabilities.get("video") in ("h264", "jpeg")
                            if valid:
                                codec = capabilities["video"]
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            pass
                    if valid:
                        with self._frame_lock:
                            self._discard_queued_frames()
                            self._video_codec = codec
                            self._video_keyframe_needed = True
                        self._device_ready.set()
                        self._transport_wait_reported = False
                        self.on_state(f"USB: iPad готов; поток {codec.upper()} включён")
                    else:
                        self.on_state("USB: неизвестный handshake")
                elif message_type == TYPE_TOUCH_JSON:
                    try:
                        message = json.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self.on_state("USB: некорректное touch-сообщение")
                        continue
                    if isinstance(message, dict):
                        self.on_touch(message)
                elif message_type == 3:
                    try:
                        stats = json.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if isinstance(stats, dict):
                        self.on_stats(stats)
        except OSError as error:
            if not self._stop.is_set():
                self.on_state(f"USB: соединение закрыто ({error})")
        finally:
            self._drop_connection(sock)

    def _send_loop(self) -> None:
        while not self._stop.is_set():
            self._device_ready.wait(timeout=0.25)
            if self._stop.is_set():
                return
            if not self._device_ready.is_set():
                continue
            try:
                message_type, payload, generation = self._latest_frames.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                self._send_message(message_type, payload, generation)
            except OSError as error:
                self.on_state(f"USB: не удалось отправить кадр ({error})")
                self._drop_connection()

    def _send_message(self, message_type: int, payload: bytes, generation: int | None = None) -> None:
        if len(payload) > MAX_PAYLOAD:
            raise ValueError("USB message exceeds maximum payload length")
        with self._send_lock:
            with self._sock_lock:
                sock = self._connection
                if generation is not None and generation != self._connection_generation:
                    return
            if sock is None:
                return
            sock.sendall(bytes([message_type]) + len(payload).to_bytes(4, "big") + payload)

    @staticmethod
    def _recv_exact(sock: socket.socket, length: int) -> bytes | None:
        chunks = bytearray()
        while len(chunks) < length:
            chunk = sock.recv(length - len(chunks))
            if not chunk:
                return None
            chunks.extend(chunk)
        return bytes(chunks)

    def _drop_connection(self, expected: socket.socket | None = None) -> None:
        with self._sock_lock:
            sock = self._connection
            if expected is not None and sock is not expected:
                return
            self._connection = None
            was_ready = self._device_ready.is_set()
            self._connected.clear()
            self._device_ready.clear()
            self._connection_generation += 1
            with self._frame_lock:
                self._discard_queued_frames()
                self._video_codec = "jpeg"
                self._video_keyframe_needed = True
        if sock:
            if was_ready:
                self.on_state('USB: соединение закрыто')
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def __enter__(self) -> "USBBridge":
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
