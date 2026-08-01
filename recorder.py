"""
Gravacao leve (FFmpeg -c copy), indice de segmentos e retencao por limite de disco.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
RECORDINGS_DIR = ROOT / "recordings"
CONFIG_PATH = ROOT / "config.json"

DEFAULT_CONFIG = {
    "max_recordings_gb": 30,
    "segment_seconds": 60,
    "timeline_hours": 24,
}

SEGMENT_NAME_RE = re.compile(r"^(\d{8}_\d{6})\.(mkv|mp4)$", re.I)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.is_file():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    CONFIG_PATH.write_text(json.dumps(merged, indent=2), encoding="utf-8")


def host_dir(hostname: str) -> Path:
    safe = re.sub(r"[^\w.\-]+", "_", hostname)
    path = RECORDINGS_DIR / safe
    path.mkdir(parents=True, exist_ok=True)
    return path


def parse_segment_start(path: Path) -> Optional[float]:
    m = SEGMENT_NAME_RE.match(path.name)
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(1), "%Y%m%d_%H%M%S")
        return dt.timestamp()
    except ValueError:
        return None


@dataclass
class Segment:
    path: Path
    start_ts: float
    end_ts: float

    @property
    def duration(self) -> float:
        return max(0.1, self.end_ts - self.start_ts)


def list_segments(hostname: str) -> list[Segment]:
    folder = host_dir(hostname)
    files = []
    for p in folder.glob("*.*"):
        if not p.is_file():
            continue
        start = parse_segment_start(p)
        if start is None:
            continue
        files.append((start, p))
    files.sort(key=lambda x: x[0])

    segments: list[Segment] = []
    for i, (start, path) in enumerate(files):
        if i + 1 < len(files):
            end = files[i + 1][0]
        else:
            # segmento ativo / ultimo: usa mtime como fim aproximado
            end = max(start + 1.0, path.stat().st_mtime)
            # se ainda esta sendo gravado, estende ate agora
            end = max(end, time.time())
        segments.append(Segment(path=path, start_ts=start, end_ts=end))
    return segments


def recordings_span(hostname: Optional[str] = None) -> tuple[float, float]:
    """Retorna (inicio, fim) unix das gravacoes disponiveis."""
    hosts = [hostname] if hostname else [p.name for p in RECORDINGS_DIR.iterdir() if p.is_dir()] if RECORDINGS_DIR.exists() else []
    starts: list[float] = []
    ends: list[float] = []
    for h in hosts:
        for seg in list_segments(h):
            starts.append(seg.start_ts)
            ends.append(seg.end_ts)
    if not starts:
        now = time.time()
        return now - 3600, now
    return min(starts), max(ends)


def find_segment_at(hostname: str, ts: float) -> Optional[tuple[Segment, float]]:
    """Segmento que cobre ts e offset em segundos dentro do arquivo."""
    for seg in list_segments(hostname):
        if seg.start_ts <= ts < seg.end_ts:
            return seg, max(0.0, ts - seg.start_ts)
    # mais proximo anterior
    segs = list_segments(hostname)
    prev = [s for s in segs if s.start_ts <= ts]
    if prev:
        seg = prev[-1]
        return seg, min(seg.duration - 0.05, max(0.0, ts - seg.start_ts))
    return None


def folder_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def enforce_retention(max_gb: float) -> list[Path]:
    """Apaga arquivos mais antigos ate caber no limite. Retorna deletados."""
    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    limit = int(float(max_gb) * (1024**3))
    files: list[tuple[float, Path, int]] = []
    for p in RECORDINGS_DIR.rglob("*.*"):
        if not p.is_file():
            continue
        if p.suffix.lower() not in {".mkv", ".mp4", ".ts"}:
            continue
        try:
            st = p.stat()
            files.append((st.st_mtime, p, st.st_size))
        except OSError:
            continue
    files.sort(key=lambda x: x[0])  # mais antigo primeiro
    total = sum(sz for _, _, sz in files)
    deleted: list[Path] = []
    i = 0
    while total > limit and i < len(files):
        _, path, size = files[i]
        i += 1
        try:
            path.unlink(missing_ok=True)
            total -= size
            deleted.append(path)
            # remove pasta vazia
            parent = path.parent
            if parent != RECORDINGS_DIR and parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass
    return deleted


class CameraRecorder:
    """Um processo FFmpeg por camera: remux RTSP -> segmentos MKV sem reencode."""

    def __init__(self, hostname: str, rtsp_url: str, ffmpeg: str, segment_seconds: int = 60):
        self.hostname = hostname
        self.rtsp_url = rtsp_url
        self.ffmpeg = ffmpeg
        self.segment_seconds = max(10, int(segment_seconds))
        self._proc: Optional[subprocess.Popen] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.error: Optional[str] = None
        self.recording = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._kill()
        if self._thread:
            self._thread.join(timeout=3)
            self._thread = None
        self.recording = False

    def _kill(self) -> None:
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass

    def _spawn(self) -> subprocess.Popen:
        out_dir = host_dir(self.hostname)
        pattern = str(out_dir / "%Y%m%d_%H%M%S.mkv")
        cmd = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-rtsp_transport",
            "tcp",
            "-i",
            self.rtsp_url,
            "-map",
            "0:v:0",
            "-c",
            "copy",
            "-f",
            "segment",
            "-segment_time",
            str(self.segment_seconds),
            "-reset_timestamps",
            "1",
            "-strftime",
            "1",
            pattern,
        ]
        return subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _run(self) -> None:
        backoff = 1.5
        while not self._stop.is_set():
            try:
                print(f"[rec {self.hostname}] iniciando gravacao (-c copy)...")
                self._proc = self._spawn()
                self.recording = True
                self.error = None
                while not self._stop.is_set():
                    code = self._proc.poll()
                    if code is not None:
                        self.error = f"ffmpeg exit {code}"
                        break
                    time.sleep(0.5)
                self.recording = False
                self._kill()
            except Exception as exc:
                self.error = str(exc)
                self.recording = False

            if self._stop.is_set():
                break
            print(f"[rec {self.hostname}] reiniciando em {backoff:.0f}s ({self.error})")
            time.sleep(backoff)
            backoff = min(15.0, backoff * 1.5)


class RecordingManager:
    def __init__(self, ffmpeg: str):
        self.ffmpeg = ffmpeg
        self.cfg = load_config()
        self._recorders: dict[str, CameraRecorder] = {}
        self._lock = threading.Lock()
        self._retention_stop = threading.Event()
        self._retention_thread = threading.Thread(target=self._retention_loop, daemon=True)
        self._retention_thread.start()
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)

    def reload_config(self) -> None:
        self.cfg = load_config()

    @property
    def max_gb(self) -> float:
        return float(self.cfg.get("max_recordings_gb", 30))

    @property
    def segment_seconds(self) -> int:
        return int(self.cfg.get("segment_seconds", 60))

    def usage_gb(self) -> float:
        return folder_size_bytes(RECORDINGS_DIR) / (1024**3)

    def start_camera(self, hostname: str, rtsp_url: str) -> None:
        with self._lock:
            if hostname in self._recorders:
                return
            rec = CameraRecorder(hostname, rtsp_url, self.ffmpeg, self.segment_seconds)
            self._recorders[hostname] = rec
            rec.start()

    def stop_camera(self, hostname: str) -> None:
        with self._lock:
            rec = self._recorders.pop(hostname, None)
        if rec:
            rec.stop()

    def stop_all(self) -> None:
        self._retention_stop.set()
        with self._lock:
            items = list(self._recorders.items())
            self._recorders.clear()
        for _, rec in items:
            rec.stop()

    def _retention_loop(self) -> None:
        while not self._retention_stop.is_set():
            try:
                self.reload_config()
                deleted = enforce_retention(self.max_gb)
                if deleted:
                    print(f"[retention] removidos {len(deleted)} arquivo(s); uso={self.usage_gb():.2f}GB / {self.max_gb}GB")
            except Exception as exc:
                print(f"[retention] erro: {exc}")
            self._retention_stop.wait(30)
