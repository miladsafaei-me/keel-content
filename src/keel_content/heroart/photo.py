"""Photo heroes: a photoreal lead picture from an image model, with the story's own figure laid over it.

The vector directions in this package draw a picture from what the content compares. A news site also wants
photographs, and the only honest source of a photograph for a story that happened an hour ago is a model.
This module is that tier. It is Django-free like the rest of the package; a host passes a story in and gets
image bytes back.

Two looks, both proven on the KriptoTech board (2026-12-09), and a host may use either or both:

* ``cinematic``: one cinematic photograph of a single visual metaphor for the story, full frame, no words.
* ``plate``: a wide atmospheric photograph with calm dark space on the left, under a fade in the host's ground
  colour, with the story's topic, headline figure and one-line caption drawn on it in the host's own fonts.

Five steps per story, cheapest first, every model call through ``core.gemini_client``:

1. ``write_brief``: a text model reads the story and returns the anchor, the figure, the caption and two scene
   descriptions as JSON. The figure is kept only if it appears verbatim in the story: nothing is invented.
2. ``lint_scene``: free rules on the scene text. A scene that names a thing carrying writing (a screen, a
   document, a sign) or does not name its anchor is rewritten once, before any picture is paid for.
3. ``shoot``: the image model draws the scene for the chosen look (cached by prompt on disk). The prompt says the
   subject first, then the host's style, then the rules, because image models weigh the start most.
4. ``inspect``: the text model looks at the picture and reports facts as booleans (text, logo, real person, wrong
   symbol, broken render, subject visible); ``verdict`` decides in code. A rejected picture is shot once more
   with a fix for what was wrong (``TAKES`` = 2), then the story keeps the picture it had.
5. ``compose``: the photograph is cropped to the lead size and, for ``plate``, the overlay is drawn with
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

PROMPT_VERSION = "photo-hero-v5"

#: Said after every scene and style: the things a lead picture must never carry. It closes the prompt, because an
#: image model weighs the start of a prompt most and the start belongs to the subject.
RULES = ("Every surface is blank: no text, letters, numbers, signage, logos, brand marks or watermarks anywhere. "
         "No recognisable real person; people only as small anonymous figures or from behind.")

#: How many pictures one story may cost. The second take carries a fix for what the first got wrong; a third rarely
#: succeeds where two failed (measured on KriptoTech, 2026-12-10), so the host keeps its old picture instead.
TAKES = 2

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
metaphor: one sentence for a single photographable scene that is a strong visual metaphor for the story. It
  starts with the main subject (the anchor when one is asked for), then what happens to it, then the place and
  the light. Specific and concrete: real objects, one action, one place.
wide: one sentence for a calm scene about the story's own subject, written the same way (subject first, then
  what happens to it, then the place). The subject stands in the right third of the frame; the left two thirds
  stay plain and quiet (sky, wall, water, mist), because words are laid over them.
Both scenes: a reader who sees only the picture must be able to name the subject. Show what happened to it
  (falling, locked, cracked, stamped, flooded with light). Vary the setting, the scale (macro, desk, room, street,
  aerial) and the light from story to story. Never an unrelated object standing in for the subject (a bell, a
  broom, a ledger, a valve), never an empty room or a lone figure gazing at a view.
  Never anything that carries writing: no screens, monitors, phones showing anything, papers, documents, books,
  newspapers, calendars, signs, labels, banners, posters, maps or price tickers. No brand names.
"""

ANCHOR_RULES = """
anchor: the one subject from the list below that this picture is built around; copy it exactly as written. Both
  scenes start with it and show it as the clear main subject, large and in focus, so a reader knows at a glance
  what the story is about. A metaphor is welcome only as what happens to the anchor (a gavel coming down on the
  coin, a chain snapping around the hardware wallet), never instead of it. Prefer an anchor the recent pictures
  did not use.
Anchors for this story's topic:
"""

CHECK_SYSTEM = """You inspect a generated photograph before a news site publishes it. Report what you see, as
JSON only:
{"text": bool, "logo": bool, "real_person": bool, "wrong_symbol": bool, "deformed": bool, "subject_visible": bool,
 "subject_left": number}
text: readable letters, words or digits anywhere (illegible texture and blur do not count).
logo: a company, exchange or brand logo or mark.
real_person: a face a reader could recognise as a real, specific person.
wrong_symbol: a currency or crypto symbol that is not in the allowed list below.
deformed: a plainly broken render: melted or merged objects, extra fingers or limbs, warped faces.
subject_visible: the named subject is in the picture, large and plainly recognisable.
subject_left: where the main subject's leftmost edge is (the object and anything it rests on that stands out
  from the background), as a fraction of the image width from 0 (left edge) to 1 (right edge).
"""

#: Words in a scene that make the image model draw writing; a scene carrying one is rewritten before any shot.
WRITING = re.compile(r"\b(screens?|monitors?|displays?|phones? showing|tablets?|laptops?|paperwork|documents?|"
                     r"books?|newspapers?|calendars?|(?<!dollar )signs?|signage|labels?|banners?|posters?|maps?|"
                     r"tickers?|headlines?|letters?|words?|logos?|charts? with|receipts?|contracts?|"
                     r"certificates?|plaques?|sheets? of paper)\b", re.I)

#: Words too general to prove a scene shows its anchor.
_PLAIN = {"with", "the", "and", "glowing", "polished", "small", "large", "plain", "solid", "gold", "golden",
          "silver", "translucent", "neat", "row", "stack", "pile", "cluster", "beside", "under", "over", "its"}


def lint_scene(scene: str, anchor: str = "") -> str:
    """Free, before any picture is paid for: what is wrong with a scene, or "" when it may be shot."""
    if not scene:
        return "no scene"
    for hit in WRITING.finditer(scene):
        # "a coin with no letters" asks for the right thing; only a thing that is there counts.
        if not re.search(r"\b(no|without|free of)\s+(\w+\s+){0,2}$", scene[:hit.start()], re.I):
            return f"carries writing ({hit.group(0)})"
    if anchor:
        nouns = {w.rstrip("s") for w in re.findall(r"[a-z]{4,}", anchor.lower()) if w not in _PLAIN}
        words = {w.rstrip("s") for w in re.findall(r"[a-z]{4,}", scene.lower())}
        if nouns and not nouns & words:
            return f"does not show the anchor ({anchor})"
    return ""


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
    """True when either scene of the brief reads like one of the recent scenes.

    Scenes start with their anchor, so the anchor's own words are taken out first: two pictures of the same coin
    in different places are not a repeat."""
    def bare(text: str) -> str:
        text = text.lower()
        return text.replace(brief.anchor.lower(), "") if brief.anchor else text

    for scene in (brief.metaphor, brief.wide):
        for old in avoid:
            if scene and old and difflib.SequenceMatcher(None, bare(scene), bare(old)).ratio() >= threshold:
                return True
    return False


def choose_look(brief: Brief, allowed=LOOKS) -> str:
    """The plate needs a figure to carry; without one the story gets the cinematic photograph."""
    if "plate" in allowed and brief.figure:
        return "plate"
    return "cinematic" if "cinematic" in allowed else allowed[0]


#: What the second take adds, by what the first got wrong.
FIXES = {
    "text": "Every object is smooth and unmarked; coins carry only their one allowed symbol and no lettering.",
    "logo": "No brand marks on any object.",
    "real_person": "No people at all.",
    "wrong_symbol": "Coins carry only the allowed symbol, every other coin is blank.",
    "deformed": "Simple, clean shapes, every object whole and physically correct.",
    "subject_visible": "The main subject is large, sharp and in the foreground, filling about a third of the frame.",
    "subject_left": "The whole subject stands inside the right third; the left two thirds are plain, empty background.",
}


def shoot_prompt(brief: Brief, look: str, style: Style, fix: str = "") -> str:
    scene = brief.wide if look == "plate" else brief.metaphor
    look_style = style.plate if look == "plate" else style.cinematic
    return (scene.rstrip(". ") + ". " + (fix + " " if fix else "") + look_style.strip() + " "
            + "Photograph, 16:9 landscape. " + RULES)


def shoot(brief: Brief, look: str, style: Style, client, *, cache_dir=None, fix: str = "") -> bytes:
    return client.generate_image(shoot_prompt(brief, look, style, fix), aspect_ratio="16:9", image_size="2K",
                                 cache_dir=cache_dir, label=f"shoot:{look}")


def inspect(picture: bytes, subject: str, client, *, allowed_marks: str = "", store=None) -> dict:
    """What the check model sees in the picture, as booleans; ``verdict`` turns them into a decision."""
    small = Image.open(BytesIO(picture)).convert("RGB")
    small.thumbnail((1024, 1024))
    buf = BytesIO()
    small.save(buf, "JPEG", quality=85)
    allowed = allowed_marks or "none"
    system = CHECK_SYSTEM + f"Allowed symbols, never counted as text, logo or wrong_symbol: {allowed}.\n"
    result = client.generate(system, f"The named subject: {subject}", json_output=True, temperature=0.0,
                             max_output_tokens=2000, store=store, prompt_version=PROMPT_VERSION,
                             images=[buf.getvalue()], label="inspect")
    data = result.data if isinstance(result.data, dict) else {}
    facts = {k: bool(data.get(k)) for k in ("text", "logo", "real_person", "wrong_symbol", "deformed",
                                            "subject_visible")}
    try:
        facts["subject_left"] = min(1.0, max(0.0, float(data.get("subject_left"))))
    except (TypeError, ValueError):
        facts["subject_left"] = 1.0
    return facts


#: How far a plate's photograph may be slid right to clear the words, as a share of the width. Further than this
#: the subject loses too much on the right edge, so the picture is shot again instead.
MAX_SLIDE = 0.2


def text_edge(theme: Theme) -> float:
    """Where the plate's words end, as a share of the width, plus a small margin."""
    return (theme.text_left + 470 + 30) / 1200


def verdict(facts: dict, look: str = "cinematic", theme: Theme | None = None) -> list:
    """The defects that block publication; empty means the picture may run. On a plate the words cover the left
    side, so a subject reaching further into it than a slide can fix is a defect there and nowhere else."""
    bad = [k for k in ("text", "logo", "real_person", "wrong_symbol", "deformed") if facts.get(k)]
    if not facts.get("subject_visible"):
        bad.append("subject_visible")
    if look == "plate" and theme is not None and text_edge(theme) - facts.get("subject_left", 1.0) > MAX_SLIDE:
        bad.append("subject_left")
    return bad


def slide(frame: Image.Image, share: float, ground: str) -> Image.Image:
    """The photograph moved right by ``share`` of its width; the strip it leaves is the plate's ground colour,
    which the fade covers anyway."""
    if share <= 0:
        return frame
    dx = round(frame.width * share)
    out = Image.new("RGB", frame.size, _rgb(ground))
    moved = frame.crop((0, 0, frame.width - dx, frame.height))
    # A soft left edge, so no seam shows through the fade.
    feather = max(1, frame.width // 12)
    row = Image.new("L", (moved.width, 1), 255)
    for col in range(min(feather, moved.width)):
        row.putpixel((col, 0), round(255 * col / feather))
    out.paste(moved, (dx, 0), row.resize(moved.size))
    return out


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
              allowed=LOOKS, cache_dir=None, store=None, tries: int = TAKES, avoid=(), chooser=None) -> Hero | None:
    """The whole chain for one story. None when no acceptable picture came back; the caller keeps its own.

    Order, cheapest first: the brief and its free scene lint (text calls, under a cent), then at most ``tries``
    pictures, each inspected. ``avoid`` lists the scenes of the host's latest pictures, so a run of stories does
    not repeat one setting. ``chooser(brief) -> look`` lets the host balance the looks; without it a story with a
    figure always gets the plate.
    """
    anchors = style.anchors.get(story.topic) or style.anchors.get("*") or ()
    notes = style.brief_notes
    brief = None
    for turn in range(2):
        try:
            cand = write_brief(story, text, notes=notes, avoid=tuple(avoid), anchors=anchors,
                               store=store if turn == 0 else None)
        except GeminiError as exc:
            logger.warning("photo hero %s: no brief (%s)", story.slug, exc)
            return None
        anchor = cand.anchor if cand.anchor in anchors else ""
        if anchors and not anchor:
            cand.anchor = anchors[0]
        problems = [p for p in (lint_scene(cand.metaphor, anchor), lint_scene(cand.wide, anchor)) if p]
        if avoid and _repeats(cand, avoid):
            problems.append("repeats a recent scene")
        brief = cand
        if not problems:
            break
        logger.info("photo hero %s: brief rewritten (%s)", story.slug, "; ".join(problems))
        notes = (style.brief_notes + "\nYour last scenes were refused: " + "; ".join(problems)
                 + ". Write new ones that avoid this.")
    look = look or (chooser(brief) if chooser else choose_look(brief, allowed))
    if look not in allowed:
        look = choose_look(brief, allowed)
    scene = brief.wide if look == "plate" else brief.metaphor
    if not scene:
        return None
    subject = brief.anchor or scene
    fix = ""
    for attempt in range(tries):
        try:
            picture = shoot(brief, look, style, image, cache_dir=cache_dir, fix=fix)
            facts = inspect(picture, subject, text, allowed_marks=style.allowed_marks, store=store)
        except GeminiError as exc:
            logger.warning("photo hero %s: %s", story.slug, exc)
            if exc.kind in ("no_key", "auth", "quota"):
                return None
            continue
        bad = verdict(facts, look, theme)
        if bad:
            logger.info("photo hero %s take %s rejected: %s", story.slug, attempt + 1, ", ".join(bad))
            fix = " ".join(FIXES[b] for b in bad)
            continue
        frame = cover(picture, theme.size)
        if look == "plate":
            frame = slide(frame, max(0.0, text_edge(theme) - facts["subject_left"]), theme.ground)
            frame = plate(frame, brief, story.topic, theme)
        return Hero(image=frame, look=look, brief=brief, attempts=attempt + 1)
    return None
