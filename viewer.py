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
from audio import AudioPlayer
from playback import FilePlaybackWorker
from recorder import (
    RECORDINGS_DIR,
    RecordingManager,
    audio_udp_port,
    find_segment_at,
    host_dir,
    recording_coverage,
    recordings_span,
)

ROOT = Path(__file__).resolve().parent
CELL_W, CELL_H = 960, 540
GRID_COLS, GRID_ROWS = 2, 2
SLOT_COUNT = GRID_COLS * GRID_ROWS
MOSAIC_W = CELL_W * GRID_COLS
MOSAIC_H = CELL_H * GRID_ROWS
WINDOW = "ONVIF Monitor"
ARROW_SIZE = 34
SPEAKER_SIZE = 36
STALE_SECONDS = 12.0
RECONNECT_BASE = 1.5
RECONNECT_MAX = 15.0
CONNECT_STAGGER_S = 2.0
DISCOVER_INTERVAL_S = 30.0
CONNECT_TIMEOUT_S = 25.0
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
    sub_stream_uri: Optional[str] = None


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
    """Mantem '&' literal — %26 quebra o path em varias cameras XM/ICSee."""
    if not url:
        return url
    return url.strip().replace("%26", "&")


def rtsp_url_candidates(main_uri: str, sub_uri: Optional[str] = None) -> list[str]:
    """
    XM/ICSee: main (stream=0) costuma aceitar so 1 cliente.
    Se o celular/ICSee ja estiver no main, FFmpeg recebe 'Operation not permitted'.
    Sempre tenta main e depois sub (stream=1).
    """
    main = normalize_rtsp_url(main_uri)
    out: list[str] = []
    for u in (main, normalize_rtsp_url(sub_uri or "")):
        if u and u not in out:
            out.append(u)
    if "stream=0" in main:
        alt = main.replace("stream=0", "stream=1", 1)
        if alt not in out:
            out.append(alt)
    elif "stream=1" in main:
        alt = main.replace("stream=1", "stream=0", 1)
        if alt not in out:
            out.insert(0, alt)
    return out or [main]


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
                sub_stream_uri=d.get("subStreamUri"),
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
    """
    Um unico FFmpeg por camera:
      - grava MKV (-c copy, com audio)
      - preview rawvideo na stdout
      - audio PCM em UDP local (para o botao de alto-falante)
    """

    def __init__(self, camera: CameraInfo, ffmpeg: str, segment_seconds: int = 21600, segment_max_bytes: int = 1024 * 1024 * 1024):
        super().__init__(daemon=True)
        self.camera = camera
        self.label = camera.label
        self._url_candidates = rtsp_url_candidates(camera.stream_uri, camera.sub_stream_uri)
        self._url_index = 0
        self.rtsp_url = self._url_candidates[0]
        self.ffmpeg = ffmpeg
        self.segment_seconds = max(60, int(segment_seconds))
        self.segment_max_bytes = max(64 * 1024 * 1024, int(segment_max_bytes))
        self.audio_port = audio_udp_port(camera.hostname)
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
        self._stderr_thread: Optional[threading.Thread] = None
        self._last_stderr = ""
        self._frame_queue: queue.Queue = queue.Queue(maxsize=2)
        self._quick_failover = False

    def _pick_url(self) -> str:
        self.rtsp_url = self._url_candidates[self._url_index % len(self._url_candidates)]
        return self.rtsp_url

    def _advance_url(self, reason: str) -> None:
        if len(self._url_candidates) < 2:
            return
        self._url_index = (self._url_index + 1) % len(self._url_candidates)
        nxt = self._url_candidates[self._url_index]
        kind = "sub" if "stream=1" in nxt else "main"
        print(f"[{self.camera.hostname}] trocando RTSP ({reason}) -> {kind}")
        self._quick_failover = True

    def stop(self) -> None:
        self._stop.set()
        self._kill_proc()

    def request_reconnect(self, reason: str = "watchdog") -> None:
        self.error = f"reconectando ({reason})..."
        self.connecting_since = 0.0
        # Zera para o watchdog nao matar a proxima tentativa com timestamp antigo
        self.last_frame_at = 0.0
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
        self._proc = None

    def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        chunks: list[str] = []
        try:
            for line in self._proc.stderr:
                text = line.decode("utf-8", "replace").strip()
                if text:
                    chunks.append(text)
                    if len(chunks) > 12:
                        chunks = chunks[-12:]
                    self._last_stderr = " | ".join(chunks)
        except Exception:
            pass

    def _spawn(self) -> subprocess.Popen:
        out_dir = host_dir(self.camera.hostname)
        pattern = str(out_dir / "%Y%m%d_%H%M%S.mkv")
        url = self._pick_url()
        # 1 conexao RTSP: grava + preview + audio UDP
        cmd = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-rtsp_transport",
            "tcp",
            "-rtsp_flags",
            "prefer_tcp",
            "-fflags",
            "+nobuffer+genpts+discardcorrupt",
            "-flags",
            "low_delay",
            "-err_detect",
            "ignore_err",
            "-analyzeduration",
            "2000000",
            "-probesize",
            "2000000",
            "-i",
            url,
            # saida 1: gravacao leve
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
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
            "-avoid_negative_ts",
            "make_zero",
            pattern,
            # saida 2: preview
            "-map",
            "0:v:0",
            "-an",
            "-vf",
            f"scale={CELL_W}:{CELL_H}:flags=fast_bilinear",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "pipe:1",
            # saida 3: audio local
            "-map",
            "0:a:0?",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "s16le",
            f"udp://127.0.0.1:{self.audio_port}",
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
            self._force_reconnect.clear()
            self._last_stderr = ""
            self.last_frame_at = 0.0
            while not self._frame_queue.empty():
                try:
                    self._frame_queue.get_nowait()
                except queue.Empty:
                    break

            try:
                url = self._pick_url()
                kind = "sub" if "stream=1" in url else "main"
                print(
                    f"[{self.camera.hostname}] conectando RTSP {kind} "
                    f"(view+rec+audio udp:{self.audio_port})..."
                )
                self.error = f"conectando ({kind})..."
                self.connecting_since = time.time()
                self.last_frame_at = 0.0
                self._proc = self._spawn()
                assert self._proc.stdout is not None
                self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
                self._stderr_thread.start()
                stamps: list[float] = []
                got_frame = False
                fail_reason = ""

                def _reader() -> None:
                    try:
                        while not self._stop.is_set() and not self._force_reconnect.is_set():
                            raw = (
                                self._proc.stdout.read(frame_bytes)
                                if self._proc and self._proc.stdout
                                else b""
                            )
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
                    if not got_frame and self.connecting_since:
                        if time.time() - self.connecting_since > CONNECT_TIMEOUT_S:
                            self.error = f"timeout conexao ({CONNECT_TIMEOUT_S:.0f}s)"
                            fail_reason = "timeout"
                            print(f"[{self.camera.hostname}] {self.error}")
                            break

                    try:
                        raw = self._frame_queue.get(timeout=0.5)
                    except queue.Empty:
                        continue

                    if raw is None:
                        code = self._proc.poll() if self._proc else None
                        detail = self._last_stderr or f"ffmpeg exit {code}"
                        self.error = detail[:120]
                        fail_reason = detail
                        print(f"[{self.camera.hostname}] stream caiu: {detail[:200]}")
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
                        self._quick_failover = False
                        print(f"[{self.camera.hostname}] stream+rec OK ({kind})")

                was_connecting = not got_frame
                self._force_reconnect.set()
                self._kill_proc()
                if self._reader:
                    self._reader.join(timeout=2)
                    self._reader = None
                if self._stderr_thread:
                    self._stderr_thread.join(timeout=1)
                    self._stderr_thread = None

                if not got_frame and fail_reason:
                    low = fail_reason.lower()
                    if (
                        "operation not permitted" in low
                        or "401" in low
                        or "unauthorized" in low
                        or "timeout" in low
                        or "error opening input" in low
                        or "ffmpeg exit" in low
                    ):
                        self._advance_url(fail_reason.split("|")[0].strip()[:60] or "falha")
                elif got_frame and self.reconnects > 0 and self.reconnects % 8 == 0:
                    # De tempos em tempos tenta o outro stream (main pode ter liberado)
                    self._advance_url("retry alternativo")
            except Exception as exc:
                self.error = str(exc)
                self._advance_url(str(exc)[:60])
                was_connecting = True

            if self._stop.is_set():
                break

            self.reconnects += 1
            # Falha antes do 1o frame: backoff curto; apos ter funcionado: backoff normal
            if self._quick_failover or was_connecting:
                wait = 0.6 if self._quick_failover else min(3.0, self._backoff)
            else:
                wait = self._backoff
            self._quick_failover = False
            self.connecting_since = 0.0
            self.last_frame_at = 0.0
            self.error = f"reconectando em {wait:.0f}s... (#{self.reconnects})"
            print(f"[{self.camera.hostname}] {self.error}")
            end = time.time() + wait
            while time.time() < end and not self._stop.is_set():
                time.sleep(0.1)
            if wait >= self._backoff:
                self._backoff = min(RECONNECT_MAX, self._backoff * 1.7)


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
    cv2.rectangle(img, (x1, y1), (x2, y2), fill, -1)
    cv2.rectangle(img, (x1, y1), (x2, y2), border, 1)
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
    cv2.fillConvexPoly(img, pts, border)


def speaker_rect(cell_w: int, cell_h: int) -> tuple[int, int, int, int]:
    """Botao de alto-falante no canto superior direito."""
    s = SPEAKER_SIZE
    m = 10
    return (cell_w - m - s, m, cell_w - m, m + s)


def draw_speaker_button(img: np.ndarray, rect: tuple[int, int, int, int], on: bool) -> None:
    x1, y1, x2, y2 = rect
    fill = (40, 110, 90) if on else (35, 40, 48)
    border = (100, 230, 200) if on else (120, 130, 140)
    cv2.rectangle(img, (x1, y1), (x2, y2), fill, -1)
    cv2.rectangle(img, (x1, y1), (x2, y2), border, 1)
    cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
    cv2.rectangle(img, (cx - 8, cy - 4), (cx - 3, cy + 4), border, -1)
    pts = np.array([[cx - 3, cy - 4], [cx + 5, cy - 9], [cx + 5, cy + 9], [cx - 3, cy + 4]], np.int32)
    cv2.fillConvexPoly(img, pts, border)
    if on:
        cv2.ellipse(img, (cx + 6, cy), (5, 8), 0, -60, 60, border, 1)
        cv2.ellipse(img, (cx + 6, cy), (9, 12), 0, -60, 60, border, 1)
    else:
        cv2.line(img, (cx - 10, cy - 10), (cx + 10, cy + 10), (80, 80, 220), 2)


def hit_speaker(local_x: int, local_y: int, cell_w: int, cell_h: int) -> bool:
    x1, y1, x2, y2 = speaker_rect(cell_w, cell_h)
    return x1 <= local_x <= x2 and y1 <= local_y <= y2


def draw_overlay(
    frame: np.ndarray,
    title: str,
    fps: float,
    err: Optional[str],
    selected: bool,
    pressed_dir: Optional[str],
    reconnects: int,
    speaker_on: bool = False,
    show_speaker: bool = True,
) -> np.ndarray:
    out = frame.copy()
    h, w = out.shape[:2]

    if selected:
        cv2.rectangle(out, (2, 2), (w - 3, h - 3), (80, 220, 200), 3)
        for direction, rect in arrow_rects(w, h).items():
            draw_arrow_button(out, rect, direction, active=(pressed_dir == direction))

    if show_speaker:
        draw_speaker_button(out, speaker_rect(w, h), on=speaker_on)

    cv2.rectangle(out, (0, h - STATUS_BAR_H), (w, h), (0, 0, 0), -1)
    status = f"{fps:.0f} fps"
    if reconnects:
        status += f"  |  reconn {reconnects}"
    soft = False
    if err:
        soft = err.lower().startswith(
            ("conectando", "reconectando", "timeout", "sem gravacao", "sem gravação")
        )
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
    if err and not soft:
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


def set_windows_cursor(hand: bool) -> None:
    """Cursor padrão Windows; mão (IDC_HAND) sobre elementos clicáveis."""
    try:
        import ctypes

        IDC_ARROW = 32512
        IDC_HAND = 32649
        cursor = ctypes.windll.user32.LoadCursorW(0, IDC_HAND if hand else IDC_ARROW)
        ctypes.windll.user32.SetCursor(cursor)
    except Exception:
        pass


def maximize_window(title: str) -> None:
    """Maximiza a janela OpenCV no Windows (SW_MAXIMIZE)."""
    try:
        import ctypes

        hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
    except Exception:
        pass


def letterbox_frame(
    frame: np.ndarray, win_w: int, win_h: int
) -> tuple[np.ndarray, int, int, float]:
    """
    Encaixa o frame na janela sem distorcer (barras laterais/superior).
    Retorna (canvas, offset_x, offset_y, scale).
    """
    fh, fw = frame.shape[:2]
    if win_w <= 0 or win_h <= 0:
        return frame, 0, 0, 1.0
    scale = min(win_w / fw, win_h / fh)
    nw = max(1, int(round(fw * scale)))
    nh = max(1, int(round(fh * scale)))
    resized = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
    canvas = np.zeros((win_h, win_w, 3), dtype=np.uint8)
    canvas[:] = (28, 30, 34)
    x0 = (win_w - nw) // 2
    y0 = (win_h - nh) // 2
    canvas[y0 : y0 + nh, x0 : x0 + nw] = resized
    return canvas, x0, y0, scale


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
        self.audio = AudioPlayer(ffmpeg)
        self.live = True
        self.playing = False
        self.playhead = time.time()
        self._play_origin_media = 0.0
        self._play_origin_wall = 0.0
        self._timeline_drag = False
        self._control_layout = None
        self._playback: dict[str, FilePlaybackWorker] = {}
        self._timeline_range = (time.time() - 3600, time.time())
        # Live: alto-falante por camera (padrao desligado). Gravacao sempre com audio.
        self.live_speaker: dict[str, bool] = {}
        self._span_cache = (time.time() - 3600, time.time())
        self._span_cache_at = 0.0
        self._usage_cache = 0.0
        self._usage_cache_at = 0.0
        self._coverage_cache: list[tuple[float, float]] = []
        self._coverage_cache_at = 0.0
        self._coverage_lock = threading.Lock()
        self._coverage_stop = threading.Event()
        self._mouse_xy: tuple[int, int] = (-1, -1)
        # mapeamento mouse: janela letterbox -> coordenadas do frame logico
        self._disp_x0 = 0
        self._disp_y0 = 0
        self._disp_scale = 1.0
        self._frame_w = MOSAIC_W
        self._frame_h = MOSAIC_H + TIMELINE_H
        self._coverage_thread = threading.Thread(target=self._coverage_loop, daemon=True)
        self._coverage_thread.start()
        # Primeira cobertura imediata (evita timeline de 60s “vazia” ate o thread rodar)
        try:
            with self._coverage_lock:
                self._coverage_cache = recording_coverage()
                self._coverage_cache_at = time.time()
        except Exception:
            pass
        self.start_workers(cameras)
        if cameras:
            self.selected = 0

    def _cached_span(self) -> tuple[float, float]:
        """Alinha a janela da timeline com a cobertura (mesma fonte de verdade)."""
        now = time.time()
        # Reusa coverage em cache; se ainda vazio, consulta span leve
        cov = self._cached_coverage()
        if cov:
            t0 = cov[0][0]
            t1 = max(end for _, end in cov)
            self._span_cache = (t0, max(t1, now))
            self._span_cache_at = now
            return self._span_cache
        if now - self._span_cache_at > 2.0:
            self._span_cache = recordings_span()
            self._span_cache_at = now
        return self._span_cache

    def _cached_usage_gb(self) -> float:
        now = time.time()
        if now - self._usage_cache_at > 5.0:
            self._usage_cache = self.recorder.usage_gb()
            self._usage_cache_at = now
        return self._usage_cache

    def _coverage_loop(self) -> None:
        """Atualiza cobertura da timeline em background (não compete com playback)."""
        while not self._coverage_stop.is_set():
            try:
                cov = recording_coverage()
                with self._coverage_lock:
                    self._coverage_cache = cov
                    self._coverage_cache_at = time.time()
            except Exception:
                pass
            self._coverage_stop.wait(15.0)

    def _cached_coverage(self) -> list[tuple[float, float]]:
        with self._coverage_lock:
            return list(self._coverage_cache)

    def set_display_map(self, x0: int, y0: int, scale: float, frame_w: int, frame_h: int) -> None:
        self._disp_x0 = x0
        self._disp_y0 = y0
        self._disp_scale = max(1e-6, scale)
        self._frame_w = frame_w
        self._frame_h = frame_h

    def _map_mouse(self, x: int, y: int) -> Optional[tuple[int, int]]:
        lx = int((x - self._disp_x0) / self._disp_scale)
        ly = int((y - self._disp_y0) / self._disp_scale)
        if lx < 0 or ly < 0 or lx >= self._frame_w or ly >= self._frame_h:
            return None
        return lx, ly

    def open_recordings_dir(self) -> None:
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(RECORDINGS_DIR))  # type: ignore[attr-defined]
            print(f"Abrindo {RECORDINGS_DIR}")
        except Exception as exc:
            print(f"Falha ao abrir recordings: {exc}")

    def _hover_clickable(self, x: int, y: int) -> bool:
        lay = self._control_layout
        if lay and y >= MOSAIC_H:
            return hit_controls(lay, x, y) is not None
        slot = self.slot_at(x, y)
        if slot is None:
            return False
        ox, oy, cw, ch = self.cell_geom(slot)
        lx, ly = x - ox, y - oy
        if hit_speaker(lx, ly, cw, ch):
            return True
        if self.selected == slot and hit_arrow(lx, ly, cw, ch):
            return True
        return False
    def start_workers(self, cameras: list[CameraInfo]) -> None:
        self.stop_workers()
        with self._workers_lock:
            self.workers = [None] * SLOT_COUNT
        for i, cam in enumerate(cameras[:SLOT_COUNT]):
            self.attach_camera(i, cam)
            if i < min(len(cameras), SLOT_COUNT) - 1:
                time.sleep(CONNECT_STAGGER_S)

    def stop_workers(self) -> None:
        self._coverage_stop.set()
        self.audio.stop()
        for pb in list(self._playback.values()):
            pb.stop()
        self._playback.clear()
        with self._workers_lock:
            current = list(self.workers)
            self.workers = [None] * SLOT_COUNT
        for w in current:
            if w:
                w.stop()
        for w in current:
            if w:
                w.join(timeout=3)

    def selected_camera(self) -> Optional[CameraInfo]:
        if self.selected is None:
            return None
        with self._workers_lock:
            w = self.workers[self.selected] if self.selected < len(self.workers) else None
        return w.camera if w else None

    def live_audio_camera(self) -> Optional[CameraInfo]:
        """Camera com alto-falante ligado no live (exclusivo)."""
        with self._workers_lock:
            workers = [w for w in self.workers if w]
        for w in workers:
            if self.live_speaker.get(w.camera.hostname, False):
                return w.camera
        return None

    def toggle_speaker(self, hostname: str) -> None:
        """Liga/desliga audio live da camera. Padrao off; so um ligado por vez."""
        turning_on = not self.live_speaker.get(hostname, False)
        if turning_on:
            # exclusivo: desliga os demais
            for key in list(self.live_speaker.keys()):
                self.live_speaker[key] = False
            self.live_speaker[hostname] = True
            print(f"[audio] live ON {hostname}")
        else:
            self.live_speaker[hostname] = False
            print(f"[audio] live OFF {hostname}")
        self.sync_audio()

    def sync_audio(self) -> None:
        """Live: UDP do pipeline unico se speaker ON. Playback: arquivo."""
        if self.live:
            cam = self.live_audio_camera()
            if not cam:
                self.audio.stop()
                return
            with self._workers_lock:
                worker = next(
                    (w for w in self.workers if w and w.camera.hostname == cam.hostname),
                    None,
                )
            if not worker:
                self.audio.stop()
                return
            self.audio.play_udp(worker.audio_port)
            return

        cam = self.selected_camera()
        if not cam or not self.playing:
            self.audio.stop()
            return
        hit = find_segment_at(cam.hostname, self.playhead)
        if not hit:
            self.audio.stop()
            return
        seg, offset = hit
        self.audio.play_file(str(seg.path), offset)

    def attach_camera(self, slot: int, cam: CameraInfo) -> bool:
        with self._workers_lock:
            if slot < 0 or slot >= SLOT_COUNT or self.workers[slot] is not None:
                return False
            for w in self.workers:
                if w and w.camera.hostname == cam.hostname:
                    return False
            worker = RtspWorker(
                cam,
                self.ffmpeg,
                segment_seconds=self.recorder.segment_seconds,
                segment_max_bytes=self.recorder.segment_max_bytes,
            )
            worker.start()
            self.workers[slot] = worker
            if not any(c.hostname == cam.hostname for c in self.cameras):
                self.cameras.append(cam)
        print(f"Slot {slot + 1}: {cam.label} (rec embutida)")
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
                gap = (err or "").lower().startswith("sem gravacao")
                msg = "sem gravacao neste periodo" if gap or not err else err
                frame = placeholder(msg, (target_w, target_h))
                err = msg if gap or not err else err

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
            speaker_on=self.live_speaker.get(w.camera.hostname, False),
            show_speaker=True,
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
        self.sync_audio()

    def go_live(self) -> None:
        self.live = True
        self.playing = False
        for pb in self._playback.values():
            pb.set_playing(False)
        self.playhead = time.time()
        print("AO VIVO")
        self.sync_audio()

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
        self.sync_audio()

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
        self.sync_audio()

    def build_frame(self) -> np.ndarray:
        if self.solo is not None:
            mosaic = self.render_cell(self.solo, MOSAIC_W, MOSAIC_H)
        else:
            cells = [self.render_cell(i, CELL_W, CELL_H) for i in range(SLOT_COUNT)]
            mosaic = np.vstack([np.hstack(cells[0:2]), np.hstack(cells[2:4])])

        canvas = np.zeros((MOSAIC_H + TIMELINE_H, MOSAIC_W, 3), dtype=np.uint8)
        canvas[:MOSAIC_H, :MOSAIC_W] = mosaic

        # Timeline dinamica: so o periodo com gravacao util (mais antiga -> agora).
        # Sem gravacao: janela curta de 60s. timeline_hours so limita o MAXIMO.
        t0, t1 = self._cached_span()
        now = time.time()
        view_t1 = max(t1, now)
        view_t0 = t0
        if view_t1 <= view_t0:
            view_t0 = view_t1 - 60.0
        hours = float(self.recorder.cfg.get("timeline_hours", 24))
        max_span = max(60.0, hours * 3600)
        if view_t1 - view_t0 > max_span:
            view_t0 = view_t1 - max_span
        if self.live:
            self.playhead = view_t1

        hover_ts = None
        hover_x = None
        mx, my = self._mouse_xy
        if self._control_layout and my >= MOSAIC_H:
            tx1, ty1, tx2, ty2 = self._control_layout.timeline
            if tx1 <= mx <= tx2 and ty1 - 10 <= my <= ty2 + 10:
                hover_ts = timeline_ts(self._control_layout, mx, view_t0, view_t1)
                hover_x = mx

        self._control_layout = draw_control_bar(
            canvas,
            MOSAIC_H,
            view_t0,
            view_t1,
            self.playhead,
            self.live,
            self.playing,
            self._cached_usage_gb(),
            self.recorder.max_gb,
            coverage=self._cached_coverage(),
            hover_ts=hover_ts,
            hover_x=hover_x,
        )
        self._timeline_range = (view_t0, view_t1)
        return canvas

    def tick_playback(self) -> None:
        if self.live or not self.playing:
            return
        self.playhead = self._play_origin_media + (time.time() - self._play_origin_wall)
        _, t1 = self._cached_span()
        if self.playhead >= t1 - 0.2:
            self.playhead = t1
            self.playing = False
            for pb in self._playback.values():
                pb.set_playing(False)
            self.sync_audio()

    def watchdog(self) -> None:
        now = time.time()
        with self._workers_lock:
            workers = [w for w in self.workers if w]
        for w in workers:
            # Durante conexao: so timeout longo — NAO usa last_frame_at antigo
            if w.connecting_since:
                if (now - w.connecting_since) > CONNECT_TIMEOUT_S:
                    if not w._force_reconnect.is_set():
                        print(f"[{w.camera.hostname}] timeout conexao inicial")
                        w.request_reconnect("timeout conexao")
                continue
            if w.last_frame_at:
                if (now - w.last_frame_at) > STALE_SECONDS and not w._force_reconnect.is_set():
                    print(f"[{w.camera.hostname}] frame stale > {STALE_SECONDS:.0f}s")
                    w.request_reconnect("sinal perdido")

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
        mapped = self._map_mouse(x, y)
        if mapped is None:
            if event == cv2.EVENT_MOUSEMOVE:
                set_windows_cursor(False)
            if event == cv2.EVENT_LBUTTONUP:
                self._timeline_drag = False
                if self.pressed_dir:
                    self.stop_ptz()
            return
        x, y = mapped
        lay = self._control_layout
        if event == cv2.EVENT_MOUSEMOVE:
            self._mouse_xy = (x, y)
            set_windows_cursor(self._hover_clickable(x, y))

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
                elif action == "open_dir":
                    self.open_recordings_dir()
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
                    else:
                        self.sync_audio()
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
            # Botao de alto-falante (live listen) — nao troca selecao PTZ
            with self._workers_lock:
                wslot = self.workers[slot] if slot < len(self.workers) else None
            if wslot and hit_speaker(local_x, local_y, cw, ch):
                self.toggle_speaker(wslot.camera.hostname)
                return

            self.selected = slot
            arrow = hit_arrow(local_x, local_y, cw, ch)
            if arrow:
                self.move_ptz(arrow)
            else:
                print(f"Selecionada: slot {slot + 1}")
            # Live audio so muda pelo botao de speaker, nao pela selecao
            if not self.live:
                self.sync_audio()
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
    blank = np.zeros((MOSAIC_H + TIMELINE_H, MOSAIC_W, 3), dtype=np.uint8)
    cv2.imshow(WINDOW, blank)
    cv2.waitKey(1)
    maximize_window(WINDOW)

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
            fh, fw = frame.shape[:2]
            try:
                _x, _y, win_w, win_h = cv2.getWindowImageRect(WINDOW)
            except Exception:
                win_w, win_h = fw, fh
            if win_w < 2 or win_h < 2:
                win_w, win_h = fw, fh
            display, x0, y0, scale = letterbox_frame(frame, win_w, win_h)
            app.set_display_map(x0, y0, scale, fw, fh)
            cv2.imshow(WINDOW, display)
            mx, my = app._mouse_xy
            if mx >= 0:
                set_windows_cursor(app._hover_clickable(mx, my))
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
        app.audio.stop()
        app.stop_workers()
        app.recorder.stop_all()
        cv2.destroyAllWindows()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
