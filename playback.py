"""
Playback de segmentos gravados via FFmpeg em tempo real (1x).
Todas as cameras seguem o mesmo playhead; gaps = placeholder.
"""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Optional

import numpy as np

from recorder import find_segment_at

DEFAULT_FPS = 12.0
NO_REC_MSG = "sem gravacao neste periodo"


class FilePlaybackWorker(threading.Thread):
    """Le frames de gravacoes em velocidade 1x, sincronizado ao playhead compartilhado."""

    def __init__(self, hostname: str, ffmpeg: str, width: int, height: int):
        super().__init__(daemon=True)
        self.hostname = hostname
        self.ffmpeg = ffmpeg
        self.width = width
        self.height = height
        self.frame: Optional[np.ndarray] = None
        self.lock = threading.Lock()
        self.error: Optional[str] = None
        self._stop = threading.Event()
        self._seek_ts: Optional[float] = None
        self._seek_event = threading.Event()
        self._playing = False
        self._playhead = time.time()
        self._proc: Optional[subprocess.Popen] = None

    def stop(self) -> None:
        self._stop.set()
        self._seek_event.set()
        self._kill()

    def set_playing(self, playing: bool) -> None:
        self._playing = playing
        if playing:
            self._seek_event.set()

    def seek(self, ts: float) -> None:
        self._playhead = ts
        self._seek_ts = ts
        self._seek_event.set()
        self._kill()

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

    def _set_gap(self) -> None:
        with self.lock:
            self.frame = None
            self.error = NO_REC_MSG

    def _spawn(self, path: str, offset: float, realtime: bool) -> subprocess.Popen:
        cmd = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{offset:.3f}",
        ]
        if realtime:
            cmd.append("-re")
        cmd.extend(
            [
                "-i",
                path,
                "-an",
                "-vf",
                f"scale={self.width}:{self.height}:flags=fast_bilinear",
                "-fps_mode",
                "passthrough",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "bgr24",
                "pipe:1",
            ]
        )
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def grab_still(self, ts: float) -> Optional[np.ndarray]:
        hit = find_segment_at(self.hostname, ts)
        if not hit:
            self._set_gap()
            return None
        seg, offset = hit
        frame_bytes = self.width * self.height * 3
        proc = self._spawn(str(seg.path), offset, realtime=False)
        try:
            assert proc.stdout is not None
            raw = proc.stdout.read(frame_bytes)
            if not raw or len(raw) < frame_bytes:
                self._set_gap()
                self.error = NO_REC_MSG
                return None
            img = np.frombuffer(raw, dtype=np.uint8).reshape((self.height, self.width, 3)).copy()
            with self.lock:
                self.frame = img
                self.error = None
            return img
        finally:
            try:
                proc.kill()
            except Exception:
                pass

    def run(self) -> None:
        frame_bytes = self.width * self.height * 3
        frame_interval = 1.0 / DEFAULT_FPS

        while not self._stop.is_set():
            if not self._playing and self._seek_ts is None:
                self._seek_event.wait(timeout=0.2)
                self._seek_event.clear()
                if self._stop.is_set():
                    break
                if self._seek_ts is not None:
                    ts = self._seek_ts
                    self._seek_ts = None
                    self.grab_still(ts)
                continue

            if self._seek_ts is not None:
                self._playhead = self._seek_ts
                self._seek_ts = None

            if not self._playing:
                continue

            hit = find_segment_at(self.hostname, self._playhead)
            if not hit:
                # Gap: mantém o playhead andando com o relógio (sync com as outras)
                self._set_gap()
                gap_origin_wall = time.time()
                gap_origin_media = self._playhead
                while (
                    not self._stop.is_set()
                    and self._playing
                    and self._seek_ts is None
                ):
                    self._playhead = gap_origin_media + (time.time() - gap_origin_wall)
                    if find_segment_at(self.hostname, self._playhead):
                        break
                    time.sleep(0.2)
                continue

            seg, offset = hit
            self._proc = self._spawn(str(seg.path), offset, realtime=True)
            assert self._proc.stdout is not None
            with self.lock:
                self.error = None
            wall_origin = time.time()
            media_origin = self._playhead
            next_due = time.time()

            while not self._stop.is_set() and self._playing and self._seek_ts is None:
                # Sai se o playhead passou do fim do segmento (gap a frente)
                if self._playhead >= seg.end_ts:
                    break

                raw = self._proc.stdout.read(frame_bytes)
                if not raw or len(raw) < frame_bytes:
                    self._playhead = min(seg.end_ts, media_origin + (time.time() - wall_origin))
                    if self._playhead < seg.end_ts - 0.5:
                        self._playhead = seg.end_ts
                    break

                img = np.frombuffer(raw, dtype=np.uint8).reshape((self.height, self.width, 3)).copy()
                with self.lock:
                    self.frame = img
                    self.error = None

                self._playhead = media_origin + (time.time() - wall_origin)

                next_due += frame_interval
                delay = next_due - time.time()
                if delay > 0:
                    time.sleep(min(delay, 0.5))
                elif delay < -1.0:
                    next_due = time.time()

            self._kill()

            if not self._playing and not self._stop.is_set() and self._seek_ts is None:
                self.grab_still(self._playhead)
