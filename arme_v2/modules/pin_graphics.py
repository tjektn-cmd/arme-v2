"""Generate 1000x1500 vertical Pinterest Pin graphics for Autopilot drafts."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

from PIL import Image, ImageDraw, ImageFont

PIN_WIDTH = 1000
PIN_HEIGHT = 1500
PIN_BG = "#0F172A"
PIN_CARD = "#1E293B"
PIN_ACCENT = "#38BDF8"
PIN_ACCENT_GREEN = "#22C55E"
PIN_TEXT = "#F8FAFC"
PIN_MUTED = "#CBD5E1"
PIN_CTA = "Free Done-For-You Setup"
SAFE_PIN_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.png$")

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
)


def pins_dir(data_dir: Path) -> Path:
    path = Path(data_dir) / "media" / "pins"
    path.mkdir(parents=True, exist_ok=True)
    return path


def is_safe_pin_filename(filename: str) -> bool:
    name = (filename or "").strip()
    if not name or name != Path(name).name:
        return False
    if ".." in name or "/" in name or "\\" in name:
        return False
    return bool(SAFE_PIN_FILENAME.fullmatch(name))


def resolve_pin_path(data_dir: Path, filename: str) -> Path:
    if not is_safe_pin_filename(filename):
        raise ValueError("invalid pin media filename")
    root = pins_dir(data_dir).resolve()
    target = (root / filename).resolve()
    if target.parent != root:
        raise ValueError("invalid pin media filename")
    return target


def domain_label(url: str) -> str:
    host = urlparse(url or "").netloc.strip()
    if host:
        return host[:48]
    cleaned = (url or "").replace("https://", "").replace("http://", "").split("/")[0]
    return (cleaned or "arme")[:48]


def generate_pin_graphic(
    dest: Path,
    title: str,
    body: str,
    cta: str = PIN_CTA,
    domain: str = "",
) -> Path:
    """Write a crisp 1000x1500 PNG Pin card and return the destination path."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    image = Image.new("RGB", (PIN_WIDTH, PIN_HEIGHT), PIN_BG)
    draw = ImageDraw.Draw(image)
    _paint_gradient(image)

    draw.rectangle((0, 0, PIN_WIDTH, 18), fill=PIN_ACCENT)
    draw.rectangle((0, PIN_HEIGHT - 18, PIN_WIDTH, PIN_HEIGHT), fill=PIN_ACCENT_GREEN)

    card = (56, 120, PIN_WIDTH - 56, PIN_HEIGHT - 120)
    draw.rounded_rectangle(card, radius=36, fill=PIN_CARD)
    draw.rectangle((56, 120, 78, PIN_HEIGHT - 120), fill=PIN_ACCENT)

    title_font = _load_font(64, bold=True)
    body_font = _load_font(36, bold=False)
    cta_font = _load_font(34, bold=True)
    domain_font = _load_font(26, bold=False)
    kicker_font = _load_font(24, bold=True)

    draw.text((112, 168), "ARME  ·  PINTEREST", font=kicker_font, fill=PIN_ACCENT)

    headline = _clean_text(title) or "Free setup for local businesses"
    title_lines = _wrap_text(draw, headline, title_font, max_width=780, max_lines=5)
    y = 230
    for line in title_lines:
        draw.text((112, y), line, font=title_font, fill=PIN_TEXT)
        y += _line_height(title_font, 78)

    y += 28
    draw.rectangle((112, y, 280, y + 8), fill=PIN_ACCENT_GREEN)
    y += 40

    value_prop = _clean_text(body) or "Keep missed callers in the conversation with a free done-for-you setup."
    body_lines = _wrap_text(draw, value_prop, body_font, max_width=780, max_lines=3)
    for line in body_lines:
        draw.text((112, y), line, font=body_font, fill=PIN_MUTED)
        y += _line_height(body_font, 50)

    cta_text = _clean_text(cta) or PIN_CTA
    pill_top = PIN_HEIGHT - 340
    pill = (112, pill_top, PIN_WIDTH - 112, pill_top + 92)
    draw.rounded_rectangle(pill, radius=46, fill=PIN_ACCENT)
    cta_w = _text_width(draw, cta_text, cta_font)
    draw.text(
        ((PIN_WIDTH - cta_w) / 2, pill_top + 26),
        cta_text,
        font=cta_font,
        fill="#082F49",
    )

    label = _clean_text(domain) or "arme"
    label_w = _text_width(draw, label, domain_font)
    draw.text(
        ((PIN_WIDTH - label_w) / 2, pill_top + 118),
        label,
        font=domain_font,
        fill=PIN_MUTED,
    )

    image.save(dest, format="PNG", optimize=True)
    return dest


def _paint_gradient(image: Image.Image) -> None:
    draw = ImageDraw.Draw(image)
    top = (15, 23, 42)
    bottom = (30, 41, 59)
    for y in range(PIN_HEIGHT):
        ratio = y / max(PIN_HEIGHT - 1, 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * ratio) for i in range(3))
        draw.line((0, y, PIN_WIDTH, y), fill=color)


def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    ordered: Iterable[str]
    if bold:
        ordered = _FONT_CANDIDATES
    else:
        ordered = (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            *_FONT_CANDIDATES,
        )
    for candidate in ordered:
        path = Path(candidate)
        try:
            if path.is_file():
                return ImageFont.truetype(str(path), size=size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()
    except Exception:
        return ImageFont.load_default()


def _clean_text(value: str) -> str:
    return " ".join((value or "").replace("\n", " ").split())


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> float:
    try:
        return float(draw.textlength(text, font=font))
    except Exception:
        bbox = draw.textbbox((0, 0), text, font=font)
        return float(bbox[2] - bbox[0])


def _line_height(font: ImageFont.ImageFont, fallback: int) -> int:
    try:
        bbox = font.getbbox("Ag")
        return max(fallback, int(bbox[3] - bbox[1]) + 12)
    except Exception:
        return fallback


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int,
) -> list[str]:
    words = _clean_text(text).split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        if _text_width(draw, trial, font) <= max_width:
            current = trial
            continue
        lines.append(current)
        current = word
        if len(lines) >= max_lines:
            break
    if len(lines) < max_lines:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
    if len(lines) == max_lines and words:
        consumed = " ".join(lines)
        if len(consumed) < len(_clean_text(text)):
            last = lines[-1]
            while last and _text_width(draw, last + "…", font) > max_width:
                last = last[:-1]
            lines[-1] = (last.rstrip() + "…") if last else "…"
    return lines
