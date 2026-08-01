"""
Barra inferior: timeline + controles de playback (prototipo).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

import cv2
import numpy as np

TIMELINE_H = 108
PAD = 14


def ascii_safe(text: str) -> str:
    return str(text).encode("ascii", "replace").decode("ascii")


@dataclass
class ControlLayout:
    mosaic_h: int
    width: int
    timeline: tuple[int, int, int, int]  # x1,y1,x2,y2
    buttons: dict[str, tuple[int, int, int, int]]
    live_btn: tuple[int, int, int, int]
    info_xy: tuple[int, int]


def layout_for(width: int, mosaic_h: int) -> ControlLayout:
    y0 = mosaic_h
    tx1, ty1 = PAD, y0 + 12
    tx2, ty2 = width - PAD, y0 + 28
    # pill de controles
    bw, bh = 320, 40
    bx1 = width // 2 - bw // 2 - 70
    by1 = y0 + 48
    bx2, by2 = bx1 + bw, by1 + bh
    names = ["prev", "step_back", "play", "step_fwd", "next", "stop"]
    buttons = {}
    slot_w = bw // len(names)
    for i, name in enumerate(names):
        x1 = bx1 + i * slot_w + 6
        x2 = bx1 + (i + 1) * slot_w - 6
        buttons[name] = (x1, by1 + 4, x2, by2 - 4)

    live = (bx2 + 16, by1, bx2 + 16 + 110, by2)
    return ControlLayout(
        mosaic_h=mosaic_h,
        width=width,
        timeline=(tx1, ty1, tx2, ty2),
        buttons=buttons,
        live_btn=live,
        info_xy=(PAD, y0 + 88),
    )


def _draw_icon(img: np.ndarray, name: str, rect: tuple[int, int, int, int], active: bool) -> None:
    x1, y1, x2, y2 = rect
    cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
    color = (240, 240, 240) if not active else (80, 230, 210)
    if name == "play":
        cv2.circle(img, (cx, cy), 14, color, 2)
        pts = np.array([[cx - 4, cy - 8], [cx - 4, cy + 8], [cx + 9, cy]], np.int32)
        cv2.fillConvexPoly(img, pts, color)
    elif name == "stop":
        cv2.rectangle(img, (cx - 7, cy - 7), (cx + 7, cy + 7), color, -1)
    elif name == "prev":
        cv2.line(img, (cx + 8, cy - 8), (cx - 2, cy), color, 2)
        cv2.line(img, (cx + 8, cy + 8), (cx - 2, cy), color, 2)
        cv2.line(img, (cx - 8, cy - 8), (cx - 8, cy + 8), color, 2)
    elif name == "next":
        cv2.line(img, (cx - 8, cy - 8), (cx + 2, cy), color, 2)
        cv2.line(img, (cx - 8, cy + 8), (cx + 2, cy), color, 2)
        cv2.line(img, (cx + 8, cy - 8), (cx + 8, cy + 8), color, 2)
    elif name == "step_back":
        cv2.line(img, (cx + 6, cy - 7), (cx - 4, cy), color, 2)
        cv2.line(img, (cx + 6, cy + 7), (cx - 4, cy), color, 2)
        cv2.line(img, (cx - 7, cy - 7), (cx - 7, cy + 7), color, 2)
    elif name == "step_fwd":
        cv2.line(img, (cx - 6, cy - 7), (cx + 4, cy), color, 2)
        cv2.line(img, (cx - 6, cy + 7), (cx + 4, cy), color, 2)
        cv2.line(img, (cx + 7, cy - 7), (cx + 7, cy + 7), color, 2)


def draw_control_bar(
    frame: np.ndarray,
    mosaic_h: int,
    t0: float,
    t1: float,
    playhead: float,
    live: bool,
    playing: bool,
    usage_gb: float,
    max_gb: float,
) -> ControlLayout:
    h, w = frame.shape[:2]
    lay = layout_for(w, mosaic_h)

    # fundo
    frame[mosaic_h:h, :] = (32, 34, 38)

    # timeline track
    x1, y1, x2, y2 = lay.timeline
    cv2.rectangle(frame, (x1, y1), (x2, y2), (70, 74, 80), -1)
    span = max(1.0, t1 - t0)
    ratio = min(1.0, max(0.0, (playhead - t0) / span))
    kx = int(x1 + ratio * (x2 - x1))
    cy = (y1 + y2) // 2
    cv2.line(frame, (x1, cy), (kx, cy), (160, 170, 180), 2)
    cv2.circle(frame, (kx, cy), 7, (230, 230, 230), -1)

    # pill controles
    bx1 = min(r[0] for r in lay.buttons.values()) - 10
    by1 = min(r[1] for r in lay.buttons.values()) - 6
    bx2 = max(r[2] for r in lay.buttons.values()) + 10
    by2 = max(r[3] for r in lay.buttons.values()) + 6
    cv2.rectangle(frame, (bx1, by1), (bx2, by2), (55, 58, 64), -1)
    cv2.rectangle(frame, (bx1, by1), (bx2, by2), (90, 94, 100), 1)

    for name, rect in lay.buttons.items():
        active = (name == "play" and playing and not live) or (name == "stop" and not playing and not live)
        _draw_icon(frame, name, rect, active=active)

    # AO VIVO
    lx1, ly1, lx2, ly2 = lay.live_btn
    fill = (210, 210, 210) if live else (60, 64, 70)
    fg = (20, 20, 20) if live else (220, 220, 220)
    cv2.rectangle(frame, (lx1, ly1), (lx2, ly2), fill, -1)
    cv2.rectangle(frame, (lx1, ly1), (lx2, ly2), (10, 10, 10), 1)
    cv2.putText(frame, "AO VIVO", (lx1 + 18, ly1 + 27), cv2.FONT_HERSHEY_SIMPLEX, 0.55, fg, 2, cv2.LINE_AA)

    # info
    ph = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(playhead))
    mode = "LIVE" if live else ("PLAY" if playing else "PAUSE")
    info = f"{mode}  |  {ph}  |  disco {usage_gb:.1f}/{max_gb:.0f} GB"
    cv2.putText(frame, ascii_safe(info), lay.info_xy, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (170, 175, 180), 1, cv2.LINE_AA)
    return lay


def hit_controls(lay: ControlLayout, x: int, y: int) -> Optional[str]:
    if y < lay.mosaic_h:
        return None
    tx1, ty1, tx2, ty2 = lay.timeline
    if tx1 <= x <= tx2 and ty1 - 8 <= y <= ty2 + 8:
        return "timeline"
    for name, (x1, y1, x2, y2) in lay.buttons.items():
        if x1 <= x <= x2 and y1 <= y <= y2:
            return name
    lx1, ly1, lx2, ly2 = lay.live_btn
    if lx1 <= x <= lx2 and ly1 <= y <= ly2:
        return "live"
    return None


def timeline_ts(lay: ControlLayout, x: int, t0: float, t1: float) -> float:
    x1, _, x2, _ = lay.timeline
    ratio = min(1.0, max(0.0, (x - x1) / max(1, x2 - x1)))
    return t0 + ratio * (t1 - t0)
