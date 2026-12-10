"""The host's logo, stamped by code on a generated picture: the bottom-left corner, one size rule, never the model.

An image model asked to draw a logo redraws it a little differently every time, so a lead picture is shot clean
(``photo.RULES`` forbids every mark) and the host's own wordmark is laid on afterwards with Pillow. The stamp is the
same file, size and place on every picture, on every site that passes its own ``Mark``.

Size and margin follow the picture's area (its geometric mean side), so a 16:9 lead, a square crop and a 4:3 crop
carry a logo of the same visual weight. The ink is chosen from the corner it sits on: the light wordmark on a dark
corner, the dark one on a bright corner, each with a faint halo in the opposite tone so a busy photograph never
swallows it. A picture narrower than ``Mark.min_width`` is left clean: a 9 px wordmark on a thumbnail is a smudge.

    mark = stamp.Mark(light=STATIC / "photo-mark-light.png", dark=STATIC / "photo-mark-dark.png")
    picture = stamp.stamp(picture, mark)

A host that serves crops of its pictures (cards, structured data) should crop the clean picture and stamp each
crop, so no crop ever cuts the logo in half; ``keel_web``'s ``media_variants["source_hook"]`` is made for that.
"""
from __future__ import annotations

import dataclasses
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageFilter, ImageStat


@dataclasses.dataclass(frozen=True)
class Mark:
    #: The wordmark for dark corners (light ink) and for bright corners (dark ink): transparent PNGs, rendered wide
    #: (1000 px or more) so every stamp is a downscale.
    light: Path
    dark: Path
    #: Logo width as a share of the picture's mean side, sqrt(width x height): 0.18 is 324 px on a 2400 x 1350 lead.
    width_share: float = 0.18
    #: Gap to the left and bottom edges, the same share rule: 0.045 is 81 px on a 2400 x 1350 lead.
    margin_share: float = 0.045
    #: Pictures narrower than this stay clean.
    min_width: int = 260
    #: Halo strength (0 to 255) and blur, relative to the logo height.
    halo: int = 90
    halo_blur: float = 0.12
    #: Corner luminance (0 to 255) above which the dark wordmark is used.
    bright_above: float = 150.0


@lru_cache(maxsize=8)
def _load(path: str) -> Image.Image:
    with Image.open(path) as im:
        return im.convert("RGBA")


def placement(size: tuple, mark: Mark, aspect: float) -> tuple:
    """(left, top, width, height) of the logo on a picture of ``size``; ``aspect`` is the logo's width / height."""
    w, h = size
    side = (w * h) ** 0.5
    lw = round(side * mark.width_share)
    lh = max(1, round(lw / aspect))
    gap = round(side * mark.margin_share)
    return gap, h - gap - lh, lw, lh


def stamp(picture: Image.Image, mark: Mark) -> Image.Image:
    """``picture`` with the logo in its bottom-left corner; unchanged when it is narrower than ``mark.min_width``."""
    if picture.width < mark.min_width:
        return picture
    light, dark = _load(str(mark.light)), _load(str(mark.dark))
    left, top, lw, lh = placement(picture.size, mark, light.width / light.height)
    base = picture.convert("RGB")
    corner = base.crop((left, top, left + lw, top + lh)).convert("L")
    bright = ImageStat.Stat(corner).mean[0] > mark.bright_above
    logo = (dark if bright else light).resize((lw, lh), Image.LANCZOS)

    # The halo: the logo's own shape, blurred, in the tone opposite its ink.
    pad = max(2, round(lh * 0.5))
    alpha = Image.new("L", (lw + 2 * pad, lh + 2 * pad), 0)
    alpha.paste(logo.getchannel("A"), (pad, pad))
    alpha = alpha.filter(ImageFilter.GaussianBlur(max(1.0, lh * mark.halo_blur)))
    alpha = alpha.point(lambda v: v * mark.halo // 255)
    tone = (255, 255, 255) if bright else (0, 0, 0)
    out = base.copy()
    out.paste(Image.new("RGB", alpha.size, tone), (left - pad, top - pad), alpha)
    out.paste(logo, (left, top), logo)
    if picture.mode != "RGB":
        out = out.convert(picture.mode)
    return out
