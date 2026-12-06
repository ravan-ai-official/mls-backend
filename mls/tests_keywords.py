"""Keyword parsing for the listings filter."""

from django.test import SimpleTestCase

from mls.services.query_helpers import keyword_terms


class KeywordTermTests(SimpleTestCase):
    databases = []

    def test_keeps_every_usable_term_past_ten(self):
        raw = ",".join(f"pool{i}" for i in range(30))
        self.assertEqual(len(keyword_terms(raw)), 30)
        self.assertEqual(keyword_terms(raw)[0], "pool0")
        self.assertEqual(keyword_terms(raw)[-1], "pool29")

    def test_drops_empty_and_single_character_terms(self):
        self.assertEqual(
            keyword_terms(" , a, pool, 100%_off ,  , ok "),
            ["pool", "100%_off", "ok"],
        )

    def test_percent_and_underscore_stay_literal(self):
        self.assertEqual(keyword_terms("100%"), ["100%"])
        self.assertEqual(keyword_terms("a_b"), ["a_b"])
