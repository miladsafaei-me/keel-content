"""Prove a republished piece is written, not copied: find word runs it shares with its sources.

Rewriting several reports into one story is the republish route's job. Lifting their
sentences is not, and a model asked to "rewrite" drifts into exactly that. This check is
deterministic: it lowercases both sides, drops punctuation, and reports every run of
``min_words`` or more consecutive words the piece shares with any source.

Quoted speech is exempt. A run that sits inside double quotes in the piece is a quote,
which a story must carry character for character, so it is skipped. Everything else
counts, including a long proper noun or a stock phrase, which is why the default run
length is twelve words: no fair rewrite shares twelve words in a row by accident.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping

_TOKEN = re.compile(r"[a-z0-9]+(?:['.][a-z0-9]+)*")
_QUOTED = re.compile(r"[\"“][^\"”]{0,600}[\"”]")
_MD_NOISE = re.compile(r"(!?\[([^\]]*)\]\([^)]*\))|(`[^`]*`)|(^#+\s*)", re.M)

DEFAULT_MIN_WORDS = 12


@dataclass
class CopiedRun:
    source: str
    words: int
    text: str


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall((text or "").lower())


def _strip(text: str) -> str:
    """Markdown links keep their label, code spans and quoted speech go."""
    text = _MD_NOISE.sub(lambda m: m.group(2) or " ", text or "")
    return _QUOTED.sub(" ", text)


def copied_runs(piece: str, sources: Mapping[str, str], *, min_words: int = DEFAULT_MIN_WORDS) -> list[CopiedRun]:
    """Every maximal run of ``min_words``+ consecutive words shared with a source.

    ``sources`` maps a label (URL or id) to that source's plain text.
    """
    words = _tokens(_strip(piece))
    if len(words) < min_words:
        return []
    found: list[CopiedRun] = []
    for label, text in sources.items():
        src = _tokens(text)
        if len(src) < min_words:
            continue
        shingles = {tuple(src[i:i + min_words]) for i in range(len(src) - min_words + 1)}
        i = 0
        while i <= len(words) - min_words:
            if tuple(words[i:i + min_words]) not in shingles:
                i += 1
                continue
            j = i + min_words
            while j < len(words) and tuple(words[j - min_words + 1:j + 1]) in shingles:
                j += 1
            found.append(CopiedRun(source=label, words=j - i, text=" ".join(words[i:j])))
            i = j
    return found


def shared_ratio(piece: str, sources: Iterable[str], *, n: int = 5) -> float:
    """Share of the piece's ``n``-word shingles that appear in any source, 0 to 1.

    A soft signal beside :func:`copied_runs`: a fair rewrite of a news event shares
    names and figures, so expect a few percent; a paraphrase that kept the source's
    sentence skeleton shows up here well before it trips a twelve-word run.
    """
    words = _tokens(_strip(piece))
    mine = {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}
    if not mine:
        return 0.0
    theirs: set[tuple] = set()
    for text in sources:
        src = _tokens(text)
        theirs.update(tuple(src[i:i + n]) for i in range(len(src) - n + 1))
    return len(mine & theirs) / len(mine)
