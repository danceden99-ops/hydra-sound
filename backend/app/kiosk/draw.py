"""The status screen as a picture: 1920 x 1080, scaled to the display. Only text, boxes and the cover."""

from __future__ import annotations

import io
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONTS = Path(__file__).parent / "fonts"
WIDTH, HEIGHT = 1920, 1080
BG, PANEL, TEXT, SOFT, DETAIL = "#0d1117", "#161b22", "#e6edf3", "#a3adb8", "#c3ccd6"
BLUE, GREEN, GREEN_TEXT, RED, RED_TEXT, AMBER = "#58a6ff", "#3fb950", "#56d364", "#ff7b72", "#ff9b94", "#e3b341"
LINE, TRACK, NO_COVER, SAVER = "#262d36", "#2a323c", "#21303f", "#7d8794"
EDGE = {"on": GREEN, "dsp": BLUE, "bad": RED, "": "#3a434e"}
X0, X1 = 72, WIDTH - 72
REGULAR, MEDIUM, BOLD = "Regular", "Medium", "SemiBold"


@lru_cache(maxsize=1)
def _other_font() -> str:
    """A font of this system with Chinese, Japanese and Korean letters, if there is one."""
    try:
        res = subprocess.run(["fc-match", "-f", "%{file}", "sans:lang=ja"], capture_output=True, text=True, timeout=5, check=False)
        path = res.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        path = ""
    usual = Path("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf")
    return str(usual) if usual.is_file() else path if path and Path(path).is_file() else ""


class Picture:
    def __init__(self, width: int = WIDTH, height: int = HEIGHT, shift: tuple[int, int] = (0, 0)) -> None:
        self.k = min(width / WIDTH, height / HEIGHT)
        self.ox = (width - WIDTH * self.k) / 2 + shift[0]
        self.oy = (height - HEIGHT * self.k) / 2 + shift[1]
        self.image = Image.new("RGB", (width, height), BG)
        self.d = ImageDraw.Draw(self.image)

    # -------------------------------------------------------------- letters
    def font(self, size: float, weight: str = REGULAR):
        return _font(weight, max(8, round(size * self.k)))

    def runs(self, text: str, size: float, weight: str) -> list[tuple[str, object]]:
        """The text in pieces that one font can write."""
        main = self.font(size, weight)
        other = _font(_other_font(), max(8, round(size * self.k))) if _other_font() else None
        out: list[tuple[str, object]] = []
        for ch in text:
            f = main if other is None or _has(weight, ch) or not _has(_other_font(), ch) else other
            if out and out[-1][1] is f:
                out[-1] = (out[-1][0] + ch, f)
            else:
                out.append((ch, f))
        return out

    def length(self, text: str, size: float, weight: str = REGULAR) -> float:
        return sum(f.getlength(t) for t, f in self.runs(text, size, weight)) / self.k

    def fit(self, text: str, width: float, size: float, weight: str = REGULAR) -> str:
        """The text, shortened with an ellipsis to ``width``."""
        if self.length(text, size, weight) <= width:
            return text
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            if self.length(text[:mid].rstrip() + "\u2026", size, weight) <= width:
                low = mid
            else:
                high = mid - 1
        return text[:low].rstrip() + "\u2026"

    def wrap(self, text: str, width: float, size: float, weight: str, lines: int) -> list[str]:
        out, words = [], text.split()
        while words and len(out) < lines:
            n = len(words)
            if len(out) < lines - 1:
                while n > 1 and self.length(" ".join(words[:n]), size, weight) > width:
                    n -= 1
            out.append(self.fit(" ".join(words[:n]), width, size, weight))
            words = words[n:]
        return out

    def text(self, x: float, y: float, text: str, size: float, color: str = TEXT, weight: str = REGULAR, right: bool = False) -> None:
        """``y``: the middle of the line's capitals and small letters."""
        if right:
            x -= self.length(text, size, weight)
        px, py = self.ox + x * self.k, self.oy + (y + size * 0.35) * self.k
        for part, f in self.runs(text, size, weight):
            self.d.text((px, py), part, fill=color, font=f, anchor="ls")
            px += f.getlength(part)

    # -------------------------------------------------------------- shapes
    def _box(self, x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
        return round(self.ox + x * self.k), round(self.oy + y * self.k), max(1, round(w * self.k)), max(1, round(h * self.k))

    def round_box(self, x: float, y: float, w: float, h: float, r: float, color: str) -> None:
        px, py, pw, ph = self._box(x, y, w, h)
        self.image.paste(color, (px, py), _mask(pw, ph, max(1, round(r * self.k))))

    def paste_cover(self, x: float, y: float, side: float, cover: bytes) -> bool:
        try:
            src = Image.open(io.BytesIO(cover))
            src.draft("RGB", (1000, 1000))
            if src.width * src.height > 40_000_000:
                return False
            src = src.convert("RGB")
        except Exception:  # a broken picture is no reason to show nothing at all
            return False
        px, py, pw, _ph = self._box(x, y, side, side)
        s = min(src.size)
        left, top = (src.width - s) // 2, (src.height - s) // 2
        src = src.resize((pw, pw), Image.LANCZOS, box=(left, top, left + s, top + s))
        self.image.paste(src, (px, py), _mask(pw, pw, max(1, round(10 * self.k))))
        return True

    def cross(self, x: float, y: float, size: float, color: str) -> None:
        a, b = size / 2, max(1, round(3.5 * self.k))
        for dx in (a, -a):
            self.d.line([(self.ox + (x - dx) * self.k, self.oy + (y - a) * self.k), (self.ox + (x + dx) * self.k, self.oy + (y + a) * self.k)], fill=color, width=b)


@lru_cache(maxsize=64)
def _font(name: str, size: int):
    path = FONTS / f"IBMPlexSans-{name}.ttf" if name in (REGULAR, MEDIUM, BOLD) else name
    return ImageFont.truetype(str(path), size, layout_engine=ImageFont.Layout.BASIC)


@lru_cache(maxsize=2000)
def _has(name: str, ch: str) -> bool:
    """Can this font write the letter? (A missing one is drawn as the font's own empty box.)"""
    if ch.isspace():
        return True
    f = _font(name, 24)
    a, b = f.getmask(ch), f.getmask("\U0010fffe")
    return a.size != b.size or bytes(a) != bytes(b)


@lru_cache(maxsize=24)
def _mask(w: int, h: int, r: int) -> Image.Image:
    big = Image.new("L", (w * 4, h * 4), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, w * 4 - 1, h * 4 - 1), r * 4, fill=255)
    return big.resize((w, h), Image.BOX)


# ------------------------------------------------------------------ the screens


# Made to be read from across a room (12 ft): the cover, the title and the volume come first.
TOP, COVER, GAP = 82, 726, 54
NUMBER = 264  # the volume's percent number
VOLUME_Y = TOP + COVER - NUMBER * 0.36
VOLUME_HALF = NUMBER * 0.4  # nothing else is drawn this far above and below it
FAINT, MUTE_RED, MUTE_FAINT = "#4a5563", "#ff4d45", "#5c2422"  # faint: between two flashes


def _header(p: Picture, s: dict) -> None:
    p.round_box(X0, 38, 16, 16, 8, BLUE)
    p.text(X0 + 32, 46, "Hydra Sound", 28, TEXT, BOLD)
    if s.get("profile"):
        p.text(X1, 46, p.fit(f"{s['profile']} profile", 900, 28), 28, SOFT, right=True)


def _beside(s: dict) -> int:
    """Where the text begins: beside the cover, if there is one."""
    return X0 + COVER + GAP if s.get("art") else X0


def _now(p: Picture, s: dict, cover: bytes) -> None:
    x = _beside(s)
    if s.get("art") and not (cover and p.paste_cover(X0, TOP, COVER, cover)):
        p.round_box(X0, TOP, COVER, COVER, 10, NO_COVER)
    width = X1 - x
    p.text(x, TOP + 18, p.fit(s["heading"], width, 34, MEDIUM), 34, GREEN_TEXT if s["state"] == "playing" else SOFT, MEDIUM)
    # A long title gets two lines, and smaller letters if that is not enough.
    size = 100 if s.get("art") else 132
    title = s["title"] or "Unknown title"
    if p.length(title, size, BOLD) > width:
        size = 80
    lines = p.wrap(title, width, size, BOLD, 2)
    y = TOP + 62 + size * 0.55
    for line in lines:
        p.text(x, y, line, size, TEXT, BOLD)
        y += size * 1.12
    y += 34 - size * 0.55
    if s.get("artist"):
        p.text(x, y, p.fit(s["artist"], width, 58), 58, TEXT)
        y += 66
    if s.get("album"):
        p.text(x, y, p.fit(s["album"], width, 42), 42, SOFT)


def _volume(p: Picture, s: dict, lit: bool = True) -> None:
    v, x = s.get("volume"), _beside(s)
    if not v:
        return
    size, shown = (NUMBER * 0.84, "MUTE") if v["muted"] else (NUMBER, f"{v['percent']}%")
    bright, faint = (MUTE_RED, MUTE_FAINT) if v["muted"] else (TEXT, FAINT)
    b = X1 - max(p.length(shown, size, BOLD), p.length("88%", NUMBER, BOLD)) - 40
    p.text(x, VOLUME_Y - 60, p.fit(v["label"], b - x, 34), 34, SOFT)
    p.round_box(x, VOLUME_Y - 18, b - x, 36, 18, TRACK)
    if v["percent"] > 0:
        p.round_box(x, VOLUME_Y - 18, max(36, (b - x) * min(100, v["percent"]) / 100), 36, 18, SOFT if v["muted"] else BLUE)
    p.text(X1, VOLUME_Y, shown, size, bright if lit else faint, BOLD, right=True)


def _flow(p: Picture, s: dict) -> None:
    top, height, arrow = 830, 104, 60
    nodes = s["nodes"]
    share = [1.0, 1.35, 0.72, 1.35][: len(nodes)]
    unit = (X1 - X0 - arrow * (len(nodes) - 1)) / sum(share)
    x = X0
    for i, (n, part) in enumerate(zip(nodes, share, strict=False)):
        w = unit * part
        p.round_box(x, top, w, height, 10, EDGE.get(n.get("tone", ""), EDGE[""]))
        p.round_box(x + 2.5, top + 2.5, w - 5, height - 5, 8, PANEL)
        inner = w - 40
        p.text(x + 20, top + 22, p.fit(n["title"], inner, 21), 21, SOFT)
        size = 28 if p.length(n["line"], 28, BOLD) <= inner else 24
        p.text(x + 20, top + 52, p.fit(n["line"], inner, size, BOLD), size, TEXT, BOLD)
        size = 21 if p.length(n["detail"], 21) <= inner else 19
        p.text(x + 20, top + 82, p.fit(n["detail"], inner, size), size, DETAIL)
        x += w
        if i < len(nodes) - 1:
            _arrow(p, x + 15, top + height / 2)
            x += arrow


def _arrow(p: Picture, x: float, y: float) -> None:
    w = max(1, round(3 * p.k))

    def at(dx: float, dy: float) -> tuple[float, float]:
        return p.ox + (x + dx) * p.k, p.oy + (y + dy) * p.k

    p.d.line([at(0, 0), at(30, 0)], fill="#8b949e", width=w)
    p.d.line([at(19, -11), at(30, 0), at(19, 11)], fill="#8b949e", width=w, joint="curve")


def _footer(p: Picture, s: dict) -> None:
    p.round_box(X0, 962, X1 - X0, 2, 1, LINE)
    y, notice = 1004, s["notice"]
    room = 680
    text = p.fit(notice["text"], room, 31, MEDIUM if notice["level"] else REGULAR)
    p.text(X1, y, text, 31, {"bad": RED_TEXT, "warn": AMBER}.get(notice["level"], DETAIL), MEDIUM if notice["level"] else REGULAR, right=True)
    x, end = X0, X1 - p.length(text, 31, MEDIUM if notice["level"] else REGULAR) - 48
    labels = [f"{b['name']} {b['text']}" for b in s["boxes"]]
    if sum(p.length(t, 31) + 78 for t in labels) > end - x:  # the green dot says "ready" as well
        labels = [b["name"] if b["ok"] else t for b, t in zip(s["boxes"], labels, strict=True)]
    wide = [p.length(t, 31) for t in labels]
    over = sum(w + 78 for w in wide) - (end - x)
    for b, label, w in zip(s["boxes"], labels, wide, strict=True):
        if over > 0:
            label = p.fit(label, max(90.0, w - over * w / sum(wide)), 31)
        if b["ok"]:
            p.round_box(x, y - 8, 16, 16, 8, GREEN)
        else:
            p.cross(x + 9, y, 18, RED)
        p.text(x + 30, y, label, 31, DETAIL if b["ok"] else RED_TEXT)
        x += 30 + p.length(label, 31) + 48


def status_picture(s: dict, cover: bytes = b"", width: int = WIDTH, height: int = HEIGHT, shift: tuple[int, int] = (0, 0)) -> Image.Image:
    p = Picture(width, height, shift)
    _header(p, s)
    if s["mode"] == "message":
        p.text(X0, 430, p.fit(s["title"], X1 - X0, 76, BOLD), 76, TEXT, BOLD)
        p.text(X0, 530, p.fit(s["detail"], X1 - X0, 38), 38, SOFT)
        return p.image
    _now(p, s, cover)
    _volume(p, s)
    _flow(p, s)
    _footer(p, s)
    return p.image


def volume_strip(s: dict, lit: bool, width: int = WIDTH, height: int = HEIGHT, shift: tuple[int, int] = (0, 0)) -> tuple[Image.Image, int, int]:
    """Only the volume, and where it belongs on the status picture: it changes far more often than the rest."""
    p = Picture(width, height, shift)
    x = _beside(s) - 4
    px, py, w, h = p._box(x, VOLUME_Y - VOLUME_HALF, X1 - x + 4, 2 * VOLUME_HALF)
    p.image = Image.new("RGB", (w, h), BG)
    p.d = ImageDraw.Draw(p.image)
    p.ox, p.oy = p.ox - px, p.oy - py
    _volume(p, s, lit)
    return p.image, px, py


def saver_text(text: str, width: int = WIDTH, height: int = HEIGHT) -> Image.Image:
    """The sentence of the screen saver on black, with a black edge that wipes its old place."""
    p = Picture(width, height)
    size, edge = 60, 8
    text = p.fit(text, WIDTH - 300, size, MEDIUM)
    w, h = round(p.length(text, size, MEDIUM) * p.k) + 2 * edge + 2, round(size * 1.4 * p.k) + 2 * edge
    strip = Image.new("RGB", (w, h), "black")
    p.image, p.d, p.ox, p.oy = strip, ImageDraw.Draw(strip), edge, edge
    p.text(0, size * 0.7, text, size, SAVER, MEDIUM)
    return strip


def pixels(image: Image.Image) -> bytes:
    """As the display wants them: blue, green, red, unused."""
    return image.tobytes("raw", "BGRX")
