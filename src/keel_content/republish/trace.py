"""Trace every sentence of a news draft to the research facts it states, by string rules, with no model in the loop.

A news route whose writer drafts free prose from research notes loses most pieces at the fact-check, and the losses
are single sentences: a reading of the writer's own, a scope wider than the page, a fact moved to the wrong page.
Free prose hides which sentence rests on what. This module makes the writer show it:

* **The tagged draft.** The research file numbers each fact (``- [F3] <fact> [<url>]``). The writer ends every
  sentence of the draft, in the title, the excerpt, the meta description, the takeaways and the body (headings
  included), with the ids of the facts it states: ``Bitcoin fell 8% on December 4 {F2}`` or ``{F2, F5}``. A body
  sentence that only explains a term carries ``{D}`` instead, at most two a piece.
* **The check.** :func:`trace_problems` reports every stretch of text that ends without a tag, every tag holding
  more than one sentence, and every id the research section does not define. :func:`word_budget_problems` caps the
  length by the number of facts used, so a thin file makes a short story instead of a padded one.
* **The final file.** :func:`render_final` strips the tags and the draft-only front matter keys, so the published
  piece reads as plain prose while the draft stays as the record a copy desk and the fact-check read.

* **Dated states.** A fact that holds only on a date (holdings, a queue length, a register, what a party had not
  yet said) is written ``- [F4] as of 2026-12-10: <fact>``. A sentence that cites it must name that date (``as of
  December 10``, ``on Dec. 10``), so it can never read as true today. This is the error an independent audit found
  most often after the fact-check had passed the piece. The title is the one exception (2026-12-15): a date forced
  into a headline read badly ("... on Dec 9 and Dec 15"), so a title may cite a dated fact without its date, in the
  past tense, and the excerpt printed under it must then name that date instead.

A sentence with no fact behind it cannot carry a tag, so it has to go: that is the point.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

TAG_RE = re.compile(r"[ \t]*\{\s*((?:F\d+|D)(?:\s*,\s*(?:F\d+|D))*)\s*\}")
# ``{D}`` marks a sentence that only explains a term (what open interest is) and claims nothing about the event; a
# piece may carry at most this many, and the copy desk and the fact-check read each one.
MAX_DEFINITIONS = 2
FACT_ID_RE = re.compile(r"^\s*-\s*\[(F\d+)\]\s*(.*)$")
# A fact true only on one date: ``as of 2026-12-10: Aave held ...``.
AS_OF_RE = re.compile(r"^\s*as of (\d{4})-(\d{2})-(\d{2})\s*:", re.I)
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")
# Front matter keys only the draft carries: which research file and section its ids point into.
DRAFT_KEYS = ("research", "research_section")

# Words ending in a full stop that do not end a sentence.
_ABBREVIATIONS = {
    "u.s", "u.k", "e.u", "u.n", "inc", "corp", "co", "ltd", "llc", "plc", "no", "nos", "mr", "mrs", "ms", "dr",
    "st", "jr", "sr", "vs", "v", "e.g", "i.e", "etc", "approx", "est", "fig", "jan", "feb", "mar", "apr", "jun",
    "jul", "aug", "sep", "sept", "oct", "nov", "dec", "a.m", "p.m", "ph.d", "s.a", "n.a", "rev", "gov", "sen",
    "rep", "dept",
}
_SENTENCE_END = re.compile(r"([.!?])[\"')\]]*\s+(?=[\"'(\[]?[A-Z0-9$])")
_WORD_BEFORE = re.compile(r"([A-Za-z][A-Za-z.]*)$")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_LETTER = re.compile(r"[A-Za-z0-9]")


@dataclass
class Segment:
    text: str
    ids: list[str]
    where: str


def strip_tags(text: str) -> str:
    return TAG_RE.sub("", text or "")


def sentence_count(text: str) -> int:
    """How many sentences ``text`` holds, ignoring full stops of abbreviations, initials and decimals."""
    plain = _LINK.sub(lambda m: m.group(1), text or "").strip()
    if not _LETTER.search(plain):
        return 0
    count = 1
    for match in _SENTENCE_END.finditer(plain):
        if match.group(1) == ".":
            before = _WORD_BEFORE.search(plain[:match.start()])
            word = before.group(1).lower().rstrip(".") if before else ""
            if word in _ABBREVIATIONS or (len(word) == 1 and word.isalpha()):
                continue
        count += 1
    return count


def segments(text: str, where: str) -> list[Segment]:
    """The tagged stretches of ``text`` and, last, any text left after the final tag (with no ids)."""
    out, pos = [], 0
    for match in TAG_RE.finditer(text or ""):
        out.append(Segment(text[pos:match.start()].strip(), re.findall(r"F\d+|D", match.group(1)), where))
        pos = match.end()
    rest = (text or "")[pos:].strip()
    if _LETTER.search(_LINK.sub(lambda m: m.group(1), rest)):
        out.append(Segment(rest, [], where))
    return out


def body_units(body: str) -> list[tuple[str, str]]:
    """The body's lines that carry prose, each with a label: paragraphs, headings and list items."""
    out = []
    for i, line in enumerate((body or "").splitlines(), start=1):
        if line.strip():
            out.append((line, f"body line {i}"))
    return out


def draft_segments(meta: dict, body: str) -> list[Segment]:
    """Every segment of a draft, front matter fields first."""
    out = []
    for key in ("title", "excerpt", "meta_description"):
        out += segments(str(meta.get(key) or ""), key)
    for i, item in enumerate(meta.get("takeaways") or [], start=1):
        out += segments(str(item), f"takeaway {i}")
    for line, where in body_units(body):
        out += segments(line, where)
    return out


def section_facts(markdown: str, section: str) -> dict[str, str]:
    """{id: fact text} of the research file's ``## <section>``, matched on the heading text (case and spaces
    ignored). An empty dict when the section is not there."""
    want = " ".join((section or "").split()).lower()
    facts: dict[str, str] = {}
    inside = False
    for line in (markdown or "").splitlines():
        if line.startswith("## "):
            inside = " ".join(line[3:].split()).lower() == want
            continue
        if inside:
            match = FACT_ID_RE.match(line)
            if match:
                facts[match.group(1)] = match.group(2)
    return facts


def as_of_dates(facts: dict[str, str]) -> dict[str, tuple[int, int]]:
    """{id: (month, day)} of the facts marked ``as of <date>:``."""
    out = {}
    for fid, text in facts.items():
        match = AS_OF_RE.match(text or "")
        if match:
            out[fid] = (int(match.group(2)), int(match.group(3)))
    return out


def names_date(text: str, month: int, day: int) -> bool:
    """Whether ``text`` names the day: ``December 10``, ``Dec. 10``, ``10 December`` or ``2026-12-10``."""
    name = _MONTHS[month - 1]
    month_re = rf"(?:{name}|{name[:3]}\.?|sept\.?)" if month == 9 else rf"(?:{name}|{name[:3]}\.?)"
    patterns = (rf"\b{month_re}\s+{day}\b(?!\d)", rf"\b{day}(?:st|nd|rd|th)?\s+{month_re}\b",
                rf"\b\d{{4}}-{month:02d}-{day:02d}\b")
    return any(re.search(p, text or "", re.I) for p in patterns)


def trace_problems(meta: dict, body: str, facts: dict[str, str]) -> list[str]:
    """Each untagged stretch, each tag over more than one sentence, and each id not in ``facts``."""
    out = []
    definitions = 0
    dated = as_of_dates(facts)
    title_dated: list[str] = []
    for seg in draft_segments(meta, body):
        snippet = strip_tags(seg.text)[:90]
        if "D" in seg.ids:
            definitions += 1
            if seg.ids != ["D"]:
                out.append(f"{seg.where}: a definition {{D}} stands alone, never beside fact ids: \"{snippet}\"")
            if seg.where in ("title", "excerpt", "meta_description") or seg.where.startswith("takeaway"):
                out.append(f"{seg.where}: a definition {{D}} belongs in the body only: \"{snippet}\"")
        if not seg.ids:
            out.append(f"{seg.where}: text with no fact tag: \"{snippet}\"")
            continue
        if sentence_count(seg.text) > 1:
            out.append(f"{seg.where}: one tag covers {sentence_count(seg.text)} sentences, tag each one: "
                       f"\"{snippet}\"")
        for fid in seg.ids:
            if fid != "D" and fid not in facts:
                out.append(f"{seg.where}: {fid} is not a fact of the research section: \"{snippet}\"")
            elif fid in dated and seg.where == "title":
                title_dated.append(fid)
            elif fid in dated and not names_date(strip_tags(seg.text), *dated[fid]):
                month, day = dated[fid]
                out.append(f"{seg.where}: {fid} holds as of {_MONTHS[month - 1].title()} {day}, name that date "
                           f"in the sentence: \"{snippet}\"")
    excerpt = strip_tags(str(meta.get("excerpt") or ""))
    for fid in title_dated:
        if not names_date(excerpt, *dated[fid]):
            month, day = dated[fid]
            out.append(f"title: {fid} holds as of {_MONTHS[month - 1].title()} {day}; the title may leave the date out, "
                       f"but then the excerpt names it")
    if definitions > MAX_DEFINITIONS:
        out.append(f"{definitions} definition sentences {{D}} (at most {MAX_DEFINITIONS})")
    return out


def used_facts(meta: dict, body: str) -> set[str]:
    return {fid for seg in draft_segments(meta, body) for fid in seg.ids if fid != "D"}


def word_count(body: str) -> int:
    plain = _LINK.sub(lambda m: m.group(1), strip_tags(body))
    return len(re.findall(r"[A-Za-z0-9$%][A-Za-z0-9$%.,'-]*", plain))


def word_budget_problems(meta: dict, body: str, *, per_fact: int = 60, low: int = 250, high: int = 650) -> list[str]:
    """The body is ``low`` to ``high`` words and at most ``per_fact`` words per distinct fact it uses."""
    words = word_count(body)
    facts = len(used_facts(meta, body))
    out = []
    if words < low:
        out.append(f"body is {words} words (at least {low}); a file this thin is not a story yet")
    cap = min(high, per_fact * facts)
    if words > cap:
        out.append(f"body is {words} words for {facts} facts (at most {cap}: {per_fact} a fact, {high} in all); "
                   "cut the sentences that add words, not facts")
    return out


def render_final(draft_text: str) -> str:
    """The published file: the draft with every tag and every draft-only front matter key removed."""
    lines = []
    for line in strip_tags(draft_text).splitlines():
        if any(re.match(rf"^{key}\s*:", line) for key in DRAFT_KEYS):
            continue
        lines.append(line.rstrip())
    return "\n".join(lines).rstrip() + "\n"
