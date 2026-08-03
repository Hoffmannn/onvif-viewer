"""
Audio live (UDP local do pipeline unico) / playback (arquivo) -> sounddevice.
"""

from __future__ import annotations

import socket
import subprocess
import threading
from typing import Optional

SAMPLE_RATE = 8000
CHANNELS = 1
DTYPE = "int16"
CHUNK_FRAMES = 1024  # ~128ms @ 8kHz
CHUNK_BYTES = CHUNK_FRAMES * CHANNELS * 2


class AudioPlayer:
    def __init__(self, ffmpeg: str):
        self.ffmpeg = ffmpeg
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._mode = "idle"  # idle|udp|file
        self._source = ""
        self._offset = 0.0
        self._port = 0
        self.enabled = True
        self.error: Optional[str] = None

    def stop(self) -> None:
        self._stop.set()
        self._kill()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None
        self._mode = "idle"
        self._source = ""
        self._port = 0

    def play_udp(self, port: int) -> None:
        """Recebe PCM do FFmpeg unico da camera (sem nova conexao RTSP)."""
        if not self.enabled:
            return
        if self._mode == "udp" and self._port == port and self._thread and self._thread.is_alive():
            return
        self._restart(mode="udp", source="", offset=0.0, port=port)

    def play_live(self, rtsp_url: str) -> None:
        # Mantido por compat; preferir play_udp no live
        if not self.enabled:
            return
        self._restart(mode="live", source=rtsp_url, offset=0.0, port=0)

    def play_file(self, path: str, offset: float = 0.0) -> None:
        if not self.enabled:
            return
        self._restart(mode="file", source=path, offset=max(0.0, offset), port=0)

    def _restart(self, mode: str, source: str, offset: float, port: int) -> None:
        self.stop()
        self._stop.clear()
        self._mode = mode
        self._source = source
        self._offset = offset
        self._port = port
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _kill(self) -> None:
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass

    def _spawn_file_or_rtsp(self) -> subprocess.Popen:
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error"]
        if self._mode == "live":
            cmd += ["-rtsp_transport", "tcp", "-i", self._source]
        else:
            if self._offset > 0.05:
                cmd += ["-ss", f"{self._offset:.3f}"]
            cmd += ["-re", "-i", self._source]
        cmd += [
            "-vn",
            "-ac",
            str(CHANNELS),
            "-ar",
            str(SAMPLE_RATE),
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "pipe:1",
        ]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def _run(self) -> None:
        try:
            import sounddevice as sd
        except ImportError:
            self.error = "instale sounddevice (pip install sounddevice)"
            print(f"[audio] {self.error}")
            return

        try:
            with sd.RawOutputStream(
                samplerate=SAMPLE_RATE,
                channels=CHANNELS,
                dtype=DTYPE,
                blocksize=CHUNK_FRAMES,
            ) as stream:
                self.error = None
                if self._mode == "udp":
                    self._run_udp(stream)
                else:
                    self._proc = self._spawn_file_or_rtsp()
                    assert self._proc.stdout is not None
                    while not self._stop.is_set():
                        data = self._proc.stdout.read(CHUNK_BYTES)
                        if not data:
                            break
                        if len(data) < CHUNK_BYTES:
                            data = data + b"\x00" * (CHUNK_BYTES - len(data))
                        stream.write(data)
        except Exception as exc:
            self.error = str(exc)
            print(f"[audio] {exc}")
        finally:
            self._kill()

    def _run_udp(self, stream) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", self._port))
        except OSError as exc:
            self.error = f"udp bind {self._port}: {exc}"
            print(f"[audio] {self.error}")
            sock.close()
            return
        sock.settimeout(0.4)
        buf = bytearray()
        print(f"[audio] ouvindo UDP 127.0.0.1:{self._port}")
        try:
            while not self._stop.is_set():
                try:
                    packet, _ = sock.recvfrom(8192)
                    buf.extend(packet)
                except socket.timeout:
                    continue
                while len(buf) >= CHUNK_BYTES:
                    chunk = bytes(buf[:CHUNK_BYTES])
                    del buf[:CHUNK_BYTES]
                    stream.write(chunk)
        finally:
            sock.close()
