"""Tests for the figures a newsroom works out itself."""

from __future__ import annotations

import copy
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from django.test import SimpleTestCase

from keel_content.republish import figures
from keel_content.republish.evidence import research_problems

PAGE = "https://example.com/release"
TEXTS = {PAGE: "In June the index rose 2.9 percent from a year ago. In November the index rose 3.4 percent."}
DATA = {
    "slug": "a-story", "heading": "The rate stood {C1} points above June",
    "summary": ["By our calculation the rate rose {C1} points from June to November 2026."],
    "sources": {"S1": {"name": "The office", "url": PAGE}},
    "inputs": {
        "I1": {"label": "Jun", "value": 2.9, "unit": "%", "decimals": 1, "source": "S1",
               "evidence": "In June the index rose 2.9 percent"},
        "I2": {"label": "Nov", "value": 3.4, "unit": "%", "decimals": 1, "source": "S1",
               "evidence": "In November the index rose 3.4 percent"},
    },
    "calcs": {"C1": {"formula": "I2 - I1", "decimals": 1, "sign": True}},
    "table": {"columns": ["Month", "Rate", "Change"], "rows": [["June 2026", "{I1}", ""],
                                                                ["November 2026", "{I2}", "{C1}"]]},
    "method": "The later rate minus the earlier one",
}


class FiguresTests(SimpleTestCase):
    def data(self, **changes):
        return {**copy.deepcopy(DATA), **changes}

    def test_a_good_file_is_clean_and_renders_its_result(self):
        self.assertEqual(figures.problems(self.data(), TEXTS, slug="a-story"), [])
        text = figures.render(self.data())
        self.assertIn("stood +0.5 points above", text)
        self.assertIn("| November 2026 | 3.4% | +0.5 |", text)
        self.assertIn("|---|---:|---:|", text)

    def test_a_typed_number_is_refused(self):
        found = figures.problems(self.data(summary=["The rate rose 0.5 points, {C1}."]), TEXTS)
        self.assertTrue(any("typed numbers" in p for p in found))

    def test_a_number_its_evidence_does_not_carry_is_refused(self):
        data = self.data()
        data["inputs"]["I2"]["value"] = 3.5
        self.assertTrue(any("does not carry" in p for p in figures.problems(data, TEXTS)))

    def test_a_small_number_may_be_written_as_a_word_on_the_page(self):
        data = self.data()
        data["inputs"]["I2"].update(value=3, evidence="it takes three days")
        self.assertEqual(figures.problems(data, {PAGE: TEXTS[PAGE] + " it takes three days"}), [])

    def test_an_assumption_is_shown_under_the_table(self):
        data = self.data()
        data["inputs"]["A1"] = {"value": 30, "assume": "the days in November"}
        self.assertIn("Also used: 30 (the days in November).", figures.render(data))

    def test_evidence_must_be_on_its_own_page(self):
        data = self.data()
        data["inputs"]["I2"]["evidence"] = "In November the gauge rose 3.4 percent"
        self.assertTrue(any("is not on" in p for p in figures.problems(data, TEXTS)))

    def test_formulas_run_no_code_and_take_no_loose_constant(self):
        for formula in ("__import__('os')", "I1.real", "I1 * 7", "I9 - I1", "I1 / (I1 - I1)"):
            data = self.data(calcs={"C1": {"formula": formula}})
            self.assertTrue(figures.values_of(data)[2], formula)

    def test_scale_reaches_the_formula_but_not_the_display(self):
        data = self.data(inputs={"I1": {"value": 1.5, "unit": " million", "scale": 1000000, "decimals": 1},
                                 "I2": {"value": 300000}}, calcs={"C1": {"formula": "I2 / I1 * 100", "unit": "%"}})
        _, shown, bad = figures.values_of(data)
        self.assertEqual((shown["I1"], shown["C1"], bad), ("1.5 million", "20%", []))

    def test_display_rounds_half_up(self):
        self.assertEqual(figures.display(2.675, {"decimals": 2}), "2.68")
        self.assertEqual(figures.display(-1234.5, {"decimals": 0, "prefix": "$"}), "-$1,235")
        self.assertEqual(figures.display(-0.04, {"decimals": 1, "sign": True}), "0.0")

    def test_price_is_the_last_bar_ended_by_then(self):
        t = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)
        bars = [(t, 1.0), (t + timedelta(hours=1), 2.0), (t + timedelta(hours=2), 3.0)]
        self.assertEqual(figures.price_at(bars, t + timedelta(hours=2, minutes=30))["price"], 2.0)
        self.assertIsNone(figures.price_at(bars, t + timedelta(hours=9)))
        self.assertIsNone(figures.price_at(bars, t))

    def test_bars_are_fetched_once_and_kept(self):
        at = datetime(2026, 12, 23, 14, tzinfo=timezone.utc)
        start = int((at - timedelta(hours=1)).timestamp())
        body = json.dumps({"chart": {"result": [{"timestamp": [start], "indicators": {"quote": [{"close": [1.25]}]}}]}})
        calls = []

        def fetch(urls):
            calls.append(urls)
            return {u: body for u in urls}

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a-story.yaml"
            path.write_text(yaml.safe_dump({"inputs": {"B1": {"bar": {"symbol": "EURUSD=X", "at": "2026-12-23T14:00Z"}}}}))
            before = figures.digest(path)
            self.assertEqual(figures.fetch_bars([path], fetch=fetch), [])
            self.assertEqual(figures.fetch_bars([path], fetch=fetch), [])
            self.assertEqual(len(calls), 1)
            self.assertNotEqual(before, figures.digest(path))
            stored = json.loads(figures.bars_path(path).read_text())
            self.assertEqual(stored["EURUSD=X|1h|2026-12-23T14:00Z"]["price"], 1.25)

    def test_chart_is_drawn_from_the_numbers(self):
        data = self.data(chart={"kind": "bar", "title": "Rate (%)", "points": ["I1", "I2", "I1"]})
        self.assertEqual(figures.problems(data, TEXTS), [])
        self.assertIn("data-cp-chart", figures.render(data))

    def test_insert_replaces_and_split_finds_it(self):
        section = figures.render(self.data())
        text = "Lead.\n\n## What to watch\n\nNext.\n\n## Sources\n\n- x\n"
        once = figures.insert_section(text, section)
        self.assertEqual(figures.insert_section(once, section), once)
        before, data, after = figures.split_section(once)
        self.assertEqual(before.strip(), "Lead.")
        self.assertTrue(data.startswith("## The rate stood"))
        self.assertTrue(after.startswith("## What to watch"))
        self.assertEqual(figures.insert_section(once, ""), text)

    def test_a_computed_fact_states_its_number_and_needs_no_page(self):
        research = "## A\n- facts:\n  - [F9] computed a-story.C1: The rate rose 0.5 points by our calculation\n"
        shown = figures.values_of(self.data())[1]
        self.assertEqual(research_problems(research, {}), [])
        self.assertEqual(figures.computed_problems(research, lambda s: shown), [])
        self.assertTrue(figures.computed_problems(research.replace("0.5", "0.6"), lambda s: shown))
        self.assertTrue(figures.computed_problems(research, lambda s: None))
