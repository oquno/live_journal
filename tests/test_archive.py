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
