import io
import json
import sqlite3
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, urlencode

import app


class ExternalLinkParser(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.images = []
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.images.append(dict(attrs))


class ArtistLinksTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(app, "ADMIN_PASSWORD", "test-password"))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name, "journal.sqlite"))
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.executescript(Path(app.BASE_DIR, "schema.sql").read_text())
        self.name = '青葉 & AC/DC + "Live"'
        self.conn.execute("INSERT INTO artists (id, name, slug) VALUES (1, ?, 'artist')", (self.name,))
        self.conn.commit()

    def request(self, path="/artists/1", params=None, authenticated=False, csrf=True):
        captured = {}

        def start_response(status, headers):
            captured.update(status=status, headers=dict(headers))

        environ = {"PATH_INFO": path, "REQUEST_METHOD": "GET", "QUERY_STRING": ""}
        with patch.multiple(app, DB_PATH=self.path, APP_MODE="public", SESSION_SECRET="test-secret"):
            if authenticated:
                environ["HTTP_COOKIE"] = "live_journal_session=" + app.sign_session(app.ADMIN_USER)
            if params is not None:
                params = dict(params)
                if csrf:
                    params["csrf_token"] = app.csrf_token(environ)
                payload = urlencode(params).encode()
                environ.update(REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(payload)))
                environ["wsgi.input"] = io.BytesIO(payload)
            captured["body"] = b"".join(app.application(environ, start_response)).decode()
        return captured

    def test_flickr_description_in_link_candidates(self):
        source = self.conn.execute(
            "INSERT INTO link_sources(kind, name, flickr_user_id) VALUES ('flickr', 'Photos', '123')"
        )
        album = {"id": "42", "title": "Live", "date_create": "2026-01-01"}
        payload = {"photosets": {"photoset": [album]}}
        with patch.object(app, "flickr_api_call", return_value=payload):
            for description in ("A\nB", "C", ""):
                album["description"] = {"_content": description}
                ok, message = app.refresh_link_source(self.conn, source.lastrowid)
                self.assertTrue(ok, message)
                matches = app.link_candidate_matches(self.conn, "2026-01-01", "", "")
                self.assertEqual([item["description"] for item in matches], [description])

    def test_refresh_link_candidates(self):
        self.conn.executescript("""
            INSERT INTO link_sources(kind, name, feed_url, enabled) VALUES
            ('flickr', 'Photos', NULL, 1),
            ('blog', 'Blog', 'https://example.org/feed', 1),
            ('blog', 'Disabled', 'https://example.org/disabled', 0);
        """)
        path = "/api/link-candidates"
        params = {"event_date": "2026-01-01", "title": "Live", "venue": "Hall"}
        feed = b"<rss><item><title>Live@Hall</title><link>https://example.org/live</link></item></rss>"
        with patch.object(app, "fetch_external_bytes", return_value=feed) as fetch, patch.object(
            app, "flickr_candidates", side_effect=OSError("offline")
        ) as flickr:
            self.assertEqual(self.request(path, params)["status"], "403 Forbidden")
            self.assertEqual(self.request(path, params, authenticated=True, csrf=False)["status"], "403 Forbidden")
            self.assertEqual(self.request(path, authenticated=True)["status"], "200 OK")
            result = json.loads(self.request(path, params, authenticated=True)["body"])
            fetch.assert_called_once_with("https://example.org/feed")
            flickr.assert_called_once()
        self.assertEqual(result["source_count"], 2)
        self.assertEqual(result["failed"], ["Photos"])
        self.assertTrue(result["candidates"][0]["exact"])

    def set_accounts(self, lastfm="listener", flickr="12345@N00"):
        app.set_app_setting(self.conn, "lastfm_user", lastfm)
        app.set_app_setting(self.conn, "flickr_user", flickr)
        self.conn.commit()

    def test_artist_links_use_personal_accounts_and_encode_names(self):
        self.set_accounts()
        for path in ("/artists/1", "/artists/artist"):
            with self.subTest(path=path):
                response = self.request(path)
                self.assertEqual(response["status"], "200 OK")
                self.assertIn('href="https://www.last.fm/user/listener/library/music/' + quote(self.name, safe="") + '"', response["body"])
                self.assertIn('href="https://www.flickr.com/photos/12345%40N00/tags/' + quote(self.name.strip(), safe="") + '/"', response["body"])
                self.assertIn('rel="noopener noreferrer"', response["body"])
                images = ExternalLinkParser(response["body"]).images
                self.assertEqual([image["src"] for image in images],
                                 ["/static/icons/lastfm.svg", "/static/icons/flickr.svg"])
                self.assertEqual([image["alt"] for image in images],
                                 ["Last.fm の scrobble 履歴", "Flickr の写真（アーティスト名タグ）"])
                for image in images:
                    self.assertEqual(image["title"], self.name + " — " + image["alt"])

    def test_flickr_preserves_symbols_in_artist_tag(self):
        self.set_accounts()
        links = app.artist_external_links(self.conn, "∈Y∋ ")
        self.assertEqual(links[-1][2], "https://www.flickr.com/photos/12345%40N00/tags/" + quote("∈Y∋", safe="") + "/")

    def test_unconfigured_accounts_hide_links(self):
        body = self.request()["body"]
        self.assertNotIn("https://www.last.fm/user/", body)
        self.assertNotIn("https://www.flickr.com/photos/", body)

    def test_flickr_uses_enabled_sources_without_duplicates(self):
        self.conn.executemany(
            "INSERT INTO link_sources (kind, name, account_url, flickr_user_id, enabled) VALUES ('flickr', 'photos', ?, ?, ?)",
            [("https://www.flickr.com/photos/photographer/", "", 1),
             ("https://www.flickr.com/photos/photographer/", "", 1),
             ("", "12345@N00", 1),
             ("https://www.flickr.com/photos/disabled/", "", 0)],
        )
        self.conn.commit()
        body = self.request()["body"]
        self.assertEqual(body.count('href="https://www.flickr.com/photos/photographer/tags/'), 1)
        self.assertIn('href="https://www.flickr.com/photos/12345%40N00/tags/', body)
        self.assertNotIn("/photos/disabled/", body)
        self.set_accounts(flickr="chosen")
        body = self.request()["body"]
        self.assertIn("/photos/chosen/tags/", body)
        self.assertNotIn("/photos/photographer/", body)

    def test_settings_save_display_and_clear_accounts(self):
        response = self.request("/settings/artist-links", {"lastfm_user": " listener ", "flickr_user": "12345@N00"}, authenticated=True)
        self.assertEqual(response["status"], "303 See Other")
        self.assertEqual(app.get_app_setting(self.conn, "lastfm_user"), "listener")
        body = self.request("/settings/links", authenticated=True)["body"]
        self.assertIn('name="lastfm_user" value="listener"', body)
        self.assertIn('name="flickr_user" value="12345@N00"', body)
        self.request("/settings/artist-links", {"lastfm_user": "", "flickr_user": ""}, authenticated=True)
        self.assertNotIn("https://www.last.fm/user/", self.request()["body"])

    def test_settings_require_authentication_and_csrf(self):
        params = {"lastfm_user": "other", "flickr_user": "other"}
        self.assertEqual(self.request("/settings/artist-links", params)["status"], "303 See Other")
        self.assertEqual(self.request("/settings/artist-links", params, authenticated=True, csrf=False)["status"], "403 Forbidden")
        self.assertEqual(app.get_app_setting(self.conn, "lastfm_user"), "")

    def test_invalid_settings_preserve_existing_accounts(self):
        self.set_accounts()
        for value in ("https://www.last.fm/user/other", "two users", "..", "other?query"):
            response = self.request("/settings/artist-links", {"lastfm_user": value, "flickr_user": "changed"}, authenticated=True)
            self.assertEqual(response["status"], "400 Bad Request")
            self.assertEqual(app.get_app_setting(self.conn, "lastfm_user"), "listener")
            self.assertEqual(app.get_app_setting(self.conn, "flickr_user"), "12345@N00")
