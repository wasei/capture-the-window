#!/usr/bin/env python3
"""Capture the Window — a Screenpresso-like screenshot tool for Linux (X11).

A single-file PyQt6 application, built for Linux Mint / Cinnamon but usable
on any X11 desktop. Developed as a personal tool ("KazuSnap") and renamed
on release.

Design:
- Resident daemon (this file with `daemon`), autostarted, listens on a unix
  socket at ~/.local/share/capture-the-window/daemon.sock. The client
  commands (`capture` / `full` / `toggle` / `cancel` / `quit`) just send
  one short line. A tray icon toggles the history popup pinned open
  (no auto-hide) without capturing.
- Raw pixels everywhere: Qt high-DPI scaling is disabled below (env vars
  are set before QApplication is created), so every coordinate in this
  file is a raw framebuffer pixel of the X root.
- Capture flow: freeze-frame first — the root window is grabbed through
  MIT-SHM (~20 ms for a 11520x2160 root; a python-xlib socket fallback is
  included), darkened, and shown as one frameless fullscreen overlay.
  Hover highlights the window under the cursor (click = capture that
  window). Drag selects a region with edge snapping to windows /
  monitors. Mouse release = capture immediately. No save button.
- Result: saved to the configured folder (default ~/ピクチャ/Screenshots),
  copied to the clipboard, and shown in the history popup. The popup's
  interactive move/resize is delegated to the window manager via
  QWindow.startSystemMove() / QWindow.startSystemResize(), and it
  remembers its own position/size.
- Auto-reload: before handling capture/full the daemon checks its own
  source mtime; if the file changed and still compiles, it re-execs
  itself and passes the pending command along via
  KAZUSNAP_PENDING_CMD. Edit the file, press Print, the new code runs.
"""
import os, sys, socket, subprocess, threading, time, math, json, py_compile
from datetime import datetime

# --- raw-pixel mode ---------------------------------------------------------
# Must happen before QApplication exists: with scaling on, Qt would report
# logical (divided) coordinates and every X11 coordinate in this file would
# be wrong on the mixed-scale 3-monitor setup. QT_ENABLE_HIGHDPI_SCALING=0
# is the Qt6 switch; QT_AUTO_SCREEN_SCALE_FACTOR=0 is the Qt5-era one, set
# as well for good measure.
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "0")

from Xlib import display as xdisplay, X as Xatom
try:
    from Xlib.ext import randr as xrandr
except Exception:  # pragma: no cover - RandR is expected on this setup
    xrandr = None

from PyQt6.QtCore import (Qt, QObject, QTimer, QRect, QPoint, QEvent,
                          QSize, QMimeData, QUrl, pyqtSignal)
from PyQt6.QtGui import (QPixmap, QImage, QPainter, QPainterPath, QColor,
                         QPen, QFont, QFontMetrics, QClipboard, QCursor,
                         QGuiApplication, QRegion, QIcon, QImageReader,
                         QDrag, QPolygon)
from PyQt6.QtWidgets import (QApplication, QWidget, QLabel, QPushButton,
                             QScrollArea, QGridLayout, QVBoxLayout,
                             QHBoxLayout, QSlider, QMenu, QDialog,
                             QLineEdit, QRadioButton, QSpinBox,
                             QDialogButtonBox, QFileDialog, QButtonGroup,
                             QSystemTrayIcon)

try:
    # Qt6 ignores this attribute (scaling is env-controlled there), but set
    # it defensively; harmless where unsupported.
    from PyQt6.QtCore import QCoreApplication
    QCoreApplication.setAttribute(
        Qt.ApplicationAttribute.AA_DisableHighDpiScaling, True)
except Exception:
    pass

APP_DIR = os.path.expanduser("~/.local/share/capture-the-window")
OLD_APP_DIR = os.path.expanduser("~/.local/share/kazusnap")  # pre-rename
SOCK_PATH = os.path.join(APP_DIR, "daemon.sock")
SOURCE_PATH = os.path.abspath(__file__)


def pictures_dir():
    try:
        out = subprocess.check_output(["xdg-user-dir", "PICTURES"]).decode().strip()
        if out:
            return out
    except Exception:
        pass
    return os.path.expanduser("~/ピクチャ")


SAVE_DIR = os.path.join(pictures_dir(), "Screenshots")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
SNAP_DIST = 14          # px (framebuffer coords) for edge snapping
CLICK_MAX = 6           # px movement below which a press counts as a click
POPUP_SECONDS = 12      # history popup auto-hide
ACCENT = QColor(77, 163, 255)   # (0.30, 0.64, 1.0)
THUMB_DEFAULT = 240     # thumbnail cell size (px, framebuffer coords)
THUMB_MIN, THUMB_MAX = 48, 480


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w") as f:
            json.dump(cfg, f)
    except Exception:
        pass


def fmt_is_jpeg(cfg):
    return str(cfg.get("format", "png")).lower() in ("jpg", "jpeg")


# ---------------------------------------------------------------- X helpers

class XInfo:
    """Thin Xlib wrapper: client window list, pointer, root geometry."""

    def __init__(self):
        self.d = xdisplay.Display()
        self.root = self.d.screen().root

    def windows(self):
        """Return list of (x, y, w, h, title) in stacking order, topmost LAST."""
        d, root = self.d, self.root

        def prop(win, name, typ=Xatom.AnyPropertyType):
            atom = d.intern_atom(name)
            p = win.get_full_property(atom, typ)
            return p.value if p else None

        stacking = prop(root, "_NET_CLIENT_LIST_STACKING")
        if stacking is None:
            stacking = prop(root, "_NET_CLIENT_LIST") or []
        mypid = os.getpid()
        out = []
        for wid in stacking:
            try:
                win = d.create_resource_object("window", wid)
                types = prop(win, "_NET_WM_WINDOW_TYPE") or []
                type_names = {d.get_atom_name(t) for t in types}
                if type_names & {"_NET_WM_WINDOW_TYPE_DESKTOP",
                                 "_NET_WM_WINDOW_TYPE_DOCK"}:
                    continue
                pid = prop(win, "_NET_WM_PID")
                if pid and len(pid) and pid[0] == mypid:
                    continue  # our own overlay / popup
                attrs = win.get_attributes()
                if attrs.map_state != Xatom.IsViewable:
                    continue
                g = win.get_geometry()
                c = win.translate_coords(root, 0, 0)
                x, y = -c.x, -c.y
                # frame extents (window decorations)
                ext = prop(win, "_NET_FRAME_EXTENTS")
                if ext and len(ext) == 4:
                    l, r, t, b = ext
                    x, y = x - l, y - t
                    w, h = g.width + l + r, g.height + t + b
                else:
                    w, h = g.width, g.height
                if w < 24 or h < 24:
                    continue
                raw = prop(win, "_NET_WM_NAME")
                if isinstance(raw, bytes):
                    title = raw.decode("utf-8", "ignore")
                elif raw:
                    title = str(raw)
                else:
                    title = ""
                out.append((x, y, w, h, title))
            except Exception:
                continue
        return out

    def pointer(self):
        q = self.root.query_pointer()
        return q.root_x, q.root_y

    def pointer_mask(self):
        return self.root.query_pointer().mask

    def root_size(self):
        g = self.root.get_geometry()
        return g.width, g.height


def monitor_rects(xinfo):
    """Monitor rectangles in raw pixels via RandR CRTCs.

    Returns (rects, primary_rect). Primary comes from the RandR primary
    output when the server reports one; otherwise the first CRTC is used.
    Falls back to the whole root as a single monitor without RandR.
    """
    rects = []
    primary = None
    if xrandr is not None:
        try:
            res = xrandr.get_screen_resources(xinfo.root)
            crtc_rect = {}
            for crtc in res.crtcs:
                info = xrandr.get_crtc_info(xinfo.root, crtc, Xatom.CurrentTime)
                if info.width and info.height:
                    crtc_rect[crtc] = (info.x, info.y, info.width, info.height)
            rects = list(crtc_rect.values())
            try:
                prim_out = xrandr.get_output_primary(xinfo.root)
                for out in res.outputs:
                    if out == prim_out:
                        oinfo = xrandr.get_output_info(
                            xinfo.root, out, Xatom.CurrentTime)
                        if oinfo.crtc in crtc_rect:
                            primary = crtc_rect[oinfo.crtc]
            except Exception:
                primary = None
        except Exception:
            rects, primary = [], None
    if not rects:
        w, h = xinfo.root_size()
        rects = [(0, 0, w, h)]
    if primary is None:
        primary = rects[0]
    return rects, primary


class ShmGrabber:
    """Full-root capture via MIT-SHM (ctypes libX11/libXext).

    Reading 11520x2160 (~100 MB) through python-xlib's socket takes
    ~1-2 s; the same read through a shared-memory segment takes ~20 ms,
    which is the difference between Print feeling instant and feeling
    broken. A private libX11 connection is used only for grabbing; the
    segment and XImage are created once for the root's current size and
    reused. The returned QImage wraps the segment (no copy) and stays
    valid until the next grab() — callers consume it immediately
    (QPixmap upload / sub-rect copy) before any next grab can happen.
    Any failure disables SHM permanently and the caller falls back to
    the socket path.
    """

    def __init__(self):
        self.ok = False
        self._img_ptr = None
        try:
            import ctypes
            from PyQt6 import sip
            self._sip = sip
            self._c = ctypes
            libc = ctypes.CDLL("libc.so.6")
            X11 = ctypes.CDLL("libX11.so.6")
            Xext = ctypes.CDLL("libXext.so.6")
            VP, UL, UI = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_uint
            self._libc, self._X11, self._Xext = libc, X11, Xext

            class ShmInfo(ctypes.Structure):
                _fields_ = [("shmseg", UL), ("shmid", ctypes.c_int),
                            ("shmaddr", VP), ("readOnly", ctypes.c_int)]
            self._ShmInfo = ShmInfo
            libc.shmget.argtypes = [ctypes.c_int, ctypes.c_size_t,
                                    ctypes.c_int]
            libc.shmget.restype = ctypes.c_int
            libc.shmat.argtypes = [ctypes.c_int, VP, ctypes.c_int]
            libc.shmat.restype = VP
            libc.shmdt.argtypes = [VP]
            libc.shmctl.argtypes = [ctypes.c_int, ctypes.c_int, VP]
            X11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            X11.XOpenDisplay.restype = VP
            X11.XDefaultScreen.argtypes = [VP]
            X11.XDefaultScreen.restype = ctypes.c_int
            X11.XDefaultRootWindow.argtypes = [VP]
            X11.XDefaultRootWindow.restype = UL
            X11.XDefaultVisual.argtypes = [VP, ctypes.c_int]
            X11.XDefaultVisual.restype = VP
            X11.XDefaultDepth.argtypes = [VP, ctypes.c_int]
            X11.XDefaultDepth.restype = ctypes.c_int
            X11.XSync.argtypes = [VP, ctypes.c_int]
            Xext.XShmQueryExtension.argtypes = [VP]
            Xext.XShmQueryExtension.restype = ctypes.c_int
            Xext.XShmAttach.argtypes = [VP, ctypes.POINTER(ShmInfo)]
            Xext.XShmAttach.restype = ctypes.c_int
            Xext.XShmDetach.argtypes = [VP, ctypes.POINTER(ShmInfo)]
            Xext.XShmCreateImage.argtypes = [VP, VP, UI, ctypes.c_int,
                                             ctypes.c_char_p,
                                             ctypes.POINTER(ShmInfo),
                                             UI, UI]
            Xext.XShmCreateImage.restype = VP
            Xext.XShmGetImage.argtypes = [VP, UL, VP, ctypes.c_int,
                                          ctypes.c_int, UL]
            Xext.XShmGetImage.restype = ctypes.c_int

            self._dpy = X11.XOpenDisplay(None)
            if not self._dpy or not Xext.XShmQueryExtension(self._dpy):
                return
            self._root = X11.XDefaultRootWindow(self._dpy)
            self._setup(0, 0)   # sized lazily on first grab
            self.ok = True
        except Exception:
            self.ok = False

    def _setup(self, W, H):
        c, libc, X11, Xext = self._c, self._libc, self._X11, self._Xext
        self._teardown()
        self._W, self._H = W, H
        if W <= 0 or H <= 0:
            self._img_ptr = None
            return
        scr = X11.XDefaultScreen(self._dpy)
        self._shmid = libc.shmget(0, W * H * 4, 0o1000 | 0o777)
        if self._shmid < 0:
            raise RuntimeError("shmget failed")
        self._addr = libc.shmat(self._shmid, None, 0)
        if not self._addr:
            raise RuntimeError("shmat failed")
        info = self._ShmInfo()
        info.shmid = self._shmid
        info.shmaddr = self._addr
        info.readOnly = 0
        self._info = info
        if not Xext.XShmAttach(self._dpy, c.byref(info)):
            raise RuntimeError("XShmAttach failed")
        vis = X11.XDefaultVisual(self._dpy, scr)
        depth = X11.XDefaultDepth(self._dpy, scr)
        img = Xext.XShmCreateImage(self._dpy, vis, depth, 2, None,
                                   c.byref(info), W, H)
        if not img:
            raise RuntimeError("XShmCreateImage failed")
        words = c.cast(img, c.POINTER(c.c_ulong))
        words[2] = self._addr   # this libXext leaves XImage.data NULL
        ints = c.cast(img, c.POINTER(c.c_int))
        self._bpl = ints[11]    # bytes_per_line
        self._img_ptr = img

    def _teardown(self):
        if getattr(self, "_img_ptr", None):
            try:
                self._Xext.XShmDetach(self._dpy, self._c.byref(self._info))
                self._libc.shmdt(self._addr)
                self._libc.shmctl(self._shmid, 0, None)
            except Exception:
                pass
            self._img_ptr = None

    def grab(self, W, H):
        """QImage of the whole root, or None if SHM is unusable."""
        if not self.ok:
            return None
        try:
            if (W, H) != (self._W, self._H) or not self._img_ptr:
                self._setup(W, H)
            ok = self._Xext.XShmGetImage(self._dpy, self._root,
                                         self._img_ptr, 0, 0, 0xFFFFFFFF)
            self._X11.XSync(self._dpy, 0)
            if not ok:
                self.ok = False
                return None
            return QImage(self._sip.voidptr(self._addr), W, H, self._bpl,
                          QImage.Format.Format_RGB32)
        except Exception:
            self.ok = False
            return None


_SHM = None


def grab_screen(xinfo, rects=None):
    """Grab the whole X root into a QImage, in raw pixels.

    Fast path: MIT-SHM (~20 ms). Fallback: python-xlib get_image per
    monitor, stitched with QPainter (~1-2 s). X ZPixmap at depth 24 is
    delivered as 32bpp B,G,R,x bytes, which is exactly
    QImage.Format_RGB32's memory layout, so no channel swizzle is
    needed either way.
    """
    global _SHM
    W, H = xinfo.root_size()
    if _SHM is None:
        _SHM = ShmGrabber()
    img = _SHM.grab(W, H)
    if img is not None:
        return img
    img = QImage(W, H, QImage.Format.Format_RGB32)
    img.fill(0)
    if not rects:
        rects = [(0, 0, W, H)]
    painter = QPainter(img)
    for (x, y, w, h) in rects:
        raw = xinfo.root.get_image(x, y, w, h, Xatom.ZPixmap, 0xffffffff)
        part = QImage(raw.data, w, h, w * 4, QImage.Format.Format_RGB32)
        painter.drawImage(x, y, part.copy())
    painter.end()
    return img


def snap_value(v, targets):
    best = None
    for t in targets:
        if abs(v - t) <= SNAP_DIST and (best is None or abs(v - t) < abs(v - best)):
            best = t
    return v if best is None else best


def copy_pixmap_to_clipboard(pixmap):
    QGuiApplication.clipboard().setPixmap(pixmap, QClipboard.Mode.Clipboard)


def copy_to_clipboard(path):
    pm = QPixmap(path)
    if not pm.isNull():
        copy_pixmap_to_clipboard(pm)
        return
    # Not an image (a recording): copy as a file reference instead.
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(path)])
    QGuiApplication.clipboard().setMimeData(mime)


def make_click_through(xinfo, widget):
    """Give a top-level window an empty X11 input shape so clicks pass
    through it. WA_TransparentForMouseEvents alone does NOT do this
    for top-level windows (verified on the target box: the input
    rectangle stays full-size), which would block every click under
    the record frame / cursor ring."""
    try:
        from Xlib.ext import shape as xshape
        win = xinfo.d.create_resource_object(
            "window", int(widget.winId()))
        win.shape_rectangles(xshape.SO.Set, xshape.SK.Input, 0, 0, 0, [])
        xinfo.d.flush()
        rects = win.shape_get_rectangles(xshape.SK.Input).rectangles
        print(f"click-through {type(widget).__name__}: "
              f"input rects now {len(rects)}", flush=True)
    except Exception as e:
        print("click-through failed:", e, flush=True)


def video_poster(path):
    """First-frame JPEG for a recording, cached under ~/.cache."""
    cache = os.path.expanduser("~/.cache/capture-the-window/thumbs")
    out = os.path.join(
        cache, os.path.splitext(os.path.basename(path))[0] + ".jpg")
    if not os.path.exists(out):
        try:
            os.makedirs(cache, exist_ok=True)
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", path,
                 "-frames:v", "1", "-vf", "scale=480:-2", out],
                timeout=20)
        except Exception:
            pass
    return out if os.path.exists(out) else path


# ---------------------------------------------------------------- overlay

class Overlay(QWidget):
    """Fullscreen freeze-frame: darkened shot + window/region highlight."""

    def __init__(self, app, image, wins, monitors, mode="capture"):
        super().__init__(None)
        self.app = app
        self.mode = mode           # "capture" or "record"
        self.img = image                       # original, undarkened QImage
        self.pix = QPixmap.fromImage(image)
        # No pre-rendered dimmed copy (that was a second 100 MB pixmap):
        # paintEvent draws this pixmap, then dims everything OUTSIDE the
        # highlighted rect with a translucent fill through a clip region.
        self.wins = wins
        self.monitors = monitors
        self.hover = None          # (x,y,w,h,title)
        self.drag_start = None     # QPoint or None
        self.drag_now = None
        self.setWindowTitle("Capture the Window Overlay")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint)
        self.setGeometry(0, 0, image.width(), image.height())
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(QCursor(Qt.CursorShape.CrossCursor))
        # Safety net: never leave the screen frozen for more than 90 seconds.
        self._watchdog = QTimer(self)
        self._watchdog.setSingleShot(True)
        self._watchdog.timeout.connect(self.close_cancel)
        self._watchdog.start(90 * 1000)

    # -- geometry helpers
    def window_at(self, x, y):
        hit = None
        for (wx, wy, ww, wh, title) in self.wins:  # last = topmost
            if wx <= x < wx + ww and wy <= y < wy + wh:
                hit = (wx, wy, ww, wh, title)
        return hit

    def selection(self):
        if self.drag_start is None or self.drag_now is None:
            return None
        x0, y0 = self.drag_start.x(), self.drag_start.y()
        x1, y1 = self.drag_now.x(), self.drag_now.y()
        targets_x, targets_y = [], []
        for (wx, wy, ww, wh, _t) in self.wins:
            targets_x += [wx, wx + ww]
            targets_y += [wy, wy + wh]
        for (mx, my, mw, mh) in self.monitors:
            targets_x += [mx, mx + mw]
            targets_y += [my, my + mh]
        x1 = snap_value(x1, targets_x)
        y1 = snap_value(y1, targets_y)
        x, y = min(x0, x1), min(y0, y1)
        w, h = abs(x1 - x0), abs(y1 - y0)
        return (x, y, w, h)

    # -- events
    def mouseMoveEvent(self, ev):
        pos = ev.position().toPoint()
        if self.drag_start is not None:
            self.drag_now = pos
        else:
            self.hover = self.window_at(pos.x(), pos.y())
        self.update()

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.RightButton:
            self.close_cancel()
            return
        if ev.button() == Qt.MouseButton.LeftButton:
            pos = ev.position().toPoint()
            self.drag_start = pos
            self.drag_now = pos

    def mouseReleaseEvent(self, ev):
        if ev.button() != Qt.MouseButton.LeftButton or self.drag_start is None:
            return
        pos = ev.position().toPoint()
        moved = max(abs(pos.x() - self.drag_start.x()),
                    abs(pos.y() - self.drag_start.y()))
        rect = None
        if moved <= CLICK_MAX:
            hit = self.window_at(pos.x(), pos.y())
            if hit:
                rect = hit[:4]
        else:
            sel = self.selection()
            if sel and sel[2] > 4 and sel[3] > 4:
                rect = sel
        self.drag_start = self.drag_now = None
        if rect:
            self.finish(rect)
        else:
            self.close_cancel()

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key.Key_Escape:
            self.close_cancel()
        else:
            super().keyPressEvent(ev)

    def showEvent(self, ev):
        super().showEvent(ev)
        self.activateWindow()
        self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    # -- lifecycle
    def close_cancel(self):
        self._watchdog.stop()
        self.close()
        if self.app.overlay is self:
            self.app.overlay = None
        self.deleteLater()

    def finish(self, rect):
        x, y, w, h = rect
        W, H = self.img.width(), self.img.height()
        x = max(0, min(x, W - 1))
        y = max(0, min(y, H - 1))
        w = max(1, min(w, W - x))
        h = max(1, min(h, H - y))
        self._watchdog.stop()
        self.close()
        if self.app.overlay is self:
            self.app.overlay = None
        self.deleteLater()
        if self.mode == "record":
            self.app.record_area_chosen((x, y, w, h))
        else:
            sub = self.img.copy(QRect(x, y, w, h))
            self.app.save_capture(QPixmap.fromImage(sub))

    # -- drawing
    def paintEvent(self, _ev):
        cr = QPainter(self)
        cr.drawPixmap(0, 0, self.pix)
        rect, label = None, ""
        if self.drag_start is not None and self.drag_now is not None:
            sel = self.selection()
            if sel and sel[2] > 0 and sel[3] > 0:
                rect = sel
                label = f"{sel[2]} × {sel[3]}"
        elif self.hover:
            rect = self.hover[:4]
            label = self.hover[4] or f"{rect[2]} × {rect[3]}"
        # dim everything except the highlighted rect
        dim = QColor(0, 0, 0, 115)
        if rect:
            region = QRegion(self.rect()) - QRegion(
                QRect(rect[0], rect[1], rect[2], rect[3]))
            cr.save()
            cr.setClipRegion(region)
            cr.fillRect(self.rect(), dim)
            cr.restore()
        else:
            cr.fillRect(self.rect(), dim)
        if rect:
            x, y, w, h = rect
            pen = QPen(QColor(232, 72, 72) if self.mode == "record"
                       else ACCENT)
            pen.setWidth(3)
            cr.setPen(pen)
            cr.setBrush(Qt.BrushStyle.NoBrush)
            cr.drawRect(QRect(x + 1, y + 1, w - 3, h - 3))
            if label:
                font = QFont("Sans")
                font.setPixelSize(26)
                font.setBold(True)
                cr.setFont(font)
                fm = QFontMetrics(font)
                tw = fm.horizontalAdvance(label)
                lx = min(max(x, 8), self.img.width() - tw - 28)
                ly = y - 14 if y > 48 else y + h + 40
                cr.fillRect(QRect(lx - 8, ly - fm.ascent() - 7,
                                  tw + 16, fm.height() + 14),
                            QColor(0, 0, 0, 165))
                cr.setPen(QColor(255, 255, 255))
                cr.drawText(lx, ly, label)
        cr.end()


# ---------------------------------------------------------------- popup parts

class Grip(QWidget):
    """Thin invisible resize grip on the popup's perimeter.

    A press on a grip hands the drag to the window manager via
    QWindow.startSystemResize(): Muffin then owns the whole interactive
    resize (pointer tracking, opposite-edge pinning, frame updates).
    No geometry math happens in this process while resizing.
    """

    def __init__(self, popup, edges, cursor):
        super().__init__(popup)
        self._popup = popup
        self._edges = edges
        self.setCursor(QCursor(cursor))
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)

    def mousePressEvent(self, ev):
        if ev.button() != Qt.MouseButton.LeftButton:
            return
        self._popup.poke()
        handle = self._popup.windowHandle()
        if handle is not None:
            handle.startSystemResize(self._edges)
        ev.accept()


class MoveBar(QWidget):
    """Container whose background drag moves the window (WM-native).

    Used for the header: presses on the label / empty area start a system
    move; presses on child buttons (✕, gear) are consumed by the buttons
    themselves and never reach this handler.
    """

    def __init__(self, popup, parent=None):
        super().__init__(parent)
        self._popup = popup

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self._popup.poke()
            win = self._popup.window()
            handle = win.windowHandle() if win is not None else None
            if handle is not None:
                handle.startSystemMove()
            ev.accept()
            return
        super().mousePressEvent(ev)


class ThumbWidget(QWidget):
    """One history thumbnail: fixed-size cell with a cover-fit pixmap."""

    def __init__(self, popup, path, pixmap, eff_w, eff_h):
        super().__init__()
        self._popup = popup
        self.path = path
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedSize(eff_w, eff_h)
        lab = QLabel(self)
        lab.setGeometry(0, 0, eff_w, eff_h)
        lab.setPixmap(pixmap)
        lab.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setStyleSheet(
            "ThumbWidget { border: 1px solid #454a52; border-radius: 10px;"
            "  background: #17181b; }"
            "ThumbWidget:hover { border: 1px solid #7ea6e8; }")
        self.setToolTip(os.path.basename(path) +
                        "\nクリック: 再コピー / ダブルクリック: 開く"
                        "\nCtrl+クリック: 選択 / Shift+クリック: 範囲選択"
                        "\nドラッグ: ファイルを渡す（選択中はまとめて）"
                        "\n右クリック: メニュー / Ctrl+ホイール: サムネイルサイズ")
        self._press_pos = None
        self._drag_candidate = False

    def set_selected(self, selected):
        if selected:
            self.setStyleSheet(
                "ThumbWidget { border: 3px solid #7ea6e8;"
                "  border-radius: 10px; background: #2a3444; }"
                "ThumbWidget:hover { border: 3px solid #a8c4f0; }")
        else:
            self.setStyleSheet(
                "ThumbWidget { border: 1px solid #454a52;"
                "  border-radius: 10px; background: #17181b; }"
                "ThumbWidget:hover { border: 1px solid #7ea6e8; }")

    def mousePressEvent(self, ev):
        self._popup.poke()
        if ev.button() == Qt.MouseButton.RightButton:
            self._popup.show_menu(self.path, ev.globalPosition().toPoint())
            ev.accept()
        elif ev.button() == Qt.MouseButton.LeftButton:
            self._press_pos = ev.position().toPoint()
            mods = ev.modifiers()
            if mods & Qt.KeyboardModifier.ControlModifier:
                self._popup.toggle_select(self.path)
                self._drag_candidate = False
            elif mods & Qt.KeyboardModifier.ShiftModifier:
                self._popup.range_select(self.path)
                self._drag_candidate = False
            else:
                # Plain click copies on release, so that a drag starting
                # here does not also copy.
                self._drag_candidate = True
            ev.accept()

    def mouseMoveEvent(self, ev):
        if self._drag_candidate and \
                ev.buttons() & Qt.MouseButton.LeftButton and \
                (ev.position().toPoint() - self._press_pos
                 ).manhattanLength() > 10:
            self._drag_candidate = False
            self._popup.start_drag(self.path)
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton and \
                self._drag_candidate:
            self._drag_candidate = False
            self._popup.select_only(self.path)
            copy_to_clipboard(self.path)
            ev.accept()
        super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        self._popup.poke()
        if ev.button() == Qt.MouseButton.LeftButton:
            subprocess.Popen(["xdg-open", self.path])
            ev.accept()

    def wheelEvent(self, ev):
        if ev.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._popup.adjust_thumb(ev.angleDelta().y())
            ev.accept()
        else:
            super().wheelEvent(ev)


# ---------------------------------------------------------------- history popup

class HistoryPopup(QWidget):
    """Capture history strip.

    Decoupled model: the WINDOW has its own persistent size and position
    (config popup_size / popup_pos), changed only by dragging the window
    itself (WM-native move/resize). The thumbnail size (slider / Ctrl+wheel)
    is an independent setting: the grid lives in a scrolled viewport, so
    changing thumbnail size never resizes or moves the window, and resizing
    the window never changes the thumbnails.
    """

    HANDLE = 12     # thickness of edge grips (px)
    CORNER = 28     # size of corner grips (px)
    MIN_W, MIN_H = 240, 140

    def __init__(self, app):
        super().__init__(None)
        self.app = app
        self.items = []            # [path], newest first
        self.primary = None
        self._settings_open = False
        self._pinned = False       # shown from the tray: never auto-hide
        self._selected = set()     # paths selected for drag/delete
        self._anchor = None        # range-select anchor path
        self._dragging = False     # a file drag is in progress
        self._last_poke = 0.0
        self._cols = 0
        self._cover_cache = {}     # (path, w, h) -> QPixmap (cover-fit)
        self._grid_gen = 0         # invalidates pending grid-build chunks
        self._grid_pending = []    # [(index, path)] not yet built
        self.setWindowTitle("Capture the Window")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            "HistoryPopup { background: #222429; border: 1px solid #4a4f57; }"
            "QLabel { color: #c9cdd3; font-size: 15px; }"
            "QLabel#pathLabel { color: #dde1e6; font-size: 20px; }"
            "QPushButton { font-size: 25px; color: #dfe3e8;"
            "  background: #2e3238; border: 1px solid #3d434b;"
            "  border-radius: 8px;"
            "  min-width: 52px; min-height: 46px; padding: 2px 8px; }"
            "QPushButton:hover { background: #3a4048; }"
            "QPushButton:pressed { background: #2b2f36; }"
            "QPushButton#recordBtn { color: #ff5a5a; }"
            "QScrollArea { background: transparent; border: none; }"
            "QScrollBar:vertical { background: transparent; width: 14px;"
            "  margin: 2px 1px 2px 0; }"
            "QScrollBar::handle:vertical { background: #454a52;"
            "  border-radius: 6px; min-height: 40px; }"
            "QScrollBar::handle:vertical:hover { background: #596069; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical"
            "  { height: 0; background: none; }"
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical"
            "  { background: none; }"
            "QSlider::groove:horizontal { height: 6px; border-radius: 3px;"
            "  background: #3a3f47; }"
            "QSlider::sub-page:horizontal { border-radius: 3px;"
            "  background: #7ea6e8; }"
            "QSlider::handle:horizontal { width: 23px; height: 23px;"
            "  margin: -9px 0; border-radius: 11px; background: #e8eaed;"
            "  border: 1px solid #9aa1a9; }"
            "QMenu { background: #26282e; color: #dfe3e8; font-size: 16px;"
            "  border: 1px solid #4a4f57; padding: 6px; }"
            "QMenu::item { padding: 8px 32px 8px 14px; border-radius: 5px; }"
            "QMenu::item:selected { background: #353c4a; }"
            "QToolTip { background: #26282e; color: #dfe3e8; font-size: 14px;"
            "  border: 1px solid #4a4f57; padding: 5px 7px; }"
            "QDialog { background: #222429; }"
            "QLineEdit, QSpinBox { background: #2b2e34; color: #dfe3e8;"
            "  border: 1px solid #4a4f57; border-radius: 5px;"
            "  padding: 3px 6px; }"
            "QRadioButton { color: #dfe3e8; }")
        self.setMinimumSize(self.MIN_W, self.MIN_H)
        self.setMouseTracking(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(13, 13, 13, 13)
        root.setSpacing(6)

        # header: folder icon + save path + close (drag = system move)
        self.header = MoveBar(self)
        self.header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.header.setStyleSheet(
            "MoveBar { border-bottom: 1px solid #33363d; }")
        hl = QHBoxLayout(self.header)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(10)
        icon = QLabel()
        icon.setPixmap(self.style().standardIcon(
            self.style().StandardPixmap.SP_DirIcon).pixmap(44, 44))
        hl.addWidget(icon)
        self.title_label = QLabel("")
        self.title_label.setObjectName("pathLabel")
        self.title_label.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(self.title_label, 1)
        close_btn = QPushButton("✕")
        close_btn.clicked.connect(self._hide)
        hl.addWidget(close_btn)
        root.addWidget(self.header)

        # body: wrapping grid in a vertical-only scrolled viewport
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignLeft |
                                 Qt.AlignmentFlag.AlignTop)
        self._grid_host = QWidget()
        # the host must not paint the default (light) widget background:
        # it would show as a pale block behind the thumbnails
        self._grid_host.setStyleSheet("background: transparent;")
        self.scroll.viewport().setStyleSheet("background: transparent;")
        self._grid = QGridLayout(self._grid_host)
        self._grid.setSpacing(8)
        # left-aligned, but with a small inset so the cells do not hug
        # the window edge (the root layout adds its own margin as well)
        self._grid.setContentsMargins(8, 6, 8, 6)
        self.scroll.setWidget(self._grid_host)
        self.scroll.viewport().installEventFilter(self)
        root.addWidget(self.scroll, 1)

        # toolbar: settings left, fixed-width size slider right
        toolbar = QWidget()
        toolbar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        toolbar.setStyleSheet(
            "QWidget { border-top: 1px solid #33363d; }")
        tl = QHBoxLayout(toolbar)
        tl.setContentsMargins(6, 6, 6, 6)
        tl.setSpacing(8)
        gear = QPushButton("⚙")
        gear.setToolTip("設定")
        gear.clicked.connect(self.open_settings)
        tl.addWidget(gear)
        rec_btn = QPushButton("●")
        rec_btn.setObjectName("recordBtn")
        rec_btn.setToolTip("録画（範囲を選んで録画します）")
        rec_btn.clicked.connect(lambda: self.app.start_record_select())
        tl.addWidget(rec_btn)
        tl.addStretch(1)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(THUMB_MIN, THUMB_MAX)
        self.slider.setFixedWidth(300)
        self.slider.setToolTip("サムネイルのサイズ（ウィンドウのサイズは変わりません）")
        self.slider.valueChanged.connect(self._slider_changed)
        tl.addWidget(self.slider)
        root.addWidget(toolbar)

        # resize grips around the perimeter (corners raised above edges)
        E = Qt.Edge
        self._grips = []
        grip_defs = [
            ("n", E.TopEdge, Qt.CursorShape.SizeVerCursor),
            ("s", E.BottomEdge, Qt.CursorShape.SizeVerCursor),
            ("w", E.LeftEdge, Qt.CursorShape.SizeHorCursor),
            ("e", E.RightEdge, Qt.CursorShape.SizeHorCursor),
            ("nw", E.LeftEdge | E.TopEdge, Qt.CursorShape.SizeFDiagCursor),
            ("ne", E.RightEdge | E.TopEdge, Qt.CursorShape.SizeBDiagCursor),
            ("sw", E.LeftEdge | E.BottomEdge, Qt.CursorShape.SizeBDiagCursor),
            ("se", E.RightEdge | E.BottomEdge, Qt.CursorShape.SizeFDiagCursor),
        ]
        for _name, edges, cursor in grip_defs:
            g = Grip(self, edges, cursor)
            g.show()
            self._grips.append((_name, g))
        self._layout_grips()

        # auto-hide timer (single-shot, re-armed by poke())
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._hide)
        # fast-hide when focus moves to another window (~1 s)
        QApplication.instance().focusWindowChanged.connect(
            self._on_active_changed)
        # geometry-memory debounce
        self._geo_timer = QTimer(self)
        self._geo_timer.setSingleShot(True)
        self._geo_timer.timeout.connect(self._note_geometry)
        # grid relayout debounce (resize)
        self._relayout_timer = QTimer(self)
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.timeout.connect(self._maybe_relayout)
        # slider debounce
        self._slider_timer = QTimer(self)
        self._slider_timer.setSingleShot(True)
        self._slider_timer.timeout.connect(self._slider_apply)
        self._slider_pending = None
        # Any interaction with the popup counts as activity for auto-hide.
        QGuiApplication.instance().installEventFilter(self)

    # -- grips ---------------------------------------------------------------
    def _layout_grips(self):
        w, h = self.width(), self.height()
        t, c = self.HANDLE, self.CORNER
        geo = {
            "n": (0, 0, w, t), "s": (0, h - t, w, t),
            "w": (0, 0, t, h), "e": (w - t, 0, t, h),
            "nw": (0, 0, c, c), "ne": (w - c, 0, c, c),
            "sw": (0, h - c, c, c), "se": (w - c, h - c, c, c),
        }
        for name, g in self._grips:
            g.setGeometry(*geo[name])
        for name, g in self._grips:      # edges above content
            g.raise_()
        for name, g in self._grips:      # corners above edges
            if len(name) == 2:
                g.raise_()

    # -- auto-hide: countdown from the LAST interaction ----------------------
    def arm_timer(self):
        if self._pinned:
            self._hide_timer.stop()
            return
        secs = int(self.app.config.get("popup_seconds", POPUP_SECONDS))
        self._hide_timer.start(secs * 1000)

    def poke(self):
        now = time.monotonic()
        if now - self._last_poke >= 1.0:
            self._last_poke = now
            if self.isVisible():
                self.arm_timer()

    def _hide(self):
        if self._dragging:
            self._hide_timer.start(500)  # never hide mid-drag
            return
        if self._settings_open:
            self.arm_timer()  # never hide from under the settings dialog
            return
        self._pinned = False
        self.hide()

    def _on_active_changed(self, win):
        # Focus moved to another window: from here on the popup is just
        # in the way, so hide it after ~0.5 s instead of waiting out the
        # full idle timeout. Coming back to the popup re-arms the
        # normal countdown. An open context menu counts as still using
        # it, as does the settings dialog. (Connected to
        # QApplication.focusWindowChanged in __init__; changeEvent
        # never sees WindowDeactivate on this stack.)
        if self._settings_open or self._pinned or self._dragging:
            return
        if win is not None and win is self.windowHandle():
            if self.isVisible():
                self.arm_timer()
        elif self.isVisible() and \
                QApplication.activePopupWidget() is None:
            self._hide_timer.start(500)

    def eventFilter(self, watched, ev):
        # Ctrl+wheel over the scroll viewport changes thumbnail size
        # instead of scrolling; everything else just counts as activity.
        if watched is self.scroll.viewport() and \
                ev.type() == QEvent.Type.Wheel and \
                ev.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.adjust_thumb(ev.angleDelta().y())
            return True
        if self.isVisible() and not self._settings_open and \
                ev.type() == QEvent.Type.KeyPress and \
                isinstance(watched, QWidget) and \
                (watched is self or self.isAncestorOf(watched)):
            if ev.key() == Qt.Key.Key_Delete and self._selected:
                self.trash_selected()
                return True
            if ev.key() == Qt.Key.Key_Escape:
                if self._selected:
                    self.clear_selection()
                else:
                    self._hide()
                return True
        if self.isVisible() and not self._settings_open and \
                ev.type() in (QEvent.Type.MouseButtonPress,
                              QEvent.Type.MouseMove,
                              QEvent.Type.Wheel,
                              QEvent.Type.KeyPress) and \
                isinstance(watched, QWidget) and \
                (watched is self or self.isAncestorOf(watched)):
            self.poke()
        return super().eventFilter(watched, ev)

    def wheelEvent(self, ev):
        if ev.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.adjust_thumb(ev.angleDelta().y())
            ev.accept()
            return
        super().wheelEvent(ev)

    # -- content ---------------------------------------------------------------
    def refresh(self, items, primary):
        self.items = list(items)
        self.primary = primary
        was_visible = self.isVisible()
        self._update_title()
        cur = int(self.app.config.get("thumb_w", THUMB_DEFAULT))
        self.slider.blockSignals(True)
        self.slider.setValue(cur)
        self.slider.blockSignals(False)
        self._cols = 0
        self._build_grid()
        if not was_visible:
            self._apply_window_geometry()
            self.show()
            # Take focus: the popup is the current object of attention
            # right after a capture, and changeEvent() uses the focus
            # loss (user clicked another window) as the fast-hide cue.
            self.activateWindow()
        self.arm_timer()

    # -- multi-select / drag & drop -------------------------------------------
    def _update_title(self):
        text = self.app.config.get("save_dir") or SAVE_DIR
        if self._selected:
            text += f"　（{len(self._selected)}枚選択中）"
        self.title_label.setText(text)

    def _selection_changed(self):
        for i in range(self._grid.count()):
            w = self._grid.itemAt(i).widget()
            if isinstance(w, ThumbWidget):
                w.set_selected(w.path in self._selected)
        self._update_title()
        print(f"selected: {len(self._selected)}", flush=True)

    def select_only(self, path):
        self._selected = {path}
        self._anchor = path
        self._selection_changed()

    def toggle_select(self, path):
        if path in self._selected:
            self._selected.discard(path)
        else:
            self._selected.add(path)
        self._anchor = path
        self._selection_changed()

    def range_select(self, path):
        if self._anchor not in self.items or path not in self.items:
            self.select_only(path)
            return
        a, b = self.items.index(self._anchor), self.items.index(path)
        lo, hi = min(a, b), max(a, b)
        self._selected = set(self.items[lo:hi + 1])
        self._selection_changed()

    def clear_selection(self):
        self._selected.clear()
        self._anchor = None
        self._selection_changed()

    def trash_selected(self):
        paths = [p for p in self.items if p in self._selected]
        for p in paths:
            subprocess.run(["gio", "trash", p])
        gone = set(paths)
        self.app.history = [p for p in self.app.history if p not in gone]
        self._cover_cache = {k: v for k, v in self._cover_cache.items()
                             if k[0] not in gone}
        self._selected.clear()
        self._anchor = None
        print(f"trashed: {len(paths)}", flush=True)
        self.refresh(self.app.history, self.primary)

    def start_drag(self, path):
        """Drag files out of the popup (to a chat, a folder, ...).
        Dragging a selected thumbnail drags the whole selection;
        dragging an unselected one selects and drags just it."""
        if path not in self._selected:
            self.select_only(path)
        paths = [p for p in self.items if p in self._selected
                 and os.path.exists(p)]
        if not paths:
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(p) for p in paths])
        drag = QDrag(self)
        drag.setMimeData(mime)
        eff_w, eff_h, _cols = getattr(self, "_grid_cell", (229, 229, 1))
        pm = self._cover_pixmap(paths[0], eff_w, eff_h)
        drag.setPixmap(pm.scaled(140, 140,
                                 Qt.AspectRatioMode.KeepAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation))
        drag.setHotSpot(QPoint(24, 24))
        self._dragging = True
        self._hide_timer.stop()
        try:
            drag.exec(Qt.DropAction.CopyAction |
                      Qt.DropAction.MoveAction)
        finally:
            self._dragging = False
        # A move (e.g. into a folder) makes the originals vanish;
        # drop those from history/selection.
        missing = {p for p in paths if not os.path.exists(p)}
        if missing:
            self.app.history = [p for p in self.app.history
                                if p not in missing]
            self._selected -= missing
            self.refresh(self.app.history, self.primary)
        if self.isVisible():
            self.arm_timer()

    def _cover_pixmap(self, path, eff_w, eff_h):
        """Cover-fit thumbnail, cached per (path, cell size).

        Scale so the cell is fully covered (KeepAspectRatioByExpanding),
        then center-crop the overflow. No letterbox margins.
        """
        key = (path, eff_w, eff_h)
        pm = self._cover_cache.get(key)
        if pm is not None:
            return pm
        # Decode at thumbnail scale, never full size: the history can
        # hold ~100 preloaded captures, and full-size pixmaps of those
        # would cost gigabytes.
        is_video = path.lower().endswith(".mp4")
        reader = QImageReader(video_poster(path) if is_video else path)
        size = reader.size()
        if size.isValid() and size.width() > 0 and size.height() > 0:
            scale = max(eff_w / size.width(), eff_h / size.height())
            reader.setScaledSize(QSize(
                max(1, round(size.width() * scale)),
                max(1, round(size.height() * scale))))
        img = reader.read()
        if img.isNull():
            src = QPixmap(eff_w, eff_h)
            src.fill(QColor(23, 24, 26))
        else:
            scaled = QPixmap.fromImage(img)
            if scaled.width() < eff_w or scaled.height() < eff_h:
                scaled = scaled.scaled(
                    eff_w, eff_h,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation)
            x = max(0, (scaled.width() - eff_w) // 2)
            y = max(0, (scaled.height() - eff_h) // 2)
            src = scaled.copy(QRect(x, y, eff_w, eff_h))
        # round the corners (radius matches the ThumbWidget border) so the
        # square image does not poke out of the cell's rounded frame
        pm = QPixmap(eff_w, eff_h)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        path_clip = QPainterPath()
        path_clip.addRoundedRect(1, 1, eff_w - 2, eff_h - 2, 9, 9)
        p.setClipPath(path_clip)
        p.drawPixmap(0, 0, src)
        if is_video:
            # play badge so recordings read as videos in the grid
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            p.drawEllipse(8, eff_h - 40, 32, 32)
            p.setBrush(QColor(255, 255, 255, 235))
            p.drawPolygon(QPolygon([QPoint(20, eff_h - 32),
                                    QPoint(20, eff_h - 16),
                                    QPoint(33, eff_h - 24)]))
        p.end()
        if len(self._cover_cache) > 400:
            self._cover_cache.clear()
        self._cover_cache[key] = pm
        return pm

    def _viewport_width(self):
        vw = self.scroll.viewport().width()
        if vw < 50:  # not allocated yet: estimate from the saved window size
            size = self.app.config.get("popup_size") or [0, 0]
            vw = max(50, int(size[0]) - 26)
        return vw

    def _cols_for_width(self, vw):
        cell_w = int(self.app.config.get("thumb_w", THUMB_DEFAULT))
        cols = max(1, (vw - 16 + 8) // (cell_w + 8))
        if self.items:
            cols = min(cols, len(self.items))
        return cols

    def _build_grid(self):
        while self._grid.count():
            item = self._grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        cell_w = int(self.app.config.get("thumb_w", THUMB_DEFAULT))
        cell_h = int(self.app.config.get("thumb_h", cell_w))
        vw = self._viewport_width()
        cols = self._cols_for_width(vw)
        # a single column wider than the viewport shrinks to fit, in proportion
        eff_w, eff_h = cell_w, cell_h
        if eff_w > vw:
            eff_h = max(40, int(cell_h * vw / cell_w))
            eff_w = vw
        self._cols = cols
        rows = max(1, (len(self.items) + cols - 1) // cols)
        host_w = cols * eff_w + (cols - 1) * 8 + 16
        host_h = rows * eff_h + (rows - 1) * 8 + 12
        self._grid_host.setFixedSize(host_w, host_h)
        # Build cells incrementally (first chunk now, the rest on a
        # timer) so showing the popup never waits for ~100 thumbnail
        # decodes. A generation counter drops stale chunks when a
        # rebuild supersedes this one.
        self._grid_gen += 1
        gen = self._grid_gen
        self._grid_pending = list(enumerate(self.items))
        self._grid_cell = (eff_w, eff_h, cols)
        self._build_grid_chunk(gen)

    def _build_grid_chunk(self, gen):
        if gen != self._grid_gen:
            return
        eff_w, eff_h, cols = self._grid_cell
        deadline = time.monotonic() + 0.04
        while self._grid_pending:
            i, path = self._grid_pending.pop(0)
            pm = self._cover_pixmap(path, eff_w, eff_h)
            cell = ThumbWidget(self, path, pm, eff_w, eff_h)
            if path in self._selected:
                cell.set_selected(True)
            self._grid.addWidget(cell, i // cols, i % cols)
            if time.monotonic() >= deadline:
                break
        if self._grid_pending:
            QTimer.singleShot(10, lambda: self._build_grid_chunk(gen))
        else:
            # Thumbnail decoding leaves a high-water heap; hand the
            # freed pages back to the OS so the resident daemon stays lean.
            try:
                import ctypes
                ctypes.CDLL("libc.so.6").malloc_trim(0)
            except Exception:
                pass
        # QScrollArea pins the host to the left via its alignment when
        # the host is narrower than the viewport (AlignLeft set above).

    def _maybe_relayout(self):
        if not self.isVisible():
            return
        if self._cols_for_width(self.scroll.viewport().width()) != self._cols:
            self._build_grid()

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._layout_grips()
        self.poke()
        self._relayout_timer.start(120)
        self._geo_timer.start(500)

    def moveEvent(self, ev):
        super().moveEvent(ev)
        self._geo_timer.start(500)

    # -- geometry memory -------------------------------------------------------
    def _apply_window_geometry(self):
        """Size/place the window from config when it appears."""
        if not self.primary:
            return
        px, py, pw, ph = self.primary
        size = self.app.config.get("popup_size")
        if size:
            w, h = int(size[0]), int(size[1])
        else:
            w, h = self.width(), self.height()
            self.app.config["popup_size"] = [w, h]
            save_config(self.app.config)
        w = max(self.MIN_W, w)
        h = max(self.MIN_H, h)
        self.resize(w, h)
        pos = self.app.config.get("popup_pos")
        if pos:
            rw, rh = self.app.x.root_size()
            x = min(max(int(pos[0]), 0), max(0, rw - w))
            y = min(max(int(pos[1]), 0), max(0, rh - h))
            self.move(x, y)
        else:
            self.move(px + pw - w, py + ph - h)

    def _note_geometry(self):
        if not self.isVisible() or not self.primary:
            return
        cfg = self.app.config
        aw, ah = self.width(), self.height()
        if cfg.get("popup_size") != [aw, ah]:
            cfg["popup_size"] = [aw, ah]
        px, py, pw, ph = self.primary
        x, y = self.x(), self.y()
        if abs(x - (px + pw - aw)) <= 4 and abs(y - (py + ph - ah)) <= 4:
            cfg.pop("popup_pos", None)   # sitting in the default corner
        else:
            cfg["popup_pos"] = [x, y]
        save_config(cfg)

    # -- thumbnail size (window size is NOT touched) ---------------------------
    def _slider_changed(self, value):
        self.poke()
        self._slider_pending = int(value)
        self._slider_timer.start(300)

    def _slider_apply(self):
        if self._slider_pending is not None:
            self.set_thumb_size(self._slider_pending)
            self._slider_pending = None

    def adjust_thumb(self, angle_delta_y):
        self.poke()
        tw = int(self.app.config.get("thumb_w", THUMB_DEFAULT))
        tw += 16 if angle_delta_y > 0 else -16
        self.set_thumb_size(tw)

    def set_thumb_size(self, tw):
        # Slider / Ctrl+wheel keep thumbnails square: thumb_w == thumb_h.
        cfg = self.app.config
        tw = max(THUMB_MIN, min(THUMB_MAX, int(round(tw))))
        if tw == int(cfg.get("thumb_w", THUMB_DEFAULT)) and \
                tw == int(cfg.get("thumb_h", tw)):
            return
        cfg["thumb_w"] = tw
        cfg["thumb_h"] = tw
        save_config(cfg)
        self.slider.blockSignals(True)
        self.slider.setValue(tw)
        self.slider.blockSignals(False)
        self._cols = 0
        self._build_grid()

    # -- items -------------------------------------------------------------------
    def show_menu(self, path, global_pos):
        menu = QMenu(self)

        def act(label, fn):
            a = menu.addAction(label)
            a.triggered.connect(lambda _checked=False, f=fn: f())

        act("開く", lambda: subprocess.Popen(["xdg-open", path]))
        act("フォルダを開く",
            lambda: subprocess.Popen(["xdg-open", os.path.dirname(path)]))
        act("再コピー", lambda: copy_to_clipboard(path))
        act("ファイル名をコピー", lambda: QGuiApplication.clipboard().setText(
            os.path.basename(path)))

        def trash():
            subprocess.run(["gio", "trash", path])
            self.app.history = [p for p in self.app.history if p != path]
            self._selected.discard(path)
            self._cover_cache = {k: v for k, v in self._cover_cache.items()
                                 if k[0] != path}
            self.refresh(self.app.history, self.primary)
        # One trash entry whose label follows the selection: bulk when
        # the right-clicked thumbnail is part of a multi-selection,
        # single otherwise. Two entries side by side read as a choice
        # the user should not have to make.
        if path in self._selected and len(self._selected) > 1:
            act(f"選択した{len(self._selected)}枚をゴミ箱へ",
                self.trash_selected)
        else:
            act("ゴミ箱へ", trash)
        menu.exec(global_pos)

    # -- settings ------------------------------------------------------------------
    def open_settings(self):
        self._settings_open = True
        self._hide_timer.stop()
        try:
            SettingsDialog(self.app, self).exec()
        finally:
            self._settings_open = False
            if self.isVisible():
                self.arm_timer()


# ---------------------------------------------------------------- settings

class SettingsDialog(QDialog):
    def __init__(self, app, parent):
        super().__init__(parent)
        self.app = app
        cfg = app.config
        self.setWindowTitle("Capture the Window 設定")
        self.setModal(True)
        layout = QVBoxLayout(self)
        grid = QGridLayout()
        grid.setSpacing(10)

        # save folder: text field + browse button
        grid.addWidget(QLabel("保存フォルダ"), 0, 0)
        self.dir_edit = QLineEdit(cfg.get("save_dir") or SAVE_DIR)
        grid.addWidget(self.dir_edit, 0, 1)
        browse = QPushButton("参照…")
        browse.clicked.connect(self._browse)
        grid.addWidget(browse, 0, 2)

        # format: PNG / JPEG radios
        grid.addWidget(QLabel("保存形式"), 1, 0)
        fmt_box = QWidget()
        fl = QHBoxLayout(fmt_box)
        fl.setContentsMargins(0, 0, 0, 0)
        self.fmt_png = QRadioButton("PNG")
        self.fmt_jpg = QRadioButton("JPEG")
        group = QButtonGroup(self)
        group.addButton(self.fmt_png)
        group.addButton(self.fmt_jpg)
        (self.fmt_jpg if fmt_is_jpeg(cfg) else self.fmt_png).setChecked(True)
        fl.addWidget(self.fmt_png)
        fl.addWidget(self.fmt_jpg)
        fl.addStretch(1)
        grid.addWidget(fmt_box, 1, 1, 1, 2)

        # popup seconds
        grid.addWidget(QLabel("ポップアップ表示（秒）"), 2, 0)
        self.secs = QSpinBox()
        self.secs.setRange(3, 60)
        self.secs.setValue(int(cfg.get("popup_seconds", POPUP_SECONDS)))
        grid.addWidget(self.secs, 2, 1)

        # reset popup position to the default bottom-right corner
        grid.addWidget(QLabel("ポップアップ位置"), 3, 0)
        reset_pos = QPushButton("右下に戻す")
        reset_pos.clicked.connect(self._reset_pos)
        grid.addWidget(reset_pos, 3, 1)

        layout.addLayout(grid)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok |
            QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._apply_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(
            self, "保存フォルダを選択", self.dir_edit.text())
        if d:
            self.dir_edit.setText(d)

    def _reset_pos(self):
        self.app.config.pop("popup_pos", None)
        save_config(self.app.config)
        popup = self.app.popup
        if popup.primary:
            popup._apply_window_geometry()

    def _apply_and_accept(self):
        cfg = self.app.config
        cfg["save_dir"] = self.dir_edit.text() or SAVE_DIR
        cfg["format"] = "jpg" if self.fmt_jpg.isChecked() else "png"
        cfg["popup_seconds"] = int(self.secs.value())
        save_config(cfg)
        popup = self.app.popup
        if popup.items and popup.primary:
            popup.refresh(popup.items, popup.primary)
        self.accept()


# ---------------------------------------------------------------- app / daemon

# ---------------------------------------------------------------- recording
RECORD_AUDIO_CHOICES = [("none", "音声なし"), ("pc", "PCの音"),
                        ("mic", "マイク"), ("both", "PC＋マイク")]


class RecordFrame(QWidget):
    """Red outline around the record area, drawn OUTSIDE the rect so the
    border itself is not recorded. Mouse-transparent."""

    def __init__(self, app, rect):
        super().__init__(None)
        self.app = app
        x, y, w, h = rect
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents,
                          True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setGeometry(x - 4, y - 4, w + 8, h + 8)

    def showEvent(self, ev):
        super().showEvent(ev)
        make_click_through(self.app.x, self)

    def paintEvent(self, _ev):
        p = QPainter(self)
        pen = QPen(QColor(232, 72, 72))
        pen.setWidth(3)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(1, 1, self.width() - 3, self.height() - 3)
        p.end()


class RecordPanel(QWidget):
    """Center panel shown after the area is chosen: big record button,
    audio-source selector, cancel. Esc cancels."""

    def __init__(self, app, rect):
        super().__init__(None)
        self.app = app
        self.rect = rect
        self.setWindowTitle("Capture the Window Record")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            "RecordPanel { background: rgba(30,32,38,235);"
            "  border: 1px solid #4a4f57; border-radius: 16px; }"
            "QLabel { color: #dde1e6; font-size: 17px; }"
            "QPushButton { color: #dfe3e8; background: #2e3238;"
            "  border: 1px solid #3d434b; border-radius: 8px;"
            "  font-size: 16px; padding: 6px 12px; }"
            "QPushButton:hover { background: #3a4048; }"
            "QPushButton:checked { background: #37507a;"
            "  border-color: #7ea6e8; }"
            "QPushButton#bigRec { color: #ff5a5a; font-size: 54px;"
            "  border-radius: 48px; min-width: 96px; min-height: 96px;"
            "  padding: 0; }")
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 18)
        root.setSpacing(12)
        x, y, w, h = rect
        title = QLabel(f"録画範囲 {w} × {h}")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(title)
        big = QPushButton("●")
        big.setObjectName("bigRec")
        big.setToolTip("録画開始（3秒カウントダウン）")
        big.clicked.connect(app.start_countdown)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(big)
        row.addStretch(1)
        root.addLayout(row)
        audio_row = QHBoxLayout()
        audio_row.setSpacing(6)
        self._audio_btns = {}
        group = QButtonGroup(self)
        group.setExclusive(True)
        current = app.config.get("record_audio", "pc")
        for key, label in RECORD_AUDIO_CHOICES:
            b = QPushButton(label)
            b.setCheckable(True)
            b.setChecked(key == current)
            b.clicked.connect(
                lambda _c=False, k=key: app.set_record_audio(k))
            group.addButton(b)
            self._audio_btns[key] = b
            audio_row.addWidget(b)
        root.addLayout(audio_row)
        cancel = QPushButton("キャンセル（Esc）")
        cancel.clicked.connect(app.cancel_recording_setup)
        root.addWidget(cancel)
        self.adjustSize()
        self.move(x + (w - self.width()) // 2,
                  y + (h - self.height()) // 2)

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key.Key_Escape:
            self.app.cancel_recording_setup()
            ev.accept()
            return
        super().keyPressEvent(ev)


class CountdownLabel(QWidget):
    """Big 3-2-1 number centered in the record area. Mouse-transparent."""

    def __init__(self, app, rect):
        super().__init__(None)
        self.app = app
        self.number = 3
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents,
                          True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        x, y, w, h = rect
        size = 220
        self.setGeometry(x + (w - size) // 2, y + (h - size) // 2,
                         size, size)

    def showEvent(self, ev):
        super().showEvent(ev)
        make_click_through(self.app.x, self)

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 150))
        p.drawEllipse(10, 10, self.width() - 20, self.height() - 20)
        font = QFont("Sans")
        font.setPixelSize(130)
        font.setBold(True)
        p.setFont(font)
        p.setPen(QColor(255, 255, 255))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                   str(self.number))
        p.end()


class CursorRing(QWidget):
    """Highlight ring following the cursor during recording, with a
    ripple on click. It is a real (mouse-transparent) window, so the
    ring itself is part of the recorded picture."""

    SIZE = 96

    def __init__(self, app, rect):
        super().__init__(None)
        self.app = app
        self.rect = rect
        self._ripple_start = None
        self._was_down = False
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents,
                          True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.resize(self.SIZE, self.SIZE)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(16)

    def showEvent(self, ev):
        super().showEvent(ev)
        make_click_through(self.app.x, self)

    def _tick(self):
        pos = QCursor.pos()
        x, y, w, h = self.rect
        inside = x <= pos.x() < x + w and y <= pos.y() < y + h
        try:
            down = bool(self.app.x.pointer_mask() & 0x100)  # Button1
        except Exception:
            down = False
        if down and not self._was_down and inside:
            self._ripple_start = time.monotonic()
        self._was_down = down
        if not inside:
            if self.isVisible():
                self.hide()
            return
        self.move(pos.x() - self.SIZE // 2, pos.y() - self.SIZE // 2)
        if not self.isVisible():
            self.show()
        self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        c = self.SIZE // 2
        if self._ripple_start is not None:
            t = (time.monotonic() - self._ripple_start) / 0.35
            if t >= 1.0:
                self._ripple_start = None
            else:
                r = 27 + 17 * t
                pen = QPen(QColor(126, 166, 232, int(210 * (1 - t))))
                pen.setWidth(3)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(int(c - r), int(c - r),
                              int(2 * r), int(2 * r))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(126, 166, 232, 42))
        p.drawEllipse(c - 27, c - 27, 54, 54)
        pen = QPen(QColor(126, 166, 232, 215))
        pen.setWidth(3)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c - 27, c - 27, 54, 54)
        p.end()

    def stop(self):
        self._timer.stop()
        self.close()
        self.deleteLater()


class StopBar(QWidget):
    """Elapsed time + stop button, placed OUTSIDE the record area so it
    is not recorded."""

    def __init__(self, app, rect, monitor):
        super().__init__(None)
        self.app = app
        self.setWindowTitle("Capture the Window Recording")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            "StopBar { background: rgba(30,32,38,235);"
            "  border: 1px solid #4a4f57; border-radius: 12px; }"
            "QLabel { color: #dde1e6; font-size: 18px; }"
            "QPushButton { color: #ff5a5a; background: #2e3238;"
            "  border: 1px solid #3d434b; border-radius: 8px;"
            "  font-size: 17px; padding: 5px 14px; }"
            "QPushButton:hover { background: #3a4048; }")
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 8, 14, 8)
        row.setSpacing(12)
        self.label = QLabel("● 0:00")
        row.addWidget(self.label)
        btn = QPushButton("■ 停止")
        btn.clicked.connect(app.stop_recording)
        row.addWidget(btn)
        self.adjustSize()
        x, y, w, h = rect
        mx, my, mw, mh = monitor
        bx = min(max(x + (w - self.width()) // 2, mx + 4),
                 mx + mw - self.width() - 4)
        by = y + h + 12
        if by + self.height() > my + mh - 4:
            by = y - self.height() - 12
        if by < my + 4:      # area fills the monitor: overlap the edge
            by = y + h - self.height() - 12
        self.move(bx, by)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(500)

    def _tick(self):
        secs = int(time.monotonic() - self.app._rec_started)
        self.label.setText(f"● {secs // 60}:{secs % 60:02d}")
        self.app.poll_recording()

    def stop(self):
        self._timer.stop()
        self.close()
        self.deleteLater()



def _tray_icon():
    """Theme camera icon if the desktop has one, else a drawn fallback."""
    for name in ("camera-photo", "applets-screenshooter", "screenshot"):
        icon = QIcon.fromTheme(name)
        if not icon.isNull():
            return icon
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#dfe3e8"))
    p.drawRoundedRect(4, 18, 56, 38, 6, 6)    # body
    p.drawRoundedRect(22, 10, 20, 10, 3, 3)   # top bump
    p.setBrush(QColor("#222429"))
    p.drawEllipse(22, 24, 20, 20)             # lens
    p.setBrush(QColor("#7ea6e8"))
    p.drawEllipse(27, 29, 10, 10)
    p.end()
    return QIcon(pm)


class _Bridge(QObject):
    """Marshals socket-thread commands onto the GUI thread."""
    command = pyqtSignal(str)


class App(QObject):
    def __init__(self):
        super().__init__()
        self.config = load_config()
        self.x = XInfo()
        self.overlay = None
        self.history = self._load_recent_history()  # [path], newest first
        self.popup = HistoryPopup(self)
        self._rec_rect = None
        self._rec_panel = None
        self._rec_frame = None
        self._rec_countdown = None
        self._rec_ring = None
        self._rec_stopbar = None
        self._rec_proc = None
        self._rec_path = None
        self._rec_started = 0.0
        self._rec_stopping = False
        self._encoder = None
        self.tray = None
        self._tray_menu = None
        self._setup_tray()
        _rects, self.primary = monitor_rects(self.x)
        self._bridge = _Bridge()
        self._bridge.command.connect(self.dispatch)
        # auto-reload bookkeeping: mtime of the source we are running, and
        # the newest mtime we have already tried (so a broken edit is not
        # retried until the file changes again).
        try:
            self._src_mtime = os.path.getmtime(SOURCE_PATH)
        except OSError:
            self._src_mtime = 0
        self._src_seen = self._src_mtime

    # -- command dispatch (GUI thread) --------------------------------------
    def dispatch(self, cmd):
        if cmd == "capture":
            self.start_capture()
        elif cmd == "cancel":
            self.cancel_capture()
        elif cmd == "full":
            self.capture_full_monitor()
        elif cmd == "toggle":
            self.toggle_popup()
        elif cmd == "record":
            self.start_record_select()
        elif cmd == "stop":
            self.stop_recording()
        elif cmd == "quit":
            QGuiApplication.quit()

    def _load_recent_history(self, limit=100):
        """Preload the newest existing captures from the save folder, so
        the history list survives daemon restarts (it is otherwise
        session-only). Paths only; thumbnails render on demand."""
        save_dir = self.config.get("save_dir") or SAVE_DIR
        try:
            names = [n for n in os.listdir(save_dir)
                     if (n.startswith("Screenshot_")
                         and n.lower().endswith((".png", ".jpg")))
                     or (n.startswith("Recording_")
                         and n.lower().endswith(".mp4"))]
        except OSError:
            return []
        paths = [os.path.join(save_dir, n) for n in names]
        paths.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        paths = paths[:limit]
        print(f"history preloaded: {len(paths)}", flush=True)
        return paths

    # -- tray icon ------------------------------------------------------------
    def _setup_tray(self, attempt=0):
        if self.tray is not None:
            return
        if not QSystemTrayIcon.isSystemTrayAvailable():
            # At autostart the panel may not be up yet; retry for a minute.
            if attempt < 12:
                QTimer.singleShot(5000,
                                  lambda: self._setup_tray(attempt + 1))
            return
        self.tray = QSystemTrayIcon(_tray_icon(), self)
        self.tray.setToolTip("Capture the Window")
        menu = QMenu()
        menu.aboutToShow.connect(lambda: self._refresh_tray_menu(menu))
        self._refresh_tray_menu(menu)
        self._tray_menu = menu     # keep a reference; Qt does not own it
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_popup()

    def toggle_popup(self):
        """Tray click: show the history list pinned (no auto-hide), or
        hide it if it is already pinned open. A popup that is merely
        counting down after a capture becomes pinned instead of hiding."""
        if self.overlay:
            return
        p = self.popup
        if p.isVisible() and p._pinned:
            p._pinned = False
            p.hide()
            return
        p._pinned = True
        p.refresh(self.history, self.primary)
        p._hide_timer.stop()
        p.raise_()
        p.activateWindow()

    def _refresh_tray_menu(self, menu):
        menu.clear()
        menu.addAction("撮影", lambda: self.dispatch("capture"))
        if self._rec_proc is not None:
            menu.addAction("録画を停止", self.stop_recording)
        else:
            menu.addAction("録画", lambda: self.dispatch("record"))
        menu.addAction("一覧の表示／非表示", self.toggle_popup)
        menu.addSeparator()
        menu.addAction("終了", QGuiApplication.quit)

    # -- recording --------------------------------------------------------------
    def set_record_audio(self, key):
        self.config["record_audio"] = key
        save_config(self.config)

    def start_record_select(self):
        if self.overlay or self._rec_proc or self._rec_panel:
            return
        self.popup.hide()
        time.sleep(0.08)
        rects, self.primary = monitor_rects(self.x)
        img = grab_screen(self.x, rects)
        wins = self.x.windows()
        self.overlay = Overlay(self, img, wins, rects, mode="record")
        self.overlay.show()

    def record_area_chosen(self, rect):
        x, y, w, h = rect
        w -= w % 2           # encoders want even dimensions
        h -= h % 2
        if w < 64 or h < 64:
            print("record area too small", flush=True)
            return
        self._rec_rect = (x, y, w, h)
        self._rec_frame = RecordFrame(self, self._rec_rect)
        self._rec_frame.show()
        self._rec_panel = RecordPanel(self, self._rec_rect)
        self._rec_panel.show()
        self._rec_panel.activateWindow()
        self._rec_panel.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def cancel_recording_setup(self):
        self._close_rec_ui()
        self._rec_rect = None

    def _close_rec_ui(self):
        for attr in ("_rec_panel", "_rec_frame", "_rec_countdown",
                     "_rec_ring", "_rec_stopbar"):
            w = getattr(self, attr, None)
            if w is not None:
                if attr in ("_rec_ring", "_rec_stopbar"):
                    w.stop()
                else:
                    w.close()
                    w.deleteLater()
                setattr(self, attr, None)

    def start_countdown(self):
        if self._rec_panel is not None:
            self._rec_panel.close()
            self._rec_panel.deleteLater()
            self._rec_panel = None
        self._rec_countdown = CountdownLabel(self, self._rec_rect)
        self._rec_countdown.show()
        self._count = 3
        QTimer.singleShot(1000, self._countdown_tick)

    def _countdown_tick(self):
        self._count -= 1
        if self._count <= 0:
            if self._rec_countdown is not None:
                self._rec_countdown.close()
                self._rec_countdown.deleteLater()
                self._rec_countdown = None
            self.begin_recording()
            return
        if self._rec_countdown is not None:
            self._rec_countdown.number = self._count
            self._rec_countdown.update()
        QTimer.singleShot(1000, self._countdown_tick)

    def _pulse_device(self, kind):
        try:
            out = subprocess.check_output(
                ["pactl", f"get-default-{kind}"], text=True,
                timeout=3).strip()
            return out or None
        except Exception:
            return None

    def _video_encoder(self):
        if self._encoder is None:
            self._encoder = "libx264"
            try:
                out = subprocess.check_output(
                    ["ffmpeg", "-hide_banner", "-encoders"], text=True,
                    timeout=5)
                if "h264_nvenc" in out:
                    self._encoder = "h264_nvenc"
            except Exception:
                pass
        return self._encoder

    def begin_recording(self):
        x, y, w, h = self._rec_rect
        save_dir = self.config.get("save_dir") or SAVE_DIR
        os.makedirs(save_dir, exist_ok=True)
        name = datetime.now().strftime("Recording_%Y-%m-%d_%H-%M-%S.mp4")
        path = os.path.join(save_dir, name)
        n = 1
        while os.path.exists(path):
            n += 1
            path = os.path.join(
                save_dir, name.replace(".mp4", f"_{n}.mp4"))
        display = os.environ.get("DISPLAY", ":0").split("+")[0]
        if "." not in display:
            display += ".0"
        cmd = ["ffmpeg", "-y",
               "-f", "x11grab", "-framerate", "30",
               "-video_size", f"{w}x{h}",
               "-i", f"{display}+{x},{y}"]
        audio = self.config.get("record_audio", "pc")
        sources = []
        if audio in ("pc", "both"):
            sink = self._pulse_device("sink")
            if sink:
                sources.append(sink + ".monitor")
        if audio in ("mic", "both"):
            src = self._pulse_device("source")
            if src and not src.endswith(".monitor"):
                sources.append(src)
        for dev in sources:
            cmd += ["-f", "pulse", "-i", dev]
        cmd += ["-map", "0:v"]
        if len(sources) == 1:
            cmd += ["-map", "1:a"]
        elif len(sources) == 2:
            cmd += ["-filter_complex",
                    "[1:a][2:a]amix=inputs=2:duration=longest[a]",
                    "-map", "[a]"]
        if self._video_encoder() == "h264_nvenc":
            cmd += ["-c:v", "h264_nvenc", "-preset", "p5", "-cq", "23"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "20"]
        cmd += ["-pix_fmt", "yuv420p", "-r", "30"]
        if sources:
            cmd += ["-c:a", "aac", "-b:a", "160k"]
        cmd += ["-movflags", "+faststart", path]
        log = open(os.path.join(APP_DIR, "record.log"), "ab")
        try:
            self._rec_proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=log,
                stderr=subprocess.STDOUT)
        except Exception as e:
            print("recording failed to start:", e, flush=True)
            self._close_rec_ui()
            self._rec_rect = None
            return
        self._rec_path = path
        self._rec_started = time.monotonic()
        self._rec_stopping = False
        print("recording started", path, "audio:", audio, flush=True)
        rects, _primary = monitor_rects(self.x)
        cx, cy = x + w // 2, y + h // 2
        monitor = next((r for r in rects
                        if r[0] <= cx < r[0] + r[2]
                        and r[1] <= cy < r[1] + r[3]), self.primary)
        self._rec_ring = CursorRing(self, self._rec_rect)
        self._rec_stopbar = StopBar(self, self._rec_rect, monitor)
        self._rec_stopbar.show()
        # safety net: never record for more than two hours
        token = self._rec_started
        QTimer.singleShot(
            2 * 3600 * 1000,
            lambda: self._rec_started == token and self.stop_recording())

    def poll_recording(self):
        if self._rec_proc is not None and \
                self._rec_proc.poll() is not None and \
                not self._rec_stopping:
            print("recording process exited early, rc =",
                  self._rec_proc.returncode, flush=True)
            self._finish_recording()

    def stop_recording(self):
        if self._rec_proc is None or self._rec_stopping:
            return
        self._rec_stopping = True
        try:
            self._rec_proc.stdin.write(b"q")
            self._rec_proc.stdin.flush()
        except Exception:
            self._rec_proc.terminate()
        deadline = time.monotonic() + 8
        QTimer.singleShot(200, lambda: self._wait_rec_exit(deadline))

    def _wait_rec_exit(self, deadline):
        if self._rec_proc is None:
            return
        if self._rec_proc.poll() is not None:
            self._finish_recording()
        elif time.monotonic() > deadline:
            self._rec_proc.kill()
            self._finish_recording()
        else:
            QTimer.singleShot(200, lambda: self._wait_rec_exit(deadline))

    def _finish_recording(self):
        path = self._rec_path
        self._rec_proc = None
        self._rec_path = None
        self._rec_rect = None
        self._close_rec_ui()
        if path and os.path.exists(path) and os.path.getsize(path) > 0:
            video_poster(path)
            self.history.insert(0, path)
            del self.history[200:]
            self.popup.refresh(self.history, self.primary)
            print("saved", path, flush=True)
        else:
            print("recording produced no file", flush=True)

    # -- capture entry points -------------------------------------------------
    def start_capture(self):
        if self.overlay:
            return
        self.popup.hide()
        time.sleep(0.08)  # let the popup disappear before freezing the frame
        rects, self.primary = monitor_rects(self.x)
        img = grab_screen(self.x, rects)
        wins = self.x.windows()
        self.overlay = Overlay(self, img, wins, rects)
        self.overlay.show()

    def cancel_capture(self):
        if self.overlay:
            self.overlay.close_cancel()

    def capture_full_monitor(self):
        self.popup.hide()
        time.sleep(0.08)
        px, py = self.x.pointer()
        rects, self.primary = monitor_rects(self.x)
        target = None
        for r in rects:
            if r[0] <= px < r[0] + r[2] and r[1] <= py < r[1] + r[3]:
                target = r
                break
        if not target:
            target = self.primary
        img = grab_screen(self.x, rects)
        sub = img.copy(QRect(target[0], target[1], target[2], target[3]))
        self.save_capture(QPixmap.fromImage(sub))

    def save_capture(self, pixmap):
        save_dir = self.config.get("save_dir") or SAVE_DIR
        jpeg = fmt_is_jpeg(self.config)
        ext = "jpg" if jpeg else "png"
        os.makedirs(save_dir, exist_ok=True)
        name = datetime.now().strftime(f"Screenshot_%Y-%m-%d_%H-%M-%S.{ext}")
        path = os.path.join(save_dir, name)
        n = 1
        while os.path.exists(path):
            n += 1
            path = os.path.join(save_dir, name.replace(f".{ext}", f"_{n}.{ext}"))
        if jpeg:
            pixmap.save(path, "JPG", 95)
        else:
            pixmap.save(path, "PNG")
        copy_pixmap_to_clipboard(pixmap)
        self.history.insert(0, path)
        del self.history[200:]
        self.popup.refresh(self.history, self.primary)
        print("saved", path, flush=True)

    # -- auto-reload -----------------------------------------------------------
    def _source_changed(self):
        """True when the source file changed AND the new version compiles."""
        try:
            mt = os.path.getmtime(SOURCE_PATH)
        except OSError:
            return False
        if mt == self._src_seen:
            return False
        self._src_seen = mt
        try:
            py_compile.compile(SOURCE_PATH, doraise=True)
        except Exception:
            print("capture-the-window: edited source does not compile; "
                  "keeping the running version", flush=True)
            return False
        return True

    def _reload_with(self, cmd):
        print("capture-the-window: reloading on edited source", flush=True)
        os.environ["KAZUSNAP_PENDING_CMD"] = cmd
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable,
                 [sys.executable, SOURCE_PATH, "daemon"])

    # -- socket server (blocking thread, like the original) ---------------------
    def serve(self):
        os.makedirs(APP_DIR, exist_ok=True)
        if os.path.exists(SOCK_PATH):
            os.unlink(SOCK_PATH)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(SOCK_PATH)
        srv.listen(8)
        print("capture-the-window daemon ready", SOCK_PATH, flush=True)
        while True:
            conn, _ = srv.accept()
            try:
                cmd = conn.recv(256).decode().strip()
            except Exception:
                cmd = ""
            conn.close()
            if cmd in ("capture", "full", "toggle", "record") and \
                    self._source_changed():
                self._reload_with(cmd)   # never returns
            elif cmd in ("capture", "cancel", "full", "quit", "toggle",
                         "record", "stop"):
                self._bridge.command.emit(cmd)


def send(cmd):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect(SOCK_PATH)
        s.sendall(cmd.encode())
        s.close()
        return True
    except OSError:
        return False


def ensure_daemon():
    if send("ping"):
        return True
    # ping is not a real command; the daemon ignores unknown lines, so a
    # successful connect is enough. If unreachable, spawn the daemon:
    log = open(os.path.join(APP_DIR, "daemon.log"), "ab")
    subprocess.Popen([sys.executable, SOURCE_PATH, "daemon"],
                     stdout=log, stderr=subprocess.STDOUT,
                     start_new_session=True)
    for _ in range(50):
        time.sleep(0.1)
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1)
            s.connect(SOCK_PATH)
            s.close()
            return True
        except OSError:
            continue
    return False


def _migrate_old_config():
    """One-time carry-over of config.json from the pre-rename data dir."""
    try:
        new_cfg = os.path.join(APP_DIR, "config.json")
        old_cfg = os.path.join(OLD_APP_DIR, "config.json")
        if not os.path.exists(new_cfg) and os.path.exists(old_cfg):
            import shutil
            shutil.copy2(old_cfg, new_cfg)
    except Exception:
        pass


def main():
    os.makedirs(APP_DIR, exist_ok=True)
    _migrate_old_config()
    if len(sys.argv) >= 2 and sys.argv[1] == "daemon":
        qtapp = QApplication(sys.argv)
        qtapp.setQuitOnLastWindowClosed(False)
        app = App()
        t = threading.Thread(target=app.serve, daemon=True)
        t.start()
        # A command that arrived while this daemon was being re-exec'd
        # (auto-reload) is handed over through the environment.
        pending = os.environ.pop("KAZUSNAP_PENDING_CMD", "")
        if pending in ("capture", "full", "cancel", "toggle", "record"):
            QTimer.singleShot(100, lambda c=pending: app.dispatch(c))
        sys.exit(qtapp.exec())
    cmd = sys.argv[1] if len(sys.argv) >= 2 else "capture"
    if cmd in ("capture", "full", "quit", "cancel", "toggle",
               "record", "stop"):
        if not ensure_daemon():
            print("daemon failed to start", file=sys.stderr)
            sys.exit(1)
        send(cmd)
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
