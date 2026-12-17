"""
Snowfall (Windows 11) - a festive desktop snow overlay with a control hub
--------------------------------------------------------------------------
* Transparent, click-through, always-on-top overlay with falling snow
* Snow piles up on the taskbar and on the top edge of normal windows
* A small "Hub" window to change settings live (or switch the overlay off)
* Lives on the taskbar like a normal app: minimize it, close it to quit
* Ctrl+C in the terminal quits cleanly

Performance notes
* Flake physics is vectorized with numpy (one pass over all flakes).
* Flakes are drawn from pre-rendered sprites (no per-frame anti-aliasing).
* Each snow pile is rendered to a cached pixmap that is only rebuilt a few
  times per second, then blitted every frame.
* Window scanning caches static per-window info and uses cheap checks first.
* Frame rate is adjustable in the Hub.

Requirements:  Python 3.10+   and   pip install PySide6 numpy
Run:           python snowfall_win.py
"""
import ctypes
import math
import signal
import sys
import time
from ctypes import wintypes

import numpy as np
from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import (
    QBrush, QColor, QFont, QIcon, QLinearGradient, QPainter, QPainterPath,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QGroupBox, QHBoxLayout, QLabel, QPushButton,
    QSlider, QVBoxLayout, QWidget,
)

# --------------------------------------------------------------------------
# Fixed tunables
# --------------------------------------------------------------------------
POLL_MS = 150            # how often to re-scan windows
STEP = 2                 # width in px of one snow-pile column
SLOPE = 0.8              # max height difference between neighbouring columns
BASE_ACCUMULATION = 0.7
MIN_WIN_WIDTH = 150      # ignore tiny windows
PILE_REBUILD_S = 0.12    # min seconds between rebuilds of one pile's pixmap
DIAMS = (2, 3, 4, 5)     # flake diameters (px) available as sprites
ALPHAS = (150, 205, 255)  # flake opacities available as sprites


class Settings:
    """Live settings, edited from the Hub."""
    paused = False
    on_windows = True
    on_taskbar = True
    flakes = 250        # number of flakes
    fps = 24            # animation frames per second
    speed = 100         # fall speed, percent
    wind = 12           # wind strength, px/s
    accumulation = 100  # how fast piles grow, percent
    max_pile = 14       # max pile height, px


cfg = Settings()

# --------------------------------------------------------------------------
# Win32 helpers (ctypes only, no pywin32 needed)
# --------------------------------------------------------------------------
user32 = ctypes.windll.user32
dwmapi = ctypes.windll.dwmapi

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SWP_FLAGS = 0x0001 | 0x0002 | 0x0010  # NOSIZE | NOMOVE | NOACTIVATE

IGNORED_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetWindowPos.argtypes = [
    wintypes.HWND, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
dwmapi.DwmGetWindowAttribute.argtypes = [
    wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
]


def class_name(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def frame_rect(hwnd):
    """Visible window bounds (without the invisible resize borders)."""
    r = wintypes.RECT()
    ok = dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)
    )
    if ok != 0:
        user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def is_cloaked(hwnd):
    c = wintypes.DWORD(0)
    dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(c), ctypes.sizeof(c))
    return c.value != 0


# hwnd -> True if the window can never matter (tool window, desktop, ...).
# Class name and extended style rarely change, so we look them up only once.
_skip_cache = {}


def enum_app_windows(own_hwnds):
    """Real top-level app windows, ordered top of z-order -> bottom.
    Returns tuples (hwnd, l, t, r, b, is_maximized) in physical pixels.
    Cheapest checks run first; most of the ~hundreds of windows are rejected
    after one or two API calls."""
    out = []
    seen = set()

    def cb(hwnd, _lparam):
        seen.add(hwnd)
        if hwnd in own_hwnds or not user32.IsWindowVisible(hwnd):
            return True
        skip = _skip_cache.get(hwnd)
        if skip is None:
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
            skip = bool(
                (ex & WS_EX_TRANSPARENT)
                or ((ex & WS_EX_TOOLWINDOW) and not (ex & WS_EX_APPWINDOW))
                or class_name(hwnd) in IGNORED_CLASSES
            )
            _skip_cache[hwnd] = skip
        if skip or user32.IsIconic(hwnd):
            return True
        l, t, r, b = frame_rect(hwnd)
        if r <= l or b <= t:
            return True
        if is_cloaked(hwnd) or user32.GetWindowTextLengthW(hwnd) == 0:
            return True
        out.append((hwnd, l, t, r, b, bool(user32.IsZoomed(hwnd))))
        return True

    proc = WNDENUMPROC(cb)  # keep a reference while EnumWindows runs
    user32.EnumWindows(proc, 0)

    for stale in [k for k in _skip_cache if k not in seen]:  # handles can be reused
        del _skip_cache[stale]
    return out


def taskbar_rect():
    hwnd = user32.FindWindowW("Shell_TrayWnd", None)
    if not hwnd or not user32.IsWindowVisible(hwnd):
        return None
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


# --------------------------------------------------------------------------
# Snow pile on a horizontal surface
# --------------------------------------------------------------------------
class Surface:
    def __init__(self, key, l, t, r, segs):
        self.key = key
        self.l, self.t, self.r = l, t, r
        self.segs = segs
        self.h = [0.0] * self._cols()
        # cached rendering of the pile
        self.pix = None
        self.pix_key = None
        self.pix_ph = 0
        self.dirty = True
        self.built_at = 0.0

    def _cols(self):
        return max(1, int((self.r - self.l) // STEP) + 1)

    def update(self, l, t, r, segs):
        moved = abs(l - self.l) + abs(t - self.t) > 3
        self.l, self.t, self.r = l, t, r
        self.segs = segs
        n, old = self._cols(), len(self.h)
        if n > old:
            self.h.extend([0.0] * (n - old))
        elif n < old:
            del self.h[n:]
        if moved:  # dragging a window shakes some snow off
            self.h = [v * 0.85 for v in self.h]
            self.dirty = True

    def covers(self, x):
        for a, b in self.segs:
            if a <= x <= b:
                return True
        return False

    def _col(self, x):
        return min(len(self.h) - 1, max(0, int((x - self.l) // STEP)))

    def height_at(self, x):
        return self.h[self._col(x)]

    def _cap(self, i):
        # pile tapers off toward the edges so it looks rounded
        return min(float(cfg.max_pile), 1.0 + min(i, len(self.h) - 1 - i) * 0.6)

    def land(self, x, amount):
        h, n = self.h, len(self.h)
        i = self._col(x)
        h[i] = min(h[i] + amount, self._cap(i))
        lo, hi = max(0, i - 4), min(n - 1, i + 4)
        for _ in range(2):  # relax: let steep spots slump sideways
            for j in range(lo, hi):
                d = h[j] - h[j + 1]
                if abs(d) > SLOPE:
                    m = (abs(d) - SLOPE) * 0.5
                    if d > 0:
                        h[j] -= m
                        h[j + 1] += m
                    else:
                        h[j] += m
                        h[j + 1] -= m
        for j in range(lo, hi + 1):
            h[j] = min(h[j], self._cap(j))
        self.dirty = True

    def clamp(self):
        self.h = [min(v, self._cap(i)) for i, v in enumerate(self.h)]
        self.dirty = True

    def clear(self):
        self.h = [0.0] * len(self.h)
        self.dirty = True

    def ensure_pixmap(self, now, dpr):
        """(Re)render the pile into a cached pixmap, at most a few times/second."""
        ph = int(math.ceil(cfg.max_pile)) + 1
        n = len(self.h)
        stale = self.pix_key != (n, ph)
        if not (self.dirty or stale):
            return
        if not stale and now - self.built_at < PILE_REBUILD_S:
            return
        self.built_at = now
        self.dirty = False
        self.pix_key = (n, ph)
        self.pix_ph = ph
        if max(self.h) < 0.2:
            self.pix = None
            return

        width = (n - 1) * STEP + 1
        pm = QPixmap(int(math.ceil(width * dpr)), int(math.ceil(ph * dpr)))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            path = QPainterPath()
            path.moveTo(0, ph)
            for i, v in enumerate(self.h):
                path.lineTo(i * STEP, ph - v)
            path.lineTo((n - 1) * STEP, ph)
            path.closeSubpath()
            grad = QLinearGradient(0, ph - cfg.max_pile, 0, ph)
            grad.setColorAt(0.0, QColor(255, 255, 255, 245))
            grad.setColorAt(1.0, QColor(214, 228, 245, 245))
            p.fillPath(path, QBrush(grad))
        finally:
            p.end()
        self.pix = pm


def visible_segments(l, r, top, higher):
    """Parts of the horizontal span [l, r] at y=top not hidden by windows above."""
    segs = [(l, r)]
    reach = top - cfg.max_pile
    for (_h, hl, ht, hr, hb, _z) in higher:
        if ht <= top and hb > reach:
            nxt = []
            for a, b in segs:
                if hr <= a or hl >= b:
                    nxt.append((a, b))
                    continue
                if hl > a:
                    nxt.append((a, hl))
                if hr < b:
                    nxt.append((hr, b))
            segs = nxt
            if not segs:
                break
    return segs


# --------------------------------------------------------------------------
# Falling flakes (numpy, struct-of-arrays)
# --------------------------------------------------------------------------
_FIELDS = ("x", "y", "vy", "phase", "sway", "diam", "spr")
_DIAM_BY_SPRITE = np.array([d for d in DIAMS for _ in ALPHAS], dtype=np.float64)


class SnowEngine:
    x: np.ndarray
    y: np.ndarray
    vy: np.ndarray
    phase: np.ndarray
    sway: np.ndarray
    diam: np.ndarray
    spr: np.ndarray

    def __init__(self, w, h, count):
        self.w, self.h = float(w), float(h)
        self.t = 0.0
        self.rng = np.random.default_rng()
        for name, arr in zip(_FIELDS, self._new(0, True)):
            setattr(self, name, arr)
        self.set_count(count)

    def _new(self, n, anywhere):
        rng = self.rng
        size_i = rng.integers(0, len(DIAMS), n)
        alpha_i = rng.integers(0, len(ALPHAS), n)
        spr = size_i * len(ALPHAS) + alpha_i
        diam = _DIAM_BY_SPRITE[spr]
        x = rng.uniform(0, self.w, n)
        y = rng.uniform(0, self.h, n) if anywhere else rng.uniform(-30, 0, n)
        vy = 25 + diam * 16 + rng.uniform(-8, 8, n)
        phase = rng.uniform(0, math.tau, n)
        sway = rng.uniform(8, 25, n)
        return x, y, vy, phase, sway, diam, spr

    def set_count(self, n):
        cur = len(self.x)
        if n > cur:
            for name, arr in zip(_FIELDS, self._new(n - cur, True)):
                setattr(self, name, np.concatenate((getattr(self, name), arr)))
        elif n < cur:
            for name in _FIELDS:
                setattr(self, name, getattr(self, name)[:n])

    def step(self, dt, surfaces):
        if len(self.x) == 0:
            return
        self.t += dt
        wind = math.sin(self.t * 0.3) * cfg.wind
        speed = cfg.speed / 100.0
        accum = BASE_ACCUMULATION * cfg.accumulation / 100.0

        prev = self.y.copy()
        self.y += self.vy * (speed * dt)
        self.x += (wind + np.sin(self.t * 1.5 + self.phase) * self.sway) * dt
        np.mod(self.x, self.w, out=self.x)

        gone = self.y > self.h
        band = float(cfg.max_pile)
        for s in surfaces:
            if not s.segs:
                continue
            # coarse vectorized test, then exact test on the few candidates
            m = ((prev < s.t) & (self.y >= s.t - band)
                 & (self.x >= s.l) & (self.x <= s.r) & ~gone)
            for i in np.flatnonzero(m):
                x = float(self.x[i])
                if self.y[i] >= s.t - s.height_at(x) and s.covers(x):
                    s.land(x, float(self.diam[i]) * accum)
                    gone[i] = True

        k = int(np.count_nonzero(gone))
        if k:  # respawn above the screen
            self.x[gone] = self.rng.uniform(0, self.w, k)
            self.y[gone] = self.rng.uniform(-30, 0, k)


def build_sprites(dpr):
    """Pre-render every (diameter, opacity) flake once."""
    pixmaps, offsets = [], []
    for d in DIAMS:
        dim = d + 2
        for a in ALPHAS:
            pm = QPixmap(int(math.ceil(dim * dpr)), int(math.ceil(dim * dpr)))
            pm.setDevicePixelRatio(dpr)
            pm.fill(Qt.GlobalColor.transparent)
            p = QPainter(pm)
            try:
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(255, 255, 255, a))
                p.drawEllipse(QPointF(dim / 2, dim / 2), d / 2, d / 2)
            finally:
                p.end()
            pixmaps.append(pm)
            offsets.append(dim // 2)
    return pixmaps, np.array(offsets, dtype=np.int64)


# --------------------------------------------------------------------------
# Overlay window
# --------------------------------------------------------------------------
class Overlay(QWidget):
    def __init__(self, screen):
        super().__init__()
        self.geo = screen.geometry()
        self.dpr = screen.devicePixelRatio()
        self.W, self.H = self.geo.width(), self.geo.height()
        self.extra_hwnds = set()  # windows of our own app (e.g. the hub) to ignore
        self.step_ms = 0.0        # smoothed per-frame costs, shown in the hub
        self.paint_ms = 0.0

        W = Qt.WindowType
        self.setWindowFlags(
            W.FramelessWindowHint | W.WindowStaysOnTopHint | W.Tool
            | W.WindowTransparentForInput | W.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setGeometry(self.geo)

        self.sprites, self.sprite_off = build_sprites(self.dpr)
        self.engine = SnowEngine(self.W, self.H, cfg.flakes)
        self.surfaces = {}
        self.poll_count = 0
        self.last = time.perf_counter()

        self.show()
        self.own_hwnd = int(self.winId())

        self.frame_timer = QTimer(self)
        self.frame_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.frame_timer.timeout.connect(self.tick)
        self.set_fps(cfg.fps)

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self.poll)
        self.poll_timer.start(POLL_MS)
        self.poll()

    # ---- coordinate conversion: physical screen px -> overlay logical px ----
    def local(self, l, t, r, b):
        s = self.dpr
        return (l / s - self.geo.x(), t / s - self.geo.y(),
                r / s - self.geo.x(), b / s - self.geo.y())

    def foreground_is_fullscreen(self):
        hwnd = user32.GetForegroundWindow()
        if (not hwnd or hwnd == self.own_hwnd or hwnd in self.extra_hwnds
                or class_name(hwnd) in IGNORED_CLASSES):
            return False
        l, t, r, b = self.local(*frame_rect(hwnd))
        return l <= 1 and t <= 1 and r >= self.W - 1 and b >= self.H - 1

    # ---- public controls ----
    def set_paused(self, paused):
        cfg.paused = paused
        if paused:
            self.hide()
        else:
            self.last = time.perf_counter()
            self.show()

    def set_flakes(self, n):
        cfg.flakes = n
        self.engine.set_count(n)

    def set_fps(self, fps):
        cfg.fps = fps
        self.frame_timer.start(max(1, round(1000 / fps)))

    def clear_snow(self):
        for s in self.surfaces.values():
            s.clear()

    def clamp_piles(self):
        for s in self.surfaces.values():
            s.clamp()

    # ---- periodic window scan ----
    def _upsert(self, key, l, t, r, segs):
        s = self.surfaces.get(key)
        if s is None:
            self.surfaces[key] = Surface(key, l, t, r, segs)
        else:
            s.update(l, t, r, segs)

    def poll(self):
        if cfg.paused:
            return
        if self.foreground_is_fullscreen():
            if self.isVisible():
                self.hide()
            return
        if not self.isVisible():
            self.last = time.perf_counter()
            self.show()

        self.poll_count += 1
        if self.poll_count % 10 == 0:  # keep above the taskbar / other topmost
            user32.SetWindowPos(self.own_hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0, SWP_FLAGS)

        seen = set()
        skip = {self.own_hwnd} | self.extra_hwnds
        wins = [(h, *self.local(l, t, r, b), z)
                for (h, l, t, r, b, z) in enum_app_windows(skip)]

        if cfg.on_windows:
            for idx, (hwnd, l, t, r, b, zoomed) in enumerate(wins):
                if zoomed or t < 3 or t > self.H - 20 or (r - l) < MIN_WIN_WIDTH:
                    continue
                segs = visible_segments(l, r, t, wins[:idx])
                self._upsert(hwnd, l, t, r, segs)
                seen.add(hwnd)

        if cfg.on_taskbar:
            tb = taskbar_rect()
            if tb:
                l, t, r, b = self.local(*tb)
                l, r = max(0, l), min(self.W, r)
                if self.H * 0.5 < t < self.H - 2:  # bottom taskbar, not auto-hidden
                    self._upsert("taskbar", l, t, r, [(l, r)])
                    seen.add("taskbar")

        for key in list(self.surfaces):
            if key not in seen:
                del self.surfaces[key]

    # ---- animation + painting ----
    def tick(self):
        now = time.perf_counter()
        dt = min(now - self.last, 0.1)
        self.last = now
        if cfg.paused or not self.isVisible():
            return
        self.engine.step(dt, list(self.surfaces.values()))
        self.step_ms = self.step_ms * 0.9 + (time.perf_counter() - now) * 1000 * 0.1
        self.update()

    def paintEvent(self, _event):
        t0 = time.perf_counter()
        p = QPainter(self)
        try:  # always end the painter, even if something raises
            # snow piles: blit cached pixmaps
            for s in self.surfaces.values():
                s.ensure_pixmap(t0, self.dpr)
                if s.pix is None or not s.segs:
                    continue
                ix, iy = int(round(s.l)), int(round(s.t)) - s.pix_ph
                full = (len(s.segs) == 1 and s.segs[0][0] <= s.l + 0.5
                        and s.segs[0][1] >= s.r - 0.5)
                if full:
                    p.drawPixmap(ix, iy, s.pix)
                else:
                    for a, b in s.segs:
                        p.setClipRect(int(a), iy, int(b - a) + 1, s.pix_ph + 1)
                        p.drawPixmap(ix, iy, s.pix)
                    p.setClipping(False)

            # flakes: blit pre-rendered sprites
            eng = self.engine
            off = self.sprite_off[eng.spr]
            xs = (eng.x.astype(np.int64) - off).tolist()
            ys = (eng.y.astype(np.int64) - off).tolist()
            sprites = self.sprites
            for x, y, k in zip(xs, ys, eng.spr.tolist()):
                p.drawPixmap(x, y, sprites[k])
        finally:
            p.end()
        self.paint_ms = self.paint_ms * 0.9 + (time.perf_counter() - t0) * 1000 * 0.1


# --------------------------------------------------------------------------
# Control hub window
# --------------------------------------------------------------------------
def make_slider(label, lo, hi, value, fmt, on_change):
    row = QWidget()
    lay = QHBoxLayout(row)
    lay.setContentsMargins(0, 0, 0, 0)
    name = QLabel(label)
    name.setMinimumWidth(110)
    slider = QSlider(Qt.Orientation.Horizontal)
    slider.setRange(lo, hi)
    slider.setValue(value)
    val = QLabel(fmt(value))
    val.setMinimumWidth(60)

    def changed(v):
        val.setText(fmt(v))
        on_change(v)

    slider.valueChanged.connect(changed)
    lay.addWidget(name)
    lay.addWidget(slider, 1)
    lay.addWidget(val)
    return row, slider


class Hub(QWidget):
    def __init__(self, overlay):
        super().__init__()
        self.overlay = overlay
        self.setWindowTitle("Snowfall Hub")
        self.setMinimumWidth(420)

        root = QVBoxLayout(self)

        self.chk_enabled = QCheckBox("Snow overlay ON")
        self.chk_enabled.setChecked(not cfg.paused)
        self.chk_enabled.toggled.connect(lambda v: overlay.set_paused(not v))
        f = self.chk_enabled.font()
        f.setBold(True)
        self.chk_enabled.setFont(f)
        root.addWidget(self.chk_enabled)

        # --- intensity ---
        box = QGroupBox("Snowfall")
        bl = QVBoxLayout(box)
        presets = QHBoxLayout()
        row, self.sl_flakes = make_slider(
            "Amount", 20, 800, cfg.flakes, str, overlay.set_flakes)
        for name, n in (("Light", 120), ("Medium", 250), ("Blizzard", 500)):
            btn = QPushButton(name)
            btn.clicked.connect(lambda _=False, n=n: self.sl_flakes.setValue(n))
            presets.addWidget(btn)
        bl.addLayout(presets)
        bl.addWidget(row)
        row, _ = make_slider("Fall speed", 50, 200, cfg.speed, lambda v: f"{v}%",
                             lambda v: setattr(cfg, "speed", v))
        bl.addWidget(row)
        row, _ = make_slider("Wind", 0, 40, cfg.wind, lambda v: f"{v} px/s",
                             lambda v: setattr(cfg, "wind", v))
        bl.addWidget(row)
        root.addWidget(box)

        # --- piles ---
        box = QGroupBox("Snow piles")
        bl = QVBoxLayout(box)
        chk = QCheckBox("Snow on windows")
        chk.setChecked(cfg.on_windows)
        chk.toggled.connect(lambda v: setattr(cfg, "on_windows", v))
        bl.addWidget(chk)
        chk = QCheckBox("Snow on taskbar")
        chk.setChecked(cfg.on_taskbar)
        chk.toggled.connect(lambda v: setattr(cfg, "on_taskbar", v))
        bl.addWidget(chk)
        row, _ = make_slider("Build-up speed", 0, 300, cfg.accumulation,
                             lambda v: f"{v}%",
                             lambda v: setattr(cfg, "accumulation", v))
        bl.addWidget(row)

        def set_max(v):
            cfg.max_pile = v
            overlay.clamp_piles()

        row, _ = make_slider("Max pile height", 2, 30, cfg.max_pile,
                             lambda v: f"{v} px", set_max)
        bl.addWidget(row)
        root.addWidget(box)

        # --- performance ---
        box = QGroupBox("Performance")
        bl = QVBoxLayout(box)
        row, _ = make_slider("Frame rate", 10, 60, cfg.fps, lambda v: f"{v} fps",
                             overlay.set_fps)
        bl.addWidget(row)
        self.lbl_stats = QLabel("")
        bl.addWidget(self.lbl_stats)
        hint = QLabel("Lower frame rate and fewer flakes = less CPU use.")
        hint.setStyleSheet("color: gray;")
        bl.addWidget(hint)
        root.addWidget(box)

        # --- buttons ---
        buttons = QHBoxLayout()
        b_clear = QPushButton("Clear snow")
        b_clear.clicked.connect(overlay.clear_snow)
        b_min = QPushButton("Minimize")
        b_min.clicked.connect(self.showMinimized)
        b_quit = QPushButton("Quit")
        b_quit.clicked.connect(QApplication.quit)
        for b in (b_clear, b_min, b_quit):
            buttons.addWidget(b)
        root.addLayout(buttons)

        self.stat_timer = QTimer(self)
        self.stat_timer.timeout.connect(self._refresh_stats)
        self.stat_timer.start(1000)

    def _refresh_stats(self):
        if self.isMinimized() or not self.isVisible():
            return
        o = self.overlay
        self.lbl_stats.setText(
            f"Per frame: physics {o.step_ms:.2f} ms, paint {o.paint_ms:.2f} ms")

    def closeEvent(self, event):
        # Closing the hub quits the whole app (like any normal program).
        event.accept()
        QApplication.quit()


# --------------------------------------------------------------------------
# App icon + entry point
# --------------------------------------------------------------------------
def make_icon():
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(30, 80, 160))
        p.drawEllipse(2, 2, 60, 60)
        p.setPen(QColor("white"))
        p.setFont(QFont("Segoe UI Symbol", 30))
        p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "\u2744")
    finally:
        p.end()
    return QIcon(pm)


def main():
    # Give the app its own taskbar identity/icon instead of grouping under python.exe
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Snowfall.DesktopSnow.1")
    except Exception:
        pass

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)  # the invisible overlay must not count
    app.setStyle("Fusion")
    app.setWindowIcon(make_icon())

    # Ctrl+C / Ctrl+Break: quit cleanly. The no-op timer makes sure Python
    # gets regular chances to run the signal handler while Qt's loop runs.
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, lambda *_: app.quit())
    sig_timer = QTimer()
    sig_timer.timeout.connect(lambda: None)
    sig_timer.start(200)

    overlay = Overlay(app.primaryScreen())
    hub = Hub(overlay)
    hub.show()
    overlay.extra_hwnds.add(int(hub.winId()))

    app.aboutToQuit.connect(overlay.hide)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()