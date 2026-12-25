"""Figures a newsroom works out itself: computed facts, and the table and chart that show them.

A story written only from other pages' sentences repeats those pages. This module lets a news route add numbers of
its own without letting a model do arithmetic. The research stage writes a small YAML file per story,
``batches/<batch>/data/<slug>.yaml``, and code does the rest:

* **Inputs** are numbers or words copied from a page, each with the page's ``evidence`` excerpt, which must be on that
  page and must carry the number; prices read by code from hourly market bars (``bar``); or an openly stated
  assumption (``assume``, an example account size).
* **Calcs** are formulas over the inputs. Code evaluates them: a model never writes a result.
* **The section** is a heading, one to three sentences, a table and an optional chart. Its numbers are placeholders
  (``{C1}``, ``{I2}``), so a number typed by hand is refused.

The file::

    slug: us-core-pce-november
    heading: "Core PCE stood {C1} points above its June reading"
    summary:
      - "By our calculation, the yearly rate rose {C1} points from June to November."
    sources:
      S1: {name: "BEA, Personal Income and Outlays, November 2026", url: "https://www.bea.gov/..."}
    inputs:
      I1: {label: "Jun 2026", value: 2.9, unit: "%", decimals: 1, source: S1, evidence: "words with 2.9 in them"}
      I2: {label: "Nov 2026", value: 3.4, unit: "%", decimals: 1, source: S1, evidence: "words with 3.4 in them"}
      T1: {text: "Fed funds target", source: S1, evidence: "words copied from the page"}
      A1: {value: 50000, prefix: "$", assume: "an example account"}
      B1: {label: "Before", bar: {symbol: "EURUSD=X", at: "2026-12-23T13:30Z"}, decimals: 4}
    calcs:
      C1: {formula: "I2 - I1", decimals: 1, sign: true}
      C2: {formula: "pct(I2, I1)", unit: "%", decimals: 1, sign: true}
    table:
      columns: ["Month", "Core PCE, yearly", "Change"]
      rows:
        - ["Jun 2026", "{I1}", ""]
        - ["Nov 2026", "{I2}", "{C1}"]
    chart: {kind: bar, title: "Core PCE, yearly change (%)", series: "Core PCE", points: [I1, I2]}
    method: "Change is the later rate minus the earlier one, in percentage points."
    names: ["S&P 500"]

``scale`` on an input multiplies it for the formulas only (``value: 1.2, unit: " million", scale: 1000000``).
A story sentence that states a computed number cites a research fact written
``- [F9] computed <slug>.C1: <sentence with the number>``; :func:`computed_problems` checks the number.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import quote, urlparse

from .evidence import find_source

START, END = "<!-- keel-data -->", "<!-- /keel-data -->"
_SECTION = re.compile(re.escape(START) + r"\n?(.*?)\n?" + re.escape(END) + r"\n*", re.S)
_ID = re.compile(r"^[A-Z]\d+$")
_PLACEHOLDER = re.compile(r"\{([A-Z]\d+)\}")
_NUMBER = re.compile(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?|(?<![\w.])\.\d+")
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|June?|July?|Aug|Sept?|Oct|Nov|Dec)[a-z]*\.?"
_DATES = re.compile(rf"\b{_MONTH} \d{{1,2}}(?:, \d{{4}})?\b|\b{_MONTH} \d{{4}}\b|\b(?:19|20)\d\d\b|\bQ[1-4]\b"
                    r"|\b\d{1,2}:\d\d UTC\b")
_COMPUTED = re.compile(r"^\s*-\s*\[(F\d+)\]\s*computed\s+([a-z0-9-]+)\.([A-Z]\d+(?:\s*,\s*[A-Z]\d+)*)\s*:\s*(.+)$")
_FORBIDDEN = tuple(chr(c) for c in (0x2014, 0x2013, 0x061B))
LIMITS = {"heading": 110, "method": 400}
MAX_SENTENCES, MAX_ROWS, MAX_COLUMNS = 3, 14, 6
# A longer column head pushes the table off a phone's screen.
MAX_HEAD = 22
# A bar older than this at the asked moment means the market was closed: no price is better than a stale one.
BAR_MAX_GAP = timedelta(hours=3)
_INTERVALS = {"15m": timedelta(minutes=15), "30m": timedelta(minutes=30), "1h": timedelta(hours=1),
              "1d": timedelta(days=1)}
_CONSTANTS = {1, 2, 3, 4, 12, 52, 100, 360, 365}


def _pct(new, old):
    return (new - old) / abs(old) * 100


_FUNCTIONS: dict[str, Callable] = {
    "pct": _pct, "abs": abs, "min": min, "max": max,
    "sum": lambda *a: math.fsum(a), "avg": lambda *a: math.fsum(a) / len(a),
}


def _evaluate(formula: str, values: Mapping[str, float]) -> float:
    """The value of an arithmetic formula over ``values``. Only + - * /, the functions above and a few constants."""
    def walk(node):
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Name):
            if node.id not in values:
                raise ValueError(f"{node.id} is not a number defined above it")
            return values[node.id]
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            if node.value not in _CONSTANTS:
                raise ValueError(f"the constant {node.value} belongs in inputs, with its source or as an assumption")
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -walk(node.operand)
        if isinstance(node, ast.BinOp) and type(node.op) in (ast.Add, ast.Sub, ast.Mult, ast.Div):
            a, b = walk(node.left), walk(node.right)
            return {ast.Add: lambda: a + b, ast.Sub: lambda: a - b, ast.Mult: lambda: a * b,
                    ast.Div: lambda: a / b}[type(node.op)]()
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCTIONS
                and node.args and not node.keywords):
            return _FUNCTIONS[node.func.id](*[walk(a) for a in node.args])
        raise ValueError("only + - * / and pct, abs, min, max, sum, avg are allowed")

    return float(walk(ast.parse(formula, mode="eval")))


def display(value: float, item: Mapping) -> str:
    """The number as the reader sees it: prefix, sign, thousands separators, decimals, unit."""
    decimals = item.get("decimals")
    if decimals is None:
        decimals = 0 if float(value).is_integer() else 2
    # Half up on the decimal text, so 2.675 shows the way a reader rounds it.
    from decimal import ROUND_HALF_UP, Decimal

    rounded = Decimal(repr(round(float(value), 10))).quantize(Decimal(1).scaleb(-int(decimals)), ROUND_HALF_UP)
    sign = "-" if rounded < 0 else ("+" if item.get("sign") and rounded > 0 else "")
    return f"{sign}{item.get('prefix', '')}{abs(rounded):,.{int(decimals)}f}{item.get('unit', '')}"


def numbers_in(text: str) -> set[float]:
    out = set()
    for token in _NUMBER.findall((text or "").replace("\u2212", "-")):
        try:
            out.add(abs(float(token.replace(",", ""))))
        except ValueError:
            continue
    return out


_WORDS = {w: float(n) for n, w in enumerate("one two three four five six seven eight nine ten eleven twelve".split(), 1)}


def _stated_numbers(evidence: str) -> set[float]:
    """The numbers an excerpt carries, small ones written as words included ("three days")."""
    return numbers_in(evidence) | {_WORDS[w] for w in re.findall(r"[a-z]+", evidence.lower()) if w in _WORDS}


def load(path: str | Path) -> dict:
    import yaml

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("the data file is not a YAML mapping")
    return data


def cited_urls(data: Mapping) -> list[str]:
    return list(dict.fromkeys(str(s.get("url", "")).strip() for s in (data.get("sources") or {}).values()
                              if isinstance(s, dict) and s.get("url")))


# Market bars


def bars_path(path: str | Path) -> Path:
    return Path(path).with_suffix(".bars.json")


def _moment(text) -> datetime:
    when = text if isinstance(text, datetime) else datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def bar_key(bar: Mapping) -> str:
    return f"{bar['symbol']}|{bar.get('interval', '1h')}|{_moment(bar['at']).astimezone(timezone.utc):%Y-%m-%dT%H:%MZ}"


def price_at(bars, when: datetime, interval: str = "1h") -> dict | None:
    """The last close known at ``when``: the newest bar that had ended by then. None when the market was closed."""
    length = _INTERVALS[interval]
    ended = [(start, close) for start, close in bars if start + length <= when]
    if not ended:
        return None
    start, close = max(ended)
    if when - (start + length) > (timedelta(days=4) if interval == "1d" else BAR_MAX_GAP):
        return None
    return {"price": close, "bar_end": f"{start + length:%Y-%m-%dT%H:%MZ}"}


def fetch_bars(paths, *, fetch: Callable | None = None) -> list[str]:
    """Read every missing market bar of the data files once and keep it beside each file. Returns what failed.

    One small window per symbol and moment, all in one call to keel-crawler's proxy pool.
    """
    wanted: dict[str, list] = {}
    for path in map(Path, paths):
        stored = json.loads(bars_path(path).read_text()) if bars_path(path).exists() else {}
        for item in (load(path).get("inputs") or {}).values():
            bar = item.get("bar") if isinstance(item, dict) else None
            if bar and bar_key(bar) not in stored:
                interval = bar.get("interval", "1h")
                if interval not in _INTERVALS:
                    continue
                when = _moment(bar["at"])
                back = timedelta(days=7) if interval == "1d" else timedelta(hours=8)
                url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(bar['symbol'], safe='=')}"
                       f"?interval={interval}&period1={int((when - back).timestamp())}&period2={int(when.timestamp())}")
                wanted.setdefault(url, []).append((path, bar, when, interval))
    if not wanted:
        return []
    from keel_crawler.quotes import looks_like_chart, parse_chart

    if fetch is None:
        from keel_crawler.proxy.batch import fetch_many

        def fetch(urls):
            return fetch_many(urls, accept=looks_like_chart)
    bodies = fetch(list(wanted))
    failed, found = [], {}
    for url, uses in wanted.items():
        bars = parse_chart(bodies.get(url) or "")
        for path, bar, when, interval in uses:
            hit = price_at(bars, when, interval)
            if hit:
                found.setdefault(path, {})[bar_key(bar)] = hit
            else:
                failed.append(f"{path.name}: no price for {bar_key(bar)} (market closed, or the bar was not read)")
    for path, new in found.items():
        target = bars_path(path)
        stored = json.loads(target.read_text()) if target.exists() else {}
        target.write_text(json.dumps({**stored, **new}, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return failed


# Check


def values_of(data: Mapping, bars: Mapping | None = None) -> tuple[dict[str, float], dict[str, str], list[str]]:
    """(numbers for formulas, text for placeholders, problems)."""
    numbers: dict[str, float] = {}
    shown: dict[str, str] = {}
    problems: list[str] = []
    for key, item in (data.get("inputs") or {}).items():
        if not _ID.match(str(key)) or not isinstance(item, dict):
            problems.append(f"input {key}: an id is a capital letter and a number, its value a mapping")
            continue
        if "text" in item:
            shown[key] = str(item["text"])
            continue
        if "bar" in item:
            try:
                hit = (bars or {}).get(bar_key(item["bar"]))
            except (KeyError, ValueError, TypeError) as exc:
                problems.append(f"input {key}: bad bar ({exc})")
                continue
            if not hit:
                problems.append(f"input {key}: no market price stored for {bar_key(item['bar'])}")
                continue
            value = hit["price"]
        else:
            value = item.get("value")
        if type(value) not in (int, float):
            problems.append(f"input {key}: value is not a number")
            continue
        numbers[key] = float(value) * float(item.get("scale", 1))
        shown[key] = display(value, item)
    for key, item in (data.get("calcs") or {}).items():
        if not _ID.match(str(key)) or not isinstance(item, dict) or key in shown:
            problems.append(f"calc {key}: needs its own id (a capital letter and a number) and a formula")
            continue
        try:
            numbers[key] = _evaluate(str(item.get("formula", "")), numbers)
            shown[key] = display(numbers[key] / float(item.get("scale", 1)), item)
        except (ValueError, SyntaxError, ZeroDivisionError, TypeError) as exc:
            problems.append(f"calc {key}: {exc}")
    return numbers, shown, problems


def _fill(text, shown: Mapping[str, str]) -> str:
    return _PLACEHOLDER.sub(lambda m: shown.get(m.group(1), m.group(0)), str(text))


def _typed_numbers(text: str, names) -> list[str]:
    """Digits a hand typed: what is left after placeholders, dates and declared names are taken out."""
    rest = _PLACEHOLDER.sub(" ", text)
    for name in sorted(names, key=len, reverse=True):
        rest = rest.replace(name, " ")
    return re.findall(r"\S*\d\S*", _DATES.sub(" ", rest))


def problems(data: Mapping, texts: Mapping[str, str] | None, bars: Mapping | None = None, *,
             slug: str = "", blocked: Callable[[str], bool] | None = None) -> list[str]:
    """Everything wrong with a data file. ``texts`` maps each cited page to its text; None skips the page check."""
    numbers, shown, out = values_of(data, bars)
    if slug and data.get("slug") != slug:
        out.append(f"slug {data.get('slug')!r} is not the file name {slug!r}")
    sources = data.get("sources") or {}
    inputs, calcs = data.get("inputs") or {}, data.get("calcs") or {}
    if not calcs and not any(isinstance(i, dict) and "text" in i for i in inputs.values()):
        out.append("no calc: a table of numbers copied from one page adds nothing; compute a change, a ratio or a cost")
    for key, src in sources.items():
        url = str((src or {}).get("url", "")) if isinstance(src, dict) else ""
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or parsed.path.strip("/") == "" and not parsed.query:
            out.append(f"source {key}: needs the exact page's url, never a homepage")
        elif blocked and blocked(url):
            out.append(f"source {key}: blocked domain")
        if not isinstance(src, dict) or not src.get("name"):
            out.append(f"source {key}: needs a name")
    for key, item in inputs.items():
        if not isinstance(item, dict) or "bar" in item:
            continue
        if "assume" in item:
            if "text" in item or len(str(item["assume"]).split()) < 2:
                out.append(f"input {key}: an assumption is a number with words saying what it stands for")
            continue
        src = sources.get(item.get("source"))
        evidence = str(item.get("evidence") or "")
        if not isinstance(src, dict) or not evidence:
            out.append(f"input {key}: needs a source and its evidence excerpt (or bar, or assume)")
            continue
        if "text" in item:
            if len(evidence.split()) < 3:
                out.append(f"input {key}: evidence excerpt is under three words")
        elif type(item.get("value")) in (int, float) and abs(float(item["value"])) not in _stated_numbers(evidence):
            out.append(f"input {key}: its evidence does not carry the number {item['value']}")
        if len(evidence) < 8:
            out.append(f"input {key}: evidence excerpt is too short to place on the page")
        if texts is not None:
            url = str(src.get("url", "")).strip()
            if url not in texts:
                out.append(f"input {key}: page could not be read ({url})")
            elif not find_source(evidence, {url: texts[url]}):
                out.append(f"input {key}: evidence \"{evidence[:80]}\" is not on {url}")
    names = [str(n) for n in data.get("names") or []]
    out += [f"names: {n!r} is a number, not a name" for n in names if not re.search(r"[A-Za-z]{2}|[A-Z]", n)]
    heading, summary = str(data.get("heading") or ""), data.get("summary") or []
    if not heading or not isinstance(summary, list) or not 1 <= len(summary) <= MAX_SENTENCES:
        out.append(f"needs a heading and one to {MAX_SENTENCES} summary sentences")
        summary = summary if isinstance(summary, list) else []
    if heading.rstrip().endswith("."):
        out.append("the heading ends in a period")
    if not data.get("method"):
        out.append("needs a method sentence")
    prose = [("heading", heading), ("method", str(data.get("method") or "")),
             *((f"summary {i}", str(s)) for i, s in enumerate(summary, 1))]
    chart = data.get("chart") or {}
    prose += [("chart title", str(chart.get("title") or "")), ("chart series", str(chart.get("series") or ""))]
    for where, text in prose:
        if (typed := _typed_numbers(text, names)):
            out.append(f"{where}: typed numbers {typed}; use a placeholder, or declare a name")
    for i, sentence in enumerate(summary, 1):
        if not _PLACEHOLDER.search(str(sentence)):
            out.append(f"summary {i}: states no figure of the table")
    for key, limit in LIMITS.items():
        if len(_fill(data.get(key) or "", shown)) > limit:
            out.append(f"{key} is over {limit} characters")
    table = data.get("table") or {}
    columns, rows = table.get("columns") or [], table.get("rows") or []
    if not 2 <= len(columns) <= MAX_COLUMNS or not 2 <= len(rows) <= MAX_ROWS:
        out.append(f"the table has 2 to {MAX_COLUMNS} columns and 2 to {MAX_ROWS} rows")
    out += [f"column head over {MAX_HEAD} characters: {c!r}" for c in columns if len(str(c)) > MAX_HEAD]
    cells = [str(c) for row in rows for c in row]
    for i, row in enumerate(rows, 1):
        if len(row) != len(columns):
            out.append(f"table row {i}: {len(row)} cells for {len(columns)} columns")
        for cell in row[1:]:
            if (typed := _typed_numbers(str(cell), names)):
                out.append(f"table row {i}: typed numbers {typed}; use a placeholder")
    everything = [t for _, t in prose] + cells + [str(c) for c in columns]
    used = {i for t in everything for i in _PLACEHOLDER.findall(t)}
    used |= set(chart.get("points") or [])
    out += [f"{i} is used but not defined" for i in sorted(used - set(shown))]
    if calcs and not used & set(calcs):
        out.append("no computed number is shown")
    if chart:
        points = chart.get("points") or []
        if chart.get("kind") not in ("bar", "area") or not 3 <= len(points) <= 12 or not chart.get("title"):
            out.append("chart: kind bar or area, a title and 3 to 12 points")
        for p in points:
            if p in shown and (p not in numbers or not ({**inputs, **calcs}[p].get("label"))):
                out.append(f"chart: {p} needs to be a number with a label")
        units = {({**inputs, **calcs}.get(p) or {}).get("unit", "") for p in points}
        if len(units) > 1:
            out.append(f"chart: its points mix units {sorted(units)}")
    text = " ".join(everything + [str(s.get("name", "")) for s in sources.values() if isinstance(s, dict)]
                    + [str(i.get("text", "")) for i in inputs.values() if isinstance(i, dict)])
    out += [f"contains U+{ord(ch):04X}" for ch in _FORBIDDEN if ch in text]
    if "|" in text or "<" in text:
        out.append("contains | or <, which break the table")
    return list(dict.fromkeys(out))


# Render


def render(data: Mapping, bars: Mapping | None = None, *, note_class: str = "keel-data-note",
           chart: Callable[[str], tuple[str, dict]] | None = None) -> str:
    """The section as Markdown between its markers. ``chart`` expands a cp-component block (keel-ui by default)."""
    numbers, shown, bad = values_of(data, bars)
    if bad:
        raise ValueError("; ".join(bad))
    table = data["table"]
    rows = [[_fill(c, shown) for c in row] for row in table["rows"]]
    numeric = [bool(col) and all(re.match(r"^$|^[-+]?[^\w\s]?\d", row[col]) for row in rows)
               for col in range(len(table["columns"]))]
    lines = [START, f"## {_fill(data['heading'], shown)}", "",
             " ".join(_fill(s, shown) for s in data["summary"]), "",
             "| " + " | ".join(_fill(c, shown) for c in table["columns"]) + " |",
             "|" + "|".join("---:" if n else "---" for n in numeric) + "|",
             *("| " + " | ".join(row) + " |" for row in rows), ""]
    spec = data.get("chart")
    if spec:
        items = {**(data.get("inputs") or {}), **(data.get("calcs") or {})}
        labels = [str(items[p]["label"]) for p in spec["points"]]
        series = [round(numbers[p] / float(items[p].get("scale", 1)), int(items[p].get("decimals", 2)))
                  for p in spec["points"]]
        name = str(spec.get("series") or spec["title"])
        if spec["kind"] == "bar":
            block = {"component_id": "chart_bar", "spec": {"title": spec["title"], "labels": labels,
                     "datasets": [{"label": name, "data": series, "tone": "accent"}]}}
        else:
            block = {"component_id": "chart_area", "spec": {"title": spec["title"], "labels": labels,
                     "datasets": [{"label": name, "data": series, "tone": "accent", "tension": 0}]}}
        if chart is None:
            from ..core.components_embed import apply_components as chart
        html, report = chart(f"```cp-component\n{json.dumps(block)}\n```")
        if report.get("failed"):
            raise ValueError(f"chart: {report['failed']}")
        lines += [html.strip(), ""]
    note = [_fill(data["method"], shown).rstrip(".") + "."]
    assumed = [f"{shown[k]} ({i['assume']})" for k, i in (data.get("inputs") or {}).items()
               if isinstance(i, dict) and "assume" in i]
    if assumed:
        note.append("Also used: " + ", ".join(assumed) + ".")
    links = [f"[{s['name']}]({s['url']})" for s in (data.get("sources") or {}).values()]
    symbols = dict.fromkeys(i["bar"]["symbol"] for i in (data.get("inputs") or {}).values()
                            if isinstance(i, dict) and "bar" in i)
    links += [f"[Yahoo Finance prices, {s}](https://finance.yahoo.com/quote/{quote(s, safe='=')}/history/)"
              for s in symbols]
    if links:
        note.append("Data: " + ", ".join(links) + ".")
    lines += ["**How we worked it out:** " + " ".join(note), END]
    return "\n".join(lines) + "\n"


def split_section(markdown: str) -> tuple[str, str, str]:
    """(before, data section without its markers, after). The section is "" when the text has none."""
    match = _SECTION.search(markdown or "")
    if not match:
        return markdown or "", "", ""
    return markdown[:match.start()], match.group(1) + "\n", markdown[match.end():]


def insert_section(markdown: str, section: str, *, before: str = "## What to watch") -> str:
    """``markdown`` with the section put before the ``before`` heading, else before Sources, else at the end. A
    section already there is replaced, so this is safe to run again."""
    text = _SECTION.sub("", markdown or "")
    if not section:
        return text
    for heading in (before, "## Sources"):
        match = re.search(rf"^{re.escape(heading)}", text, re.M)
        if match:
            return text[:match.start()].rstrip() + "\n\n" + section.rstrip() + "\n\n" + text[match.start():]
    return text.rstrip() + "\n\n" + section.rstrip() + "\n"


def digest(path: str | Path) -> str:
    """The hash a verdict binds to: the data file and the market prices it was checked with."""
    path = Path(path)
    bars = bars_path(path)
    return hashlib.sha256(path.read_bytes() + (bars.read_bytes() if bars.exists() else b"")).hexdigest()


def computed_refs(markdown: str) -> list[tuple[str, str, list[str], str]]:
    """(fact id, slug, calc ids, sentence) of each ``computed`` fact of a research file."""
    out = []
    for line in (markdown or "").splitlines():
        match = _COMPUTED.match(line)
        if match:
            out.append((match.group(1), match.group(2), re.findall(r"[A-Z]\d+", match.group(3)), match.group(4)))
    return out


def computed_problems(markdown: str, shown_of: Callable[[str], Mapping[str, str] | None]) -> list[str]:
    """Each computed fact whose sentence does not carry the numbers its calcs give. ``shown_of(slug)`` returns that
    story's displayed values, or None when it has no data file."""
    out = []
    for fid, slug, ids, sentence in computed_refs(markdown):
        shown = shown_of(slug)
        if shown is None:
            out.append(f"{slug} {fid}: no data file for it")
            continue
        for key in ids:
            if key not in shown:
                out.append(f"{slug} {fid}: {key} is not in the data file")
            elif not numbers_in(shown[key]) <= numbers_in(sentence):
                out.append(f"{slug} {fid}: the sentence does not state {key}, which is {shown[key]}")
    return out
