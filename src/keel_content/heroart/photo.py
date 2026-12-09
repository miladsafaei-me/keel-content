"""Photo heroes: a photoreal lead picture from an image model, with the story's own figure laid over it.

The vector directions in this package draw a picture from what the content compares. A news site also wants
photographs, and the only honest source of a photograph for a story that happened an hour ago is a model.
This module is that tier. It is Django-free like the rest of the package; a host passes a story in and gets
image bytes back.

Two looks, both proven on the KriptoTech board (2026-12-09), and a host may use either or both:

* ``cinematic``: one cinematic photograph of a single visual metaphor for the story, full frame, no words.
* ``plate``: a wide atmospheric photograph with calm dark space on the left, under a fade in the host's ground
  colour, with the story's topic, headline figure and one-line caption drawn on it in the host's own fonts.

Four steps per story, every model call through ``core.gemini_client``:

1. ``write_brief``: a cheap text model reads the story and returns the figure, the caption and two scene
   descriptions as JSON. The figure is kept only if it appears verbatim in the story: nothing is invented.
2. ``shoot``: the image model draws the scene for the chosen look (cached by prompt on disk).
3. ``inspect``: the text model looks at the picture and rejects any words, logos or a wrong coin symbol;
   a rejected picture is shot again, twice at most, then the story keeps the picture it had.
4. ``compose``: the photograph is cropped to the lead size and, for ``plate``, the overlay is drawn with
   Pillow. No browser is needed, so a plain Python image runs it.

    hero = photo.make_hero(story, look="plate", theme=THEME, style=STYLE, text=lite, image=nb2,
                           cache_dir=MEDIA / "content/hero/_src")
    hero.image.save(path, "WEBP", quality=82)
"""
from __future__ import annotations

import dataclasses
import difflib
import json
import logging
import re
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ..core.gemini_client import GeminiError

logger = logging.getLogger(__name__)

PROMPT_VERSION = "photo-hero-v4"

#: Said before every scene, whatever the host's style: the words a lead picture must never carry.
RULES = ("Photorealistic photograph, 16:9 landscape. Absolutely no text, letters, numbers, signage, logos, "
         "brand marks or watermarks anywhere in the frame. No real company branding, no recognisable real person. ")

LOOKS = ("cinematic", "plate")


@dataclasses.dataclass(frozen=True)
class Story:
    slug: str
    title: str
    topic: str
    excerpt: str = ""
    takeaways: tuple = ()
    body: str = ""

    def text(self) -> str:
        return "\n".join([self.title, self.excerpt, *self.takeaways, self.body])


@dataclasses.dataclass(frozen=True)
class Style:
    """A host's photographic language: one look prompt per look, plus the symbols it may show."""

    cinematic: str
    plate: str
    #: Extra guidance for the brief writer, e.g. which coin symbols are allowed.
    brief_notes: str = ""
    #: The host's visual vocabulary: topic name to the subjects a reader recognises at a glance as that topic
    #: (for a crypto site: a bitcoin coin, a mining rig, a hardware wallet...). With anchors set, every scene is
    #: built around one of them and the check rejects a picture whose subject a reader would not recognise.
    anchors: dict = dataclasses.field(default_factory=dict)
    #: What a reader must recognise the picture as being about, for the check (for example "cryptocurrency").
    field: str = ""
    #: Marks the check must accept although they read as symbols, for example "the bitcoin B symbol on a bitcoin
    #: coin". Without this the check model tends to call any coin symbol a logo and reject the picture.
    allowed_marks: str = ""


@dataclasses.dataclass(frozen=True)
class Theme:
    """How the ``plate`` overlay looks: the host's fonts (variable TTF or WOFF2) and colours."""

    display_font: Path
    text_font: Path
    ground: str
    ink: str
    caption: str
    eyebrow: str
    accent: str
    down: str
    up: str
    size: tuple = (2400, 1350)
    #: The slant of the eyebrow tick: run per unit of height (the logo's own angle).
    slope: float = 0.37
    #: Where the text block starts on a 1200 px frame. 72 reads best at 16:9; a host whose pages crop the lead
    #: picture to square or near-square boxes passes ``SQUARE_SAFE`` so the words survive every centred crop.
    text_left: float = 72


#: The left edge of a centred 1:1 crop of a 16:9 frame (1200 px wide), plus a margin.
SQUARE_SAFE = (1200 - 675) / 2 + 34


@dataclasses.dataclass
class Brief:
    anchor: str = ""
    figure: str = ""
    unit: str = ""
    move: str = ""
    delta: str = ""
    caption: str = ""
    metaphor: str = ""
    wide: str = ""


@dataclasses.dataclass
class Hero:
    image: Image.Image
    look: str
    brief: Brief
    attempts: int


class DirStore:
    """The response cache ``GeminiClient.generate`` takes: one JSON file per key in a folder."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def get(self, key):
        path = self.folder / f"{key}.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def set(self, key, record):
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / f"{key}.json").write_text(json.dumps(record, sort_keys=True))


BRIEF_SYSTEM = """You brief the photographer of a news magazine. You read one story and answer with JSON only:
{"anchor": str, "figure": str, "unit": str, "move": "up"|"down"|"", "delta": str, "caption": str, "metaphor": str,
 "wide": str}

figure: the story's single headline number, copied exactly as the story writes it (for example "$41,666",
  "$399.1M", "666K", "Dec 31", "32%"). At most 9 characters. Empty when the story has no one clear number.
unit: a short unit that belongs after the figure, at most 5 characters (for example "ETH"), else empty.
move: "down" or "up" only when the story is about the price of an asset moving that way, else empty.
delta: the percentage of that price move as the story writes it (for example "32.17%"), else empty.
caption: one plain sentence, at most 80 characters, that says what the figure is. Only facts in the story.
  When there is no figure, the caption says what happened.
metaphor: one sentence describing a single photographable scene, built around the anchor when one is asked
  for, that is a strong visual metaphor for the
  story, cinematic and specific (objects, place, light). No words, signs, screens with text, logos or brand
  names. No real or recognisable people; people may appear only as anonymous silhouettes or from behind.
wide: one sentence describing a calm, atmospheric scene about the story's own subject, with that subject in the
  right third of the frame and dark, quiet negative space in the left third. Same restrictions as metaphor.
Both scenes must read at a glance as being about this story's subject, not as a generic mood picture. A
  reader who sees only the picture must be able to name the subject. Build each scene around a recognisable
  thing of the story's own world and show what happened to it (falling, locked, cracked, stamped, flooded with
  light). Vary the setting, the scale (macro close-up, desk, room, street, aerial), the time of day and the light
  from story to story. Never an unrelated object standing in for the subject (a bell, a broom, a ledger, a
  valve), never an empty room, landscape or lone figure gazing at a view.
"""

ANCHOR_RULES = """
anchor: the one subject from the list below that this picture is built around; copy it as written. Both scenes
  must show it as the clear main subject, large and in focus, so a reader knows at a glance what the story is
  about. A metaphor is welcome only as what happens to the anchor (a gavel coming down on the coin, a chain
  snapping around the hardware wallet), never instead of it. Prefer an anchor the recent pictures did not use.
Anchors for this story's topic:
"""

CHECK_SYSTEM = """You check a lead photograph for a news site before it is published. Answer with JSON only:
{"ok": bool, "problem": str}
ok is false when the picture shows any readable text, letters, digits, signage, a logo or a brand mark, a
recognisable real person, a cryptocurrency symbol other than the one the scene asks for, or when it plainly
does not show the scene. Small illegible texture is fine. problem names what is wrong in a few words.
"""


def write_brief(story: Story, client, *, notes: str = "", avoid=(), anchors=(), store=None) -> Brief:
    user = (f"Topic: {story.topic}\nTitle: {story.title}\nExcerpt: {story.excerpt}\nKey points:\n"
            + "\n".join(f"- {t}" for t in story.takeaways)
            + (f"\nStory:\n{story.body[:6000]}" if story.body else ""))
    if avoid:
        # The scenes of the host's latest pictures: the new ones must not repeat their setting or main object.
        user += ("\nRecent lead pictures on this site (use a different setting and composition; reuse an anchor only in a "
                 "clearly different setting):\n"
                 + "\n".join(f"- {a}" for a in avoid))
    system = BRIEF_SYSTEM + (f"\n{notes}\n" if notes else "")
    if anchors:
        system += ANCHOR_RULES + "\n".join(f"- {a}" for a in anchors) + "\n"
    result = client.generate(system, user, json_output=True, temperature=0.6, max_output_tokens=4000,
                             store=store, prompt_version=PROMPT_VERSION, label=f"brief:{story.slug}")
    data = result.data if isinstance(result.data, dict) else {}
    brief = Brief(**{f.name: str(data.get(f.name) or "").strip() for f in dataclasses.fields(Brief)})
    source = story.text()
    # The figure is drawn on the picture as a fact, so it must be the story's own, character for character.
    if brief.figure and (not _in_source(brief.figure, source) or len(brief.figure) > 9):
        brief.figure = ""
    # "$1.34" read from "$1.34 billion" would print a wrong number: carry the scale word over as K, M, B or T.
    if brief.figure and brief.figure[-1].isdigit():
        scale = re.search(re.escape(brief.figure) + r"\s+(thousand|million|billion|trillion)\b", source)
        if scale:
            brief.figure += {"thousand": "K", "million": "M", "billion": "B", "trillion": "T"}[scale.group(1)]
    if brief.delta and brief.delta not in source:
        brief.delta = ""
    if brief.unit and (len(brief.unit) > 5 or brief.unit not in source or brief.figure.startswith(("$", "€", "£"))
                       or brief.unit.upper() in ("USD", "USDT", "DOLLARS")):
        brief.unit = ""
    if brief.move not in ("up", "down"):
        brief.move = ""
    brief.caption = brief.caption[:96]
    return brief


def _in_source(figure: str, source: str) -> bool:
    """True when the story writes this figure, allowing "$399.1M" for "$399.1 million" and the like."""
    if figure in source:
        return True
    m = re.fullmatch(r"([$€£]?[\d.,]+)\s*([KMBT])", figure)
    if not m:
        return False
    word = {"K": "thousand", "M": "million", "B": "billion", "T": "trillion"}[m.group(2)]
    return f"{m.group(1)} {word}" in source


def _repeats(brief: Brief, avoid, threshold: float = 0.5) -> bool:
    """True when either scene of the brief reads like one of the recent scenes."""
    for scene in (brief.metaphor, brief.wide):
        for old in avoid:
            if scene and old and difflib.SequenceMatcher(None, scene.lower(), old.lower()).ratio() >= threshold:
                return True
    return False


def choose_look(brief: Brief, allowed=LOOKS) -> str:
    """The plate needs a figure to carry; without one the story gets the cinematic photograph."""
    if "plate" in allowed and brief.figure:
        return "plate"
    return "cinematic" if "cinematic" in allowed else allowed[0]


def shoot(brief: Brief, look: str, style: Style, client, *, cache_dir=None, attempt: int = 0) -> bytes:
    scene = brief.wide if look == "plate" else brief.metaphor
    prompt = RULES + (style.plate if look == "plate" else style.cinematic) + " Scene: " + scene
    if attempt:
        prompt += f" (take {attempt + 1})"
    return client.generate_image(prompt, aspect_ratio="16:9", image_size="2K", cache_dir=cache_dir,
                                 label=f"shoot:{look}")


def inspect(picture: bytes, scene: str, client, *, field: str = "", allowed_marks: str = "",
            store=None) -> tuple[bool, str]:
    small = Image.open(BytesIO(picture)).convert("RGB")
    small.thumbnail((1024, 1024))
    buf = BytesIO()
    small.save(buf, "JPEG", quality=85)
    system = CHECK_SYSTEM
    if field:
        system += (f"ok is also false when a reader glancing at the picture would not see that it is about {field}: "
                   "the scene's main subject must be plainly visible and recognisable.\n")
    if allowed_marks:
        system += (f"These marks are allowed, are not logos or text, and are never a reason to reject: {allowed_marks}.\n")
    result = client.generate(system, f"The scene asked for: {scene}", json_output=True, temperature=0.0,
                             max_output_tokens=2000, store=store, prompt_version=PROMPT_VERSION,
                             images=[buf.getvalue()], label="inspect")
    data = result.data if isinstance(result.data, dict) else {}
    return bool(data.get("ok")), str(data.get("problem") or "")


def cover(picture: bytes, size: tuple) -> Image.Image:
    im = Image.open(BytesIO(picture)).convert("RGB")
    w, h = size
    scale = max(w / im.width, h / im.height)
    im = im.resize((round(im.width * scale), round(im.height * scale)), Image.LANCZOS)
    left, top = (im.width - w) // 2, (im.height - h) // 2
    return im.crop((left, top, left + w, top + h))


def _font(path: Path, size: float, weight: int) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(str(path), round(size))
    try:
        font.set_variation_by_axes([weight])
    except (OSError, AttributeError):
        pass
    return font


def _rgb(hex_colour: str) -> tuple:
    h = hex_colour.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _wrap(draw, text: str, font, room: float, lines: int) -> list:
    out, cur = [], ""
    for word in text.split():
        cand = f"{cur} {word}".strip()
        if draw.textlength(cand, font=font) <= room or not cur:
            cur = cand
        else:
            out.append(cur)
            cur = word
    if cur:
        out.append(cur)
    if len(out) > lines:
        out = out[:lines]
        out[-1] = out[-1].rstrip(",.;:") + "…"
    return out


def plate(photo: Image.Image, brief: Brief, topic: str, theme: Theme) -> Image.Image:
    """The data plate over a photograph: a fade in the ground colour, then eyebrow, figure and caption.

    Geometry is set on a 1200 px frame and scaled, so any lead size keeps the board's proportions.
    """
    w, h = theme.size
    k = w / 1200
    ground = _rgb(theme.ground)
    # The fade: dark behind the text block, then a long ramp to clear at the right edge.
    x0 = theme.text_left
    row = Image.new("L", (w, 1))
    for col in range(w):
        px = col / k
        if px <= x0 + 320:
            a = 0.9
        elif px <= x0 + 600:
            a = 0.9 - 0.45 * (px - x0 - 320) / 280
        else:
            a = max(0.0, 0.45 * (1 - (px - x0 - 600) / max(1.0, 1200 - x0 - 600)))
        row.putpixel((col, 0), round(255 * a))
    alpha = row.resize((w, h))
    shade = Image.new("RGB", (w, h), ground)
    out = Image.composite(shade, photo, alpha)
    d = ImageDraw.Draw(out)

    x = theme.text_left * k
    # Eyebrow: the slanted tick and the topic.
    th, tw = 22 * k, 9 * k
    base = 140 * k
    run = th * theme.slope
    d.polygon([(x + run, base - th + 4 * k), (x + run + tw, base - th + 4 * k), (x + tw, base + 4 * k),
               (x, base + 4 * k)], fill=theme.accent)
    eyebrow = _font(theme.text_font, 20 * k, 700)
    tx = x + 28 * k
    for ch in topic.upper():
        d.text((tx, base), ch, font=eyebrow, fill=theme.eyebrow, anchor="ls")
        tx += d.textlength(ch, font=eyebrow) + 3 * k

    y = 260 * k
    if brief.figure:
        size = 104
        while size > 64 and d.textlength(brief.figure, font=_font(theme.display_font, size * k, 800)) > 540 * k:
            size -= 4
        big = _font(theme.display_font, size * k, 800)
        d.text((x - 6 * k, y), brief.figure, font=big, fill=theme.ink, anchor="ls")
        if brief.unit:
            ux = x - 2 * k + d.textlength(brief.figure, font=big)
            d.text((ux, y), brief.unit, font=_font(theme.display_font, size * 0.35 * k, 700), fill=theme.caption,
                   anchor="ls")
        cy = y + 60 * k
    else:
        cy = 200 * k
    body = _font(theme.text_font, (26 if brief.figure else 40) * k, 500 if brief.figure else 700)
    step = (38 if brief.figure else 54) * k
    for i, line in enumerate(_wrap(d, brief.caption, body, 470 * k, 3)):
        d.text((x, cy + i * step), line, font=body, fill=theme.caption if brief.figure else theme.ink, anchor="ls")

    bar_y = 560 * k
    d.rectangle([x, bar_y, x + 120 * k, bar_y + 8 * k], fill=theme.accent)
    if brief.move and brief.delta:
        colour = theme.down if brief.move == "down" else theme.up
        # The arrow is drawn, not typed: display fonts rarely carry the triangle glyphs.
        ax, ay, s = x + 140 * k, bar_y + 4 * k, 9 * k
        tri = ([(ax - s, ay - s * 0.8), (ax + s, ay - s * 0.8), (ax, ay + s * 0.8)] if brief.move == "down"
               else [(ax - s, ay + s * 0.8), (ax + s, ay + s * 0.8), (ax, ay - s * 0.8)])
        d.polygon(tri, fill=colour)
        d.text((ax + s + 10 * k, bar_y + 14 * k), brief.delta, font=_font(theme.display_font, 26 * k, 800),
               fill=colour, anchor="ls")
    return out


def make_hero(story: Story, *, style: Style, theme: Theme, text, image, look: str | None = None,
              allowed=LOOKS, cache_dir=None, store=None, tries: int = 3, avoid=(), chooser=None) -> Hero | None:
    """The whole chain for one story. None when no acceptable picture came back; the caller keeps its own.

    ``avoid`` lists the scenes of the host's latest pictures, so a run of stories does not repeat one setting.
    ``chooser(brief) -> look`` lets the host balance the looks (for example a plate at most every other story);
    without it a story with a figure always gets the plate.
    """
    try:
        anchors = style.anchors.get(story.topic) or style.anchors.get("*") or ()
        brief = write_brief(story, text, notes=style.brief_notes, avoid=tuple(avoid), anchors=anchors, store=store)
    except GeminiError as exc:
        logger.warning("photo hero %s: no brief (%s)", story.slug, exc)
        return None
    if avoid and _repeats(brief, avoid):
        # The cheap model sometimes hands back a recent scene anyway: ask once more, naming what to leave out.
        try:
            again = write_brief(story, text, notes=style.brief_notes + "\nDo not reuse any of the recent scenes, "
                                "not even reworded.", avoid=tuple(avoid), anchors=anchors, store=None)
            if not _repeats(again, avoid):
                brief = again
        except GeminiError:
            pass
    look = look or (chooser(brief) if chooser else choose_look(brief, allowed))
    scene = brief.wide if look == "plate" else brief.metaphor
    if not scene:
        return None
    for attempt in range(tries):
        try:
            picture = shoot(brief, look, style, image, cache_dir=cache_dir, attempt=attempt)
            ok, problem = inspect(picture, scene, text, field=style.field, allowed_marks=style.allowed_marks,
                                  store=store)
        except GeminiError as exc:
            logger.warning("photo hero %s: %s", story.slug, exc)
            if exc.kind in ("no_key", "auth", "quota"):
                return None
            continue
        if not ok:
            logger.info("photo hero %s take %s rejected: %s", story.slug, attempt + 1, problem)
            continue
        frame = cover(picture, theme.size)
        if look == "plate":
            frame = plate(frame, brief, story.topic, theme)
        return Hero(image=frame, look=look, brief=brief, attempts=attempt + 1)
    return None
