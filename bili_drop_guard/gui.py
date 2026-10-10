from __future__ import annotations

import base64
import ctypes
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
import traceback
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tkinter import ttk
from typing import Callable

try:
    from PIL import Image, ImageDraw, ImageTk
except Exception:  # Pillow 是界面抗锯齿增强；缺失时回退到 Tk 原生绘制。
    Image = ImageDraw = ImageTk = None  # type: ignore[assignment]

from . import __version__
from .bilibili import BilibiliClient, normalize_room_id
from .config import APP_DIR, DEFAULT_ROOM_ID, MAX_CHECK_INTERVAL, MAX_WATCH_THREADS, MIN_CHECK_INTERVAL, AccountProfile, AppConfig, load_config, parse_task_ids, sanitize_config, save_config
from .cookie_capture import CaptureCancelled, capture_bilibili_cookie, open_bilibili_login_page
from .notifier import send_notification
from .sponsor import (
    SPONSOR_PRESET_AMOUNTS,
    SPONSOR_QQ_GROUP,
    SponsorClient,
    SponsorError,
    SponsorOrder,
    SponsorOrderStatus,
    SponsorUnavailable,
    create_checkout_intent_id,
    load_or_create_install_id,
    normalize_amount,
)
from .watcher import LiveWatcher, WatchWorkerStatus
from .multi_account import MultiAccountWatcher, build_account_options, find_duplicate_active_accounts


SOURCE_URL = "https://github.com/taocihei/overwatch-bilibili-drops-guard"
SPONSOR_ORDER_CACHE_TTL_SECONDS = 100 * 60
SPONSOR_ORDER_CACHE_PATH = APP_DIR / "sponsor-orders.json"
SPONSOR_INSTALL_ID_PATH = APP_DIR / "sponsor-install-id"
SPONSOR_ORDER_CACHE_MAX_BYTES = 1024 * 1024
SPONSOR_ORDER_CACHE_MAX_ENTRIES = 16
SPONSOR_ORDER_CACHE_EXPIRY_GUARD_SECONDS = 30
APP_BG = "#f5f7fa"
SURFACE = "#ffffff"
GLASS = "#ffffff"
SOFT_SURFACE = "#f8fafc"
BORDER = "#e2e8f0"
TEXT = "#0f172a"
MUTED = "#64748b"
FAINT = "#94a3b8"
ACCENT = "#2563eb"
ACCENT_ACTIVE = "#1d4ed8"
ACCENT_SOFT = "#eff6ff"
ACCENT_SOFT_ACTIVE = "#dbeafe"
ACCENT_BORDER = "#bfdbfe"
INFO = "#2563eb"
SUCCESS = "#10b981"
SUCCESS_ACTIVE = "#059669"
DANGER = "#ef4444"
DANGER_BG = "#fef2f2"
WARNING_BG = "#fffbeb"
WARNING_BORDER = "#fde68a"
PANEL_SHADOW = "#e8edf5"
FIELD_BG = "#f8fafc"
FIELD_OUTLINE = "#e2e8f0"
BUTTON_OUTLINE = "#e2e8f0"
SUBTLE_OUTLINE = "#eaeff5"
SECONDARY = "#f1f5f9"
SECONDARY_ACTIVE = "#e2e8f0"
HEADER_BG = "#ffffff"
HEADER_MUTED = "#64748b"
HEADER_INPUT = "#f8fafc"
PRIMARY = "#2563eb"
PRIMARY_ACTIVE = "#1d4ed8"


def _backend_network_label(rows: list[WatchWorkerStatus], server_rate: float | None) -> str:
    if not rows:
        return "检查中"
    states = {row.state for row in rows}
    if any("失败" in state or "异常" in state for state in states):
        return "异常"
    if "重连中" in states:
        return "会话重建中"
    if "重试中" in states:
        return "心跳重试中"
    if any("等待" in state for state in states):
        return "等待开播"
    accepted = sum(1 for row in rows if row.state == "正常")
    if not accepted:
        return "检查中"
    if server_rate is None:
        return "实绩采样中"
    return f"B站 {server_rate:.1f}x"


def _resource_path(relative_path: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return base / relative_path


def _initial_window_size(root: tk.Misc) -> tuple[int, int]:
    """按当前 Windows 工作区限制首次窗口大小。

    DPI 虚拟化下 ``winfo_screenheight`` 仍可能包含任务栏，因此 Windows
    优先读取 SPI_GETWORKAREA；其他平台回退到 Tk 屏幕尺寸。预留窗口
    非客户区高度，避免 4K 高缩放时底部模块被截断。
    """

    work_width = max(1, int(root.winfo_screenwidth()))
    work_height = max(1, int(root.winfo_screenheight()))
    if sys.platform == "win32":
        class Rect(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        rect = Rect()
        try:
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                work_width = max(1, int(rect.right - rect.left))
                work_height = max(1, int(rect.bottom - rect.top))
        except (AttributeError, OSError):
            pass

    width = max(960, min(1280, work_width - 16))
    height = max(600, min(840, work_height - 48))
    return width, height


def _smooth_image(canvas: tk.Canvas, width: int, height: int, shapes: list) -> object | None:
    """Supersample geometry; keep text native so Windows still renders the fonts."""
    if Image is None or ImageDraw is None or ImageTk is None:
        return None
    scale = 4
    image = Image.new("RGBA", (width * scale, height * scale))
    draw = ImageDraw.Draw(image)
    for kind, coords, options in shapes:
        if kind in {"rounded_rectangle", "ellipse"} and (coords[2] <= coords[0] or coords[3] <= coords[1]):
            continue
        scaled = dict(options)
        for key in ("radius", "width"):
            if key in scaled:
                scaled[key] = round(scaled[key] * scale)
        for key in ("fill", "outline"):
            if key in scaled:
                color = scaled[key]
                scaled[key] = tuple(c // 256 for c in canvas.winfo_rgb(color)) if color else None
        points = [(x * scale, y * scale) for x, y in coords] if kind in {"line", "polygon"} else tuple(c * scale for c in coords)
        getattr(draw, kind)(points, **scaled)
    return ImageTk.PhotoImage(image.resize((width, height), Image.Resampling.LANCZOS), master=canvas)


class RoundedPanel(tk.Canvas):
    def __init__(
        self,
        parent: tk.Misc,
        *,
        fill: str = SURFACE,
        background: str = APP_BG,
        radius: int = 10,
        padding: tuple[int, int] = (20, 16),
        min_height: int = 0,
        width: int = 0,
        outline: str = BORDER,
        shadow: bool = False,
        auto_height: bool = True,
        auto_width: bool = False,
    ) -> None:
        super().__init__(parent, bg=background, highlightthickness=0, borderwidth=0)
        self.fill = fill
        self.outline = outline
        self.shadow = shadow
        self.radius = radius
        self.pad_x, self.pad_y = padding
        self.min_height = min_height
        self.auto_height = auto_height
        self.auto_width = auto_width
        self._panel_image: object | None = None
        # Canvas 自带一个很大的默认高度；未指定 min_height 的自适应卡片如果沿用它，
        # 会把说明区撑出大片空白，并挤压下面的主要功能区。
        self.configure(height=max(1, min_height))
        if width > 0:
            self.configure(width=width)
        self.inner = tk.Frame(self, bg=fill, highlightthickness=0, borderwidth=0)
        self._window = self.create_window(self.pad_x, self.pad_y, anchor="nw", window=self.inner)
        self.bind("<Configure>", self._redraw)
        self.inner.bind("<Configure>", self._sync_size)
        if self.auto_height or self.auto_width:
            self.after_idle(self._sync_size)

    def _sync_size(self, _event: tk.Event | None = None) -> None:
        if self.auto_height:
            requested_h = max(self.inner.winfo_reqheight(), self._children_reqheight()) + self.pad_y * 2
            if requested_h > 1:
                self.configure(height=max(self.min_height, requested_h))
        if self.auto_width:
            requested_w = self.inner.winfo_reqwidth() + self.pad_x * 2
            if requested_w > 1:
                self.configure(width=requested_w)

    _sync_height = _sync_size

    def _children_reqheight(self) -> int:
        children = [child for child in self.inner.winfo_children() if child.winfo_manager()]
        if not children:
            return 0
        for child in children:
            if isinstance(child, RoundedPanel):
                child._sync_height()

        managers = {child.winfo_manager() for child in children}
        if "grid" in managers:
            row_heights: dict[int, int] = {}
            for child in children:
                if child.winfo_manager() != "grid":
                    continue
                info = child.grid_info()
                try:
                    row = int(info.get("row", 0))
                except (TypeError, ValueError):
                    row = 0
                row_heights[row] = max(row_heights.get(row, 0), child.winfo_reqheight())
            return sum(row_heights.values())
        if "pack" in managers:
            return sum(child.winfo_reqheight() for child in children if child.winfo_manager() == "pack")
        return max(child.winfo_reqheight() for child in children)

    def _redraw(self, _event: tk.Event | None = None) -> None:
        width = max(1, self.winfo_width())
        height = max(1, self.winfo_height())
        state = (width, height, self.fill, self.outline, self.shadow, self.radius)
        if state == getattr(self, "_last_drawn_state", None):
            return
        self._last_drawn_state = state
        self.delete("panel")
        self.delete("shadow")
        self.delete("panel_image")
        self._panel_image = None
        shapes = []
        if self.shadow and width > 8 and height > 8:
            shapes.append(("rounded_rectangle", (2, 4, width - 2, height - 1),
                           {"radius": self.radius, "fill": PANEL_SHADOW}))
        shapes.append(("rounded_rectangle", (1, 1, width - 3, height - 4),
                       {"radius": self.radius, "fill": self.fill, "outline": self.outline, "width": 1}))
        self._panel_image = _smooth_image(self, width, height, shapes)
        if self._panel_image is not None:
            self.create_image(0, 0, anchor="nw", image=self._panel_image, tags=("panel", "panel_image"))
        else:
            self._draw_canvas_panel(width, height)
        self.tag_lower("panel", self._window)
        self.tag_lower("shadow", "panel")
        self.coords(self._window, self.pad_x, self.pad_y)
        window_options: dict[str, int] = {}
        if not self.auto_width:
            window_options["width"] = max(1, width - self.pad_x * 2)
        window_options["height"] = max(1, height - self.pad_y * 2)
        if window_options:
            self.itemconfigure(self._window, **window_options)
        if self.auto_height or self.auto_width:
            self.after_idle(self._sync_size)

    def _draw_canvas_panel(self, width: int, height: int) -> None:
        if self.shadow and width > 8 and height > 8:
            self._rounded_rect(2, 4, width - 2, height - 1, self.radius, fill=PANEL_SHADOW, outline="", tags="shadow")
        self._rounded_rect(1, 1, width - 3, height - 4, self.radius, fill=self.fill, outline=self.outline, tags="panel")

    def _rounded_rect(self, x1: int, y1: int, x2: int, y2: int, radius: int, **kwargs: object) -> None:
        points = [
            x1 + radius, y1,
            x2 - radius, y1,
            x2, y1,
            x2, y1 + radius,
            x2, y2 - radius,
            x2, y2,
            x2 - radius, y2,
            x1 + radius, y2,
            x1, y2,
            x1, y2 - radius,
            x1, y1 + radius,
            x1, y1,
        ]
        outline = str(kwargs.pop("outline", ""))
        self.create_polygon(points, smooth=True, splinesteps=18, outline=outline, **kwargs)


class PillButton(tk.Canvas):
    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        *,
        fill: str = ACCENT,
        foreground: str = "#ffffff",
        active_fill: str | None = None,
        height: int = 40,
        width: int | None = None,
        font: tuple[str, int, str] = ("Microsoft YaHei UI", 10, "bold"),
        outline: str = "",
    ) -> None:
        try:
            parent_bg = str(parent.cget("bg"))
        except tk.TclError:
            parent_bg = SURFACE
        self._button_height = height
        super().__init__(parent, height=height, bg=parent_bg, highlightthickness=0, borderwidth=0, cursor="hand2")
        if width is not None:
            self.configure(width=width)
        self.text = text
        self.command = command
        self.fill = fill
        self.foreground = foreground
        self.active_fill = active_fill or fill
        self.normal_fill = fill
        self.font = font
        self.outline = outline
        self._hovered = False
        self.bind("<Configure>", lambda _event: self._redraw())
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<Button-1>", lambda _event: self.command())

    def set_appearance(self, *, text: str, fill: str, foreground: str = "#ffffff", active_fill: str | None = None) -> None:
        self.text = text
        self.fill = fill
        self.normal_fill = fill
        self.foreground = foreground
        self.active_fill = active_fill or fill
        self._redraw()

    def _enter(self, _event: tk.Event) -> None:
        self._hovered = True
        self.fill = self.active_fill
        self._redraw()

    def _leave(self, _event: tk.Event) -> None:
        self._hovered = False
        self.fill = self.normal_fill
        self._redraw()

    def _redraw(self) -> None:
        width = max(1, self.winfo_width())
        height = max(self._button_height, self.winfo_height())
        if self.winfo_height() < self._button_height:
            self.configure(height=self._button_height)
        state = (width, height, self.fill, self.text, self.foreground, self.outline)
        if state == getattr(self, "_last_drawn_state", None):
            return
        self._last_drawn_state = state
        self.delete("all")
        radius = min(7, height // 2)
        self._button_image = _smooth_image(self, width, height, [
            ("rounded_rectangle", (1, 1, width - 1, height - 1),
             {"radius": radius, "fill": self.fill, "outline": self.outline, "width": 1}),
        ])
        if self._button_image is not None:
            self.create_image(0, 0, anchor="nw", image=self._button_image)
        else:
            self._draw_canvas_pill(width, height, radius)
        self.create_text(width // 2, height // 2 - 1, text=self.text, fill=self.foreground, font=self.font, anchor="center")

    def _draw_canvas_pill(self, width: int, height: int, radius: int) -> None:
        self.create_polygon(
            radius, 1, width - radius, 1, width, 1, width, radius,
            width, height - radius, width, height - 1, width - radius, height - 1,
            radius, height - 1, 1, height - 1, 1, height - radius, 1, radius, 1, 1,
            smooth=True,
            splinesteps=18,
            fill=self.fill,
            outline=self.outline,
        )


class FlatButton(tk.Button):
    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        *,
        fill: str,
        foreground: str = TEXT,
        active_fill: str | None = None,
        active_foreground: str | None = None,
        font: tuple[str, int, str] = ("Microsoft YaHei UI", 10, "bold"),
    ) -> None:
        super().__init__(
            parent,
            text=text,
            command=command,
            bg=fill,
            fg=foreground,
            activebackground=active_fill or fill,
            activeforeground=active_foreground or foreground,
            font=font,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            cursor="hand2",
            padx=12,
            pady=8,
            takefocus=True,
        )
        self.normal_fill = fill
        self.normal_foreground = foreground
        self.active_fill = active_fill or fill
        self.active_foreground = active_foreground or foreground
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)

    def set_appearance(self, *, text: str, fill: str, foreground: str = "#ffffff", active_fill: str | None = None) -> None:
        self.normal_fill = fill
        self.normal_foreground = foreground
        self.active_fill = active_fill or fill
        self.active_foreground = foreground
        self.configure(
            text=text,
            bg=fill,
            fg=foreground,
            activebackground=self.active_fill,
            activeforeground=foreground,
        )

    def _enter(self, _event: tk.Event) -> None:
        self.configure(bg=self.active_fill, fg=self.active_foreground)

    def _leave(self, _event: tk.Event) -> None:
        self.configure(bg=self.normal_fill, fg=self.normal_foreground)


class LabelButton(tk.Canvas):
    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        *,
        fill: str,
        foreground: str = TEXT,
        active_fill: str | None = None,
        height: int = 46,
        width: int | None = None,
        font: tuple[str, int, str] = ("Microsoft YaHei UI", 10, "bold"),
        outline: str = "",
        radius: int | None = None,
        shadow: bool = False,
    ) -> None:
        try:
            parent_bg = str(parent.cget("bg"))
        except tk.TclError:
            parent_bg = APP_BG
        canvas_options: dict[str, object] = {
            "bg": parent_bg,
            "height": height,
            "highlightthickness": 0,
            "borderwidth": 0,
            "cursor": "hand2",
        }
        if width is None:
            measured_width = tkfont.Font(master=parent, font=font).measure(text)
            canvas_options["width"] = max(72, measured_width + 28)
        else:
            canvas_options["width"] = width
        super().__init__(parent, **canvas_options)
        self.text = text
        self.command = command
        self.normal_fill = fill
        self.normal_foreground = foreground
        self.active_fill = active_fill or fill
        self.active_foreground = foreground
        self.outline = outline
        self._height = height
        self.radius = radius if radius is not None else min(12, height // 2)
        self.font = font
        self.shadow = shadow
        self._button_image: object | None = None
        self.bind("<Configure>", lambda _event: self._redraw())
        self.bind("<Button-1>", lambda _event: self.command())
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self._redraw()

    def set_appearance(self, *, text: str, fill: str, foreground: str = "#ffffff", active_fill: str | None = None) -> None:
        self.text = text
        self.normal_fill = fill
        self.normal_foreground = foreground
        self.active_fill = active_fill or fill
        self.active_foreground = foreground
        self._redraw()

    def _enter(self, _event: tk.Event) -> None:
        self._draw_button(self.active_fill, self.active_foreground)

    def _leave(self, _event: tk.Event) -> None:
        self._redraw()

    def _redraw(self) -> None:
        self._draw_button(self.normal_fill, self.normal_foreground)

    def _draw_button(self, fill: str, foreground: str) -> None:
        width = max(1, self.winfo_width())
        height = max(self._height, self.winfo_height())
        if self.winfo_height() < self._height:
            self.configure(height=self._height)
        state = (width, height, fill, foreground, self.text, self.outline, self.shadow, self.radius)
        if state == getattr(self, "_last_drawn_state", None):
            return
        self._last_drawn_state = state
        self.delete("all")
        self._button_image = None
        shapes = []
        if self.shadow and width > 5 and height > 5:
            shapes.append(("rounded_rectangle", (1, 4, width - 1, height - 1),
                           {"radius": self.radius, "fill": PANEL_SHADOW}))
        shapes.append(("rounded_rectangle", (1, 1, width - 1, height - 1),
                       {"radius": self.radius, "fill": fill, "outline": self.outline, "width": 1}))
        label = self.text
        text_x = width / 2
        if label.startswith("▶ ") and Image is not None:
            label = label[2:]
            text_width = tkfont.Font(master=self, font=self.font).measure(label)
            icon_left = (width - text_width - 16) / 2
            cy = height / 2 - 1
            shapes.append(("polygon", [(icon_left, cy - 4), (icon_left, cy + 4), (icon_left + 7, cy)],
                           {"fill": foreground}))
            text_x += 8
        self._button_image = _smooth_image(self, width, height, shapes)
        if self._button_image is not None:
            self.create_image(0, 0, anchor="nw", image=self._button_image)
        else:
            label, text_x = self.text, width / 2
            self._draw_button_fallback(width, height, fill)
        self.create_text(text_x, height // 2 - 1, text=label, fill=foreground, font=self.font, anchor="center")

    def _draw_button_fallback(self, width: int, height: int, fill: str) -> None:
        if self.shadow and width > 5 and height > 5:
            shadow_radius = self.radius
            self.create_polygon(
                shadow_radius, 4, width - shadow_radius, 4,
                width - 1, 4, width - 1, shadow_radius + 3,
                width - 1, height - shadow_radius, width - 1, height - 1,
                width - shadow_radius, height - 1, shadow_radius, height - 1,
                1, height - 1, 1, height - shadow_radius, 1, shadow_radius + 3,
                1, 4, shadow_radius, 4,
                smooth=True,
                splinesteps=18,
                fill=PANEL_SHADOW,
                outline="",
            )
        self._draw_canvas_button(width, height, fill)

    def _draw_canvas_button(self, width: int, height: int, fill: str) -> None:
        radius = self.radius
        self.create_polygon(
            radius, 1, width - radius, 1, width - 1, 1, width - 1, radius,
            width - 1, height - radius, width - 1, height - 1, width - radius, height - 1,
            radius, height - 1, 1, height - 1, 1, height - radius,
            1, radius, 1, 1, radius, 1,
            smooth=True,
            splinesteps=18,
            fill=fill,
            outline=self.outline,
        )

    def _rgba(self, color: str, alpha: int) -> tuple[int, int, int, int]:
        try:
            red, green, blue = self.winfo_rgb(color)
        except tk.TclError:
            red, green, blue = 65535, 65535, 65535
        return red // 256, green // 256, blue // 256, alpha


class AccountCheck(tk.Canvas):
    """账号列表专用的自绘勾选框，避免随 Windows 主题变化。"""

    def __init__(
        self,
        parent: tk.Misc,
        variable: tk.BooleanVar,
        command: Callable[[], None],
        *,
        background: str,
        size: int = 20,
    ) -> None:
        super().__init__(
            parent,
            width=size,
            height=size,
            bg=background,
            highlightthickness=0,
            borderwidth=0,
            cursor="hand2",
            takefocus=True,
        )
        self.variable = variable
        self.command = command
        self.size = size
        self.background = background
        self._hovered = False
        self._focused = False
        self._trace_id = self.variable.trace_add("write", lambda *_args: self._redraw())
        self.bind("<Button-1>", self._toggle)
        self.bind("<space>", self._toggle)
        self.bind("<Return>", self._toggle)
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<FocusIn>", self._focus_in)
        self.bind("<FocusOut>", self._focus_out)
        self.bind("<Destroy>", self._destroy)
        self._redraw()

    def _toggle(self, _event: tk.Event | None = None) -> str:
        self.variable.set(not bool(self.variable.get()))
        self.command()
        return "break"

    def _enter(self, _event: tk.Event) -> None:
        self._hovered = True
        self._redraw()

    def _leave(self, _event: tk.Event) -> None:
        self._hovered = False
        self._redraw()

    def _focus_in(self, _event: tk.Event) -> None:
        self._focused = True
        self._redraw()

    def _focus_out(self, _event: tk.Event) -> None:
        self._focused = False
        self._redraw()

    def _destroy(self, _event: tk.Event) -> None:
        try:
            self.variable.trace_remove("write", self._trace_id)
        except (tk.TclError, AttributeError):
            pass

    def _redraw(self) -> None:
        self.delete("all")
        checked = bool(self.variable.get())
        inset = 2
        fill = ACCENT if checked else (ACCENT_SOFT if self._hovered else SURFACE)
        outline = ACCENT if checked else (ACCENT if self._focused else FIELD_OUTLINE)
        shapes = [("rounded_rectangle", (inset, inset, self.size - inset, self.size - inset),
                   {"radius": 6, "fill": fill, "outline": outline, "width": 1})]
        if checked:
            shapes.append(("line", [(5, 10), (9, 14), (15, 6)],
                           {"fill": "#ffffff", "width": 2, "joint": "curve"}))
        self._check_image = _smooth_image(self, self.size, self.size, shapes)
        if self._check_image is not None:
            self.create_image(0, 0, anchor="nw", image=self._check_image)
            return
        self.create_polygon(
            6, inset,
            self.size - 6, inset,
            self.size - inset, 6,
            self.size - inset, self.size - 6,
            self.size - 6, self.size - inset,
            6, self.size - inset,
            inset, self.size - 6,
            inset, 6,
            smooth=True,
            splinesteps=18,
            fill=fill,
            outline=outline,
            width=1,
        )
        if checked:
            self.create_line(
                5,
                10,
                9,
                14,
                15,
                6,
                fill="#ffffff",
                width=2,
                capstyle="round",
                joinstyle="round",
            )


class AppDialog(tk.Toplevel):
    """与主界面一致的无边框弹窗。

    系统标题栏在不同 Windows 版本上风格差异很大，所以由应用绘制标题栏，
    同时保留拖动、Esc 关闭、父窗口居中和焦点管理。
    """

    def __init__(
        self,
        parent: tk.Misc,
        *,
        title: str,
        width: int,
        height: int,
        on_close: Callable[[], None] | None = None,
        modal: bool = False,
        show_title: bool = True,
    ) -> None:
        super().__init__(parent)
        self.withdraw()
        self.title(title)
        self._dialog_width = width
        self._dialog_height = height
        self._on_close = on_close
        self._modal = modal
        self._drag_offset = (0, 0)
        self._closing = False
        self._topmost_release_job: str | None = None

        self.overrideredirect(True)
        self.configure(bg=PANEL_SHADOW)
        try:
            self.transient(parent.winfo_toplevel())
        except tk.TclError:
            pass

        shell = tk.Frame(
            self,
            bg=APP_BG,
            highlightbackground=BORDER,
            highlightcolor=BORDER,
            highlightthickness=1,
            borderwidth=0,
        )
        shell.pack(fill="both", expand=True)

        titlebar_height = 44 if show_title else 38
        self.titlebar = tk.Frame(
            shell,
            bg=SURFACE,
            height=titlebar_height,
            cursor="fleur",
            highlightthickness=0,
            borderwidth=0,
        )
        self.titlebar.pack(fill="x")
        self.titlebar.pack_propagate(False)
        self.titlebar.columnconfigure(0, weight=1)
        self.title_label = tk.Label(
            self.titlebar,
            text=title,
            bg=SURFACE,
            fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
            cursor="fleur",
        )
        if show_title:
            self.title_label.grid(row=0, column=0, sticky="w", padx=(18, 8), pady=11)
        self.close_button = tk.Label(
            self.titlebar,
            text="×",
            bg=SURFACE,
            fg=MUTED,
            activebackground=DANGER_BG,
            activeforeground=DANGER,
            width=4,
            font=("Microsoft YaHei UI", 16),
            cursor="hand2",
        )
        self.close_button.grid(row=0, column=1, sticky="nse", ipady=7)
        tk.Frame(shell, bg=BORDER, height=1, highlightthickness=0, borderwidth=0).pack(fill="x")

        self.content = tk.Frame(shell, bg=APP_BG, highlightthickness=0, borderwidth=0)
        self.content.pack(fill="both", expand=True)

        for widget in (self.titlebar, self.title_label):
            widget.bind("<ButtonPress-1>", self._begin_move)
            widget.bind("<B1-Motion>", self._move)
        self.close_button.bind("<Button-1>", lambda _event: self.request_close())
        self.close_button.bind("<Enter>", lambda _event: self.close_button.configure(bg=DANGER_BG, fg=DANGER))
        self.close_button.bind("<Leave>", lambda _event: self.close_button.configure(bg=SURFACE, fg=MUTED))
        self.bind("<Escape>", lambda _event: self.request_close())
        self.bind("<ButtonPress-1>", self._activate_from_pointer, add="+")
        self.protocol("WM_DELETE_WINDOW", self.request_close)
        self.bind("<Configure>", self._on_dialog_configure, add="+")
        self.geometry(f"{width}x{height}")
        
        # after_idle 会排到主界面的大量首帧绘制之后，导致窗口明明
        # 已创建却隐藏数秒。此处只使用已知尺寸计算位置并立即显示。
        self._show_centered()

    def _apply_rounded_shape(self) -> None:
        if sys.platform != "win32":
            return
        try:
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
            gdi32.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
            gdi32.CreateRoundRectRgn.restype = wintypes.HRGN
            gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
            hwnd = user32.GetAncestor(self.winfo_id(), 2)  # Tk's native wrapper window.
            rect = wintypes.RECT()
            if not hwnd or not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if w <= 1 or h <= 1 or getattr(self, "_last_rgn_size", None) == (hwnd, w, h):
                return
            rgn = gdi32.CreateRoundRectRgn(0, 0, w + 1, h + 1, 24, 24)
            if rgn:
                if user32.SetWindowRgn(hwnd, rgn, True):
                    self._last_rgn_size = (hwnd, w, h)
                else:
                    gdi32.DeleteObject(rgn)
        except (AttributeError, OSError, tk.TclError):
            pass

    def _on_dialog_configure(self, event: tk.Event) -> None:
        if event.widget is self:
            self._apply_rounded_shape()

    def _show_centered(self) -> None:
        if not self.winfo_exists():
            return
        parent = self.master.winfo_toplevel()
        try:
            if not parent.winfo_viewable():
                raise tk.TclError("parent is not visible")
            parent_width = max(1, parent.winfo_width())
            parent_height = max(1, parent.winfo_height())
            x = parent.winfo_rootx() + (parent_width - self._dialog_width) // 2
            y = parent.winfo_rooty() + (parent_height - self._dialog_height) // 2
        except tk.TclError:
            x = (self.winfo_screenwidth() - self._dialog_width) // 2
            y = (self.winfo_screenheight() - self._dialog_height) // 2

        # 不用主屏幕坐标截断。Windows 多显示器会使副屏的合法坐标为
        # 负数或大于主屏宽度；截断后反而会把弹窗甩到其他屏幕边缘。
        self.geometry(f"{self._dialog_width}x{self._dialog_height}{x:+d}{y:+d}")
        self.bring_to_front()
        self._apply_rounded_shape()
        if self._modal:
            try:
                self.grab_set()
            except tk.TclError:
                pass

    def bring_to_front(self, *, focus: bool = True) -> None:
        """激活无边框窗口，并用短暂置顶绕过 Windows 的 Z 序限制。"""

        if not self.winfo_exists():
            return
        self.deiconify()
        self.lift()
        try:
            self.attributes("-topmost", True)
        except tk.TclError:
            pass
        if focus:
            try:
                self.focus_force()
            except tk.TclError:
                pass
        if self._topmost_release_job is not None:
            try:
                self.after_cancel(self._topmost_release_job)
            except tk.TclError:
                pass
        self._topmost_release_job = self.after(120, self._release_temporary_topmost)

    def _release_temporary_topmost(self) -> None:
        self._topmost_release_job = None
        if not self.winfo_exists():
            return
        try:
            self.attributes("-topmost", False)
            self.lift()
        except tk.TclError:
            pass

    def _activate_from_pointer(self, event: tk.Event) -> None:
        # overrideredirect 窗口在 Windows 上不会稳定地随鼠标点击进入前台。
        widget = getattr(event, "widget", None)
        is_text_input = isinstance(
            widget,
            (tk.Entry, tk.Text, ttk.Entry, ttk.Combobox),
        )
        self.bring_to_front(focus=not is_text_input)
        if is_text_input:
            try:
                self.after_idle(lambda target=widget: self._focus_text_input(target))
            except tk.TclError:
                pass

    def _focus_text_input(self, widget: tk.Misc) -> None:
        if not self.winfo_exists():
            return
        try:
            if widget.winfo_exists() and widget.winfo_toplevel() is self:
                self.lift()
                widget.focus_force()
        except tk.TclError:
            pass

    def _begin_move(self, event: tk.Event) -> None:
        self._drag_offset = (event.x_root - self.winfo_x(), event.y_root - self.winfo_y())

    def _move(self, event: tk.Event) -> None:
        x = event.x_root - self._drag_offset[0]
        y = event.y_root - self._drag_offset[1]
        self.geometry(f"{x:+d}{y:+d}")

    def request_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        callback = self._on_close
        if callback is not None:
            callback()
        if self.winfo_exists():
            self.destroy()


class ProgressRing(tk.Canvas):
    def __init__(
        self,
        parent: tk.Misc,
        *,
        text: str = "待机",
        caption: str = "未开始",
        background: str = GLASS,
        size: int = 112,
        value: float = 0.0,
        color: str = ACCENT,
    ) -> None:
        super().__init__(parent, width=size, height=size, bg=background, highlightthickness=0, borderwidth=0)
        self.size = size
        self.text = text
        self.caption = caption
        self.background = background
        self.value = max(0.0, min(1.0, value))
        self.color = color
        self._ring_image: object | None = None
        self.bind("<Configure>", lambda _event: self._redraw())
        self._redraw()

    def set_state(self, *, text: str, caption: str, value: float | None = None, color: str | None = None) -> None:
        self.text = text
        self.caption = caption
        if value is not None:
            self.value = max(0.0, min(1.0, value))
        if color is not None:
            self.color = color
        self._redraw()

    def _redraw(self) -> None:
        width = max(1, self.winfo_width())
        height = max(1, self.winfo_height())
        size = max(76, min(max(width, height), 132))
        state = (width, height, self.text, round(self.value, 3), self.color)
        if state == getattr(self, "_last_drawn_state", None):
            return
        self._last_drawn_state = state
        self.delete("all")
        if not hasattr(self, "_ring_cache"):
            self._ring_cache: dict[tuple[int, float, str], ImageTk.PhotoImage] = {}
        cache_key = (size, round(self.value, 2), self.color)
        if cache_key in self._ring_cache:
            self._ring_image = self._ring_cache[cache_key]
            self.create_image(width // 2, height // 2, anchor="center", image=self._ring_image)
        elif Image is not None and ImageDraw is not None and ImageTk is not None:
            try:
                scale = 3
                image = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
                draw = ImageDraw.Draw(image)
                pad = 7 * scale
                ring_w = 7 * scale
                box = (pad, pad, size * scale - pad, size * scale - pad)
                draw.ellipse(box, outline=self._rgba("#e5edf7", 255), width=ring_w)
                extent = max(0.0, min(1.0, self.value)) * 360
                if extent > 0:
                    draw.arc(box, start=-90, end=-90 + extent, fill=self._rgba(self.color, 255), width=ring_w)
                else:
                    draw.arc(box, start=-90, end=-62, fill=self._rgba(ACCENT, 180), width=ring_w)
                image = image.resize((size, size), Image.Resampling.LANCZOS)
                self._ring_image = ImageTk.PhotoImage(image, master=self)
                if len(self._ring_cache) < 32:
                    self._ring_cache[cache_key] = self._ring_image
                self.create_image(width // 2, height // 2, anchor="center", image=self._ring_image)
            except Exception:
                self._draw_canvas_ring(size)
        else:
            self._draw_canvas_ring(size)
        cx = width // 2
        cy = height // 2
        text_size = 10 if len(self.text) >= 3 else 12
        self.create_text(cx, cy, text=self.text, fill=TEXT, font=("Microsoft YaHei UI", text_size, "bold"), anchor="center")

    def _draw_canvas_ring(self, size: int) -> None:
        cx = (self.winfo_width() or size) // 2
        cy = (self.winfo_height() or size) // 2
        radius = size // 2 - 12
        self.create_oval(cx - radius, cy - radius, cx + radius, cy + radius, outline="#e5edf7", width=10)
        extent = max(0.0, min(1.0, self.value)) * 360
        if extent > 0:
            self.create_arc(cx - radius, cy - radius, cx + radius, cy + radius, start=90 - extent, extent=extent, outline=self.color, width=10, style="arc")
        else:
            self.create_arc(cx - radius, cy - radius, cx + radius, cy + radius, start=62, extent=28, outline=ACCENT, width=10, style="arc")

    def _rgba(self, color: str, alpha: int) -> tuple[int, int, int, int]:
        try:
            red, green, blue = self.winfo_rgb(color)
        except tk.TclError:
            red, green, blue = 65535, 65535, 65535
        return red // 256, green // 256, blue // 256, alpha


class NumberInput(tk.Canvas):
    def __init__(
        self,
        parent: tk.Misc,
        variable: tk.IntVar,
        *,
        minimum: int,
        maximum: int,
        background: str = SURFACE,
        width: int = 112,
    ) -> None:
        width = max(width, 116)
        super().__init__(parent, width=width, height=32, bg=background, highlightthickness=0, borderwidth=0)
        self.variable = variable
        self.minimum = minimum
        self.maximum = maximum
        self.background = background
        self.radius = 8
        self.pack_propagate(False)
        self.grid_propagate(False)

        self.minus_button = LabelButton(
            self,
            "−",
            lambda: self._set_value(self._current_value() - 1),
            fill=SOFT_SURFACE,
            foreground=MUTED,
            active_fill=SECONDARY_ACTIVE,
            height=26,
            width=28,
            font=("Microsoft YaHei UI", 11, "bold"),
            radius=6,
        )
        self.entry = tk.Entry(
            self,
            textvariable=self.variable,
            justify="center",
            borderwidth=0,
            relief="flat",
            bg=SOFT_SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            font=("Microsoft YaHei UI", 10, "bold"),
            width=3,
        )
        self.plus_button = LabelButton(
            self,
            "+",
            lambda: self._set_value(self._current_value() + 1),
            fill=SOFT_SURFACE,
            foreground=MUTED,
            active_fill=SECONDARY_ACTIVE,
            height=26,
            width=28,
            font=("Microsoft YaHei UI", 11, "bold"),
            radius=6,
        )

        self.create_window(3, 3, anchor="nw", window=self.minus_button)
        self.create_window(width // 2, 16, anchor="center", window=self.entry)
        self.create_window(width - 3, 3, anchor="ne", window=self.plus_button)

        self.entry.bind("<FocusOut>", lambda _event: self._commit())
        self.entry.bind("<Return>", lambda _event: self._commit())
        self.bind("<Configure>", lambda _event: self._redraw())
        self._redraw()

    def _redraw(self) -> None:
        width = max(1, self.winfo_width())
        height = max(32, self.winfo_height())
        state = (width, height, self.background)
        if state == getattr(self, "_last_drawn_state", None):
            return
        self._last_drawn_state = state
        self.delete("bg")
        r = self.radius
        self._number_image = _smooth_image(self, width, height, [
            ("rounded_rectangle", (1, 1, width - 1, height - 1),
             {"radius": r, "fill": SOFT_SURFACE, "outline": BORDER, "width": 1}),
        ])
        if self._number_image is not None:
            self.create_image(0, 0, anchor="nw", image=self._number_image, tags="bg")
            self.tag_lower("bg")
            return
        points = [
            r, 1, width - r, 1, width - 1, 1, width - 1, r,
            width - 1, height - r, width - 1, height - 1, width - r, height - 1,
            r, height - 1, 1, height - 1, 1, height - r,
            1, r, 1, 1,
        ]
        self.create_polygon(points, smooth=True, splinesteps=18, fill=SOFT_SURFACE, outline=BORDER, width=1, tags="bg")
        self.tag_lower("bg")

    def _current_value(self) -> int:
        try:
            return int(self.variable.get())
        except (tk.TclError, ValueError):
            return self.minimum

    def _set_value(self, value: int) -> None:
        self.variable.set(min(max(int(value), self.minimum), self.maximum))

    def _commit(self) -> None:
        self._set_value(self._current_value())


class SwitchToggle(tk.Canvas):
    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        *,
        checked: bool = False,
        background: str = SURFACE,
        width: int = 82,
        height: int = 28,
    ) -> None:
        super().__init__(parent, width=width, height=height, bg=background, highlightthickness=0, borderwidth=0, cursor="hand2")
        self.text = text
        self.command = command
        self.checked = checked
        self.width = width
        self.height = height
        self.background = background
        self._anim_pos: float = 1.0 if checked else 0.0
        self._anim_target: float = self._anim_pos
        self._anim_timer: str | None = None
        self.bind("<Button-1>", lambda _event: self.command())
        self.bind("<Configure>", lambda _event: self._draw())
        self._draw()

    def destroy(self) -> None:
        if self._anim_timer is not None:
            try:
                self.after_cancel(self._anim_timer)
            except tk.TclError:
                pass
            self._anim_timer = None
        super().destroy()

    def set_checked(self, checked: bool, text: str | None = None) -> None:
        self.checked = checked
        if text is not None:
            self.text = text
        self._anim_target = 1.0 if checked else 0.0
        self._start_anim()

    def set_appearance(self, *, text: str, fill: str, foreground: str = "#ffffff", active_fill: str | None = None) -> None:
        del fill, foreground, active_fill
        self.set_checked("开启" in text, text)

    def _start_anim(self) -> None:
        if self._anim_timer is not None:
            try:
                self.after_cancel(self._anim_timer)
            except tk.TclError:
                pass
            self._anim_timer = None
        self._step_anim()

    def _step_anim(self) -> None:
        diff = self._anim_target - self._anim_pos
        if abs(diff) < 0.04:
            self._anim_pos = self._anim_target
            self._anim_timer = None
            self._draw()
            return
        self._anim_pos += diff * 0.4
        self._draw()
        self._anim_timer = self.after(16, self._step_anim)

    def _draw(self) -> None:
        width = max(self.width, self.winfo_width())
        height = max(self.height, self.winfo_height())
        state = (width, height, round(self._anim_pos, 2), self.text)
        if state == getattr(self, "_last_drawn_state", None):
            return
        self._last_drawn_state = state
        self.delete("all")
        is_active = self._anim_pos > 0.5
        track = ACCENT_SOFT if is_active else SECONDARY
        border_col = ACCENT_BORDER if is_active else BORDER
        knob = ACCENT if is_active else FAINT
        text_color = ACCENT if is_active else MUTED
        r = height // 2
        points = [
            r, 1, width - r, 1, width - 1, 1, width - 1, r,
            width - 1, height - r, width - 1, height - 1, width - r, height - 1,
            r, height - 1, 1, height - 1, 1, height - r,
            1, r, 1, 1,
        ]
        knob_size = height - 8
        min_left = 4
        max_left = width - knob_size - 4
        knob_left = min_left + (max_left - min_left) * self._anim_pos
        self._switch_image = _smooth_image(self, width, height, [
            ("rounded_rectangle", (1, 1, width - 1, height - 1),
             {"radius": r, "fill": track, "outline": border_col, "width": 1}),
            ("ellipse", (knob_left, 4, knob_left + knob_size, 4 + knob_size), {"fill": knob}),
        ])
        if self._switch_image is not None:
            self.create_image(0, 0, anchor="nw", image=self._switch_image)
        else:
            self.create_polygon(points, smooth=True, splinesteps=18, fill=track, outline=border_col, width=1)
            self.create_oval(knob_left, 4, knob_left + knob_size, 4 + knob_size, fill=knob, outline="")
        text_x = 36 if is_active else (width - 26)
        self.create_text(text_x, height // 2 - 1, text=self.text, fill=text_color, font=("Microsoft YaHei UI", 9, "bold"), anchor="center")

    def _rgba(self, color: str, alpha: int) -> tuple[int, int, int, int]:
        try:
            red, green, blue = self.winfo_rgb(color)
        except tk.TclError:
            red, green, blue = 65535, 65535, 65535
        return red // 256, green // 256, blue // 256, alpha


ToggleSwitch = SwitchToggle


class WatchStatusCard(tk.Frame):
    """右栏后台计时状态卡。默认用色块概览每路状态，弹窗明细保留为备用。"""

    STATE_COLORS = {
        "正常": SUCCESS,
        "计时中": "#f59e0b",
        "启动中": "#f59e0b",
        "重连中": "#f59e0b",
        "重试中": "#f59e0b",
        "等待开播": MUTED,
        "暂时失败": DANGER,
    }
    STATE_LABELS = (
        ("正常", SUCCESS),
        ("启动/重试", "#f59e0b"),
        ("等待", MUTED),
        ("失败", DANGER),
    )
    STATE_TAGS = {
        "正常": "normal",
        "计时中": "warning",
        "启动中": "warning",
        "重连中": "warning",
        "重试中": "warning",
        "等待开播": "muted",
        "暂时失败": "danger",
    }

    def __init__(self, parent: tk.Misc, *, background: str = APP_BG) -> None:
        super().__init__(parent, bg=background, highlightthickness=0, borderwidth=0)
        self._background = background
        self.summary_var = tk.StringVar(value="观看连接：未启动")
        self._snapshot: list[WatchWorkerStatus] = []
        self._detail_window: tk.Toplevel | None = None
        self._detail_text: tk.Text | None = None

        inner = self
        inner.columnconfigure(0, weight=1)

        tk.Label(inner, text="观看连接", bg=background, fg=TEXT, font=("Microsoft YaHei UI", 12, "bold")).grid(row=0, column=0, sticky="w")
        tk.Label(inner, textvariable=self.summary_var, bg=background, fg=MUTED, font=("Microsoft YaHei UI", 9), wraplength=520, justify="left").grid(row=1, column=0, sticky="ew", pady=(4, 8))
        self._status_grid = tk.Frame(inner, bg=background, highlightthickness=0, borderwidth=0)
        self._status_grid.grid(row=2, column=0, sticky="ew")
        self._legend = tk.Frame(inner, bg=background, highlightthickness=0, borderwidth=0)
        self._legend.grid(row=3, column=0, sticky="w", pady=(8, 0))
        self._build_legend()
        self._render_status_grid()

    def is_expanded(self) -> bool:
        # 兼容旧测试：弹窗存在视为展开
        return self._detail_window is not None and self._detail_window.winfo_exists()

    def toggle(self) -> None:
        # 兼容旧测试和老代码：toggle 等价于打开/关闭弹窗
        if self.is_expanded():
            try:
                self._detail_window.destroy()
            except Exception:
                pass
            self._detail_window = None
            self._detail_text = None
        else:
            self.show_detail_window()

    def show_detail_window(self) -> tk.Toplevel:
        if self._detail_window is not None and self._detail_window.winfo_exists():
            if isinstance(self._detail_window, AppDialog):
                self._detail_window.bring_to_front()
            else:
                self._detail_window.lift()
                self._detail_window.focus_set()
            return self._detail_window

        top = AppDialog(
            self,
            title="后台计时每路状态",
            width=560,
            height=560,
            on_close=self._on_detail_closed,
        )

        container = tk.Frame(top.content, bg=APP_BG, padx=22, pady=18)
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(1, weight=1)

        ttk.Label(container, textvariable=self.summary_var, style="Muted.TLabel", wraplength=460).grid(row=0, column=0, sticky="ew", pady=(0, 10))

        text_panel = RoundedPanel(container, fill=SOFT_SURFACE, background=APP_BG,
                                  radius=10, padding=(8, 8), auto_height=False)
        text_panel.grid(row=1, column=0, sticky="nsew")
        text_wrap = text_panel.inner
        text_wrap.columnconfigure(0, weight=1)
        text_wrap.rowconfigure(0, weight=1)
        text = tk.Text(
            text_wrap,
            wrap="none",
            state="disabled",
            borderwidth=0,
            relief="flat",
            bg=SOFT_SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            highlightthickness=0,
            padx=12,
            pady=10,
            font=("Consolas", 10),
        )
        text.grid(row=0, column=0, sticky="nsew")
        # Text retains native wheel/PageUp/PageDown scrolling without a visible rail.
        text.tag_configure("normal", foreground=SUCCESS)
        text.tag_configure("warning", foreground="#f59e0b")
        text.tag_configure("muted", foreground=MUTED)
        text.tag_configure("danger", foreground=DANGER)

        PillButton(container, "关闭", self._on_detail_closed, fill=ACCENT, active_fill=ACCENT_ACTIVE, height=34, width=104).grid(row=2, column=0, sticky="e", pady=(12, 0))

        self._detail_window = top
        self._detail_text = text
        self._render_detail()
        return top

    def _on_detail_closed(self) -> None:
        top = self._detail_window
        self._detail_window = None
        self._detail_text = None
        if top is not None:
            try:
                if top.winfo_exists():
                    top.destroy()
            except Exception:
                pass

    def update_snapshot(self, snapshot: list[WatchWorkerStatus], summary: str) -> None:
        if self.summary_var.get() != summary:
            self.summary_var.set(summary)
        if snapshot == self._snapshot:
            return
        self._snapshot = list(snapshot)
        self._render_status_grid()
        if self._detail_window is not None and self._detail_window.winfo_exists():
            self._render_detail()

    def _build_legend(self) -> None:
        for child in self._legend.winfo_children():
            child.destroy()
        for index, (label, color) in enumerate(self.STATE_LABELS):
            item = tk.Frame(self._legend, bg=self._background, highlightthickness=0, borderwidth=0)
            item.grid(row=0, column=index, sticky="w", padx=(0, 12))
            swatch = tk.Canvas(item, width=10, height=10, bg=self._background, highlightthickness=0, borderwidth=0)
            swatch.grid(row=0, column=0, sticky="w", padx=(0, 4))
            swatch.create_rectangle(1, 1, 9, 9, fill=color, outline=color)
            tk.Label(item, text=label, bg=self._background, fg=MUTED, font=("Microsoft YaHei UI", 8)).grid(row=0, column=1, sticky="w")

    def _render_status_grid(self) -> None:
        colors = [self.STATE_COLORS.get(status.state, MUTED) for status in self._snapshot]
        cells = getattr(self, "_status_cells", [])
        if colors and len(cells) == len(colors):
            for cell, color in zip(cells, colors):
                if cell.itemcget("status", "fill") != color:
                    cell.itemconfigure("status", fill=color, outline=color)
            return
        for child in self._status_grid.winfo_children():
            child.destroy()
        self._status_cells = []
        if not self._snapshot:
            self._legend.grid_remove()
            tk.Label(
                self._status_grid,
                text="等待多路任务启动",
                bg=SOFT_SURFACE,
                fg=MUTED,
                anchor="w",
                padx=8,
                pady=6,
                font=("Microsoft YaHei UI", 9),
            ).grid(row=0, column=0, sticky="ew")
            self._status_grid.columnconfigure(0, weight=1)
            return
        self._legend.grid()
        max_cols = 20 if len(self._snapshot) > 40 else 12
        for index, status in enumerate(self._snapshot):
            row, column = divmod(index, max_cols)
            color = self.STATE_COLORS.get(status.state, MUTED)
            cell = tk.Canvas(self._status_grid, width=14, height=14, bg=self._background, highlightthickness=0, borderwidth=0)
            cell.grid(row=row, column=column, padx=2, pady=2)
            cell.create_rectangle(2, 2, 12, 12, fill=color, outline=color, tags="status")
            self._status_cells.append(cell)

    def _render_detail(self) -> None:
        if self._detail_text is None:
            return
        previous_scroll = self._detail_text.yview()[0]
        self._detail_text.configure(state="normal")
        self._detail_text.delete("1.0", "end")
        width = 3 if len(self._snapshot) >= 100 else 2
        self._rendered_rows: list[dict[str, str]] = []
        for status in self._snapshot:
            label = f"#{status.worker_id:0{width}d}"
            detail = self._format_detail(status)
            tag = self.STATE_TAGS.get(status.state, "muted")
            line = f"{label}  | {status.state:<5} {detail}\n"
            self._detail_text.insert("end", line, tag)
            self._rendered_rows.append({"label": label, "state": status.state, "detail": detail, "tag": tag})
        if not self._snapshot:
            self._detail_text.insert("end", "暂无多路计时数据，开启挂宝后实时更新。\n", "muted")
        self._detail_text.configure(state="disabled")
        self._detail_text.yview_moveto(previous_scroll)

    def _format_detail(self, status: WatchWorkerStatus) -> str:
        if status.state == "正常" and status.interval:
            return f"下一次 {status.interval}s"
        if status.message:
            return status.message
        return ""

    def rendered_rows_for_test(self) -> list[dict[str, str]]:
        return list(getattr(self, "_rendered_rows", []))


def build_onboarding_guide(parent: tk.Misc) -> tk.Toplevel:
    top = AppDialog(parent, title="上手指引", width=580, height=650, modal=True)

    container = tk.Frame(top.content, bg=APP_BG, padx=24, pady=20)
    container.pack(fill="both", expand=True)
    tk.Label(container, text="上手指引", bg=APP_BG, fg=TEXT, font=("Microsoft YaHei UI", 16, "bold")).pack(anchor="w")
    tk.Label(container, text="跟着 4 步走就能挂宝。", bg=APP_BG, fg=MUTED, font=("Microsoft YaHei UI", 10)).pack(anchor="w", pady=(2, 14))

    PillButton(container, "我知道了", top.request_close, fill=ACCENT, active_fill=ACCENT_ACTIVE, height=36, width=120).pack(side="bottom", pady=(14, 0))

    steps_frame = tk.Frame(container, bg=APP_BG, highlightthickness=0, borderwidth=0)
    steps_frame.pack(fill="both", expand=True)

    steps = (
        ("01", "获取 Cookie", "点“自动获取 Cookie”，在弹出的 Edge/Chrome 里登录 B 站即可。"),
        ("02", "确认直播间", "默认 23612045 即可。要换直播间就粘贴链接，会自动保存成房间号。"),
        ("03", "开始计时", "点“开始挂宝”。后台计时不会弹直播窗口；连接数只表示请求连接，实际分钟数以 B 站返回为准。"),
        ("04", "领取奖励", "“自动领奖”开启时会按顺序领；也可手动点“领取奖励”。看右侧“任务进度”确认状态。"),
    )
    for number, title, detail in steps:
        row = RoundedPanel(steps_frame, fill=SURFACE, background=APP_BG, radius=14, padding=(14, 10), outline=BORDER, shadow=False)
        row.pack(fill="x", pady=(0, 8))
        inner = row.inner
        inner.columnconfigure(1, weight=1)
        tk.Label(inner, text=number, bg=SURFACE, fg=ACCENT, font=("Microsoft YaHei UI", 14, "bold"), width=4).grid(row=0, column=0, rowspan=2, sticky="nw")
        tk.Label(inner, text=title, bg=SURFACE, fg=TEXT, font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=1, sticky="w")
        tk.Label(inner, text=detail, bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9), wraplength=440, justify="left").grid(row=1, column=1, sticky="w", pady=(2, 0))

    return top


def build_about_dialog(parent: tk.Misc) -> tk.Toplevel:
    """构建现代、美观且符合规范的关于弹窗。"""
    top = AppDialog(parent, title="关于", width=500, height=400, modal=True)
    container = tk.Frame(top.content, bg=APP_BG, padx=22, pady=18)
    container.pack(fill="both", expand=True)
    container.columnconfigure(0, weight=1)

    header = tk.Frame(container, bg=APP_BG, highlightthickness=0, borderwidth=0)
    header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
    header.columnconfigure(0, weight=1)

    title_row = tk.Frame(header, bg=APP_BG, highlightthickness=0, borderwidth=0)
    title_row.grid(row=0, column=0, sticky="w")
    tk.Label(title_row, text="守望先锋 B 站直播挂宝", bg=APP_BG, fg=TEXT, font=("Microsoft YaHei UI", 13, "bold")).pack(side="left", padx=(0, 8))

    ver_pill = RoundedPanel(title_row, fill=ACCENT_SOFT, background=APP_BG, radius=6, padding=(6, 2), outline=ACCENT_BORDER, shadow=False, auto_width=True)
    ver_pill.pack(side="left")
    tk.Label(ver_pill.inner, text=f"v{__version__}", bg=ACCENT_SOFT, fg=ACCENT, font=("Microsoft YaHei UI", 8, "bold")).pack()

    tk.Label(header, text="简单高效的守望先锋 B 站掉宝自动化工具", bg=APP_BG, fg=MUTED, font=("Microsoft YaHei UI", 9)).grid(row=1, column=0, sticky="w", pady=(3, 0))

    cards_frame = tk.Frame(container, bg=APP_BG, highlightthickness=0, borderwidth=0)
    cards_frame.grid(row=1, column=0, sticky="nsew", pady=(0, 14))
    cards_frame.columnconfigure(0, weight=1)

    items = [
        ("🛡 本地安全保障", "Cookie 与账号凭据仅在本地设备保存，绝不上传至任何第三方服务器。"),
        ("💡 开源免费声明", "本软件完全免费开源，严禁任何形式的付费倒卖或转售。如已付费请向商家申请退款。"),
        ("🔗 开源主页", SOURCE_URL),
    ]

    for idx, (head, desc) in enumerate(items):
        is_link = idx == 2
        card = RoundedPanel(cards_frame, fill=SURFACE, background=APP_BG, radius=8, padding=(12, 9), outline=BORDER, shadow=False, auto_height=True)
        card.grid(row=idx, column=0, sticky="ew", pady=(0, 6))
        card_inner = card.inner
        card_inner.columnconfigure(0, weight=1)
        tk.Label(card_inner, text=head, bg=SURFACE, fg=TEXT, font=("Microsoft YaHei UI", 9, "bold")).grid(row=0, column=0, sticky="w")
        if is_link:
            link_lbl = tk.Label(card_inner, text=desc, bg=SURFACE, fg=PRIMARY, font=("Consolas", 8), cursor="hand2")
            link_lbl.grid(row=1, column=0, sticky="w", pady=(2, 0))
            link_lbl.bind("<Button-1>", lambda _e: webbrowser.open(SOURCE_URL))
        else:
            tk.Label(card_inner, text=desc, bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8), wraplength=430, justify="left").grid(row=1, column=0, sticky="w", pady=(2, 0))

    btn_row = tk.Frame(container, bg=APP_BG, highlightthickness=0, borderwidth=0)
    btn_row.grid(row=2, column=0, sticky="e")
    LabelButton(btn_row, "确定", top.request_close, fill=PRIMARY, foreground="#ffffff", active_fill=PRIMARY_ACTIVE, height=32, width=88, radius=8, font=("Microsoft YaHei UI", 9, "bold")).pack()
    return top


def build_text_dialog(
    parent: tk.Misc,
    *,
    title: str,
    heading: str,
    body: str,
    width: int = 540,
    height: int = 480,
) -> tk.Toplevel:
    """显示应用内说明文本，避免回退到 Windows messagebox 样式。"""

    top = AppDialog(parent, title=title, width=width, height=height, modal=True)
    container = tk.Frame(top.content, bg=APP_BG, padx=24, pady=20)
    container.pack(fill="both", expand=True)
    container.columnconfigure(0, weight=1)
    container.rowconfigure(2, weight=1)

    tk.Label(container, text=heading, bg=APP_BG, fg=TEXT, font=("Microsoft YaHei UI", 16, "bold")).grid(row=0, column=0, sticky="w")
    tk.Label(
        container,
        text="配置说明与常见问题排查指引",
        bg=APP_BG,
        fg=MUTED,
        font=("Microsoft YaHei UI", 9),
    ).grid(row=1, column=0, sticky="w", pady=(3, 14))

    panel = RoundedPanel(
        container,
        fill=SURFACE,
        background=APP_BG,
        radius=16,
        padding=(6, 6),
        min_height=max(180, height - 190),
        outline=BORDER,
        shadow=False,
        auto_height=False,
    )
    panel.grid(row=2, column=0, sticky="nsew")
    panel.inner.columnconfigure(0, weight=1)
    panel.inner.rowconfigure(0, weight=1)
    text = tk.Text(
        panel.inner,
        wrap="word",
        state="normal",
        borderwidth=0,
        relief="flat",
        bg=SURFACE,
        fg=TEXT,
        highlightthickness=0,
        padx=14,
        pady=12,
        font=("Microsoft YaHei UI", 10),
        spacing1=3,
        spacing3=3,
        cursor="arrow",
    )
    text.grid(row=0, column=0, sticky="nsew")
    text.insert("1.0", body)
    text.configure(state="disabled")
    scrollbar = ttk.Scrollbar(panel.inner, orient="vertical", command=text.yview, style="Vertical.TScrollbar")
    scrollbar.grid(row=0, column=1, sticky="ns")
    text.configure(yscrollcommand=scrollbar.set)
    PillButton(container, "关闭", top.request_close, fill=ACCENT, active_fill=ACCENT_ACTIVE, height=36, width=112).grid(row=3, column=0, sticky="e", pady=(14, 0))
    return top


def build_confirmation_dialog(
    parent: tk.Misc,
    *,
    title: str,
    heading: str,
    body: str,
    confirm_text: str,
    on_confirm: Callable[[], None],
) -> tk.Toplevel:
    """显示与主界面一致的确认弹窗，避免使用系统 messagebox。"""

    top = AppDialog(parent, title=title, width=460, height=260, modal=True)
    container = tk.Frame(top.content, bg=APP_BG, padx=24, pady=20)
    container.pack(fill="both", expand=True)
    container.columnconfigure(0, weight=1)

    tk.Label(container, text=heading, bg=APP_BG, fg=TEXT, font=("Microsoft YaHei UI", 15, "bold")).grid(row=0, column=0, columnspan=2, sticky="w")
    tk.Label(container, text=body, bg=APP_BG, fg=MUTED, font=("Microsoft YaHei UI", 10), wraplength=400, justify="left").grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 20))

    def confirm() -> None:
        top.request_close()
        on_confirm()

    LabelButton(container, "取消", top.request_close, fill=SECONDARY, foreground=TEXT, active_fill=SECONDARY_ACTIVE, height=36, width=104, radius=11, outline=SUBTLE_OUTLINE).grid(row=2, column=0, sticky="e", padx=(0, 8))
    LabelButton(container, confirm_text, confirm, fill=DANGER_BG, foreground=DANGER, active_fill="#ffe4e6", height=36, width=104, radius=11, outline="#fecdd3").grid(row=2, column=1, sticky="e")
    return top


def build_notice_dialog(
    parent: tk.Misc,
    *,
    title: str,
    body: str,
    kind: str = "warning",
) -> tk.Toplevel:
    """显示应用内提示，统一弹窗样式和父窗口居中行为。"""

    top = AppDialog(parent, title=title, width=460, height=248, modal=True)
    container = tk.Frame(top.content, bg=APP_BG, padx=24, pady=20)
    container.pack(fill="both", expand=True)
    container.columnconfigure(1, weight=1)
    tone = DANGER if kind == "error" else ACCENT
    tone_bg = DANGER_BG if kind == "error" else ACCENT_SOFT
    marker = tk.Canvas(container, width=38, height=38, bg=APP_BG, highlightthickness=0, borderwidth=0)
    marker.grid(row=0, column=0, rowspan=2, sticky="nw", padx=(0, 14))
    marker.create_oval(2, 2, 36, 36, fill=tone_bg, outline="")
    marker.create_text(19, 19, text="!", fill=tone, font=("Microsoft YaHei UI", 15, "bold"))
    tk.Label(
        container,
        text=title,
        bg=APP_BG,
        fg=TEXT,
        font=("Microsoft YaHei UI", 14, "bold"),
    ).grid(row=0, column=1, sticky="w")
    tk.Label(
        container,
        text=body,
        bg=APP_BG,
        fg=MUTED,
        font=("Microsoft YaHei UI", 10),
        wraplength=350,
        justify="left",
    ).grid(row=1, column=1, sticky="nw", pady=(8, 0))
    PillButton(
        container,
        "知道了",
        top.request_close,
        fill=ACCENT,
        active_fill=ACCENT_ACTIVE,
        height=36,
        width=112,
    ).grid(row=2, column=0, columnspan=2, sticky="e", pady=(22, 0))
    return top


class App(tk.Tk):
    def __init__(self, *, preview_mode: bool = False) -> None:
        # 只对 Tcl 引导阶段的文件读取错误做有限重试；每次先清理失败的根窗口。
        for attempt in range(3):
            try:
                super().__init__()
                break
            except tk.TclError as exc:
                self._discard_failed_tk()
                message = str(exc).lower()
                transient_bootstrap_error = (
                    "can't find a usable" in message
                    or "couldn't read file" in message
                    or "tcl_findlibrary" in message
                )
                if not transient_bootstrap_error or attempt >= 2:
                    raise
                time.sleep(0.05 * (attempt + 1))
        # 生产启动时先在隐藏窗口中完成一次布局，避免用户看到卡片、按钮
        # 逐块跳动。preview_mode 保持原行为，便于布局测试直接控制窗口。
        if not preview_mode:
            self.withdraw()
        self.title(f"守望先锋 B 站直播挂宝 v{__version__}")
        initial_width, initial_height = _initial_window_size(self)
        self.geometry(f"{initial_width}x{initial_height}")
        self.minsize(min(1080, initial_width), min(660, initial_height))
        self.configure(bg=APP_BG)
        self._set_window_icon()

        self.preview_mode = preview_mode
        self.config_data = (
            AppConfig(room_id=DEFAULT_ROOM_ID, auto_claim=False, watch_threads=1)
            if preview_mode
            else load_config()
        )
        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.watcher: LiveWatcher | MultiAccountWatcher | None = None
        self.cookie_capture_thread: threading.Thread | None = None
        self._cookie_capture_cancel = threading.Event()
        self._closing = False
        self.progress_events: list[str] = []
        self.progress_snapshot = ""
        self.log_entries: list[tuple[str, str]] = []
        self.log_view_var = tk.StringVar(value="task")
        self.notification_history: dict[str, float] = {}
        self.notification_failure_history: dict[str, float] = {}
        self.notification_pending: set[str] = set()
        self._ui_images: list[object] = []
        self._sponsor_window: tk.Toplevel | None = None
        self._sponsor_order: SponsorOrder | None = None
        self._sponsor_client: SponsorClient | None = None
        self._sponsor_http_client: SponsorClient | None = None
        self._sponsor_warm_ready = threading.Event()
        self._sponsor_prefetch_ready = threading.Event()
        self._sponsor_warm_started = False
        self._sponsor_order_cache: dict[
            str, tuple[float, SponsorClient, SponsorOrder, bytes]
        ] = {}
        self._sponsor_cache_lock = threading.RLock()
        self._sponsor_order_inflight: dict[str, threading.Event] = {}
        self._sponsor_order_errors: dict[str, str] = {}
        self._sponsor_install_id = (
            "desktop-preview-install"
            if self.preview_mode
            else load_or_create_install_id(SPONSOR_INSTALL_ID_PATH)
        )
        self._sponsor_checkout_intent_id = create_checkout_intent_id()
        if not self.preview_mode:
            self._load_persistent_sponsor_order_cache()
        self._sponsor_poll_job: str | None = None
        self._sponsor_custom_job: str | None = None
        self._sponsor_generation = 0
        self._sponsor_loading = False
        self._sponsor_success_shown = False
        self._sponsor_group_revealed = False
        self._sponsor_auto_refresh_attempts = 0
        self.cookie_var = tk.StringVar(value=self.config_data.cookie)
        self.selected_account_var = tk.StringVar(value=self.config_data.account_name)
        self.account_name_var = tk.StringVar(value=self.config_data.account_name)
        self.editing_account_name: str | None = (
            self.config_data.account_name
            if any(account.name == self.config_data.account_name for account in self.config_data.accounts)
            else None
        )
        self._draft_account_name = self.account_name_var.get() if self.editing_account_name is None else ""
        self.account_checks: dict[str, tk.BooleanVar] = {}
        self.notify_url_var = tk.StringVar(value=self.config_data.notify_url)
        self.room_var = tk.StringVar(value=self.config_data.room_id)
        self.interval_var = tk.IntVar(value=self.config_data.check_interval)
        self.auto_claim_var = tk.BooleanVar(value=self.config_data.auto_claim)
        self.auto_scroll_var = tk.BooleanVar(value=True)
        self.watch_threads_var = tk.IntVar(value=self.config_data.watch_threads)
        self.status_var = tk.StringVar(value="未运行")
        self.room_status_var = tk.StringVar(value=f"直播间：{self.config_data.room_id or '未填写'}")
        self.room_hint_var = tk.StringVar(value=self._room_hint_text(self.config_data.room_id))
        self.task_id_status_var = tk.StringVar(value="任务 ID：按直播间自动获取")
        self.credential_status_var = tk.StringVar(value=f"凭据：{'已填写' if self.config_data.cookie else '未填写'}")
        self.cookie_validation_var = tk.StringVar(value=f"Cookie {'未填写' if not self.config_data.cookie else '已填写'}")
        self._cookie_validation_generation = 0
        self._cookie_validation_cookie = ""
        self.elapsed_status_var = tk.StringVar(value="计时：未开始")
        self.reward_status_var = tk.StringVar(value="领奖：未开始")
        self.status_hint_var = tk.StringVar(value="点击「开始挂宝」启动")
        self.progress_title_var = tk.StringVar(value="未开始")
        self.progress_detail_var = tk.StringVar(value="等待开启挂宝")
        self.started_at: datetime | None = None
        self._activity_target_minutes: list[float] = []
        self._progress_terminal = True
        self.backend_start_var = tk.StringVar(value="启动后更新")
        self.backend_elapsed_var = tk.StringVar(value="启动后更新")
        self.backend_next_var = tk.StringVar(value="启动后更新")
        self.backend_network_var = tk.StringVar(value="未启动")
        self.reward_title_var = tk.StringVar(value="未开始")
        self.reward_detail_var = tk.StringVar(value="等待任务检查")
        self.advanced_visible_var = tk.BooleanVar(value=True)
        self.status_label: ttk.Label | None = None
        self._compact_layout = False
        self._narrow_layout = False
        self._responsive_debounce_job: str | None = None

        self._configure_style()
        self._build_ui()
        if self.preview_mode:
            self._sponsor_warm_ready.set()
            self._sponsor_prefetch_ready.set()
        else:
            self.update_idletasks()
            self.deiconify()
            self.lift()
            self.focus_force()
            try:
                self.attributes("-topmost", True)
                self.after(200, lambda: self.attributes("-topmost", False))
            except Exception:
                pass
            # 先让主界面完成首帧，再进行赞助服务的后台预热。旧逻辑在
            # 控件构建前就启动网络、二维码和缓存写入，会与 Tk 首次绘制
            # 争用 CPU / I/O，造成窗口刚出现时拖动、点击都有顿挫感。
            self.after(700, self._warm_sponsor_service)
            self.after(60000, self._cleanup_sponsor_cache)
        self.after(1000, self._poll_watch_status)
        self.after(100, self._clear_initial_focus)
        self.after(200, self._drain_logs)

    def _discard_failed_tk(self) -> None:
        # Tk can allocate its root before initialization raises. Replacing self.tk
        # without destroying it leaves a visible "tk" window and old Tcl commands.
        interpreter = self.__dict__.get("tk")
        if interpreter is not None:
            try:
                interpreter.call("destroy", ".")
            except tk.TclError:
                pass  # The failure may have happened before Tk created a window.
            for name in set(self.__dict__.get("_tclCommands") or ()):
                try:
                    interpreter.deletecommand(name)
                except tk.TclError:
                    pass  # A partially initialized command may not exist yet.
        if getattr(tk, "_default_root", None) is self:
            tk._default_root = None
        self._tclCommands = None
        self._tkloaded = False
        self.tk = None

    def _set_window_icon(self) -> None:
        icon_path = _resource_path("assets/app.ico")
        if icon_path.exists():
            try:
                self.iconbitmap(default=str(icon_path))
            except tk.TclError:
                pass

    def report_callback_exception(self, exc: type[BaseException], value: BaseException, tb: object) -> None:
        detail = "".join(traceback.format_exception(exc, value, tb))
        APP_DIR.mkdir(parents=True, exist_ok=True)
        log_path = APP_DIR / "crash.log"
        log_path.write_text(detail, encoding="utf-8")
        self._log(f"界面操作异常，详情已写入：{log_path}")
        build_notice_dialog(
            self,
            title="程序异常",
            body=f"发生异常，详情已写入：\n{log_path}\n\n{value}",
            kind="error",
        )

    def _show_notice(self, title: str, body: str, *, kind: str = "warning") -> tk.Toplevel:
        return build_notice_dialog(self, title=title, body=body, kind=kind)

    def _configure_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        font = ("Microsoft YaHei UI", 10)
        style.configure(".", font=font, background=APP_BG, foreground=TEXT)
        style.configure("App.TFrame", background=APP_BG)
        style.configure("Surface.TFrame", background=SURFACE, borderwidth=0, relief="flat")
        style.configure("Rail.TFrame", background=SURFACE, borderwidth=0, relief="flat")
        style.configure("StepItem.TFrame", background=SOFT_SURFACE, borderwidth=0, relief="flat")
        style.configure("Header.TFrame", background=APP_BG)
        style.configure("ActionBar.TFrame", background=SURFACE, borderwidth=0, relief="flat")
        style.configure("Step.TFrame", background=SOFT_SURFACE)
        style.configure("Body.TLabel", background=APP_BG, foreground=TEXT)
        style.configure("Muted.TLabel", background=APP_BG, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("RailMuted.TLabel", background=APP_BG, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("RailTitle.TLabel", background=APP_BG, foreground=TEXT, font=("Microsoft YaHei UI", 11, "bold"))
        style.configure("StepItemTitle.TLabel", background=SOFT_SURFACE, foreground=TEXT, font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("StepItemText.TLabel", background=SOFT_SURFACE, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("PageTitle.TLabel", background=APP_BG, foreground=TEXT, font=("Microsoft YaHei UI", 15, "bold"))
        style.configure("PageSubtitle.TLabel", background=APP_BG, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("FreeNoticeTitle.TLabel", background=WARNING_BG, foreground="#9a3412", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("FreeNoticeBody.TLabel", background=WARNING_BG, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("FreeNoticeLink.TLabel", background=WARNING_BG, foreground="#2563eb", font=("Microsoft YaHei UI", 9, "underline"))
        style.configure("Eyebrow.TLabel", background=APP_BG, foreground=MUTED, font=("Microsoft YaHei UI", 8, "bold"))
        style.configure("SectionTitle.TLabel", background=APP_BG, foreground=TEXT, font=("Microsoft YaHei UI", 12, "bold"))
        style.configure("StepTitle.TLabel", background=SOFT_SURFACE, foreground=ACCENT, font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("StepText.TLabel", background=SOFT_SURFACE, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("Status.TLabel", background=HEADER_BG, foreground=MUTED, padding=(0, 0), font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("StatusRunning.TLabel", background=HEADER_BG, foreground=SUCCESS, padding=(0, 0), font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Version.TLabel", background=APP_BG, foreground=MUTED, padding=(0, 0), font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("TEntry", padding=(10, 8), fieldbackground=SOFT_SURFACE, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER)
        style.configure("TSpinbox", padding=(10, 8), fieldbackground=SOFT_SURFACE, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER)
        style.configure("TCombobox", padding=(8, 7), fieldbackground=SOFT_SURFACE, background=SOFT_SURFACE, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, arrowcolor=MUTED)
        style.map("TCombobox", fieldbackground=[("readonly", SOFT_SURFACE)], selectbackground=[("readonly", SOFT_SURFACE)], selectforeground=[("readonly", TEXT)])
        try:
            style.layout(
                "Vertical.TScrollbar",
                [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [("Vertical.Scrollbar.thumb", {"unit": "1", "sticky": "nswe"})]})],
            )
        except tk.TclError:
            pass
        style.configure(
            "Vertical.TScrollbar",
            width=8,
            gripcount=0,
            background="#d4deeb",
            troughcolor=FIELD_BG,
            bordercolor=FIELD_BG,
            lightcolor=FIELD_BG,
            darkcolor=FIELD_BG,
            arrowcolor=FIELD_BG,
            relief="flat",
            borderwidth=0,
        )

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        commandbar = tk.Frame(self, bg=HEADER_BG, height=52, highlightthickness=0, borderwidth=0)
        self.commandbar = commandbar
        commandbar.grid(row=0, column=0, sticky="ew")
        commandbar.grid_propagate(False)
        commandbar.columnconfigure(0, weight=1)
        commandbar.rowconfigure(0, weight=1)
        tk.Frame(commandbar, bg=BORDER, height=1, highlightthickness=0, borderwidth=0).place(
            relx=0,
            rely=1,
            relwidth=1,
            anchor="sw",
        )

        brand = tk.Frame(commandbar, bg=HEADER_BG, highlightthickness=0, borderwidth=0)
        self.brand = brand
        brand.grid(row=0, column=0, sticky="w", padx=20)
        logo = tk.Canvas(brand, width=30, height=30, bg=HEADER_BG, highlightthickness=0, borderwidth=0)
        self.brand_logo = logo
        logo.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 10))
        self._draw_brand_logo(logo)
        tk.Label(brand, text="守望先锋 B站直播挂宝", bg=HEADER_BG, fg=TEXT, font=("Microsoft YaHei UI", 13, "bold")).grid(row=0, column=1, sticky="w")
        sub = tk.Frame(brand, bg=HEADER_BG, highlightthickness=0, borderwidth=0)
        sub.grid(row=1, column=1, sticky="w")
        tk.Label(sub, text="Bilibili Drops Helper", bg=HEADER_BG, fg=MUTED, font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(0, 6))
        tk.Label(sub, text=f"v{__version__}", bg=ACCENT_SOFT, fg=ACCENT, font=("Microsoft YaHei UI", 7, "bold"), padx=5, pady=0).pack(side="left")

        cmd_right = tk.Frame(commandbar, bg=HEADER_BG, highlightthickness=0, borderwidth=0)
        cmd_right.place(relx=1.0, rely=0.5, anchor="e", x=-24)
        status_pill = RoundedPanel(cmd_right, fill=SOFT_SURFACE, background=HEADER_BG, radius=12, padding=(10, 4), min_height=26, width=88, outline=BORDER, shadow=False, auto_height=False, auto_width=True)
        status_pill.pack(side="right")
        self.status_pill = status_pill
        self.cmd_status_dot = self._status_dot(status_pill.inner, color=SUCCESS if getattr(self, "watcher", None) and self.watcher.running else FAINT, background=SOFT_SURFACE, size=10)
        self.cmd_status_dot.pack(side="left", padx=(0, 6))
        tk.Label(status_pill.inner, textvariable=self.status_var, bg=SOFT_SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")

        body = tk.Frame(self, bg=APP_BG, highlightthickness=0, borderwidth=0)
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1, minsize=340)
        body.columnconfigure(1, weight=2, minsize=560)
        body.rowconfigure(0, weight=1)
        self.body = body

        side = tk.Frame(body, bg=APP_BG, highlightthickness=0, borderwidth=0)
        side.grid(row=0, column=0, sticky="nsew", padx=(16, 8), pady=(12, 12))
        side.columnconfigure(0, weight=1)
        side.rowconfigure(0, weight=1)

        work = tk.Frame(body, bg=APP_BG, highlightthickness=0, borderwidth=0)
        work.grid(row=0, column=1, sticky="nsew", padx=(8, 16), pady=(12, 12))
        work.columnconfigure(0, weight=1)
        work.rowconfigure(0, weight=1)

        self._build_settings_workspace(side)
        self._build_monitor_workspace(work)
        self._refresh_auto_claim_button()

        statusbar = tk.Frame(self, bg=HEADER_BG, height=40, highlightthickness=0, borderwidth=0)
        self.statusbar = statusbar
        statusbar.grid(row=2, column=0, sticky="ew")
        statusbar.grid_propagate(False)
        statusbar.columnconfigure(1, weight=1)
        tk.Frame(statusbar, bg=BORDER, height=1, highlightthickness=0, borderwidth=0).place(relx=0, rely=0, relwidth=1, anchor="nw")
        status_left = tk.Frame(statusbar, bg=HEADER_BG, highlightthickness=0, borderwidth=0)
        status_left.grid(row=0, column=0, sticky="w", padx=24)
        tk.Label(status_left, text=f"版本: v{__version__}", bg=HEADER_BG, fg=MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")

        status_right = tk.Frame(statusbar, bg=HEADER_BG, highlightthickness=0, borderwidth=0)
        status_right.grid(row=0, column=1, sticky="e", padx=24)
        tk.Label(status_right, text="永久免费 · 赞助不影响功能", bg=HEADER_BG, fg="#a97412", font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(0, 16))
        self._footer_link(status_right, "支持作者", self._show_sponsor_dialog, icon="sponsor", accent=True).pack(side="left", padx=(0, 14))
        self._footer_link(status_right, "开源地址", self._open_source_url, icon="source", accent=True).pack(side="left", padx=(0, 14))
        self._footer_link(status_right, "帮助", self._show_onboarding_guide, icon="help").pack(side="left", padx=(0, 14))
        self._footer_link(status_right, "关于", self._show_about_dialog, icon="about").pack(side="left")
        self.after_idle(self._refresh_room_placeholder)
        self.bind("<Configure>", self._on_window_configure)
        self.after_idle(self._refresh_responsive_layout)

    def _build_step_strip(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="流程", style="RailTitle.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(
            parent,
            text="获取 Cookie、确认直播间、开始挂宝、领取奖励",
            style="RailMuted.TLabel",
            wraplength=880,
        ).grid(row=0, column=1, columnspan=3, sticky="ew", padx=(16, 0))

    def _build_settings_workspace(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)

        settings_canvas = tk.Canvas(parent, bg=APP_BG, highlightthickness=0, borderwidth=0)
        settings_canvas.grid(row=0, column=0, sticky="nsew")
        settings_scrollbar = ttk.Scrollbar(parent, orient="vertical", command=settings_canvas.yview, style="Vertical.TScrollbar")
        settings_scrollbar.grid(row=0, column=1, sticky="ns", padx=(2, 0))

        def _on_settings_scroll(first, last):
            try:
                first_f, last_f = float(first), float(last)
            except (ValueError, TypeError):
                first_f, last_f = 0.0, 1.0
            settings_scrollbar.set(first, last)
            if first_f <= 0.001 and last_f >= 0.999:
                settings_scrollbar.grid_remove()
            else:
                settings_scrollbar.grid()

        settings_canvas.configure(yscrollcommand=_on_settings_scroll)
        settings_scrollbar.grid_remove()
        settings_host = tk.Frame(settings_canvas, bg=APP_BG, highlightthickness=0, borderwidth=0)
        settings_host.columnconfigure(0, weight=1)
        settings_host.rowconfigure(0, weight=1)
        settings_window = settings_canvas.create_window(0, 0, anchor="nw", window=settings_host)
        def _on_canvas_configure(event: tk.Event) -> None:
            ch = settings_host.winfo_reqheight()
            settings_canvas.itemconfigure(
                settings_window,
                width=max(1, event.width),
                height=max(event.height, ch),
            )
        settings_canvas.bind("<Configure>", _on_canvas_configure)
        settings_host.bind(
            "<Configure>",
            lambda _event: settings_canvas.configure(scrollregion=settings_canvas.bbox("all")),
        )
        self.settings_canvas = settings_canvas
        self.bind_all("<MouseWheel>", self._scroll_settings_workspace, add="+")

        credential_panel = RoundedPanel(settings_host, fill=SURFACE, background=APP_BG, radius=12, padding=(16, 10), min_height=530, outline=BORDER, shadow=True, auto_height=True)
        self.credential_panel = credential_panel
        credential_panel.grid(row=0, column=0, sticky="nsew")
        cookie = credential_panel.inner
        cookie.columnconfigure(0, weight=1)
        cookie.rowconfigure(3, weight=1)

        card_header = tk.Frame(cookie, bg=SURFACE, highlightthickness=0, borderwidth=0)
        card_header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        card_header.columnconfigure(0, weight=1)
        self._section_title(card_header, "账号与凭据", "credential", background=SURFACE).grid(row=0, column=0, sticky="w")
        LabelButton(
            card_header,
            "+ 添加账号",
            self._new_account,
            fill=ACCENT_SOFT,
            foreground=ACCENT,
            active_fill=ACCENT_SOFT_ACTIVE,
            height=26,
            width=78,
            font=("Microsoft YaHei UI", 8, "bold"),
            radius=8,
        ).grid(row=0, column=1, sticky="e")

        account = tk.Frame(cookie, bg=SURFACE, highlightthickness=0, borderwidth=0)
        account.grid(row=1, column=0, sticky="ew", pady=(0, 2))
        account.columnconfigure(0, weight=1)

        tk.Label(account, text="挂机账号 · 勾选参与挂机，切换编辑账号", bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8, "bold")).grid(row=0, column=0, sticky="w", pady=(0, 4))
        self._account_check_frame = tk.Frame(account, bg=SURFACE, highlightthickness=0, borderwidth=0)
        self._account_check_frame.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        self._build_account_checklist()

        tk.Label(account, text="账号名称", bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8, "bold")).grid(row=2, column=0, sticky="w")
        self.account_editor_status_var = tk.StringVar(value="")
        tk.Label(account, textvariable=self.account_editor_status_var, bg=SURFACE, fg=ACCENT,
                 font=("Microsoft YaHei UI", 8)).grid(row=2, column=0, sticky="e")
        account_entry_box = RoundedPanel(account, fill=FIELD_BG, background=SURFACE, radius=8, padding=(10, 5), min_height=32, outline=BORDER, shadow=False, auto_height=False)
        account_entry_box.grid(row=3, column=0, sticky="ew", pady=(3, 6))
        account_entry_box.inner.columnconfigure(0, weight=1)
        tk.Entry(account_entry_box.inner, textvariable=self.account_name_var, borderwidth=0, relief="flat", bg=FIELD_BG, fg=TEXT, insertbackground=TEXT, font=("Microsoft YaHei UI", 9)).grid(row=0, column=0, sticky="ew")

        tk.Label(account, text="直播间房号", bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8, "bold")).grid(row=4, column=0, sticky="w")

        room_box = RoundedPanel(account, fill=FIELD_BG, background=SURFACE, radius=8, padding=(10, 4), min_height=32, outline=BORDER, shadow=False, auto_height=False)
        room_box.grid(row=5, column=0, sticky="ew", pady=(3, 0))
        room_box.inner.columnconfigure(0, weight=1)
        self.room_entry = tk.Entry(room_box.inner, textvariable=self.room_var, borderwidth=0, relief="flat", bg=FIELD_BG, fg=TEXT, insertbackground=TEXT, font=("Microsoft YaHei UI", 9))
        self.room_entry.grid(row=0, column=0, sticky="ew")
        self.room_placeholder = tk.Label(room_box.inner, text="填写直播间房号或链接", bg=FIELD_BG, fg=FAINT, font=("Microsoft YaHei UI", 8))
        self.room_placeholder.grid(row=0, column=0, sticky="w")
        self.room_placeholder.bind("<Button-1>", lambda _event: self.room_entry.focus_set())
        self.room_entry.bind("<FocusIn>", lambda _event: self._refresh_room_placeholder())
        self.room_entry.bind("<FocusOut>", lambda _event: self._refresh_room_placeholder())
        self.room_var.trace_add("write", lambda *_args: self._refresh_room_placeholder())

        self.reset_room_button = LabelButton(
            room_box.inner,
            "恢复默认",
            self._reset_room_id,
            fill=SECONDARY,
            foreground=MUTED,
            active_fill=SECONDARY_ACTIVE,
            height=22,
            width=56,
            font=("Microsoft YaHei UI", 8),
            radius=7,
        )
        self.reset_room_button.grid(row=0, column=1, sticky="e", padx=(6, 4))
        self.open_room_button = LabelButton(
            room_box.inner,
            "打开B站",
            self._open_live_room,
            fill=ACCENT_SOFT,
            foreground=ACCENT,
            active_fill=ACCENT_SOFT_ACTIVE,
            height=22,
            width=56,
            font=("Microsoft YaHei UI", 8),
            radius=7,
        )
        self.open_room_button.grid(row=0, column=2, sticky="e")

        self._soft_divider(cookie).grid(row=2, column=0, sticky="ew", pady=(6, 6))

        flow = tk.Frame(cookie, bg=SURFACE, highlightthickness=0, borderwidth=0)
        flow.grid(row=3, column=0, sticky="nsew")
        flow.columnconfigure(0, weight=1)
        flow.rowconfigure(7, weight=1)

        capture_header = tk.Frame(flow, bg=SURFACE, highlightthickness=0, borderwidth=0)
        capture_header.grid(row=0, column=0, sticky="ew")
        capture_header.columnconfigure(0, weight=1)
        tk.Label(capture_header, text="凭据获取", bg=SURFACE, fg=TEXT, font=("Microsoft YaHei UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        tk.Label(capture_header, text="推荐方式", bg=SURFACE, fg=ACCENT, font=("Microsoft YaHei UI", 8, "bold")).grid(row=0, column=1, sticky="e")
        LabelButton(flow, "自动获取 Cookie", self._capture_cookie, fill=PRIMARY, foreground="#ffffff", active_fill=PRIMARY_ACTIVE, height=34, font=("Microsoft YaHei UI", 9, "bold"), radius=8, shadow=False).grid(row=1, column=0, sticky="ew", pady=(4, 0))
        LabelButton(flow, "只打开登录页（手动）", self._open_cookie_login_page, fill=SECONDARY, foreground=TEXT, active_fill=SECONDARY_ACTIVE, height=32, font=("Microsoft YaHei UI", 9), radius=8, outline=BUTTON_OUTLINE).grid(row=2, column=0, sticky="ew", pady=(4, 0))

        self._soft_divider(flow).grid(row=3, column=0, sticky="ew", pady=(5, 5))

        cookie_header = tk.Frame(flow, bg=SURFACE, highlightthickness=0, borderwidth=0)
        cookie_header.grid(row=4, column=0, sticky="ew")
        cookie_header.columnconfigure(0, weight=1)
        tk.Label(cookie_header, text="Cookie 内容", bg=SURFACE, fg=TEXT, font=("Microsoft YaHei UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        tk.Label(cookie_header, textvariable=self.cookie_validation_var, bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8, "bold")).grid(row=0, column=1, sticky="e")

        cookie_box = RoundedPanel(flow, fill=FIELD_BG, background=SURFACE, radius=8, padding=(4, 4), min_height=80, outline=BORDER, shadow=False, auto_height=False)
        self.cookie_box = cookie_box
        cookie_box.grid(row=5, column=0, sticky="ew", pady=(3, 0))
        cookie_box.inner.columnconfigure(0, weight=1)
        cookie_box.inner.rowconfigure(0, weight=1)
        self.cookie_text = tk.Text(cookie_box.inner, height=3, wrap="word", undo=True, borderwidth=0, relief="flat", bg=FIELD_BG, fg=TEXT, insertbackground=TEXT, highlightthickness=0, padx=10, pady=6, font=("Consolas", 9))
        self.cookie_text.grid(row=0, column=0, sticky="nsew")
        initial_cookie = self.cookie_var.get()
        self.cookie_text.insert("1.0", initial_cookie)
        self.cookie_empty_label = tk.Label(cookie_box.inner, text="等待 Cookie 写入", bg=FIELD_BG, fg=FAINT, font=("Microsoft YaHei UI", 9))
        if not initial_cookie.strip():
            self.cookie_empty_label.place(relx=0.5, rely=0.5, anchor="center")
        self.cookie_empty_label.bind("<Button-1>", lambda _event: (self.cookie_empty_label.place_forget(), self.cookie_text.focus_set()))
        self.cookie_text.bind("<KeyRelease>", lambda _event: self._refresh_cookie_placeholder())
        self.cookie_text.bind("<FocusIn>", lambda _event: self._refresh_cookie_placeholder())
        self.cookie_text.bind("<FocusOut>", lambda _event: self._refresh_cookie_placeholder())
        def _on_cookie_modified(_event: tk.Event | None = None) -> None:
            if self.cookie_text.edit_modified():
                self.cookie_text.edit_modified(False)
                if (self.__dict__.get("_cookie_validation_running", False)
                        and self.cookie_text.get("1.0", "end").strip() != self._cookie_validation_cookie):
                    self._reset_cookie_validation()
                self._refresh_cookie_placeholder()
        self.cookie_text.bind("<<Modified>>", _on_cookie_modified)
        self.after_idle(self._refresh_cookie_placeholder)

        cookie_actions = tk.Frame(flow, bg=SURFACE, highlightthickness=0, borderwidth=0)
        cookie_actions.grid(row=6, column=0, sticky="ew", pady=(6, 0))
        cookie_actions.columnconfigure((0, 1), weight=1, uniform="cookie_actions")
        cookie_actions.columnconfigure((2, 3), weight=0)
        self.save_account_button = LabelButton(cookie_actions, "保存修改", self._save_account, fill=PRIMARY, foreground="#ffffff", active_fill=PRIMARY_ACTIVE, height=32, font=("Microsoft YaHei UI", 8, "bold"), radius=8, outline="")
        self.save_account_button.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.cancel_account_button = LabelButton(cookie_actions, "取消修改", self._cancel_account_edit, fill=SECONDARY, foreground=TEXT, active_fill=SECONDARY_ACTIVE, height=32, font=("Microsoft YaHei UI", 8), radius=8, outline=BUTTON_OUTLINE)
        self.cancel_account_button.grid(row=0, column=1, sticky="ew", padx=(0, 6))
        self.cookie_validate_button = LabelButton(cookie_actions, "B站验证", self._validate_cookie_text, fill=SECONDARY, foreground=MUTED, active_fill=SECONDARY_ACTIVE, height=32, width=64, font=("Microsoft YaHei UI", 8), radius=8, outline=BUTTON_OUTLINE)
        self.cookie_validate_button.grid(row=0, column=2, sticky="e", padx=(0, 4))
        LabelButton(cookie_actions, "清空", self._clear_cookie_text, fill=SECONDARY, foreground=MUTED, active_fill=SECONDARY_ACTIVE, height=32, width=50, font=("Microsoft YaHei UI", 8), radius=8, outline=BUTTON_OUTLINE).grid(row=0, column=3, sticky="e")
        self._refresh_account_editor_actions()

        tk.Frame(flow, bg=SURFACE, highlightthickness=0, borderwidth=0).grid(row=7, column=0, sticky="nsew")

        sec_badge = RoundedPanel(
            flow,
            fill=SOFT_SURFACE,
            background=SURFACE,
            radius=8,
            padding=(10, 7),
            outline=BORDER,
            shadow=False,
            auto_height=True,
        )
        sec_badge.grid(row=8, column=0, sticky="ew", pady=(8, 0))
        sec_inner = sec_badge.inner
        sec_inner.columnconfigure(0, weight=1)
        tk.Label(
            sec_inner,
            text="🔒 账号凭据仅保存在本机，不会上传至任何第三方服务器",
            bg=SOFT_SURFACE,
            fg=MUTED,
            font=("Microsoft YaHei UI", 8),
            anchor="center",
        ).grid(row=0, column=0, sticky="ew")

        hidden = tk.Frame(parent, bg=APP_BG, highlightthickness=0, borderwidth=0)
        hidden.grid(row=1, column=0, sticky="ew")
        task_ids_box = tk.Frame(hidden, bg=APP_BG)
        task_ids_box.grid(row=0, column=0)
        task_ids_box.columnconfigure(0, weight=1)
        self.task_ids_text = tk.Text(task_ids_box, height=1, width=1, wrap="word", undo=True, borderwidth=0, relief="flat", bg=APP_BG, fg=TEXT, insertbackground=TEXT, highlightthickness=0)
        self.task_ids_text.grid(row=0, column=0)
        self.task_ids_text.insert("1.0", self.config_data.task_ids)
        hidden.grid_remove()

    def _scroll_settings_workspace(self, event: tk.Event) -> str | None:
        canvas = getattr(self, "settings_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return None
        pointer_x = self.winfo_pointerx()
        pointer_y = self.winfo_pointery()
        left = canvas.winfo_rootx()
        top = canvas.winfo_rooty()
        if not (left <= pointer_x < left + canvas.winfo_width() and top <= pointer_y < top + canvas.winfo_height()):
            return None
        scrollregion = canvas.bbox("all")
        if not scrollregion or scrollregion[3] <= canvas.winfo_height():
            return None
        delta = int(getattr(event, "delta", 0) or 0)
        if delta:
            canvas.yview_scroll(-1 if delta > 0 else 1, "units")
            return "break"
        return None

    def _credential_flow_header(self, parent: tk.Misc, number: str, title: str, status: str, *, row: int) -> None:
        header = tk.Frame(parent, bg=GLASS, highlightthickness=0, borderwidth=0)
        header.grid(row=row, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        self._step_badge(header, number, active=number == "1").grid(row=0, column=0, sticky="w", padx=(0, 10))
        tk.Label(header, text=title, bg=GLASS, fg=TEXT, font=("Microsoft YaHei UI", 12, "bold")).grid(row=0, column=1, sticky="w")
        tk.Label(header, text=status, bg=GLASS, fg=FAINT, font=("Microsoft YaHei UI", 8, "bold")).grid(row=0, column=2, sticky="e")

    def _step_badge(self, parent: tk.Misc, number: str, *, active: bool = False) -> tk.Canvas:
        fill = ACCENT if active else "#dbe5f2"
        foreground = "#ffffff" if active else MUTED
        badge = tk.Canvas(parent, width=24, height=24, bg=GLASS, highlightthickness=0, borderwidth=0)
        badge.create_oval(1, 1, 23, 23, fill=fill, outline="")
        badge.create_text(12, 12, text=number, fill=foreground, font=("Microsoft YaHei UI", 8, "bold"))
        return badge

    def _soft_divider(self, parent: tk.Misc) -> tk.Frame:
        return tk.Frame(parent, bg="#eef3f8", height=1, highlightthickness=0, borderwidth=0)

    def _credential_step_chip(self, parent: tk.Misc, column: int, number: str, text: str, *, active: bool) -> tk.Misc:
        del column
        foreground = TEXT if active else MUTED
        step = tk.Frame(parent, bg=GLASS, highlightthickness=0, borderwidth=0)
        step.columnconfigure(1, weight=1)
        tk.Label(step, text=number, bg=GLASS, fg=MUTED, font=("Microsoft YaHei UI", 8), width=2).grid(row=0, column=0, sticky="w", padx=(0, 4))
        tk.Label(step, text=text, bg=GLASS, fg=foreground, font=("Microsoft YaHei UI", 8, "bold" if active else "normal")).grid(row=0, column=1, sticky="w")
        return step

    def _credential_step(self, parent: tk.Misc, column: int, number: str, text: str, *, active: bool) -> tk.Frame:
        bg = SURFACE if active else GLASS
        fg = ACCENT if active else MUTED
        frame = tk.Frame(parent, bg=bg, highlightthickness=0, borderwidth=0)
        dot = tk.Label(frame, text=number, bg=ACCENT if active else "#e7edf6", fg="#ffffff" if active else MUTED, font=("Microsoft YaHei UI", 8, "bold"), width=2)
        dot.pack(side="left", padx=(6, 5), pady=7)
        tk.Label(frame, text=text, bg=bg, fg=fg, font=("Microsoft YaHei UI", 8, "bold")).pack(side="left", padx=(0, 6))
        return frame


    def _build_cookie_card(self, parent: ttk.Frame) -> None:
        card = self._card(
            parent,
            row=1,
            column=0,
            title="登录 Cookie",
            subtitle="自动打开独立 Edge/Chrome。登录成功后会回填 Cookie 并关闭窗口。",
            sticky="nsew",
            min_height=205,
            subtitle_wrap=310,
            padx=(0, 14),
        )
        card.columnconfigure(0, weight=1)
        card.columnconfigure(1, weight=1)
        card.rowconfigure(7, weight=1)

        ttk.Label(card, text="并行账号（勾选要挂的）", style="Body.TLabel").grid(row=2, column=0, sticky="w", pady=(10, 0))
        ttk.Label(card, text="账号名称", style="Body.TLabel").grid(row=2, column=1, sticky="w", padx=(8, 0), pady=(10, 0))
        self._account_check_frame = tk.Frame(card, bg=APP_BG)
        self._account_check_frame.grid(row=3, column=0, sticky="new", pady=(6, 8), padx=(0, 8))
        self._build_account_checklist()
        account_box = RoundedPanel(card, fill=SOFT_SURFACE, background=APP_BG, radius=13, padding=(10, 6), min_height=36, outline=BORDER, shadow=False, auto_height=False)
        account_box.grid(row=3, column=1, sticky="new", pady=(6, 8), padx=(8, 0))
        account_box.inner.columnconfigure(0, weight=1)
        account_entry = tk.Entry(account_box.inner, textvariable=self.account_name_var, borderwidth=0, relief="flat", bg=SOFT_SURFACE, fg=TEXT, insertbackground=TEXT, font=("Microsoft YaHei UI", 10))
        account_entry.grid(row=0, column=0, sticky="ew")

        PillButton(card, "保存账号", self._save_account, fill=SOFT_SURFACE, foreground=TEXT, active_fill=SECONDARY_ACTIVE, height=34).grid(row=4, column=0, sticky="ew", pady=(0, 10), padx=(0, 8))
        PillButton(card, "删除账号", self._delete_account, fill=DANGER_BG, foreground=DANGER, active_fill="#ffe4e6", height=34).grid(row=4, column=1, sticky="ew", pady=(0, 10), padx=(8, 0))

        PillButton(card, "自动获取 Cookie", self._capture_cookie, fill=ACCENT, active_fill=ACCENT_ACTIVE).grid(row=5, column=0, sticky="ew", pady=(0, 10), padx=(0, 8))
        PillButton(card, "只打开登录页", self._open_cookie_login_page, fill=SOFT_SURFACE, foreground=TEXT, active_fill=SECONDARY_ACTIVE).grid(row=5, column=1, sticky="ew", pady=(0, 10), padx=(8, 0))

        ttk.Label(card, text="Cookie 内容", style="Body.TLabel").grid(row=6, column=0, columnspan=2, sticky="w")
        cookie_box = RoundedPanel(card, fill=SOFT_SURFACE, background=APP_BG, radius=14, padding=(4, 4), min_height=72, outline=BORDER, shadow=False)
        cookie_box.grid(row=7, column=0, columnspan=2, sticky="nsew", pady=(6, 0))
        cookie_box.inner.columnconfigure(0, weight=1)
        cookie_box.inner.rowconfigure(0, weight=1)
        self.cookie_text = tk.Text(
            cookie_box.inner,
            height=2,
            wrap="word",
            undo=True,
            borderwidth=0,
            relief="flat",
            bg=SOFT_SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            highlightthickness=0,
            padx=8,
            pady=6,
            font=("Consolas", 9),
        )
        self.cookie_text.grid(row=0, column=0, sticky="nsew")
        self.cookie_text.insert("1.0", self.cookie_var.get())

    def _build_task_card(self, parent: ttk.Frame) -> None:
        card = self._card(
            parent,
            row=1,
            column=1,
            title="直播与任务",
            subtitle="连接数表示独立观看请求；B 站可能合并入账，真实分钟数以任务进度为准。",
            sticky="nsew",
            subtitle_wrap=310,
            padx=(14, 0),
        )
        card.columnconfigure(0, weight=1)
        card.columnconfigure(1, weight=1)

        ttk.Label(card, text="直播间号或链接", style="Body.TLabel").grid(row=2, column=0, columnspan=2, sticky="w", pady=(10, 0))
        room_box = RoundedPanel(card, fill=SOFT_SURFACE, background=APP_BG, radius=14, padding=(12, 7), min_height=48, outline=BORDER, shadow=False)
        room_box.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 10))
        room_box.inner.columnconfigure(0, weight=1)
        room_entry = tk.Entry(
            room_box.inner,
            textvariable=self.room_var,
            borderwidth=0,
            relief="flat",
            bg=SOFT_SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            font=("Microsoft YaHei UI", 10),
        )
        room_entry.grid(row=0, column=0, sticky="ew")

        ttk.Label(card, text="检查间隔（秒）", style="Body.TLabel").grid(row=4, column=0, sticky="w")
        ttk.Label(card, text=f"观看线程数 (最多 {MAX_WATCH_THREADS})", style="Body.TLabel").grid(row=4, column=1, sticky="w", padx=(14, 0))

        NumberInput(card, self.interval_var, minimum=MIN_CHECK_INTERVAL, maximum=MAX_CHECK_INTERVAL).grid(row=5, column=0, sticky="ew", pady=(6, 6))
        NumberInput(card, self.watch_threads_var, minimum=1, maximum=MAX_WATCH_THREADS).grid(row=5, column=1, sticky="ew", padx=(14, 0), pady=(6, 6))
        ttk.Label(card, text="自动领奖", style="Body.TLabel").grid(row=6, column=0, sticky="w", pady=(4, 0))
        self.auto_claim_button = PillButton(card, "已开启", self._toggle_auto_claim, fill=SUCCESS, active_fill=SUCCESS_ACTIVE)
        self.auto_claim_button.grid(row=6, column=1, sticky="ew", padx=(14, 0), pady=(2, 8))
        self._refresh_auto_claim_button()
        ttk.Label(card, text="任务 ID（可留空）", style="Body.TLabel").grid(row=7, column=0, sticky="w", pady=(8, 0))
        ttk.Label(card, text="通知 URL（可留空）", style="Body.TLabel").grid(row=7, column=1, sticky="w", padx=(14, 0), pady=(8, 0))

        task_ids_box = RoundedPanel(card, fill=SOFT_SURFACE, background=APP_BG, radius=14, padding=(4, 4), min_height=44, outline=BORDER, shadow=False)
        task_ids_box.grid(row=8, column=0, sticky="ew", pady=(6, 0))
        task_ids_box.inner.columnconfigure(0, weight=1)
        task_ids_box.inner.rowconfigure(0, weight=1)
        self.task_ids_text = tk.Text(
            task_ids_box.inner,
            height=1,
            wrap="word",
            undo=True,
            borderwidth=0,
            relief="flat",
            bg=SOFT_SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            highlightthickness=0,
            padx=8,
            pady=6,
            font=("Consolas", 9),
        )
        self.task_ids_text.grid(row=0, column=0, sticky="nsew")
        self.task_ids_text.insert("1.0", self.config_data.task_ids)

        notify_box = RoundedPanel(card, fill=SOFT_SURFACE, background=APP_BG, radius=14, padding=(12, 7), min_height=44, outline=BORDER, shadow=False)
        notify_box.grid(row=8, column=1, sticky="ew", padx=(14, 0), pady=(6, 0))
        notify_box.inner.columnconfigure(0, weight=1)
        notify_entry = tk.Entry(
            notify_box.inner,
            textvariable=self.notify_url_var,
            borderwidth=0,
            relief="flat",
            bg=SOFT_SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            font=("Microsoft YaHei UI", 10),
        )
        notify_entry.grid(row=0, column=0, sticky="ew")

    def _surface_rule(self, parent: tk.Misc, row: int) -> None:
        rule = tk.Frame(parent, bg="#edf3fa", height=1, highlightthickness=0, borderwidth=0)
        rule.grid(row=row, column=0, sticky="ew")

    def _section_title(self, parent: tk.Misc, text: str, icon: str, *, background: str = GLASS) -> tk.Frame:
        del icon
        title = tk.Frame(parent, bg=background, highlightthickness=0, borderwidth=0)
        mark = tk.Frame(title, bg=ACCENT, width=3, height=15, highlightthickness=0, borderwidth=0)
        mark.pack(side="left", padx=(0, 9), pady=(3, 0))
        mark.pack_propagate(False)
        tk.Label(title, text=text, bg=background, fg=TEXT, font=("Microsoft YaHei UI", 13, "bold")).pack(side="left")
        return title

    def _draw_title_icon(self, canvas: tk.Canvas, icon: str) -> None:
        canvas.delete("all")
        if Image is not None and ImageDraw is not None and ImageTk is not None:
            try:
                scale = 4
                size = 24
                image = Image.new("RGBA", (size * scale, size * scale), (0, 0, 0, 0))
                draw = ImageDraw.Draw(image)
                blue = self._rgba_from_widget(canvas, ACCENT, 255)
                soft = self._rgba_from_widget(canvas, ACCENT_SOFT, 255)
                white = (255, 255, 255, 255)
                draw.rounded_rectangle(
                    (2 * scale, 2 * scale, 22 * scale, 22 * scale),
                    radius=7 * scale,
                    fill=soft,
                )
                if icon == "progress":
                    for index, height in enumerate((7, 11, 15)):
                        x = (7 + index * 4) * scale
                        draw.rounded_rectangle(
                            (x, (18 - height) * scale, (x + 2) * scale, 18 * scale),
                            radius=1 * scale,
                            fill=blue,
                        )
                elif icon == "status":
                    for y in (7, 13):
                        draw.rounded_rectangle(
                            (7 * scale, y * scale, 17 * scale, (y + 4) * scale),
                            radius=2 * scale,
                            fill=blue,
                        )
                        draw.ellipse((8 * scale, (y + 1) * scale, 10 * scale, (y + 3) * scale), fill=white)
                elif icon == "reward":
                    draw.rounded_rectangle((7 * scale, 10 * scale, 17 * scale, 18 * scale), radius=2 * scale, fill=blue)
                    draw.rounded_rectangle((6 * scale, 8 * scale, 18 * scale, 11 * scale), radius=1 * scale, fill=blue)
                    draw.line((12 * scale, 8 * scale, 12 * scale, 18 * scale), fill=white, width=scale)
                    draw.arc((7 * scale, 5 * scale, 12 * scale, 11 * scale), 210, 30, fill=blue, width=2 * scale)
                    draw.arc((12 * scale, 5 * scale, 17 * scale, 11 * scale), 150, -30, fill=blue, width=2 * scale)
                elif icon == "credential":
                    draw.polygon(
                        [
                            (12 * scale, 5 * scale),
                            (18 * scale, 8 * scale),
                            (17 * scale, 14 * scale),
                            (12 * scale, 19 * scale),
                            (7 * scale, 14 * scale),
                            (6 * scale, 8 * scale),
                        ],
                        fill=blue,
                    )
                    draw.line((9 * scale, 12 * scale, 11 * scale, 14 * scale, 15 * scale, 9 * scale), fill=white, width=scale)
                else:
                    for y in (8, 12, 16):
                        draw.rounded_rectangle((7 * scale, y * scale, 17 * scale, (y + 2) * scale), radius=scale, fill=blue)
                image = image.resize((size, size), Image.Resampling.LANCZOS)
                title_icon_image = ImageTk.PhotoImage(image, master=canvas)
                self._ui_images.append(title_icon_image)
                canvas.create_image(0, 0, anchor="nw", image=title_icon_image)
                return
            except Exception:
                pass
        self._draw_title_mark(canvas)

    def _draw_title_mark(self, canvas: tk.Canvas) -> None:
        canvas.delete("all")
        if Image is not None and ImageDraw is not None and ImageTk is not None:
            try:
                scale = 4
                image = Image.new("RGBA", (7 * scale, 20 * scale), (0, 0, 0, 0))
                draw = ImageDraw.Draw(image)
                draw.rounded_rectangle(
                    (1 * scale, 3 * scale, 6 * scale, 17 * scale),
                    radius=3 * scale,
                    fill=self._rgba_from_widget(canvas, ACCENT, 255),
                )
                image = image.resize((7, 20), Image.Resampling.LANCZOS)
                title_mark_image = ImageTk.PhotoImage(image, master=canvas)
                self._ui_images.append(title_mark_image)
                canvas.create_image(0, 0, anchor="nw", image=title_mark_image)
                return
            except Exception:
                pass
        canvas.create_oval(1, 3, 6, 8, fill=ACCENT, outline="")
        canvas.create_rectangle(1, 6, 6, 14, fill=ACCENT, outline="")
        canvas.create_oval(1, 12, 6, 17, fill=ACCENT, outline="")

    def _rgba_from_widget(self, widget: tk.Misc, color: str, alpha: int) -> tuple[int, int, int, int]:
        try:
            red, green, blue = widget.winfo_rgb(color)
        except tk.TclError:
            red, green, blue = 65535, 65535, 65535
        return red // 256, green // 256, blue // 256, alpha

    def _draw_brand_logo(self, canvas: tk.Canvas) -> None:
        canvas.delete("all")
        display_size = max(24, int(float(canvas.cget("width"))))
        ico_path = _resource_path("assets/app.ico")
        if ico_path.exists() and Image is not None and ImageTk is not None:
            try:
                with Image.open(str(ico_path)) as ico_file:
                    ico_img = ico_file.resize((display_size, display_size), Image.Resampling.LANCZOS)
                    self._brand_logo_image = ImageTk.PhotoImage(ico_img, master=canvas)
                    canvas.create_image(0, 0, anchor="nw", image=self._brand_logo_image)
                    return
            except Exception:
                self._brand_logo_image = None
        if Image is not None and ImageDraw is not None and ImageTk is not None:
            try:
                scale = 4
                source_size = 44
                image = Image.new("RGBA", (source_size * scale, source_size * scale), (0, 0, 0, 0))
                draw = ImageDraw.Draw(image)
                draw.rounded_rectangle(
                    (2 * scale, 2 * scale, 42 * scale, 42 * scale),
                    radius=11 * scale,
                    fill=(18, 48, 92, 255),
                )
                draw.rounded_rectangle(
                    (3 * scale, 3 * scale, 41 * scale, 23 * scale),
                    radius=10 * scale,
                    fill=(28, 70, 130, 64),
                )
                draw.ellipse(
                    (12 * scale, 14 * scale, 32 * scale, 34 * scale),
                    outline=(255, 255, 255, 238),
                    width=2 * scale,
                )
                draw.line(
                    (19 * scale, 28 * scale, 32 * scale, 15 * scale),
                    fill=(255, 255, 255, 244),
                    width=2 * scale,
                )
                draw.ellipse(
                    (26 * scale, 10 * scale, 34 * scale, 18 * scale),
                    fill=(96, 165, 250, 255),
                )
                image = image.resize((display_size, display_size), Image.Resampling.LANCZOS)
                self._brand_logo_image = ImageTk.PhotoImage(image, master=canvas)
                canvas.create_image(0, 0, anchor="nw", image=self._brand_logo_image)
                return
            except Exception:
                self._brand_logo_image = None
        ratio = display_size / 44
        def point(value: int) -> float:
            return round(value * ratio, 2)

        canvas.create_polygon(*(point(value) for value in (10, 10, 34, 10, 34, 34, 10, 34)), smooth=True, fill="#17376a", outline="")
        canvas.create_oval(*(point(value) for value in (14, 17, 30, 33)), outline="#ffffff", width=max(1, round(2 * ratio)))
        canvas.create_line(*(point(value) for value in (20, 27, 31, 16)), fill="#ffffff", width=max(1, round(2 * ratio)))
        canvas.create_oval(*(point(value) for value in (25, 12, 31, 18)), fill="#6ea8ff", outline="")

    def _draw_section_icon(self, canvas: tk.Canvas, icon: str) -> None:
        canvas.delete("all")
        canvas.create_oval(1, 1, 17, 17, fill=ACCENT_SOFT, outline="")
        if icon == "progress":
            for index, height in enumerate((6, 10, 13)):
                x = 5 + index * 3
                canvas.create_rectangle(x, 14 - height, x + 2, 14, fill=ACCENT, outline=ACCENT)
        elif icon == "status":
            canvas.create_rectangle(5, 5, 13, 7, fill=ACCENT, outline=ACCENT)
            canvas.create_rectangle(5, 9, 13, 11, fill=ACCENT, outline=ACCENT)
            canvas.create_oval(4, 4, 6, 6, fill="#ffffff", outline="#ffffff")
            canvas.create_oval(4, 8, 6, 10, fill="#ffffff", outline="#ffffff")
        elif icon == "reward":
            canvas.create_rectangle(5, 8, 13, 14, fill=ACCENT, outline=ACCENT)
            canvas.create_rectangle(4, 6, 14, 8, fill=ACCENT, outline=ACCENT)
            canvas.create_line(9, 5, 9, 14, fill="#ffffff", width=1)
        elif icon == "credential":
            canvas.create_polygon(9, 4, 14, 6, 13, 11, 9, 14, 5, 11, 4, 6, fill=ACCENT, outline=ACCENT)
            canvas.create_line(7, 9, 8.5, 10.5, 12, 7, fill="#ffffff", width=1)
        else:
            for y in (6, 9, 12):
                canvas.create_line(5, y, 13, y, fill=ACCENT, width=2)

    def _status_dot(self, parent: tk.Misc, *, color: str, background: str, size: int = 10) -> tk.Canvas:
        canvas = tk.Canvas(parent, width=size, height=size, bg=background, highlightthickness=0, borderwidth=0)
        pad = 2
        canvas.create_oval(pad, pad, size - pad, size - pad, fill=color, outline="")
        return canvas

    def _metric_icon(self, parent: tk.Misc, icon: str, *, background: str) -> tk.Canvas:
        canvas = tk.Canvas(parent, width=16, height=16, bg=background, highlightthickness=0, borderwidth=0)
        canvas.create_oval(1, 1, 15, 15, fill=ACCENT_SOFT, outline="")
        if icon == "start":
            canvas.create_polygon(6, 4, 6, 12, 12, 8, fill=ACCENT, outline="")
        elif icon == "elapsed":
            canvas.create_oval(3, 3, 13, 13, outline=ACCENT, width=1)
            canvas.create_line(8, 8, 8, 5, fill=ACCENT, width=1)
            canvas.create_line(8, 8, 11, 8, fill=ACCENT, width=1)
        elif icon == "next":
            canvas.create_arc(3, 3, 13, 13, start=45, extent=270, outline=ACCENT, width=1, style="arc")
            canvas.create_polygon(10, 3, 13, 5, 11, 7, fill=ACCENT, outline="")
        else:
            canvas.create_oval(5, 5, 11, 11, fill=ACCENT, outline="")
        return canvas

    def _computer_icon(self, parent: tk.Misc, *, background: str) -> tk.Canvas:
        canvas = tk.Canvas(parent, width=18, height=18, bg=background, highlightthickness=0, borderwidth=0)
        canvas.create_rectangle(3, 4, 15, 12, outline=MUTED, width=1)
        canvas.create_line(7, 15, 11, 15, fill=MUTED, width=1)
        canvas.create_line(9, 12, 9, 15, fill=MUTED, width=1)
        return canvas

    def _footer_link(self, parent: tk.Misc, text: str, command: Callable[[], object], *, icon: str, accent: bool = False, button: bool = False) -> tk.Frame:
        del icon
        foreground = ACCENT if accent else MUTED
        background = SECONDARY if button else HEADER_BG
        link = tk.Frame(
            parent,
            bg=background,
            highlightthickness=1 if button else 0,
            highlightbackground=SUBTLE_OUTLINE,
            highlightcolor=SUBTLE_OUTLINE,
            borderwidth=0,
            cursor="hand2",
            padx=8 if button else 0,
            pady=4 if button else 0,
        )
        label = tk.Label(link, text=text, bg=background, fg=foreground, font=("Microsoft YaHei UI", 9, "bold" if button else "normal"), cursor="hand2")
        label.pack(side="left")
        for widget in (link, label):
            widget.bind("<Button-1>", lambda _event, action=command: action())
        return link

    def _draw_footer_icon(self, canvas: tk.Canvas, icon: str, color: str) -> None:
        canvas.delete("all")
        if icon == "source":
            canvas.create_rectangle(3, 3, 12, 12, outline=color, width=1)
            canvas.create_line(6, 8, 9, 5, fill=color, width=1)
            canvas.create_line(8, 5, 11, 5, fill=color, width=1)
            canvas.create_line(11, 5, 11, 8, fill=color, width=1)
        elif icon == "settings":
            canvas.create_oval(4, 4, 11, 11, outline=color, width=1)
            canvas.create_oval(6, 6, 9, 9, fill=color, outline=color)
            for x1, y1, x2, y2 in ((7, 1, 7, 3), (7, 12, 7, 14), (1, 7, 3, 7), (12, 7, 14, 7)):
                canvas.create_line(x1, y1, x2, y2, fill=color, width=1)
        elif icon == "help":
            canvas.create_oval(2, 2, 13, 13, outline=color, width=1)
            canvas.create_text(7.5, 7, text="?", fill=color, font=("Microsoft YaHei UI", 8, "bold"))
        elif icon == "about":
            canvas.create_oval(2, 2, 13, 13, outline=color, width=1)
            canvas.create_text(7.5, 8, text="i", fill=color, font=("Microsoft YaHei UI", 8, "bold"))
        else:
            canvas.create_oval(3, 3, 12, 12, outline=color, width=1)

    def _toolbar_link(self, parent: tk.Misc, text: str, command: Callable[[], object], *, icon: str) -> tk.Frame:
        link = tk.Frame(
            parent,
            bg=SECONDARY,
            highlightthickness=1,
            highlightbackground=SUBTLE_OUTLINE,
            highlightcolor=SUBTLE_OUTLINE,
            borderwidth=0,
            cursor="hand2",
            padx=8,
            pady=5,
        )
        icon_canvas = tk.Canvas(link, width=15, height=15, bg=SECONDARY, highlightthickness=0, borderwidth=0, cursor="hand2")
        icon_canvas.pack(side="left", padx=(0, 5))
        self._draw_toolbar_icon(icon_canvas, icon, MUTED)
        label = tk.Label(link, text=text, bg=SECONDARY, fg=MUTED, font=("Microsoft YaHei UI", 8, "bold"), cursor="hand2")
        label.pack(side="left")
        for widget in (link, icon_canvas, label):
            widget.bind("<Button-1>", lambda _event, action=command: action())
        return link

    def _draw_toolbar_icon(self, canvas: tk.Canvas, icon: str, color: str) -> None:
        canvas.delete("all")
        if icon == "trash":
            canvas.create_line(4, 5, 11, 5, fill=color, width=1)
            canvas.create_line(6, 3, 9, 3, fill=color, width=1)
            canvas.create_rectangle(5, 6, 10, 12, outline=color, width=1)
            canvas.create_line(7, 7, 7, 11, fill=color, width=1)
            canvas.create_line(8.5, 7, 8.5, 11, fill=color, width=1)
        elif icon == "copy":
            canvas.create_rectangle(5, 3, 12, 10, outline=color, width=1)
            canvas.create_rectangle(3, 5, 10, 12, outline=color, width=1)
        else:
            canvas.create_oval(3, 3, 12, 12, outline=color, width=1)

    def _build_actions(self, parent: ttk.Frame, *, row: int = 1, background: str = APP_BG) -> None:
        actions_panel = tk.Frame(parent, bg=background, highlightthickness=0, borderwidth=0)
        actions_panel.grid(row=row, column=0, sticky="ew", pady=(4, 0))
        actions_panel.configure(height=42)
        actions_panel.grid_propagate(False)
        actions = actions_panel
        actions.columnconfigure(0, weight=0, minsize=96)
        actions.columnconfigure(1, weight=2, uniform="actions")
        actions.columnconfigure((2, 3, 4), weight=1, uniform="actions")
        actions.rowconfigure(0, minsize=36)

        tk.Label(actions, text="运行", bg=background, fg=TEXT, font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="w")
        self.start_button = LabelButton(
            actions,
            "开始挂宝",
            self._toggle_run,
            fill=ACCENT,
            foreground="#ffffff",
            active_fill=ACCENT_ACTIVE,
            height=36,
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self.start_button.grid(row=0, column=1, sticky="nsew", padx=(0, 10))
        LabelButton(actions, "领取奖励", self._claim, fill=SECONDARY, foreground=TEXT, active_fill=SECONDARY_ACTIVE, height=36, font=("Microsoft YaHei UI", 9, "bold")).grid(row=0, column=2, sticky="nsew", padx=(0, 10))
        LabelButton(actions, "保存配置", self._save, fill=SECONDARY, foreground=TEXT, active_fill=SECONDARY_ACTIVE, height=36, font=("Microsoft YaHei UI", 9, "bold")).grid(row=0, column=3, sticky="nsew", padx=(0, 10))
        LabelButton(actions, "上手指引", self._show_onboarding_guide, fill=SURFACE, foreground=MUTED, active_fill=SOFT_SURFACE, height=36, font=("Microsoft YaHei UI", 9, "bold"), outline=BORDER).grid(row=0, column=4, sticky="nsew")

    def _build_execution_bar(self, parent: tk.Misc) -> None:
        execution_panel = RoundedPanel(
            parent,
            fill=SURFACE,
            background=APP_BG,
            radius=12,
            padding=(16, 12),
            min_height=86,
            outline=BORDER,
            shadow=True,
            auto_height=False,
        )
        self.execution_panel = execution_panel
        execution_panel.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        controls = execution_panel.inner
        self.controls = controls
        controls.columnconfigure(0, weight=1, minsize=118)
        controls.columnconfigure(1, weight=0, minsize=120)
        controls.columnconfigure(2, weight=0, minsize=88)
        controls.columnconfigure(3, weight=0)
        controls.rowconfigure(0, minsize=20)
        controls.rowconfigure(1, minsize=34)

        intro = tk.Frame(controls, bg=SURFACE, highlightthickness=0, borderwidth=0)
        self.execution_intro = intro
        intro.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 14))
        tk.Label(intro, text="执行控制", bg=SURFACE, fg=TEXT, font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        tk.Label(intro, text="设置与操作", bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(3, 0))

        label_font = ("Microsoft YaHei UI", 8, "bold")
        tk.Label(controls, text="观看线程", bg=SURFACE, fg=MUTED, font=label_font).grid(row=0, column=1, sticky="sw", padx=(0, 16), pady=(0, 4))
        tk.Label(controls, text="自动领取", bg=SURFACE, fg=MUTED, font=label_font).grid(row=0, column=2, sticky="sw", padx=(0, 16), pady=(0, 4))
        tk.Label(controls, text="操作", bg=SURFACE, fg=MUTED, font=label_font).grid(row=0, column=3, sticky="sw", padx=(0, 4), pady=(0, 4))

        NumberInput(
            controls,
            self.watch_threads_var,
            minimum=1,
            maximum=MAX_WATCH_THREADS,
            background=SURFACE,
            width=116,
        ).grid(row=1, column=1, sticky="w", padx=(0, 16))

        self.auto_claim_button = ToggleSwitch(
            controls,
            "已关闭",
            self._toggle_auto_claim,
            checked=bool(self.auto_claim_var.get()),
            background=SURFACE,
            width=80,
            height=26,
        )
        self.auto_claim_button.grid(row=1, column=2, sticky="w", padx=(0, 16), pady=3)

        actions = tk.Frame(controls, bg=SURFACE, highlightthickness=0, borderwidth=0)
        actions.grid(row=1, column=3, sticky="w")
        self.start_button = LabelButton(
            actions,
            "▶ 开始挂宝",
            self._toggle_run,
            fill=PRIMARY,
            foreground="#ffffff",
            active_fill=PRIMARY_ACTIVE,
            height=32,
            width=96,
            font=("Microsoft YaHei UI", 9, "bold"),
            radius=8,
            shadow=False,
        )
        self.start_button.pack(side="left", padx=(0, 8))
        LabelButton(
            actions,
            "领取奖励",
            self._claim,
            fill=SURFACE,
            foreground=TEXT,
            active_fill=SECONDARY_ACTIVE,
            height=32,
            width=88,
            font=("Microsoft YaHei UI", 9, "bold"),
            radius=8,
            outline=BUTTON_OUTLINE,
        ).pack(side="left")

    def _build_monitor_workspace(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)

        monitor = tk.Frame(parent, bg=APP_BG, highlightthickness=0, borderwidth=0)
        self.monitor = monitor
        monitor.grid(row=0, column=0, sticky="nsew")
        monitor.columnconfigure(0, weight=1)
        monitor.rowconfigure(0, weight=0, minsize=86)
        monitor.rowconfigure(1, weight=0, minsize=204)
        monitor.rowconfigure(2, weight=1)

        self._build_execution_bar(monitor)

        top = tk.Frame(monitor, bg=APP_BG, highlightthickness=0, borderwidth=0)
        top.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        top.columnconfigure(0, weight=1)
        top.rowconfigure(0, weight=1)

        overview_panel = RoundedPanel(top, fill=APP_BG, background=APP_BG, radius=0, padding=(0, 0), min_height=164, outline="", shadow=False, auto_height=False)
        self.overview_panel = overview_panel
        overview_panel.grid(row=0, column=0, sticky="nsew")
        overview = overview_panel.inner
        self.overview = overview
        overview.columnconfigure((0, 1, 2), weight=1, uniform="overview")
        overview.rowconfigure(0, weight=1)

        progress_cell = RoundedPanel(overview, fill=SURFACE, background=APP_BG, radius=12, padding=(14, 12), min_height=164, outline=BORDER, shadow=True, auto_height=False)
        self.progress_cell = progress_cell
        progress_cell.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        progress_pane = progress_cell.inner
        progress_pane.columnconfigure(0, weight=1)
        self._section_title(progress_pane, "观看进度", "progress", background=SURFACE).grid(row=0, column=0, sticky="w")
        progress_body = tk.Frame(progress_pane, bg=SURFACE, highlightthickness=0, borderwidth=0)
        self.progress_body = progress_body
        progress_body.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        progress_body.columnconfigure(1, weight=1)
        self.progress_ring = ProgressRing(progress_body, text="待启动", caption="", background=SURFACE, size=80)
        self.progress_ring.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 10))
        self.progress_title_label = tk.Label(
            progress_body,
            textvariable=self.progress_title_var,
            bg=SURFACE,
            fg=TEXT,
            font=("Microsoft YaHei UI", 12, "bold"),
            wraplength=136,
            justify="left",
        )
        self.progress_title_label.grid(row=0, column=1, sticky="sw", pady=(2, 2))
        self.progress_detail_label = tk.Label(progress_body, textvariable=self.progress_detail_var, bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 8), wraplength=136, justify="left")
        self.progress_detail_label.grid(row=1, column=1, sticky="nw")
        self.progress_text = tk.Text(progress_pane, height=1, wrap="word", state="disabled", borderwidth=0, relief="flat", bg=SURFACE, fg=SURFACE, insertbackground=SURFACE, highlightthickness=0, font=("Microsoft YaHei UI", 1))
        self.progress_text.grid(row=2, column=0, sticky="ew")
        self._progress_log("就绪，点击“开始挂宝”启动后台任务检查。")

        status_cell = RoundedPanel(overview, fill=SURFACE, background=APP_BG, radius=12, padding=(14, 10), min_height=164, outline=BORDER, shadow=True, auto_height=False)
        self.status_cell = status_cell
        status_cell.grid(row=0, column=1, sticky="nsew", padx=(5, 5))
        status_pane = status_cell.inner
        status_pane.columnconfigure(0, weight=1)
        status_pane.columnconfigure(1, weight=0)
        self._section_title(status_pane, "运行状态", "status", background=SURFACE).grid(row=0, column=0, sticky="w")
        status_grid = tk.Frame(status_pane, bg=SURFACE, highlightthickness=0, borderwidth=0)
        status_grid.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        status_grid.columnconfigure(0, weight=1)
        status_grid.columnconfigure(1, weight=0)
        self.status_metric_rows: list[tk.Frame] = []
        self.status_metric_labels: list[tk.Label] = []
        for index, (icon, label, variable) in enumerate((
            ("start", "启动时间", self.backend_start_var),
            ("elapsed", "运行时长", self.backend_elapsed_var),
            ("next", "下次计时", self.backend_next_var),
            ("network", "网络状态", self.backend_network_var),
        )):
            metric_row = tk.Frame(status_grid, bg=SURFACE, highlightthickness=0, borderwidth=0)
            metric_row.grid(row=index, column=0, sticky="ew", pady=1)
            metric_row.columnconfigure(1, weight=1, minsize=72)
            metric_row.columnconfigure(2, weight=0)
            self._metric_icon(metric_row, icon, background=SURFACE).grid(row=0, column=0, sticky="w", padx=(0, 8))
            metric_label = tk.Label(
                metric_row,
                text=label,
                bg=SURFACE,
                fg=MUTED,
                font=("Microsoft YaHei UI", 9),
                width=6,
                anchor="w",
            )
            metric_label.grid(row=0, column=1, sticky="w")
            tk.Label(
                metric_row,
                textvariable=variable,
                bg=SURFACE,
                fg=TEXT,
                font=("Microsoft YaHei UI", 9, "bold"),
                anchor="e",
                justify="right",
            ).grid(row=0, column=2, sticky="e", padx=(8, 0))
            self.status_metric_rows.append(metric_row)
            self.status_metric_labels.append(metric_label)
        self.watch_status_card = WatchStatusCard(status_pane, background=SURFACE)
        LabelButton(
            status_pane,
            "连接详情",
            self.watch_status_card.show_detail_window,
            fill=SECONDARY,
            foreground=ACCENT,
            active_fill=SECONDARY_ACTIVE,
            height=24,
            width=68,
            font=("Microsoft YaHei UI", 8),
            radius=6,
            outline=BUTTON_OUTLINE,
        ).grid(row=0, column=1, sticky="e")

        reward_cell = RoundedPanel(overview, fill=SURFACE, background=APP_BG, radius=12, padding=(14, 12), min_height=164, outline=BORDER, shadow=True, auto_height=False)
        self.reward_cell = reward_cell
        self._overview_cells = (self.progress_cell, self.status_cell, self.reward_cell)
        reward_cell.grid(row=0, column=2, sticky="nsew", padx=(5, 0))
        reward = reward_cell.inner
        reward.columnconfigure(0, weight=1)
        self._section_title(reward, "领取结果", "reward", background=SURFACE).grid(row=0, column=0, sticky="w")
        reward_body = tk.Frame(reward, bg=SURFACE, highlightthickness=0, borderwidth=0)
        reward_body.grid(row=1, column=0, sticky="nsew", pady=(16, 0))
        reward_body.columnconfigure(0, weight=1)
        tk.Label(reward_body, textvariable=self.reward_title_var, bg=SURFACE, fg=TEXT, font=("Microsoft YaHei UI", 13, "bold")).grid(row=0, column=0, sticky="ew")
        self.reward_detail_label = tk.Label(reward_body, textvariable=self.reward_detail_var, bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9), wraplength=180, justify="center")
        self.reward_detail_label.grid(row=1, column=0, sticky="ew", pady=(4, 0))

        log_panel = RoundedPanel(monitor, fill=SURFACE, background=APP_BG, radius=12, padding=(16, 14), min_height=392, outline=BORDER, shadow=True, auto_height=False)
        self.log_panel = log_panel
        log_panel.grid(row=2, column=0, sticky="nsew")
        log_pane = log_panel.inner
        log_pane.columnconfigure(0, weight=1)
        log_pane.rowconfigure(1, weight=1)
        log_head = tk.Frame(log_pane, bg=SURFACE, highlightthickness=0, borderwidth=0)
        self.log_head = log_head
        log_head.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        log_head.columnconfigure(0, weight=1)
        title_group = tk.Frame(log_head, bg=SURFACE, highlightthickness=0, borderwidth=0)
        self.log_title_group = title_group
        title_group.grid(row=0, column=0, sticky="w")
        self._section_title(title_group, "运行日志", "log", background=SURFACE).grid(row=0, column=0, sticky="w")
        tk.Label(title_group, text="实时记录任务与领奖状态", bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9)).grid(row=1, column=0, sticky="w", pady=(3, 0))
        tools = tk.Frame(log_head, bg=SURFACE, highlightthickness=0, borderwidth=0)
        self.log_tools = tools
        tools.grid(row=0, column=1, sticky="e")

        # Single-layer modern segmented control for log views
        seg_bar = RoundedPanel(
            tools,
            fill=SOFT_SURFACE,
            background=SURFACE,
            radius=14,
            padding=(2, 2),
            min_height=30,
            outline="",
            shadow=False,
            auto_height=False,
            auto_width=True,
        )
        seg_bar.pack(side="left", padx=(0, 14))
        self.log_seg_bar = seg_bar
        self.log_view_buttons: dict[str, LabelButton] = {}
        for key, label in (("task", "任务日志"), ("room", "房间日志"), ("all", "全部日志")):
            selected = key == self.log_view_var.get()
            button = LabelButton(
                seg_bar.inner,
                label,
                lambda _key=key: self._select_log_view(_key),
                fill="#ffffff" if selected else SOFT_SURFACE,
                foreground=PRIMARY if selected else MUTED,
                active_fill="#ffffff" if selected else SECONDARY_ACTIVE,
                height=26,
                width=68,
                font=("Microsoft YaHei UI", 8, "bold" if selected else "normal"),
                radius=12,
                outline="",
            )
            button.pack(side="left", padx=1)
            self.log_view_buttons[key] = button

        self.auto_scroll_button = ToggleSwitch(
            tools,
            "自动滚动",
            self._toggle_auto_scroll,
            checked=bool(self.auto_scroll_var.get()),
            background=SURFACE,
            width=80,
            height=26,
        )
        self.auto_scroll_button.pack(side="left", padx=(0, 10))
        self.clear_log_button = LabelButton(tools, "清空日志", self._clear_log, fill=SURFACE, foreground=MUTED, active_fill=SECONDARY_ACTIVE, height=26, width=68, font=("Microsoft YaHei UI", 8), radius=6, outline=BUTTON_OUTLINE)
        self.clear_log_button.pack(side="left", padx=(0, 6))
        self.copy_log_button = LabelButton(tools, "复制日志", self._copy_log, fill=SURFACE, foreground=MUTED, active_fill=SECONDARY_ACTIVE, height=26, width=68, font=("Microsoft YaHei UI", 8), radius=6, outline=BUTTON_OUTLINE)
        self.copy_log_button.pack(side="left")

        log_wrap = RoundedPanel(log_pane, fill=FIELD_BG, background=SURFACE, radius=8, padding=(4, 4), min_height=312, outline=BORDER, shadow=False, auto_height=False)
        self.log_wrap = log_wrap
        log_wrap.grid(row=1, column=0, sticky="nsew")
        log_wrap.inner.columnconfigure(0, weight=1)
        log_wrap.inner.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_wrap.inner, height=14, wrap="word", state="disabled", borderwidth=0, relief="flat", bg=FIELD_BG, fg=TEXT, insertbackground=TEXT, highlightthickness=0, padx=16, pady=12, font=("Consolas", 10))
        self.log_text.grid(row=0, column=0, sticky="nsew")
        self.log_scrollbar = ttk.Scrollbar(log_wrap.inner, orient="vertical", command=self.log_text.yview, style="Vertical.TScrollbar")
        self.log_scrollbar.grid(row=0, column=1, sticky="ns", padx=(4, 0))
        self.log_scrollbar.grid_remove()
        self.log_text.configure(yscrollcommand=self._update_log_scrollbar)
        self.log_empty_canvas = tk.Canvas(log_wrap.inner, bg=FIELD_BG, highlightthickness=0, borderwidth=0)
        self.log_empty_canvas.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.log_empty_canvas.bind("<Configure>", lambda _event: self._draw_log_empty_skeleton())
        self.log_empty_label = tk.Label(log_wrap.inner, text="暂无运行日志", bg=FIELD_BG, fg=MUTED, font=("Microsoft YaHei UI", 11, "bold"))
        self.log_empty_label.place(x=24, y=24, anchor="nw")
        self.log_empty_detail_label = tk.Label(
            log_wrap.inner,
            text="开启挂宝后，直播连接、观看计时与领奖记录将在此显示。",
            bg=FIELD_BG,
            fg=FAINT,
            font=("Microsoft YaHei UI", 9),
        )
        self.log_empty_detail_label.place(x=24, y=52, anchor="nw")

    def _draw_log_empty_skeleton(self) -> None:
        if not hasattr(self, "log_empty_canvas"):
            return
        canvas = self.log_empty_canvas
        canvas.delete("all")
        width = max(1, canvas.winfo_width())
        height = max(1, canvas.winfo_height())
        inset = 18
        self._rounded_rect_on(
            canvas,
            inset,
            inset,
            width - inset,
            height - inset,
            14,
            fill="#fbfdff",
            outline=FIELD_OUTLINE,
        )
        row_y = min(98, max(82, height // 3))
        for row_width in (0.72, 0.58, 0.66):
            self._rounded_rect_on(
                canvas,
                inset + 18,
                row_y,
                inset + 18 + int((width - inset * 2 - 36) * row_width),
                row_y + 8,
                4,
                fill="#e8eef6",
                outline="",
            )
            row_y += 28

    def _rounded_rect_on(self, canvas: tk.Canvas, x1: int, y1: int, x2: int, y2: int, radius: int, **kwargs: object) -> None:
        points = [
            x1 + radius, y1,
            x2 - radius, y1,
            x2, y1,
            x2, y1 + radius,
            x2, y2 - radius,
            x2, y2,
            x2 - radius, y2,
            x1 + radius, y2,
            x1, y2,
            x1, y2 - radius,
            x1, y1 + radius,
            x1, y1,
        ]
        canvas.create_polygon(points, smooth=True, splinesteps=18, **kwargs)

    def _monitor_pane(self, parent: tk.Misc, title: str, subtitle: str, *, column: int, padx: tuple[int, int]) -> tk.Frame:
        pane = tk.Frame(parent, bg=SURFACE, highlightthickness=0, borderwidth=0)
        pane.grid(row=0, column=column, sticky="nsew", padx=padx)
        pane.columnconfigure(0, weight=1)
        pane.rowconfigure(2, weight=1)
        tk.Label(pane, text=title, bg=SURFACE, fg=TEXT, font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="w")
        tk.Label(pane, text=subtitle, bg=SURFACE, fg=MUTED, font=("Microsoft YaHei UI", 9), wraplength=260, justify="left").grid(row=1, column=0, sticky="w", pady=(3, 0))
        return pane

    def _select_monitor_page(self, name: str) -> None:
        for key, page in getattr(self, "_monitor_pages", {}).items():
            if key == name:
                page.grid(row=0, column=0, sticky="nsew")
                page.tkraise()
            else:
                page.grid_remove()
        for key, button in getattr(self, "_monitor_tab_buttons", {}).items():
            if key == name:
                button.set_appearance(text=button.text, fill=ACCENT, foreground="#ffffff", active_fill=ACCENT_ACTIVE)
            else:
                button.set_appearance(text=button.text, fill=SECONDARY, foreground=MUTED, active_fill=SECONDARY_ACTIVE)

    def _build_status_column(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=2, uniform="monitor")
        parent.columnconfigure(1, weight=1, uniform="monitor")
        parent.columnconfigure(2, weight=1, uniform="monitor")
        parent.rowconfigure(0, weight=1)

        progress_card = self._card(parent, row=0, column=0, title="任务进度", subtitle="登录、房间、计时、剩余分钟和领取结果都在这里", sticky="nsew", min_height=260, subtitle_wrap=520, auto_height=False, padx=(0, 28))
        progress_card.columnconfigure(0, weight=1)
        progress_card.rowconfigure(3, weight=1)

        progress_buttons = tk.Frame(progress_card, bg=APP_BG, highlightthickness=0, borderwidth=0)
        progress_buttons.grid(row=2, column=0, columnspan=2, sticky="e", pady=(10, 0))
        self.manual_refresh_button = PillButton(
            progress_buttons,
            "↻ 刷新",
            self._handle_manual_refresh,
            fill=SOFT_SURFACE,
            foreground=TEXT,
            active_fill=SECONDARY_ACTIVE,
            height=28,
            width=80,
        )
        self.manual_refresh_button.pack(side="left", padx=(0, 6))
        self.rediscover_button = PillButton(
            progress_buttons,
            "↻ 重新识别任务",
            self._handle_rediscover_tasks,
            fill=SOFT_SURFACE,
            foreground=TEXT,
            active_fill=SECONDARY_ACTIVE,
            height=28,
            width=130,
        )
        self.rediscover_button.pack(side="left")

        progress_wrap = RoundedPanel(progress_card, fill=SOFT_SURFACE, background=APP_BG, radius=14, padding=(4, 4), min_height=250, outline=BORDER, shadow=False, auto_height=False)
        progress_wrap.grid(row=3, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        progress_wrap.inner.columnconfigure(0, weight=1)
        progress_wrap.inner.rowconfigure(0, weight=1)

        self.progress_text = tk.Text(
            progress_wrap.inner,
            height=12,
            wrap="word",
            state="disabled",
            borderwidth=0,
            relief="flat",
            bg=SOFT_SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            highlightthickness=0,
            padx=14,
            pady=12,
            font=("Microsoft YaHei UI", 11),
        )
        self.progress_text.grid(row=0, column=0, sticky="nsew")
        progress_scrollbar = ttk.Scrollbar(progress_wrap.inner, orient="vertical", command=self.progress_text.yview, style="Vertical.TScrollbar")
        progress_scrollbar.grid(row=0, column=1, sticky="ns", padx=(4, 0))
        self.progress_text.configure(yscrollcommand=progress_scrollbar.set)
        self._progress_log("就绪，点击“开始挂宝”启动后台任务检查。")

        self.watch_status_card = WatchStatusCard(parent, background=APP_BG)
        self.watch_status_card.grid(row=0, column=1, sticky="nsew", padx=(0, 28))

    def _build_log_card(self, parent: ttk.Frame) -> None:
        card = self._card(parent, row=0, column=2, columnspan=1, title="运行日志", subtitle="Cookie、任务识别和领奖问题会记录在这里。", sticky="nsew", min_height=180, subtitle_wrap=330, auto_height=False)
        card.columnconfigure(0, weight=1)
        card.rowconfigure(2, weight=1)

        log_wrap = RoundedPanel(card, fill=SOFT_SURFACE, background=APP_BG, radius=14, padding=(4, 4), min_height=70, outline=BORDER, shadow=False, auto_height=False)
        log_wrap.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=(10, 0))
        log_wrap.inner.columnconfigure(0, weight=1)
        log_wrap.inner.rowconfigure(0, weight=1)

        self.log_text = tk.Text(
            log_wrap.inner,
            height=3,
            wrap="word",
            state="disabled",
            borderwidth=0,
            relief="flat",
            bg=SOFT_SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            highlightthickness=0,
            padx=14,
            pady=12,
            font=("Consolas", 10),
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scrollbar = ttk.Scrollbar(log_wrap.inner, orient="vertical", command=self.log_text.yview, style="Vertical.TScrollbar")
        log_scrollbar.grid(row=0, column=1, sticky="ns", padx=(4, 0))
        self.log_text.configure(yscrollcommand=log_scrollbar.set)
        self._log("辅助日志已就绪。主要进度请看上方任务进度。")


    def _card(
        self,
        parent: ttk.Frame,
        row: int,
        title: str,
        subtitle: str,
        column: int = 0,
        columnspan: int = 1,
        sticky: str = "ew",
        min_height: int = 0,
        subtitle_wrap: int = 260,
        padx: tuple[int, int] = (0, 0),
        auto_height: bool | None = None,
    ) -> ttk.Frame:
        card = tk.Frame(parent, bg=APP_BG, highlightthickness=0, borderwidth=0)
        card.grid(row=row, column=column, columnspan=columnspan, sticky=sticky, pady=(0, 18), padx=padx)
        card.columnconfigure(0, weight=1)
        card.columnconfigure(1, weight=1)
        ttk.Label(card, text=title, style="SectionTitle.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        if subtitle:
            ttk.Label(card, text=subtitle, style="Muted.TLabel", wraplength=subtitle_wrap).grid(row=1, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        return card

    def _current_config(self) -> AppConfig:
        accounts = [
            AccountProfile(name=account.name, cookie=account.cookie)
            for account in self.config_data.accounts
        ]
        known_names = {account.name for account in accounts}
        active_accounts = [
            name for name, var in self.account_checks.items()
            if var.get() and name in known_names
        ]
        selected_name = self.__dict__.get("editing_account_name")
        configured_name = getattr(self.config_data, "account_name", "")
        if selected_name not in known_names:
            selected_name = configured_name if configured_name in known_names else None
        if selected_name is None and accounts:
            selected_name = accounts[0].name
        selected_name = selected_name or "默认账号"
        selected_cookie = next(
            (account.cookie for account in accounts if account.name == selected_name),
            "",
        )
        return sanitize_config(AppConfig(
            cookie=selected_cookie,
            account_name=selected_name,
            accounts=accounts,
            room_id=self.room_var.get().strip(),
            check_interval=self._safe_int_var(self.interval_var, 10),
            auto_claim=bool(self.auto_claim_var.get()),
            task_ids=self.task_ids_text.get("1.0", "end").strip(),
            watch_threads=self._safe_int_var(self.watch_threads_var, 1),
            notify_url=self.notify_url_var.get().strip(),
            active_accounts=active_accounts,
        ))

    def _clear_initial_focus(self) -> None:
        self.focus_force()

    def _paste_room_id(self) -> None:
        try:
            value = self.clipboard_get().strip()
        except tk.TclError:
            self._log("剪贴板没有可粘贴的房间号")
            return
        if value:
            self.room_var.set(value)
            self._refresh_summary_bar()
            self._log("已从剪贴板粘贴直播间房号")

    def _reset_room_id(self) -> None:
        self.room_var.set(DEFAULT_ROOM_ID)
        self._refresh_summary_bar()
        self._log(f"已恢复默认直播间房号：{DEFAULT_ROOM_ID}")

    def _open_live_room(self) -> None:
        room_id = normalize_room_id(self.room_var.get().strip()) or DEFAULT_ROOM_ID
        self.room_var.set(room_id)
        self._refresh_summary_bar()
        url = f"https://live.bilibili.com/{room_id}"
        webbrowser.open(url)
        self._log(f"已打开 B 站直播间：{url}")

    def _toggle_run(self) -> None:
        if self.watcher and self.watcher.running:
            self._stop()
            return
        self._start()

    def _toggle_advanced_settings(self) -> None:
        self.advanced_visible_var.set(not bool(self.advanced_visible_var.get()))
        self._refresh_advanced_settings()

    def _refresh_advanced_settings(self) -> None:
        if not hasattr(self, "advanced_frame"):
            return
        if bool(self.advanced_visible_var.get()):
            self.advanced_frame.grid()
            if hasattr(self, "advanced_button"):
                self.advanced_button.set_appearance(text="收起", fill=SECONDARY, foreground=TEXT, active_fill=SECONDARY_ACTIVE)
        else:
            self.advanced_frame.grid_remove()
            if hasattr(self, "advanced_button"):
                self.advanced_button.set_appearance(text="展开", fill=SECONDARY, foreground=TEXT, active_fill=SECONDARY_ACTIVE)

    def _toggle_auto_claim(self) -> None:
        enabled = not bool(self.auto_claim_var.get())
        self.auto_claim_var.set(enabled)
        self._refresh_auto_claim_button()
        watcher = getattr(self, "watcher", None)
        if watcher is not None:
            setter = getattr(watcher, "set_auto_claim", None)
            if callable(setter):
                setter(enabled)
        if watcher is not None and bool(getattr(watcher, "running", False)):
            if enabled:
                self._show_notice(
                    "自动领取已开启",
                    "挂宝会继续累计观看进度，等待当前所有任务完成后再统一领取。",
                )
            else:
                self._show_notice(
                    "自动领取已关闭",
                    "挂宝继续运行；已完成奖励需要点击“领取奖励”手动领取。",
                )

    def _toggle_auto_scroll(self) -> None:
        if hasattr(self, "auto_scroll_button"):
            self.auto_scroll_var.set(not bool(self.auto_scroll_var.get()))
            checked = bool(self.auto_scroll_var.get())
            self.auto_scroll_button.set_checked(checked, "自动滚动" if checked else "手动滚动")

    def _refresh_auto_claim_button(self) -> None:
        if bool(self.auto_claim_var.get()):
            if isinstance(self.auto_claim_button, ToggleSwitch):
                self.auto_claim_button.set_checked(True, "已开启")
            else:
                self.auto_claim_button.set_appearance(text="已开启", fill=ACCENT_SOFT, foreground=ACCENT, active_fill=ACCENT_SOFT_ACTIVE)
        else:
            if isinstance(self.auto_claim_button, ToggleSwitch):
                self.auto_claim_button.set_checked(False, "已关闭")
            else:
                self.auto_claim_button.set_appearance(text="已关闭", fill=SOFT_SURFACE, foreground=MUTED, active_fill=SECONDARY_ACTIVE)

    def _refresh_summary_bar(self) -> None:
        room = self.room_var.get().strip() if hasattr(self, "room_var") else ""
        self.room_status_var.set(f"直播间：{room or '未填写'}")
        if hasattr(self, "room_hint_var"):
            self.room_hint_var.set(self._room_hint_text(room))
        task_ids = ""
        if hasattr(self, "task_ids_text"):
            task_ids = self.task_ids_text.get("1.0", "end").strip()
        elif hasattr(self, "config_data"):
            task_ids = self.config_data.task_ids
        task_count = len(parse_task_ids(task_ids))
        if hasattr(self, "task_id_status_var"):
            if task_count:
                self.task_id_status_var.set(f"任务 ID：已填写 {task_count} 个，启动后继续自动校准")
            else:
                self.task_id_status_var.set("任务 ID：按直播间自动获取")
        cookie = ""
        if hasattr(self, "cookie_text"):
            cookie = self.cookie_text.get("1.0", "end").strip()
        else:
            cookie = self.cookie_var.get().strip()
        self.credential_status_var.set(f"凭据：{'已填写' if cookie else '未填写'}")

    def _room_hint_text(self, room: str) -> str:
        room = room.strip()
        if not room:
            return f"默认房间号 {DEFAULT_ROOM_ID}；留空保存后也会恢复默认。任务 ID 启动后自动获取。"
        if room == DEFAULT_ROOM_ID:
            return f"默认房间号 {DEFAULT_ROOM_ID} 已填好；任务 ID 启动后按此房间自动获取。"
        return "已使用当前房间号；任务 ID 启动后按此房间自动获取。"

    def _refresh_room_placeholder(self) -> None:
        if not hasattr(self, "room_placeholder") or not hasattr(self, "room_var"):
            return
        self._refresh_summary_bar()
        if self.room_var.get().strip():
            self.room_placeholder.grid_remove()
        else:
            self.room_placeholder.grid()

    def _refresh_cookie_placeholder(self) -> None:
        if not hasattr(self, "cookie_text") or not hasattr(self, "cookie_empty_label"):
            return
        content = self.cookie_text.get("1.0", "end").strip()
        if content:
            self.cookie_empty_label.place_forget()
            if hasattr(self, "cookie_validation_var"):
                validation_snapshot = getattr(self, "_cookie_validation_cookie", "")
                if validation_snapshot and content != validation_snapshot:
                    self._cookie_validation_generation = getattr(self, "_cookie_validation_generation", 0) + 1
                    self._cookie_validation_cookie = ""
                    self.cookie_validation_var.set("Cookie 待验证")
                elif self.cookie_validation_var.get() in {"Cookie 未验证", "Cookie 未填写"}:
                    self.cookie_validation_var.set("Cookie 已填写")
        else:
            self.cookie_empty_label.place(relx=0.5, rely=0.5, anchor="center")
            if hasattr(self, "cookie_validation_var"):
                if getattr(self, "_cookie_validation_cookie", ""):
                    self._cookie_validation_generation = getattr(self, "_cookie_validation_generation", 0) + 1
                    self._cookie_validation_cookie = ""
                self.cookie_validation_var.set("Cookie 未填写")

    def _refresh_backend_summary(self, snapshot: list[WatchWorkerStatus] | None = None) -> None:
        if self.started_at is None:
            self.backend_start_var.set("启动后更新")
            self.backend_elapsed_var.set("启动后更新")
            self.backend_next_var.set("启动后更新")
            self.backend_network_var.set("未启动")
            return

        now = datetime.now()
        elapsed_seconds = max(0, int((now - self.started_at).total_seconds()))
        rows = snapshot or []
        intervals = [row.interval for row in rows if row.interval is not None]
        server_rate: float | None = None
        rate_getter = getattr(self.watcher, "get_server_credit_rate", None)
        if callable(rate_getter):
            try:
                candidate_rate = rate_getter()
                if candidate_rate is not None:
                    server_rate = max(0.0, float(candidate_rate))
            except (TypeError, ValueError):
                server_rate = None

        self.backend_start_var.set(self.started_at.strftime("%H:%M:%S"))
        self.backend_elapsed_var.set(self._format_elapsed_time(elapsed_seconds))
        self.backend_next_var.set(f"约 {min(intervals)} 秒" if intervals else "等待返回")
        self.backend_network_var.set(_backend_network_label(rows, server_rate))

    def _format_elapsed_time(self, seconds: int) -> str:
        if seconds < 60:
            return f"{seconds} 秒"
        minutes, rest = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes} 分 {rest} 秒"
        hours, minutes = divmod(minutes, 60)
        return f"{hours} 时 {minutes} 分"

    def _safe_int_var(self, variable: tk.IntVar, default: int) -> int:
        try:
            return int(variable.get())
        except (tk.TclError, ValueError):
            return default

    def _apply_narrow_monitor_layout(self, narrow: bool) -> None:
        """在最小窗口和高 DPI 逻辑宽度下保持概览与日志完整。"""

        if not hasattr(self, "progress_cell"):
            return
        gap = 5 if narrow else 12
        padding = (8, 12) if narrow else (14, 14)
        for panel in (self.progress_cell, self.status_cell, self.reward_cell):
            panel.pad_x, panel.pad_y = padding
            panel._redraw()
        self.progress_cell.grid_configure(padx=(0, gap))
        self.status_cell.grid_configure(padx=gap)
        self.reward_cell.grid_configure(padx=(gap, 0))
        wrap = 96 if narrow else 128
        self.progress_title_label.configure(wraplength=wrap)
        self.progress_detail_label.configure(wraplength=wrap)
        self.reward_detail_label.configure(wraplength=145 if narrow else 180)

        if narrow:
            self.log_title_group.grid_configure(row=0, column=0, sticky="w")
            self.log_tools.grid_configure(row=1, column=0, sticky="w", pady=(10, 0))
            self.auto_scroll_button.configure(width=92)
            self.auto_scroll_button.pack_configure(padx=(0, 5))
            for button in self.log_view_buttons.values():
                button.configure(width=64)
                button.pack_configure(padx=(0, 4))
            self.clear_log_button.configure(width=68)
            self.clear_log_button.pack_configure(padx=(0, 5))
            self.copy_log_button.configure(width=68)
        else:
            self.log_title_group.grid_configure(row=0, column=0, sticky="w")
            self.log_tools.grid_configure(row=0, column=1, sticky="e", pady=0)
            self.auto_scroll_button.configure(width=106)
            self.auto_scroll_button.pack_configure(padx=(0, 12))
            for button in self.log_view_buttons.values():
                button.configure(width=82)
                button.pack_configure(padx=(0, 8))
            self.clear_log_button.configure(width=88)
            self.clear_log_button.pack_configure(padx=(0, 10))
            self.copy_log_button.configure(width=88)

    def _on_window_configure(self, event: tk.Event) -> None:
        if event.widget is not self:
            return
        if getattr(self, "_responsive_debounce_job", None) is not None:
            try:
                self.after_cancel(self._responsive_debounce_job)
            except Exception:
                pass
        self._responsive_debounce_job = self.after(50, lambda: self._refresh_responsive_layout())

    def _refresh_responsive_layout(self, event: tk.Event | None = None) -> None:
        if event is not None and event.widget is not self:
            return
        height = self.winfo_height()
        width = self.winfo_width()
        # 1280×840 是产品默认窗口，必须直接呈现完整可用布局；这个阈值让默认
        # 窗口采用经校准的紧凑尺寸，而不是先按超高窗口排版后再被系统裁切。
        compact = height < 900
        narrow = width < 1200
        if narrow != self._narrow_layout:
            self._narrow_layout = narrow
            if narrow:
                self.execution_intro.grid_remove()
                self.controls.columnconfigure(0, minsize=0)
            else:
                self.execution_intro.grid()
                self.controls.columnconfigure(0, minsize=118)
            self._apply_narrow_monitor_layout(narrow)
        if compact == self._compact_layout:
            return
        self._compact_layout = compact
        if compact:
            self._apply_layout_sizes(
                commandbar=64,
                statusbar=40,
                credential=520,
                cookie=76,
                cookie_lines=2,
                overview=164,
                monitor_top=170,
                log_panel=400,
                log_wrap=320,
                log_lines=14,
                side_pad=(14, 6),
                work_pad=(0, 14),
            )
        else:
            self._apply_layout_sizes(
                commandbar=66,
                statusbar=40,
                credential=530,
                cookie=84,
                cookie_lines=3,
                overview=166,
                monitor_top=172,
                log_panel=430,
                log_wrap=350,
                log_lines=16,
                side_pad=(16, 8),
                work_pad=(0, 16),
            )

    def _apply_layout_sizes(
        self,
        *,
        commandbar: int,
        statusbar: int,
        credential: int,
        cookie: int,
        cookie_lines: int,
        overview: int,
        monitor_top: int,
        log_panel: int,
        log_wrap: int,
        log_lines: int,
        side_pad: tuple[int, int],
        work_pad: tuple[int, int],
    ) -> None:
        if hasattr(self, "commandbar"):
            self.commandbar.configure(height=commandbar)
        if hasattr(self, "statusbar"):
            self.statusbar.configure(height=statusbar)
        if hasattr(self, "credential_panel"):
            self.credential_panel.min_height = credential
            self.credential_panel.configure(height=credential)
        if hasattr(self, "cookie_box"):
            self.cookie_box.min_height = cookie
            self.cookie_box.configure(height=cookie)
        if hasattr(self, "cookie_text"):
            self.cookie_text.configure(height=cookie_lines)
        if hasattr(self, "overview_panel"):
            self.overview_panel.min_height = overview
            self.overview_panel.configure(height=overview)
            for _cell in getattr(self, "_overview_cells", ()):
                _cell.min_height = overview
                _cell.configure(height=overview)
        if hasattr(self, "log_panel"):
            self.log_panel.min_height = log_panel
            self.log_panel.configure(height=log_panel)
        if hasattr(self, "log_wrap"):
            self.log_wrap.min_height = log_wrap
            self.log_wrap.configure(height=log_wrap)
        if hasattr(self, "log_text"):
            self.log_text.configure(height=log_lines)
        if hasattr(self, "body"):
            side = self.body.grid_slaves(row=0, column=0)
            work = self.body.grid_slaves(row=0, column=1)
            if side:
                side[0].grid_configure(padx=(side_pad[0], side_pad[1]), pady=(8, 10 if self._compact_layout else 12))
            if work:
                work[0].grid_configure(padx=(work_pad[0], work_pad[1]), pady=(8, 10 if self._compact_layout else 12))
        if hasattr(self, "monitor"):
            self.monitor.rowconfigure(1, minsize=monitor_top)

    def _open_source_url(self) -> None:
        webbrowser.open(SOURCE_URL)
        self._log("已打开开源地址")

    def _copy_source_url(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(SOURCE_URL)
        self._log("开源地址已复制")

    @staticmethod
    def _sponsor_cache_lifetime_seconds(order: SponsorOrder) -> float:
        provider_lifetime = int(order.expires_in_seconds or 0)
        if provider_lifetime <= 0:
            return float(SPONSOR_ORDER_CACHE_TTL_SECONDS)
        return float(
            min(
                SPONSOR_ORDER_CACHE_TTL_SECONDS,
                max(0, provider_lifetime - SPONSOR_ORDER_CACHE_EXPIRY_GUARD_SECONDS),
            )
        )

    @staticmethod
    def _sponsor_order_has_expired(order: SponsorOrder, now: float | None = None) -> bool:
        """Reject a cached QR by its absolute provider deadline, not only cache age."""

        expires_at = str(order.expires_at or "").strip()
        if not expires_at:
            return False
        try:
            deadline = datetime.fromisoformat(expires_at.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, OverflowError):
            return False
        current = time.time() if now is None else now
        return deadline <= current + SPONSOR_ORDER_CACHE_EXPIRY_GUARD_SECONDS

    def _load_persistent_sponsor_order_cache(self) -> None:
        """Load still-valid QR orders so the first dialog paint does not wait on HTTPS."""

        try:
            if not SPONSOR_ORDER_CACHE_PATH.exists():
                return
            if SPONSOR_ORDER_CACHE_PATH.stat().st_size > SPONSOR_ORDER_CACHE_MAX_BYTES:
                return
            payload = json.loads(SPONSOR_ORDER_CACHE_PATH.read_text(encoding="utf-8"))
            records = payload.get("orders", {}) if isinstance(payload, dict) else {}
            if not isinstance(records, dict):
                return
            client = SponsorClient.from_environment()
        except (OSError, ValueError, SponsorError):
            return

        now = time.time()
        loaded: dict[str, tuple[float, SponsorClient, SponsorOrder, bytes]] = {}
        for raw_amount, raw_record in records.items():
            if not isinstance(raw_record, dict):
                continue
            try:
                amount = f"{normalize_amount(str(raw_amount)):.2f}"
                saved_at = float(raw_record.get("saved_at") or 0)
                expires_at = str(raw_record.get("expires_at") or "").strip()
                expires_in_seconds = int(raw_record.get("expires_in_seconds") or 0)
                order_id = str(raw_record.get("order_id") or "").strip()
                qr_encoded = str(raw_record.get("qr_png") or "")
                qr_data = base64.b64decode(qr_encoded, validate=True)
                cached_base_url = str(raw_record.get("base_url") or "").rstrip("/")
            except (ValueError, TypeError, SponsorError):
                continue
            if cached_base_url != client.base_url:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", order_id):
                continue
            if not qr_data.startswith(b"\x89PNG\r\n\x1a\n") or len(qr_data) > 512 * 1024:
                continue
            order = SponsorOrder(
                order_id=order_id,
                expires_at=expires_at,
                expires_in_seconds=expires_in_seconds,
            )
            cache_age = now - saved_at
            if (
                saved_at <= 0
                or cache_age < 0
                or cache_age >= self._sponsor_cache_lifetime_seconds(order)
                or self._sponsor_order_has_expired(order, now)
            ):
                continue
            loaded[amount] = (
                saved_at,
                client,
                order,
                qr_data,
            )

        with self._sponsor_cache_lock:
            self._sponsor_order_cache.update(loaded)
        client.close()
        self._prune_sponsor_order_cache()

    def _prune_sponsor_order_cache(self) -> bool:
        now = time.time()
        with self._sponsor_cache_lock:
            removed = []
            total_bytes = 0
            kept = 0
            for amount, cached in sorted(self._sponsor_order_cache.items(), key=lambda item: item[1][0], reverse=True):
                saved_at, client, order, qr_data = cached
                age = now - saved_at
                if (age < 0 or age >= self._sponsor_cache_lifetime_seconds(order)
                        or self._sponsor_order_has_expired(order, now)
                        or kept >= SPONSOR_ORDER_CACHE_MAX_ENTRIES
                        or total_bytes + len(qr_data) > SPONSOR_ORDER_CACHE_MAX_BYTES // 2):
                    removed.append(self._sponsor_order_cache.pop(amount))
                else:
                    kept += 1
                    total_bytes += len(qr_data)
            retained_clients = {id(item[1]) for item in self._sponsor_order_cache.values()}
            closed = set()
            for _saved_at, client, _order, _qr in removed:
                if id(client) not in retained_clients and id(client) not in closed:
                    client.close()
                    closed.add(id(client))
            return bool(removed)

    def _cleanup_sponsor_cache(self) -> None:
        if self._closing:
            return
        if self._prune_sponsor_order_cache():
            self._persist_sponsor_order_cache()
        self.after(60000, self._cleanup_sponsor_cache)

    def _persist_sponsor_order_cache(self) -> None:
        self._prune_sponsor_order_cache()
        now = time.time()
        records: dict[str, dict[str, object]] = {}
        with self._sponsor_cache_lock:
            snapshot = tuple(self._sponsor_order_cache.items())
            for amount, (saved_at, client, order, qr_data) in snapshot:
                cache_age = now - saved_at
                if (
                    cache_age < 0
                    or cache_age >= self._sponsor_cache_lifetime_seconds(order)
                    or self._sponsor_order_has_expired(order, now)
                ):
                    continue
                records[amount] = {
                    "saved_at": saved_at,
                    "base_url": client.base_url,
                    "order_id": order.order_id,
                    "expires_at": order.expires_at,
                    "expires_in_seconds": order.expires_in_seconds,
                    "qr_png": base64.b64encode(qr_data).decode("ascii"),
                }
        payload = json.dumps({"version": 1, "orders": records}, ensure_ascii=False, separators=(",", ":"))
        temporary_path = None
        try:
            SPONSOR_ORDER_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            # Never hold the UI's cache lock during disk I/O. Each writer owns its temp file.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False,
                                             dir=SPONSOR_ORDER_CACHE_PATH.parent, suffix=".tmp") as stream:
                temporary_path = Path(stream.name)
                stream.write(payload)
            os.replace(temporary_path, SPONSOR_ORDER_CACHE_PATH)
        except OSError:
            pass
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _cache_sponsor_order(
        self,
        amount: str,
        client: SponsorClient,
        order: SponsorOrder,
        qr_data: bytes,
    ) -> None:
        with self._sponsor_cache_lock:
            if self.__dict__.get("_closing", False):
                client.close()
                return
            old = self._sponsor_order_cache.pop(amount, None)
            self._sponsor_order_cache[amount] = (
                time.time(),
                client,
                order,
                qr_data,
            )
            if old is not None and all(item[1] is not old[1] for item in self._sponsor_order_cache.values()):
                old[1].close()
            self._prune_sponsor_order_cache()
        self._persist_sponsor_order_cache()

    def _remove_cached_sponsor_order(self, amount: str) -> None:
        with self._sponsor_cache_lock:
            old = self._sponsor_order_cache.pop(amount, None)
            if old is not None and all(item[1] is not old[1] for item in self._sponsor_order_cache.values()):
                old[1].close()
        self._persist_sponsor_order_cache()

    def _warm_sponsor_service(self) -> None:
        """Prefetch the default amount first, then the remaining presets."""

        if self.preview_mode:
            return
        with self._sponsor_cache_lock:
            if self._sponsor_warm_started:
                return
            self._sponsor_warm_started = True
        self._sponsor_warm_ready.clear()
        self._sponsor_prefetch_ready.clear()

        preset_amounts = ["10.00"] + [
            f"{amount:.2f}"
            for amount in SPONSOR_PRESET_AMOUNTS
            if f"{amount:.2f}" != "10.00"
        ]
        def warm_up() -> None:
            intent_id = self._sponsor_checkout_intent_id
            claimed: dict[str, threading.Event] = {}
            waiters: dict[str, threading.Event] = {}
            for amount in preset_amounts:
                if self._cached_sponsor_order(amount) is not None:
                    continue
                with self._sponsor_cache_lock:
                    inflight = self._sponsor_order_inflight.get(amount)
                    if inflight is None:
                        inflight = threading.Event()
                        self._sponsor_order_inflight[amount] = inflight
                        self._sponsor_order_errors.pop(amount, None)
                        claimed[amount] = inflight
                    else:
                        waiters[amount] = inflight

            workers: list[threading.Thread] = []

            def prefetch_one(amount: str, inflight: threading.Event) -> None:
                error: SponsorError | None = None
                try:
                    if self._cached_sponsor_order(amount) is None:
                        self._create_sponsor_order_network(amount, intent_id=intent_id)
                except SponsorError as exc:
                    error = exc
                finally:
                    self._complete_sponsor_order_inflight(amount, inflight, error)
                    if amount == "10.00":
                        # The sponsor dialog defaults to ¥10.  Do not make it
                        # wait for the slowest of the other four provider calls.
                        self._sponsor_warm_ready.set()

            default_inflight = claimed.pop("10.00", None)
            if default_inflight is not None:
                default_worker = threading.Thread(
                    target=lambda: prefetch_one("10.00", default_inflight),
                    name="SponsorPrefetch-10.00",
                    daemon=True,
                )
                workers.append(default_worker)
                default_worker.start()
            elif self._cached_sponsor_order("10.00") is not None:
                self._sponsor_warm_ready.set()

            # Each amount publishes its own result immediately; slow providers cannot block other QR codes.
            for amount, inflight in claimed.items():
                worker = threading.Thread(
                    target=lambda value=amount, event=inflight: prefetch_one(value, event),
                    name=f"SponsorPrefetch-{amount}",
                    daemon=True,
                )
                workers.append(worker)
                worker.start()

            for worker in workers:
                worker.join()

            for amount, inflight in waiters.items():
                inflight.wait(45.0)
                if amount == "10.00":
                    self._sponsor_warm_ready.set()
            self._sponsor_warm_ready.set()
            self._sponsor_prefetch_ready.set()

        def run_warm_up() -> None:
            try:
                warm_up()
            finally:
                # 这是一次预热的进行中标记，不是“本次进程曾预热”标记。
                # 订单缓存过期后允许再次批量补齐，避免切换金额重新等网络。
                with self._sponsor_cache_lock:
                    self._sponsor_warm_started = False

        threading.Thread(target=run_warm_up, name="SponsorWarmup", daemon=True).start()

    def _complete_sponsor_order_inflight(
        self,
        amount: str,
        inflight: threading.Event,
        error: SponsorError | None = None,
    ) -> None:
        with self._sponsor_cache_lock:
            if error is not None:
                self._sponsor_order_errors[amount] = str(error)
                while len(self._sponsor_order_errors) > SPONSOR_ORDER_CACHE_MAX_ENTRIES:
                    self._sponsor_order_errors.pop(next(iter(self._sponsor_order_errors)))
            if self._sponsor_order_inflight.get(amount) is inflight:
                self._sponsor_order_inflight.pop(amount, None)
            inflight.set()

    def _create_sponsor_order_network(
        self,
        amount: str,
        *,
        intent_id: str,
    ) -> tuple[SponsorClient, SponsorOrder, bytes]:
        client = SponsorClient.from_environment()
        try:
            for attempt in range(3):
                try:
                    order = client.create_order(
                        amount,
                        app_version=__version__,
                        install_id=self._sponsor_install_id,
                        checkout_intent_id=intent_id,
                    )
                    if self._sponsor_order_has_expired(order):
                        # Reusing an expired idempotency key returns the old payment order.
                        if attempt < 2:
                            intent_id = create_checkout_intent_id()
                            continue
                        raise SponsorError("支付通道返回的二维码已过期，请重新获取")
                    qr_data = client.download_order_qr(order)
                    self._cache_sponsor_order(amount, client, order, qr_data)
                    return client, order, qr_data
                except SponsorUnavailable:
                    if attempt < 2:
                        time.sleep(0.6 * (attempt + 1))
                        continue
                    raise
            raise SponsorUnavailable("支付订单生成失败，请稍后重试")
        finally:
            # Cached clients only supply configuration; status polling creates its own Session.
            client.close()

    def _get_or_create_sponsor_order(
        self,
        amount: str,
    ) -> tuple[SponsorClient, SponsorOrder, bytes]:
        """Return a cached order or singleflight one network request per amount."""

        cached = self._cached_sponsor_order(amount)
        if cached is not None:
            return cached

        with self._sponsor_cache_lock:
            inflight = self._sponsor_order_inflight.get(amount)
            if inflight is None:
                inflight = threading.Event()
                self._sponsor_order_inflight[amount] = inflight
                self._sponsor_order_errors.pop(amount, None)
                leader = True
            else:
                leader = False

        if not leader:
            if not inflight.wait(45.0):
                raise SponsorUnavailable("支付订单生成超时，请稍后重试")
            cached = self._cached_sponsor_order(amount)
            if cached is not None:
                return cached
            with self._sponsor_cache_lock:
                error = self._sponsor_order_errors.get(amount)
            if error is not None:
                raise SponsorUnavailable(error)
            raise SponsorUnavailable("支付订单生成失败，请稍后重试")

        error: SponsorError | None = None
        try:
            return self._create_sponsor_order_network(
                amount,
                intent_id=self._sponsor_checkout_intent_id,
            )
        except SponsorError as exc:
            error = exc
            raise
        except Exception as exc:
            error = SponsorUnavailable("二维码生成失败，请稍后重试")
            raise error from exc
        finally:
            self._complete_sponsor_order_inflight(amount, inflight, error)

    def _cached_sponsor_order(
        self,
        amount: str,
    ) -> tuple[SponsorClient, SponsorOrder, bytes] | None:
        with self._sponsor_cache_lock:
            cached = self._sponsor_order_cache.get(amount)
        if cached is None:
            return None
        created_at, client, order, qr_data = cached
        now = time.time()
        cache_age = now - created_at
        if (
            cache_age < 0
            or cache_age >= self._sponsor_cache_lifetime_seconds(order)
            or self._sponsor_order_has_expired(order, now)
        ):
            self._remove_cached_sponsor_order(amount)
            return None
        return client, order, qr_data

    def _forget_current_sponsor_order(self) -> None:
        amount_var = getattr(self, "_sponsor_amount_var", None)
        if amount_var is not None:
            self._remove_cached_sponsor_order(amount_var.get())

    def _rotate_sponsor_checkout_intent(self) -> None:
        self._sponsor_checkout_intent_id = create_checkout_intent_id()

    def _show_sponsor_dialog(self) -> tk.Toplevel:
        if self._sponsor_window is not None:
            try:
                if self._sponsor_window.winfo_exists():
                    if isinstance(self._sponsor_window, AppDialog):
                        self._sponsor_window.bring_to_front()
                    else:
                        self._sponsor_window.deiconify()
                        self._sponsor_window.lift()
                        self._sponsor_window.focus_set()
                    return self._sponsor_window
            except tk.TclError:
                self._sponsor_window = None

        top = AppDialog(
            self,
            title="支持作者",
            width=560,
            height=720,
            on_close=self._close_sponsor_dialog,
            show_title=False,
        )
        self._sponsor_window = top
        self._sponsor_generation += 1
        self._sponsor_order = None
        self._sponsor_client = None
        self._sponsor_loading = False
        self._sponsor_success_shown = False
        container = tk.Frame(top.content, bg=APP_BG, padx=26, pady=18)
        container.pack(fill="both", expand=True)
        sponsor_heading = tk.Frame(container, bg=APP_BG, highlightthickness=0, borderwidth=0)
        sponsor_heading.pack(fill="x")
        tk.Frame(
            sponsor_heading,
            bg=ACCENT,
            width=3,
            height=20,
            highlightthickness=0,
            borderwidth=0,
        ).pack(side="left", padx=(0, 10))
        tk.Label(
            sponsor_heading,
            text="支持作者",
            bg=APP_BG,
            fg=TEXT,
            font=("Microsoft YaHei UI", 15, "bold"),
        ).pack(side="left")
        tk.Label(
            container,
            text="选择金额后会自动刷新二维码 · 完全自愿，不解锁任何功能",
            bg=APP_BG,
            fg=MUTED,
            font=("Microsoft YaHei UI", 9),
            wraplength=500,
            justify="left",
        ).pack(anchor="w", pady=(3, 14))

        amount_panel = RoundedPanel(
            container,
            fill=SURFACE,
            background=APP_BG,
            radius=16,
            padding=(14, 12),
            min_height=64,
            outline=SUBTLE_OUTLINE,
            shadow=False,
            auto_height=True,
        )
        amount_panel.pack(fill="x")
        amount_row = tk.Frame(amount_panel.inner, bg=SURFACE, highlightthickness=0, borderwidth=0)
        amount_row.pack(fill="x")
        self._sponsor_amount_var = tk.StringVar(value="10.00")
        self._sponsor_amount_choice = "10.00"
        self._sponsor_amount_buttons: dict[str, LabelButton] = {}
        preset_amounts = tuple(f"{amount:.2f}" for amount in SPONSOR_PRESET_AMOUNTS)
        amount_choices = (*preset_amounts, "other")
        for index, amount in enumerate(amount_choices):
            amount_row.columnconfigure(index, weight=1, uniform="sponsor_amount")
            selected = amount == self._sponsor_amount_choice
            label = "其他" if amount == "other" else f"¥{amount.removesuffix('.00')}"
            button = LabelButton(
                amount_row,
                text=label,
                command=lambda value=amount: self._select_sponsor_amount(value),
                fill=ACCENT_SOFT if selected else SECONDARY,
                foreground=ACCENT if selected else MUTED,
                active_fill=ACCENT_SOFT_ACTIVE if selected else SECONDARY_ACTIVE,
                outline=ACCENT_BORDER if selected else SUBTLE_OUTLINE,
                font=("Microsoft YaHei UI", 10, "bold"),
                height=40,
                radius=10,
            )
            button.grid(
                row=0,
                column=index,
                sticky="ew",
                padx=(0 if index == 0 else 4, 0 if index == len(amount_choices) - 1 else 4),
            )
            self._sponsor_amount_buttons[amount] = button

        self._sponsor_custom_frame = tk.Frame(
            amount_panel.inner,
            bg=SURFACE,
            highlightthickness=0,
            borderwidth=0,
        )
        self._sponsor_custom_frame.columnconfigure(1, weight=1)
        tk.Label(
            self._sponsor_custom_frame,
            text="自定义",
            bg=SURFACE,
            fg=TEXT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).grid(row=0, column=0, sticky="w", padx=(0, 10))
        custom_entry_shell = tk.Frame(
            self._sponsor_custom_frame,
            bg=FIELD_BG,
            highlightbackground=FIELD_OUTLINE,
            highlightcolor=ACCENT,
            highlightthickness=1,
            padx=10,
            pady=7,
        )
        custom_entry_shell.grid(row=0, column=1, sticky="ew")
        tk.Label(
            custom_entry_shell,
            text="¥",
            bg=FIELD_BG,
            fg=MUTED,
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side="left", padx=(0, 5))
        self._sponsor_custom_amount_var = tk.StringVar(value="")
        self._sponsor_custom_entry = tk.Entry(
            custom_entry_shell,
            textvariable=self._sponsor_custom_amount_var,
            bg=FIELD_BG,
            fg=TEXT,
            insertbackground=TEXT,
            borderwidth=0,
            relief="flat",
            font=("Microsoft YaHei UI", 10),
        )
        self._sponsor_custom_entry.pack(side="left", fill="x", expand=True)
        self._sponsor_custom_entry.bind("<Return>", self._submit_custom_sponsor_amount)
        self._sponsor_custom_amount_var.trace_add(
            "write",
            self._schedule_custom_sponsor_amount,
        )
        tk.Label(
            self._sponsor_custom_frame,
            text="停止输入后自动生成",
            bg=SURFACE,
            fg=MUTED,
            font=("Microsoft YaHei UI", 8),
        ).grid(row=1, column=1, sticky="w", pady=(5, 0))

        qr_panel = RoundedPanel(
            container,
            fill=SURFACE,
            background=APP_BG,
            radius=18,
            padding=(16, 14),
            min_height=342,
            outline=SUBTLE_OUTLINE,
            shadow=True,
            auto_height=False,
        )
        qr_panel.pack(fill="x", pady=(14, 0))
        qr_panel.inner.columnconfigure(0, weight=1)
        self._sponsor_qr_label = tk.Label(
            qr_panel.inner,
            text="正在准备 ¥10 支付二维码…",
            bg=FIELD_BG,
            fg=MUTED,
            width=28,
            height=12,
            justify="center",
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self._sponsor_qr_label.grid(row=0, column=0, sticky="n", pady=(0, 10))
        self._sponsor_status_var = tk.StringVar(value="正在创建安全支付订单…")
        tk.Label(
            qr_panel.inner,
            textvariable=self._sponsor_status_var,
            bg=SURFACE,
            fg=MUTED,
            font=("Microsoft YaHei UI", 9),
            wraplength=350,
            justify="center",
        ).grid(row=1, column=0, sticky="ew")

        self._sponsor_success_frame = RoundedPanel(
            container,
            fill=ACCENT_SOFT,
            background=APP_BG,
            radius=14,
            padding=(14, 10),
            min_height=54,
            outline=ACCENT_BORDER,
            shadow=False,
            auto_height=True,
        )
        sponsor_group_row = tk.Frame(
            self._sponsor_success_frame.inner,
            bg=ACCENT_SOFT,
            highlightthickness=0,
            borderwidth=0,
        )
        sponsor_group_row.pack(fill="x")
        success_title = tk.Label(
            sponsor_group_row,
            text=f"交流群  {SPONSOR_QQ_GROUP}",
            bg=ACCENT_SOFT,
            fg=TEXT,
            font=("Microsoft YaHei UI", 11, "bold"),
        )
        success_title.pack(side="left")
        LabelButton(
            sponsor_group_row,
            text="复制群号",
            command=self._copy_sponsor_group,
            fill=SURFACE,
            foreground=ACCENT,
            active_fill=ACCENT_SOFT_ACTIVE,
            outline=ACCENT_BORDER,
            height=34,
            width=88,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="right")

        self._sponsor_group_prompt = tk.Frame(
            container,
            bg=APP_BG,
            highlightthickness=0,
            borderwidth=0,
        )
        self._sponsor_group_prompt.pack(pady=(10, 0))
        tk.Label(
            self._sponsor_group_prompt,
            text="已经支持过？",
            bg=APP_BG,
            fg=MUTED,
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")
        self._sponsor_group_button = FlatButton(
            self._sponsor_group_prompt,
            "查看交流群  →",
            self._reveal_sponsor_group,
            fill=APP_BG,
            foreground=ACCENT,
            active_fill=ACCENT_SOFT,
            active_foreground=ACCENT_ACTIVE,
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self._sponsor_group_button.pack(side="left", padx=(2, 0))

        self._sponsor_retry_button = PillButton(
            container,
            "重新获取二维码",
            self._start_sponsor_order,
            fill=SECONDARY,
            foreground=TEXT,
            active_fill=SECONDARY_ACTIVE,
            outline=BUTTON_OUTLINE,
            height=38,
        )
        self._start_sponsor_order()
        return top

    def _select_sponsor_amount(self, amount: str) -> None:
        self._cancel_custom_sponsor_job()
        if amount == self._sponsor_amount_choice and self._sponsor_order is not None:
            return
        self._sponsor_amount_choice = amount
        if amount == "other":
            self._cancel_sponsor_poll()
            self._sponsor_generation += 1
            self._sponsor_order = None
            self._sponsor_client = None
            if not getattr(self, "_sponsor_group_revealed", False):
                self._sponsor_success_frame.pack_forget()
            self._hide_sponsor_retry()
            if not self._sponsor_custom_frame.winfo_manager():
                self._sponsor_custom_frame.pack(fill="x", pady=(12, 0))
            self._sponsor_qr_label.configure(
                image="",
                text="输入金额后自动生成二维码",
                fg=MUTED,
                width=28,
                height=12,
            )
            self._sponsor_status_var.set("请输入 1–9999 元，最多两位小数")
            self._refresh_sponsor_amount_buttons()
            self._sponsor_custom_entry.focus_set()
            return

        if self._sponsor_custom_frame.winfo_manager():
            self._sponsor_custom_frame.pack_forget()
        self._sponsor_amount_var.set(amount)
        self._refresh_sponsor_amount_buttons()
        self._start_sponsor_order()

    def _refresh_sponsor_amount_buttons(self) -> None:
        for value, button in self._sponsor_amount_buttons.items():
            selected = value == self._sponsor_amount_choice
            button.outline = ACCENT_BORDER if selected else SUBTLE_OUTLINE
            label = "其他" if value == "other" else f"¥{value.removesuffix('.00')}"
            button.set_appearance(
                text=label,
                fill=ACCENT_SOFT if selected else SECONDARY,
                foreground=ACCENT if selected else MUTED,
                active_fill=ACCENT_SOFT_ACTIVE if selected else SECONDARY_ACTIVE,
            )

    def _confirm_custom_sponsor_amount(self) -> None:
        self._cancel_custom_sponsor_job()
        try:
            amount = normalize_amount(self._sponsor_custom_amount_var.get().strip())
        except SponsorError as exc:
            self._sponsor_status_var.set(str(exc))
            self._sponsor_custom_entry.focus_set()
            return
        normalized = f"{amount:.2f}"
        self._sponsor_amount_choice = "other"
        self._sponsor_amount_var.set(normalized)
        self._refresh_sponsor_amount_buttons()
        self._start_sponsor_order()

    def _schedule_custom_sponsor_amount(self, *_args: object) -> None:
        self._cancel_custom_sponsor_job()
        if getattr(self, "_sponsor_amount_choice", "") != "other":
            return
        value = self._sponsor_custom_amount_var.get().strip()
        if not value:
            self._sponsor_status_var.set("请输入 1–9999 元，最多两位小数")
            return
        self._sponsor_status_var.set("输入完成后将自动生成二维码")
        self._sponsor_custom_job = self.after(
            500,
            self._confirm_custom_sponsor_amount,
        )

    def _submit_custom_sponsor_amount(self, _event: tk.Event | None = None) -> str:
        self._confirm_custom_sponsor_amount()
        return "break"

    def _cancel_custom_sponsor_job(self) -> None:
        job = getattr(self, "_sponsor_custom_job", None)
        if job is None:
            return
        try:
            self.after_cancel(job)
        except tk.TclError:
            pass
        self._sponsor_custom_job = None

    def _show_sponsor_retry(self, text: str = "重新获取二维码") -> None:
        self._sponsor_retry_button.set_appearance(
            text=text,
            fill=SECONDARY,
            foreground=TEXT,
            active_fill=SECONDARY_ACTIVE,
        )
        if not self._sponsor_retry_button.winfo_manager():
            self._sponsor_retry_button.pack(fill="x", pady=(12, 0))

    def _hide_sponsor_retry(self) -> None:
        if self._sponsor_retry_button.winfo_manager():
            self._sponsor_retry_button.pack_forget()

    def _start_sponsor_order(self, *, automatic_retry: bool = False) -> None:
        if not self._sponsor_dialog_exists():
            return
        self._cancel_sponsor_poll()
        if not automatic_retry:
            self._sponsor_auto_refresh_attempts = 0
        self._sponsor_loading = True
        self._sponsor_generation += 1
        generation = self._sponsor_generation
        amount = self._sponsor_amount_var.get()
        self._sponsor_order = None
        self._sponsor_success_shown = False
        if not getattr(self, "_sponsor_group_revealed", False):
            self._sponsor_success_frame.pack_forget()
        self._hide_sponsor_retry()
        amount_label = amount.removesuffix(".00")
        cached = self._cached_sponsor_order(amount)
        if cached is not None:
            client, order, qr_data = cached
            self._finish_sponsor_order(
                generation,
                amount,
                client,
                order,
                qr_data,
                cache_result=False,
            )
            return

        warm_ready = self._sponsor_warm_ready.is_set()
        # 缓存未命中就启动单飞预热；进行中标记会阻止重复线程。
        # 这样软件长时间运行后旧二维码过期，也会自动补齐金额池。
        self._warm_sponsor_service()
        self._sponsor_status_var.set(
            f"正在创建 ¥{amount_label} 支付订单…"
            if warm_ready
            else "首次打开正在连接支付通道…"
        )
        self._sponsor_qr_label.configure(
            image="",
            text=f"正在生成 ¥{amount_label} 二维码…",
            fg=ACCENT,
            width=28,
            height=12,
        )

        def create_order() -> None:
            try:
                client, order, qr_data = self._get_or_create_sponsor_order(amount)
            except SponsorError as exc:
                message = str(exc)
                self._queue_ui(lambda: self._finish_sponsor_error(generation, message))
                return
            except Exception:
                self._queue_ui(
                    lambda: self._finish_sponsor_error(
                        generation,
                        "二维码生成失败，请稍后重试",
                    ),
                )
                return
            self._queue_ui(
                lambda: self._finish_sponsor_order(
                    generation,
                    amount,
                    client,
                    order,
                    qr_data,
                    cache_result=False,
                ),
            )

        threading.Thread(target=create_order, name="SponsorOrder", daemon=True).start()

    def _finish_sponsor_order(
        self,
        generation: int,
        amount: str,
        client: SponsorClient,
        order: SponsorOrder,
        qr_data: bytes,
        *,
        cache_result: bool = True,
    ) -> None:
        if generation != self._sponsor_generation or not self._sponsor_dialog_exists():
            return
        try:
            if Image is None or ImageTk is None:
                raise RuntimeError("缺少图片组件")
            image = Image.open(BytesIO(qr_data)).convert("RGB")
            image.thumbnail((220, 220), Image.Resampling.LANCZOS)
            canvas = Image.new("RGB", (232, 232), "#ffffff")
            canvas.paste(image, ((232 - image.width) // 2, (232 - image.height) // 2))
            self._sponsor_qr_image = ImageTk.PhotoImage(canvas, master=self)
            self._sponsor_qr_label.configure(image=self._sponsor_qr_image, text="", width=232, height=232)
        except Exception:
            self._finish_sponsor_error(generation, "二维码图片无法显示，请重新生成")
            return
        self._sponsor_client = client
        self._sponsor_order = order
        if cache_result:
            self._cache_sponsor_order(amount, client, order, qr_data)
        self._sponsor_loading = False
        suffix = f" · 有效至 {order.expires_at}" if order.expires_at else ""
        self._sponsor_status_var.set(f"请使用微信扫码支付，支付成功后自动显示群号{suffix}")
        self._schedule_sponsor_poll(3000)

    def _finish_sponsor_error(self, generation: int, message: str) -> None:
        if generation != self._sponsor_generation or not self._sponsor_dialog_exists():
            return
        self._sponsor_loading = False
        # A failed provider reservation is tied to the current checkout intent.
        # Rotate it before the user clicks retry so a transient failure can
        # never make this amount permanently unrecoverable.
        self._rotate_sponsor_checkout_intent()
        self._sponsor_status_var.set(message)
        self._sponsor_qr_label.configure(image="", text="暂时无法生成二维码", fg=DANGER, width=28, height=12)
        self._show_sponsor_retry("重试获取二维码")

    def _schedule_sponsor_poll(self, delay_ms: int = 10000) -> None:
        self._cancel_sponsor_poll()
        if self._sponsor_dialog_exists():
            self._sponsor_poll_job = self.after(delay_ms, self._poll_sponsor_order)

    def _poll_sponsor_order(self) -> None:
        self._sponsor_poll_job = None
        client = self._sponsor_client
        order = self._sponsor_order
        if client is None or order is None or not self._sponsor_dialog_exists():
            return
        generation = self._sponsor_generation

        def query_order() -> None:
            status_client: SponsorClient | None = None
            try:
                # 状态查询也不占用生成二维码时的 Session。
                status_client = client.new_session_client()
                status = status_client.query_order(order.order_id)
            except SponsorError:
                self._queue_ui(lambda: self._schedule_sponsor_poll(10000))
                return
            except Exception:
                self._queue_ui(lambda: self._schedule_sponsor_poll(10000))
                return
            finally:
                if status_client is not None:
                    status_client.close()
            self._queue_ui(lambda: self._apply_sponsor_status(generation, status))

        threading.Thread(target=query_order, name="SponsorStatus", daemon=True).start()

    def _apply_sponsor_status(self, generation: int, status: SponsorOrderStatus) -> None:
        if generation != self._sponsor_generation or not self._sponsor_dialog_exists():
            return
        if status.paid:
            self._cancel_sponsor_poll()
            self._forget_current_sponsor_order()
            self._rotate_sponsor_checkout_intent()
            self._sponsor_status_var.set("付款成功，感谢支持")
            self._sponsor_qr_label.configure(image="", text="✓\n支付成功", fg=SUCCESS, width=28, height=12)
            self._sponsor_group_revealed = True
            self._sponsor_group_prompt.pack_forget()
            self._sponsor_success_frame.pack(fill="x", pady=(12, 0))
            self._hide_sponsor_retry()
            self._sponsor_success_shown = True
            return
        if status.state == "expired":
            self._forget_current_sponsor_order()
            self._rotate_sponsor_checkout_intent()
            if self._sponsor_auto_refresh_attempts < 1:
                self._sponsor_auto_refresh_attempts += 1
                self._sponsor_status_var.set("二维码已过期，正在自动刷新…")
                self._start_sponsor_order(automatic_retry=True)
            else:
                self._sponsor_status_var.set("二维码已过期，请重新生成")
                self._show_sponsor_retry()
            return
        if status.state == "closed":
            self._forget_current_sponsor_order()
            self._rotate_sponsor_checkout_intent()
            if self._sponsor_auto_refresh_attempts < 1:
                self._sponsor_auto_refresh_attempts += 1
                self._sponsor_status_var.set("订单已关闭，正在自动刷新…")
                self._start_sponsor_order(automatic_retry=True)
            else:
                self._sponsor_status_var.set("订单已关闭，请重新生成")
                self._show_sponsor_retry()
            return
        self._sponsor_status_var.set(status.message or "等待付款确认…")
        self._schedule_sponsor_poll(10000)

    def _reveal_sponsor_group(self) -> None:
        """信任用户自报赞助，直接展示交流群，不校验支付订单。"""

        if not self._sponsor_dialog_exists():
            return
        self._sponsor_group_revealed = True
        self._sponsor_group_prompt.pack_forget()
        if not self._sponsor_success_frame.winfo_manager():
            self._sponsor_success_frame.pack(fill="x", pady=(12, 0))
        self._sponsor_status_var.set("群号已显示，可直接复制加入")

    def _copy_sponsor_group(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(SPONSOR_QQ_GROUP)
        if self._sponsor_dialog_exists():
            self._sponsor_status_var.set("群号已复制")

    def _cancel_sponsor_poll(self) -> None:
        if self._sponsor_poll_job is None:
            return
        try:
            self.after_cancel(self._sponsor_poll_job)
        except tk.TclError:
            pass
        self._sponsor_poll_job = None

    def _sponsor_dialog_exists(self) -> bool:
        try:
            return self._sponsor_window is not None and bool(self._sponsor_window.winfo_exists())
        except tk.TclError:
            return False

    def _close_sponsor_dialog(self) -> None:
        self._sponsor_generation += 1
        self._cancel_custom_sponsor_job()
        self._cancel_sponsor_poll()
        if self._sponsor_window is not None:
            try:
                self._sponsor_window.destroy()
            except tk.TclError:
                pass
        self._sponsor_window = None
        self._sponsor_order = None
        self._sponsor_client = None
        self._sponsor_loading = False
        self._sponsor_group_revealed = False
        self._rotate_sponsor_checkout_intent()

    def _focus_setup_area(self) -> None:
        if hasattr(self, "room_entry"):
            self.room_entry.focus_set()

    def _show_about_dialog(self) -> tk.Toplevel:
        return build_about_dialog(self)


    def _clear_cookie_text(self) -> None:
        self._reset_cookie_validation()
        self.cookie_text.delete("1.0", "end")
        self._refresh_cookie_placeholder()
        self._refresh_summary_bar()
        self.cookie_validation_var.set("Cookie 未填写")
        self._log("Cookie 内容已清空")

    def _validate_cookie_text(self) -> None:
        cookie = self.cookie_text.get("1.0", "end").strip()
        if self.__dict__.get("_cookie_validation_running", False):
            return
        if not cookie:
            self.cookie_validation_var.set("Cookie 未填写")
            self._show_notice("缺少 Cookie", "请先读取或粘贴 Cookie。")
            return
        required_fields = ("SESSDATA=", "bili_jct=", "DedeUserID=")
        missing = [field.rstrip("=") for field in required_fields if field not in cookie]
        if missing:
            self.cookie_validation_var.set("Cookie 缺少字段")
            self._show_notice("Cookie 不完整", "Cookie 缺少必要字段：\n" + "、".join(missing))
            return
        self._cookie_validation_generation = getattr(self, "_cookie_validation_generation", 0) + 1
        generation = self._cookie_validation_generation
        self._cookie_validation_cookie = cookie
        self._cookie_validation_running = True
        button = self.__dict__.get("cookie_validate_button")
        if button is not None:
            button.set_appearance(text="验证中…", fill=ACCENT_SOFT, foreground=ACCENT)
        self.cookie_validation_var.set("B站验证中…")
        self._log("正在向 B 站验证 Cookie 登录状态")
        threading.Thread(
            target=self._validate_cookie_worker,
            args=(cookie, generation),
            name="BilibiliCookieValidation",
            daemon=True,
        ).start()

    def _reset_cookie_validation(self) -> None:
        self._cookie_validation_generation = self.__dict__.get("_cookie_validation_generation", 0) + 1
        self._cookie_validation_running = False
        button = self.__dict__.get("cookie_validate_button")
        if button is not None:
            button.set_appearance(text="B站验证", fill=SECONDARY, foreground=MUTED, active_fill=SECONDARY_ACTIVE)

    def _validate_cookie_worker(self, cookie: str, generation: int) -> None:
        client: BilibiliClient | None = None
        try:
            client = BilibiliClient(cookie)
            login = client.check_login()
            payload = {
                "generation": generation,
                "logged_in": bool(login.logged_in),
                "uname": login.uname,
                "mid": login.mid,
                "message": login.message,
            }
        except Exception as exc:
            payload = {
                "generation": generation,
                "logged_in": False,
                "uname": "",
                "mid": 0,
                "message": f"B 站登录状态检查失败：{exc}",
            }
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        self.log_queue.put("__COOKIE_VERIFY__:" + json.dumps(payload, ensure_ascii=False))

    def _apply_cookie_validation_result(self, payload: dict[str, object]) -> None:
        try:
            generation = int(payload.get("generation", -1))
        except (TypeError, ValueError):
            return
        if generation != getattr(self, "_cookie_validation_generation", 0):
            return
        self._reset_cookie_validation()
        current_cookie = self.cookie_text.get("1.0", "end").strip()
        if current_cookie != getattr(self, "_cookie_validation_cookie", ""):
            self.cookie_validation_var.set("Cookie 已修改")
            return

        if bool(payload.get("logged_in")):
            uname = str(payload.get("uname") or "未知账号")
            try:
                mid = int(payload.get("mid") or 0)
            except (TypeError, ValueError):
                mid = 0
            account = f"{uname}（{mid}）" if mid else uname
            self.cookie_validation_var.set("B站已登录")
            self._log(f"B 站验证通过：{account}")
            return

        message = str(payload.get("message") or "Cookie 未登录或已过期")
        self.cookie_validation_var.set("B站未登录")
        self._log(f"B 站验证失败：{message}")
        self._show_notice("B 站验证失败", message, kind="error")

    def _clear_log(self) -> None:
        view = self.log_view_var.get() if hasattr(self, "log_view_var") else "all"
        if view == "all":
            self.log_entries = []
            clear_kind = "task"
        else:
            self.log_entries = [(kind, entry) for kind, entry in getattr(self, "log_entries", []) if kind != view]
            clear_kind = view
        if not hasattr(self, "log_entries"):
            self.log_entries = []
        self.log_entries.append((clear_kind, self._format_log_entry("日志已清空")))
        self._render_log_text()

    def _copy_log(self) -> None:
        content = self._current_log_content().strip()
        self.clipboard_clear()
        self.clipboard_append(content)
        self._log("日志已复制到剪贴板")

    def _update_log_scrollbar(self, first: str, last: str) -> None:
        if not hasattr(self, "log_scrollbar"):
            return
        self.log_scrollbar.set(first, last)
        self.log_scrollbar.grid_remove()

    def _show_manual_task_help(self) -> tk.Toplevel:
        return build_text_dialog(
            self,
            title="手动填写方法",
            heading="房间号与任务 ID",
            body=(
                "一般不用手动填写，程序会自动获取。只有任务进度长时间无数据时再按下面处理。\n\n"
                "房间号怎么填\n"
                "1. 打开 B 站直播间链接。\n"
                "2. 复制 live.bilibili.com/ 后面的数字。\n"
                "3. 例如 https://live.bilibili.com/23612045?... 只填 23612045。\n\n"
                "任务 ID 怎么找\n"
                "1. 用浏览器登录 B 站，打开有掉宝任务的直播间或活动页。\n"
                "2. 按 F12 打开开发者工具，切到“网络 / Network”。\n"
                "3. 刷新页面，搜索 totalv2 或 task。\n"
                "4. 找到 x/task/totalv2 请求后，复制 task_ids= 后面的内容。\n"
                "5. 多个任务 ID 用英文逗号分隔，粘贴到本软件“任务 ID”输入框。\n\n"
                "如果找不到 totalv2，可以在页面源码或网络响应里搜索 taskId。"
            ),
            width=600,
            height=620,
        )

    def _show_onboarding_guide(self) -> tk.Toplevel:
        return build_onboarding_guide(self)

    def _account_names(self) -> list[str]:
        return [account.name for account in self.config_data.accounts if account.name]

    def _accounts_with_current_cookie(self) -> list[AccountProfile]:
        account_name = self.account_name_var.get().strip() or "默认账号"
        cookie = self.cookie_text.get("1.0", "end").strip()
        original_name = self.__dict__.get("editing_account_name")
        accounts: list[AccountProfile] = []
        replaced = False
        for account in self.config_data.accounts:
            if original_name and account.name == original_name:
                # 清空编辑框只表示尚未完成编辑，不能把已保存账号静默删除。
                accounts.append(AccountProfile(name=account_name, cookie=cookie or account.cookie))
                replaced = True
            else:
                accounts.append(AccountProfile(name=account.name, cookie=account.cookie))
        if cookie and not replaced:
            accounts.insert(0, AccountProfile(name=account_name, cookie=cookie))
        return accounts

    def _build_account_checklist(self) -> None:
        frame = self._account_check_frame
        try:
            frame_bg = str(frame.cget("bg"))
        except tk.TclError:
            frame_bg = APP_BG
        previous_checks = {
            name: bool(var.get())
            for name, var in getattr(self, "account_checks", {}).items()
        }
        for child in frame.winfo_children():
            child.destroy()
        self.account_checks = {}
        active = set(self.config_data.active_accounts or [])
        account_names = self._account_names()
        editing_name = self.__dict__.get(
            "editing_account_name",
            getattr(self.config_data, "account_name", None),
        )
        if not account_names:
            tk.Label(frame, text="暂无已保存账号，填写 Cookie 后点击“添加账号”", bg=frame_bg,
                     fg=MUTED, font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x", pady=5)
            return
        for name in account_names:
            checked = previous_checks.get(name)
            if checked is None:
                checked = name in active or (len(account_names) == 1)
            var = tk.BooleanVar(value=checked)
            self.account_checks[name] = var
            is_current = name == editing_name
            row_fill = ACCENT_SOFT if is_current else FIELD_BG
            row_panel = RoundedPanel(
                frame,
                fill=row_fill,
                background=frame_bg,
                radius=8,
                padding=(9, 4),
                min_height=32,
                outline=ACCENT_BORDER if is_current else BORDER,
                shadow=False,
                auto_height=False,
            )
            row_panel.account_name = name  # type: ignore[attr-defined]
            row_panel.is_current_account = is_current  # type: ignore[attr-defined]
            row_panel.pack(fill="x", anchor="w", pady=(0, 3))
            row = row_panel.inner
            row.columnconfigure(1, weight=1)
            AccountCheck(
                row,
                var,
                lambda n=name: self._on_account_check_toggled(n),
                background=row_fill,
            ).grid(row=0, column=0, sticky="w", padx=(0, 9))
            name_label = tk.Label(
                row,
                text=name,
                bg=row_fill,
                fg=ACCENT if is_current else TEXT,
                font=("Microsoft YaHei UI", 9, "bold" if is_current else "normal"),
                anchor="w",
                cursor="hand2",
            )
            name_label.grid(row=0, column=1, sticky="ew")
            is_saved = any(account.name == name for account in self.config_data.accounts)
            if is_saved:
                if is_current:
                    tk.Label(row, text="当前", bg=row_fill, fg=ACCENT,
                             font=("Microsoft YaHei UI", 8)).grid(row=0, column=2, padx=(6, 0))
                else:
                    LabelButton(row, "切换", lambda n=name: self._select_account_for_edit(n),
                                fill=row_fill, foreground=ACCENT, active_fill=ACCENT_SOFT_ACTIVE,
                                height=22, width=44, radius=7, font=("Microsoft YaHei UI", 8)
                                ).grid(row=0, column=2, padx=(6, 0))
            if is_saved and len(self.config_data.accounts) > 1:
                delete_button = LabelButton(
                    row,
                    "删除",
                    lambda n=name: self._delete_account(n),
                    fill=DANGER_BG if is_current else row_fill,
                    foreground=DANGER,
                    active_fill="#ffe4e6",
                    height=22,
                    width=42,
                    font=("Microsoft YaHei UI", 8),
                    radius=7,
                    outline="#fecdd3" if is_current else "",
                )
                delete_button.grid(row=0, column=3, sticky="e", padx=(8, 0))
            for selectable in (row_panel, row, name_label):
                selectable.bind("<Button-1>", lambda _event, n=name: self._select_account_for_edit(n))

    def _refresh_account_selector(self) -> None:
        if "_account_check_frame" in self.__dict__:
            self._build_account_checklist()

    def _saved_cookie_for(self, name: str) -> str:
        for account in self.config_data.accounts:
            if account.name == name:
                return account.cookie
        return ""

    def _next_account_name(self) -> str:
        existing = {name for name in self._account_names() if name}
        index = 2 if existing else 1
        while True:
            name = f"账号 {index}"
            if name not in existing:
                return name
            index += 1

    def _on_account_check_toggled(self, name: str) -> None:
        checked = bool(self.account_checks.get(name) and self.account_checks[name].get())
        config = self._current_config()
        save_config(config)
        self.config_data = config
        self._log(f"{name}：{'参与挂机' if checked else '不参与挂机'}")

    def _account_editor_is_dirty(self) -> bool:
        account_name_var = self.__dict__.get("account_name_var")
        cookie_text = self.__dict__.get("cookie_text")
        if account_name_var is None or cookie_text is None:
            return False
        current_name = self.__dict__.get("editing_account_name")
        name = account_name_var.get().strip()
        cookie = cookie_text.get("1.0", "end").strip()
        if current_name is None:
            draft_name = self.__dict__.get("_draft_account_name", name)
            return bool(cookie) or name != draft_name
        return name != current_name or cookie != self._saved_cookie_for(current_name)

    def _select_account_for_edit(self, name: str) -> None:
        if not any(account.name == name for account in self.config_data.accounts):
            return
        current = self.__dict__.get("editing_account_name")
        if name == current:
            return
        if self._account_editor_is_dirty():
            build_confirmation_dialog(
                self,
                title="未保存修改",
                heading="放弃当前修改？",
                body=f"切换到“{name}”会放弃账号名称或 Cookie 的未保存修改。",
                confirm_text="放弃并切换",
                on_confirm=lambda: self._load_account_editor(name),
            )
            return
        self._load_account_editor(name)

    def _load_account_editor(self, name: str) -> None:
        self._reset_cookie_validation()
        self.editing_account_name = name
        self._draft_account_name = ""
        self.selected_account_var.set(name)
        self.account_name_var.set(name)
        self.cookie_text.delete("1.0", "end")
        self.cookie_text.insert("1.0", self._saved_cookie_for(name))
        if hasattr(self, "cookie_validation_var"):
            self.cookie_validation_var.set("Cookie 已填写" if self._saved_cookie_for(name) else "Cookie 未填写")
        self._refresh_cookie_placeholder()
        self._refresh_summary_bar()
        self._refresh_account_selector()
        self._refresh_account_editor_actions()
        self._log(f"已切换账号：{name}")

    def _new_account(self) -> None:
        if self.__dict__.get("editing_account_name") is None:
            self.cookie_text.focus_set()
            return
        if self._account_editor_is_dirty():
            build_confirmation_dialog(
                self,
                title="未保存修改",
                heading="放弃当前修改？",
                body="添加新账号会放弃当前账号名称或 Cookie 的未保存修改。",
                confirm_text="放弃并添加",
                on_confirm=self._begin_new_account,
            )
            return
        self._begin_new_account()

    def _begin_new_account(self) -> None:
        self._reset_cookie_validation()
        name = self._next_account_name()
        self.editing_account_name = None
        self._draft_account_name = name
        self.selected_account_var.set("")
        self.account_name_var.set(name)
        self.cookie_text.delete("1.0", "end")
        if hasattr(self, "cookie_validation_var"):
            self.cookie_validation_var.set("Cookie 未填写")
        self._refresh_cookie_placeholder()
        self._refresh_summary_bar()
        self._refresh_account_selector()
        self._refresh_account_editor_actions()
        self.cookie_text.focus_set()
        self._log("正在添加新账号，请获取或粘贴 Cookie")

    def _cancel_account_edit(self) -> None:
        current = self.__dict__.get("editing_account_name")
        if current and any(account.name == current for account in self.config_data.accounts):
            self._load_account_editor(current)
            return
        names = self._account_names()
        if names:
            preferred = self.config_data.account_name if self.config_data.account_name in names else names[0]
            self._load_account_editor(preferred)
            return
        self.editing_account_name = None
        self._draft_account_name = "默认账号"
        self.selected_account_var.set("")
        self.account_name_var.set("默认账号")
        self.cookie_text.delete("1.0", "end")
        self.cookie_validation_var.set("Cookie 未填写")
        self._refresh_cookie_placeholder()
        self._refresh_summary_bar()
        self._refresh_account_selector()
        self._refresh_account_editor_actions()

    def _refresh_account_editor_actions(self) -> None:
        if not hasattr(self, "save_account_button"):
            return
        editing_existing = bool(
            self.__dict__.get("editing_account_name")
            and any(
                account.name == self.__dict__.get("editing_account_name")
                for account in self.config_data.accounts
            )
        )
        self.save_account_button.set_appearance(
            text="保存修改" if editing_existing else "添加账号",
            fill=ACCENT,
            foreground="#ffffff",
            active_fill=ACCENT_ACTIVE,
        )
        hint = self.__dict__.get("account_editor_status_var")
        if hint is not None:
            hint.set("正在编辑已保存账号" if editing_existing else "新增账号 · 保存后可切换")
        cancel = self.__dict__.get("cancel_account_button")
        if cancel is not None:
            cancel.set_appearance(text="取消修改" if editing_existing else "取消新增",
                                  fill=SECONDARY, foreground=TEXT, active_fill=SECONDARY_ACTIVE)

    def _save_account(self) -> None:
        name = self.account_name_var.get().strip()
        cookie = self.cookie_text.get("1.0", "end").strip()
        if not name:
            self._log("账号名称不能为空")
            self.account_name_var.set(self.__dict__.get("editing_account_name") or self._next_account_name())
            return
        if not cookie:
            self.cookie_validation_var.set("Cookie 未填写")
            self._log("保存失败：Cookie 为空；如需移除账号请点击该账号右侧的“删除”")
            self.cookie_text.focus_set()
            return
        original_name = self.__dict__.get("editing_account_name")
        if any(account.name == name and account.name != original_name for account in self.config_data.accounts):
            self._log(f"保存失败：账号名称“{name}”已存在")
            return
        accounts: list[AccountProfile] = []
        replaced = False
        for account in self.config_data.accounts:
            if original_name and account.name == original_name:
                accounts.append(AccountProfile(name=name, cookie=cookie))
                replaced = True
            else:
                accounts.append(AccountProfile(name=account.name, cookie=account.cookie))
        if not replaced:
            accounts.append(AccountProfile(name=name, cookie=cookie))

        active_accounts = [account_name for account_name, var in self.account_checks.items() if var.get()]
        if original_name and original_name in active_accounts:
            active_accounts = [name if item == original_name else item for item in active_accounts]
        elif not replaced:
            active_accounts.append(name)
        base = self._current_config()
        config = sanitize_config(AppConfig(
            cookie=cookie,
            account_name=name,
            accounts=accounts,
            room_id=base.room_id,
            check_interval=base.check_interval,
            auto_claim=base.auto_claim,
            task_ids=base.task_ids,
            watch_threads=base.watch_threads,
            notify_url=base.notify_url,
            active_accounts=active_accounts,
        ))
        save_config(config)
        self.config_data = config
        self.editing_account_name = name
        self._draft_account_name = ""
        self.selected_account_var.set(name)
        self.account_name_var.set(name)
        self._refresh_account_selector()
        self._refresh_account_editor_actions()
        self.cookie_validation_var.set("Cookie 已保存")
        self._log(f"账号已保存：{name}")

    def _delete_account(self, name: str | None = None) -> None:
        target_name = (name or self.account_name_var.get()).strip()
        if not any(account.name == target_name for account in self.config_data.accounts):
            self._log("没有可删除的账号")
            return
        build_confirmation_dialog(
            self,
            title="删除账号",
            heading=f"删除“{target_name}”？",
            body="仅从本机配置中移除该账号凭据，不影响 B 站账号本身。",
            confirm_text="确认删除",
            on_confirm=lambda: self._perform_delete_account(target_name),
        )

    def _perform_delete_account(self, name: str) -> None:
        accounts = [account for account in self.config_data.accounts if account.name != name]
        if len(accounts) == len(self.config_data.accounts):
            self._log("没有可删除的账号")
            return
        current_name = self.__dict__.get("editing_account_name")
        deleting_current = current_name == name
        if current_name == name:
            original_names = [account.name for account in self.config_data.accounts]
            deleted_index = original_names.index(name)
            next_account = accounts[min(deleted_index, len(accounts) - 1)] if accounts else AccountProfile()
        else:
            preferred_name = current_name or self.config_data.account_name
            next_account = next(
                (account for account in accounts if account.name == preferred_name),
                accounts[0] if accounts else AccountProfile(),
            )
        surviving = {account.name for account in accounts}
        active_accounts = [n for n, var in self.account_checks.items() if var.get() and n in surviving]
        config = sanitize_config(AppConfig(
            cookie=next_account.cookie,
            account_name=next_account.name,
            accounts=accounts,
            room_id=self.room_var.get().strip(),
            check_interval=self._safe_int_var(self.interval_var, 10),
            auto_claim=bool(self.auto_claim_var.get()),
            task_ids=self.task_ids_text.get("1.0", "end").strip(),
            watch_threads=self._safe_int_var(self.watch_threads_var, 1),
            notify_url=self.notify_url_var.get().strip(),
            active_accounts=active_accounts,
        ))
        save_config(config)
        self.config_data = config
        if deleting_current:
            self.editing_account_name = config.account_name if accounts else None
            self._draft_account_name = "" if accounts else config.account_name
            self.selected_account_var.set(config.account_name if accounts else "")
            self.account_name_var.set(config.account_name)
            self.cookie_text.delete("1.0", "end")
            self.cookie_text.insert("1.0", config.cookie)
            self.cookie_validation_var.set("Cookie 已填写" if config.cookie else "Cookie 未填写")
            self._refresh_cookie_placeholder()
        elif current_name and any(account.name == current_name for account in accounts):
            # 删除其他账号时保留当前表单（包括尚未保存的修改）。
            self.editing_account_name = current_name
            self._draft_account_name = ""
            self.selected_account_var.set(current_name)
        else:
            # 新账号草稿与已保存账号相互独立，删除列表项不能清空草稿。
            self.editing_account_name = None
            self.selected_account_var.set("")
        self._refresh_account_selector()
        self._refresh_account_editor_actions()
        self._refresh_summary_bar()
        self._log(f"已删除账号：{name}")

    def _save(self) -> AppConfig:
        config = self._current_config()
        save_config(config)
        self.config_data = config
        self.room_var.set(config.room_id)
        self.selected_account_var.set(config.account_name)
        self.account_name_var.set(config.account_name)
        self.editing_account_name = config.account_name if any(
            account.name == config.account_name for account in config.accounts
        ) else None
        self._draft_account_name = "" if self.editing_account_name is not None else config.account_name
        self.notify_url_var.set(config.notify_url)
        if hasattr(self, "task_ids_text"):
            self.task_ids_text.delete("1.0", "end")
            self.task_ids_text.insert("1.0", config.task_ids)
        self._refresh_account_selector()
        self._refresh_account_editor_actions()
        self._refresh_summary_bar()
        self._log("配置已保存")
        return config

    def _save_runtime_settings_on_close(self) -> None:
        """关闭时保存非账号设置，但不暗中提交尚未保存的 Cookie 草稿。"""

        if self.preview_mode:
            return
        raw_room_id = self.room_var.get().strip()
        normalized_room_id = normalize_room_id(raw_room_id)
        if normalized_room_id:
            self.room_var.set(normalized_room_id)
        else:
            # 关闭窗口不适合再弹错误框；无效草稿不应覆盖上次的有效房号。
            self.room_var.set(self.config_data.room_id)
        config = self._current_config()
        save_config(config)
        self.config_data = config

    def _start(self) -> None:
        if self.__dict__.get("_stop_pending", False):
            self._log("上一轮任务正在停止，请稍候")
            return
        if self._account_editor_is_dirty():
            self._show_notice("账号修改未保存", "请先点击“保存修改”或“添加账号”，再开始挂宝。")
            return
        requested_watch_threads = self._safe_int_var(self.watch_threads_var, 1)
        config = self._current_config()
        room_variable = self.__dict__.get("room_var")
        raw_room_id = room_variable.get().strip() if room_variable is not None else config.room_id
        requested_room_id = normalize_room_id(raw_room_id)
        if not requested_room_id:
            self._show_notice("直播间号无效", "请填写正确的数字直播间号或 B 站直播间链接。")
            return
        if room_variable is not None:
            room_variable.set(requested_room_id)
            config = self._current_config()
        if not config.cookie:
            self._show_notice("缺少 Cookie", "请先粘贴 B 站 Cookie。")
            return
        if not config.room_id:
            self._show_notice("缺少直播间号", "请先填写直播间号或直播间链接。")
            return
        if self.account_checks and not any(var.get() for var in self.account_checks.values()):
            self._show_notice("没有勾选账号", "请至少勾选一个要挂的账号（不勾选则不会挂机）。")
            return

        config = self._save()
        if requested_watch_threads != config.watch_threads:
            self._log(f"观看线程数已调整为 {config.watch_threads}，当前版本最多 {MAX_WATCH_THREADS} 路")
        if self.watcher and self.watcher.running:
            self._log("当前已经在运行")
            return

        for duplicate, kept in find_duplicate_active_accounts(config):
            self._log(f"检测到同一 B 站账号：{duplicate} 已与 {kept} 合并，本次只启动一组")
        account_options = build_account_options(config)
        if not account_options:
            self._show_notice("没有可用账号", "请至少勾选一个已保存且含 Cookie 的账号。")
            return
        if self.watcher:
            # 停掉上一个协调器（例如此前只点过“领取”而临时建的那个），避免线程泄漏
            self._stop()
            self._log("上一轮任务正在清理，结束后可再次开始")
            return
        self._stop_pending = False
        self.watcher = MultiAccountWatcher(account_options, self._thread_log)
        self.watcher.start()
        self.started_at = datetime.now()
        self._activity_target_minutes = []
        self._progress_terminal = False
        try:
            snapshot, summary = self.watcher.get_watch_status_snapshot()
        except Exception:
            snapshot, summary = [], "后台计时状态：启动中"
        self.watch_status_card.update_snapshot(snapshot, summary)
        self._refresh_backend_summary(snapshot)
        self._set_status("运行中")
        self.elapsed_status_var.set("计时：运行中")
        self.reward_status_var.set("领奖：未到条件")
        self.reward_title_var.set("未到领取条件")
        self.reward_detail_var.set("任务完成后可在此处领取")
        start_message = (
            f"已启动 {len(account_options)} 个账号并行：房间 {config.room_id}，"
            f"每账号 {config.watch_threads} 路独立计时，自动领奖={'开启' if config.auto_claim else '关闭'}"
        )
        self._notify_from_message(start_message)
        self._log(start_message)
        self._progress_log(start_message)

    def _stop(self) -> None:
        if self.__dict__.get("_stop_pending", False):
            return
        watcher = self.watcher
        if watcher is not None:
            self._stop_pending = True
            def stop_worker() -> None:
                try:
                    while watcher.stop() is False:
                        if self.__dict__.get("_closing", False):
                            return
                        time.sleep(0.1)
                except Exception as exc:
                    message = str(exc)
                    self._queue_ui(lambda: self._finish_stop(watcher, message))
                else:
                    self._queue_ui(lambda: self._finish_stop(watcher))
            threading.Thread(target=stop_worker, name="WatchStop", daemon=True).start()
        self._set_status("未运行")
        self.started_at = None
        self._progress_terminal = True
        self._refresh_backend_summary()
        self.elapsed_status_var.set("计时：已停止")
        if hasattr(self, "progress_ring"):
            self.progress_ring.set_state(text="已停止", caption="可再次启动", value=0.08, color=FAINT)
            self.progress_title_var.set("已停止")
            self.progress_detail_var.set("再次点击开始挂宝后继续检查任务。")

        if watcher is not None:
            self._set_status("正在停止")

    def _finish_stop(self, watcher: object, error: str = "") -> None:
        self._stop_pending = False
        if self.watcher is watcher:
            if not error:
                self.watcher = None
            self._set_status("未运行")
        if error:
            self._log(f"停止任务失败：{error}")

    def _capture_cookie(self) -> None:
        if self.cookie_capture_thread and self.cookie_capture_thread.is_alive():
            self._log("自动获取 Cookie 正在运行中")
            return
        self._set_status("正在获取 Cookie")
        self._log("正在准备打开 Edge/Chrome 登录 B 站，请稍等")
        origin = {
            "account": self.editing_account_name,
            "draft_name": self.account_name_var.get(),
            "previous_cookie": self.cookie_text.get("1.0", "end").strip(),
            "saved_cookie": self._saved_cookie_for(self.editing_account_name),
        }
        self._cookie_capture_cancel.clear()
        self.cookie_capture_thread = threading.Thread(
            target=self._capture_cookie_worker, args=(origin,), name="CookieCapture", daemon=False,
        )
        self.cookie_capture_thread.start()

    def _open_cookie_login_page(self) -> None:
        try:
            browser_name = open_bilibili_login_page(self._log)
        except Exception as exc:
            self._show_notice("打开失败", f"无法打开 B 站登录页：{exc}", kind="error")
            self._log(f"打开 B 站登录页失败：{exc}")
            return
        self._log(f"已打开 {browser_name} 登录页。手动模式不会自动读取 Cookie；需要自动读取请点击“自动获取 Cookie”。")

    def _capture_cookie_worker(self, origin: dict) -> None:
        try:
            result = capture_bilibili_cookie(log=self._thread_log, cancel_event=self._cookie_capture_cancel)
        except CaptureCancelled:
            return
        except Exception as exc:
            self.log_queue.put(f"__ERROR__:自动获取 Cookie 失败：{exc}")
            self.log_queue.put("__STATUS__:未运行")
            return
        if self._cookie_capture_cancel.is_set():
            return
        self.log_queue.put("__COOKIE__:" + json.dumps({**origin, "cookie": result.cookie_header}))
        self.log_queue.put("__STATUS__:未运行")
        self._thread_log(f"{result.browser} Cookie 获取成功")

    def _apply_captured_cookie(self, payload: dict) -> None:
        target = payload.get("account")
        cookie = str(payload.get("cookie") or "")
        previous_cookie = payload.get("previous_cookie", "")
        editor_matches = (self.editing_account_name == target
                          and self.cookie_text.get("1.0", "end").strip() == previous_cookie
                          and self.account_name_var.get() == payload.get("draft_name", target))
        if not cookie:
            return
        if target is None:
            if not editor_matches:
                self._log("自动登录结果已忽略：新账号编辑内容已改变，请重新获取")
                return
            self.cookie_text.delete("1.0", "end")
            self.cookie_text.insert("1.0", cookie)
            self._refresh_cookie_placeholder()
            self._save_account()
            return
        accounts = self.config_data.accounts
        origin = next((account for account in accounts if account.name == target), None)
        if origin is None or origin.cookie != payload.get("saved_cookie", previous_cookie):
            self._log("自动登录结果已忽略：原账号已删除或修改，请重新获取")
            return
        if editor_matches:
            self.cookie_text.delete("1.0", "end")
            self.cookie_text.insert("1.0", cookie)
            self._refresh_cookie_placeholder()
            self._save_account()
            return
        config = replace(self.config_data,
                         accounts=[replace(account, cookie=cookie) if account is origin else account for account in accounts],
                         cookie=cookie if self.config_data.account_name == target else self.config_data.cookie)
        save_config(config)
        self.config_data = config
        self._refresh_account_selector()
        self._log(f"自动登录凭据已保存到原账号：{target}")

    def _claim(self) -> None:
        if self.__dict__.get("_stop_pending", False):
            self._log("上一轮任务正在停止，请稍后再领取")
            return
        # 还没开始挂宝时，也允许单独点击领取：临时构造一个协调器，对勾选账号各领一次
        # （不会启动心跳 worker，因为没调用 .start()）。
        if not self.watcher:
            if self._account_editor_is_dirty():
                self._show_notice("账号修改未保存", "请先保存账号修改，再领取奖励。")
                return
            room_variable = self.__dict__.get("room_var")
            raw_room_id = room_variable.get().strip() if room_variable is not None else ""
            requested_room_id = normalize_room_id(raw_room_id)
            if not requested_room_id:
                self._show_notice("直播间号无效", "请填写正确的数字直播间号或 B 站直播间链接。")
                return
            if room_variable is not None:
                room_variable.set(requested_room_id)
            config = self._current_config()
            if not config.cookie:
                self._show_notice("缺少 Cookie", "请先粘贴 B 站 Cookie 才能领取奖励。")
                return
            if not config.room_id:
                self._show_notice("缺少直播间号", "请先填写直播间号才能领取奖励。")
                return
            if self.account_checks and not any(var.get() for var in self.account_checks.values()):
                self._show_notice("没有勾选账号", "请至少勾选一个要领奖的账号。")
                return
            config = self._save()
            for duplicate, kept in find_duplicate_active_accounts(config):
                self._log(f"检测到同一 B 站账号：{duplicate} 已与 {kept} 合并，本次只处理一次")
            account_options = build_account_options(config)
            if not account_options:
                self._show_notice("没有可用账号", "请至少勾选一个已保存且含 Cookie 的账号。")
                return
            self.watcher = MultiAccountWatcher(account_options, self._thread_log)
            self._log("尚未挂宝，临时对勾选账号各领取一次已完成奖励")
        self.reward_status_var.set("领奖：领取中")
        self.reward_title_var.set("领取中")
        self.reward_detail_var.set("正在刷新任务进度并提交领取请求")
        self._progress_log("开始领取奖励")
        self.watcher.claim_completed_tasks()

    def _thread_log(self, message: str) -> None:
        self.log_queue.put(message)

    def _parse_task_ids(self, value: str) -> list[str]:
        return parse_task_ids(value)

    def _select_log_view(self, view: str) -> None:
        if view not in {"task", "room", "all"}:
            view = "task"
        self.log_view_var.set(view)
        for key, button in getattr(self, "log_view_buttons", {}).items():
            selected = key == view
            button.outline = ""
            button.font = ("Microsoft YaHei UI", 8, "bold" if selected else "normal")
            button.set_appearance(
                text=button.text,
                fill="#ffffff" if selected else SOFT_SURFACE,
                foreground=PRIMARY if selected else MUTED,
                active_fill="#ffffff" if selected else SECONDARY_ACTIVE,
            )
        self._render_log_text()

    def _log_kind(self, message: str) -> str:
        _prefix, body = self._split_account_prefix(str(message))
        if body.startswith(("房间 ", "后台计时状态", "观看连接", "后台计时 ", "上报进入直播间")):
            return "room"
        if "直播中" in body and "人气" in body:
            return "room"
        return "task"

    def _visible_log_entries(self) -> list[str]:
        view = self.log_view_var.get() if hasattr(self, "log_view_var") else "all"
        entries = self.__dict__.get("log_entries", [])
        if view == "all":
            return [entry for _kind, entry in entries]
        return [entry for kind, entry in entries if kind == view]

    def _current_log_content(self) -> str:
        return "".join(self._visible_log_entries())

    def _render_log_text(self) -> None:
        if "log_text" not in self.__dict__:
            return
        content = self._current_log_content()
        previous = self.__dict__.get("_last_log_content")
        if content == previous:
            return
        has_content = bool(content.strip())
        for attr in ("log_empty_canvas", "log_empty_label", "log_empty_detail_label"):
            widget = self.__dict__.get(attr)
            if widget is None:
                continue
            if has_content:
                widget.place_forget()
            elif attr == "log_empty_canvas":
                widget.place(relx=0, rely=0, relwidth=1, relheight=1)
            elif attr == "log_empty_label":
                widget.place(x=24, y=24, anchor="nw")
            else:
                widget.place(x=24, y=52, anchor="nw")
        self.log_text.configure(state="normal")
        if previous is not None and content.startswith(previous):
            self.log_text.insert("end", content[len(previous):])
        else:
            self.log_text.delete("1.0", "end")
            self.log_text.insert("end", content)
        self._last_log_content = content
        if not hasattr(self, "auto_scroll_var") or bool(self.auto_scroll_var.get()):
            self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _log(self, message: str) -> None:
        entry = self._format_log_entry(message)
        if not hasattr(self, "log_entries"):
            self.log_entries = []
        kind = self._log_kind(message)
        self.log_entries.append((kind, entry))
        removed = self.log_entries[:-2000]
        self.log_entries = self.log_entries[-2000:]
        view_var = self.__dict__.get("log_view_var")
        view = view_var.get() if view_var is not None else "all"
        if view == "all" or view == kind or any(old_kind == view for old_kind, _entry in removed):
            if self.__dict__.get("_draining_logs", False):
                self._log_render_pending = True
            else:
                self._render_log_text()

    def _format_log_entry(self, message: str) -> str:
        timestamp = datetime.now().strftime("%H:%M:%S")
        lines = str(message).splitlines() or [""]
        first = f"[{timestamp}] {lines[0]}"
        if len(lines) == 1:
            return first + "\n"
        continuation = "\n".join(f"           {line}" for line in lines[1:])
        return f"{first}\n{continuation}\n\n"

    def _set_status(self, message: str) -> None:
        self.status_var.set(message)
        if hasattr(self, "status_hint_var"):
            if message == "运行中":
                self.status_hint_var.set("正在累计观看时长")
            elif "Cookie" in message or "凭据" in message:
                self.status_hint_var.set("正在读取本机凭据")
            else:
                self.status_hint_var.set("点击「开始挂宝」启动")
        if self.status_label is not None:
            style = "StatusRunning.TLabel" if message == "运行中" else "Status.TLabel"
            self.status_label.configure(style=style)
        if hasattr(self, "cmd_status_dot"):
            self.cmd_status_dot.delete("all")
            pad = 2
            size = 10
            self.cmd_status_dot.create_oval(pad, pad, size - pad, size - pad, fill=SUCCESS if message == "运行中" else FAINT, outline="")
        if hasattr(self, "start_button"):
            if message == "正在停止":
                self.start_button.set_appearance(text="正在停止…", fill=SECONDARY, foreground=MUTED)
            elif message == "运行中":
                self.start_button.set_appearance(text="停止挂宝", fill=DANGER_BG, foreground=DANGER, active_fill="#fee2e2")
            else:
                self.start_button.set_appearance(text="▶ 开始挂宝", fill=PRIMARY, foreground="#ffffff", active_fill=PRIMARY_ACTIVE)
        if hasattr(self, "status_pill"):
            self.status_pill.after_idle(self.status_pill._sync_size)

    def _notify_from_message(self, message: str) -> None:
        if not self._is_notification_message(message):
            return
        url = self.notify_url_var.get().strip() or self.config_data.notify_url
        if not url:
            return
        key = self._notification_key(url, message)
        now = datetime.now().timestamp()
        if now - self.notification_history.get(key, 0) < 300:
            return
        if now - self.notification_failure_history.get(key, 0) < 30:
            return
        if key in self.notification_pending:
            return
        self.notification_pending.add(key)
        level = "error" if "失败" in message or "异常" in message or "失效" in message else "info"
        threading.Thread(target=self._send_notification_worker, args=(url, key, message, level), daemon=True).start()

    def _send_notification_worker(self, url: str, key: str, message: str, level: str) -> None:
        try:
            send_notification(url, "守望先锋 B 站直播挂宝", message, level)
            self.notification_history[key] = datetime.now().timestamp()
        except Exception as exc:
            self.notification_failure_history[key] = datetime.now().timestamp()
            self.log_queue.put(f"通知发送失败：{exc}")
        finally:
            self.notification_pending.discard(key)

    @staticmethod
    def _split_account_prefix(message: str) -> tuple[str, str]:
        # 多账号会把子账号日志加上「[账号名] 」前缀。分流/通知判定要忽略它，
        # 但展示时保留前缀，让用户看清是哪个账号。
        match = re.match(r"^\[[^\]]+\]\s*", message)
        if match:
            return message[:match.end()].strip(), message[match.end():]
        return "", message

    def _is_notification_message(self, message: str) -> bool:
        _prefix, message = self._split_account_prefix(message)
        return message.startswith((
            "Cookie 获取成功",
            "已启动：",
            "已启动 ",
            "检测到 ",
            "开始领取奖励",
            "已领取：",
            "批量领取完成",
            "领取失败：",
            "守护循环异常",
            "登录状态失效",
            "守护已停止",
        )) or "Cookie 获取成功" in message

    def _notification_key(self, url: str, message: str) -> str:
        return f"{url.strip()}|{self._notification_account_name()}|{message.strip()}"

    def _notification_account_name(self) -> str:
        if hasattr(self, "account_name_var"):
            try:
                name = self.account_name_var.get().strip()
                if name:
                    return name
            except Exception:
                pass
        return getattr(self.config_data, "account_name", "默认账号") or "默认账号"

    def _progress_log(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.progress_events.append(f"[{timestamp}] {message}")
        self.progress_events = self.progress_events[-6:]
        self._sync_progress_visual(message)
        self._render_progress_text()

    def _handle_manual_refresh(self) -> None:
        if not self.watcher or not self.watcher.running:
            self._log("请先开始挂宝，再手动刷新进度")
            return
        self.watcher.refresh_progress_once()

    def _handle_rediscover_tasks(self) -> None:
        if not self.watcher or not self.watcher.running:
            self._log("请先开始挂宝，再重新识别任务")
            return
        self.watcher.rediscover_tasks_once()

    def _progress_snapshot_log(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.progress_snapshot = f"[{timestamp}]\n{message}"
        self._sync_progress_visual(message)
        self._render_progress_text()

    def _sync_progress_visual(self, message: str) -> None:
        if not hasattr(self, "progress_ring"):
            return
        text = message.strip()
        self._remember_activity_targets(text)
        self._progress_terminal = True
        claimable_match = re.search(r"(?:检测到\s*(\d+)\s*个奖励可以领取|已有\s*(\d+)\s*个任务完成)", text)
        if claimable_match and hasattr(self, "reward_title_var"):
            count = claimable_match.group(1) or claimable_match.group(2)
            self.reward_title_var.set(f"{count} 个")
            self.reward_status_var.set(f"领奖：{count} 个可领")
            self.progress_ring.set_state(text="可领", caption="等待领取", value=1.0, color=SUCCESS)
            self.progress_title_var.set(f"{count} 个奖励可领取")
            if "自动领取已关闭" in text:
                detail = "自动领取已关闭，请点击上方“领取奖励”"
            elif "等待所有观看任务完成" in text:
                detail = "自动领取已开启，将等待所有观看任务完成"
            elif "正在排队领取" in text:
                detail = "已进入自动领取队列，请等待领取结果"
            else:
                detail = "当前有奖励可领取"
            self.reward_detail_var.set(detail)
            self.progress_detail_var.set(detail)
            return
        if "B站实绩连续" in text and "重建观看会话" in text:
            self._progress_terminal = False
            self.progress_ring.set_state(text="重连", caption="实绩停滞", value=0.32, color="#f59e0b")
            self.progress_title_var.set("B站进度停滞")
            self.progress_detail_var.set("正在更换会话身份并重建全部观看连接。")
            if hasattr(self, "reward_title_var"):
                self.reward_title_var.set("等待实绩恢复")
                self.reward_detail_var.set("只以 B 站 totalv2 分钟数判断")
                self.reward_status_var.set("领奖：等待计时")
            return
        progress_matches = [
            (float(current), max(float(target), 0.01))
            for current, target in re.findall(
                r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*分钟",
                text,
            )
        ]
        if not progress_matches:
            compact_current_match = re.search(
                r"当前[：:]\s*(\d+(?:\.\d+)?)\s*分钟",
                text,
            )
            compact_pending_targets = [
                float(target)
                for target in re.findall(
                    r"(?:█|░)+\s*(\d+(?:\.\d+)?)\s*分钟\s+还差\s+\d+(?:\.\d+)?\s*分钟",
                    text,
                )
            ]
            if compact_current_match and compact_pending_targets:
                progress_matches.append((
                    float(compact_current_match.group(1)),
                    min(compact_pending_targets),
                ))
        if progress_matches:
            pending_matches = [item for item in progress_matches if item[0] < item[1]]
            if pending_matches:
                current, target = min(pending_matches, key=lambda item: item[1])
            else:
                current, target = max(progress_matches, key=lambda item: item[1])
            ratio = min(max(current / target, 0.0), 1.0)
            percent = int(round(ratio * 100))
            self.progress_ring.set_state(text=f"{percent}%", caption="当前进度", value=ratio, color=SUCCESS if ratio >= 1 else ACCENT)
            self.progress_title_var.set(f"{self._format_progress_number(current)} / {self._format_progress_number(target)} 分钟")
            self.progress_detail_var.set("任务进度已同步，完成后可领取奖励。")
            if ratio < 1 and hasattr(self, "reward_title_var"):
                self.reward_title_var.set("未到领取条件")
                self.reward_detail_var.set(f"还差 {self._format_progress_number(max(0.0, target - current))} 分钟")
                self.reward_status_var.set("领奖：未到条件")
            return
        remaining_match = re.search(r"还差\s*(\d+(?:\.\d+)?)\s*分钟", text)
        if remaining_match:
            self._progress_terminal = False
            remaining = float(remaining_match.group(1))
            self.progress_ring.set_state(text="计时中", caption="剩余时长", value=0.32, color=ACCENT)
            self.progress_title_var.set(f"还差 {self._format_progress_number(remaining)} 分钟")
            self.progress_detail_var.set("后台正在累计观看时长。")
            if hasattr(self, "reward_title_var"):
                self.reward_title_var.set("未到领取条件")
                self.reward_detail_var.set(f"还差 {self._format_progress_number(remaining)} 分钟")
                self.reward_status_var.set("领奖：未到条件")
            return
        if "本次领取处理完成" in text or "批量领取完成" in text:
            failed_match = re.search(r"失败\s*(\d+)\s*个", text)
            failed_count = int(failed_match.group(1)) if failed_match else 0
            self.progress_ring.set_state(text="完成", caption="领取结果", value=1.0, color=SUCCESS if failed_count == 0 else DANGER)
            self.progress_title_var.set("领取完成" if failed_count == 0 else "领取已结束")
            self.progress_detail_var.set(text)
            self.reward_title_var.set("领取完成" if failed_count == 0 else "部分失败")
            self.reward_detail_var.set(text)
            self.reward_status_var.set("领奖：已完成" if failed_count == 0 else "领奖：部分失败")
            return
        if "已领取" in text or "已跳过" in text or "领取成功" in text:
            self.progress_ring.set_state(text="完成", caption="奖励状态", value=1.0, color=SUCCESS)
            if "已跳过" in text:
                self.progress_title_var.set("已跳过")
                self.progress_detail_var.set("该奖励已经处理过，后续日志会继续记录。")
                self.reward_title_var.set("已跳过")
                self.reward_detail_var.set("该奖励此前已经领取或处理")
            else:
                self.progress_title_var.set("已领取")
                self.progress_detail_var.set("奖励领取完成，后续日志会继续记录。")
                self.reward_title_var.set("已领取")
                self.reward_detail_var.set("领取结果已写入运行日志")
            self.reward_status_var.set("领奖：已完成")
            return
        if "领取线程正在运行中" in text:
            self.progress_ring.set_state(text="领取", caption="运行中", value=0.82, color=ACCENT)
            self.progress_title_var.set("领取中")
            self.progress_detail_var.set("已有领取任务在执行，请等待日志结果。")
            self.reward_title_var.set("领取中")
            self.reward_detail_var.set("已有领取任务在执行")
            self.reward_status_var.set("领奖：领取中")
            return
        if "开始领取奖励" in text or "开始批量领取奖励" in text or "正在领取" in text or "领取前刷新任务进度" in text:
            self.progress_ring.set_state(text="领取", caption="提交中", value=0.86, color=ACCENT)
            self.progress_title_var.set("领取中")
            self.progress_detail_var.set("正在刷新任务进度并提交领取请求。")
            self.reward_title_var.set("领取中")
            self.reward_detail_var.set("正在刷新任务进度并提交领取请求")
            self.reward_status_var.set("领奖：领取中")
            return
        if "未检测到可领取任务" in text or "暂时无法领取" in text or "缺少主播 UID" in text:
            self.progress_ring.set_state(text="计时", caption="暂无可领", value=0.38, color=ACCENT)
            self.progress_title_var.set("暂无可领取")
            self.progress_detail_var.set("继续累计观看时长，或稍后手动刷新进度。")
            self.reward_title_var.set("未到领取条件")
            self.reward_detail_var.set("当前没有已完成奖励")
            self.reward_status_var.set("领奖：未到条件")
            return
        if "未登录" in text or "登录状态失效" in text or "Cookie 未登录" in text:
            self.progress_ring.set_state(text="失效", caption="重新获取", value=0.1, color=DANGER)
            self.progress_title_var.set("账号未登录")
            self.progress_detail_var.set("请重新自动获取 Cookie 后再开始挂宝。")
            self.reward_title_var.set("不可领取")
            self.reward_detail_var.set("账号未登录或 Cookie 已过期")
            self.reward_status_var.set("领奖：账号未登录")
            if hasattr(self, "cookie_validation_var"):
                self.cookie_validation_var.set("Cookie 未登录")
            return
        if "账号登录正常" in text:
            self.progress_ring.set_state(text="登录", caption="账号正常", value=0.18, color=ACCENT)
            self.progress_title_var.set("账号已登录")
            self.progress_detail_var.set("正在识别直播间和掉宝任务。")
            if hasattr(self, "cookie_validation_var"):
                self.cookie_validation_var.set("Cookie 已登录")
            return
        if "当前直播页没有本次活动任务" in text:
            self._activity_target_minutes = []
            self.progress_snapshot = ""
            self._progress_terminal = True
            self.progress_ring.set_state(text="无任务", caption="直播页", value=0.0, color=FAINT)
            self.progress_title_var.set("当前直播页暂无掉宝任务")
            self.progress_detail_var.set("没有可跟踪的任务；换到有掉宝活动的直播间后可重新识别。")
            if hasattr(self, "reward_title_var"):
                self.reward_title_var.set("无可领取任务")
                self.reward_detail_var.set("当前直播页没有可自动跟踪的掉宝任务")
                self.reward_status_var.set("领奖：无任务")
            return
        if "任务与领奖检查暂不可用" in text or "自动识别领奖暂不可用" in text:
            self._progress_terminal = False
            self.progress_ring.set_state(text="计时", caption="独立运行", value=0.36, color=ACCENT)
            self.progress_title_var.set("观看计时中")
            self.progress_detail_var.set("任务页接口异常，不影响观看会话继续运行。")
            self.reward_title_var.set("请手动领取")
            self.reward_detail_var.set("请打开 B 站活动页面查看并领取")
            self.reward_status_var.set("领奖：需手动")
            return
        if "任务与领奖检查已恢复" in text:
            self._progress_terminal = False
            self.progress_ring.set_state(text="计时", caption="已恢复", value=0.38, color=ACCENT)
            self.progress_title_var.set("任务检查已恢复")
            self.progress_detail_var.set("观看计时期间未中断，已继续同步 B 站进度。")
            return
        if (
            "暂时没有读到可跟踪的掉宝任务" in text
            or "没有读到活动任务列表" in text
            or "任务进度检查失败" in text
        ):
            self._progress_terminal = False
            self.progress_ring.set_state(text="等待", caption="任务列表", value=0.16, color=ACCENT)
            self.progress_title_var.set("等待任务进度")
            self.progress_detail_var.set("暂时没有读到任务列表，程序会自动重试。")
            if hasattr(self, "reward_title_var") and self.reward_title_var.get() in {"未开始", "待检查", "检查中", "等待同步", "--"}:
                self.reward_title_var.set("未到领取条件")
                self.reward_detail_var.set("还没拿到任务进度")
                self.reward_status_var.set("领奖：未到条件")
            return
        if "活动任务进度接口暂未返回可显示的奖励进度" in text:
            self._progress_terminal = False
            self.progress_ring.set_state(text="同步中", caption="进度接口", value=0.26, color=ACCENT)
            self.progress_title_var.set("等待 B 站同步当前分钟数")
            self.progress_detail_var.set("任务已识别，B 站暂未返回可显示分钟数。")
            if hasattr(self, "reward_title_var") and self.reward_title_var.get() in {"未开始", "待检查", "检查中", "待同步", "等待同步", "--", "未到领取条件"}:
                self.reward_title_var.set("未到领取条件")
                self.reward_detail_var.set("B 站还没返回可领取状态")
                self.reward_status_var.set("领奖：未到条件")
            return
        if "已找到本次活动任务" in text or "活动任务已识别" in text or "任务已识别" in text or "已自动找到任务列表" in text:
            self._progress_terminal = False
            self.progress_ring.set_state(text="已识别", caption="任务列表", value=0.2, color=ACCENT)
            self.progress_title_var.set("任务已识别")
            self.progress_detail_var.set("正在等待 B 站返回当前奖励进度。")
            if hasattr(self, "reward_title_var") and self.reward_title_var.get() in {"未开始", "待检查", "检查中", "待同步", "等待同步", "--", "未到领取条件"}:
                self.reward_title_var.set("未到领取条件")
                self.reward_detail_var.set("任务已识别，完成后会显示可领取")
                self.reward_status_var.set("领奖：未到条件")
            return
        if "后台计时" in text and ("暂时失败" in text or "稍后重试" in text):
            self._progress_terminal = False
            self.progress_ring.set_state(text="计时", caption="重试中", value=0.24, color=ACCENT)
            self.progress_title_var.set("后台重试中")
            self.progress_detail_var.set("单路计时暂时失败，后台会自动重试。")
            return
        if "领取失败" in text or "守护循环异常" in text:
            self.progress_ring.set_state(text="异常", caption="需要查看", value=0.18, color=DANGER)
            self.progress_title_var.set("需要处理")
            self.progress_detail_var.set("查看运行日志里的失败原因。")
            self.reward_title_var.set("领取失败")
            self.reward_detail_var.set("查看运行日志里的失败原因")
            self.reward_status_var.set("领奖：失败")
            return
        if "已启动" in text or "后台计时" in text or "计时" in text:
            self._progress_terminal = False
            self.progress_ring.set_state(text="计时", caption="后台运行", value=0.22, color=ACCENT)
            self.progress_title_var.set("运行中")
            self.progress_detail_var.set("正在等待 B 站返回任务进度。")
            if hasattr(self, "reward_title_var") and self.reward_title_var.get() in {"未开始", "待检查", "待同步", "等待同步", "--"}:
                self.reward_title_var.set("未到领取条件")
                self.reward_detail_var.set("任务完成后可在此处领取")
                self.reward_status_var.set("领奖：未到条件")
            return
        if "等待任务检查" in text or "未启动" in text:
            self.progress_ring.set_state(text="待启动", caption="", value=0.0, color=ACCENT)
            self.progress_title_var.set("未开始")
            self.progress_detail_var.set("等待开启挂宝")
            self.reward_title_var.set("未开始")
            self.reward_detail_var.set("等待任务检查")

    def _remember_activity_targets(self, message: str) -> None:
        minutes: list[float] = []
        for raw in re.findall(r"目标\s*(\d+(?:\.\d+)?)\s*分钟", message):
            minutes.append(float(raw))
        for _raw_current, raw_target in re.findall(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*分钟", message):
            minutes.append(float(raw_target))
        positive = [value for value in minutes if value > 0]
        if not positive:
            return
        merged = set(self._activity_target_minutes)
        merged.update(positive)
        self._activity_target_minutes = sorted(merged)

    def _format_progress_number(self, value: float) -> str:
        if abs(value - round(value)) < 0.01:
            return str(int(round(value)))
        return f"{value:.1f}".rstrip("0").rstrip(".")

    def _render_progress_text(self) -> None:
        parts = [*self.progress_events]
        if self.progress_snapshot:
            parts.append("")
            parts.append(self.progress_snapshot)
        current_content = self.progress_text.get("1.0", "end").strip() if hasattr(self, "progress_text") else ""
        next_content = "\n".join(parts).strip()
        if current_content == next_content:
            return
        self.progress_text.configure(state="normal")
        self.progress_text.delete("1.0", "end")
        self.progress_text.insert("1.0", next_content + "\n")
        self.progress_text.configure(state="disabled")

    def _is_progress_message(self, message: str) -> bool:
        _prefix, message = self._split_account_prefix(message)
        return message.startswith((
            "掉宝任务：",
            "账号登录正常",
            "房间 ",
            "已启动 ",
            "已启动：",
            "后台计时",
            "掉宝任务进度检查失败",
            "活动任务进度检查失败",
            "开始领取奖励",
            "开始批量领取奖励",
            "批量领取完成",
            "检测到任务已完成",
            "检测到 ",
            "任务进度",
            "正在领取：",
            "已领取：",
            "已跳过：",
            "领取失败：",
            "缺少主播 UID",
            "B 站提示操作太快",
            "已有 ",
            "已找到本次活动任务",
            "活动任务已更新",
            "没有读到活动任务列表",
            "当前直播页暂时",
            "当前直播页没有",
            "账号未登录",
            "Cookie 未登录",
            "手动任务",
            "已停止领取",
            "领取前刷新任务进度",
            "已刷新任务进度",
            "B站实绩连续",
            "观看计时已独立启动",
            "任务与领奖检查暂不可用",
            "任务与领奖检查已恢复",
            "自动识别领奖暂不可用",
        ))

    def _queue_ui(self, callback: Callable[[], None]) -> None:
        # Workers only touch Python objects, never Tk (including Tk.after).
        if not self.__dict__.get("_closing", False):
            self.__dict__.setdefault("_ui_callbacks", queue.Queue()).put(callback)

    def _drain_logs(self) -> None:
        callbacks = self.__dict__.get("_ui_callbacks")
        if callbacks is not None:
            for _ in range(10):
                try:
                    callback = callbacks.get_nowait()
                except queue.Empty:
                    break
                callback()
        started = time.perf_counter()
        self._draining_logs = True
        try:
            for _ in range(100):
                if time.perf_counter() - started >= 0.008:
                    break
                try:
                    message = self.log_queue.get_nowait()
                except queue.Empty:
                    break
                if message.startswith("__COOKIE_VERIFY__:"):
                    try:
                        payload = json.loads(message.removeprefix("__COOKIE_VERIFY__:"))
                    except (TypeError, ValueError, json.JSONDecodeError):
                        self.cookie_validation_var.set("B站验证失败")
                        self._log("B 站验证失败：返回结果无法解析")
                    else:
                        if isinstance(payload, dict):
                            self._apply_cookie_validation_result(payload)
                    continue
                if message.startswith("__COOKIE__:"):
                    try:
                        payload = json.loads(message.removeprefix("__COOKIE__:"))
                        if isinstance(payload, dict):
                            self._apply_captured_cookie(payload)
                    except (ValueError, OSError):
                        self._log("自动登录凭据保存失败，请重新获取")
                    continue
                if message.startswith("__STATUS__:"):
                    self._set_status(message.removeprefix("__STATUS__:"))
                    continue
                if message.startswith("__ERROR__:"):
                    detail = message.removeprefix("__ERROR__:")
                    self._notify_from_message(detail)
                    self._log(detail)
                    self._show_notice("Cookie 获取失败", detail, kind="error")
                    continue
                self._notify_from_message(message)
                account_prefix, body = self._split_account_prefix(message)
                if body.startswith("掉宝任务："):
                    snapshot = body.removeprefix("掉宝任务：").strip()
                    if account_prefix:
                        snapshot = f"{account_prefix}\n{snapshot}"
                    self._progress_snapshot_log(snapshot)
                    self._log(message)
                    continue
                if self._log_kind(message) == "room":
                    self._log(message)
                    continue
                if self._is_progress_message(message):
                    self._progress_log(message)
                    self._log(message)
                    continue
                self._log(message)
        finally:
            self._draining_logs = False
            if self.__dict__.pop("_log_render_pending", False):
                self._render_log_text()
        self.after(20 if not self.log_queue.empty() else 80, self._drain_logs)

    def _poll_watch_status(self) -> None:
        try:
            if self.watcher and self.watcher.running:
                snapshot, summary = self.watcher.get_watch_status_snapshot()
                self.watch_status_card.update_snapshot(snapshot, summary)
                self._refresh_backend_summary(snapshot)
                if bool(getattr(self.watcher, "task_monitor_degraded", False)):
                    estimate_getter = getattr(self.watcher, "get_local_watch_estimate_minutes", None)
                    local_minutes = 0.0
                    if callable(estimate_getter):
                        try:
                            local_minutes = max(0.0, float(estimate_getter()))
                        except (TypeError, ValueError):
                            local_minutes = 0.0
                    self._progress_terminal = False
                    self.progress_ring.set_state(text="计时", caption="独立运行", value=0.36, color=ACCENT)
                    self.progress_title_var.set(f"本地已运行 {self._format_progress_number(local_minutes)} 分钟")
                    self.progress_detail_var.set("任务页接口异常，观看会话仍在持续。")
                    self.reward_title_var.set("请手动领取")
                    self.reward_detail_var.set("请打开 B 站活动页面查看并领取")
                    self.reward_status_var.set("领奖：需手动")
            else:
                self.watch_status_card.update_snapshot([], "观看连接：未启动")
                self._refresh_backend_summary([])
                if self.watcher is not None and self.status_var.get() == "运行中":
                    self._set_status("未运行")
                    self.started_at = None
                    self.elapsed_status_var.set("计时：已停止")
        finally:
            self.after(1000, self._poll_watch_status)

    def destroy(self) -> None:
        self._closing = True
        self._cookie_capture_cancel.set()
        try:
            self._save_runtime_settings_on_close()
        except (OSError, tk.TclError, ValueError):
            # 退出流程不因磁盘或已销毁的 Tk 变量卡住。配置仍保留
            # save_config 的原子写入语义，不会留下半个 JSON。
            pass
        if self.watcher and not self.__dict__.get("_stop_pending", False):
            threading.Thread(target=self.watcher.stop, name="WatchShutdown", daemon=True).start()
        super().destroy()


def main() -> None:
    app = App()
    app.mainloop()
