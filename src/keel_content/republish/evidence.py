"""Prove a news piece's facts are on the pages it cites, by string search, with no model in the loop.

A news route that asks one model to read pages, a second to write from its notes and a third to check the result
loses most pieces at the check, and the errors start in the notes: a paraphrase copied down as a quote, a filing
date read off the wrong line. This module moves the mechanical half of the check to the front, where a failure
costs a fact instead of a story:

* **Research evidence.** Every fact in a research file carries ``evidence: "<words copied from the page>"`` beside
  its ``[url]``. :func:`research_problems` looks for each excerpt in the text of that page (or of any page the file
  cites, when the excerpt names another) and reports the facts whose words are on no page. The research stage
  drops or fixes those facts before anyone writes from them.
* **Quotes in a piece.** :func:`quote_problems` finds every span in double quotes of three words or more and looks
  for it in the piece's sources: inside quote marks on a report, anywhere on the speaker's own page. A quote that is
  on no page is a misquote; one a report carries without quote marks is the outlet's paraphrase.
* **Dates in a piece.** :func:`date_problems` reads every "Month D" date in the piece and looks for that day in its
  sources, in any of the usual spellings (``December 9``, ``9 December``, ``Dec. 9``, ``2026-12-09``, ``12/09/2026``)
  or as a Unix timestamp in a data API's answer. A date on no page is a date someone worked out, and those are
  where weekdays and filing dates went wrong.

Matching ignores case, curly against straight quotes, dash and hyphen variants, Markdown emphasis and runs of
white space. An ellipsis in a quote or an excerpt splits it into parts that must each be on the page, in order.

The page texts come from :mod:`keel_content.republish.harvest` (``load_texts``), so every stage reads one stored
copy of each page; :func:`fetch_text` adds a plain HTTP fallback for JSON data APIs and pages page-extract cannot
parse.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Iterable, Mapping

MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
_MONTH_ALT = "|".join(m.capitalize() for m in MONTHS)
_ABBR = {m[:3]: i + 1 for i, m in enumerate(MONTHS)} | {"sept": 9}

QUOTE_MIN_WORDS = 3
_QUOTE_SPAN = re.compile(r"[\"“]([^\"“”\n]{2,600})[\"”]")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_EMPHASIS = re.compile(r"(\*\*|__|\*|`)")
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|…|\[\.\.\.\])\s*")
_TRANSLATE = {
    0x2018: "'", 0x2019: "'", 0x201a: "'", 0x201b: "'", 0x2032: "'",
    0x201c: '"', 0x201d: '"', 0x201e: '"', 0x2033: '"',
    0x2010: "-", 0x2011: "-", 0x2012: "-", 0x2013: "-", 0x2014: "-", 0x2212: "-",
    0x00a0: " ", 0x202f: " ", 0x2009: " ",
}
_SPACE = re.compile(r"\s+")
_SPACE_PUNCT = re.compile(r"\s+([,.;:!?)\]])")

PIECE_DATE = re.compile(r"\b(" + _MONTH_ALT + r")\.? (\d{1,2})(?:st|nd|rd|th)?\b(?:,? (\d{4}))?")
# Day spellings in a source: "December 9", "Dec. 9", "Dec 9", "9 December", "9 Dec".
_SRC_MONTH_DAY = re.compile(r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b")
_SRC_DAY_MONTH = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3,9})\b")
_SRC_ISO = re.compile(r"\b(20\d\d)[-/.](\d{1,2})[-/.](\d{1,2})\b")
_SRC_US = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d\d)\b")
_EPOCH = re.compile(r"(?<!\d)(1[6-9]\d{8}|2[0-1]\d{8})(\d{3})?(?!\d)")


def normalize(text: str) -> str:
    """Lower case, one kind of quote and dash, no Markdown links or emphasis, single spaces."""
    text = unicodedata.normalize("NFKC", text or "").translate(_TRANSLATE)
    text = _LINK.sub(lambda m: m.group(1), text)
    text = _EMPHASIS.sub("", text)
    text = _SPACE.sub(" ", text).strip().lower()
    return _SPACE_PUNCT.sub(r"\1", text)


def _parts(needle: str) -> list[str]:
    return [p for p in (normalize(x).strip(" ,.;:") for x in _ELLIPSIS.split(needle or "")) if p]


def found_in(needle: str, hay: str) -> bool:
    """Whether every part of ``needle`` (split at an ellipsis) appears in ``hay``, in order. Both raw text."""
    hay = normalize(hay)
    pos = 0
    for part in _parts(needle):
        at = hay.find(part, pos)
        if at < 0:
            return False
        pos = at + len(part)
    return bool(_parts(needle))


def find_source(needle: str, sources: Mapping[str, str], prefer: Iterable[str] = ()) -> str:
    """The label of the first source that carries ``needle``, the preferred ones first, or ""."""
    prefer = [p for p in prefer if p in sources]
    for label in [*prefer, *(s for s in sources if s not in prefer)]:
        if found_in(needle, sources[label]):
            return label
    return ""


@dataclass
class Fact:
    line: int
    text: str
    url: str
    evidence: str


_FACT_URL = re.compile(r"\[(https?://[^\]\s]+)\]")
_COMPUTED = re.compile(r"^-\s*\[F\d+\]\s*computed\s+[a-z0-9-]+\.[A-Z]\d+")
_EVIDENCE = re.compile(r"evidence:\s*[\"“](.+?)[\"”]\s*$")


def parse_research(markdown: str) -> list[Fact]:
    """The facts of a research file: each ``- <fact> [<url>]`` bullet and its ``evidence: "..."`` line.

    The evidence sits on the fact's own line after the URL or on the next line, indented. A fact with no evidence
    line comes back with ``evidence=""``.
    """
    facts: list[Fact] = []
    lines = (markdown or "").splitlines()
    in_facts = False
    for i, raw in enumerate(lines):
        line = raw.strip()
        if re.match(r"^-\s*facts:\s*$", line):
            in_facts = True
            continue
        if re.match(r"^-\s*(sources|gaps|kind|topic|event_date|why)\b", line) or line.startswith("#"):
            in_facts = False
            continue
        if not in_facts or not line.startswith("- "):
            continue
        if _COMPUTED.match(line):
            # A number we worked out has no page; keel_content.republish.figures checks it against its data file.
            continue
        urls = _FACT_URL.findall(line)
        evidence = ""
        match = _EVIDENCE.search(line)
        if match:
            evidence = match.group(1)
        elif i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            nxt = nxt[2:].strip() if nxt.startswith("- evidence:") else nxt
            match = _EVIDENCE.search(nxt) if nxt.startswith("evidence:") else None
            if match:
                evidence = match.group(1)
        facts.append(Fact(line=i + 1, text=line[2:], url=urls[-1] if urls else "", evidence=evidence))
    return facts


def research_problems(markdown: str, texts: Mapping[str, str]) -> list[str]:
    """Each fact whose evidence is missing or on no fetched page, as one line naming the fact's line number.

    ``texts`` maps a URL to that page's text. A fact whose page could not be fetched is reported too: its words
    cannot be checked, so it may not be used unless another fetched page carries them.
    """
    out = []
    for fact in parse_research(markdown):
        head = f"line {fact.line}: {fact.text[:80]}"
        if not fact.evidence:
            out.append(f"{head}: no evidence excerpt")
            continue
        if len(fact.evidence.split()) < 3:
            out.append(f"{head}: evidence excerpt is under three words")
            continue
        where = find_source(fact.evidence, texts, prefer=[fact.url])
        if where:
            if fact.url and where != fact.url:
                out.append(f"{head}: evidence is on {where}, not on the cited {fact.url}")
            continue
        if fact.url and fact.url not in texts:
            out.append(f"{head}: page could not be fetched, evidence unchecked ({fact.url})")
        else:
            out.append(f"{head}: evidence \"{fact.evidence[:80]}\" is on no fetched page")
    return out


def quotes_in(text: str, min_words: int = QUOTE_MIN_WORDS) -> list[str]:
    """Every span in double quotes of ``min_words`` words or more (shorter ones are terms, not speech)."""
    text = _LINK.sub(lambda m: m.group(1), text or "")
    return [m.group(1).strip() for m in _QUOTE_SPAN.finditer(text) if len(m.group(1).split()) >= min_words]


_PAGE_QUOTE = re.compile(r'"[^"]{2,2000}"')


def quoted_on_page(quote: str, text: str) -> bool:
    """Whether ``quote`` sits inside quote marks on the page (the page quotes someone, it does not paraphrase)."""
    return any(found_in(quote, span) for span in _PAGE_QUOTE.findall(normalize(text)))


_OUTLET_SAYS = re.compile(r"\[[^\]]+\]\((https?://[^)\s]+)\)\s+(?:wrote|writes|reported|reports|said|says|noted|notes|"
                          r"argued|argues|added|adds|stated|states|described|describes|called|calls)\b")


def quote_problems(piece: str, sources: Mapping[str, str], own_words: Iterable[str] = ()) -> list[str]:
    """Each quote in ``piece`` that no source carries as a quote.

    ``sources`` maps a label (the URL) to that page's text. A quote passes when its words are:

    * inside quote marks on any source page (the page quotes the speaker);
    * anywhere on a page in ``own_words`` (the speaker's own post, filing or release, marked primary);
    * anywhere on a page the same sentence names as the speaker, written ``[Outlet](url) wrote that "..."``: the
      outlet's own words.

    A quote a report carries without quote marks, and not attributed to that report, is the outlet's paraphrase of
    someone else and is refused; so is a quote on no page at all.
    """
    if not sources:
        return []
    own = set(own_words)
    out = []
    piece = piece or ""
    for match in _QUOTE_SPAN.finditer(piece):
        q = _LINK.sub(lambda m: m.group(1), match.group(1)).strip()
        if len(q.split()) < QUOTE_MIN_WORDS:
            continue
        lead = piece[:match.start()]
        cut = max(lead.rfind(". "), lead.rfind("\n"))
        speakers = {m.group(1) for m in _OUTLET_SAYS.finditer(lead[cut + 1:])}
        ok = any(found_in(q, t) and (label in own or label in speakers or quoted_on_page(q, t))
                 for label, t in sources.items())
        if ok:
            continue
        where = find_source(q, sources)
        if where:
            out.append(f"quote is a paraphrase on {where} (no quote marks there, and the sentence does not "
                       f"name that page as the speaker): \"{q[:90]}\"")
        else:
            out.append(f"quote on no source page: \"{q[:90]}\"")
    return out


def _day(year: int, month: int, day: int) -> tuple[int, int] | None:
    try:
        date(year, month, day)
    except ValueError:
        return None
    return month, day


def _month(name: str) -> int | None:
    """A month number from its full name or a three or four letter abbreviation, else None."""
    if name in MONTHS:
        return MONTHS.index(name) + 1
    return _ABBR.get(name) if len(name) in (3, 4) else None


def days_in(text: str, year: int) -> set[tuple[int, int]]:
    """Every (month, day) a page states, in any common spelling or as a Unix timestamp in the 2020s."""
    low = normalize(text)
    out: set[tuple[int, int]] = set()
    for name, num in _SRC_MONTH_DAY.findall(low):
        if (month := _month(name)) and (d := _day(year, month, int(num))):
            out.add(d)
    for num, name in _SRC_DAY_MONTH.findall(low):
        if (month := _month(name)) and (d := _day(year, month, int(num))):
            out.add(d)
    for y, m, d in _SRC_ISO.findall(low):
        if (got := _day(int(y), int(m), int(d))):
            out.add(got)
    for m, d, y in _SRC_US.findall(low):
        if (got := _day(int(y), int(m), int(d))):
            out.add(got)
    for secs, _ms in _EPOCH.findall(text or ""):
        when = datetime.fromtimestamp(int(secs), tz=timezone.utc)
        out.add((when.month, when.day))
    return out


def date_problems(piece: str, sources: Mapping[str, str], year: int) -> list[str]:
    """Each "Month D" date in ``piece`` that no source states, in any spelling. ``year`` is the piece's year."""
    if not sources:
        return []
    stated: set[tuple[int, int]] = set()
    for text in sources.values():
        stated |= days_in(text, year)
    out, seen = [], set()
    for name, num, _y in PIECE_DATE.findall(piece or ""):
        key = (MONTHS.index(name.lower()) + 1, int(num))
        if key in seen:
            continue
        seen.add(key)
        if key not in stated:
            out.append(f"date on no source page: {name} {num}")
    return out


def fetch_text(url: str, *, timeout: int = 20) -> str:
    """The text of a page for evidence search when page-extract fails: JSON pretty-printed, HTML stripped of tags."""
    import requests

    resp = requests.get(url, timeout=timeout, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    })
    resp.raise_for_status()
    kind = resp.headers.get("content-type", "")
    if "json" in kind:
        return json.dumps(resp.json(), ensure_ascii=False, indent=1)
    body = resp.text
    if "html" in kind or body.lstrip().startswith("<"):
        body = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", body)
        body = re.sub(r"(?s)<[^>]+>", " ", body)
        import html

        body = html.unescape(body)
    return body
