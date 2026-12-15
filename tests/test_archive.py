import sqlite3
import unittest
from pathlib import Path

import app


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(Path(app.BASE_DIR, "schema.sql").read_text())
        for day, title in [("2024-04-01", "100%"), ("2025-04-01", "a_b"), ("2025-04-02", "test")]:
            values = app.collect_form_values({
                "event_date": [day], "title": [title], "venue": ["Hall"],
                "artists": ["Z||Z", "A"], "artist_seen_counts": ["", "3"],
            })
            app.save_entry(self.db, values)

    def test_literal_search(self):
        for term in ("%", "_"):
            self.assertEqual(app.count_entries(self.db, {"q": [term]}), 1)

    def test_month_count_across_pages_and_billing_order(self):
        rows = app.list_entries(self.db, {}, 1, 1)
        html = "".join(app.monthly_cards(rows))
        self.assertIn("2025年4月", html)
        self.assertIn("2件", html)
        self.assertLess(html.index("Z||Z"), html.index(">A</a>"))

    def test_memories_exclude_today_and_future(self):
        html = app.on_this_day(self.db, "2025-04-01")
        self.assertIn("100%", html)
        self.assertNotIn("a_b", html)
        self.assertEqual(app.on_this_day(self.db, "2024-04-01"), "")

    def test_related(self):
        html = app.frequent_artists(self.db, artist_id=1)
        self.assertIn("A (3回)", html)
        self.assertNotIn("Z||Z", html)
        self.assertIn("Z||Z (3回)", app.frequent_artists(self.db, venue_id=1))
