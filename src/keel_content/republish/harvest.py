"""Fetch the text of the pages a plan's briefs were built from, for the writer to read.

The visual half of harvesting is ``page-extract harvest`` (images, contact sheet,
charts). A news rewrite needs the other half: the prose, small and clean, one file per
source, plus a manifest a later gate can compare the written piece against
(:mod:`keel_content.republish.originality`). That is all this does; it never decides
what the sources mean.

The layout under ``<workspace>``::

    harvest/manifest.json        {url: {"id", "file", "title", "words", "error"}}
    harvest/<id>.md              one source: its title, URL and prose blocks
    harvest/<id>.raw.txt         the same page as plain text, tables and data included
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable, Iterable

PROSE_TYPES = ("h1", "h2", "h3", "h4", "p", "li")


def source_id(url: str) -> str:
    return "src-" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]


def _default_extract(url: str):
    from page_extract.extract import extract_url

    return extract_url(url)


def document_markdown(doc) -> str:
    """A page-extract Document as plain Markdown prose: headings and paragraphs, no images."""
    lines = [f"# {doc.title}".rstrip(), "", f"<{doc.url}>", ""]
    for block in doc.blocks:
        kind, text = block.get("type"), block.get("text", "")
        if kind not in PROSE_TYPES or not text:
            continue
        if kind in ("h1", "h2", "h3", "h4"):
            lines += [f"## {text}", ""]
        elif kind == "li":
            lines.append(f"- {text}")
        else:
            lines += [text, ""]
    return "\n".join(lines).strip() + "\n"


MIN_WORDS = 40


def harvest_texts(urls: Iterable[str], workspace: str | Path, *,
                  extract: Callable | None = None, refresh: bool = False,
                  fallback: Callable | None = None) -> dict:
    """Fetch each URL once into ``<workspace>/harvest/``. Returns the manifest.

    A URL already in the manifest without an error is skipped unless ``refresh``; a
    failed fetch is recorded with its error and retried on the next run. ``fallback``
    (default :func:`keel_content.republish.evidence.fetch_text`) also stores the page's
    whole plain text as ``<id>.raw.txt``, which the evidence check reads, and stands in
    for the prose when page-extract fails or finds under ``MIN_WORDS`` words (a JSON
    data API, a bare document).
    """
    if fallback is None and extract is None:
        from .evidence import fetch_text as fallback
    extract = extract or _default_extract
    root = Path(workspace) / "harvest"
    root.mkdir(parents=True, exist_ok=True)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}

    for url in dict.fromkeys(u.strip() for u in urls if u and u.strip()):
        known = manifest.get(url)
        if known and not known.get("error") and not refresh:
            continue
        sid = source_id(url)
        title, text, error, raw = "", "", "", ""
        try:
            doc = extract(url)
            title, text = doc.title, document_markdown(doc)
        except Exception as exc:  # one dead page never stops the batch
            error = str(exc)[:300]
        if fallback:
            try:
                raw = fallback(url).strip()
            except Exception as exc:  # the plain copy is a bonus; it never fails a page whose prose was read
                if not text:
                    error = error or str(exc)[:300]
        if len(text.split()) < MIN_WORDS and len(raw.split()) > len(text.split()):
            text, error = f"# {title}\n\n<{url}>\n\n{raw}\n", ""
        if text and not error:
            (root / f"{sid}.md").write_text(text, encoding="utf-8")
            record = {"id": sid, "file": f"{sid}.md", "title": title, "words": len(text.split()), "error": ""}
            if raw:
                (root / f"{sid}.raw.txt").write_text(raw + "\n", encoding="utf-8")
                record["raw"] = f"{sid}.raw.txt"
            manifest[url] = record
        else:
            manifest[url] = {"id": sid, "file": "", "title": "", "words": 0, "error": error or "empty page"}
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return manifest


def load_texts(workspace: str | Path, urls: Iterable[str] | None = None, *, raw: bool = False) -> dict[str, str]:
    """{url: text} for harvested sources, all of them or only ``urls``.

    With ``raw`` each text also carries the page's whole plain text (tables, captions,
    data), which the evidence check searches; the originality check reads the prose only.
    """
    root = Path(workspace) / "harvest"
    manifest_path = root / "manifest.json"
    if not manifest_path.exists():
        return {}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    wanted = set(urls) if urls is not None else set(manifest)
    out = {}
    for url, rec in manifest.items():
        if url in wanted and rec.get("file") and (root / rec["file"]).exists():
            text = (root / rec["file"]).read_text(encoding="utf-8")
            if raw and rec.get("raw") and (root / rec["raw"]).exists():
                text += "\n\n" + (root / rec["raw"]).read_text(encoding="utf-8")
            out[url] = text
    return out
