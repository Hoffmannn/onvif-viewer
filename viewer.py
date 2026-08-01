"""
Monitor ONVIF nativo (Windows) — grid 2x2 com RTSP contínuo via FFmpeg.

Teclas:
  R  — rediscobrir câmeras
  F  — tela cheia
  Q / Esc — sair
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent
CELL_W, CELL_H = 960, 540
GRID_COLS, GRID_ROWS = 2, 2
SLOT_COUNT = GRID_COLS * GRID_ROWS
WINDOW = "ONVIF Monitor 2x2"


def find_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe",
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    raise RuntimeError(
        "FFmpeg não encontrado no PATH. Instale com: winget install Gyan.FFmpeg"
    )


def discover_cameras() -> list[dict]:
    """Usa o discovery Node.js já existente no projeto."""
    cmd = ["node", str(ROOT / "discover-cli.js")]
    print("Descobrindo câmeras ONVIF…")
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"discover-cli exit {proc.returncode}")
    data = json.loads(proc.stdout)
    devices = [d for d in data.get("devices", []) if d.get("streamUri")]
    print(f"Encontradas {len(devices)} câmera(s) com RTSP.")
    for d in devices:
        print(f"  - {d.get('hostname')}  {d.get('model') or d.get('name')}")
    return devices


def normalize_rtsp_url(url: str) -> str:
    """Evita ambiguidade do '&' em path RTSP de câmeras OEM."""
    if not url:
        return url
    # Só codifica & que ainda não esteja percent-encoded
    parts = url.split("://", 1)
    if len(parts) != 2:
        return url
    scheme, rest = parts
    if "?" in rest:
        path, query = rest.split("?", 1)
        path = path.replace("&", "%26")
        return f"{scheme}://{path}?{query}"
    return f"{scheme}://{rest.replace('&', '%26')}"


class RtspWorker(threading.Thread):
    """Mantém conexão RTSP contínua e decodifica frames com FFmpeg."""

    def __init__(self, label: str, rtsp_url: str, ffmpeg: str):
        super().__init__(daemon=True)
        self.label = label
        self.rtsp_url = normalize_rtsp_url(rtsp_url)
        self.ffmpeg = ffmpeg
        self.frame: Optional[np.ndarray] = None
        self.lock = threading.Lock()
        self.error: Optional[str] = None
        self._stop = threading.Event()
        self.fps = 0.0
        self._proc: Optional[subprocess.Popen] = None

    def stop(self) -> None:
        self._stop.set()
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass

    def _spawn(self) -> subprocess.Popen:
        # low_delay + tcp: conexão estável e menor latência
        cmd = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-rtsp_transport",
            "tcp",
            "-fflags",
            "nobuffer",
            "-flags",
            "low_delay",
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
            "-i",
            self.rtsp_url,
            "-an",
            "-vf",
            f"scale={CELL_W}:{CELL_H}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-vsync",
            "0",
            "pipe:1",
        ]
        return subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=CELL_W * CELL_H * 3,
        )

    def run(self) -> None:
        frame_bytes = CELL_W * CELL_H * 3
        while not self._stop.is_set():
            try:
                self._proc = self._spawn()
                assert self._proc.stdout is not None
                self.error = None
                stamps: list[float] = []
                while not self._stop.is_set():
                    raw = self._proc.stdout.read(frame_bytes)
                    if not raw or len(raw) < frame_bytes:
                        err = ""
                        if self._proc.stderr:
                            err = self._proc.stderr.read().decode("utf-8", "replace")[:300]
                        self.error = err.strip() or "stream interrompido"
                        break
                    img = np.frombuffer(raw, dtype=np.uint8).reshape((CELL_H, CELL_W, 3)).copy()
                    now = time.time()
                    stamps.append(now)
                    stamps = [t for t in stamps if now - t < 1.0]
                    with self.lock:
                        self.frame = img
                        self.fps = float(len(stamps))
                if self._proc.poll() is None:
                    self._proc.terminate()
            except Exception as exc:
                self.error = str(exc)
            if self._stop.is_set():
                break
            time.sleep(1.0)  # reconecta automaticamente


def placeholder(text: str) -> np.ndarray:
    img = np.zeros((CELL_H, CELL_W, 3), dtype=np.uint8)
    img[:] = (20, 24, 30)
    cv2.putText(img, text, (24, CELL_H // 2), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (160, 170, 180), 2, cv2.LINE_AA)
    return img


def draw_overlay(frame: np.ndarray, title: str, fps: float, err: Optional[str]) -> np.ndarray:
    out = frame.copy()
    cv2.rectangle(out, (0, CELL_H - 42), (CELL_W, CELL_H), (0, 0, 0), -1)
    label = f"{title}  |  {fps:.0f} fps" if not err else f"{title}  |  ERRO"
    cv2.putText(out, label, (12, CELL_H - 14), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (80, 220, 200), 2, cv2.LINE_AA)
    if err:
        cv2.putText(out, err[:60], (12, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (80, 80, 230), 2, cv2.LINE_AA)
    return out


def build_mosaic(workers: list[Optional[RtspWorker]]) -> np.ndarray:
    cells = []
    for i in range(SLOT_COUNT):
        w = workers[i] if i < len(workers) else None
        if w is None:
            cells.append(placeholder(f"Slot {i + 1}"))
            continue
        with w.lock:
            frame = None if w.frame is None else w.frame.copy()
            fps = w.fps
            err = w.error
        if frame is None:
            frame = placeholder(f"Conectando {w.label}…")
        cells.append(draw_overlay(frame, w.label, fps, err))

    top = np.hstack(cells[0:2])
    bottom = np.hstack(cells[2:4])
    return np.vstack([top, bottom])


def start_workers(devices: list[dict], ffmpeg: str) -> list[Optional[RtspWorker]]:
    workers: list[Optional[RtspWorker]] = [None] * SLOT_COUNT
    for i, device in enumerate(devices[:SLOT_COUNT]):
        label = device.get("model") or device.get("name") or device["hostname"]
        label = f"{label} ({device['hostname']})"
        worker = RtspWorker(label, device["streamUri"], ffmpeg)
        worker.start()
        workers[i] = worker
        print(f"RTSP contínuo: {label}")
    return workers


def stop_workers(workers: list[Optional[RtspWorker]]) -> None:
    for w in workers:
        if w:
            w.stop()
    for w in workers:
        if w:
            w.join(timeout=3)


def main() -> int:
    try:
        ffmpeg = find_ffmpeg()
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1

    print(f"FFmpeg: {ffmpeg}")
    devices = discover_cameras()
    if not devices:
        print("Nenhuma câmera com stream RTSP.", file=sys.stderr)
        return 1

    workers = start_workers(devices, ffmpeg)
    fullscreen = False
    cv2.namedWindow(WINDOW, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(WINDOW, CELL_W * GRID_COLS, CELL_H * GRID_ROWS)

    try:
        while True:
            mosaic = build_mosaic(workers)
            cv2.imshow(WINDOW, mosaic)
            key = cv2.waitKey(1) & 0xFF
            if key in (27, ord("q"), ord("Q")):
                break
            if key in (ord("f"), ord("F")):
                fullscreen = not fullscreen
                cv2.setWindowProperty(
                    WINDOW,
                    cv2.WND_PROP_FULLSCREEN,
                    cv2.WINDOW_FULLSCREEN if fullscreen else cv2.WINDOW_NORMAL,
                )
            if key in (ord("r"), ord("R")):
                print("Redescobrindo…")
                stop_workers(workers)
                devices = discover_cameras()
                workers = start_workers(devices, ffmpeg)
    finally:
        stop_workers(workers)
        cv2.destroyAllWindows()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
