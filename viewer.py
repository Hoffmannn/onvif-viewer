"""
Monitor ONVIF (Windows) — grid 2x2 com RTSP, PTZ, gravacao e timeline.

Mouse:
  Clique .............. seleciona camera (setas PTZ)
  Segurar seta ........ PTZ
  Duplo clique ........ 1x1 / 2x2
  Timeline / botoes ... playback e AO VIVO

Teclado:
  Setas ............... PTZ
  R ................... rediscobrir
  F ................... tela cheia
  Esc / Q ............. sair
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from controls import (
    TIMELINE_H,
    draw_control_bar,
    hit_controls,
    timeline_ts,
)
from playback import FilePlaybackWorker
from recorder import RecordingManager, recordings_span

ROOT = Path(__file__).resolve().parent
CELL_W, CELL_H = 960, 540
GRID_COLS, GRID_ROWS = 2, 2
SLOT_COUNT = GRID_COLS * GRID_ROWS
MOSAIC_W = CELL_W * GRID_COLS
MOSAIC_H = CELL_H * GRID_ROWS
WINDOW = "ONVIF Monitor"
ARROW_SIZE = 34
STALE_SECONDS = 8.0
RECONNECT_BASE = 1.5
RECONNECT_MAX = 15.0
CONNECT_STAGGER_S = 0.7
DISCOVER_INTERVAL_S = 30.0
CONNECT_TIMEOUT_S = 15.0
STATUS_BAR_H = 42
PTZ_MARGIN = 10
PTZ_PAD = 4
PTZ_ALPHA = 0.38
PTZ_ALPHA_ACTIVE = 0.62


def ascii_safe(text: str) -> str:
    """OpenCV putText nao renderiza Unicode — evita '???' na tela."""
    return (
        str(text)
        .replace("…", "...")
        .replace("—", "-")
        .replace("·", "|")
        .encode("ascii", "replace")
        .decode("ascii")
    )


@dataclass
class CameraInfo:
    hostname: str
    port: int
    path: str
    stream_uri: str
    label: str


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


def normalize_rtsp_url(url: str) -> str:
    if not url:
        return url
    parts = url.split("://", 1)
    if len(parts) != 2:
        return url
    scheme, rest = parts
    if "?" in rest:
        path, query = rest.split("?", 1)
        path = path.replace("&", "%26")
        return f"{scheme}://{path}?{query}"
    return f"{scheme}://{rest.replace('&', '%26')}"


def discover_cameras() -> list[CameraInfo]:
    cmd = ["node", str(ROOT / "discover-cli.js")]
    print("Descobrindo cameras ONVIF...")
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
    cameras: list[CameraInfo] = []
    for d in data.get("devices", []):
        if not d.get("streamUri"):
            continue
        name = d.get("model") or d.get("name") or d["hostname"]
        cameras.append(
            CameraInfo(
                hostname=d["hostname"],
                port=int(d.get("port") or 80),
                path=d.get("path") or "/onvif/device_service",
                stream_uri=d["streamUri"],
                label=f"{name} ({d['hostname']})",
            )
        )
    print(f"Encontradas {len(cameras)} câmera(s) com RTSP.")
    for cam in cameras:
        print(f"  - {cam.label}")
    return cameras


def ptz_async(action: str, cam: CameraInfo, direction: Optional[str] = None) -> None:
    def _run() -> None:
        cmd = [
            "node",
            str(ROOT / "ptz-cli.js"),
            action,
            "--host",
            cam.hostname,
            "--port",
            str(cam.port),
            "--path",
            cam.path,
        ]
        if action == "move" and direction:
            cmd.extend(["--dir", direction, "--timeout", "600", "--speed", "0.45"])
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                print(f"PTZ {cam.hostname}: {err}")
        except Exception as exc:
            print(f"PTZ {cam.hostname}: {exc}")

    threading.Thread(target=_run, daemon=True).start()


class RtspWorker(threading.Thread):
    """RTSP contínuo com watchdog e reconnect com backoff."""

    def __init__(self, camera: CameraInfo, ffmpeg: str):
        super().__init__(daemon=True)
        self.camera = camera
        self.label = camera.label
        self.rtsp_url = normalize_rtsp_url(camera.stream_uri)
        self.ffmpeg = ffmpeg
        self.frame: Optional[np.ndarray] = None
        self.lock = threading.Lock()
        self.error: Optional[str] = None
        self._stop = threading.Event()
        self._force_reconnect = threading.Event()
        self.fps = 0.0
        self.last_frame_at = 0.0
        self.connecting_since = 0.0
        self.reconnects = 0
        self._proc: Optional[subprocess.Popen] = None
        self._backoff = RECONNECT_BASE
        self._reader: Optional[threading.Thread] = None
        self._frame_queue: queue.Queue = queue.Queue(maxsize=2)

    def stop(self) -> None:
        self._stop.set()
        self._kill_proc()

    def request_reconnect(self, reason: str = "watchdog") -> None:
        self.error = f"reconectando ({reason})..."
        self._force_reconnect.set()
        self._kill_proc()

    def _kill_proc(self) -> None:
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
        # Evitar -rw_timeout (inexistente em alguns builds) e probesize baixo (quebra HEVC).
        # stderr=DEVNULL evita deadlock do pipe do FFmpeg.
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
            stderr=subprocess.DEVNULL,
            bufsize=CELL_W * CELL_H * 3,
        )

    def run(self) -> None:
        frame_bytes = CELL_W * CELL_H * 3
        while not self._stop.is_set():
            self._force_reconnect.clear()
            # Limpa fila antiga
            while not self._frame_queue.empty():
                try:
                    self._frame_queue.get_nowait()
                except queue.Empty:
                    break

            try:
                print(f"[{self.camera.hostname}] conectando RTSP...")
                self.error = "conectando..."
                self.connecting_since = time.time()
                self._proc = self._spawn()
                assert self._proc.stdout is not None
                stamps: list[float] = []
                got_frame = False

                def _reader() -> None:
                    try:
                        while not self._stop.is_set() and not self._force_reconnect.is_set():
                            raw = self._proc.stdout.read(frame_bytes) if self._proc and self._proc.stdout else b""
                            if not raw or len(raw) < frame_bytes:
                                self._frame_queue.put(None)
                                return
                            try:
                                self._frame_queue.put(raw, timeout=1)
                            except queue.Full:
                                try:
                                    self._frame_queue.get_nowait()
                                except queue.Empty:
                                    pass
                                try:
                                    self._frame_queue.put_nowait(raw)
                                except queue.Full:
                                    pass
                    except Exception:
                        try:
                            self._frame_queue.put(None)
                        except Exception:
                            pass

                self._reader = threading.Thread(target=_reader, daemon=True)
                self._reader.start()

                while not self._stop.is_set() and not self._force_reconnect.is_set():
                    # Timeout de primeira conexao / frame
                    if not got_frame and self.connecting_since:
                        waited = time.time() - self.connecting_since
                        if waited > CONNECT_TIMEOUT_S:
                            self.error = f"timeout conexao ({CONNECT_TIMEOUT_S:.0f}s)"
                            print(f"[{self.camera.hostname}] {self.error}")
                            break

                    try:
                        raw = self._frame_queue.get(timeout=0.5)
                    except queue.Empty:
                        continue

                    if raw is None:
                        code = self._proc.poll() if self._proc else None
                        self.error = (
                            f"stream interrompido (ffmpeg exit {code})"
                            if code not in (None, 0)
                            else "stream interrompido"
                        )
                        break

                    img = np.frombuffer(raw, dtype=np.uint8).reshape((CELL_H, CELL_W, 3)).copy()
                    now = time.time()
                    stamps.append(now)
                    stamps = [t for t in stamps if now - t < 1.0]
                    with self.lock:
                        self.frame = img
                        self.fps = float(len(stamps))
                        self.last_frame_at = now
                        self.error = None
                    if not got_frame:
                        got_frame = True
                        self.connecting_since = 0.0
                        self._backoff = RECONNECT_BASE
                        print(f"[{self.camera.hostname}] stream OK")

                self._force_reconnect.set()
                self._kill_proc()
                if self._reader:
                    self._reader.join(timeout=2)
                    self._reader = None
            except Exception as exc:
                self.error = str(exc)

            if self._stop.is_set():
                break

            self.reconnects += 1
            wait = self._backoff
            self.error = f"reconectando em {wait:.0f}s... (#{self.reconnects})"
            print(f"[{self.camera.hostname}] {self.error}")
            end = time.time() + wait
            while time.time() < end and not self._stop.is_set():
                time.sleep(0.1)
            self._backoff = min(RECONNECT_MAX, self._backoff * 1.7)


def placeholder(text: str, size: Optional[tuple[int, int]] = None) -> np.ndarray:
    w, h = size or (CELL_W, CELL_H)
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:] = (20, 24, 30)
    cv2.putText(
        img,
        ascii_safe(text),
        (24, h // 2),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.8,
        (160, 170, 180),
        2,
        cv2.LINE_AA,
    )
    return img


def arrow_rects(cell_w: int, cell_h: int) -> dict[str, tuple[int, int, int, int]]:
    """D-pad no canto inferior direito, acima da barra de status."""
    s = ARROW_SIZE
    pad = PTZ_PAD
    cluster_w = s * 3 + pad * 2
    cluster_h = s * 3 + pad * 2
    origin_x = cell_w - PTZ_MARGIN - cluster_w
    origin_y = cell_h - STATUS_BAR_H - PTZ_MARGIN - cluster_h
    cx = origin_x + cluster_w // 2
    cy = origin_y + cluster_h // 2
    return {
        "up": (cx - s // 2, cy - s - pad - s // 2, cx + s // 2, cy - pad - s // 2),
        "down": (cx - s // 2, cy + pad + s // 2, cx + s // 2, cy + s + pad + s // 2),
        "left": (cx - s - pad - s // 2, cy - s // 2, cx - pad - s // 2, cy + s // 2),
        "right": (cx + pad + s // 2, cy - s // 2, cx + s + pad + s // 2, cy + s // 2),
    }


def draw_arrow_button(img: np.ndarray, rect: tuple[int, int, int, int], direction: str, active: bool) -> None:
    x1, y1, x2, y2 = rect
    fill = (50, 120, 100) if active else (35, 45, 55)
    border = (120, 240, 220) if active else (140, 160, 170)
    alpha = PTZ_ALPHA_ACTIVE if active else PTZ_ALPHA

    overlay = img.copy()
    cv2.rectangle(overlay, (x1, y1), (x2, y2), fill, -1)
    cv2.rectangle(overlay, (x1, y1), (x2, y2), border, 1)
    cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
    size = 9
    if direction == "up":
        pts = np.array([[cx, cy - size], [cx - size, cy + size // 2], [cx + size, cy + size // 2]])
    elif direction == "down":
        pts = np.array([[cx, cy + size], [cx - size, cy - size // 2], [cx + size, cy - size // 2]])
    elif direction == "left":
        pts = np.array([[cx - size, cy], [cx + size // 2, cy - size], [cx + size // 2, cy + size]])
    else:
        pts = np.array([[cx + size, cy], [cx - size // 2, cy - size], [cx - size // 2, cy + size]])
    cv2.fillConvexPoly(overlay, pts, border)
    cv2.addWeighted(overlay, alpha, img, 1.0 - alpha, 0, img)


def draw_overlay(
    frame: np.ndarray,
    title: str,
    fps: float,
    err: Optional[str],
    selected: bool,
    pressed_dir: Optional[str],
    reconnects: int,
) -> np.ndarray:
    out = frame.copy()
    h, w = out.shape[:2]

    if selected:
        cv2.rectangle(out, (2, 2), (w - 3, h - 3), (80, 220, 200), 3)
        for direction, rect in arrow_rects(w, h).items():
            draw_arrow_button(out, rect, direction, active=(pressed_dir == direction))

    cv2.rectangle(out, (0, h - STATUS_BAR_H), (w, h), (0, 0, 0), -1)
    status = f"{fps:.0f} fps"
    if reconnects:
        status += f"  |  reconn {reconnects}"
    if err:
        soft = err.lower().startswith(("conectando", "reconectando", "timeout"))
        label = f"{title}  |  {err}" if soft else f"{title}  |  ERRO"
    else:
        label = f"{title}  |  {status}"
    cv2.putText(
        out,
        ascii_safe(label)[:90],
        (12, h - 14),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (80, 220, 200),
        2,
        cv2.LINE_AA,
    )
    if err and not err.lower().startswith(("conectando", "reconectando")):
        cv2.putText(
            out,
            ascii_safe(err)[:70],
            (12, 36),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (80, 80, 230),
            2,
            cv2.LINE_AA,
        )
    return out


def hit_arrow(local_x: int, local_y: int, cell_w: int, cell_h: int) -> Optional[str]:
    for direction, (x1, y1, x2, y2) in arrow_rects(cell_w, cell_h).items():
        if x1 <= local_x <= x2 and y1 <= local_y <= y2:
            return direction
    return None


class MonitorApp:
    def __init__(self, cameras: list[CameraInfo], ffmpeg: str):
        self.cameras = cameras
        self.ffmpeg = ffmpeg
        self.workers: list[Optional[RtspWorker]] = [None] * SLOT_COUNT
        self.selected: Optional[int] = None
        self.solo: Optional[int] = None
        self.pressed_dir: Optional[str] = None
        self.window_fullscreen = False
        self._last_click_ts = 0.0
        self._workers_lock = threading.Lock()
        self._discovering = False
        self._last_discover_at = time.time()
        self._discover_status = ""
        self.recorder = RecordingManager(ffmpeg)
        self.live = True
        self.playing = False
        self.playhead = time.time()
        self._play_origin_media = 0.0
        self._play_origin_wall = 0.0
        self._timeline_drag = False
        self._control_layout = None
        self._playback: dict[str, FilePlaybackWorker] = {}
        self._timeline_range = (time.time() - 3600, time.time())
        self.start_workers(cameras)

    def start_workers(self, cameras: list[CameraInfo]) -> None:
        self.stop_workers()
        with self._workers_lock:
            self.workers = [None] * SLOT_COUNT
        for i, cam in enumerate(cameras[:SLOT_COUNT]):
            self.attach_camera(i, cam)
            if i < min(len(cameras), SLOT_COUNT) - 1:
                time.sleep(CONNECT_STAGGER_S)

    def stop_workers(self) -> None:
        for pb in list(self._playback.values()):
            pb.stop()
        self._playback.clear()
        with self._workers_lock:
            current = list(self.workers)
            self.workers = [None] * SLOT_COUNT
        for w in current:
            if w:
                self.recorder.stop_camera(w.camera.hostname)
                w.stop()
        for w in current:
            if w:
                w.join(timeout=3)

    def attach_camera(self, slot: int, cam: CameraInfo) -> bool:
        with self._workers_lock:
            if slot < 0 or slot >= SLOT_COUNT or self.workers[slot] is not None:
                return False
            for w in self.workers:
                if w and w.camera.hostname == cam.hostname:
                    return False
            worker = RtspWorker(cam, self.ffmpeg)
            worker.start()
            self.workers[slot] = worker
            if not any(c.hostname == cam.hostname for c in self.cameras):
                self.cameras.append(cam)
        self.recorder.start_camera(cam.hostname, normalize_rtsp_url(cam.stream_uri))
        print(f"Slot {slot + 1}: {cam.label}")
        return True

    def connected_hosts(self) -> set[str]:
        with self._workers_lock:
            return {w.camera.hostname for w in self.workers if w}

    def empty_slots(self) -> list[int]:
        with self._workers_lock:
            return [i for i, w in enumerate(self.workers) if w is None]

    def maybe_discover_fill(self) -> None:
        if self._discovering:
            return
        if not self.empty_slots():
            self._discover_status = ""
            return
        now = time.time()
        if self._last_discover_at and (now - self._last_discover_at) < DISCOVER_INTERVAL_S:
            remaining = int(DISCOVER_INTERVAL_S - (now - self._last_discover_at))
            self._discover_status = f"proximo scan em {max(0, remaining)}s"
            return
        self._last_discover_at = now
        self._discover_status = "procurando novas cameras..."
        threading.Thread(target=self._discover_fill_worker, daemon=True).start()

    def _discover_fill_worker(self) -> None:
        self._discovering = True
        try:
            print("Discovery periodico (preencher slots vazios)...")
            found = discover_cameras()
            known = self.connected_hosts()
            newcomers = [c for c in found if c.hostname not in known]
            if not newcomers:
                print("Nenhuma camera nova encontrada.")
                self._discover_status = "nenhuma camera nova"
                return
            for cam in newcomers:
                empties = self.empty_slots()
                if not empties:
                    break
                self.attach_camera(empties[0], cam)
                time.sleep(CONNECT_STAGGER_S)
            self._discover_status = ""
        except Exception as exc:
            print(f"Discovery periodico falhou: {exc}")
            self._discover_status = "falha no scan"
        finally:
            self._discovering = False

    def cell_geom(self, slot: int) -> tuple[int, int, int, int]:
        """origin_x, origin_y, cell_w, cell_h no mosaico atual."""
        if self.solo is not None:
            return 0, 0, CELL_W * GRID_COLS, CELL_H * GRID_ROWS
        col = slot % GRID_COLS
        row = slot // GRID_COLS
        return col * CELL_W, row * CELL_H, CELL_W, CELL_H

    def slot_at(self, x: int, y: int) -> Optional[int]:
        if self.solo is not None:
            return self.solo
        if x < 0 or y < 0 or x >= CELL_W * GRID_COLS or y >= CELL_H * GRID_ROWS:
            return None
        col = 0 if x < CELL_W else 1
        row = 0 if y < CELL_H else 1
        return row * GRID_COLS + col

    def render_cell(self, slot: int, target_w: int, target_h: int) -> np.ndarray:
        with self._workers_lock:
            w = self.workers[slot] if slot < len(self.workers) else None

        if w is None:
            msg = f"Slot {slot + 1}"
            if self._discover_status:
                msg = f"Slot {slot + 1} - {self._discover_status}"
            return placeholder(msg, (target_w, target_h))

        frame = None
        fps = 0.0
        err = None
        reconnects = 0

        if self.live:
            with w.lock:
                frame = None if w.frame is None else w.frame.copy()
                fps = w.fps
                err = w.error
                reconnects = w.reconnects
            if frame is None:
                frame = placeholder(f"Conectando {w.label}...")
        else:
            pb = self._ensure_playback(w.camera.hostname)
            with pb.lock:
                frame = None if pb.frame is None else pb.frame.copy()
                err = pb.error
            fps = 0.0
            if frame is None:
                frame = placeholder(f"Sem gravacao {w.label}")

        if frame.shape[1] != target_w or frame.shape[0] != target_h:
            frame = cv2.resize(frame, (target_w, target_h), interpolation=cv2.INTER_LINEAR)

        return draw_overlay(
            frame,
            w.label,
            fps,
            err,
            selected=(self.selected == slot),
            pressed_dir=self.pressed_dir if self.selected == slot else None,
            reconnects=reconnects,
        )

    def _ensure_playback(self, hostname: str) -> FilePlaybackWorker:
        pb = self._playback.get(hostname)
        if pb is None:
            pb = FilePlaybackWorker(hostname, self.ffmpeg, CELL_W, CELL_H)
            pb.start()
            self._playback[hostname] = pb
        return pb

    def enter_playback(self, ts: Optional[float] = None) -> None:
        self.live = False
        if ts is None:
            t0, t1 = recordings_span()
            ts = min(t1, max(t0, self.playhead))
        self.playhead = ts
        self.playing = False
        self._play_origin_media = ts
        self._play_origin_wall = time.time()
        with self._workers_lock:
            hosts = [w.camera.hostname for w in self.workers if w]
        for host in hosts:
            pb = self._ensure_playback(host)
            pb.set_playing(False)
            pb.seek(ts)

    def go_live(self) -> None:
        self.live = True
        self.playing = False
        for pb in self._playback.values():
            pb.set_playing(False)
        self.playhead = time.time()
        print("AO VIVO")

    def set_playing(self, playing: bool) -> None:
        if self.live:
            self.enter_playback(self.playhead)
        self.playing = playing
        if playing:
            self._play_origin_media = self.playhead
            self._play_origin_wall = time.time()
        for pb in self._playback.values():
            pb.set_playing(playing)
            if playing:
                pb.seek(self.playhead)

    def jump(self, delta: float) -> None:
        if self.live:
            self.enter_playback(time.time() + delta if delta < 0 else time.time() - 60)
        t0, t1 = recordings_span()
        self.playhead = min(t1, max(t0, self.playhead + delta))
        if self.playing:
            self._play_origin_media = self.playhead
            self._play_origin_wall = time.time()
        for pb in self._playback.values():
            pb.set_playing(self.playing)
            pb.seek(self.playhead)

    def build_frame(self) -> np.ndarray:
        if self.solo is not None:
            mosaic = self.render_cell(self.solo, MOSAIC_W, MOSAIC_H)
        else:
            cells = [self.render_cell(i, CELL_W, CELL_H) for i in range(SLOT_COUNT)]
            mosaic = np.vstack([np.hstack(cells[0:2]), np.hstack(cells[2:4])])

        canvas = np.zeros((MOSAIC_H + TIMELINE_H, MOSAIC_W, 3), dtype=np.uint8)
        canvas[:MOSAIC_H, :MOSAIC_W] = mosaic

        hours = float(self.recorder.cfg.get("timeline_hours", 24))
        t0, t1 = recordings_span()
        # Fim = agora (ou ultimo segmento); inicio = gravacao mais antiga (sem ir antes)
        view_t1 = max(t1, time.time())
        view_t0 = t0
        # Se o historico for enorme, limita a janela visivel mantendo o fim em "agora"
        max_span = max(60.0, hours * 3600)
        if view_t1 - view_t0 > max_span:
            view_t0 = view_t1 - max_span
            # Nunca antes da gravacao mais antiga
            view_t0 = max(view_t0, t0)
        if self.live:
            self.playhead = view_t1

        self._control_layout = draw_control_bar(
            canvas,
            MOSAIC_H,
            view_t0,
            view_t1,
            self.playhead,
            self.live,
            self.playing,
            self.recorder.usage_gb(),
            self.recorder.max_gb,
        )
        # guarda range atual para hit-test
        self._timeline_range = (view_t0, view_t1)
        return canvas

    def tick_playback(self) -> None:
        if self.live or not self.playing:
            return
        # 1 segundo de midia por 1 segundo real
        self.playhead = self._play_origin_media + (time.time() - self._play_origin_wall)
        _, t1 = recordings_span()
        if self.playhead >= t1 - 0.2:
            self.playhead = t1
            self.playing = False
            for pb in self._playback.values():
                pb.set_playing(False)

    def watchdog(self) -> None:
        now = time.time()
        with self._workers_lock:
            workers = [w for w in self.workers if w]
        for w in workers:
            if w.last_frame_at:
                if (now - w.last_frame_at) > STALE_SECONDS and not w._force_reconnect.is_set():
                    print(f"[{w.camera.hostname}] frame stale > {STALE_SECONDS:.0f}s")
                    w.request_reconnect("sinal perdido")
                continue
            # Sem frame ainda: timeout de conexao inicial
            if w.connecting_since and (now - w.connecting_since) > CONNECT_TIMEOUT_S:
                if not w._force_reconnect.is_set():
                    print(f"[{w.camera.hostname}] timeout conexao inicial")
                    w.request_reconnect("timeout conexao")

    def move_ptz(self, direction: str) -> None:
        if self.selected is None:
            return
        with self._workers_lock:
            w = self.workers[self.selected] if self.selected < len(self.workers) else None
        if not w:
            return
        self.pressed_dir = direction
        ptz_async("move", w.camera, direction)

    def stop_ptz(self) -> None:
        if self.selected is None:
            self.pressed_dir = None
            return
        with self._workers_lock:
            w = self.workers[self.selected] if self.selected < len(self.workers) else None
        self.pressed_dir = None
        if w:
            ptz_async("stop", w.camera)

    def on_mouse(self, event: int, x: int, y: int, flags: int, _param) -> None:
        lay = self._control_layout

        if event == cv2.EVENT_LBUTTONUP:
            self._timeline_drag = False
            if self.pressed_dir:
                self.stop_ptz()
            return

        if lay and y >= MOSAIC_H:
            action = hit_controls(lay, x, y)
            if event == cv2.EVENT_LBUTTONDOWN:
                if action == "timeline":
                    self._timeline_drag = True
                    t0, t1 = self._timeline_range
                    self.enter_playback(timeline_ts(lay, x, t0, t1))
                elif action == "live":
                    self.go_live()
                elif action == "play":
                    if self.live:
                        self.enter_playback(self.playhead)
                        self.set_playing(True)
                    else:
                        self.set_playing(not self.playing)
                elif action == "stop":
                    self.playing = False
                    for pb in self._playback.values():
                        pb.set_playing(False)
                    if not self.live:
                        self.enter_playback(self.playhead)
                elif action == "prev":
                    self.jump(-60)
                elif action == "next":
                    self.jump(60)
                elif action == "step_back":
                    self.jump(-5)
                elif action == "step_fwd":
                    self.jump(5)
                return
            if event == cv2.EVENT_MOUSEMOVE and self._timeline_drag and (flags & cv2.EVENT_FLAG_LBUTTON):
                t0, t1 = self._timeline_range
                self.enter_playback(timeline_ts(lay, x, t0, t1))
            return

        slot = self.slot_at(x, y)
        if slot is None:
            return

        ox, oy, cw, ch = self.cell_geom(slot)
        local_x, local_y = x - ox, y - oy

        if event == cv2.EVENT_LBUTTONDBLCLK:
            if self.solo == slot:
                self.solo = None
                print("Grid 2x2")
            else:
                self.solo = slot
                self.selected = slot
                print(f"Solo slot {slot + 1}")
            self.pressed_dir = None
            return

        if event == cv2.EVENT_LBUTTONDOWN:
            self.selected = slot
            arrow = hit_arrow(local_x, local_y, cw, ch)
            if arrow:
                self.move_ptz(arrow)
            else:
                print(f"Selecionada: slot {slot + 1}")
            return

    def on_key(self, key: int) -> bool:
        """Retorna False para sair."""
        if key in (27, ord("q"), ord("Q")):
            return False
        if key in (ord("f"), ord("F")):
            self.window_fullscreen = not self.window_fullscreen
            cv2.setWindowProperty(
                WINDOW,
                cv2.WND_PROP_FULLSCREEN,
                cv2.WINDOW_FULLSCREEN if self.window_fullscreen else cv2.WINDOW_NORMAL,
            )
        if key in (ord("r"), ord("R")):
            print("Redescobrindo...")
            cams = discover_cameras()
            self.cameras = cams
            self.selected = None
            self.solo = None
            self._last_discover_at = time.time()
            self.start_workers(cams)
        # Setas do teclado
        if key == 0 or key == 255:
            return True
        # OpenCV special keys (waitKey): arrows often come as 0 then code on Windows via waitKeyEx
        return True

    def on_key_ex(self, key: int) -> None:
        mapping = {
            2490368: "up",  # waitKeyEx up
            2621440: "down",
            2424832: "left",
            2555904: "right",
        }
        direction = mapping.get(key)
        if direction:
            if self.selected is None:
                # seleciona primeiro slot ocupado
                for i, w in enumerate(self.workers):
                    if w:
                        self.selected = i
                        break
            self.move_ptz(direction)
            # nudge: para após pequeno delay em thread
            def _stop_later() -> None:
                time.sleep(0.35)
                self.stop_ptz()

            threading.Thread(target=_stop_later, daemon=True).start()


def main() -> int:
    try:
        ffmpeg = find_ffmpeg()
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1

    print(f"FFmpeg: {ffmpeg}")
    cameras = discover_cameras()
    if not cameras:
        print("Nenhuma câmera com stream RTSP.", file=sys.stderr)
        return 1

    app = MonitorApp(cameras, ffmpeg)
    cv2.namedWindow(WINDOW, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(WINDOW, MOSAIC_W, MOSAIC_H + TIMELINE_H)
    cv2.setMouseCallback(WINDOW, app.on_mouse)

    try:
        while True:
            try:
                if cv2.getWindowProperty(WINDOW, cv2.WND_PROP_VISIBLE) < 1:
                    break
            except cv2.error:
                break

            app.watchdog()
            app.maybe_discover_fill()
            app.tick_playback()
            frame = app.build_frame()
            cv2.imshow(WINDOW, frame)
            key = cv2.waitKeyEx(1)
            if key == -1:
                continue
            low = key & 0xFF
            if low in (27, ord("q"), ord("Q")):
                break
            if not app.on_key(low):
                break
            if key in (2490368, 2621440, 2424832, 2555904):
                app.on_key_ex(key)
    finally:
        app.stop_workers()
        app.recorder.stop_all()
        cv2.destroyAllWindows()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
