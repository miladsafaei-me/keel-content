"""Tests for the sentence-to-fact trace of a news draft.

The cases are the sentences that sank batch 2026-12-13 of the first consumer: a reading of the writer's own with no
fact behind it ("the exposure is small but concentrated"), and two sentences hiding under one tag.
"""

from __future__ import annotations

from django.test import SimpleTestCase

from keel_content.republish.trace import (
    render_final, section_facts, sentence_count, strip_tags, trace_problems, word_budget_problems,
)

RESEARCH = """ranking: a

## Ledger flaw
- kind: news
- facts:
  - [F1] Galaxy counted 1,211 BTC at risk (2026-12-11) [https://example.com/a]
    evidence: "1,211 BTC"
  - [F2] Ledger shipped firmware 2.4 [https://example.com/b]
    evidence: "firmware 2.4"
- sources: https://example.com/a

## Another story
- facts:
  - [F1] something else [https://example.com/c]
"""

DRAFT = """---
title: Ledger flaw leaves 1,211 BTC exposed {F1}
research: risk-desk
research_section: "Ledger flaw"
takeaways:
  - Galaxy counted 1,211 BTC at risk. {F1}
---

Galaxy counted 1,211 BTC at risk, [the report said](https://example.com/a). {F1} Ledger shipped firmware 2.4. {F2}

## What to watch {F2}
"""


class SentenceTests(SimpleTestCase):
    def test_abbreviations_initials_and_decimals_are_one_sentence(self):
        self.assertEqual(sentence_count("The U.S. SEC filed on Dec. 9 at 1.5 times J. P. Morgan's estimate."), 1)

    def test_two_sentences(self):
        self.assertEqual(sentence_count("Bitcoin fell 8%. Ether fell 10%."), 2)

    def test_link_text_is_read_not_its_url(self):
        self.assertEqual(sentence_count("It rose, [CoinGecko data](https://x.y/a.b. C) shows."), 1)


class TraceTests(SimpleTestCase):
    def facts(self):
        return section_facts(RESEARCH, "Ledger flaw")

    def test_section_facts_reads_only_its_section(self):
        facts = self.facts()
        self.assertEqual(sorted(facts), ["F1", "F2"])
        self.assertIn("1,211", facts["F1"])

    def test_clean_draft_passes(self):
        meta = {"title": "Ledger flaw leaves 1,211 BTC exposed {F1}", "takeaways": ["Galaxy counted 1,211 BTC. {F1}"]}
        body = "Galaxy counted 1,211 BTC at risk. {F1} Ledger shipped firmware 2.4. {F2}\n\n## What to watch {F2}\n"
        self.assertEqual(trace_problems(meta, body, self.facts()), [])

    def test_untagged_reading_is_refused(self):
        body = "Galaxy counted 1,211 BTC at risk. {F1} The exposure is small but concentrated.\n"
        problems = trace_problems({}, body, self.facts())
        self.assertEqual(len(problems), 1)
        self.assertIn("no fact tag", problems[0])

    def test_two_sentences_under_one_tag_are_refused(self):
        body = "Galaxy counted 1,211 BTC at risk. That is small next to the market. {F1}\n"
        self.assertIn("covers 2 sentences", trace_problems({}, body, self.facts())[0])

    def test_unknown_id_is_refused(self):
        self.assertIn("F9 is not a fact", trace_problems({"title": "A title {F9}"}, "", self.facts())[0])

    def test_untagged_title_is_refused(self):
        self.assertIn("title", trace_problems({"title": "A title"}, "", self.facts())[0])


class DefinitionTests(SimpleTestCase):
    def test_definitions_are_body_only_alone_and_at_most_two(self):
        facts = section_facts(RESEARCH, "Ledger flaw")
        body = "Open interest is the value of open contracts. {D}\n"
        self.assertEqual(trace_problems({}, body, facts), [])
        self.assertIn("never beside", trace_problems({}, "A term means this. {D, F1}\n", facts)[0])
        self.assertIn("body only", trace_problems({"title": "A term {D}"}, "", facts)[0])
        three = "A is x. {D} B is y. {D} C is z. {D}\n"
        self.assertIn("at most 2", trace_problems({}, three, facts)[-1])


class BudgetTests(SimpleTestCase):
    def test_too_many_words_for_the_facts(self):
        body = ("word " * 300).strip() + " {F1}\n"
        problems = word_budget_problems({}, body)
        self.assertIn("for 1 facts", problems[0])

    def test_too_short(self):
        self.assertIn("at least 250", word_budget_problems({}, "Short. {F1}\n")[0])

    def test_within_budget(self):
        body = " ".join(f"Sentence {i} has seven plain words here. {{F{i}}}" for i in range(1, 41)) + "\n"
        self.assertEqual(word_budget_problems({}, body), [])


class RenderTests(SimpleTestCase):
    def test_render_strips_tags_and_draft_keys(self):
        final = render_final(DRAFT)
        self.assertNotIn("{F", final)
        self.assertNotIn("research", final)
        self.assertIn("title: Ledger flaw leaves 1,211 BTC exposed\n", final)
        self.assertIn("at risk, [the report said](https://example.com/a). Ledger shipped", final)
        self.assertIn("## What to watch\n", final)

    def test_strip_tags(self):
        self.assertEqual(strip_tags("A b. {F1, F2} C d. {F3}"), "A b. C d.")


class DatedStateTests(SimpleTestCase):
    """A fact true only on a date must carry the date into every sentence citing it (Aave, Kraken, 2026-12-13)."""

    FACTS = {"F1": "as of 2026-12-10: Aave held 4,200 ETH [https://example.com/a]", "F2": "Aave voted [x]"}

    def problems(self, sentence):
        meta = {"title": "Aave treasury vote {F2}"}
        return trace_problems(meta, sentence, self.FACTS)

    def test_sentence_without_the_date_is_refused(self):
        found = self.problems("Aave holds 4,200 ETH. {F1}")
        self.assertEqual(len(found), 1)
        self.assertIn("as of December 10", found[0])

    def test_any_common_date_form_passes(self):
        for sentence in ("Aave held 4,200 ETH as of December 10. {F1}", "On Dec. 10 Aave held 4,200 ETH. {F1}",
                         "Aave held 4,200 ETH on 10 December. {F1}", "Aave held 4,200 ETH on 2026-12-10. {F1}"):
            self.assertEqual(self.problems(sentence), [], sentence)

    def test_a_different_day_does_not_count(self):
        self.assertEqual(len(self.problems("Aave held 4,200 ETH on December 1. {F1}")), 1)
        self.assertEqual(len(self.problems("Aave held 4,200 ETH on December 100. {F1}")), 1)

    def test_undated_facts_are_untouched(self):
        self.assertEqual(self.problems("Aave voted. {F2}"), [])

    def test_title_may_leave_the_date_to_the_excerpt(self):
        """A date forced into a headline read badly ("... on Dec 9 and Dec 15", PropFirmTech 2026-12-15)."""
        meta = {"title": "Aave held 4,200 ETH {F1}", "excerpt": "Aave held 4,200 ETH as of December 10. {F1}"}
        self.assertEqual(trace_problems(meta, "Aave voted. {F2}", self.FACTS), [])

    def test_title_without_the_date_needs_the_excerpt_to_name_it(self):
        meta = {"title": "Aave held 4,200 ETH {F1}", "excerpt": "Aave voted on its treasury. {F2}"}
        found = trace_problems(meta, "Aave voted. {F2}", self.FACTS)
        self.assertEqual(len(found), 1)
        self.assertIn("the excerpt names it", found[0])
