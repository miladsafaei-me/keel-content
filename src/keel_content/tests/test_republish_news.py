"""Tests for the news half of the republish route: brief outputs, source text, originality."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase

from keel_content.republish.harvest import harvest_texts, load_texts, source_id
from keel_content.republish.originality import copied_runs, shared_ratio
from keel_content.republish.plan import validate_plan

SOURCE = (
    "Aave processed a record 399 million dollars of liquidations on Thursday as ether fell "
    "below 2,800 dollars, and the protocol said it took on no bad debt during the move. "
    "The founder said \"the system worked exactly as designed\" in a post on X."
)


class BriefPlanTests(SimpleTestCase):
    def test_a_brief_needs_an_angle(self):
        plan = {"outputs": [{"kind": "brief", "slug": "aave-liquidations", "from": ["https://a.example/x"]}]}
        self.assertTrue(any("angle" in p for p in validate_plan(plan)))

    def test_a_valid_brief_passes(self):
        plan = {"outputs": [{"kind": "brief", "slug": "aave-liquidations",
                             "from": ["https://a.example/x", "https://b.example/y"],
                             "angle": "What the record liquidations say about lending risk this week",
                             "target": "news", "category": "defi", "items": [12, 14]}]}
        self.assertEqual(validate_plan(plan), [])

    def test_brief_and_post_cannot_share_a_slug(self):
        plan = {"outputs": [
            {"kind": "brief", "slug": "same", "from": ["u"], "angle": "a long enough angle for the schema"},
            {"kind": "post", "slug": "same", "from": ["s1"], "bundle": {
                "title": "t", "meta_title": "t", "meta_description": "d", "excerpt": "e",
                "key_takeaways_markdown": "k", "body_markdown": "b", "facets": {}}},
        ]}
        self.assertTrue(any("share the slug" in p for p in validate_plan(plan)))


class OriginalityTests(SimpleTestCase):
    def test_lifted_sentence_is_found(self):
        piece = ("Lenders had a hard week. Aave processed a record 399 million dollars of liquidations "
                 "on Thursday as ether fell below 2,800 dollars, data show.")
        runs = copied_runs(piece, {"https://a.example/x": SOURCE})
        self.assertEqual(len(runs), 1)
        self.assertGreaterEqual(runs[0].words, 12)

    def test_rewrite_with_same_facts_passes(self):
        piece = ("Liquidations on Aave reached 399 million dollars on Thursday, a record, while ether "
                 "dropped under 2,800 dollars. The lender reported no bad debt.")
        self.assertEqual(copied_runs(piece, {"src": SOURCE}), [])

    def test_quoted_speech_is_exempt(self):
        piece = ('Its founder wrote that "the system worked exactly as designed in a post on X and '
                 'the protocol said it took on no bad debt during the move" afterwards.')
        self.assertEqual(copied_runs(piece, {"src": SOURCE}), [])

    def test_shared_ratio_is_low_for_a_rewrite(self):
        piece = "Liquidations on Aave reached 399 million dollars on Thursday, a record for the lender."
        self.assertLess(shared_ratio(piece, [SOURCE]), 0.3)


class HarvestTests(SimpleTestCase):
    def test_harvest_writes_text_and_retries_failures(self):
        calls = []

        def fake_extract(url):
            calls.append(url)
            if "dead" in url:
                raise RuntimeError("404")
            return SimpleNamespace(url=url, title="Aave record", blocks=[
                {"type": "h2", "text": "What happened"}, {"type": "p", "text": SOURCE},
                {"type": "image_ref", "index": 0}])

        with tempfile.TemporaryDirectory() as ws:
            urls = ["https://a.example/x", "https://dead.example/y"]
            manifest = harvest_texts(urls, ws, extract=fake_extract)
            self.assertEqual(manifest["https://a.example/x"]["id"], source_id("https://a.example/x"))
            self.assertTrue(manifest["https://dead.example/y"]["error"])
            harvest_texts(urls, ws, extract=fake_extract)
            self.assertEqual(calls.count("https://a.example/x"), 1)
            self.assertEqual(calls.count("https://dead.example/y"), 2)
            texts = load_texts(ws)
            self.assertIn("399 million", texts["https://a.example/x"])
            self.assertNotIn("https://dead.example/y", texts)
            self.assertTrue(json.loads((Path(ws) / "harvest" / "manifest.json").read_text()))
