#!/usr/bin/env python3
"""
VibePlayer - a sleek dark video player and clip trimmer.

Stack : PyQt6 (UI) + python-vlc (playback) + FFmpeg (thumbnails + H.264 export)
Needs : VLC desktop app installed (same bitness as Python), FFmpeg on PATH.

    pip install PyQt6 python-vlc

Home screen
    Opens first. Browse the clips you exported ("Your edits") and recently opened
    videos, search them, drop a video onto the window or press "New edit".

Editor
    Drag the orange handles on the timeline to choose where the clip starts and
    ends, then "Export clip" saves just that section as an H.264 MP4 into your
    library folder (Videos/VibePlayer by default). The sliders button next to
    Export picks quality (or a max file size), frame shape (9:16 / 1:1) and mute.

Keys (editor)
    Space  play / pause        Left / Right  seek -/+ 5 s
    , / .  step one frame      I / O         set start / end at the playhead
    L      loop selection      Up / Down     volume
    M      mute                F / Esc       fullscreen
    E      export              H / F1        all shortcuts
    S      screenshot          N / P         next / previous video in folder
    [ / ]  slower / faster     0 - 9         jump to 0% - 90%

Mouse (on the video)
    Click play / pause, double-click fullscreen, wheel volume, right-click menu
    (audio track, subtitles, screenshot).

Notes
    Playback uses software decoding by default. Hardware decoding can run out of
    frame buffers on HEVC video when seeking a lot ("get_buffer() failed").
    Set the environment variable VIBEPLAYER_HW=1 to turn hardware decoding back on.
"""

import base64
import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path


def _app_dir() -> Path:
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    return base / "VibePlayer"


APP_DIR = _app_dir()
LOG_FILE = APP_DIR / "error.log"
THUMB_DIR = APP_DIR / "thumbs"
SETTINGS_FILE = APP_DIR / "settings.json"

# Windowed builds (PyInstaller --noconsole) have no stdout/stderr; some libraries
# crash if they try to write to them, so give them a harmless sink.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")


def report_fatal(title: str, text: str):
    """Show startup/runtime errors even when there is no console window."""
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        LOG_FILE.write_text(text, encoding="utf-8")
    except OSError:
        pass
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0, f"{text[-1500:]}\n\n(Saved to {LOG_FILE})", title, 0x10)
            return
        except Exception:
            pass
    print(f"{title}\n{text}", file=sys.stderr)


def _excepthook(exc_type, exc, tb):
    import traceback
    report_fatal("VibePlayer error", "".join(traceback.format_exception(exc_type, exc, tb)))


sys.excepthook = _excepthook

# python-vlc embeds via X11 on Linux, so force Qt onto XCB (works under XWayland).
if sys.platform.startswith("linux"):
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")

# Packaged apps often can't find VLC through the registry, so point python-vlc at it.
if sys.platform.startswith("win") and "PYTHON_VLC_LIB_PATH" not in os.environ:
    for base in (
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs"),
    ):
        dll = os.path.join(base, "VideoLAN", "VLC", "libvlc.dll")
        if os.path.isfile(dll):
            os.environ["PYTHON_VLC_LIB_PATH"] = dll
            os.environ.setdefault("PYTHON_VLC_MODULE_PATH",
                                  os.path.join(base, "VideoLAN", "VLC", "plugins"))
            try:
                os.add_dll_directory(os.path.dirname(dll))
            except (AttributeError, OSError):
                pass
            break

try:
    import vlc
except Exception as exc:  # pragma: no cover
    report_fatal(
        "VibePlayer - VLC not found",
        "Could not load python-vlc / libVLC.\n\n"
        "Install the VLC desktop app (videolan.org) and make sure it matches "
        "your Python's bitness (64-bit Python needs 64-bit VLC).\n\n"
        f"Details: {exc}",
    )
    sys.exit(1)

from PyQt6.QtCore import (
    QEvent, QFile, QKeyCombination, QPropertyAnimation, QRect, QMimeData, QObject, QPoint, QPointF, QProcess, QRectF, Qt, QTimer, QUrl, pyqtSignal,
)
from PyQt6.QtGui import (
    QDrag, QKeySequence, QShortcut, QColor, QDesktopServices, QFont, QIcon, QLinearGradient, QPainter,
    QImage, QPainterPath, QPen, QPixmap, QRadialGradient, QRegion, QTransform,
)
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QColorDialog, QListView, QTreeView, QRubberBand, QButtonGroup, QComboBox, QDialog, QGridLayout, QInputDialog, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QDoubleSpinBox, QLineEdit, QMainWindow, QMenu, QMessageBox, QProgressBar, QPushButton,
    QScrollArea, QSlider, QStackedWidget, QStyle, QVBoxLayout, QWidget,
)

VIDEO_EXTS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".wmv", ".flv",
    ".mpg", ".mpeg", ".ts", ".m2ts", ".3gp", ".ogv",
}
THUMB_COUNT = 32
APP_ID = "VibePlayer.App"

# Export presets: ("crf", n) = constant quality, ("size", MB) = aim for a max file size
QUALITY = [
    ("High quality", ("crf", 18)),
    ("Balanced", ("crf", 23)),
    ("Small file", ("crf", 28)),
    ("Max 10 MB", ("size", 10)),
    ("Max 25 MB", ("size", 25)),
]
FRAMES = [("Original", None), ("Vertical 9:16", "9:16"), ("Square 1:1", "1:1")]
RATES = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0]

BG = "#0c0b0d"
PANEL = "#131114"
SURFACE = "#1b181c"
BORDER = "#2b262b"
TEXT = "#f1ece8"
MUTED = "#9a928f"
DIM = "#5f5856"
ACCENT = QColor("#ff6a00")
ACCENT_HI = QColor("#ff9a3d")
ACCENT_LO = QColor("#ff4a00")
THEME = QColor("#ff6a00")
KEEP = ("#c62f22", "#e03c2e", "#ff8a7a")          # delete / danger reds stay red


def T(hex_color: str, alpha=None) -> QColor:
    """A design colour, shifted to the chosen theme colour."""
    c = QColor(hex_color)
    if THEME.name() != "#ff6a00" and hex_color.lower() not in KEEP:
        h, sat, val, _a = c.getHsv()
        th, ts, tv, _a = THEME.getHsv()
        if sat > 120 and 0 <= h <= 45 and val > 150:          # accent shades
            c.setHsv(th, sat * ts // 255, val * tv // 255)
        elif val < 235:                                       # backgrounds, borders, greys
            c.setHsv(th, max(sat, 90 if val < 90 else 30) * ts // 255, val)
        elif sat > 5:                                         # pale tints
            c.setHsv(th, sat * ts // 255, val)
    if alpha is not None:
        c.setAlpha(alpha)
    return c


STYLE = f"""
* {{ font-family: "Segoe UI Variable Text", "Segoe UI", "SF Pro Text", "Inter", "Ubuntu", sans-serif; }}
QMainWindow, QStackedWidget, QWidget#root, QWidget#home {{ background: {BG}; }}
QWidget#topbar {{ background: {BG}; }}
QWidget#bottom {{ background: {PANEL}; border-top: 1px solid {BORDER}; }}
QLabel {{ color: {MUTED}; font-size: 12px; }}
QLabel#brand {{ color: {MUTED}; font-size: 11px; font-weight: 700; }}
QLabel#title {{ color: {TEXT}; font-size: 13px; font-weight: 600; }}
QLabel#h1 {{ color: {TEXT}; font-size: 24px; font-weight: 700; }}
QLabel#sub {{ color: {MUTED}; font-size: 13px; }}
QLabel#path {{ color: {DIM}; font-size: 12px; }}
QLabel#empty {{ color: {DIM}; font-size: 14px; }}
QLabel#time {{ font-size: 13px; }}
QLabel#clip {{ color: #ffc9a3; font-size: 12px; font-weight: 600; }}
QFrame#divider {{ background: {BORDER}; min-width: 1px; max-width: 1px; min-height: 22px; max-height: 22px; }}

QPushButton {{
    background: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER};
    border-radius: 9px; padding: 8px 16px; font-size: 13px;
}}
QPushButton:hover {{ background: #251f24; border-color: #3f373c; }}
QPushButton:pressed {{ background: #0f0d10; }}
QPushButton:disabled {{ color: {DIM}; background: #151215; border-color: #1e191e; }}
QPushButton#export, QPushButton#primary {{
    border: none; color: white; font-weight: 600; padding: 9px 20px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #ff8c00, stop:1 #ff4a00);
}}
QPushButton#export:hover, QPushButton#primary:hover {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #ffa033, stop:1 #ff5a14);
}}
QPushButton#export:disabled {{ background: #2b1a10; color: #8f6040; }}
QPushButton#tab {{
    background: transparent; border: none; color: {MUTED};
    padding: 8px 16px; font-weight: 600; border-radius: 9px;
}}
QPushButton#tab:hover {{ color: {TEXT}; }}
QPushButton#tab:checked {{ background: {SURFACE}; color: {TEXT}; }}
QPushButton#link {{
    background: transparent; border: none; color: {MUTED}; padding: 6px 10px; font-size: 12px;
}}
QPushButton#link:hover {{ color: {TEXT}; background: {SURFACE}; }}

QLineEdit {{
    background: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER};
    border-radius: 9px; padding: 7px 12px; font-size: 13px; selection-background-color: #ff6a00;
}}
QLineEdit:focus {{ border-color: #ff6a00; }}
QPushButton#speed {{
    background: transparent; border: 1px solid {BORDER}; color: {TEXT};
    padding: 6px 8px; min-width: 38px; font-weight: 600; font-size: 12px;
}}
QPushButton#speed:hover {{ background: #251f24; border-color: #3f373c; }}

QSlider::groove:horizontal {{ height: 4px; background: #2f292f; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: #ff6a00; border-radius: 2px; }}
QSlider::handle:horizontal {{
    background: #ffffff; width: 12px; height: 12px; margin: -4px 0; border-radius: 6px;
}}
QSlider::handle:horizontal:hover {{ background: #ffd9bd; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }}

QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QWidget#gridhost {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #352f35; border-radius: 4px; min-height: 40px; }}
QScrollBar::handle:vertical:hover {{ background: #4a4248; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}

QProgressBar {{ background: #1e191e; border: none; border-radius: 3px; color: transparent; }}
QProgressBar::chunk {{ background: #ff6a00; border-radius: 3px; }}
QMessageBox {{ background: {PANEL}; }}
QMessageBox QLabel {{ color: {TEXT}; font-size: 13px; }}
QMenu {{ background: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER}; border-radius: 10px; padding: 6px; }}
QMenu::item {{ padding: 8px 24px 8px 34px; border-radius: 6px; }}
QMenu::item:selected {{ background: #3a2012; }}
QMenu::item:disabled {{ color: {DIM}; font-size: 11px; font-weight: 700; padding-top: 6px; padding-bottom: 4px; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 5px 8px; }}
QMenu::indicator {{ width: 8px; height: 8px; left: 13px; border-radius: 4px; }}
QMenu::indicator:checked {{ background: #ff6a00; }}
QMenu::indicator:unchecked {{ background: transparent; }}
QToolTip {{ background: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER}; padding: 4px 8px; }}
"""


STYLE += """
QDialog { background: #131114; }
QDialog QLabel { font-size: 13px; }
QDialog QLabel#head { color: #f1ece8; font-size: 18px; font-weight: 700; }
QPushButton#key { color: #ffc9a3; background: #1b181c; border: 1px solid #2b262b; border-radius: 6px; padding: 5px 9px; }
QPushButton#key:hover { border-color: #ff6a00; }
QLabel#key { color: #ffc9a3; background: #1b181c; border: 1px solid #2b262b; border-radius: 6px; padding: 3px 9px; }
QComboBox { background: #1b181c; color: #f1ece8; border: 1px solid #2b262b; border-radius: 9px; padding: 7px 12px; }
QComboBox QAbstractItemView { background: #1b181c; color: #f1ece8; selection-background-color: #3a2012; }
QDoubleSpinBox { background: #1b181c; color: #f1ece8; border: 1px solid #2b262b; border-radius: 9px; padding: 7px 12px; }
QPushButton#danger { background: #c62f22; border: none; color: white; font-weight: 600; }
QPushButton#danger:hover { background: #e03c2e; }
"""

FORMATS = [  # label, extension, codec
    ("MP4 (H.264) - plays everywhere", "mp4", "h264"), ("MP4 (H.265) - smaller", "mp4", "h265"),
    ("MOV (H.264)", "mov", "h264"), ("MKV (H.264)", "mkv", "h264"), ("WebM (VP9)", "webm", "vp9"),
    ("GIF - no sound", "gif", "gif"), ("MP3 - audio only", "mp3", "mp3"),
    ("M4A - audio only", "m4a", "m4a"), ("WAV - audio only", "wav", "wav"),
]
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.webp *.bmp);;All files (*)"
MIX_MODES = ["Mix with original sound", "Replace original sound", "Keep as a separate track"]
AUDIO_FILTER = "Audio (*.mp3 *.m4a *.aac *.wav *.flac *.ogg *.opus);;All files (*)"
SHORTCUTS = [
    ("Space", "Play or pause"), ("Left or Right", "Back or forward 5 s"), (", or .", "Step one frame"),
    ("0 - 9", "Jump to 0% - 90%"), ("I or O", "Set clip start or end"), ("L", "Loop the clip"),
    ("E", "Export"), ("Up or Down, wheel", "Volume"), ("M", "Mute"), ("[ or ]", "Slower or faster"),
    ("F, double-click", "Fullscreen"), ("Esc", "Leave fullscreen or editor"), ("S", "Screenshot"),
    ("N or P", "Next or previous video"), ("Right-click video", "Tracks and more"), ("F2", "Rename selected clip"), ("Del", "Remove selected image layer"), ("H or F1", "This list"),
]


def ask(parent, title, text, buttons, pixmap=None) -> int:
    """Dark dialog. buttons = [(label, objectName)]. Returns the index clicked, or -1."""
    d = QDialog(parent)
    d.setWindowTitle(title)
    d.setMinimumWidth(420)
    lay = QVBoxLayout(d)
    lay.setContentsMargins(22, 20, 22, 18)
    lay.setSpacing(12)
    if pixmap is not None:
        pic = QLabel()
        pic.setPixmap(pixmap.scaledToWidth(376, Qt.TransformationMode.SmoothTransformation))
        lay.addWidget(pic)
    head, body = QLabel(title), QLabel(text)
    head.setObjectName("head")
    body.setWordWrap(True)
    lay.addWidget(head)
    lay.addWidget(body)
    row = QHBoxLayout()
    row.addStretch(1)
    result = [-1]
    for i, (label, name) in enumerate(buttons):
        b = QPushButton(label)
        b.setObjectName(name)
        b.setAutoDefault(False)
        b.clicked.connect(lambda _c=False, i=i: (result.__setitem__(0, i), d.accept()))
        row.addWidget(b)
    lay.addLayout(row)
    d.exec()
    return result[0]


# Editor actions you can give another key: (id, label, default key)
ACTIONS = [
    ("play", "Play or pause", "Space"), ("back", "Back 5 s", "Left"), ("fwd", "Forward 5 s", "Right"),
    ("vol_up", "Volume up", "Up"), ("vol_down", "Volume down", "Down"), ("mute", "Mute", "M"),
    ("fullscreen", "Fullscreen", "F"), ("leave", "Leave fullscreen or editor", "Esc"),
    ("frame_back", "Step one frame back", ","), ("frame_fwd", "Step one frame forward", "."),
    ("mark_in", "Set clip start", "I"), ("mark_out", "Set clip end", "O"), ("loop", "Loop the clip", "L"),
    ("export", "Export", "E"), ("shot", "Screenshot", "S"),
    ("next", "Next video", "N"), ("prev", "Previous video", "P"),
    ("slower", "Slower", "["), ("faster", "Faster", "]"),
    ("del_layer", "Remove selected image layer", "Del"),
]
RESERVED = {"H", "F1", "?", "Shift+?", "F2"} | {str(n) for n in range(10)}
KEYS: dict = {}


def _norm(seq: str) -> str:
    return QKeySequence(seq).toString()


def load_keys(saved=None):
    """Defaults first, then whatever the person changed."""
    KEYS.clear()
    KEYS.update({a: _norm(d) for a, _l, d in ACTIONS})
    for a, s in (saved or {}).items():
        if a in KEYS and isinstance(s, str) and s and _norm(s) not in RESERVED:
            KEYS[a] = _norm(s)


def key_of(e) -> str:
    """The key (with Ctrl/Alt/Shift) of a key event as text, or '' for a bare modifier."""
    if e.key() in (Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta,
                   Qt.Key.Key_AltGr, Qt.Key.Key_unknown):
        return ""
    mods = e.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
    return QKeySequence(QKeyCombination(mods, Qt.Key(e.key()))).toString()


def key_label(a: str) -> str:
    return KEYS.get(a, "")


class KeyButton(QPushButton):
    """Click it, then press the key you want."""
    picked = pyqtSignal(str)

    def __init__(self, text):
        super().__init__(text)
        self.setObjectName("key")
        self.setMinimumWidth(96)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.waiting, self.shown = False, text
        self.clicked.connect(self._arm)

    def _arm(self):
        self.waiting = True
        self.setText("Press a key...")
        self.setFocus()

    def show_key(self, text):
        self.waiting, self.shown = False, text
        self.setText(text)

    def focusOutEvent(self, e):
        if self.waiting:
            self.show_key(self.shown)
        super().focusOutEvent(e)

    def keyPressEvent(self, e):
        if not self.waiting:
            return super().keyPressEvent(e)
        s = key_of(e)
        if s:
            self.picked.emit(s)
        e.accept()


def show_shortcuts(parent):
    settings = getattr(parent, "settings", None)
    d = QDialog(parent)
    d.setWindowTitle("Keyboard shortcuts")
    g = QGridLayout(d)
    g.setContentsMargins(22, 20, 22, 20)
    g.setHorizontalSpacing(14)
    g.setVerticalSpacing(7)
    head = QLabel("Keyboard shortcuts")
    head.setObjectName("head")
    g.addWidget(head, 0, 0, 1, 4)
    g.addWidget(QLabel("Click a key, then press the one you want instead."), 1, 0, 1, 4)
    buttons = {}
    msg = QLabel("")
    half = (len(ACTIONS) + 1) // 2

    def save():
        if settings is not None:
            settings.data["keys"] = {a: s for a, s in KEYS.items()
                                     if s != _norm(next(x[2] for x in ACTIONS if x[0] == a))}
            settings.save()

    def pick(action, seq):
        seq = _norm(seq)
        if seq in RESERVED:
            msg.setText(f"{seq} is reserved for something else - try another key.")
            buttons[action].show_key(KEYS[action])
            return
        other = next((a for a, s in KEYS.items() if s == seq and a != action), None)
        if other:                                     # swap, so nothing is left without a key
            KEYS[other] = KEYS[action]
            buttons[other].show_key(KEYS[other])
            msg.setText(f"Swapped with \"{next(l for a, l, _d in ACTIONS if a == other)}\".")
        else:
            msg.setText("")
        KEYS[action] = seq
        buttons[action].show_key(seq)
        save()

    for i, (a, label, _d) in enumerate(ACTIONS):
        b = KeyButton(KEYS[a])
        b.picked.connect(lambda s, a=a: pick(a, s))
        buttons[a] = b
        g.addWidget(b, i % half + 2, i // half * 2)
        g.addWidget(QLabel(label), i % half + 2, i // half * 2 + 1)
    row = half + 2
    fixed = QLabel("Fixed:  0 - 9 jump to 0% - 90%   |   H or F1 this list   |   F2 rename (library)   |   "
                   "double-click video = fullscreen   |   right-click video = tracks")
    fixed.setStyleSheet(f"color: {MUTED}; font-size: 12px;")
    fixed.setWordWrap(True)
    g.addWidget(fixed, row, 0, 1, 4)
    g.addWidget(msg, row + 1, 0, 1, 4)
    bottom = QHBoxLayout()
    reset = QPushButton("Reset to defaults")
    reset.setObjectName("link")

    def do_reset():
        load_keys(None)
        for a, b in buttons.items():
            b.show_key(KEYS[a])
        msg.setText("Back to the default keys.")
        save()
    reset.clicked.connect(do_reset)
    done = QPushButton("Done")
    done.setObjectName("primary")
    done.setAutoDefault(False)
    done.clicked.connect(d.accept)
    bottom.addWidget(reset)
    bottom.addStretch(1)
    bottom.addWidget(done)
    g.addLayout(bottom, row + 2, 0, 1, 4)
    d.exec()
    refresh = getattr(parent.window(), "_refresh_key_hints", None)
    if refresh:
        refresh()


def fmt_tc(ms: int) -> str:
    m, t = divmod(max(0, int(ms)) // 100, 600)
    return f"{m}:{t // 10:02d}.{t % 10}"


STYLE += """
QTreeView, QListView { background: #1b181c; color: #f1ece8; border: 1px solid #2b262b; }
QHeaderView::section { background: #131114; color: #f1ece8; border: none; padding: 4px; }
"""

ACCENTS = {"Orange": "#ff6a00", "Red": "#e5383b", "Pink": "#e8488a", "Purple": "#8b5cf6",
           "Blue": "#2f81f7", "Teal": "#14b8a6", "Green": "#3fb950"}


def apply_accent(value: str):
    """Retint the whole interface: backgrounds, borders, buttons and painted widgets."""
    c = QColor(value)
    if not c.isValid():
        c = QColor("#ff6a00")
    THEME.setRgb(c.rgb())
    for target, source in ((ACCENT, c), (ACCENT_HI, c.lighter(125)), (ACCENT_LO, c.darker(118))):
        target.setRgb(source.rgb())
    css = re.sub(r"#[0-9a-fA-F]{6}\b", lambda m: T(m[0]).name(), STYLE)
    css = re.sub(r"rgba\(\s*255,\s*1\d\d,\s*\d{1,2},",
                 f"rgba({c.red()}, {c.green()}, {c.blue()},", css) if c.name() != "#ff6a00" else css
    QApplication.instance().setStyleSheet(css)


# ----------------------------------------------------------------- utilities
def fmt_time(ms: int) -> str:
    ms = max(0, int(ms))
    s = ms // 1000
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def open_folder(folder: Path) -> bool:
    """Open a folder in the system file manager. Returns False if that failed."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    try:
        if sys.platform.startswith("win"):
            os.startfile(os.path.normpath(str(folder)))      # most reliable on Windows
            return True
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
            return True
    except OSError:
        pass
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


_FFMPEG: list = []


def find_ffmpeg():
    """ffmpeg on PATH, or where winget puts it (a fresh install isn't on PATH until a new sign-in)."""
    if _FFMPEG:
        return _FFMPEG[0]
    found = shutil.which("ffmpeg")
    if not found:
        spots = []
        local = os.environ.get("LOCALAPPDATA")
        if local:
            winget = Path(local) / "Microsoft" / "WinGet"
            spots.append(winget / "Links" / "ffmpeg.exe")
            try:
                spots += sorted((winget / "Packages").glob("Gyan.FFmpeg*/ffmpeg-*/bin/ffmpeg.exe"),
                                reverse=True)
            except OSError:
                pass
        for var in ("ProgramFiles", "ProgramFiles(x86)"):
            if os.environ.get(var):
                spots.append(Path(os.environ[var]) / "ffmpeg" / "bin" / "ffmpeg.exe")
        found = next((str(p) for p in spots if p.is_file()), None)
    if found:
        _FFMPEG.append(found)
    return found


def reveal_in_folder(path: Path) -> bool:
    """Open the file manager with `path` selected (or just its folder)."""
    if not path.exists():
        return open_folder(path.parent)
    try:
        if sys.platform.startswith("win"):
            # Explorer wants /select,"full path" with quotes around the path only.
            subprocess.Popen(f'explorer /select,"{os.path.normpath(str(path))}"')
            return True
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
            return True
    except OSError:
        pass
    return open_folder(path.parent)


def _warn_cannot_open(parent, target: Path):
    QMessageBox.warning(
        parent, "Could not open folder",
        f"VibePlayer could not open this location:\n\n{target}\n\n"
        "Check that the folder exists and that you have access to it. "
        "You can pick a different one with \"Change folder\".",
    )


def open_folder_or_warn(parent, folder: Path):
    if not open_folder(folder):
        _warn_cannot_open(parent, folder)


def reveal_or_warn(parent, path: Path):
    if not reveal_in_folder(path):
        _warn_cannot_open(parent, path.parent)


def unique_path(p: Path) -> Path:
    if not p.exists():
        return p
    i = 2
    while True:
        cand = p.with_name(f"{p.stem}_{i}{p.suffix}")
        if not cand.exists():
            return cand
        i += 1


def copy_file_to_clipboard(path: Path):
    """Put the file on the clipboard so it can be pasted into chats / Explorer."""
    md = QMimeData()
    md.setUrls([QUrl.fromLocalFile(str(path))])
    QApplication.clipboard().setMimeData(md)


def make_vlc_instance():
    args = ["--quiet", "--no-video-title-show", "--no-osd", "--no-snapshot-preview"]
    if os.environ.get("VIBEPLAYER_HW") != "1" and os.environ.get("DARKPLAYER_HW") != "1":
        args.append("--avcodec-hw=none")
    try:
        inst = vlc.Instance(args)
    except Exception:
        inst = None
    return inst or vlc.Instance()


def thumb_key(path: Path):
    try:
        st = path.stat()
    except OSError:
        return None
    raw = f"{path}|{st.st_mtime_ns}|{st.st_size}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:20]


# ------------------------------------------------------------------ settings
class Settings:
    def __init__(self):
        self.data = {
            "library_dir": str(Path.home() / "Videos" / "VibePlayer"),
            "last_dir": str(Path.home()),
            "recent": [],
            "exports": [],
            "meta": {},
            "volume": 80,
            "export": {"quality": 1, "frame": 0, "mute": False},
        }
        src = SETTINGS_FILE
        if not src.exists():                       # carry over settings from "Dark Player"
            old = APP_DIR.parent / "DarkPlayer" / "settings.json"
            if old.exists():
                src = old
        try:
            loaded = json.loads(src.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, ValueError):
            pass
        if not self.data.get("darkplayer_moved"):
            self._leave_dark_player()
        self.ensure_dirs()

    def _leave_dark_player(self):
        """One time: save new clips to a VibePlayer folder; old clips stay listed."""
        old = Path(self.data["library_dir"])
        if old.name.lower().replace(" ", "").replace("_", "") == "darkplayer":
            try:
                clips = [str(f) for f in old.iterdir()
                         if f.is_file() and f.suffix.lower() in VIDEO_EXTS]
            except OSError:
                clips = []
            new = str(old.parent / "VibePlayer")
            self.data["exports"] = list(dict.fromkeys(self.data["exports"] + clips))
            self.data["library_dir"] = new
            if self.data["last_dir"] == str(old):
                self.data["last_dir"] = new
        self.data["darkplayer_moved"] = True
        self.save()

    def save(self):
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        except OSError:
            pass

    @property
    def library_dir(self) -> Path:
        return Path(self.data["library_dir"])

    @library_dir.setter
    def library_dir(self, p: Path):
        self.data["library_dir"] = str(p)
        self.save()
        self.ensure_dirs()

    @property
    def shots_dir(self) -> Path:
        custom = self.data.get("shots_dir")
        return Path(custom) if custom else self.library_dir / "Screenshots"

    @shots_dir.setter
    def shots_dir(self, p: Path):
        self.data["shots_dir"] = str(p)
        self.save()
        self.ensure_dirs()

    def ensure_dirs(self):
        """Make the library and screenshots folders if they don't exist (first run, or deleted)."""
        for d in (self.library_dir, self.shots_dir):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass

    def folder_renamed(self, old: str, new: str):
        """A library folder was renamed: keep every saved path that points into it."""
        def fix(x):
            if isinstance(x, str) and (x == old or x.startswith(old + os.sep)):
                return new + x[len(old):]
            return x
        for key in ("exports", "recent", "hidden", "folders", "collapsed", "folder_order"):
            if isinstance(self.data.get(key), list):
                self.data[key] = [fix(x) for x in self.data[key]]
        for key in ("colors", "resume"):
            if isinstance(self.data.get(key), dict):
                self.data[key] = {fix(k): v for k, v in self.data[key].items()}
        if isinstance(self.data.get("video_order"), dict):
            fixed = {}
            for k, lst in self.data["video_order"].items():
                tab, _sep, tip = k.partition("|")
                fixed[f"{tab}|{fix(tip)}"] = [fix(x) for x in lst]
            self.data["video_order"] = fixed
        self.save()

    def add_recent(self, path: Path):
        s = str(path)
        rec = [r for r in self.data["recent"] if r != s]
        rec.insert(0, s)
        self.data["recent"] = rec[:24]
        self.data["last_dir"] = str(path.parent)
        self.save()

    def add_export(self, path: Path):
        s = str(path)
        if s not in self.data["exports"]:
            self.data["exports"].append(s)
        self.save()

    def forget_export(self, path: Path):
        s = str(path)
        self.data["exports"] = [e for e in self.data["exports"] if e != s]
        self.data["recent"] = [e for e in self.data["recent"] if e != s]
        self.save()

    def list_library(self) -> list[Path]:
        found: dict[str, Path] = {}
        d = self.library_dir
        try:
            if d.is_dir():
                for f in d.iterdir():
                    if f.is_file() and f.suffix.lower() in VIDEO_EXTS:
                        found[str(f)] = f
        except OSError:
            pass
        for sub_dir in self.my_folders():
            try:
                for f in sub_dir.iterdir():
                    if f.is_file() and f.suffix.lower() in VIDEO_EXTS:
                        found[str(f)] = f
            except OSError:
                pass
        for s in self.data["exports"]:
            p = Path(s)
            if p.is_file():
                found[str(p)] = p

        def mtime(p: Path):
            try:
                return p.stat().st_mtime
            except OSError:
                return 0

        return sorted(found.values(), key=mtime, reverse=True)[:300]

    def my_folders(self) -> list[Path]:
        try:
            found = sorted((d for d in self.library_dir.iterdir()
                            if d.is_dir() and d.name != "Screenshots" and d != self.shots_dir
                            and not d.name.startswith(".")),
                           key=lambda d: d.name.lower())
        except OSError:
            return []
        order = {s: i for i, s in enumerate(self.data.get("folder_order", []))}
        return sorted(found, key=lambda d: order.get(str(d), len(order)))   # stable: new ones stay A-Z

    def moved(self, old: str, new: str):
        for key in ("exports", "recent", "hidden"):
            self.data[key] = [new if e == old else e for e in self.data.get(key, [])]
        if old in self.data.get("resume", {}):
            self.data["resume"][new] = self.data["resume"].pop(old)
        self.save()

    def list_folders(self) -> list[Path]:
        found = []
        for d in self.data.get("folders", []):
            try:
                found += [(f.stat().st_mtime, f) for f in Path(d).iterdir()
                          if f.is_file() and f.suffix.lower() in VIDEO_EXTS]
            except OSError:
                pass                      # unplugged drive or removed folder
        return [f for _t, f in sorted(found, reverse=True)[:300]]

    def list_recent(self) -> list[Path]:
        hidden = set(self.data.get("hidden", []))
        return [Path(s) for s in self.data["recent"] if s not in hidden and Path(s).is_file()]


# ---------------------------------------------------------------- app icon
_MARK: QPixmap | None = None


def mark_pixmap() -> QPixmap:
    """The VibePlayer logo mark (orange gradient triangle), transparent background."""
    global _MARK
    if _MARK is None:
        pm = QPixmap()
        pm.loadFromData(base64.b64decode("".join(LOGO_PNG_B64)), "PNG")
        _MARK = pm
    return _MARK


def paint_mark(p: QPainter, rect: QRectF):
    """Draw the logo mark fitted (aspect preserved) and centred inside `rect`."""
    pm = mark_pixmap()
    if pm.isNull():
        return
    ar = pm.width() / pm.height()
    w, h = rect.width(), rect.width() / ar
    if h > rect.height():
        h, w = rect.height(), rect.height() * ar
    target = QRectF(rect.center().x() - w / 2, rect.center().y() - h / 2, w, h)
    p.save()
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.drawPixmap(target, pm, QRectF(pm.rect()))
    p.restore()


def paint_app_icon(p: QPainter, size: float):
    """App icon: dark rounded tile, soft orange glow, the logo mark on top."""
    p.save()
    p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
    tile = QRectF(0, 0, size, size)
    radius = size * 0.225
    path = QPainterPath()
    path.addRoundedRect(tile, radius, radius)

    bg = QLinearGradient(0, 0, size, size)
    bg.setColorAt(0, T("#241b17"))
    bg.setColorAt(1, T("#0d0b0c"))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(bg)
    p.drawPath(path)

    p.save()
    p.setClipPath(path)
    glow = QRadialGradient(QPointF(size * 0.5, size * 0.46), size * 0.55)
    glow.setColorAt(0, T("#ff6a00", 80))
    glow.setColorAt(1, T("#ff6a00", 0))
    p.fillRect(tile, glow)
    p.restore()

    p.setPen(QPen(QColor(255, 255, 255, 22), max(1.0, size * 0.008)))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(tile.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

    paint_mark(p, QRectF(size * 0.17, size * 0.19, size * 0.66, size * 0.62))
    p.restore()


def app_pixmap(size: int) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    paint_app_icon(p, size)
    p.end()
    return pm


def make_app_icon() -> QIcon:
    icon = QIcon()
    for sz in (16, 24, 32, 48, 64, 128, 256):
        icon.addPixmap(app_pixmap(sz))
    return icon


def mark_pixmap_h(height: int) -> QPixmap:
    return mark_pixmap().scaledToHeight(height, Qt.TransformationMode.SmoothTransformation)


# --------------------------------------------------------------------- icons
def draw_icon(p: QPainter, kind: str, rect: QRectF, color: QColor):
    """Vector icons drawn with QPainter, so there are no emojis or image files."""
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    s = min(rect.width(), rect.height())
    cx, cy = rect.center().x(), rect.center().y()

    def pt(x, y):
        return QPointF(cx + x * s, cy + y * s)

    solid = QPen(color, 1.6)
    solid.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    line = QPen(color, max(1.7, s * 0.075))
    line.setCapStyle(Qt.PenCapStyle.RoundCap)
    line.setJoinStyle(Qt.PenJoinStyle.RoundJoin)

    if kind == "play":
        path = QPainterPath()
        path.moveTo(pt(-0.15, -0.27))
        path.lineTo(pt(0.27, 0.0))
        path.lineTo(pt(-0.15, 0.27))
        path.closeSubpath()
        p.setPen(solid)
        p.setBrush(color)
        p.drawPath(path)

    elif kind == "edit":                      # pencil, for things you edit (screenshots)
        shaft, tip = QPainterPath(), QPainterPath()
        shaft.moveTo(pt(0.20, -0.28))
        shaft.lineTo(pt(0.28, -0.20))
        shaft.lineTo(pt(-0.08, 0.16))
        shaft.lineTo(pt(-0.16, 0.08))
        shaft.closeSubpath()
        tip.moveTo(pt(-0.16, 0.08))
        tip.lineTo(pt(-0.08, 0.16))
        tip.lineTo(pt(-0.28, 0.28))
        tip.closeSubpath()
        p.setPen(solid)
        p.setBrush(color)
        p.drawPath(shaft)
        p.drawPath(tip)
        p.setPen(line)
        p.drawLine(pt(0.02, 0.30), pt(0.28, 0.30))

    elif kind == "pause":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        for x in (-0.20, 0.07):
            p.drawRoundedRect(QRectF(cx + x * s, cy - 0.25 * s, 0.13 * s, 0.50 * s), 1.6, 1.6)

    elif kind == "settings":
        p.setPen(line)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for y, kx in ((-0.20, -0.10), (0.0, 0.12), (0.20, -0.02)):
            p.drawLine(pt(-0.30, y), pt(0.30, y))
            p.setBrush(color)
            p.drawEllipse(pt(kx, y), 0.075 * s, 0.075 * s)
            p.setBrush(Qt.BrushStyle.NoBrush)

    elif kind == "back":
        path = QPainterPath()
        path.moveTo(pt(0.10, -0.25))
        path.lineTo(pt(-0.14, 0.0))
        path.lineTo(pt(0.10, 0.25))
        p.setPen(line)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

    elif kind in ("volume", "volume_low", "mute"):
        body = QPainterPath()
        body.moveTo(pt(-0.36, -0.12))
        body.lineTo(pt(-0.24, -0.12))
        body.lineTo(pt(-0.06, -0.28))
        body.lineTo(pt(-0.06, 0.28))
        body.lineTo(pt(-0.24, 0.12))
        body.lineTo(pt(-0.36, 0.12))
        body.closeSubpath()
        p.setPen(solid)
        p.setBrush(color)
        p.drawPath(body)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(line)
        if kind == "mute":
            p.drawLine(pt(0.05, -0.12), pt(0.29, 0.12))
            p.drawLine(pt(0.29, -0.12), pt(0.05, 0.12))
        else:
            radii = (0.17,) if kind == "volume_low" else (0.17, 0.31)
            for r in radii:
                box = QRectF(cx + (-0.06 - r) * s, cy - r * s, 2 * r * s, 2 * r * s)
                p.drawArc(box, -42 * 16, 84 * 16)

    elif kind == "loop":
        r = 0.27
        box = QRectF(cx - r * s, cy - r * s, 2 * r * s, 2 * r * s)
        p.setPen(line)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(box, 35 * 16, 140 * 16)
        p.drawArc(box, 215 * 16, 140 * 16)
        p.setPen(solid)
        p.setBrush(color)
        for sign in (-1, 1):
            tip = pt(sign * r, sign * 0.12)
            head = QPainterPath()
            head.moveTo(tip)
            head.lineTo(pt(sign * r - 0.10, -sign * 0.02))
            head.lineTo(pt(sign * r + 0.10, -sign * 0.02))
            head.closeSubpath()
            p.drawPath(head)

    elif kind == "fullscreen":
        p.setPen(line)
        p.setBrush(Qt.BrushStyle.NoBrush)
        k, a = 0.27, 0.13
        for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
            path = QPainterPath()
            path.moveTo(pt(sx * (k - a), sy * k))
            path.lineTo(pt(sx * k, sy * k))
            path.lineTo(pt(sx * k, sy * (k - a)))
            p.drawPath(path)

    p.restore()


class IconButton(QPushButton):
    """Flat button that paints a vector icon. `primary` = filled accent circle."""

    def __init__(self, kind: str, size: int = 36, primary: bool = False, tooltip: str = ""):
        super().__init__()
        self.kind = kind
        self.primary = primary
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        if tooltip:
            self.setToolTip(tooltip)

    def setKind(self, kind: str):
        if kind != self.kind:
            self.kind = kind
            self.update()

    def enterEvent(self, e):
        super().enterEvent(e)
        self.update()

    def leaveEvent(self, e):
        super().leaveEvent(e)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        en, hover, down = self.isEnabled(), self.underMouse(), self.isDown()

        if self.primary:
            if en:
                g = QLinearGradient(r.topLeft(), r.bottomRight())
                g.setColorAt(0, ACCENT_HI if hover else ACCENT_HI)
                g.setColorAt(1, ACCENT if hover else ACCENT_LO)
                p.setBrush(g)
            else:
                p.setBrush(T("#2b1a10"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(r)
            glyph = QColor("white") if en else T("#8f6040")
        else:
            if self.isChecked():
                p.setBrush(T("#3a2012"))
                p.setPen(QPen(ACCENT, 1))
            elif down:
                p.setBrush(T("#0f0d10"))
                p.setPen(Qt.PenStyle.NoPen)
            elif hover and en:
                p.setBrush(T("#251f24"))
                p.setPen(Qt.PenStyle.NoPen)
            else:
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(r, 9, 9)
            if not en:
                glyph = QColor(DIM)
            elif self.isChecked():
                glyph = T("#ffc9a3")
            else:
                glyph = QColor(TEXT if hover else "#d0c8c4")

        draw_icon(p, self.kind, r, glyph)


# ------------------------------------------------------------ editor widgets
class ClickSlider(QSlider):
    """Horizontal slider that jumps to the click position and can be dragged."""

    def _value_at(self, x: float) -> int:
        return QStyle.sliderValueFromPosition(
            self.minimum(), self.maximum(), int(x), max(1, self.width())
        )

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self.maximum() > 0:
            self.setSliderDown(True)
            v = self._value_at(e.position().x())
            self.setValue(v)
            self.sliderMoved.emit(v)
            e.accept()
        else:
            super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self.isSliderDown():
            v = self._value_at(e.position().x())
            self.setValue(v)
            self.sliderMoved.emit(v)
            e.accept()
        else:
            super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self.isSliderDown():
            self.setSliderDown(False)
            e.accept()
        else:
            super().mouseReleaseEvent(e)


class TrimTimeline(QWidget):
    """Filmstrip timeline with draggable start/end handles and a playhead."""

    seekRequested = pyqtSignal(int)       # user moved playhead / a handle (ms)
    rangeChanged = pyqtSignal(int, int)   # selection start, end (ms)
    scrubbing = pyqtSignal(bool)

    HW = 14          # handle width
    PAD = 22         # side padding so handles fit
    MIN_LEN = 500    # minimum clip length in ms

    def __init__(self):
        super().__init__()
        self.setFixedHeight(100)
        self.setMouseTracking(True)
        self.duration = 0
        self.start = 0
        self.end = 0
        self.pos = 0
        self.thumbs: list[QPixmap] = []
        self._drag: str | None = None
        self._hover: str | None = None
        self._hover_x: float | None = None
        self.last_drag: str | None = None

    # ---- state ---------------------------------------------------------
    def reset(self):
        self.duration = self.start = self.end = self.pos = 0
        self.thumbs = []
        self._drag = self._hover = self._hover_x = None
        self.update()

    def setDuration(self, ms: int):
        if ms <= 0 or ms == self.duration:
            return
        first = self.duration == 0
        self.duration = ms
        if first or self.end <= 0 or self.end > ms:
            self.start = 0 if first else min(self.start, ms)
            self.end = ms
        self.rangeChanged.emit(self.start, self.end)
        self.update()

    def setPosition(self, ms: int):
        self.pos = max(0, min(ms, self.duration))
        self.update()

    def setRange(self, start: int, end: int):
        self.start, self.end = start, end
        self.rangeChanged.emit(start, end)
        self.update()

    def setThumbs(self, pixmaps):
        self.thumbs = pixmaps
        self.update()

    # ---- geometry ------------------------------------------------------
    def _track(self) -> QRectF:
        return QRectF(self.PAD, 30, max(1, self.width() - 2 * self.PAD), self.height() - 30 - 14)

    def _x(self, ms: float) -> float:
        tr = self._track()
        if self.duration <= 0:
            return tr.left()
        return tr.left() + (ms / self.duration) * tr.width()

    def _ms(self, x: float) -> int:
        tr = self._track()
        frac = (x - tr.left()) / tr.width()
        return int(max(0.0, min(1.0, frac)) * self.duration)

    def _hit(self, x: float):
        if self.duration <= 0:
            return None
        xs, xe = self._x(self.start), self._x(self.end)
        tol = self.HW / 2 + 2
        ds = abs(x - (xs - self.HW / 2))
        de = abs(x - (xe + self.HW / 2))
        best = None
        if ds <= tol:
            best = ("start", ds)
        if de <= tol and (best is None or de < best[1]):
            best = ("end", de)
        return best[0] if best else None

    def _on_bar(self, pos) -> bool:
        top = self._track().top()
        return (self.end - self.start < self.duration and top - 6 <= pos.y() <= top + 14
                and self._x(self.start) < pos.x() < self._x(self.end))

    # ---- mouse ---------------------------------------------------------
    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton or self.duration <= 0:
            return
        x = e.position().x()
        self._drag = self._hit(x) or ("move" if self._on_bar(e.position()) else "head")
        self._grab = self._ms(x) - self.start
        self._hover_x = None
        self.scrubbing.emit(True)
        self._apply_drag(x)

    def mouseMoveEvent(self, e):
        x = e.position().x()
        if self._drag:
            self._apply_drag(x)
            return
        h = self._hit(x)
        tr = self._track()
        self._hover_x = x if (self.duration > 0 and tr.left() <= x <= tr.right()) else None
        self._hover = h
        self.setCursor(Qt.CursorShape.SizeHorCursor if h else
                       Qt.CursorShape.OpenHandCursor if self._on_bar(e.position()) else
                       Qt.CursorShape.PointingHandCursor)
        self.update()

    def mouseReleaseEvent(self, e):
        if self._drag:
            self.last_drag = self._drag
            self._drag = None
            self.scrubbing.emit(False)
            self.update()

    def leaveEvent(self, _):
        self._hover = None
        self._hover_x = None
        self.update()

    def _apply_drag(self, x: float):
        ms = self._ms(x)
        if self._drag == "move":
            length = self.end - self.start
            ms = max(0, min(self._ms(x) - self._grab, self.duration - length))
            self.start, self.end = ms, ms + length
            self.rangeChanged.emit(self.start, self.end)
        elif self._drag == "start":
            ms = max(0, min(ms, self.end - self.MIN_LEN))
            self.start = ms
            self.rangeChanged.emit(self.start, self.end)
        elif self._drag == "end":
            ms = min(self.duration, max(ms, self.start + self.MIN_LEN))
            self.end = ms
            self.rangeChanged.emit(self.start, self.end)
        self.pos = ms
        self.seekRequested.emit(ms)
        self.update()

    # ---- painting ------------------------------------------------------
    def _bubble(self, p: QPainter, cx: float, text: str, dark: bool = False):
        f = QFont(self.font())
        f.setPointSize(8)
        f.setBold(True)
        p.setFont(f)
        w = p.fontMetrics().horizontalAdvance(text) + 16
        bx = max(0, min(self.width() - w, cx - w / 2))
        box = QRectF(bx, 2, w, 20)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(T("#2d272d") if dark else T("#fff1e6"))
        p.drawRoundedRect(box, 7, 7)
        p.setPen(T("#eae3df") if dark else T("#2a1405"))
        p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        tr = self._track()

        clip = QPainterPath()
        clip.addRoundedRect(tr, 9, 9)
        p.save()
        p.setClipPath(clip)
        g = QLinearGradient(tr.topLeft(), tr.bottomLeft())
        g.setColorAt(0, T("#2b252b"))
        g.setColorAt(1, T("#1c171c"))
        p.fillRect(tr, g)

        if self.thumbs:
            n = len(self.thumbs)
            seg = tr.width() / n
            for i, pm in enumerate(self.thumbs):
                target = QRectF(tr.left() + i * seg, tr.top(), seg + 1, tr.height())
                pw, ph = pm.width(), pm.height()
                ta = target.width() / target.height()
                if pw / ph > ta:
                    sw = ph * ta
                    src = QRectF((pw - sw) / 2, 0, sw, ph)
                else:
                    sh = pw / ta
                    src = QRectF(0, (ph - sh) / 2, pw, sh)
                p.drawPixmap(target, pm, src)

        if self.duration > 0:
            xs, xe = self._x(self.start), self._x(self.end)
            dim = QColor(6, 7, 10, 195)
            p.fillRect(QRectF(tr.left(), tr.top(), xs - tr.left(), tr.height()), dim)
            p.fillRect(QRectF(xe, tr.top(), tr.right() - xe, tr.height()), dim)
        p.restore()

        if self.duration <= 0:
            p.setPen(QColor(DIM))
            p.drawText(tr, Qt.AlignmentFlag.AlignCenter, "Load a video to trim it")
            return

        xs, xe = self._x(self.start), self._x(self.end)

        # selection frame
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ACCENT)
        p.drawRect(QRectF(xs, tr.top() - 2, xe - xs, 12))
        p.setBrush(QColor(255, 255, 255, 200))
        for dx in (-8, 0, 8):
            p.drawEllipse(QPointF((xs + xe) / 2 + dx, tr.top() + 4), 1.6, 1.6)
        p.setBrush(ACCENT)
        p.drawRect(QRectF(xs, tr.bottom() - 1, xe - xs, 3))

        # clip length pill
        if xe - xs > 80:
            f = QFont(self.font())
            f.setPointSize(8)
            f.setBold(True)
            p.setFont(f)
            txt = fmt_time(self.end - self.start)
            w = p.fontMetrics().horizontalAdvance(txt) + 14
            pill = QRectF((xs + xe) / 2 - w / 2, tr.bottom() - 22, w, 17)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(8, 9, 13, 200))
            p.drawRoundedRect(pill, 8, 8)
            p.setPen(T("#f1ece8"))
            p.drawText(pill, Qt.AlignmentFlag.AlignCenter, txt)

        # handles
        for kind, rect in (
            ("start", QRectF(xs - self.HW, tr.top() - 2, self.HW, tr.height() + 4)),
            ("end", QRectF(xe, tr.top() - 2, self.HW, tr.height() + 4)),
        ):
            active = self._drag == kind or self._hover == kind
            hg = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            hg.setColorAt(0, ACCENT_HI if active else ACCENT_HI)
            hg.setColorAt(1, ACCENT if active else ACCENT_LO)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(hg)
            p.drawRoundedRect(rect, 6, 6)
            cx, cy = rect.center().x(), rect.center().y()
            grip = QPen(QColor(255, 255, 255, 215), 2)
            grip.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(grip)
            p.drawLine(QPointF(cx - 2, cy - 8), QPointF(cx - 2, cy + 8))
            p.drawLine(QPointF(cx + 2, cy - 8), QPointF(cx + 2, cy + 8))

        # hover ghost line (where a click would seek)
        if self._hover_x is not None and not self._drag and not self._hover:
            hx = self._hover_x
            p.setPen(QPen(QColor(255, 255, 255, 70), 1))
            p.drawLine(QPointF(hx, tr.top()), QPointF(hx, tr.bottom()))

        # playhead
        px = self._x(self.pos)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("white"))
        p.drawRoundedRect(QRectF(px - 1.25, tr.top() - 4, 2.5, tr.height() + 10), 1.2, 1.2)
        tri = QPainterPath()
        tri.moveTo(px - 6, tr.top() - 9)
        tri.lineTo(px + 6, tr.top() - 9)
        tri.lineTo(px, tr.top() - 1)
        tri.closeSubpath()
        p.drawPath(tri)

        # time bubble
        if (self._drag and self._drag != "move") or self._hover:
            kind = self._drag or self._hover
            ms = {"start": self.start, "end": self.end, "head": self.pos}[kind]
            cx = {"start": xs - self.HW / 2, "end": xe + self.HW / 2, "head": px}[kind]
            self._bubble(p, cx, fmt_time(ms))
        elif self._hover_x is not None:
            self._bubble(p, self._hover_x, fmt_time(self._ms(self._hover_x)), dark=True)


# --------------------------------------------------------- library / home UI
class ThumbLoader(QObject):
    """Generates cached poster frames (and reads durations) with FFmpeg, one at a time."""

    ready = pyqtSignal(str)

    def __init__(self, settings: Settings):
        super().__init__()
        self.settings = settings
        self.queue: list[Path] = []
        self.proc: QProcess | None = None
        self.cur = None
        self.err = ""

    @staticmethod
    def thumb_path(path: Path):
        key = thumb_key(path)
        return (THUMB_DIR / f"{key}.jpg") if key else None

    def request(self, path: Path):
        tp = self.thumb_path(path)
        if tp is None or tp.exists():
            return
        if path in self.queue or (self.cur and self.cur[0] == path):
            return
        self.queue.append(path)
        self._next()

    def _next(self):
        if self.proc is not None or not self.queue:
            return
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self.queue.clear()
            return
        path = self.queue.pop(0)
        key = thumb_key(path)
        if not key:
            self._next()
            return
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        self.cur = (path, key, THUMB_DIR / f"{key}.jpg")
        self._run(ffmpeg, seek=True)

    def _run(self, ffmpeg: str, seek: bool):
        path, _key, out = self.cur
        args = ["-hide_banner", "-y"]
        if seek:
            args += ["-ss", "1"]
        args += [
            "-i", str(path), "-frames:v", "1", "-an", "-sn",
            "-vf", "scale=-2:200", "-q:v", "4", "-update", "1", str(out),
        ]
        self.err = ""
        proc = QProcess(self)
        proc.readyReadStandardError.connect(self._read_err)
        proc.finished.connect(lambda *_a, s=seek: self._done(ffmpeg, s))
        self.proc = proc
        proc.start(ffmpeg, args)

    def _read_err(self):
        if self.proc is not None:
            self.err += bytes(self.proc.readAllStandardError()).decode("utf-8", errors="replace")

    def _done(self, ffmpeg: str, seek: bool):
        self._read_err()
        path, key, out = self.cur
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", self.err)
        if m:
            secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            self.settings.data.setdefault("meta", {})[key] = {"dur": secs}
            self.settings.save()
        proc, self.proc = self.proc, None
        if proc is not None:
            proc.deleteLater()
        if out.exists():
            self.ready.emit(str(path))
        elif seek:
            self._run(ffmpeg, seek=False)      # very short clip: retry from the start
            return
        else:
            self.ready.emit(str(path))
        self._next()


class VideoCard(QWidget):
    W, H = 232, 198
    THUMB_H = 121

    opened = pyqtSignal(str)
    revealRequested = pyqtSignal(str)
    copyRequested = pyqtSignal(str)
    deleteRequested = pyqtSignal(str)
    moveRequested = pyqtSignal(str, str)
    renameRequested = pyqtSignal(str)
    hideRequested = pyqtSignal(str)
    reorderDrop = pyqtSignal(list, str)      # (dragged files, the card they were dropped on)
    group_key = ""
    can_delete = True
    hide_label = "Remove from Recent"
    _drop_over = False
    move_targets = ()
    can_hide = False
    in_trash = False
    selected = False
    _press = None
    dragRequested = pyqtSignal(object)
    bulkMenu = pyqtSignal(QPoint)

    def mousePressEvent(self, e):
        self._press = e.position().toPoint() if e.button() == Qt.MouseButton.LeftButton else None

    def mouseMoveEvent(self, e):
        if (self._press is not None and (e.position().toPoint() - self._press).manhattanLength()
                >= QApplication.startDragDistance()):
            self._press = None
            self.dragRequested.emit(self)

    def dragEnterEvent(self, e):
        if e.mimeData().hasFormat(MIME_FILES):
            e.acceptProposedAction()
            self._drop_over = True
            self.update()

    def dragLeaveEvent(self, e):
        self._drop_over = False
        self.update()

    def dropEvent(self, e):
        self._drop_over = False
        self.update()
        files = [f for f in bytes(e.mimeData().data(MIME_FILES)).decode("utf-8").split("\n") if f]
        if files:
            e.acceptProposedAction()
            self.reorderDrop.emit(files, str(self.path))

    def paintEvent(self, e):
        self._paint(e)
        if self._drop_over:
            p = QPainter(self)
            p.fillRect(QRectF(0, 8, 4, self.height() - 16), ACCENT)
        if self.selected:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(ACCENT, 3))
            p.drawRoundedRect(QRectF(self.rect()).adjusted(2, 2, -2, -2), 12, 12)

    def __init__(self, path: Path, settings: Settings, loader: ThumbLoader):
        super().__init__()
        self.path = path
        self.settings = settings
        self.loader = loader
        self.setFixedSize(self.W, self.H)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._hover = False
        self.thumb: QPixmap | None = None
        self.duration: float | None = None
        try:
            st = path.stat()
            self.size_bytes = st.st_size
            self.mtime = st.st_mtime
        except OSError:
            self.size_bytes, self.mtime = 0, 0
        self.setToolTip(str(path))
        self.reload()
        if self.thumb is None:
            loader.request(path)

    def reload(self):
        if self.path.suffix.lower() in IMAGE_EXTS:
            pm = QPixmap(str(self.path))
            self.thumb = None if pm.isNull() else pm.scaledToWidth(
                464, Qt.TransformationMode.SmoothTransformation)
            self.update()
            return
        key = thumb_key(self.path)
        if key:
            tp = THUMB_DIR / f"{key}.jpg"
            if tp.exists():
                pm = QPixmap(str(tp))
                if not pm.isNull():
                    self.thumb = pm
            meta = self.settings.data.get("meta", {}).get(key)
            if meta:
                self.duration = meta.get("dur")
        self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self.rect().contains(e.position().toPoint()):
            if self._press is None:              # it was a drag
                return
            if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.selected = not self.selected
                self.update()
            elif self.can_hide and QRectF(14, 14, 30, 30).contains(e.position()):
                self.hideRequested.emit(str(self.path))
            elif self.can_delete and self._trash_rect().contains(e.position()):
                self.deleteRequested.emit(str(self.path))
            else:
                self.opened.emit(str(self.path))

    def _trash_rect(self) -> QRectF:
        return QRectF(self.width() - 44, 14, 30, 30)

    def contextMenuEvent(self, e):
        if self.selected or self.in_trash:
            self.selected = True
            self.update()
            self.bulkMenu.emit(e.globalPos())
            return
        menu = QMenu(self)
        is_shot = self.path.suffix.lower() in IMAGE_EXTS
        a_open = menu.addAction("Edit screenshot" if is_shot else "Open in editor")
        if is_shot:
            menu.addAction("Open in image viewer", lambda: QDesktopServices.openUrl(
                QUrl.fromLocalFile(str(self.path))))
        a_show = menu.addAction("Open in folder")
        a_copy = menu.addAction("Copy file (paste into chat)")
        if not self.in_trash:
            menu.addAction("Rename...", lambda: self.renameRequested.emit(str(self.path)))
        if self.move_targets:
            sm = menu.addMenu("Move to folder")
            for name, folder in self.move_targets:
                if folder != self.path.parent:
                    sm.addAction(name, lambda _c=False, d=str(folder): self.moveRequested.emit(str(self.path), d))
        if self.can_hide:
            menu.addAction(self.hide_label, lambda: self.hideRequested.emit(str(self.path)))
        menu.addSeparator()
        a_del = menu.addAction("Delete file...") if self.can_delete else None
        chosen = menu.exec(e.globalPos())
        if chosen == a_open:
            self.opened.emit(str(self.path))
        elif chosen == a_show:
            self.revealRequested.emit(str(self.path))
        elif chosen == a_copy:
            self.copyRequested.emit(str(self.path))
        elif a_del is not None and chosen == a_del:
            self.deleteRequested.emit(str(self.path))

    def _paint(self, _):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        w, h = self.width(), self.height()

        p.setPen(QPen(T("#6b3a1c") if self._hover else QColor(BORDER), 1))
        p.setBrush(T("#221d22") if self._hover else QColor(SURFACE))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 12, 12)

        th = QRectF(8, 8, w - 16, self.THUMB_H)
        clip = QPainterPath()
        clip.addRoundedRect(th, 8, 8)
        p.save()
        p.setClipPath(clip)
        if self.thumb is not None:
            pm = self.thumb
            ta = th.width() / th.height()
            pw, ph = pm.width(), pm.height()
            if pw / ph > ta:
                sw = ph * ta
                src = QRectF((pw - sw) / 2, 0, sw, ph)
            else:
                sh = pw / ta
                src = QRectF(0, (ph - sh) / 2, pw, sh)
            p.drawPixmap(th, pm, src)
        else:
            g = QLinearGradient(th.topLeft(), th.bottomRight())
            g.setColorAt(0, T("#2d272d"))
            g.setColorAt(1, T("#1c171c"))
            p.fillRect(th, g)
            draw_icon(p, "play", QRectF(th.center().x() - 24, th.center().y() - 24, 48, 48),
                      T("#4d423e"))
        if self._hover:
            p.fillRect(th, QColor(8, 9, 13, 110))
        p.restore()

        if self._hover:
            c = th.center()
            circ = QRectF(c.x() - 22, c.y() - 22, 44, 44)
            g = QLinearGradient(circ.topLeft(), circ.bottomRight())
            g.setColorAt(0, ACCENT_HI)
            g.setColorAt(1, ACCENT_LO)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(g)
            p.drawEllipse(circ)
            draw_icon(p, "edit" if self.path.suffix.lower() in IMAGE_EXTS else "play", circ, QColor("white"))

        if self._hover and self.can_hide:          # x = remove from Recent
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(8, 9, 13, 220))
            p.drawRoundedRect(QRectF(14, 14, 30, 30), 8, 8)
            p.setPen(QPen(T("#f1ece8"), 1.8))
            p.drawLine(QPointF(24, 24), QPointF(34, 34))
            p.drawLine(QPointF(34, 24), QPointF(24, 34))

        if self._hover and self.can_delete:
            r = self._trash_rect()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(8, 9, 13, 220))
            p.drawRoundedRect(r, 8, 8)
            p.setPen(QPen(T("#ff8a7a"), 1.6))
            p.setBrush(Qt.BrushStyle.NoBrush)
            x, y = r.x(), r.y()
            p.drawRect(QRectF(x + 10, y + 11, 10, 12))
            p.drawLine(QPointF(x + 7, y + 10), QPointF(x + 23, y + 10))
            p.drawLine(QPointF(x + 12, y + 7), QPointF(x + 18, y + 7))

        if self.duration:
            f = QFont(self.font())
            f.setPointSizeF(8)
            f.setBold(True)
            p.setFont(f)
            txt = fmt_time(int(self.duration * 1000))
            bw = p.fontMetrics().horizontalAdvance(txt) + 12
            badge = QRectF(th.right() - bw - 6, th.bottom() - 22, bw, 17)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(8, 9, 13, 215))
            p.drawRoundedRect(badge, 6, 6)
            p.setPen(T("#f1ece8"))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, txt)

        tf = QFont(self.font())
        tf.setPointSizeF(10)
        tf.setWeight(QFont.Weight.DemiBold)
        p.setFont(tf)
        p.setPen(QColor(TEXT))
        title = p.fontMetrics().elidedText(self.path.name, Qt.TextElideMode.ElideMiddle, w - 24)
        p.drawText(QRectF(12, th.bottom() + 10, w - 24, 20),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, title)

        mf = QFont(self.font())
        mf.setPointSizeF(8.5)
        p.setFont(mf)
        p.setPen(QColor(MUTED))
        when = datetime.fromtimestamp(self.mtime).strftime("%b %d, %Y") if self.mtime else ""
        meta = f"{fmt_size(self.size_bytes)}   -   {when}" if self.size_bytes else when
        p.drawText(QRectF(12, th.bottom() + 32, w - 24, 18),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, meta)


MIME_FILES = "application/x-vibe-files"
MIME_FOLDER = "application/x-vibe-folder"
IMAGE_EXTS = (".png", ".jpg", ".jpeg")
COLORS = {"None": "", "Orange": "#ff7a1a", "Red": "#ef4d4d", "Yellow": "#f2c14e",
          "Green": "#4cc38a", "Blue": "#4d9bef", "Purple": "#a77bf3", "Pink": "#f27ab5"}


class FolderHead(QWidget):
    """Folder heading: click to open/close, right-click for options, drop files on it."""
    toggled = pyqtSignal()
    menuRequested = pyqtSignal(QPoint)
    dropped = pyqtSignal(list)
    reordered = pyqtSignal(str)          # another folder heading was dropped here (its path)

    def __init__(self, name, count, color, closed):
        super().__init__()
        self.name, self.count, self.color, self.closed = name, count, color, closed
        self.path = ""                   # set when the heading can be dragged to reorder
        self._press, self._dragged = None, False
        self._over = False
        self.setFixedHeight(46)
        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        tint = QColor(self.color or "#8d858a")
        bg = QColor(tint)
        bg.setAlpha(90 if self._over else 32 if self.color else 18)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(0, 4, self.width(), 38), 10, 10)
        p.setBrush(tint)
        p.drawRoundedRect(QRectF(12, 13, 5, 20), 2, 2)
        font = QFont(self.font())
        font.setPixelSize(18)
        font.setBold(True)
        p.setFont(font)
        p.setPen(T("#f1ece8"))
        text = f"{self.name}   {self.count or 'empty - drag videos here'}"
        p.drawText(QRectF(30, 4, self.width() - 80, 38), Qt.AlignmentFlag.AlignVCenter, text)
        p.setPen(QPen(tint, 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        x, y = self.width() - 26, 23
        if self.closed:
            p.drawLine(QPointF(x - 3, y - 6), QPointF(x + 3, y))
            p.drawLine(QPointF(x + 3, y), QPointF(x - 3, y + 6))
        else:
            p.drawLine(QPointF(x - 6, y - 3), QPointF(x, y + 3))
            p.drawLine(QPointF(x, y + 3), QPointF(x + 6, y - 3))

    def mousePressEvent(self, e):
        self._dragged = False
        self._press = e.position() if e.button() == Qt.MouseButton.LeftButton else None

    def mouseMoveEvent(self, e):
        if (self._press is None or not self.path
                or (e.position() - self._press).manhattanLength() < QApplication.startDragDistance()):
            return
        self._press, self._dragged = None, True
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData(MIME_FOLDER, self.path.encode("utf-8"))
        drag.setMimeData(mime)
        pm = self.grab()
        drag.setPixmap(pm.scaledToWidth(min(pm.width(), 420), Qt.TransformationMode.SmoothTransformation))
        drag.setHotSpot(QPoint(24, pm.height() // 2))
        drag.exec(Qt.DropAction.MoveAction)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and not self._dragged:
            self.toggled.emit()
        self._press = None

    def contextMenuEvent(self, e):
        self.menuRequested.emit(e.globalPos())

    def dragEnterEvent(self, e):
        if e.mimeData().hasFormat(MIME_FILES) or e.mimeData().hasFormat(MIME_FOLDER):
            self._over = True
            self.update()
            e.acceptProposedAction()

    def dragLeaveEvent(self, _e):
        self._over = False
        self.update()

    def dropEvent(self, e):
        self.dragLeaveEvent(e)
        if e.mimeData().hasFormat(MIME_FOLDER):
            e.acceptProposedAction()
            self.reordered.emit(bytes(e.mimeData().data(MIME_FOLDER)).decode("utf-8"))
            return
        files = bytes(e.mimeData().data(MIME_FILES)).decode("utf-8").split("\n")
        e.acceptProposedAction()
        self.dropped.emit(files)


class Toast(QWidget):
    """Small clickable popup in the corner that fades away after 3 seconds."""
    def __init__(self, owner, title, text, image, on_click):
        super().__init__(owner, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("background: #1b181c; color: #f1ece8; font-size: 13px;")
        self.on_click, self.image, self.owner = on_click, Path(image), owner
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 12, 18, 12)
        lay.setSpacing(12)
        pm = QPixmap(str(image))
        if not pm.isNull():
            pic = QLabel()
            pic.setPixmap(pm.scaledToWidth(96, Qt.TransformationMode.SmoothTransformation))
            lay.addWidget(pic)
        lay.addWidget(QLabel(f"<b style='font-size:15px'>{title}</b><br>{html.escape(text)}"
                             f"<br><span style='color:{ACCENT_HI.name()}'>Click to view</span>"))
        self.adjustSize()
        corner = owner.mapToGlobal(owner.rect().bottomRight())
        self.move(corner.x() - self.width() - 20, corner.y() - self.height() - 20)
        self.fade = QPropertyAnimation(self, b"windowOpacity", self)
        self.fade.setDuration(600)
        self.fade.setStartValue(1.0)
        self.fade.setEndValue(0.0)
        self.fade.finished.connect(self.close)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.fade.start)
        self.timer.start(3000)
        self.show()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.RightButton:
            self.timer.stop()                      # keep it on screen while the menu is open
            self.fade.stop()
            self.setWindowOpacity(1.0)
            menu = QMenu(self)
            menu.addAction("Open in folder", lambda: reveal_or_warn(self.owner, self.image))
            menu.addAction("Open image", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.image))))
            menu.addAction("Show in library", self.on_click)
            menu.exec(e.globalPosition().toPoint())
            self.close()
            return
        self.close()
        self.on_click()


class ShotCanvas(QWidget):
    """The screenshot, drawn to fit. Tools paint straight onto a QImage; every change can be undone."""

    def __init__(self, image: QImage):
        super().__init__()
        self.img = image.convertToFormat(QImage.Format.Format_ARGB32)
        self.undo: list = []
        self.tool, self.color, self.size = "pen", QColor("#ff3b30"), 6
        self.a = self.b = self.last = None
        self.setMouseTracking(True)
        self.setMinimumSize(640, 380)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def _fit(self):
        m = 12
        sc = min((self.width() - 2 * m) / self.img.width(), (self.height() - 2 * m) / self.img.height(), 2.0)
        sc = max(sc, 0.01)
        off = QPointF((self.width() - self.img.width() * sc) / 2, (self.height() - self.img.height() * sc) / 2)
        return sc, off

    def _to_img(self, pos) -> QPointF:
        sc, off = self._fit()
        x = max(0.0, min(self.img.width(), (pos.x() - off.x()) / sc))
        y = max(0.0, min(self.img.height(), (pos.y() - off.y()) / sc))
        return QPointF(x, y)

    def push_undo(self):
        self.undo.append(self.img.copy())
        del self.undo[:-30]

    def do_undo(self):
        if self.undo:
            self.img = self.undo.pop()
            self.update()

    def rotate(self):
        self.push_undo()
        self.img = self.img.transformed(QTransform().rotate(90))
        self.update()

    def _painter(self) -> QPainter:
        p = QPainter(self.img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(self.color, self.size, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        return p

    def _rect(self) -> QRectF:
        return QRectF(self.a, self.b).normalized()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0d0b0e"))
        sc, off = self._fit()
        target = QRectF(off.x(), off.y(), self.img.width() * sc, self.img.height() * sc)
        p.drawImage(target, self.img)
        if self.a is not None and self.b is not None:
            r = self._rect()
            view = QRectF(off.x() + r.x() * sc, off.y() + r.y() * sc, r.width() * sc, r.height() * sc)
            if self.tool == "crop":
                p.fillRect(target, QColor(0, 0, 0, 120))
                p.drawImage(view, self.img, r)
                p.setPen(QPen(QColor("#ffffff"), 1.5, Qt.PenStyle.DashLine))
            else:
                p.setPen(QPen(self.color, max(1.0, self.size * sc)))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(view)

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        pos = self._to_img(e.position())
        if self.tool == "pen":
            self.push_undo()
            self.last = pos
            p = self._painter()
            p.drawPoint(pos)
            p.end()
        elif self.tool == "text":
            text, ok = QInputDialog.getText(self, "Add text", "Text:")
            if ok and text.strip():
                self.push_undo()
                p = self._painter()
                f = QFont(self.font())
                f.setBold(True)
                f.setPixelSize(max(18, self.size * 5))
                p.setFont(f)
                p.drawText(QRectF(pos.x(), pos.y(), self.img.width() - pos.x(), self.img.height() - pos.y()),
                           int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
                               | Qt.TextFlag.TextDontClip), text)
                p.end()
        else:
            self.a = self.b = pos
        self.update()

    def mouseMoveEvent(self, e):
        pos = self._to_img(e.position())
        if self.tool == "pen" and self.last is not None:
            p = self._painter()
            p.drawLine(self.last, pos)
            p.end()
            self.last = pos
        elif self.a is not None:
            self.b = pos
        self.update()

    def mouseReleaseEvent(self, _e):
        if self.tool in ("box", "crop") and self.a is not None:
            r = self._rect()
            if r.width() > 6 and r.height() > 6:
                self.push_undo()
                if self.tool == "box":
                    p = self._painter()
                    p.drawRect(r)
                    p.end()
                else:
                    self.img = self.img.copy(r.toRect())
        self.a = self.b = self.last = None
        self.update()


class ShotEditor(QDialog):
    """Draw, box, write on, crop or rotate a screenshot, then save it or save a copy."""

    def __init__(self, parent, path: Path):
        super().__init__(parent)
        self.path, self.saved = path, None
        self.setWindowTitle(f"Edit screenshot - {path.name}")
        self.resize(1040, 720)
        self.canvas = ShotCanvas(QImage(str(path)))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        group = QButtonGroup(self)
        for key, label in (("pen", "Draw"), ("box", "Box"), ("text", "Text"), ("crop", "Crop")):
            b = QPushButton(label)
            b.setObjectName("tab")
            b.setCheckable(True)
            b.setChecked(key == "pen")
            group.addButton(b)
            b.clicked.connect(lambda _c=False, k=key: setattr(self.canvas, "tool", k))
            bar.addWidget(b)
        bar.addSpacing(14)
        self.swatches = []
        for c in ("#ff3b30", "#ff9500", "#ffd60a", "#34c759", "#0a84ff", "#ffffff", "#000000"):
            sw = QPushButton()
            sw.setFixedSize(24, 24)
            sw.setCursor(Qt.CursorShape.PointingHandCursor)
            sw.clicked.connect(lambda _c=False, col=c: self._set_color(col))
            self.swatches.append((sw, c))
            bar.addWidget(sw)
        self._set_color("#ff3b30")
        bar.addSpacing(10)
        bar.addWidget(QLabel("Size"))
        size = QSlider(Qt.Orientation.Horizontal)
        size.setRange(2, 40)
        size.setValue(6)
        size.setFixedWidth(120)
        size.valueChanged.connect(lambda v: setattr(self.canvas, "size", v))
        bar.addWidget(size)
        bar.addStretch(1)
        for label, slot in (("Undo", self.canvas.do_undo), ("Rotate", self.canvas.rotate),
                            ("Copy", self._copy)):
            b = QPushButton(label)
            b.setObjectName("link")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, f=slot: f())
            bar.addWidget(b)
        lay.addLayout(bar)
        lay.addWidget(self.canvas, 1)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        for text, name, slot in (("Cancel", "", self.reject), ("Save as copy", "", lambda: self._save(True)),
                                 ("Save", "primary", lambda: self._save(False))):
            b = QPushButton(text)
            b.setObjectName(name)
            b.setAutoDefault(False)
            b.clicked.connect(lambda _c=False, f=slot: f())
            bottom.addWidget(b)
        lay.addLayout(bottom)

    def _set_color(self, col: str):
        self.canvas.color = QColor(col)
        for sw, c in self.swatches:
            ring = "#ffffff" if c == col else "#3a343a"
            sw.setStyleSheet(f"background: {c}; border: 2px solid {ring}; border-radius: 12px;")

    def _copy(self):
        QApplication.clipboard().setImage(self.canvas.img)

    def _save(self, as_copy: bool):
        target = unique_path(self.path.with_name(f"{self.path.stem}_edited{self.path.suffix}")) \
            if as_copy else self.path
        if self.canvas.img.save(str(target)):
            self.saved = target
            self.accept()
        else:
            ask(self, "Couldn't save", "The image could not be written. The file may be open elsewhere.",
                [("OK", "primary")])

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Z and e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.canvas.do_undo()
        else:
            super().keyPressEvent(e)

    def reject(self):
        if self.canvas.undo and ask(self, "Discard your changes?",
                                    "This screenshot has edits you haven't saved.",
                                    [("Keep editing", "primary"), ("Discard", "danger")]) != 1:
            return
        super().reject()


class AudioLanes(QWidget):
    """The clip's own sound (fixed) and one lane per music track. Drag a track to move it, drag
    its edges to trim it, right-click for more; the last lane adds another track."""
    MIN_MS = 200

    def __init__(self, win):
        super().__init__()
        self.win, self.pics, self.keys, self.drag, self.sel = win, {}, {}, None, -1
        self.setMouseTracking(True)
        self.refresh()

    def _lane(self) -> int:
        n = len(self.win.tracks)
        return 36 if n <= 1 else 28 if n <= 3 else 22

    def refresh(self):
        h = 4 + (len(self.win.tracks) + 2) * self._lane()
        if self.maximumHeight() != h:
            self.setFixedHeight(h)
        self.update()

    def sync(self):
        w = self.win
        want = {"video": w.current_path}
        for t in w.tracks:
            want[str(t["path"])] = t["path"]
        for k in [k for k in self.keys if k not in want]:     # files no longer used
            self.keys.pop(k)
            self.pics.pop(k, None)
        for k, path in want.items():
            if self.keys.get(k) != path:
                self.keys[k] = path
                self.pics.pop(k, None)
                if path:
                    self._render(k, path)
        self.refresh()
        w._sync_track_vols()

    def _render(self, key, path):
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            return
        out = APP_DIR / f"wave_{hashlib.md5(key.encode('utf-8', 'replace')).hexdigest()[:12]}.png"
        out.unlink(missing_ok=True)
        proc = QProcess(self)

        def done(*_a):
            if self.keys.get(key) != path:
                return
            self.pics[key] = QPixmap(str(out))
            out.unlink(missing_ok=True)
            log = bytes(proc.readAllStandardError()).decode("utf-8", "replace")
            m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", log)
            if key != "video" and m:
                length = int((int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])) * 1000)
                for t in self.win.tracks:
                    if t["path"] == path and not t["len"]:
                        t["len"] = t["out"] = length
            self.update()

        proc.finished.connect(done)
        proc.start(ffmpeg, ["-y", "-i", str(path), "-filter_complex",
                            "showwavespic=s=1600x32:colors=white", "-frames:v", "1", str(out)])

    def _span(self, t):
        """Left and right edge of a track's bar."""
        tl = self.win.timeline
        return tl._x(t["at"]), tl._x(min(tl.duration, t["at"] + t["out"] - t["in"]))

    def _row_of(self, y):
        lane = self._lane()
        r = int((y - 4) // lane)
        if y < 4 or (y - 4) % lane >= lane - 4 or r > len(self.win.tracks) + 1:
            return None
        return r

    def _index(self, row):
        """Track index for a lane row (None for the clip lane, the add lane or nothing)."""
        n = len(self.win.tracks)
        return row - 1 if row is not None and 1 <= row <= n else None

    def _mode(self, t, x):
        a, b = self._span(t)
        if abs(x - a) <= 8:
            return "in"
        if abs(x - b) <= 8:
            return "out"
        return "move" if a < x < b else None

    def paintEvent(self, _e):
        w, tl = self.win, self.win.timeline
        if not w.current_path or tl.duration <= 0:
            return
        p = QPainter(self)
        lane, n = self._lane(), len(w.tracks)
        bh = lane - 4
        left, right = tl._x(0), tl._x(tl.duration)
        for row in range(n + 2):
            y = 4 + row * lane
            p.fillRect(QRectF(left, y, right - left, bh), T("#1b181c"))
            idx = self._index(row)
            if row == 0:
                pm = self.pics.get("video")
                p.fillRect(QRectF(left, y, right - left, bh), T("#ff6a00", 90))
                if pm is not None and not pm.isNull():
                    p.drawPixmap(QRectF(left, y, right - left, bh), pm, QRectF(pm.rect()))
                text = "Clip audio" + (" (muted)" if w.mute_audio else "")
            elif idx is None:
                text = "+  Click to add music"
            else:
                t = w.tracks[idx]
                a, b = self._span(t)
                p.fillRect(QRectF(a, y, b - a, bh), T("#ff6a00", 190 if idx == self.sel else 140))
                pm = self.pics.get(str(t["path"]))
                if pm is not None and not pm.isNull() and t["len"]:
                    per = pm.width() / t["len"]
                    shown = min(tl.duration - t["at"], t["out"] - t["in"])
                    p.drawPixmap(QRectF(a, y, b - a, bh), pm,
                                 QRectF(t["in"] * per, 0, shown * per, pm.height()))
                p.fillRect(QRectF(a, y, 5, bh), T("#ffffff"))
                p.fillRect(QRectF(b - 5, y, 5, bh), T("#ffffff"))
                text = t["path"].name
            p.setPen(T("#f1ece8"))
            p.drawText(QRectF(left + 10, y, right - left, bh), Qt.AlignmentFlag.AlignVCenter, text)

    def mousePressEvent(self, e):
        w = self.win
        if e.button() != Qt.MouseButton.LeftButton or not w.current_path or w.timeline.duration <= 0:
            return
        row = self._row_of(e.position().y())
        if row is None or row == 0:
            return
        idx = self._index(row)
        if idx is None:
            w.add_audio()
            return
        self.sel = idx
        t = w.tracks[idx]
        mode = self._mode(t, e.position().x())
        if mode:
            self.drag = (idx, mode, w.timeline._ms(e.position().x()), t["at"], t["in"], t["out"])
        self.update()

    def mouseMoveEvent(self, e):
        w, x = self.win, e.position().x()
        if not self.drag:
            row = self._row_of(e.position().y())
            idx = self._index(row)
            mode = self._mode(w.tracks[idx], x) if idx is not None else None
            add = row is not None and row > 0 and idx is None
            self.setCursor(Qt.CursorShape.SizeHorCursor if mode in ("in", "out") else
                           Qt.CursorShape.OpenHandCursor if mode else
                           Qt.CursorShape.PointingHandCursor if add else Qt.CursorShape.ArrowCursor)
            return
        idx, mode, ms, at, m_in, m_out = self.drag
        if idx >= len(w.tracks):
            self.drag = None
            return
        t = w.tracks[idx]
        d = w.timeline._ms(x) - ms
        if mode == "move":
            t["at"] = max(0, min(at + d, w.timeline.duration - 200))
        elif mode == "in":
            d = max(-m_in, -at, min(d, m_out - m_in - self.MIN_MS))
            t["in"], t["at"] = m_in + d, at + d
        else:
            t["out"] = max(m_in + self.MIN_MS, min(m_out + d, t["len"] or m_out))
        self.update()

    def mouseReleaseEvent(self, _e):
        self.drag = None

    def contextMenuEvent(self, e):
        w = self.win
        idx = self._index(self._row_of(e.pos().y()))
        if idx is None:
            return
        self.sel = idx
        self.update()
        menu = QMenu(self)
        menu.addAction("Change music file...", lambda: w.change_audio(idx))
        menu.addAction("Duplicate", lambda: w.duplicate_audio(idx))
        menu.addAction("Remove track", lambda: w.remove_audio(idx))
        menu.exec(e.globalPos())


IMG_COLOR = QColor("#2fb6a8")


class ImageLanes(QWidget):
    """One lane per image layer (front-most on top). Drag a bar to move it, drag its edges
    to trim it, double-click for position / size / opacity, right-click for more."""
    MIN_MS = 200

    def __init__(self, win):
        super().__init__()
        self.win, self.drag, self.sel = win, None, -1
        self.setMouseTracking(True)
        self.refresh()

    def _lane(self) -> int:
        n = len(self.win.img_layers)
        return 36 if n <= 2 else 28 if n <= 5 else 22

    def refresh(self):
        self.setFixedHeight(4 + (len(self.win.img_layers) + 1) * self._lane())
        self.update()

    def _bar(self, layer):
        tl = self.win.timeline
        return tl._x(layer["at"]), tl._x(min(tl.duration, layer["at"] + layer["dur"]))

    def _row_of(self, y):
        lane = self._lane()
        r = int((y - 4) // lane)
        if y < 4 or (y - 4) % lane >= lane - 4 or r > len(self.win.img_layers):
            return None
        return r

    def _index(self, row):
        """Layer index for a lane row; None for the add lane or empty space."""
        n = len(self.win.img_layers)
        return n - 1 - row if row is not None and row < n else None

    def _mode(self, layer, x):
        a, b = self._bar(layer)
        if abs(x - a) <= 8:
            return "in"
        if abs(x - b) <= 8:
            return "out"
        return "move" if a < x < b else None

    def paintEvent(self, _e):
        w, tl = self.win, self.win.timeline
        if not w.current_path or tl.duration <= 0:
            return
        p = QPainter(self)
        lane, n = self._lane(), len(w.img_layers)
        bh = lane - 4
        left, right = tl._x(0), tl._x(tl.duration)
        for row in range(n + 1):
            y = 4 + row * lane
            p.fillRect(QRectF(left, y, right - left, bh), T("#1b181c"))
            idx = self._index(row)
            if idx is None:
                p.setPen(T("#f1ece8"))
                p.drawText(QRectF(left + 10, y, right - left, bh), Qt.AlignmentFlag.AlignVCenter,
                           "+  Click to add an image layer")
                continue
            layer = w.img_layers[idx]
            a, b = self._bar(layer)
            c = QColor(IMG_COLOR)
            c.setAlpha(235 if idx == self.sel else 150)
            p.fillRect(QRectF(a, y, b - a, bh), c)
            p.fillRect(QRectF(a, y, 5, bh), QColor("#ffffff"))
            p.fillRect(QRectF(b - 5, y, 5, bh), QColor("#ffffff"))
            p.save()
            p.setClipRect(QRectF(a + 6, y, max(0.0, b - a - 12), bh))
            x = a + 10
            pm = w.layer_thumb(layer["path"], bh - 4)
            if pm is not None:
                p.drawPixmap(int(x), int(y + 2), pm)
                x += pm.width() + 8
            p.setPen(QColor("#ffffff"))
            p.drawText(QRectF(x, y, max(0.0, b - x), bh), Qt.AlignmentFlag.AlignVCenter,
                       layer["path"].name)
            p.restore()

    def mousePressEvent(self, e):
        w = self.win
        if e.button() != Qt.MouseButton.LeftButton or not w.current_path or w.timeline.duration <= 0:
            return
        row = self._row_of(e.position().y())
        if row is None:
            return
        idx = self._index(row)
        if idx is None:
            w.add_image_layer()
            return
        self.sel = idx
        layer = w.img_layers[idx]
        mode = self._mode(layer, e.position().x())
        if mode:
            pos = w.player.get_time()
            if not layer["at"] <= pos < layer["at"] + layer["dur"]:
                w._request_seek(layer["at"])         # jump to it so it shows in the preview
                w._flush_seek()
            self.drag = (idx, mode, w.timeline._ms(e.position().x()), layer["at"], layer["dur"])
        self.update()

    def mouseMoveEvent(self, e):
        w, tl, x = self.win, self.win.timeline, e.position().x()
        if not self.drag:
            row = self._row_of(e.position().y())
            idx = self._index(row)
            mode = self._mode(w.img_layers[idx], x) if idx is not None else None
            add = row is not None and idx is None
            self.setCursor(Qt.CursorShape.SizeHorCursor if mode in ("in", "out") else
                           Qt.CursorShape.OpenHandCursor if mode else
                           Qt.CursorShape.PointingHandCursor if add else Qt.CursorShape.ArrowCursor)
            return
        idx, mode, ms, at, dur = self.drag
        if idx >= len(w.img_layers):
            self.drag = None
            return
        layer = w.img_layers[idx]
        d = tl._ms(x) - ms
        if mode == "move":
            layer["at"] = max(0, min(at + d, tl.duration - dur))
        elif mode == "in":
            d = max(-at, min(d, dur - self.MIN_MS))
            layer["at"], layer["dur"] = at + d, dur - d
        else:
            layer["dur"] = max(self.MIN_MS, min(dur + d, tl.duration - at))
        self.update()

    def mouseReleaseEvent(self, _e):
        self.drag = None

    def mouseDoubleClickEvent(self, e):
        idx = self._index(self._row_of(e.position().y()))
        if idx is not None and e.button() == Qt.MouseButton.LeftButton:
            self.drag = None
            self.win.edit_image_layer(idx)

    def contextMenuEvent(self, e):
        w = self.win
        idx = self._index(self._row_of(e.pos().y()))
        if idx is None:
            return
        self.sel = idx
        self.update()
        w.layer_menu(idx, e.globalPos())


class ImageOverlay(QWidget):
    """Transparent window over the video that draws the image layers and lets you edit them
    right on the picture: drag to move, drag a corner to resize, scroll to resize, double-click
    for details, right-click for the menu. A mask keeps it click-through everywhere else, so the
    video underneath still responds to clicks. (VLC paints into a native surface, so Qt widgets
    can't be drawn over it any other way.)"""
    GRAB = 7          # half-size of a corner handle
    SNAP = 7          # pixels within which a layer snaps to the frame centre / edges

    def __init__(self, win):
        super().__init__(win, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowDoesNotAcceptFocus
                         | Qt.WindowType.NoDropShadowWindowHint)
        self.win = win
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setMouseTracking(True)
        self.items, self.key = [], None      # items: (layer index, pixmap, QRectF, opacity)
        self.frame = QRectF()                # where the video picture sits inside this window
        self.drag, self.guides = None, []

    # ---- geometry helpers ----
    def _corners(self, r: QRectF) -> dict:
        return {"tl": r.topLeft(), "tr": r.topRight(), "bl": r.bottomLeft(), "br": r.bottomRight()}

    def _hit(self, pos):
        sel = self.win.img_lanes.sel
        for idx, _pm, r, _op in self.items:
            if idx == sel:
                for name, pt in self._corners(r).items():
                    if abs(pos.x() - pt.x()) <= self.GRAB + 2 and abs(pos.y() - pt.y()) <= self.GRAB + 2:
                        return idx, name
        for idx, _pm, r, _op in reversed(self.items):          # front-most first
            if r.contains(pos):
                return idx, "move"
        return None, None

    def _place(self, layer, left, top, w, h):
        """Store a rectangle (in window pixels) as the layer's size and position."""
        f = self.frame
        layer["size"] = max(0.03, min(1.0, w / f.width()))
        free_x, free_y = f.width() - w, f.height() - h
        layer["x"] = max(0.0, min(1.0, (left - f.left()) / free_x)) if free_x > 1 else 0.5
        layer["y"] = max(0.0, min(1.0, (top - f.top()) / free_y)) if free_y > 1 else 0.5

    def _snap(self, left, top, w, h):
        f, s = self.frame, self.SNAP
        self.guides = []
        for edge, size, lo, hi, vertical in ((left, w, f.left(), f.right(), True),
                                             (top, h, f.top(), f.bottom(), False)):
            for cand, target in ((edge, lo), (edge + size / 2, (lo + hi) / 2), (edge + size, hi)):
                if abs(cand - target) <= s:
                    shift = target - cand
                    if vertical:
                        left += shift
                    else:
                        top += shift
                    self.guides.append(("v" if vertical else "h", target))
                    break
        return left, top

    # ---- painting ----
    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        sel = self.win.img_lanes.sel
        for _idx, pm, rect, opacity in self.items:
            p.setOpacity(opacity)
            p.drawPixmap(rect, pm, QRectF(pm.rect()))
        p.setOpacity(1.0)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for kind, v in self.guides:
            p.setPen(QPen(QColor("#ffffff"), 1, Qt.PenStyle.DashLine))
            f = self.frame
            p.drawLine(QPointF(v, f.top()), QPointF(v, f.bottom())) if kind == "v" else \
                p.drawLine(QPointF(f.left(), v), QPointF(f.right(), v))
        for idx, _pm, rect, _op in self.items:
            if idx != sel:
                continue
            p.setPen(QPen(IMG_COLOR, 2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(rect)
            p.setBrush(QColor("#ffffff"))
            for pt in self._corners(rect).values():
                p.drawRect(QRectF(pt.x() - self.GRAB, pt.y() - self.GRAB, 2 * self.GRAB, 2 * self.GRAB))

    # ---- mouse ----
    def mousePressEvent(self, e):
        idx, kind = self._hit(e.position())
        if idx is None or e.button() != Qt.MouseButton.LeftButton:
            return
        w = self.win
        w.img_lanes.sel = idx
        w.img_lanes.update()
        rect = next(r for i, _pm, r, _op in self.items if i == idx)
        self.drag = (kind, idx, e.position(), QRectF(rect))
        w._overlay_sync()

    def mouseMoveEvent(self, e):
        pos = e.position()
        if not self.drag:
            idx, kind = self._hit(pos)
            self.setCursor({"tl": Qt.CursorShape.SizeFDiagCursor, "br": Qt.CursorShape.SizeFDiagCursor,
                            "tr": Qt.CursorShape.SizeBDiagCursor, "bl": Qt.CursorShape.SizeBDiagCursor,
                            "move": Qt.CursorShape.SizeAllCursor}.get(kind, Qt.CursorShape.ArrowCursor))
            return
        kind, idx, p0, r0 = self.drag
        if idx >= len(self.win.img_layers):
            self.drag = None
            return
        layer = self.win.img_layers[idx]
        if kind == "move":
            left, top = self._snap(r0.left() + pos.x() - p0.x(), r0.top() + pos.y() - p0.y(),
                                   r0.width(), r0.height())
            self._place(layer, left, top, r0.width(), r0.height())
        else:
            self.guides = []
            aspect = r0.height() / r0.width()
            ax = r0.right() if kind in ("tl", "bl") else r0.left()      # the corner that stays put
            ay = r0.bottom() if kind in ("tl", "tr") else r0.top()
            w = abs(pos.x() - ax)
            w = max(24.0, min(w, self.frame.width(), self.frame.height() / aspect))
            h = w * aspect
            left = ax - w if kind in ("tl", "bl") else ax
            top = ay - h if kind in ("tl", "tr") else ay
            self._place(layer, left, top, w, h)
        self.win._overlay_sync()

    def mouseReleaseEvent(self, _e):
        self.drag, self.guides = None, []
        self.win._overlay_sync()
        self.update()

    def mouseDoubleClickEvent(self, e):
        idx, _kind = self._hit(e.position())
        if idx is not None:
            self.drag = None
            self.win.edit_image_layer(idx)

    def wheelEvent(self, e):
        idx, _kind = self._hit(e.position())
        if idx is None:
            return
        layer = self.win.img_layers[idx]
        rect = next(r for i, _pm, r, _op in self.items if i == idx)
        factor = 1.06 ** (e.angleDelta().y() / 120)
        w = max(24.0, min(rect.width() * factor, self.frame.width(), self.frame.height() * rect.width() / rect.height()))
        h = w * rect.height() / rect.width()
        c = rect.center()
        self._place(layer, c.x() - w / 2, c.y() - h / 2, w, h)
        self.win.img_lanes.sel = idx
        self.win._overlay_sync()

    def contextMenuEvent(self, e):
        idx, _kind = self._hit(QPointF(e.pos()))
        if idx is not None:
            self.win.img_lanes.sel = idx
            self.win.layer_menu(idx, e.globalPos())


class CardGrid(QWidget):
    """Responsive grid of cards that reflows as the window is resized."""

    GAP = 16

    def __init__(self):
        super().__init__()
        self.setObjectName("gridhost")
        self.cards: list[VideoCard] = []
        self.cols = 0
        from PyQt6.QtWidgets import QGridLayout
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(self.GAP)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)

    def setCards(self, cards: list):
        for c in self.cards:
            self.grid.removeWidget(c)
            c.hide()
            c.deleteLater()
        self.cards = cards
        self._reflow(force=True)

    def _reflow(self, force: bool = False):
        cols = max(1, (self.width() + self.GAP) // (VideoCard.W + self.GAP))
        if cols == self.cols and not force:
            return
        self.cols = cols
        for c in self.cards:
            self.grid.removeWidget(c)
        row = col = 0
        for c in self.cards:
            if isinstance(c, FolderHead):        # folder heading: full row
                row += 1 if col else 0
                c.setFixedWidth(cols * (VideoCard.W + self.GAP) - self.GAP)
                self.grid.addWidget(c, row, 0, 1, cols)
                row, col = row + 1, 0
            else:
                self.grid.addWidget(c, row, col)
                col += 1
                if col == cols:
                    row, col = row + 1, 0
            c.show()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._reflow()

    def selected(self) -> list[Path]:
        return [c.path for c in self.cards if getattr(c, "selected", False)]

    def clear_selection(self):
        for c in self.cards:
            if isinstance(c, VideoCard):
                c.selected = False
                c.update()

    # drag on empty space = box-select
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self.clear_selection()
            self.origin = e.position().toPoint()
            self.band = QRubberBand(QRubberBand.Shape.Rectangle, self)
            self.band.setGeometry(QRect(self.origin, self.origin))
            self.band.show()

    def mouseMoveEvent(self, e):
        if getattr(self, "band", None):
            area = QRect(self.origin, e.position().toPoint()).normalized()
            self.band.setGeometry(area)
            for c in self.cards:
                if isinstance(c, VideoCard):
                    c.selected = area.intersects(c.geometry())
                    c.update()

    def mouseReleaseEvent(self, _e):
        if getattr(self, "band", None):
            self.band.hide()
            self.band.deleteLater()
            self.band = None


class HeroDrop(QWidget):
    """Big 'drop a video here' strip on the home screen."""

    clicked = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.active = False
        self._hover = False
        self.setFixedHeight(112)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def setActive(self, on: bool):
        if on != self.active:
            self.active = on
            self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        lit = self.active or self._hover
        p.setPen(QPen(ACCENT if lit else T("#352f35"), 1.6, Qt.PenStyle.DashLine))
        p.setBrush(T("#ff6a00", 28) if lit else T("#0e0c0e"))
        p.drawRoundedRect(box, 16, 16)

        circle = QRectF(box.left() + 28, box.center().y() - 29, 58, 58)
        g = QLinearGradient(circle.topLeft(), circle.bottomRight())
        g.setColorAt(0, ACCENT_HI)
        g.setColorAt(1, ACCENT_LO)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(g)
        p.drawEllipse(circle)
        draw_icon(p, "play", circle, QColor("white"))

        x = circle.right() + 22
        f = QFont(self.font())
        f.setPointSize(13)
        f.setWeight(QFont.Weight.DemiBold)
        p.setFont(f)
        p.setPen(QColor(TEXT))
        p.drawText(QRectF(x, box.center().y() - 28, box.width() - x, 30),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   "Drop a video here to start a new edit")
        f.setPointSize(10)
        f.setWeight(QFont.Weight.Normal)
        p.setFont(f)
        p.setPen(QColor(MUTED))
        p.drawText(QRectF(x, box.center().y() + 4, box.width() - x, 26),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   "or click to browse   -   MP4, MKV, MOV, WEBM and more")


class HomePage(QWidget):
    openPath = pyqtSignal(str)
    newEdit = pyqtSignal()

    def __init__(self, settings: Settings, loader: ThumbLoader):
        super().__init__()
        self.setObjectName("home")
        self.settings = settings
        self.loader = loader
        self.tab = "edits"
        self.loader.ready.connect(self._thumb_ready)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(36, 28, 36, 20)
        lay.setSpacing(18)

        # Header
        head = QHBoxLayout()
        head.setSpacing(14)
        logo = QLabel()
        mk = mark_pixmap_h(38)
        logo.setPixmap(mk)
        logo.setFixedSize(mk.size())
        titles = QVBoxLayout()
        titles.setSpacing(0)
        h1 = QLabel("VibePlayer")
        h1.setObjectName("h1")
        sub = QLabel("Play it. Trim it. Share the vibe.")
        sub.setObjectName("sub")
        titles.addWidget(h1)
        titles.addWidget(sub)
        self.btn_new = QPushButton("New edit")
        self.btn_new.setObjectName("primary")
        self.btn_new.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_new.setMinimumHeight(40)
        self.btn_new.clicked.connect(self.newEdit)
        head.addWidget(logo)
        head.addLayout(titles)
        head.addStretch(1)
        keys = QPushButton("Shortcuts  (H)")
        keys.setObjectName("link")
        keys.clicked.connect(lambda: show_shortcuts(self))
        head.addWidget(keys)
        tint = QPushButton("Color")
        tint.setObjectName("link")
        tint.clicked.connect(lambda: self._pick_accent(tint))
        head.addWidget(tint)
        head.addWidget(self.btn_new)
        lay.addLayout(head)

        # Drop strip
        self.hero = HeroDrop()
        self.hero.clicked.connect(self.newEdit)
        lay.addWidget(self.hero)

        # Section row
        row = QHBoxLayout()
        row.setSpacing(4)
        self.tab_edits = QPushButton("Your edits")
        self.tab_draft = QPushButton("Editing")
        self.tab_recent = QPushButton("Recent")
        self.tab_folders = QPushButton("Folders")
        self.tab_shots = QPushButton("Screenshots")
        self.tab_trash = QPushButton("Trash")
        group = QButtonGroup(self)
        group.setExclusive(True)
        for b, name in ((self.tab_edits, "edits"), (self.tab_draft, "draft"), (self.tab_recent, "recent"),
                        (self.tab_folders, "folders"),
                        (self.tab_shots, "shots"),
                        (self.tab_trash, "trash")):
            b.setObjectName("tab")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            group.addButton(b)
            b.clicked.connect(lambda _c=False, n=name: self._set_tab(n))
        self.tab_edits.setChecked(True)
        self.lbl_folder = QLabel("")
        self.lbl_folder.setObjectName("path")
        self.btn_open_folder = QPushButton("Open folder")
        self.btn_change_folder = QPushButton("Change folder")
        for b in (self.btn_open_folder, self.btn_change_folder):
            b.setObjectName("link")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_folder.clicked.connect(self._open_folder)
        self.btn_change_folder.clicked.connect(self._change_folder)
        row.addWidget(self.tab_edits)
        row.addWidget(self.tab_draft)
        row.addWidget(self.tab_recent)
        row.addWidget(self.tab_folders)
        row.addWidget(self.tab_shots)
        row.addWidget(self.tab_trash)
        row.addStretch(1)
        self.btn_add_folder = QPushButton("Add folder")
        self.btn_remove_folder = QPushButton("Remove folder")
        for b in (self.btn_add_folder, self.btn_remove_folder):
            b.setObjectName("link")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            row.addWidget(b)
        self.btn_new_folder = QPushButton("New folder")
        self.btn_new_folder.setObjectName("link")
        self.btn_new_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_new_folder.clicked.connect(self._new_folder)
        row.addWidget(self.btn_new_folder)
        self.btn_unhide = QPushButton("Show hidden")
        self.btn_unhide.setObjectName("link")
        self.btn_unhide.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_unhide.clicked.connect(self._unhide_all)
        row.addWidget(self.btn_unhide)
        self.btn_empty = QPushButton("Empty trash")
        self.btn_empty.setObjectName("link")
        self.btn_empty.clicked.connect(lambda: self._destroy(self.list_trash()))
        row.addWidget(self.btn_empty)
        self.btn_add_folder.clicked.connect(lambda _c=False: self.add_folder())
        self.btn_remove_folder.clicked.connect(self._remove_folder_menu)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search clips")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedWidth(170)
        self.search.textChanged.connect(lambda _t: self.refresh())
        row.addWidget(self.search)
        row.addSpacing(8)
        row.addWidget(self.lbl_folder)
        row.addWidget(self.btn_open_folder)
        row.addWidget(self.btn_change_folder)
        lay.addLayout(row)

        # Grid + empty state
        self.grid = CardGrid()
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        self.scroll.setWidget(self.grid)
        self.empty = QLabel("")
        self.empty.setObjectName("empty")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        lay.addWidget(self.scroll, 1)
        lay.addWidget(self.empty, 1)

        self.refresh()

    def paintEvent(self, _):
        # soft orange glow in the corner: the "vibe"
        p = QPainter(self)
        w = self.width()
        g = QRadialGradient(QPointF(w * 0.12, -30), max(420, w * 0.5))
        g.setColorAt(0, T("#ff6a00", 52))
        g.setColorAt(1, T("#ff6a00", 0))
        p.fillRect(self.rect(), g)

    # ---- behaviour -----------------------------------------------------
    def _set_tab(self, name: str):
        self.tab = name
        self.refresh()

    def refresh(self):
        edits = self.tab == "edits"
        self.tab_draft.setText("Editing  •" if getattr(self.window(), "draft", None) else "Editing")
        paths = (self.list_trash() if self.tab == "trash" else
                 self.list_shots() if self.tab == "shots" else
                 self.list_draft() if self.tab == "draft" else
                 self.settings.list_library() if edits else
                 self.settings.list_folders() if self.tab == "folders" else
                 self.settings.list_recent())
        win = self.window()
        if getattr(win, "export_proc", None) is not None:
            paths = [p for p in paths if p != Path(win.export_out)]
        query = self.search.text().strip().lower()
        if query:
            paths = [p for p in paths if query in p.name.lower()]
        lib = self.settings.library_dir
        mine = self.settings.my_folders() if edits else []
        targets = [(d.name, d) for d in mine] + [("Unsorted", lib)] if mine else []

        def make(p, group_key=""):
            c = VideoCard(p, self.settings, self.loader)
            c.group_key = group_key
            c.setAcceptDrops(self.tab != "trash")
            c.reorderDrop.connect(self._card_drop)
            if self.tab == "shots":
                c.opened.connect(lambda s: QTimer.singleShot(0, lambda: self._edit_shot(s)))
            elif self.tab == "draft":
                c.opened.connect(lambda _s: QTimer.singleShot(0, self.window().resume_draft))
                c.can_delete = False
                c.hide_label = "Discard this edit"
            elif self.tab != "trash":
                c.opened.connect(self.openPath)
            c.in_trash = self.tab == "trash"
            c.dragRequested.connect(self._drag)
            c.bulkMenu.connect(self._bulk_menu)
            c.revealRequested.connect(lambda s: reveal_or_warn(self, Path(s)))
            c.copyRequested.connect(lambda s: copy_file_to_clipboard(Path(s)))
            c.deleteRequested.connect(self._delete)
            c.moveRequested.connect(self._move)
            c.renameRequested.connect(lambda s: QTimer.singleShot(0, lambda: self._rename(s)))
            c.move_targets = targets
            c.hideRequested.connect(self._hide)
            c.can_hide = self.tab in ("recent", "draft")
            return c

        groups = []                              # (heading, tooltip, files)
        if self.tab == "folders":
            for d in map(Path, self.settings.data.get("folders", [])):
                groups.append((d.name or str(d), str(d), [p for p in paths if p.parent == d]))
        elif mine:
            groups = [(d.name, str(d), [p for p in paths if p.parent == d]) for d in mine]
            groups.append(("Unsorted", str(lib), [p for p in paths if p.parent not in mine]))
        else:
            groups = [("", "", paths)]

        closed = set(self.settings.data.get("collapsed", []))
        order = self._folder_order()
        cards = []
        for name, tip, files in groups:
            if name and (files or (edits and not query)):
                color = self.settings.data.get("colors", {}).get(tip, "")
                head = FolderHead(name, len(files), color, tip in closed and not query)
                head.path = tip if tip in order and len(order) > 1 and not query else ""
                head.reordered.connect(lambda src, d=tip: QTimer.singleShot(0, lambda: self._reorder(src, d)))
                head.toggled.connect(lambda d=tip: self._toggle_folder(d))
                head.menuRequested.connect(lambda pos, d=tip: self._folder_menu(pos, Path(d)))
                head.dropped.connect(lambda fs, d=tip: QTimer.singleShot(
                    0, lambda: self._move_many(fs, d)))
                cards.append(head)
            if query or not name or tip not in closed:
                gkey = f"{self.tab}|{tip}"
                saved = self.settings.data.get("video_order", {}).get(gkey)
                if saved:                      # your own order; files not in it (new ones) go first
                    pos = {p: i for i, p in enumerate(saved)}
                    files = sorted(files, key=lambda p: pos.get(str(p), -1))
                cards += [make(p, gkey) for p in files]
        self.grid.setCards(cards)

        has = bool(cards)
        self.scroll.setVisible(has)
        self.empty.setVisible(not has)
        if query:
            self.empty.setText("No clips match your search.")
        elif edits:
            self.empty.setText("No edits yet.\nOpen a video, trim it and press Export clip.\n"
                               "Your clips will show up here.")
        elif self.tab == "folders":
            self.empty.setText("Press Add folder, or drop a folder here, to see its videos.")
        elif self.tab == "draft":
            self.empty.setText("Nothing being edited.\nWhen you go back to the library with changes you haven't\n"
                               "exported, your latest edit waits here so you can pick it up again.")
        elif self.tab == "shots":
            self.empty.setText("No screenshots yet.\nPress S while watching a video to take one.")
        else:
            self.empty.setText("Videos you open will show up here.")
        folders = self.settings.data.get("folders", [])
        self.btn_new_folder.setVisible(edits)
        self.btn_empty.setVisible(self.tab == "trash" and bool(paths))
        self.btn_unhide.setVisible(self.tab == "recent" and bool(self.settings.data.get("hidden")))
        self.btn_add_folder.setVisible(self.tab == "folders")
        self.btn_remove_folder.setVisible(self.tab == "folders" and bool(folders))
        shots = self.tab == "shots"
        here = self.settings.shots_dir if shots else self.settings.library_dir
        self.lbl_folder.setVisible(edits or shots)
        self.btn_open_folder.setVisible(edits or shots)
        self.btn_change_folder.setVisible(edits or shots)
        self.lbl_folder.setText(self._short(str(here), 30))
        self.lbl_folder.setToolTip(str(here))

    def add_folder(self, folder=""):
        """Add one folder, a list of folders, or (no argument) pick several in a dialog."""
        if not folder:
            d = QFileDialog(self, "Add video folders (Ctrl+click or Shift+click to pick several)",
                            str(Path.home()))
            d.setFileMode(QFileDialog.FileMode.Directory)
            d.setOption(QFileDialog.Option.DontUseNativeDialog, True)
            d.setOption(QFileDialog.Option.ShowDirsOnly, False)
            for view in d.findChildren((QListView, QTreeView)):   # allow selecting more than one
                view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
            d.resize(860, 540)
            folder = d.selectedFiles() if d.exec() else []
        chosen = [folder] if isinstance(folder, str) else list(folder)
        chosen = [c for c in chosen if c]
        if not chosen:
            return
        folders = self.settings.data.setdefault("folders", [])
        for f in chosen:
            f = str(Path(f))
            if f not in folders:
                folders.append(f)
        self.settings.save()
        self.tab_folders.setChecked(True)
        self._set_tab("folders")

    def contextMenuEvent(self, e):
        """Right-click on empty space."""
        menu = QMenu(self)
        hidden = self.settings.data.get("hidden", [])
        if self.tab == "edits":
            menu.addAction("New folder", self._new_folder)
        elif self.tab == "folders":
            menu.addAction("Add folder", lambda: self.add_folder())
        elif hidden:
            menu.addAction(f"Show hidden videos again ({len(hidden)})", self._unhide_all)
        if menu.actions():
            menu.exec(e.globalPos())

    def _card_drop(self, files: list, target: str):
        QTimer.singleShot(0, lambda: self._do_card_drop(files, target))

    def _do_card_drop(self, files: list, target: str):
        """Dropped on another video: put the dragged ones next to it (or move them into its folder)."""
        if self.search.text().strip():
            return
        card = next((c for c in self.grid.cards if isinstance(c, VideoCard) and str(c.path) == target), None)
        if card is None:
            return
        same = [str(c.path) for c in self.grid.cards
                if isinstance(c, VideoCard) and c.group_key == card.group_key]
        outsiders = [f for f in files if f not in same]
        if outsiders:
            if self.tab == "edits":
                self._move_many(outsiders, str(card.path.parent))
            return
        moving = [p for p in same if p in files]
        if not moving or target in moving:
            return
        rest = [p for p in same if p not in moving]
        at = rest.index(target) + (1 if same.index(moving[0]) < same.index(target) else 0)
        rest[at:at] = moving
        self.settings.data.setdefault("video_order", {})[card.group_key] = rest
        self.settings.save()
        self.refresh()

    def _rename_folder(self, folder: str):
        old = Path(folder)
        name, ok = QInputDialog.getText(self, "Rename folder", "New name:",
                                        QLineEdit.EchoMode.Normal, old.name)
        name = name.strip().rstrip(".")
        if not ok or not name or name == old.name:
            return
        new = old.with_name(name)
        problem = ""
        if any(ch in '<>:"/\\|?*' for ch in name):
            problem = 'A name cannot contain < > : " / \\ | ? *'
        elif name.lower() == "screenshots" or name.startswith("."):
            problem = f'"{name}" can\'t be used as a folder name here.'
        elif new.exists() and not new.samefile(old):
            problem = f'"{name}" already exists.'
        else:
            try:
                old.rename(new)
                self.settings.folder_renamed(str(old), str(new))
            except OSError:
                problem = "A video in it may be open in another program."
        if problem:
            ask(self, "Couldn't rename", problem, [("OK", "primary")])
        self.refresh()

    def _folder_order(self) -> list:
        """The folders you can reorder on this tab, in their current order."""
        if self.tab == "folders":
            return [str(Path(f)) for f in self.settings.data.get("folders", [])]
        if self.tab == "edits":
            return [str(d) for d in self.settings.my_folders()]
        return []

    def _reorder(self, src: str, dst: str = "", step: int = 0):
        """Move a folder to where `dst` is, or by `step` places (use a big number for the ends)."""
        order = self._folder_order()
        if src not in order:
            return
        i = order.index(src)
        if dst:
            if dst not in order or dst == src:
                return
            j = order.index(dst)
        else:
            j = max(0, min(len(order) - 1, i + step))
        order.insert(j, order.pop(i))
        self.settings.data["folders" if self.tab == "folders" else "folder_order"] = order
        self.settings.save()
        self.refresh()

    def _folder_menu(self, pos, folder: Path):
        menu = QMenu(self)
        menu.addAction("Open folder location", lambda: open_folder_or_warn(self, folder))
        order, key = self._folder_order(), str(folder)
        if self.tab == "edits" and folder in self.settings.my_folders():
            menu.addAction("Rename folder...", lambda: QTimer.singleShot(
                0, lambda: self._rename_folder(key)))
        if key in order and len(order) > 1:
            i = order.index(key)
            for label, step, ok in (("Move to top", -999, i > 0), ("Move up", -1, i > 0),
                                    ("Move down", 1, i < len(order) - 1),
                                    ("Move to bottom", 999, i < len(order) - 1)):
                menu.addAction(label, lambda st=step: QTimer.singleShot(
                    0, lambda: self._reorder(key, step=st))).setEnabled(ok)
        colors = menu.addMenu("Color")
        for label, value in COLORS.items():
            swatch = QPixmap(14, 14)
            swatch.fill(QColor(value or "#55505a"))
            colors.addAction(QIcon(swatch), label,
                             lambda _c=False, v=value: self._set_color(str(folder), v))
        # never offer to delete a drive, a main user folder or the library itself
        home, lib = Path.home(), self.settings.library_dir
        main = ("desktop", "documents", "downloads", "videos", "pictures", "music")
        protected = (folder == folder.parent or folder == home or folder in home.parents
                     or folder.parent == home or folder == lib or folder in lib.parents
                     or (folder.name.lower() in main and folder.parent.parent == home))
        if not protected:
            menu.addSeparator()
            menu.addAction("Delete folder...",
                           lambda: QTimer.singleShot(0, lambda: self._delete_folder(folder)))
        menu.exec(pos)

    def _delete_folder(self, folder: Path):
        count = sum(len(files) for _root, _dirs, files in os.walk(folder))
        buttons = [("Cancel", ""), ("Delete folder", "danger")]
        if ask(self, "Delete this folder?",
               f"{folder}\n\nThe folder and ALL of its content ({count} files, including "
               "anything that is not a video, and subfolders) will be deleted.", buttons) != 1:
            return
        if ask(self, "Are you really sure?",
               f"Last check: move \"{folder.name}\" and its {count} files to the Recycle Bin?",
               [("No, keep it", ""), ("Yes, delete everything", "danger")]) != 1:
            return
        r = QFile.moveToTrash(str(folder))
        if not (r[0] if isinstance(r, tuple) else r):
            ask(self, "Delete failed", "The folder could not be moved to the Recycle Bin. "
                "A file in it may be open in another program.", [("OK", "primary")])
        else:
            for key in ("folders", "collapsed"):
                self.settings.data[key] = [
                    f for f in self.settings.data.get(key, []) if Path(f) != folder]
            self.settings.save()
        self.refresh()

    def _toggle_folder(self, folder: str):
        closed = self.settings.data.setdefault("collapsed", [])
        if folder in closed:
            closed.remove(folder)
        else:
            closed.append(folder)
        self.settings.save()
        # refresh after the click has finished: it deletes the heading that was clicked
        QTimer.singleShot(0, self.refresh)

    def list_draft(self) -> list:
        d = getattr(self.window(), "draft", None)
        return [d["path"]] if d and d["path"].is_file() else []

    def _edit_shot(self, path_str: str):
        dlg = ShotEditor(self.window(), Path(path_str))
        if dlg.exec() and dlg.saved:
            self.refresh()

    def _hide(self, path_str: str):
        """Forget a video: take it off the Recent list (the file itself is untouched)."""
        if self.tab == "draft":                      # "Discard this edit"
            self.window().draft = None
            self.refresh()
            return
        self.settings.data["recent"] = [r for r in self.settings.data.get("recent", []) if r != path_str]
        self.settings.save()
        self.refresh()

    def _unhide_all(self):
        self.settings.data["hidden"] = []
        self.settings.save()
        self.refresh()

    def _new_folder(self):
        name, ok = QInputDialog.getText(self, "New folder", "Folder name:")
        name = name.strip().rstrip(".")
        if not ok or not name:
            return
        if (self.settings.library_dir / name).exists():
            ask(self, "Folder couldn't be created", f'"{name}" already exists.', [("OK", "primary")])
            return
        if any(ch in '<>:"/\\|?*' for ch in name):
            ask(self, "Invalid name", 'A folder name cannot contain < > : " / \\ | ? *',
                [("OK", "primary")])
            return
        try:
            (self.settings.library_dir / name).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            ask(self, "Could not create folder", str(exc), [("OK", "primary")])
        self.refresh()

    def _rename(self, path_str: str):
        old = Path(path_str)
        name, ok = QInputDialog.getText(self, "Rename", "New name:",
                                        QLineEdit.EchoMode.Normal, old.stem)
        name = name.strip().rstrip(".")
        if not ok or not name or name == old.stem:
            return
        new = old.with_name(name + old.suffix)
        problem = ""
        if any(ch in '<>:"/\\|?*' for ch in name):
            problem = 'A name cannot contain < > : " / \\ | ? *'
        elif new.exists() and not new.samefile(old):
            problem = f'"{new.name}" already exists.'
        else:
            try:
                old.rename(new)
                self.settings.moved(str(old), str(new))
            except OSError:
                problem = "The file may be open in another program."
        if problem:
            ask(self, "Couldn't rename", problem, [("OK", "primary")])
        self.refresh()

    def _move(self, path_str: str, folder: str):
        self._move_many([path_str], folder)

    def _move_many(self, files: list, folder: str):
        failed = 0
        for f in map(Path, files):
            if f.parent == Path(folder):
                continue
            try:
                new = unique_path(Path(folder) / f.name)
                shutil.move(str(f), str(new))
                self.settings.moved(str(f), str(new))
            except OSError:
                failed += 1
        self.refresh()
        if failed:
            ask(self, "Move failed", f"{failed} file(s) could not be moved.", [("OK", "primary")])

    def _drag(self, card):
        if not card.selected:
            self.grid.clear_selection()
            card.selected = True
            card.update()
        data = QMimeData()
        data.setData(MIME_FILES, "\n".join(map(str, self.grid.selected())).encode("utf-8"))
        drag = QDrag(card)
        drag.setMimeData(data)
        drag.setPixmap(card.grab().scaledToWidth(130))
        drag.exec(Qt.DropAction.MoveAction)

    def _bulk_menu(self, pos):
        files = [str(p) for p in self.grid.selected()]
        menu = QMenu(self)
        if self.tab == "trash":
            menu.addAction(f"Restore {len(files)}", lambda: QTimer.singleShot(0, lambda: self._restore(files)))
            menu.addAction("Delete forever...", lambda: QTimer.singleShot(
                0, lambda: self._destroy(self.grid.selected())))
            menu.exec(pos)
            return
        if self.tab == "edits" and self.settings.my_folders():
            sub_menu = menu.addMenu(f"Move {len(files)} to folder")
            lib = self.settings.library_dir
            for d in self.settings.my_folders() + [lib]:
                sub_menu.addAction("Unsorted" if d == lib else d.name, lambda _c=False, d=str(d):
                                   QTimer.singleShot(0, lambda: self._move_many(files, d)))
        if self.tab == "recent":
            menu.addAction(f"Remove {len(files)} from Recent", lambda: [self._hide(f) for f in files])
        menu.addAction(f"Delete {len(files)} file(s)...", lambda: QTimer.singleShot(0, self.delete_selected))
        menu.addAction("Clear selection", self.grid.clear_selection)
        menu.exec(pos)

    def delete_selected(self):
        files = self.grid.selected()
        if files:
            (self._destroy if self.tab == "trash" else self._discard)(files)

    def _discard(self, files: list):
        """Move files to VibePlayer's own trash, where they can be restored."""
        what = files[0].name if len(files) == 1 else f"{len(files)} files"
        if ask(self, "Move to trash?", f"{what}\nYou can restore it from the Trash tab.",
               [("Cancel", ""), ("Move to trash", "danger")]) != 1:
            return
        bin_dir = self.settings.library_dir / ".trash"
        failed = 0
        for f in files:
            try:
                bin_dir.mkdir(parents=True, exist_ok=True)
                new = unique_path(bin_dir / f.name)
                shutil.move(str(f), str(new))
                self.settings.data.setdefault("trash", []).append({"now": str(new), "from": str(f)})
            except OSError:
                failed += 1
        self._done_with_files(failed)

    def list_trash(self) -> list[Path]:
        items = reversed(self.settings.data.get("trash", []))
        return [Path(t["now"]) for t in items if Path(t["now"]).is_file()]

    def _restore(self, files: list):
        failed = 0
        for item in list(self.settings.data.get("trash", [])):
            if item["now"] in files:
                try:
                    back = unique_path(Path(item["from"]))
                    back.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(item["now"], str(back))
                    self.settings.data["trash"].remove(item)
                except OSError:
                    failed += 1
        self._done_with_files(failed)

    def _destroy(self, files: list):
        if not files or ask(self, f"Remove {len(files)} file(s) from trash?",
                            "They go to the Windows Recycle Bin.",
                            [("Cancel", ""), ("Remove", "danger")]) != 1:
            return
        failed = 0
        for f in files:
            r = QFile.moveToTrash(str(f))
            if r[0] if isinstance(r, tuple) else r:
                self.settings.data["trash"] = [
                    t for t in self.settings.data.get("trash", []) if Path(t["now"]) != f]
            else:
                failed += 1
        self._done_with_files(failed)

    def _done_with_files(self, failed: int):
        self.settings.save()
        self.refresh()
        if failed:
            ask(self, "Something went wrong", f"{failed} file(s) could not be moved. "
                "They may be open in another program.", [("OK", "primary")])

    def _pick_accent(self, button):
        menu = QMenu(self)
        def choose(value):
            self.settings.data["accent"] = value
            self.settings.save()
            apply_accent(value)
            self.window().update()
        for name, value in ACCENTS.items():
            swatch = QPixmap(14, 14)
            swatch.fill(QColor(value))
            menu.addAction(QIcon(swatch), name, lambda _c=False, v=value: choose(v))
        def custom():
            c = QColorDialog.getColor(ACCENT, self, "Main color")
            if c.isValid():
                choose(c.name())
        menu.addAction("Custom...", custom)
        menu.exec(button.mapToGlobal(QPoint(0, button.height())))

    def _set_color(self, folder: str, color: str):
        self.settings.data.setdefault("colors", {})[folder] = color
        self.settings.save()
        QTimer.singleShot(0, self.refresh)

    def list_shots(self) -> list[Path]:
        try:
            shots = [f for f in self.settings.shots_dir.iterdir()
                     if f.suffix.lower() in IMAGE_EXTS]
            return sorted(shots, key=lambda f: f.stat().st_mtime, reverse=True)
        except OSError:
            return []

    def reveal(self, path: Path):
        """Open the tab and folder that hold this file, then select it."""
        shots = path.suffix.lower() in IMAGE_EXTS
        closed = self.settings.data.get("collapsed", [])
        if str(path.parent) in closed:
            closed.remove(str(path.parent))
        self.search.clear()
        (self.tab_shots if shots else self.tab_edits).setChecked(True)
        self._set_tab("shots" if shots else "edits")

        def show():
            for c in self.grid.cards:
                if getattr(c, "path", None) == path:
                    c.selected = True
                    c.update()
                    self.findChild(QScrollArea).ensureWidgetVisible(c)
        QTimer.singleShot(80, show)

    def _remove_folder_menu(self):
        menu = QMenu(self)
        folders = self.settings.data.get("folders", [])
        for f in folders:
            menu.addAction(f).setData(f)
        chosen = menu.exec(self.btn_remove_folder.mapToGlobal(
            QPoint(0, self.btn_remove_folder.height())))
        if chosen:
            folders.remove(chosen.data())        # files on disk are not touched
            self.settings.save()
            self.refresh()

    @staticmethod
    def _short(s: str, n: int = 52) -> str:
        return s if len(s) <= n else "..." + s[-(n - 3):]

    def _thumb_ready(self, path_str: str):
        for c in self.grid.cards:
            if str(getattr(c, "path", "")) == path_str:
                c.reload()

    def _open_folder(self):
        here = self.settings.shots_dir if self.tab == "shots" else self.settings.library_dir
        here.mkdir(parents=True, exist_ok=True) if not here.exists() else None
        open_folder_or_warn(self, here)

    def _change_folder(self):
        shots = self.tab == "shots"
        cur = self.settings.shots_dir if shots else self.settings.library_dir
        d = QFileDialog.getExistingDirectory(
            self, "Choose where your screenshots are saved" if shots
            else "Choose where your edits are saved", str(cur))
        if d:
            if shots:
                self.settings.shots_dir = Path(d)
            else:
                self.settings.library_dir = Path(d)
            self.refresh()

    def _delete(self, path_str: str):
        if self.tab == "trash":
            self._destroy([Path(path_str)])
        else:
            self._discard([Path(path_str)])


# -------------------------------------------------------------- main window
class Player(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("VibePlayer")
        self.setWindowIcon(make_app_icon())
        self.resize(1180, 780)
        self.setMinimumSize(900, 580)
        self.setAcceptDrops(True)

        self.settings = Settings()
        load_keys(self.settings.data.get("keys"))
        self.loader = ThumbLoader(self.settings)

        self.instance = make_vlc_instance()
        self.player = self.instance.media_player_new()
        self.player.video_set_mouse_input(False)
        self.player.video_set_key_input(False)

        self.current_path: Path | None = None
        self.volume = max(0, min(100, int(self.settings.data.get("volume", 80))))
        self.muted = False
        exp = self.settings.data.get("export") or {}
        q, f = exp.get("quality", 1), exp.get("frame", 0)
        self.q_idx = q if isinstance(q, int) and 0 <= q < len(QUALITY) else 1
        self.f_idx = f if isinstance(f, int) and 0 <= f < len(FRAMES) else 0
        self.mute_audio = bool(exp.get("mute", False))
        i = exp.get("format", 0)
        self.fmt_idx = i if isinstance(i, int) and 0 <= i < len(FORMATS) else 0
        self.tracks: list[dict] = []         # music: uid, path, at, in, out, len (ms)
        self._music_players: dict = {}       # uid -> [VLC player, path] for the preview
        self._track_uid = 0
        self.mix_idx = 0
        self._saved_sig = None               # edits already exported (so closing needs no warning)
        self.draft = None                    # the latest unexported edit: path, state, sig
        self._pending_state = None
        self._export_sig = None
        self.img_layers: list[dict] = []     # image layers: path, at, dur (ms), x, y, size, opacity
        self._img_cache, self._thumb_cache = {}, {}
        self.aud_vol = 100
        self._vol_sig = None                 # which tracks the per-track volume rows show
        self._orig_track = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.rate_idx = RATES.index(1.0)
        self._scrubbing = False
        self._last_pos = 0
        self._restarting = False
        self._restart_tries = 0
        self._was_playing = False
        self._pending_seek: int | None = None

        self.seek_timer = QTimer(self)
        self.seek_timer.setSingleShot(True)
        self.seek_timer.setInterval(70)
        self.seek_timer.timeout.connect(self._flush_seek)

        self.thumb_proc: QProcess | None = None
        self.thumb_dir: str | None = None
        self._thumbs_requested = False

        self.export_proc: QProcess | None = None
        self.export_total_s = 0.0
        self.export_out = ""
        self.export_buf = ""
        self.export_err = ""
        self.export_cancelled = False

        self.pages = QStackedWidget()
        shell = QWidget()
        shell.setObjectName("root")
        self.shell = QVBoxLayout(shell)
        self.shell.setContentsMargins(0, 0, 0, 0)
        self.shell.setSpacing(0)
        self.shell.addWidget(self.pages, 1)
        self.setCentralWidget(shell)
        self.home = HomePage(self.settings, self.loader)
        self.home.openPath.connect(lambda s: self.load(Path(s)))
        self.home.newEdit.connect(self.open_dialog)
        self.editor = self._build_editor()
        self._refresh_key_hints()
        self.pages.addWidget(self.home)
        self.pages.addWidget(self.editor)
        self.shell.addWidget(self.export_row)
        self.pages.setCurrentWidget(self.home)

        self.timer = QTimer(self)
        self.timer.setInterval(150)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

        self.overlay = ImageOverlay(self)
        self.ov_timer = QTimer(self)
        self.ov_timer.setInterval(40)
        self.ov_timer.timeout.connect(self._overlay_sync)
        self.ov_timer.start()

    # ------------------------------------------------------------ editor UI
    def _refresh_key_hints(self):
        """Tooltips and button labels show the keys currently assigned."""
        self.btn_play.setToolTip(f"Play / pause ({key_label('play')})")
        self.btn_mute.setToolTip(f"Mute ({key_label('mute')})")
        self.btn_loop.setToolTip(f"Loop the selected section ({key_label('loop')})")
        self.btn_full.setToolTip(f"Fullscreen ({key_label('fullscreen')})")
        self.clip_buttons[0].setText(f"Set start  ({key_label('mark_in')})")
        self.clip_buttons[1].setText(f"Set end  ({key_label('mark_out')})")

    def _step_rate(self, step: int):
        self.rate_idx = max(0, min(len(RATES) - 1, self.rate_idx + step))
        self._apply_rate()

    def _divider(self) -> QFrame:
        d = QFrame()
        d.setObjectName("divider")
        return d

    def _build_editor(self) -> QWidget:
        root = QWidget()
        root.setObjectName("root")
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Top bar
        self.topbar = QWidget()
        self.topbar.setObjectName("topbar")
        tl = QHBoxLayout(self.topbar)
        tl.setContentsMargins(14, 10, 20, 10)
        tl.setSpacing(8)
        self.btn_back = IconButton("back", 34, tooltip="Back to library")
        self.btn_back.clicked.connect(self.go_home)
        brand = QLabel("LIBRARY")
        brand.setObjectName("brand")
        brand.setMinimumWidth(110)
        self.title_label = QLabel("No video loaded")
        self.title_label.setObjectName("title")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.btn_open = QPushButton("Open video")
        self.btn_open.setMinimumWidth(130)
        self.btn_open.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open.clicked.connect(self.open_dialog)
        tl.addWidget(self.btn_back)
        tl.addWidget(brand)
        tl.addWidget(self.title_label, 1)
        keys = QPushButton("Shortcuts  (H)")
        keys.setObjectName("link")
        keys.clicked.connect(lambda: show_shortcuts(self))
        tl.addWidget(keys)
        tl.addWidget(self.btn_open)
        outer.addWidget(self.topbar)

        # Video area (native surface for VLC)
        self.video_frame = QFrame()
        self.video_frame.setStyleSheet("background: black;")
        self.video_frame.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        outer.addWidget(self.video_frame, 1)
        self._skip_release = False
        self._resume_ms = 0
        self.click_timer = QTimer(self)
        self.click_timer.setSingleShot(True)
        self.click_timer.setInterval(QApplication.doubleClickInterval())
        self.click_timer.timeout.connect(self.toggle_play)
        self.video_frame.installEventFilter(self)

        # Bottom panel
        self.bottom = QWidget()
        self.bottom.setObjectName("bottom")
        bl = QVBoxLayout(self.bottom)
        bl.setContentsMargins(14, 8, 14, 14)
        bl.setSpacing(8)

        self.timeline = TrimTimeline()
        self.timeline.seekRequested.connect(self._on_seek)
        self.timeline.rangeChanged.connect(self._update_clip_label)
        self.timeline.scrubbing.connect(self._on_scrubbing)
        bl.addWidget(self.timeline)
        self.lanes = AudioLanes(self)
        bl.addWidget(self.lanes)
        self.img_lanes = ImageLanes(self)
        bl.addWidget(self.img_lanes)
        vol_row = QHBoxLayout()
        vol_row.setContentsMargins(8, 0, 8, 0)
        self.sliders = []
        for title, attr in (("Clip volume", "aud_vol"),):
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setRange(0, 100)
            slider.setValue(100)
            slider.setFixedWidth(160)
            slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            value = QLabel("100%")
            value.setFixedWidth(46)
            slider.valueChanged.connect(
                lambda v, a=attr, l=value: (setattr(self, a, v), l.setText(f"{v}%"), self._apply_gains()))
            for widget in (QLabel(title), slider, value):
                vol_row.addWidget(widget)
            vol_row.addSpacing(18)
            self.sliders.append(slider)
        vol_row.addStretch(1)
        bl.addLayout(vol_row)
        self.track_vols = QWidget()                 # one volume slider per music track
        self.vol_box = QVBoxLayout(self.track_vols)
        self.vol_box.setContentsMargins(8, 0, 8, 0)
        self.vol_box.setSpacing(2)
        bl.addWidget(self.track_vols)

        clip_row = QHBoxLayout()
        clip_row.setContentsMargins(8, 0, 8, 0)
        def button(text, slot):
            b = QPushButton(text)
            b.setObjectName("link")
            b.clicked.connect(slot)
            clip_row.addWidget(b)
            return b
        def field():
            f = QLineEdit()
            f.setFixedWidth(90)
            f.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
            f.editingFinished.connect(self._typed_range)
            clip_row.addWidget(f)
            return f
        self.clip_buttons = [button("Set start  (I)", self.mark_start)]
        self.in_start = field()
        self.in_end = field()
        self.clip_buttons += [button("Set end  (O)", self.mark_end),
                              button("Play clip", self.play_clip),
                              button("Add music", self.add_audio),
                              button("Add image", lambda: self.add_image_layer()),
                              button("Reset", lambda: self.timeline.setRange(0, self.timeline.duration))]
        clip_row.addStretch(1)
        self.clip_label = QLabel("")
        self.clip_label.setObjectName("clip")
        clip_row.addWidget(self.clip_label)
        bl.addLayout(clip_row)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.setContentsMargins(8, 0, 8, 0)

        self.btn_play = IconButton("play", 42, primary=True, tooltip="Play / pause (Space)")
        self.btn_play.clicked.connect(self.toggle_play)

        self.time_label = QLabel()
        self.time_label.setObjectName("time")
        self.time_label.setMinimumWidth(112)
        self._set_time_label(0, 0)

        self.btn_mute = IconButton("volume", 34, tooltip="Mute (M)")
        self.btn_mute.clicked.connect(self.toggle_mute)

        self.vol = ClickSlider(Qt.Orientation.Horizontal)
        self.vol.setRange(0, 100)
        self.vol.setValue(self.volume)
        self.vol.setFixedWidth(96)
        self.vol.valueChanged.connect(self._on_volume)

        self.btn_loop = IconButton("loop", 34, tooltip="Loop the selected section (L)")
        self.btn_loop.setCheckable(True)

        self.btn_full = IconButton("fullscreen", 34, tooltip="Fullscreen (F)")
        self.btn_full.clicked.connect(self.toggle_fullscreen)

        self.btn_speed = QPushButton("1x")
        self.btn_speed.setObjectName("speed")
        self.btn_speed.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_speed.setToolTip("Playback speed (click to change)")
        self.btn_speed.clicked.connect(self.cycle_speed)

        self.btn_export = QPushButton("Export clip")
        self.btn_export.setObjectName("export")
        self.btn_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export.clicked.connect(self.export_clicked)

        row.addWidget(self.btn_play)
        row.addSpacing(4)
        row.addWidget(self.time_label)
        row.addSpacing(4)
        row.addWidget(self._divider())
        row.addSpacing(4)
        row.addWidget(self.btn_mute)
        row.addWidget(self.vol)
        row.addSpacing(4)
        row.addWidget(self._divider())
        row.addSpacing(4)
        row.addWidget(self.btn_loop)
        row.addWidget(self.btn_full)
        row.addWidget(self.btn_speed)
        row.addStretch(1)
        row.addWidget(self.btn_export)
        bl.addLayout(row)

        # Export progress row
        self.export_row = QWidget()
        erl = QHBoxLayout(self.export_row)
        erl.setContentsMargins(16, 6, 16, 8)
        erl.setSpacing(12)
        self.export_label = QLabel("")
        self.export_label.setMinimumWidth(110)
        self.export_bar = QProgressBar()
        self.export_bar.setRange(0, 1000)
        self.export_bar.setFixedHeight(6)
        erl.addWidget(self.export_label)
        erl.addWidget(self.export_bar, 1)
        cancel = QPushButton("Cancel export")
        cancel.setObjectName("link")
        cancel.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        cancel.clicked.connect(self.cancel_export)
        erl.addWidget(cancel)
        self.export_row.hide()

        outer.addWidget(self.bottom)

        # Keep keyboard shortcuts working regardless of what was clicked
        for w in root.findChildren((QPushButton, QSlider)):
            w.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._set_loaded(False)
        return root

    def _set_loaded(self, on: bool):
        for w in (self.btn_play, self.btn_loop, self.in_start, self.in_end, *self.clip_buttons):
            w.setEnabled(on)
        self.btn_export.setEnabled(on)

    def _set_time_label(self, cur: int, total: int):
        self.time_label.setText(
            f"<span style='color:{TEXT}'>{fmt_time(cur)}</span>"
            f"<span style='color:{DIM}'>&nbsp;/&nbsp;{fmt_time(total)}</span>"
        )

    def in_editor(self) -> bool:
        return self.pages.currentWidget() is self.editor

    # ------------------------------------------------------- Video surface
    def eventFilter(self, obj, e):
        if obj is getattr(self, "video_frame", None) and self.current_path:
            t = e.type()
            if t == QEvent.Type.MouseButtonRelease:
                if e.button() == Qt.MouseButton.RightButton:
                    self._video_menu(e.globalPosition().toPoint())
                elif self._skip_release:
                    self._skip_release = False
                elif e.button() == Qt.MouseButton.LeftButton:
                    self.click_timer.start()
                return True
            if t == QEvent.Type.MouseButtonDblClick and e.button() == Qt.MouseButton.LeftButton:
                self.click_timer.stop()
                self._skip_release = True
                self.toggle_fullscreen()
                return True
            if t == QEvent.Type.Wheel:
                self.change_volume(5 if e.angleDelta().y() > 0 else -5)
                return True
        return super().eventFilter(obj, e)

    def _video_menu(self, pos):
        menu = QMenu(self)
        menu.addAction("Play / pause  (Space)", self.toggle_play)
        menu.addAction("Save screenshot  (S)", self.snapshot)
        menu.addAction("Previous video  (P)", lambda: self.open_neighbor(-1))
        menu.addAction("Next video  (N)", lambda: self.open_neighbor(1))
        menu.addSeparator()

        def tracks(title, items, current, setter):
            sm = menu.addMenu(title)
            for tid, name in items or []:
                label = name.decode("utf-8", "replace") if isinstance(name, bytes) else str(name)
                act = sm.addAction(label)
                act.setCheckable(True)
                act.setChecked(tid == current)
                act.triggered.connect(lambda _c=False, t=tid: setter(t))
            return sm

        audio = tracks("Audio track", self.player.audio_get_track_description(),
                       self.player.audio_get_track(), self.player.audio_set_track)
        audio.addSeparator()
        audio.addAction("Add audio file...", self.add_audio)
        subs = tracks("Subtitles", self.player.video_get_spu_description(),
                      self.player.video_get_spu(), self.player.video_set_spu)
        subs.addSeparator()
        subs.addAction("Load subtitle file...", self.load_subtitles)
        menu.exec(pos)

    def load_subtitles(self):
        f, _ = QFileDialog.getOpenFileName(
            self, "Load subtitles", str(self.current_path.parent),
            "Subtitles (*.srt *.ass *.ssa *.vtt *.sub)")
        if f:
            self.player.add_slave(vlc.MediaSlaveType.subtitle, Path(f).as_uri(), True)

    def flash(self, text: str):
        """Show a short message where the file name normally sits."""
        self.title_label.setText(text)
        QTimer.singleShot(2000, lambda: self.title_label.setText(
            self.current_path.name if self.current_path else ""))

    def snapshot(self):
        if not self.current_path:
            return
        folder = self.settings.shots_dir
        try:
            folder.mkdir(parents=True, exist_ok=True)           # (re)make it if it went missing
        except OSError:
            folder = self.settings.library_dir / "Screenshots"   # unusable: fall back to the default
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.flash("Could not create a Screenshots folder")
                return
            self.settings.data.pop("shots_dir", None)
            self.settings.save()
            self.flash("Screenshot folder was unavailable - using the default one")
        stamp = fmt_time(self.timeline.pos).replace(":", "-")
        out = unique_path(folder / f"{self.current_path.stem}_{stamp}.png")
        ok = self.player.video_take_snapshot(0, str(out), 0, 0) == 0
        if not ok:                                               # folder vanished meanwhile: make it and retry
            try:
                folder.mkdir(parents=True, exist_ok=True)
                ok = self.player.video_take_snapshot(0, str(out), 0, 0) == 0
            except OSError:
                pass
        if ok:
            Toast(self, "Screenshot saved", out.name, out, lambda: self.show_in_library(out))
        else:
            self.flash("Screenshot failed")

    def show_in_library(self, path: Path):
        if self.isFullScreen():
            self.toggle_fullscreen()
        if self.in_editor():
            self.go_home()
        if not self.in_editor():
            self.home.reveal(path)

    def open_neighbor(self, step: int):
        cur = self.current_path
        if not cur:
            return
        try:
            files = sorted((f for f in cur.parent.iterdir()
                            if f.is_file() and f.suffix.lower() in VIDEO_EXTS),
                           key=lambda f: f.name.lower())
        except OSError:
            return
        if cur in files and len(files) > 1:
            self.load(files[(files.index(cur) + step) % len(files)])

    def _remember_position(self):
        """Store where we stopped, unless barely started or nearly finished."""
        tl = self.timeline
        if not self.current_path or tl.duration <= 0:
            return
        saved = self.settings.data.setdefault("resume", {})
        key = str(self.current_path)
        saved.pop(key, None)
        if 5000 < tl.pos < tl.duration - 10000:
            saved[key] = tl.pos
        while len(saved) > 50:
            saved.pop(next(iter(saved)))
        self.settings.save()

    # ------------------------------------------------------- Drag and drop
    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            for url in e.mimeData().urls():
                if url.isLocalFile():
                    self.home.hero.setActive(True)
                    e.acceptProposedAction()
                    return

    def dragLeaveEvent(self, e):
        self.home.hero.setActive(False)

    def dropEvent(self, e):
        self.home.hero.setActive(False)
        dirs = [url.toLocalFile() for url in e.mimeData().urls()
                if url.isLocalFile() and Path(url.toLocalFile()).is_dir()]
        if dirs:                                   # one or several folders dropped together
            if self.in_editor():
                self.go_home()
            if not self.in_editor():
                self.home.add_folder(dirs)
            e.acceptProposedAction()
            return
        for url in e.mimeData().urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.is_file():
                    self.load(p)
                    e.acceptProposedAction()
                    return

    # ----------------------------------------------------- Navigation / load
    def open_dialog(self):
        exts = " ".join(f"*{x}" for x in sorted(VIDEO_EXTS))
        start = self.settings.data.get("last_dir") or str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self, "Open video", start, f"Video files ({exts});;All files (*)",
        )
        if path:
            self.load(Path(path))

    def _edit_sig(self):
        """None when nothing has been edited, else a snapshot of the trim, music and layers."""
        tl = self.timeline
        if not self.current_path or tl.duration <= 0:
            return None
        layers = tuple((str(l["path"]), l["at"], l["dur"], round(l["x"], 3), round(l["y"], 3),
                        round(l["size"], 3), round(l["opacity"], 3)) for l in self.img_layers)
        music = tuple((str(t["path"]), t["at"], t["in"], t["out"], t["vol"]) for t in self.tracks)
        trimmed = tl.start > 50 or tl.end < tl.duration - 50
        if not (trimmed or layers or music or self.aud_vol != 100):
            return None
        return (tl.start, tl.end, layers, music, self.aud_vol)

    def _edit_state(self) -> dict:
        tl = self.timeline
        return {"start": tl.start, "end": tl.end, "pos": tl.pos,
                "tracks": [dict(t) for t in self.tracks], "layers": [dict(l) for l in self.img_layers],
                "aud_vol": self.aud_vol, "mix": self.mix_idx}

    def _stash_draft(self):
        """Keep the edit in progress as the Editing tab's entry (only the latest one is kept)."""
        sig = self._edit_sig()
        if self.current_path and sig is not None and sig != self._saved_sig:
            self.draft = {"path": self.current_path, "sig": sig, "state": self._edit_state()}

    def resume_draft(self):
        d, self.draft = self.draft, None
        if not d or not d["path"].is_file():
            return
        self.load(d["path"])
        self._pending_state = d["state"]
        self._resume_ms = 0

    def _apply_state(self, st: dict):
        tl = self.timeline
        end = min(tl.duration, st["end"]) if st["end"] > 0 else tl.duration
        tl.setRange(max(0, min(st["start"], end - 200)), end)
        self.tracks = [dict({"vol": 100}, **t) for t in st["tracks"]]
        self._track_uid = max([self._track_uid] + [t["uid"] for t in self.tracks])
        self.img_layers = [dict(l) for l in st["layers"]]
        self.mix_idx = st["mix"]
        self.sliders[0].setValue(st["aud_vol"])
        self.lanes.sync()
        self.img_lanes.refresh()
        ms = self._clamp_ms(st["pos"])
        self.player.set_time(ms)
        tl.setPosition(ms)
        self._last_pos = ms
        self._saved_sig = None
        self.flash("Picked your edit back up")

    def _sync_track_vols(self):
        """One volume slider per music track, listed under the lanes."""
        sig = [(t["uid"], t["path"].name) for t in self.tracks]
        if sig == self._vol_sig:
            return
        self._vol_sig = sig
        while self.vol_box.count():
            item = self.vol_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for t in self.tracks:
            row = QWidget()
            lay = QHBoxLayout(row)
            lay.setContentsMargins(0, 0, 0, 0)
            name = QLabel(t["path"].name)
            name.setFixedWidth(200)
            name.setToolTip(str(t["path"]))
            name.setText(name.fontMetrics().elidedText(t["path"].name, Qt.TextElideMode.ElideMiddle, 196))
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setRange(0, 100)
            slider.setValue(t["vol"])
            slider.setFixedWidth(160)
            slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            value = QLabel(f"{t['vol']}%")
            value.setFixedWidth(46)
            slider.valueChanged.connect(lambda v, t=t, l=value: (
                t.__setitem__("vol", v), l.setText(f"{v}%"), self._apply_gains()))
            for w_ in (name, slider, value):
                lay.addWidget(w_)
            lay.addStretch(1)
            self.vol_box.addWidget(row)

    def _confirm_quit(self) -> bool:
        """Closing the app is the only time unexported edits are questioned."""
        dirty = self.draft is not None
        if self.in_editor():
            sig = self._edit_sig()
            dirty = dirty or (sig is not None and sig != self._saved_sig)
        if not dirty:
            return True
        return ask(self, "Are you sure?",
                   "You have edits that haven't been exported. If you close VibePlayer now, they will be lost.",
                   [("Keep editing", "primary"), ("Close anyway", "danger")]) == 1

    def go_home(self):
        self._stash_draft()
        self._music_stop()
        if self.isFullScreen():
            self.toggle_fullscreen()
        self.seek_timer.stop()
        self._pending_seek = None
        self._restarting = False
        self._remember_position()
        self.click_timer.stop()
        self._save_prefs()
        self._stop_thumbs()
        self.player.stop()
        self.current_path = None
        self.timeline.reset()
        self._set_loaded(False)
        self.setWindowTitle("VibePlayer")
        self.home.refresh()
        self.pages.setCurrentWidget(self.home)

    def _attach_window(self):
        wid = int(self.video_frame.winId())
        if sys.platform.startswith("win"):
            self.player.set_hwnd(wid)
        elif sys.platform == "darwin":
            self.player.set_nsobject(wid)
        else:
            self.player.set_xwindow(wid)

    def load(self, path: Path):
        if not path.is_file():
            QMessageBox.warning(self, "File not found", f"Could not find:\n{path}")
            return
        self._stop_thumbs()
        self.seek_timer.stop()
        self._pending_seek = None
        self._restarting = False
        if self.current_path and self.current_path != path:
            self._stash_draft()                      # switching videos keeps the edit in the Editing tab
        self._remember_position()
        self.click_timer.stop()
        self.player.stop()
        self.current_path = path
        self._pending_state = None
        self.tracks = []
        self.lanes.sel = -1
        self.img_layers = []
        self._saved_sig = None
        self.img_lanes.sel = -1
        self._music_stop()
        self._orig_track = None
        for slider in self.sliders:
            slider.setValue(100)
        self.setFocus()
        self._resume_ms = self.settings.data.get("resume", {}).get(str(path), 0)
        self.lanes.sync()
        self.img_lanes.refresh()
        self.timeline.reset()
        self.clip_label.setText("")
        self._set_time_label(0, 0)
        self._thumbs_requested = False
        self._last_pos = 0
        self.settings.add_recent(path)

        self.pages.setCurrentWidget(self.editor)
        self._attach_window()
        self.player.set_media(self.instance.media_new(str(path)))
        self.player.play()
        self.player.audio_set_volume(self.volume)
        self.player.audio_set_mute(self.muted)
        self.rate_idx = RATES.index(1.0)
        self._apply_rate()

        self.title_label.setText(path.name)
        self.setWindowTitle(f"{path.name} - VibePlayer")
        self._set_loaded(True)

    # --------------------------------------------------------- Filmstrip
    def _start_thumbs(self, dur_ms: int, fast: bool = True):
        ffmpeg = find_ffmpeg()
        if not ffmpeg or not self.current_path or dur_ms <= 0:
            return
        self._stop_thumbs()
        d = tempfile.mkdtemp(prefix="vibeplayer_")
        self.thumb_dir = d
        fps = THUMB_COUNT / (dur_ms / 1000.0)
        args = ["-v", "error"]
        if fast:
            args += ["-skip_frame", "nokey"]      # much quicker on long videos
        args += [
            "-i", str(self.current_path), "-an", "-sn",
            "-vf", f"fps={fps:.6f},scale=-2:112",
            "-frames:v", str(THUMB_COUNT), "-q:v", "5",
            os.path.join(d, "t_%03d.jpg"),
        ]
        proc = QProcess(self)
        proc.finished.connect(lambda *_a, d=d, fast=fast: self._thumbs_done(d, fast))
        self.thumb_proc = proc
        proc.start(ffmpeg, args)

    def _stop_thumbs(self):
        old, self.thumb_proc = self.thumb_proc, None
        self.thumb_dir = None
        if old is not None:
            old.kill()

    def _thumbs_done(self, d: str, fast: bool):
        current = d == self.thumb_dir
        pix = []
        if current:
            pix = [QPixmap(str(f)) for f in sorted(Path(d).glob("t_*.jpg"))]
            pix = [p for p in pix if not p.isNull()]
        shutil.rmtree(d, ignore_errors=True)
        if not current:
            return
        if pix:
            self.timeline.setThumbs(pix)
        elif fast:
            # some files don't like keyframe-only decoding; retry the slow way once
            self._start_thumbs(self.timeline.duration, fast=False)

    # ----------------------------------------------------------- Transport
    def _clamp_ms(self, ms: int) -> int:
        """Never seek to the very end of the file: VLC would switch to 'Ended'
        and ignore further seeks / play requests."""
        dur = self.timeline.duration
        ms = max(0, int(ms))
        if dur > 0:
            ms = min(ms, max(0, dur - 400))
        return ms

    def _needs_restart(self) -> bool:
        return self.player.get_state() in (
            vlc.State.Ended, vlc.State.Stopped, vlc.State.NothingSpecial, vlc.State.Error,
        )

    def toggle_play(self):
        if not self.current_path or self._restarting:
            return
        tl = self.timeline
        if self.player.is_playing():
            self.player.set_pause(1)
            return
        if self._needs_restart():
            self._restart_at(tl.start)
            return
        # parked at the end of the selection? start from its beginning
        if tl.duration and self.player.get_time() >= tl.end - 50:
            self.player.set_time(self._clamp_ms(tl.start))
            self._last_pos = tl.start
        self.player.play()

    def _restart_at(self, ms: int, pause: bool = False):
        """Fully restart the media and jump to `ms` once VLC is running again."""
        self._restarting = True
        self._restart_tries = 0
        self.player.stop()
        self.player.play()
        QTimer.singleShot(150, lambda: self._restart_finish(ms, pause))

    def _restart_finish(self, ms: int, pause: bool):
        if not self.current_path:
            self._restarting = False
            return
        st = self.player.get_state()
        if st not in (vlc.State.Playing, vlc.State.Paused) and self._restart_tries < 40:
            self._restart_tries += 1
            QTimer.singleShot(100, lambda: self._restart_finish(ms, pause))
            return
        if self._pending_seek is not None:      # user kept dragging meanwhile
            ms, self._pending_seek = self._pending_seek, None
        ms = self._clamp_ms(ms)
        self.player.audio_set_volume(self.volume)
        self.player.audio_set_mute(self.muted)
        self._apply_rate()
        self.player.set_time(ms)
        if pause:
            self.player.set_pause(1)
        self._last_pos = ms
        self._restarting = False

    def seek_by(self, delta_ms: int):
        if not self.current_path or self._restarting:
            return
        t = self._clamp_ms(self.player.get_time() + delta_ms)
        self._request_seek(t)
        self._flush_seek()

    def _on_scrubbing(self, on: bool):
        self._scrubbing = on
        if on:
            # pause while dragging so handles/playhead preview frames cleanly
            self._was_playing = bool(self.player.is_playing())
            if self._was_playing:
                self.player.set_pause(1)
        else:
            self.seek_timer.stop()
            self._flush_seek()                  # land exactly where the user let go
            if self._was_playing and self.timeline.last_drag == "head" and not self._restarting:
                self.player.play()
            self._was_playing = False

    def _on_seek(self, ms: int):
        self._set_time_label(ms, self.timeline.duration)
        self._request_seek(ms)

    def _request_seek(self, ms: int):
        self._pending_seek = ms
        if not self.seek_timer.isActive():
            self.seek_timer.start()

    def _flush_seek(self):
        if self._pending_seek is None or not self.current_path:
            return
        if self._restarting:                    # try again once the restart is done
            self.seek_timer.start()
            return
        ms = self._clamp_ms(self._pending_seek)
        self._pending_seek = None
        if self._needs_restart():
            self._restart_at(ms, pause=True)
        else:
            self.player.set_time(ms)
        self._last_pos = ms

    def _tick(self):
        self._music_sync()
        if not self.current_path:
            return
        tl = self.timeline
        length = self.player.get_length()
        if length > 0 and length != tl.duration:
            tl.setDuration(length)
            if not self._thumbs_requested:
                self._thumbs_requested = True
                self._start_thumbs(length)
            if self._pending_state:
                state, self._pending_state = self._pending_state, None
                self._apply_state(state)
                return
            if self._resume_ms:
                ms, self._resume_ms = self._clamp_ms(self._resume_ms), 0
                self.player.set_time(ms)
                tl.setPosition(ms)
                self._last_pos = ms
                self.flash(f"Resumed at {fmt_time(ms)}  (press 0 to start over)")
                return

        state = self.player.get_state()
        self.btn_play.setKind("pause" if self.player.is_playing() else "play")
        if self._scrubbing or self._restarting or tl.duration <= 0:
            return

        if state == vlc.State.Ended:
            if self.btn_loop.isChecked():
                self._restart_at(tl.start)
            else:
                tl.setPosition(tl.duration)
            return

        pos = self.player.get_time()
        if pos < 0:
            return
        tl.setPosition(pos)
        self._set_time_label(pos, tl.duration)

        # Stop (or loop) when playback crosses the end handle
        if self.player.is_playing() and self._last_pos < tl.end <= pos:
            if self.btn_loop.isChecked():
                pos = self._clamp_ms(tl.start)
                self.player.set_time(pos)
            elif tl.end < tl.duration - 50:
                self.player.set_pause(1)
                pos = self._clamp_ms(tl.end)
                self.player.set_time(pos)
        self._last_pos = pos

    # -------------------------------------------------------------- Volume
    def _on_volume(self, v: int):
        self.volume = v
        self.player.audio_set_volume(v)
        if v > 0 and self.muted:
            self.toggle_mute()
        self._update_mute_icon()

    def toggle_mute(self):
        self.muted = not self.muted
        self.player.audio_set_mute(self.muted)
        self._update_mute_icon()

    def _update_mute_icon(self):
        if self.muted or self.volume == 0:
            self.btn_mute.setKind("mute")
        elif self.volume < 40:
            self.btn_mute.setKind("volume_low")
        else:
            self.btn_mute.setKind("volume")

    def change_volume(self, delta: int):
        self.vol.setValue(max(0, min(100, self.vol.value() + delta)))

    # ------------------------------------------------- Speed / frame stepping
    def cycle_speed(self):
        self.rate_idx = (self.rate_idx + 1) % len(RATES)
        self._apply_rate()

    def _apply_rate(self):
        r = RATES[self.rate_idx]
        try:
            self.player.set_rate(r)
        except Exception:
            pass
        self.btn_speed.setText(f"{r:g}x")

    def step_frame(self, direction: int):
        if not self.current_path or self._restarting or self.timeline.duration <= 0:
            return
        if self._needs_restart():
            self._restart_at(self.timeline.start, pause=True)
            return
        if self.player.is_playing():
            self.player.set_pause(1)
        # seek by exactly one frame: VLC's own next_frame is unreliable and forward-only
        frame = 1000.0 / (self.player.get_fps() or 25)
        base = getattr(self, "_step_pos", None)
        if base is None or abs(base - self.timeline.pos) > 500:
            base = float(self.timeline.pos)
        self._step_pos = max(0.0, min(base + direction * frame, self.timeline.duration - 1))
        self._request_seek(int(self._step_pos + 0.5))
        self._flush_seek()

    # ------------------------------------------------------- Export options
    def _save_prefs(self):
        self.settings.data["volume"] = int(self.volume)
        self.settings.data["export"] = {"quality": self.q_idx, "frame": self.f_idx,
                                        "mute": self.mute_audio, "format": self.fmt_idx}
        self.settings.save()

    def add_audio(self) -> bool:
        """Pick one or more music files; each becomes its own track on the timeline."""
        files, _ = QFileDialog.getOpenFileNames(
            self, "Add music", str(self.current_path.parent), AUDIO_FILTER)
        for f in files:
            self._track_uid += 1
            self.tracks.append({"uid": self._track_uid, "path": Path(f), "at": self.timeline.start,
                                "in": 0, "len": 0, "vol": 100,
                                "out": max(1000, self.timeline.duration - self.timeline.start)})
        if files:
            self.lanes.sel = len(self.tracks) - 1
            self.flash(f"Music added: {Path(files[0]).name}" if len(files) == 1
                       else f"{len(files)} music tracks added")
            self.lanes.sync()
        return bool(files)

    def change_audio(self, i: int):
        if not 0 <= i < len(self.tracks):
            return
        f, _ = QFileDialog.getOpenFileName(
            self, "Change music file", str(self.tracks[i]["path"].parent), AUDIO_FILTER)
        if f:
            t = self.tracks[i]
            t["path"], t["in"], t["len"] = Path(f), 0, 0
            t["out"] = max(1000, self.timeline.duration - t["at"])
            self.lanes.sync()

    def duplicate_audio(self, i: int):
        if 0 <= i < len(self.tracks):
            self._track_uid += 1
            self.tracks.insert(i + 1, dict(self.tracks[i], uid=self._track_uid))
            self.lanes.sel = i + 1
            self.lanes.sync()

    def remove_audio(self, i: int):
        if 0 <= i < len(self.tracks):
            del self.tracks[i]
            self.lanes.sel = -1
            self.lanes.sync()

    # ------------------------------------------------------------ Image layers
    def layer_pixmap(self, path: Path) -> QPixmap:
        pm = self._img_cache.get(path)
        if pm is None:
            pm = QPixmap(str(path))
            if pm.width() > 1600:
                pm = pm.scaledToWidth(1600, Qt.TransformationMode.SmoothTransformation)
            self._img_cache[path] = pm
        return pm

    def layer_thumb(self, path: Path, height: int):
        key = (path, height)
        if key not in self._thumb_cache:
            pm = self.layer_pixmap(path)
            self._thumb_cache[key] = None if pm.isNull() else pm.scaledToHeight(
                max(8, height), Qt.TransformationMode.SmoothTransformation)
        return self._thumb_cache[key]

    def layer_menu(self, idx: int, pos):
        n = len(self.img_layers)
        if not 0 <= idx < n:
            return
        menu = QMenu(self)
        menu.addAction("Position, size and opacity...", lambda: self.edit_image_layer(idx))
        menu.addAction("Change image...", lambda: self.change_image_layer(idx))
        menu.addAction("Duplicate", lambda: self.duplicate_image_layer(idx))
        menu.addSeparator()
        menu.addAction("Bring forward", lambda: self.move_image_layer(idx, 1)).setEnabled(idx < n - 1)
        menu.addAction("Send backward", lambda: self.move_image_layer(idx, -1)).setEnabled(idx > 0)
        menu.addSeparator()
        menu.addAction(f"Remove layer  ({key_label('del_layer')})", lambda: self.remove_image_layer(idx))
        menu.exec(pos)

    def layers_changed(self):
        self.img_lanes.refresh()

    def add_image_layer(self, path=None) -> bool:
        dur = self.timeline.duration
        if not self.current_path or dur <= 0:
            return False
        files = [str(path)] if path else QFileDialog.getOpenFileNames(
            self, "Add image layers", str(self.current_path.parent), IMAGE_FILTER)[0]
        added = 0
        for f in files:
            p = Path(f)
            if self.layer_pixmap(p).isNull():
                self.flash(f"Could not read image: {p.name}")
                continue
            at = self.timeline.start
            length = min(5000, dur - at)
            if length < 500:
                length = min(5000, dur)
                at = max(0, dur - length)
            self.img_layers.append({"path": p, "at": at, "dur": length, "x": 0.5, "y": 0.5,
                                    "size": 0.3, "opacity": 1.0})
            self.img_lanes.sel = len(self.img_layers) - 1
            added += 1
        if added:
            self.layers_changed()
            self.flash("Image layer added - double-click it to move or resize"
                       if added == 1 else f"{added} image layers added")
        return bool(added)

    def change_image_layer(self, i: int):
        if not 0 <= i < len(self.img_layers):
            return
        f, _ = QFileDialog.getOpenFileName(
            self, "Change image", str(self.img_layers[i]["path"].parent), IMAGE_FILTER)
        if f and not self.layer_pixmap(Path(f)).isNull():
            self.img_layers[i]["path"] = Path(f)
            self.layers_changed()

    def duplicate_image_layer(self, i: int):
        if not 0 <= i < len(self.img_layers):
            return
        copy = dict(self.img_layers[i])
        copy["at"] = max(0, min(copy["at"] + copy["dur"], self.timeline.duration - copy["dur"]))
        self.img_layers.insert(i + 1, copy)
        self.img_lanes.sel = i + 1
        self.layers_changed()

    def move_image_layer(self, i: int, step: int):
        j = i + step
        if 0 <= i < len(self.img_layers) and 0 <= j < len(self.img_layers):
            self.img_layers[i], self.img_layers[j] = self.img_layers[j], self.img_layers[i]
            self.img_lanes.sel = j
            self.layers_changed()

    def remove_image_layer(self, i: int):
        if 0 <= i < len(self.img_layers):
            del self.img_layers[i]
            self.img_lanes.sel = -1
            self.layers_changed()

    def edit_image_layer(self, i: int):
        if not 0 <= i < len(self.img_layers) or self.timeline.duration <= 0:
            return
        layer = self.img_layers[i]
        backup = dict(layer)
        total = self.timeline.duration / 1000
        d = QDialog(self)
        d.setWindowTitle("Image layer")
        d.setMinimumWidth(460)
        g = QGridLayout(d)
        g.setContentsMargins(22, 20, 22, 18)
        g.setSpacing(10)
        head = QLabel("Image layer")
        head.setObjectName("head")
        g.addWidget(head, 0, 0, 1, 3)
        tip = QLabel(layer["path"].name + "\nTip: you can also drag it on the video, drag a corner to resize, or scroll.")
        g.addWidget(tip, 1, 0, 1, 3)

        def spin(r, label, value, lo, hi):
            s = QDoubleSpinBox()
            s.setDecimals(1)
            s.setSingleStep(0.1)
            s.setSuffix(" s")
            s.setRange(lo, hi)
            s.setValue(value)
            g.addWidget(QLabel(label), r, 0)
            g.addWidget(s, r, 1, 1, 2)
            return s

        def slide(r, label, lo, hi, value):
            s = QSlider(Qt.Orientation.Horizontal)
            s.setRange(lo, hi)
            s.setValue(value)
            v = QLabel(f"{value}%")
            v.setFixedWidth(48)
            s.valueChanged.connect(lambda val, v=v: v.setText(f"{val}%"))
            g.addWidget(QLabel(label), r, 0)
            g.addWidget(s, r, 1)
            g.addWidget(v, r, 2)
            return s

        start = spin(2, "Appears at", layer["at"] / 1000, 0, max(0.0, total - 0.2))
        length = spin(3, "Stays for", layer["dur"] / 1000, 0.2, max(0.2, total - layer["at"] / 1000))
        size = slide(4, "Size", 3, 100, round(layer["size"] * 100))
        horiz = slide(5, "Left - right", 0, 100, round(layer["x"] * 100))
        vert = slide(6, "Top - bottom", 0, 100, round(layer["y"] * 100))
        opac = slide(7, "Opacity", 5, 100, round(layer["opacity"] * 100))
        places = [("Move to...", None), ("Center", (50, 50)), ("Top left", (3, 3)),
                  ("Top right", (97, 3)), ("Bottom left", (3, 97)), ("Bottom right", (97, 97)),
                  ("Top center", (50, 3)), ("Bottom center", (50, 97))]
        place = QComboBox()
        place.addItems([p[0] for p in places])
        g.addWidget(QLabel("Quick place"), 8, 0)
        g.addWidget(place, 8, 1, 1, 2)

        def apply(*_a):
            dur_total = self.timeline.duration
            at = max(0, min(int(start.value() * 1000), dur_total - 200))
            ln = max(200, min(int(length.value() * 1000), dur_total - at))
            layer.update(at=at, dur=ln, size=size.value() / 100, x=horiz.value() / 100,
                         y=vert.value() / 100, opacity=opac.value() / 100)
            self.layers_changed()

        def limit_length(*_a):
            length.setMaximum(max(0.2, total - start.value()))

        def jump(k):
            spot = places[k][1]
            if spot:
                horiz.setValue(spot[0])
                vert.setValue(spot[1])
            place.blockSignals(True)
            place.setCurrentIndex(0)
            place.blockSignals(False)

        start.valueChanged.connect(limit_length)
        for w_ in (start, length):
            w_.valueChanged.connect(apply)
        for w_ in (size, horiz, vert, opac):
            w_.valueChanged.connect(apply)
        place.currentIndexChanged.connect(jump)

        buttons = QHBoxLayout()
        gone = QPushButton("Remove layer")
        gone.setObjectName("danger")
        gone.clicked.connect(lambda: d.done(2))
        buttons.addWidget(gone)
        buttons.addStretch(1)
        for text, name, slot in (("Cancel", "", d.reject), ("Done", "primary", d.accept)):
            b = QPushButton(text)
            b.setObjectName(name)
            b.clicked.connect(slot)
            buttons.addWidget(b)
        g.addLayout(buttons, 9, 0, 1, 3)
        result = d.exec()
        if result == 2:
            self.remove_image_layer(self.img_layers.index(layer) if layer in self.img_layers else i)
        elif result != QDialog.DialogCode.Accepted:
            layer.clear()
            layer.update(backup)
            self.layers_changed()
        self.setFocus()

    def _overlay_sync(self):
        """Keep the click-through preview window on top of the video and draw the active layers."""
        ov = self.overlay
        show = bool(self.current_path and self.img_layers and self.in_editor()
                    and self.isVisible() and not self.isMinimized())
        vw, vh = self.player.video_get_size(0) if show else (0, 0)
        pos = self.player.get_time() if show else -1
        if not show or vw <= 0 or vh <= 0 or pos < 0:
            if ov.isVisible() and ov.drag is None:
                ov.hide()
            return
        vf = self.video_frame
        geo = QRect(vf.mapToGlobal(QPoint(0, 0)), vf.size())
        scale = min(geo.width() / vw, geo.height() / vh)
        fw, fh = vw * scale, vh * scale
        ox, oy = (geo.width() - fw) / 2, (geo.height() - fh) / 2
        items = []
        for n, layer in enumerate(self.img_layers):
            if not layer["at"] <= pos < layer["at"] + layer["dur"]:
                continue
            pm = self.layer_pixmap(layer["path"])
            if pm.isNull():
                continue
            w_ = max(2.0, fw * layer["size"])
            h_ = w_ * pm.height() / pm.width()
            items.append((n, pm, QRectF(ox + (fw - w_) * layer["x"], oy + (fh - h_) * layer["y"], w_, h_),
                          layer["opacity"]))
        if not items:
            if ov.isVisible() and ov.drag is None:
                ov.hide()
            return
        sel = self.img_lanes.sel
        key = (geo.getRect(), sel, tuple((n, id(pm), r.getRect(), op) for n, pm, r, op in items))
        if ov.geometry() != geo:
            ov.setGeometry(geo)
        if key != ov.key:
            ov.items, ov.key = items, key
            ov.frame = QRectF(ox, oy, fw, fh)
            region = QRegion()
            for n, _pm, r, _op in items:
                box = r.toAlignedRect()
                region = region.united(QRegion(box.adjusted(-10, -10, 10, 10) if n == sel else box))
            ov.setMask(region)
            ov.update()
        if not ov.isVisible():
            ov.show()

    def _music_stop(self):
        for pl, _path in self._music_players.values():
            pl.stop()

    def _gain(self, player, percent: int):
        """Set one player's loudness. A shared volume control would change both."""
        if player is None:
            return
        if percent == 100:
            player.set_equalizer(None)
            return
        eq = vlc.AudioEqualizer()
        # VLC's equalizer is at unity gain with a 12 dB preamp
        eq.set_preamp(max(-20.0, min(20.0, 12.0 + 20 * math.log10(max(percent, 1) / 100))))
        player.set_equalizer(eq)

    def _apply_gains(self):
        self._gain(self.player, self.aud_vol)
        for t in self.tracks:
            entry = self._music_players.get(t["uid"])
            if entry:
                self._gain(entry[0], t["vol"])

    def _audio_preview(self):
        if not self.in_editor() or not self.player.is_playing():
            return
        current = self.player.audio_get_track()
        if self.aud_vol == 0 and current != -1:
            self._orig_track = current
            self.player.audio_set_track(-1)
        elif self.aud_vol > 0 and current == -1 and self._orig_track is not None:
            self.player.audio_set_track(self._orig_track)
            self._orig_track = None

    def _music_sync(self):
        self._audio_preview()
        live = {t["uid"] for t in self.tracks}
        for uid in [u for u in self._music_players if u not in live]:     # track was removed
            self._music_players.pop(uid)[0].stop()
        if not self.tracks or not self.in_editor() or not self.player.is_playing():
            for pl, _path in self._music_players.values():
                if pl.is_playing():
                    pl.set_pause(1)
            return
        now = self.player.get_time()
        for t in self.tracks:
            rel = now - t["at"]
            entry = self._music_players.get(t["uid"])
            if t["vol"] == 0 or not 0 <= rel < t["out"] - t["in"]:
                if entry:
                    entry[0].stop()
                continue
            if entry is None or entry[1] != t["path"]:
                if entry:
                    entry[0].stop()
                inst = self.player.get_instance()
                pl = inst.media_player_new()
                pl.set_media(inst.media_new(str(t["path"])))
                entry = self._music_players[t["uid"]] = [pl, t["path"]]
                self._apply_gains()
            pl, target = entry[0], int(t["in"] + rel)
            if not pl.is_playing():
                pl.play()
                pl.set_time(target)
            elif abs(pl.get_time() - target) > 350:
                pl.set_time(target)

    def _export_dialog(self) -> bool:
        d = QDialog(self)
        d.setWindowTitle("Export")
        d.setMinimumWidth(460)
        g = QGridLayout(d)
        g.setContentsMargins(22, 20, 22, 18)
        g.setSpacing(10)
        head = QLabel("Export clip")
        head.setObjectName("head")
        g.addWidget(head, 0, 0, 1, 2)
        g.addWidget(QLabel(f"{fmt_tc(self.timeline.start)} to {fmt_tc(self.timeline.end)}"), 1, 0, 1, 2)
        def row(r, label, items, current):
            box = QComboBox()
            box.addItems(items)
            box.setCurrentIndex(current)
            g.addWidget(QLabel(label), r, 0)
            g.addWidget(box, r, 1)
            return box
        fmt = row(2, "Format", [f[0] for f in FORMATS], self.fmt_idx)
        qual = row(3, "Quality", [q[0] for q in QUALITY], self.q_idx)
        frame = row(4, "Frame", [f[0] for f in FRAMES], self.f_idx)
        sound = row(5, "Original sound", ["Keep", "Mute"], int(self.mute_audio))
        pick = QPushButton()
        g.addWidget(QLabel("Added audio"), 6, 0)
        g.addWidget(pick, 6, 1)
        mix = row(7, "How to add it", MIX_MODES, self.mix_idx)
        n_layers = len(self.img_layers)
        layer_info = QLabel()
        g.addWidget(QLabel("Image layers"), 8, 0)
        g.addWidget(layer_info, 8, 1)
        remove = QPushButton("Remove all added audio")
        remove.setObjectName("link")
        g.addWidget(remove, 9, 1)

        def sync():
            codec = FORMATS[fmt.currentIndex()][2]
            qual.setEnabled(codec in ("h264", "h265", "vp9", "gif"))
            frame.setEnabled(codec not in ("mp3", "m4a", "wav"))
            for w in (sound, pick):
                w.setEnabled(codec != "gif")
            on = bool(self.tracks) and codec != "gif"
            for w in (mix, remove):
                w.setEnabled(on)
            n = len(self.tracks)
            pick.setText("Add audio file..." if not n else
                         self.tracks[0]["path"].name if n == 1 else f"{n} music tracks - add more...")
            if codec in ("mp3", "m4a", "wav"):
                layer_info.setText("Not used in audio-only files")
            elif n_layers:
                layer_info.setText(f"{n_layers} layer{'s' if n_layers != 1 else ''} will be added")
            else:
                layer_info.setText("None - use \"Add image\" in the editor")
        def forget():
            self.tracks = []
            self.lanes.sel = -1
            sync()
        pick.clicked.connect(lambda: (self.add_audio(), sync()))
        remove.clicked.connect(forget)
        fmt.currentIndexChanged.connect(lambda _i: sync())
        sync()

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        for text, name, slot in (("Cancel", "", d.reject), ("Export", "primary", d.accept)):
            b = QPushButton(text)
            b.setObjectName(name)
            b.clicked.connect(slot)
            buttons.addWidget(b)
        g.addLayout(buttons, 10, 0, 1, 2)
        accepted = d.exec()
        self.lanes.sync()
        if not accepted:
            return False
        self.fmt_idx, self.q_idx, self.f_idx = fmt.currentIndex(), qual.currentIndex(), frame.currentIndex()
        self.mute_audio = sound.currentIndex() == 1
        self.mix_idx = mix.currentIndex()
        self._save_prefs()
        return True

    def _export_layers(self, start_ms: int, duration_s: float):
        """Image layers that overlap the clip, with their start/end in seconds from the clip start."""
        end_ms = start_ms + duration_s * 1000
        found = []
        for layer in self.img_layers:
            if not layer["path"].is_file():
                continue
            a, b = max(layer["at"], start_ms), min(layer["at"] + layer["dur"], end_ms)
            if b - a >= 50:
                found.append((layer, (a - start_ms) / 1000, (b - start_ms) / 1000))
        return found

    def _source_size(self, src: Path):
        """Pixel size of the video: from VLC, else by asking FFmpeg."""
        vw, vh = self.player.video_get_size(0)
        if vw > 0 and vh > 0:
            return vw, vh
        ffmpeg = find_ffmpeg()
        if ffmpeg:
            try:
                flags = 0x08000000 if sys.platform.startswith("win") else 0
                out = subprocess.run([ffmpeg, "-hide_banner", "-i", str(src)], capture_output=True,
                                     text=True, timeout=20, creationflags=flags).stderr
                m = re.search(r"Video:.*?[ ,](\d{2,5})x(\d{2,5})", out)
                if m:
                    return int(m[1]), int(m[2])
            except (OSError, subprocess.SubprocessError):
                pass
        return 1920, 1080

    def _build_export_args(self, src: Path, out: str, start_ms: int, duration_s: float):
        """FFmpeg arguments, or None when an audio-only export has no audio."""
        _label, _ext, codec = FORMATS[self.fmt_idx]
        kind, val = QUALITY[self.q_idx][1]
        frame = FRAMES[self.f_idx][1]
        audio_only = codec in ("mp3", "m4a", "wav")
        original = codec != "gif" and not self.mute_audio and self.player.audio_get_track_count() > 0
        args = ["-hide_banner", "-y", "-nostats", "-progress", "pipe:1"]
        if start_ms > 0:
            args += ["-ss", f"{start_ms / 1000:.3f}"]
        args += ["-i", str(src)]
        delays, vols = [], []                    # one entry per music input (ms, percent)
        for t in ([] if codec == "gif" else self.tracks):
            if not t["path"].is_file():
                continue
            rel = t["at"] - start_ms
            seek = t["in"] + max(0, -rel)
            delay = max(0, rel)
            play = min(t["out"] - seek, int(duration_s * 1000) - delay)
            if play > 0:                          # otherwise the music lies outside the clip
                args += ["-ss", f"{seek / 1000:.3f}", "-t", f"{play / 1000:.3f}", "-i", str(t["path"])]
                delays.append(int(delay))
                vols.append(t["vol"])
        extra = bool(delays)
        layers = [] if audio_only else self._export_layers(start_ms, duration_s)
        first_img = 1 + len(delays)
        for layer, _a, _b in layers:
            args += ["-loop", "1", "-t", f"{duration_s:.3f}", "-i", str(layer["path"])]
        args += ["-t", f"{duration_s:.3f}"]          # output length, after all inputs
        if not audio_only:
            args += ["-map", "[vout]" if layers else "0:v:0"]

        if self.aud_vol == 0:
            original = False
        chain = f"[0:a:0]volume={self.aud_vol / 100},apad" if original and self.aud_vol != 100 else ""
        if audio_only and not (original or extra):
            return None

        tracks = 0
        if extra:
            parts = [f"[{k + 1}:a:0]volume={vols[k] / 100},adelay={dl}:all=1[mu{k}]"
                     for k, dl in enumerate(delays)]
            if len(delays) > 1:                   # several tracks play together as one music bed
                parts.append("".join(f"[mu{k}]" for k in range(len(delays)))
                             + f"amix=inputs={len(delays)}:duration=longest:normalize=0[mus]")
            mgraph, music = ";".join(parts), "[mus]" if len(delays) > 1 else "[mu0]"
            mode = self.mix_idx if original else 1
            if mode == 2 and audio_only:
                mode = 0
            if mode == 0:
                head, clip = (f"{chain}[o];", "[o]") if chain else ("", "[0:a:0]")
                graph = f"{head}{mgraph};{clip}{music}amix=inputs=2:duration=first:normalize=0[a]"
            elif mode == 1:
                graph = f"{mgraph};{music}apad[a]"
            else:
                graph = f"{mgraph};{music}anull[a]" + (f";{chain}[o]" if chain else "")
            args += ["-filter_complex", graph]
            if mode == 2:
                args += ["-map", "[o]" if chain else "0:a?"]
            args += ["-map", "[a]"]
            tracks = 2 if mode == 2 else 1
        elif original:
            if chain:
                args += ["-filter_complex", f"{chain}[a]", "-map", "[a]"]
            else:
                args += ["-map", "0:a:0"]
            tracks = 1

        vw, vh = self._source_size(src) if layers else (0, 0)
        base_w = vw
        if frame == "9:16":
            base_w = min(vw, vh * 9 / 16)
        elif frame == "1:1":
            base_w = min(vw, vh)

        def video_filter(chain):
            """-vf for plain exports; a filter graph that lays the image layers over the video."""
            if not layers:
                return ["-vf", ",".join(chain)]
            head = chain[:1] if chain and chain[0].startswith("crop=") else []
            tail = chain[len(head):]
            parts, cur = [], "[0:v:0]"
            if head:
                parts.append(f"{cur}{head[0]}[base]")
                cur = "[base]"
            for n, (layer, a, b) in enumerate(layers):
                fade = f",colorchannelmixer=aa={layer['opacity']:.3f}" if layer["opacity"] < 0.999 else ""
                width = max(2, int(base_w * layer["size"]))
                parts.append(f"[{first_img + n}:v]format=rgba,scale={width}:-1{fade}[im{n}]")
                parts.append(
                    f"{cur}[im{n}]overlay=x='(main_w-overlay_w)*{layer['x']:.4f}'"
                    f":y='(main_h-overlay_h)*{layer['y']:.4f}'"
                    f":enable='between(t,{a:.3f},{b:.3f})':shortest=1[ov{n}]")
                cur = f"[ov{n}]"
            parts.append(f"{cur}{','.join(tail) or 'null'}[vout]")
            return ["-filter_complex", ";".join(parts)]

        vf = []
        if frame == "9:16":
            vf.append("crop='min(iw,ih*9/16)':ih")
        elif frame == "1:1":
            vf.append("crop='min(iw,ih)':'min(iw,ih)'")
        audio_k = 192 if kind == "crf" else 128
        if codec == "gif":
            width = 640 if val in (18, 25) else 320 if val in (28, 10) else 480
            vf.append(f"fps=12,scale='min({width},iw)':-2:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse")
            args += video_filter(vf) + ["-loop", "0"]
        elif not audio_only:
            lib = {"h264": "libx264", "h265": "libx265", "vp9": "libvpx-vp9"}[codec]
            vcodec = ["-c:v", lib]
            if codec != "vp9":
                vcodec += ["-preset", "medium"]
            if kind == "crf":
                crf = val + {"h264": 0, "h265": 5, "vp9": 13}[codec]
                vcodec += ["-crf", str(crf)] + (["-b:v", "0"] if codec == "vp9" else [])
            else:
                bits = val * 1024 * 1024 * 8 * 0.90
                vk = max(150, int(bits / max(duration_s, 0.5) / 1000 - audio_k * tracks))
                if vk < 1800:
                    vf.append(f"scale=-2:'min({480 if vk < 700 else 720},ih)'")
                vcodec += ["-b:v", f"{vk}k", "-maxrate", f"{int(vk * 1.15)}k", "-bufsize", f"{vk * 2}k"]
            if codec == "h265" and out.lower().endswith(".mp4"):
                vcodec += ["-tag:v", "hvc1"]
            vf.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
            args += video_filter(vf) + vcodec + ["-pix_fmt", "yuv420p"]

        if tracks:
            acodec = {"vp9": "libopus", "mp3": "libmp3lame", "wav": "pcm_s16le"}.get(codec, "aac")
            args += ["-c:a", acodec]
            if codec != "wav":
                args += ["-b:a", f"{audio_k}k"]
        if out.lower().endswith((".mp4", ".mov", ".m4a")):
            args += ["-movflags", "+faststart"]
        return args + [out]

    # -------------------------------------------------- Start / end markers
    def mark_start(self):
        tl = self.timeline
        if not self.current_path or tl.duration <= 0:
            return
        t = max(0, self.player.get_time())
        if t >= tl.end - tl.MIN_LEN:
            return
        tl.setRange(t, tl.end)

    def mark_end(self):
        tl = self.timeline
        if not self.current_path or tl.duration <= 0:
            return
        t = min(tl.duration, self.player.get_time())
        if t <= tl.start + tl.MIN_LEN:
            return
        tl.setRange(tl.start, t)

    def _update_clip_label(self, start: int, end: int):
        if self.timeline.duration <= 0:
            for w in (self.clip_label, self.in_start, self.in_end):
                w.clear()
            return
        self.lanes.sync()
        self.in_start.setText(fmt_tc(start))
        self.in_end.setText(fmt_tc(end))
        self.clip_label.setText(f"Clip length {fmt_tc(end - start)}   -   drag the top bar to move it")

    def _typed_range(self):
        tl = self.timeline
        def parse(box, fallback):
            try:
                total = 0.0
                for part in box.text().split(":"):
                    total = total * 60 + float(part)
                return int(total * 1000)
            except (ValueError, OverflowError):
                return fallback
        if tl.duration > 0 and (self.in_start.isModified() or self.in_end.isModified()):
            a = max(0, min(parse(self.in_start, tl.start), tl.duration - tl.MIN_LEN))
            b = max(a + tl.MIN_LEN, min(parse(self.in_end, tl.end), tl.duration))
            for box in (self.in_start, self.in_end):
                box.setModified(False)
            tl.setRange(a, b)
            self._on_seek(a)
        self.setFocus()

    def play_clip(self):
        if not self.current_path or self._restarting:
            return
        start = self.timeline.start
        if self._needs_restart():
            self._restart_at(start)
            return
        self.player.set_time(self._clamp_ms(start))
        self._last_pos = start
        self.player.play()

    # ---------------------------------------------------------- Fullscreen
    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            self.bottom.show()
            self.topbar.show()
        elif self.in_editor():
            self.showFullScreen()
            self.bottom.hide()
            self.topbar.hide()

    # -------------------------------------------------------------- Export
    def export_clicked(self):
        if self.export_proc is not None:
            ask(self, "Export already running", "Wait for it to finish, or cancel it with the "
                "button at the bottom.", [("OK", "primary")])
            return
        self.start_export()

    def cancel_export(self):
        if self.export_proc is not None:
            self.export_cancelled = True
            self.export_proc.kill()

    def start_export(self):
        if not self.current_path:
            return
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            QMessageBox.warning(
                self, "FFmpeg not found",
                "FFmpeg was not found on your PATH.\n\n"
                "Install it with `winget install Gyan.FFmpeg` (Windows), "
                "`brew install ffmpeg` (macOS) or `sudo apt install ffmpeg` (Linux), "
                "then restart the app.",
            )
            return

        src = self.current_path
        tl = self.timeline
        lib = self.settings.library_dir
        try:
            lib.mkdir(parents=True, exist_ok=True)
        except OSError:
            lib = src.parent
        if not self._export_dialog():
            return
        ext = FORMATS[self.fmt_idx][1]
        default = unique_path(lib / f"{src.stem}_clip.{ext}")
        out, _ = QFileDialog.getSaveFileName(
            self, "Save as", str(default), f"{ext.upper()} (*.{ext})")
        if not out:
            return
        if not out.lower().endswith(f".{ext}"):
            out += f".{ext}"
        if Path(out).resolve() == src.resolve():
            QMessageBox.warning(self, "Export", "Choose a different file name than the source.")
            return

        start_ms, end_ms = tl.start, tl.end
        duration_s = max(0.0, (end_ms - start_ms) / 1000.0)
        args = self._build_export_args(src, out, start_ms, duration_s)
        if args is None:
            ask(self, "No audio", "This clip has no sound to export. Add an audio file or keep "
                "the original sound.", [("OK", "primary")])
            return

        self.export_total_s = duration_s
        self.export_out = out
        self.export_buf = ""
        self.export_err = ""
        self.export_cancelled = False

        proc = QProcess(self)
        proc.readyReadStandardOutput.connect(self._export_stdout)
        proc.readyReadStandardError.connect(self._export_stderr)
        proc.finished.connect(self._export_finished)
        proc.errorOccurred.connect(self._export_error)
        self.export_proc = proc

        self.export_bar.setValue(0)
        self.export_src = src
        self._export_sig = self._edit_sig()
        self.export_label.setText("Exporting...")
        self.export_row.show()

        proc.start(ffmpeg, args)

    def _export_stdout(self):
        if not self.export_proc:
            return
        self.export_buf += bytes(self.export_proc.readAllStandardOutput()).decode(
            "utf-8", errors="replace")
        *lines, self.export_buf = self.export_buf.split("\n")
        for line in lines:
            key, _, val = line.strip().partition("=")
            if key in ("out_time_us", "out_time_ms") and val.lstrip("-").isdigit():
                secs = int(val) / 1_000_000  # both keys are microseconds
                if self.export_total_s > 0:
                    frac = max(0.0, min(1.0, secs / self.export_total_s))
                    self.export_bar.setValue(int(frac * 1000))
                    self.export_label.setText(f"Exporting... {frac * 100:.0f}%")

    def _export_stderr(self):
        if self.export_proc:
            self.export_err += bytes(self.export_proc.readAllStandardError()).decode(
                "utf-8", errors="replace")
            self.export_err = self.export_err[-4000:]

    def _export_error(self, err):
        if err == QProcess.ProcessError.FailedToStart:
            self._export_cleanup()
            QMessageBox.critical(self, "Export failed", "FFmpeg could not be started.")

    def _export_finished(self, code, _status):
        cancelled = self.export_cancelled
        out = self.export_out
        err_tail = "\n".join(self.export_err.strip().splitlines()[-6:])
        self._export_cleanup()
        if cancelled:
            try:
                Path(out).unlink(missing_ok=True)
            except OSError:
                pass
            return
        if code != 0:
            QMessageBox.critical(self, "Export failed",
                                 f"FFmpeg exited with code {code}.\n\n{err_tail}")
            return

        self.settings.add_export(Path(out))
        if self.current_path == self.export_src:
            self._saved_sig = self._export_sig
        if self.draft and self.draft["path"] == self.export_src and self.draft["sig"] == self._export_sig:
            self.draft = None                        # that edit is exported now
        try:
            size = fmt_size(Path(out).stat().st_size)
        except OSError:
            size = "?"
        if not self.in_editor():
            self.home.refresh()
        if self.current_path != self.export_src or self.player.is_playing():
            Toast(self, "Export complete", Path(out).name, out, lambda: self.show_in_library(Path(out)))
            return
        choice = ask(self, "Export complete", f"{out}\n\nSize: {size}",
                     [("Copy file", ""), ("Show in Explorer", ""), ("Go to folder", ""),
                      ("Done", "primary")])
        if choice == 0:
            copy_file_to_clipboard(Path(out))
        elif choice == 1:
            reveal_or_warn(self, Path(out))
        elif choice == 2:
            self.show_in_library(Path(out))

    def _export_cleanup(self):
        if self.export_proc is not None:
            self.export_proc.deleteLater()
        self.export_proc = None
        self.export_row.hide()
        if not self.in_editor():
            self.home.refresh()

    # ------------------------------------------------------------ Keyboard
    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_H, Qt.Key.Key_F1, Qt.Key.Key_Question):
            show_shortcuts(self)
            return
        if not self.in_editor():
            if e.key() == Qt.Key.Key_F2:
                chosen = self.home.grid.selected()
                if len(chosen) == 1 and self.home.tab != "trash":
                    self.home._rename(str(chosen[0]))
                return
            if e.key() == Qt.Key.Key_Delete:
                self.home.delete_selected()
                return
            if e.key() == Qt.Key.Key_Escape:
                self.home.grid.clear_selection()
            super().keyPressEvent(e)
            return
        k = e.key()
        handlers = {
            "play": self.toggle_play, "back": lambda: self.seek_by(-5000), "fwd": lambda: self.seek_by(5000),
            "vol_up": lambda: self.change_volume(5), "vol_down": lambda: self.change_volume(-5),
            "mute": self.toggle_mute, "fullscreen": self.toggle_fullscreen,
            "leave": lambda: self.toggle_fullscreen() if self.isFullScreen() else self.go_home(),
            "frame_back": lambda: self.step_frame(-1), "frame_fwd": lambda: self.step_frame(1),
            "mark_in": self.mark_start, "mark_out": self.mark_end,
            "export": lambda: self.start_export() if self.export_proc is None else None,
            "shot": self.snapshot, "next": lambda: self.open_neighbor(1), "prev": lambda: self.open_neighbor(-1),
            "slower": lambda: self._step_rate(-1), "faster": lambda: self._step_rate(1),
            "loop": lambda: self.btn_loop.toggle() if self.btn_loop.isEnabled() else None,
            "del_layer": lambda: self.remove_image_layer(self.img_lanes.sel)
            if 0 <= self.img_lanes.sel < len(self.img_layers) else None,
        }
        pressed = key_of(e)
        action = next((a for a, s in KEYS.items() if s == pressed), None)
        if action:
            handlers[action]()
        elif Qt.Key.Key_0.value <= k <= Qt.Key.Key_9.value:
            if self.timeline.duration > 0 and not self._restarting:
                self._request_seek(self.timeline.duration * (k - Qt.Key.Key_0.value) // 10)
                self._flush_seek()
        else:
            super().keyPressEvent(e)

    def closeEvent(self, e):
        if self.export_proc is not None and ask(
                self, "Export still running", "Quit and lose this export?",
                [("Keep exporting", ""), ("Quit", "danger")]) != 1:
            e.ignore()
            return
        if self.export_proc is None and not self._confirm_quit():
            e.ignore()
            return
        self._remember_position()
        self._save_prefs()
        d = self.thumb_dir
        self._stop_thumbs()
        if d:
            shutil.rmtree(d, ignore_errors=True)
        if self.export_proc is not None:
            self.export_cancelled = True
            self.export_proc.kill()
            self.export_proc.waitForFinished(2000)
        self.timer.stop()
        self.ov_timer.stop()
        self.overlay.close()
        self.overlay.deleteLater()
        for pl, _path in list(self._music_players.values()):      # preview music players
            pl.stop()
            pl.release()
        self._music_players.clear()
        for proc in self.findChildren(QProcess):                  # waveform / thumbnail ffmpeg jobs
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()
                proc.waitForFinished(500)
        self.player.stop()
        self.player.release()
        self.instance.release()
        super().closeEvent(e)
        QApplication.quit()


def main():
    # Give the app its own taskbar identity so Windows shows our icon, not Python's.
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass

    app = QApplication(sys.argv)
    app.setApplicationName("VibePlayer")
    app.setStyle("Fusion")
    app.setFont(QFont("Segoe UI", 10))
    apply_accent(Settings().data.get("accent", "#ff6a00"))
    app.setWindowIcon(make_app_icon())

    win = Player()
    win.show()

    # "Open with" / `python vibeplayer.py video.mp4` goes straight to the editor.
    if len(sys.argv) > 1 and Path(sys.argv[1]).is_file():
        QTimer.singleShot(100, lambda: win.load(Path(sys.argv[1])))

    code = app.exec()
    # Leave for real: a leftover VLC or FFmpeg thread must not keep VibePlayer running
    # (a running app locks its own folder, so it couldn't be moved or deleted).
    os._exit(code)


# ------------------------------------------------------------ embedded assets
# The VibePlayer logo mark (PNG, base64) so the app needs no extra files.
LOGO_PNG_B64 = (
    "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"
    "AS6xvsD1lf3VAAAAAElFTkSuQmCC"
)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        report_fatal("VibePlayer error", traceback.format_exc())
        sys.exit(1)
