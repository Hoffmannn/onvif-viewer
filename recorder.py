"""
Gravacao (segmentos), indice e retencao por limite de disco.

A conexao RTSP unica (view + rec + audio UDP) fica no RtspWorker do viewer.
"""

from __future__ import annotations

import json
import re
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
    "segment_max_mb": 1024,
    "timeline_hours": 24,
}

SEGMENT_NAME_RE = re.compile(r"^(\d{8}_\d{6})\.(mkv|mp4)$", re.I)
# Abaixo disso: reconnect/abort — nao "cola" ate o proximo segmento na timeline
ABORT_SEGMENT_BYTES = 5 * 1024 * 1024
ASSUME_BITRATE_BPS = 4_000_000.0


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


def audio_udp_port(hostname: str) -> int:
    """Porta UDP local estavel por camera (audio live sem 2a conexao RTSP)."""
    h = sum(ord(c) for c in hostname)
    return 52100 + (h % 1800)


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


def estimate_segment_end(
    start: float,
    path: Path,
    next_start: Optional[float] = None,
    now: Optional[float] = None,
) -> float:
    """Fim realista do segmento (evita pintar dias de timeline por arquivo de poucos KB)."""
    now = time.time() if now is None else now
    try:
        st = path.stat()
        size = st.st_size
        mtime = st.st_mtime
    except OSError:
        return start + 1.0

    if size < ABORT_SEGMENT_BYTES:
        # reconnect / arquivo morto: duracao pela taxa, sem esticar ate o proximo arquivo
        dur = max(1.0, size * 8.0 / ASSUME_BITRATE_BPS)
        end = start + dur
        if next_start is not None:
            end = min(end, next_start)
        return end

    if next_start is not None:
        return max(start + 1.0, next_start)

    # ultimo segmento aberto ou fechado
    est = start + max(1.0, size * 8.0 / ASSUME_BITRATE_BPS)
    if now - mtime < 60.0:
        return max(est, now)
    return max(start + 1.0, est, mtime)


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
    now = time.time()
    for i, (start, path) in enumerate(files):
        next_start = files[i + 1][0] if i + 1 < len(files) else None
        end = estimate_segment_end(start, path, next_start, now)
        segments.append(Segment(path=path, start_ts=start, end_ts=end))
    return segments


def recordings_span(hostname: Optional[str] = None) -> tuple[float, float]:
    """
    Janela da timeline = inicio da gravacao util mais antiga -> fim mais recente.
    Ignora arquivos abortados (reconnects minúsculos) para nao puxar horas vazias.
    """
    cov = recording_coverage(hostname)
    now = time.time()
    if not cov:
        return now - 60.0, now
    t0 = cov[0][0]
    t1 = max(end for _, end in cov)
    return t0, max(t1, now)


def recording_coverage(hostname: Optional[str] = None) -> list[tuple[float, float]]:
    """
    Intervalos [start,end] com gravacao util (qualquer camera), mesclados.
    Ignora arquivos abortados minúsculos; nao bloqueia o UI (chamar em background).
    """
    if hostname:
        hosts = [hostname]
    elif RECORDINGS_DIR.exists():
        hosts = [p.name for p in RECORDINGS_DIR.iterdir() if p.is_dir() and not p.name.startswith("_")]
    else:
        hosts = []

    intervals: list[tuple[float, float]] = []
    now = time.time()
    for h in hosts:
        folder = RECORDINGS_DIR / h
        if not folder.is_dir():
            continue
        starts: list[tuple[float, Path]] = []
        for pat in ("*.mkv", "*.mp4"):
            for p in folder.glob(pat):
                ts = parse_segment_start(p)
                if ts is not None:
                    starts.append((ts, p))
        if not starts:
            continue
        starts.sort(key=lambda x: x[0])
        for i, (start, path) in enumerate(starts):
            next_start = starts[i + 1][0] if i + 1 < len(starts) else None
            try:
                if path.stat().st_size < ABORT_SEGMENT_BYTES:
                    continue  # nao conta como cobertura na timeline
            except OSError:
                continue
            end = estimate_segment_end(start, path, next_start, now)
            if end > start + 0.5:
                intervals.append((start, end))

    if not intervals:
        return []
    intervals.sort(key=lambda x: x[0])
    merged: list[tuple[float, float]] = [intervals[0]]
    for start, end in intervals[1:]:
        last_s, last_e = merged[-1]
        if start <= last_e + 2.0:
            merged[-1] = (last_s, max(last_e, end))
        else:
            merged.append((start, end))
    return merged


def find_segment_at(hostname: str, ts: float) -> Optional[tuple[Segment, float]]:
    """Retorna segmento que cobre exatamente ts (sem fallback para o anterior)."""
    for seg in list_segments(hostname):
        if seg.start_ts <= ts < seg.end_ts:
            return seg, max(0.0, ts - seg.start_ts)
    return None


def has_recording_at(hostname: str, ts: float) -> bool:
    return find_segment_at(hostname, ts) is not None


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
    files.sort(key=lambda x: x[0])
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
            parent = path.parent
            if parent != RECORDINGS_DIR and parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass
    return deleted


class RecordingManager:
    """Retencao de disco. A gravacao em si e feita pelo RtspWorker (1 FFmpeg/camera)."""

    def __init__(self, ffmpeg: str):
        self.ffmpeg = ffmpeg
        self.cfg = load_config()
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
    def segment_max_bytes(self) -> int:
        mb = float(self.cfg.get("segment_max_mb", 1024))
        return max(64 * 1024 * 1024, int(mb * 1024 * 1024))

    @property
    def segment_seconds(self) -> int:
        # FFmpeg local nao suporta -segment_size; estima tempo para ~segment_max_mb
        # Assumindo ~4 Mbps (HEVC tipico destas cameras)
        if "segment_seconds" in self.cfg:
            return max(60, int(self.cfg["segment_seconds"]))
        bitrate_bps = float(self.cfg.get("assume_bitrate_mbps", 4.0)) * 1_000_000
        seconds = int(self.segment_max_bytes * 8 / max(1.0, bitrate_bps))
        return max(600, min(2 * 3600, seconds))  # entre 10 min e 2 h

    def usage_gb(self) -> float:
        return folder_size_bytes(RECORDINGS_DIR) / (1024**3)

    def start_camera(self, hostname: str, rtsp_url: str) -> None:
        # Gravacao embutida no pipeline unico do viewer
        return

    def stop_camera(self, hostname: str) -> None:
        return

    def stop_all(self) -> None:
        self._retention_stop.set()

    def _retention_loop(self) -> None:
        while not self._retention_stop.is_set():
            try:
                self.reload_config()
                deleted = enforce_retention(self.max_gb)
                if deleted:
                    print(
                        f"[retention] removidos {len(deleted)} arquivo(s); "
                        f"uso={self.usage_gb():.2f}GB / {self.max_gb}GB"
                    )
            except Exception as exc:
                print(f"[retention] erro: {exc}")
            self._retention_stop.wait(30)
