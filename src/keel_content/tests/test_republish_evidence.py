"""Tests for the evidence check: research excerpts, quotes and dates against the pages' own text.

The cases are the ones that sank batch 2026-12-12 of the first consumer: a paraphrase written down as a quote, a
quote tidied by one word, a filing date one day off, and a weekday worked out by hand.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase

from keel_content.republish.evidence import (
    date_problems, days_in, found_in, normalize, parse_research, quote_problems, quotes_in, research_problems,
)
from keel_content.republish.harvest import harvest_texts, load_texts

LEDGER = ("A Ledger spokesperson said the update introduced general security hardening rather than changes made in "
          "response to any potential exploit, and “consequently also closed the avenue to exploitation in "
          "Bitcoin Taproot.”")
CHAINFLIP = "A runtime upgrade will enable a full reset of all on-chain loans, positions, and orders before the network reopens."
FILING = "Filed pursuant to Rule 424(b)(3). Registration No. 333-298396. December 10, 2026. VS Trust prospectus."


class MatchTests(SimpleTestCase):
    def test_curly_quotes_dashes_and_case_match(self):
        self.assertTrue(found_in("Closed the avenue to exploitation", LEDGER))
        self.assertEqual(normalize("A\u2014b  \u201cC\u201d"), 'a-b "c"')

    def test_ellipsis_parts_must_appear_in_order(self):
        self.assertTrue(found_in("a full reset ... before the network reopens", CHAINFLIP))
        self.assertFalse(found_in("before the network reopens ... a full reset", CHAINFLIP))

    def test_markdown_links_and_emphasis_are_ignored(self):
        self.assertTrue(found_in("a full **reset** of all [on-chain loans](https://x.example/a)", CHAINFLIP))


class QuoteTests(SimpleTestCase):
    def test_a_paraphrase_in_quote_marks_is_refused(self):
        piece = ('The spokesperson said the release "introduced general security hardening rather than changes '
                 'made in response to any potential exploit" and "consequently also closed the avenue to '
                 'exploitation in Bitcoin Taproot".')
        sources = {"https://theblock.example/a": LEDGER}
        problems = quote_problems(piece, sources)
        # The first span is the outlet's paraphrase (no quote marks on its page); the second is a real quote.
        self.assertEqual(len(problems), 1)
        self.assertIn("paraphrase", problems[0])

    def test_the_speakers_own_page_needs_no_quote_marks(self):
        piece = 'Chainflip said the upgrade brings "a full reset of all on-chain loans, positions, and orders".'
        url = "https://chainflip.example/p3"
        self.assertEqual(len(quote_problems(piece, {url: CHAINFLIP})), 1)
        self.assertEqual(quote_problems(piece, {url: CHAINFLIP}, own_words=[url]), [])

    def test_a_tidied_quote_is_refused(self):
        piece = 'The upgrade will "reset all on-chain loans, positions, and orders" before the protocol reopens.'
        url = "https://chainflip.example/p3"
        self.assertEqual(len(quote_problems(piece, {url: CHAINFLIP}, own_words=[url])), 1)

    def test_an_outlets_own_words_attributed_to_it_pass(self):
        url = "https://theblock.example/a"
        piece = f'[The Block]({url}) wrote that the update "introduced general security hardening rather than changes".'
        self.assertEqual(quote_problems(piece, {url: LEDGER}), [])
        told = f'A spokesperson told [The Block]({url}) it "introduced general security hardening rather than changes".'
        self.assertEqual(len(quote_problems(told, {url: LEDGER})), 1)

    def test_short_spans_are_terms_not_quotes(self):
        self.assertEqual(quotes_in('The agenda item was "Heze rescoping" and a "full reset of all" note.'),
                         ["full reset of all"])

    def test_no_sources_means_nothing_to_check(self):
        self.assertEqual(quote_problems('"one two three"', {}), [])


class DateTests(SimpleTestCase):
    def test_a_date_one_day_off_is_refused(self):
        piece = "The prospectus was filed on December 9 and the fund began trading on December 10."
        self.assertEqual(date_problems(piece, {"sec": FILING}, 2026), ["date on no source page: December 9"])

    def test_every_common_spelling_counts(self):
        text = "Dec. 3 and 4 December, 2026-12-05, 12/06/2026 and Sept 7"
        self.assertTrue({(12, 3), (12, 4), (12, 5), (12, 6), (9, 7)} <= days_in(text, 2026))

    def test_a_unix_timestamp_in_an_api_answer_counts(self):
        # 1796774400 is 2026-12-09 00:00 UTC; data APIs carry milliseconds.
        self.assertIn((12, 9), days_in('{"prices": [[1796774400000, 47910.2]]}', 2026))


RESEARCH = f"""## Ledger patch closed a Taproot flaw
- kind: news
- facts:
  - The spokesperson's words on the patch [https://theblock.example/a] evidence: "consequently also closed the avenue to exploitation"
  - The upgrade resets positions [https://chainflip.example/p3]
    evidence: "reset all on-chain loans, positions, and orders"
  - A fact with no excerpt [https://theblock.example/a]
  - A fact from a page nobody could open [https://blocked.example/x] evidence: "words nobody could check here"
- sources: https://theblock.example/a : report
- gaps: none
"""


class ResearchTests(SimpleTestCase):
    def test_facts_and_their_evidence_are_parsed(self):
        facts = parse_research(RESEARCH)
        self.assertEqual(len(facts), 4)
        self.assertEqual(facts[1].evidence, "reset all on-chain loans, positions, and orders")
        self.assertEqual(facts[2].evidence, "")

    def test_only_evidence_on_the_page_passes(self):
        texts = {"https://theblock.example/a": LEDGER, "https://chainflip.example/p3": CHAINFLIP}
        problems = research_problems(RESEARCH, texts)
        self.assertEqual(len(problems), 3)
        self.assertIn("on no fetched page", problems[0])
        self.assertIn("no evidence excerpt", problems[1])
        self.assertIn("could not be fetched", problems[2])


class HarvestFallbackTests(SimpleTestCase):
    def test_the_raw_text_is_kept_and_stands_in_for_thin_prose(self):
        def extract(url):
            return SimpleNamespace(title="API", url=url, blocks=[])

        with tempfile.TemporaryDirectory() as tmp:
            manifest = harvest_texts(["https://api.example/x"], tmp, extract=extract,
                                     fallback=lambda url: '{"prices": [[1796774400000, 47910.2]]} ' * 30)
            self.assertFalse(manifest["https://api.example/x"]["error"])
            self.assertTrue((Path(tmp) / "harvest" / manifest["https://api.example/x"]["raw"]).exists())
            self.assertIn("47910.2", load_texts(tmp, raw=True)["https://api.example/x"])

    def test_a_failed_plain_copy_never_fails_read_prose(self):
        def extract(url):
            return SimpleNamespace(title="Report", url=url, blocks=[{"type": "p", "text": "word " * 60}])

        def broken(url):
            raise OSError("no network")

        with tempfile.TemporaryDirectory() as tmp:
            manifest = harvest_texts(["https://a.example/x"], tmp, extract=extract, fallback=broken)
            self.assertEqual(manifest["https://a.example/x"]["error"], "")
            self.assertNotIn("raw", manifest["https://a.example/x"])
