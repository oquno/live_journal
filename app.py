import html
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import unicodedata
from calendar import monthrange
from datetime import datetime, timezone
from http import cookies
from email.utils import parsedate_to_datetime
from login_throttle import reserve_attempt
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
from wsgiref.simple_server import make_server
import xml.etree.ElementTree as ET

from stats import load_stats, stats_period
import session_store


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("LIVE_JOURNAL_DB", os.path.join(BASE_DIR, "data", "live_journal.db"))
HOST = os.environ.get("LIVE_JOURNAL_HOST", "127.0.0.1")
PORT = int(os.environ.get("LIVE_JOURNAL_PORT", "8000"))
APP_TITLE = os.environ.get("LIVE_JOURNAL_TITLE", "Live Journal")
PUBLIC_URL = os.environ.get("LIVE_JOURNAL_PUBLIC_URL", "").strip().rstrip("/")
APP_DESCRIPTION = "音楽と出会った日を残して、いつでも振り返る。演者・会場・日付からたどるライブの記録。"
APP_MODE = os.environ.get("LIVE_JOURNAL_MODE", "private")
ADMIN_USER = os.environ.get("LIVE_JOURNAL_USER", "admin")
ADMIN_PASSWORD = os.environ.get("LIVE_JOURNAL_PASSWORD")
ENTRY_PAGE_SIZE = 50
EXTERNAL_FETCH_TIMEOUT = 10
EXTERNAL_FETCH_MAX_BYTES = 2 * 1024 * 1024
LINK_CANDIDATE_DATE_WINDOW = 7
SESSION_SECRET_PATH = os.environ.get(
    "LIVE_JOURNAL_SESSION_SECRET_FILE",
    os.path.join(BASE_DIR, "data", "session_secret"),
)
SESSION_SECRET = None


def ensure_dirs():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    os.makedirs(os.path.dirname(SESSION_SECRET_PATH), exist_ok=True)


def load_session_secret():
    env_secret = os.environ.get("LIVE_JOURNAL_SESSION_SECRET")
    if env_secret:
        return env_secret

    if os.path.exists(SESSION_SECRET_PATH):
        with open(SESSION_SECRET_PATH, "r", encoding="utf-8") as f:
            secret = f.read().strip()
        if secret:
            return secret

    secret = secrets.token_hex(32)
    with open(SESSION_SECRET_PATH, "w", encoding="utf-8") as f:
        f.write(secret + "\n")
    try:
        os.chmod(SESSION_SECRET_PATH, 0o600)
    except PermissionError:
        pass
    return secret


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    global SESSION_SECRET
    ensure_dirs()
    SESSION_SECRET = load_session_secret()
    conn = get_db()
    with open(os.path.join(BASE_DIR, "schema.sql"), "r", encoding="utf-8") as f:
        conn.executescript(f.read())
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(entry_artists)").fetchall()}
    if "seen_count_override" not in columns:
        conn.execute("ALTER TABLE entry_artists ADD COLUMN seen_count_override INTEGER")
    migrate_external_link_schema(conn)
    migrate_legacy_entry_links(conn)
    conn.commit()
    conn.close()


def migrate_legacy_entry_links(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(entries)").fetchall()}
    legacy_links = (("blog_url", "Blog", 1), ("flickr_url", "Flickr", 2))
    for column, label, display_order in legacy_links:
        if column not in columns:
            continue
        conn.execute(
            f"""
            INSERT INTO entry_links(entry_id, label, url, display_order)
            SELECT e.id, ?, TRIM(e.{column}), ?
            FROM entries e
            WHERE TRIM(COALESCE(e.{column}, '')) != ''
              AND NOT EXISTS (
                SELECT 1 FROM entry_links el
                WHERE el.entry_id = e.id AND el.url = TRIM(e.{column})
              )
            """,
            (label, display_order),
        )


def migrate_external_link_schema(conn):
    if "description" not in {row["name"] for row in conn.execute("PRAGMA table_info(link_candidates)")}:
        conn.execute("ALTER TABLE link_candidates ADD COLUMN description TEXT")
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(entry_links)").fetchall()}
    for column, definition in (
        ("title", "TEXT"),
        ("source_candidate_id", "INTEGER"),
    ):
        if column not in columns:
            conn.execute(f"ALTER TABLE entry_links ADD COLUMN {column} {definition}")


def get_app_setting(conn, key, default=""):
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_app_setting(conn, key, value):
    conn.execute(
        """
        INSERT INTO app_settings(key, value, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
        """,
        (key, value),
    )


def delete_app_setting(conn, key):
    conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))


def artist_external_links(conn, name):
    links = []
    lastfm_user = get_app_setting(conn, "lastfm_user").strip()
    if lastfm_user:
        links.append(("lastfm", "Last.fm の scrobble 履歴", f"https://www.last.fm/user/{url_path_segment(lastfm_user)}/library/music/{url_path_segment(name)}"))
    flickr_users = [get_app_setting(conn, "flickr_user").strip()]
    if not flickr_users[0]:
        flickr_users = []
        for source in conn.execute("SELECT account_url, flickr_user_id FROM link_sources WHERE kind = 'flickr' AND enabled = 1 ORDER BY id"):
            account = urlparse(source["account_url"] or "")
            parts = account.path.strip("/").split("/")
            user = (source["flickr_user_id"] or "").strip()
            if account.hostname in ("flickr.com", "www.flickr.com") and len(parts) >= 2 and parts[0] == "photos":
                user = unquote(parts[1])
            if user and user not in flickr_users:
                flickr_users.append(user)
    tag = name.strip()
    if tag and url_path_segment(tag):
        for user in flickr_users:
            links.append(("flickr", "Flickr の写真（アーティスト名タグ）", f"https://www.flickr.com/photos/{url_path_segment(user)}/tags/{url_path_segment(tag)}/"))
    return links


def slugify(text):
    base = "".join(ch.lower() if ch.isalnum() else "-" for ch in text)
    parts = [part for part in base.split("-") if part]
    return "-".join(parts) or "item"


def ensure_unique_slug(conn, table, name):
    base = slugify(name)
    slug = base
    i = 2
    while True:
        row = conn.execute(f"SELECT id FROM {table} WHERE slug = ?", (slug,)).fetchone()
        if row is None:
            return slug
        slug = f"{base}-{i}"
        i += 1


def get_or_create_artist(conn, name):
    name = name.strip()
    row = conn.execute("SELECT id, slug FROM artists WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    slug = ensure_unique_slug(conn, "artists", name)
    cur = conn.execute(
        "INSERT INTO artists(name, slug, created_at, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        (name, slug),
    )
    return cur.lastrowid


def get_or_create_venue(conn, name):
    name = name.strip()
    row = conn.execute("SELECT id, slug FROM venues WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    slug = ensure_unique_slug(conn, "venues", name)
    cur = conn.execute(
        "INSERT INTO venues(name, slug, created_at, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        (name, slug),
    )
    return cur.lastrowid


def url_ok(value):
    return not value or value.startswith("http://") or value.startswith("https://")


def safe_external_url(value):
    value = (value or "").strip()
    return value if url_ok(value) else ""


def external_url_allowed(value):
    value = (value or "").strip()
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        addresses = {
            info[4][0]
            for info in socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        }
    except socket.gaierror:
        return False
    return all(
        not (
            ipaddress.ip_address(address).is_private
            or ipaddress.ip_address(address).is_loopback
            or ipaddress.ip_address(address).is_link_local
            or ipaddress.ip_address(address).is_multicast
            or ipaddress.ip_address(address).is_reserved
            or ipaddress.ip_address(address).is_unspecified
        )
        for address in addresses
    )


class SafeRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, new_url):
        if not external_url_allowed(new_url):
            raise ValueError("外部 URL のリダイレクト先が許可されていません。")
        return super().redirect_request(request, file, code, message, headers, new_url)


SAFE_EXTERNAL_OPENER = build_opener(SafeRedirectHandler)


def fetch_external_bytes(url):
    if not external_url_allowed(url):
        raise ValueError("外部 URL は http/https の公開ホストである必要があります。")
    request = Request(url, headers={"User-Agent": "LiveJournal/1.0"})
    with SAFE_EXTERNAL_OPENER.open(request, timeout=EXTERNAL_FETCH_TIMEOUT) as response:
        content_length = response.headers.get("Content-Length")
        if content_length and int(content_length) > EXTERNAL_FETCH_MAX_BYTES:
            raise ValueError("取得するデータが大きすぎます。")
        chunks = []
        total = 0
        while True:
            chunk = response.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > EXTERNAL_FETCH_MAX_BYTES:
                raise ValueError("取得するデータが大きすぎます。")
            chunks.append(chunk)
    return b"".join(chunks)


def external_date(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        if value.isdigit():
            return datetime.fromtimestamp(int(value), tz=timezone.utc).date().isoformat()
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        try:
            normalized = value.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).date().isoformat()
        except (TypeError, ValueError):
            return None


def xml_child_text(node, local_name):
    for child in list(node):
        if child.tag.rsplit("}", 1)[-1] == local_name:
            return "".join(child.itertext()).strip()
    return ""


def parse_feed(data):
    root = ET.fromstring(data)
    nodes = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] in ("item", "entry")]
    candidates = []
    for node in nodes:
        title = xml_child_text(node, "title")
        link = ""
        external_id = ""
        published = ""
        for child in list(node):
            local_name = child.tag.rsplit("}", 1)[-1]
            if local_name == "link":
                candidate_link = child.attrib.get("href", "") or "".join(child.itertext()).strip()
                if not link or child.attrib.get("rel") == "alternate":
                    link = candidate_link
            elif local_name in ("guid", "id") and not external_id:
                external_id = "".join(child.itertext()).strip()
            elif local_name in ("pubDate", "published", "updated", "date") and not published:
                published = "".join(child.itertext()).strip()
        if not external_id:
            external_id = link
        if title and url_ok(link) and external_id:
            candidates.append(
                {"external_id": external_id, "title": title, "url": link, "published_at": external_date(published)}
            )
    return candidates


def flickr_api_call(method, params, api_key=None):
    api_key = (api_key or "").strip()
    if not api_key:
        raise ValueError("Flickr API key が設定されていません。")
    query = {"method": method, "api_key": api_key, "format": "json", "nojsoncallback": "1"}
    query.update(params)
    url = "https://api.flickr.com/services/rest/?" + urlencode(query)
    payload = json.loads(fetch_external_bytes(url).decode("utf-8"))
    if payload.get("stat") != "ok":
        message = payload.get("message") or "Flickr API の取得に失敗しました。"
        raise ValueError(message)
    return payload


def flickr_text(value):
    if isinstance(value, dict):
        return str(value.get("_content", ""))
    return str(value or "")


def flickr_candidates(source, api_key=None):
    user_id = (source["flickr_user_id"] or "").strip()
    account_url = (source["account_url"] or "").strip().rstrip("/")
    if not user_id:
        if not account_url:
            raise ValueError("Flickr アカウント URL またはユーザー ID が必要です。")
        user = flickr_api_call("flickr.urls.lookupUser", {"url": account_url}, api_key)
        user_id = user["user"]["id"]
    payload = flickr_api_call(
        "flickr.photosets.getList",
        {"user_id": user_id, "per_page": "500", "primary_photo_extras": "date_upload,date_taken"},
        api_key,
    )
    candidates = []
    for photoset in payload.get("photosets", {}).get("photoset", []):
        set_id = str(photoset.get("id", "")).strip()
        title = flickr_text(photoset.get("title", "")).strip()
        if not set_id or not title:
            continue
        url = f"https://www.flickr.com/photos/{url_path_segment(user_id)}/sets/{url_path_segment(set_id)}"
        candidates.append(
            {
                "external_id": set_id,
                "description": flickr_text(photoset.get("description")).strip(),
                "title": title,
                "url": url,
                "published_at": external_date(photoset.get("date_create") or photoset.get("date_update")),
            }
        )
    return candidates, user_id


def refresh_link_source(conn, source_id):
    source = conn.execute("SELECT * FROM link_sources WHERE id = ?", (source_id,)).fetchone()
    if source is None:
        return False, "リンク元が見つかりません。"
    try:
        resolved_user_id = source["flickr_user_id"]
        if source["kind"] == "blog":
            candidates = parse_feed(fetch_external_bytes(source["feed_url"]))
        else:
            api_key = get_app_setting(conn, "flickr_api_key")
            candidates, resolved_user_id = flickr_candidates(source, api_key)
        for candidate in candidates:
            conn.execute(
                """
                INSERT INTO link_candidates(source_id, external_id, title, url, published_at, description, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(source_id, external_id) DO UPDATE SET
                  title = excluded.title,
                  url = excluded.url,
                  published_at = excluded.published_at,
                  description = excluded.description,
                  fetched_at = CURRENT_TIMESTAMP
                """,
                (source_id, candidate["external_id"], candidate["title"], candidate["url"], candidate["published_at"],
                 candidate.get("description")),
            )
        conn.execute(
            """
            UPDATE link_sources
            SET flickr_user_id = ?, last_fetched_at = CURRENT_TIMESTAMP, last_error = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (resolved_user_id, source_id),
        )
        conn.commit()
        return True, f"{len(candidates)} 件の候補を更新しました。"
    except (ET.ParseError, HTTPError, URLError, OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        conn.execute(
            "UPDATE link_sources SET last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (str(error), source_id),
        )
        conn.commit()
        return False, f"取得に失敗しました: {error}"


def normalize_match_text(value):
    value = unicodedata.normalize("NFKC", value or "")
    return " ".join(value.casefold().split())


def split_candidate_title(kind, title):
    title = (title or "").strip()
    date = None
    if kind == "flickr":
        match = re.match(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s+(.+)$", title)
        if match:
            try:
                date = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3))).date().isoformat()
                title = match.group(4).strip()
            except ValueError:
                pass
    if "@" not in title:
        return date, "", ""
    event_title, venue = title.rsplit("@", 1)
    return date, normalize_match_text(event_title), normalize_match_text(venue)


def link_candidate_matches(conn, event_date, event_title, venue):
    try:
        event_day = datetime.strptime(event_date, "%Y-%m-%d").date()
    except ValueError:
        return []
    expected_title = normalize_match_text(event_title)
    expected_venue = normalize_match_text(venue)
    rows = conn.execute(
        """
        SELECT c.*, s.kind, s.name AS source_name
        FROM link_candidates c
        JOIN link_sources s ON s.id = c.source_id
        WHERE s.enabled = 1
        ORDER BY c.published_at DESC, c.id DESC
        """
    ).fetchall()
    matches = []
    for row in rows:
        flickr_date, candidate_title, candidate_venue = split_candidate_title(row["kind"], row["title"])
        pair_match = bool(expected_title and expected_venue and candidate_title == expected_title and candidate_venue == expected_venue)
        candidate_day = flickr_date or row["published_at"]
        distance = None
        if candidate_day:
            try:
                distance = abs((datetime.strptime(candidate_day, "%Y-%m-%d").date() - event_day).days)
            except ValueError:
                pass
        if not pair_match and (distance is None or distance > LINK_CANDIDATE_DATE_WINDOW):
            continue
        score = 100 if pair_match else 20
        if distance is not None:
            score += max(0, LINK_CANDIDATE_DATE_WINDOW - distance)
        matches.append(
            {
                "id": row["id"],
                "kind": row["kind"],
                "source_name": row["source_name"],
                "title": row["title"],
                "url": row["url"],
                "published_at": row["published_at"],
                "description": row["description"],
                "score": score,
                "exact": pair_match and (row["kind"] != "flickr" or flickr_date == event_date),
            }
        )
    return sorted(matches, key=lambda item: (-item["score"], item["title"]))[:100]


MAX_FORM_BYTES = 1024 * 1024
MAX_FORM_FIELDS = 1000


class InvalidRequestBody(Exception):
    def __init__(self, status):
        self.status = status


def parse_body(environ):
    value = environ.get("CONTENT_LENGTH", "")
    if not value:
        raise InvalidRequestBody("411 Length Required")
    if not value.isascii() or not value.isdigit():
        raise InvalidRequestBody("400 Bad Request")
    # Check the number of digits before converting an attacker-controlled integer.
    normalized = value.lstrip("0") or "0"
    if len(normalized) > len(str(MAX_FORM_BYTES)) or int(normalized) > MAX_FORM_BYTES:
        raise InvalidRequestBody("413 Content Too Large")
    length = int(normalized)
    raw = environ["wsgi.input"].read(length)
    if len(raw) != length:
        raise InvalidRequestBody("400 Bad Request")
    try:
        return parse_qs(raw.decode("utf-8"), keep_blank_values=True,
                        max_num_fields=MAX_FORM_FIELDS, errors="strict")
    except (UnicodeError, ValueError):
        raise InvalidRequestBody("400 Bad Request") from None


def parse_query(environ):
    return parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)


def first(params, key, default=""):
    values = params.get(key)
    if not values:
        return default
    return values[0]


def all_values(params, key):
    return [value for value in params.get(key, []) if value.strip()]


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def url_path_segment(value):
    value = "" if value is None else str(value)
    return "" if value in (".", "..") else quote(value, safe="")


def decode_path_segment(value):
    if value is None:
        return ""
    if "%" in value:
        return unquote(value)
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def positive_int(value, default=1):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def query_path(params, page):
    pairs = []
    for key in ("q", "artist", "venue", "from", "to"):
        value = first(params, key).strip()
        if value:
            pairs.append((key, value))
    if page > 1:
        pairs.append(("page", str(page)))
    query = urlencode(pairs)
    return "/" + (f"?{query}" if query else "")


def parse_cookies(environ):
    jar = cookies.SimpleCookie()
    jar.load(environ.get("HTTP_COOKIE", ""))
    return jar


def sign_session(username):
    if username != ADMIN_USER:
        raise ValueError("Unknown administrator")
    conn = get_db()
    try:
        return session_store.issue(conn, username, ADMIN_PASSWORD, SESSION_SECRET)
    finally:
        conn.close()


def verify_session(token):
    conn = get_db()
    try:
        return session_store.verify(conn, token, ADMIN_USER, ADMIN_PASSWORD, SESSION_SECRET)
    finally:
        conn.close()


def session_cookie_value(environ):
    jar = parse_cookies(environ)
    token = jar.get("live_journal_session")
    if not token:
        return ""
    return token.value


def current_user(environ):
    token = session_cookie_value(environ)
    if not token:
        return None
    return verify_session(token)


def is_authenticated(environ):
    return current_user(environ) == ADMIN_USER


def can_view(environ):
    return APP_MODE == "public" or is_authenticated(environ)


def csrf_token(environ):
    token = session_cookie_value(environ)
    if not token:
        return ""
    payload = f"csrf:{token}".encode("utf-8")
    return hmac.new(SESSION_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def csrf_input(environ):
    token = csrf_token(environ)
    if not token:
        return ""
    return f'<input type="hidden" name="csrf_token" value="{esc(token)}">'


def verify_csrf(environ, params):
    expected = csrf_token(environ)
    submitted = first(params, "csrf_token")
    return bool(expected) and hmac.compare_digest(expected, submitted)


def is_secure_request(environ):
    if environ.get("wsgi.url_scheme") == "https":
        return True
    forwarded_proto = environ.get("HTTP_X_FORWARDED_PROTO", "").split(",", 1)[0].strip()
    return forwarded_proto == "https"


def session_cookie(name, value, environ):
    cookie = cookies.SimpleCookie()
    cookie[name] = value
    cookie[name]["path"] = "/"
    cookie[name]["httponly"] = True
    cookie[name]["samesite"] = "Lax"
    if is_secure_request(environ):
        cookie[name]["secure"] = True
    return cookie


def redirect(start_response, location, extra_headers=None):
    headers = [("Location", location)]
    if extra_headers:
        headers.extend(extra_headers)
    start_response("303 See Other", headers)
    return [b""]


def response_html(start_response, body, status="200 OK", headers=None):
    base_headers = [("Content-Type", "text/html; charset=utf-8")]
    if headers:
        base_headers.extend(headers)
    start_response(status, base_headers)
    return [body.encode("utf-8")]


def response_json(start_response, payload, status="200 OK"):
    start_response(status, [("Content-Type", "application/json; charset=utf-8")])
    return [json.dumps(payload, ensure_ascii=False).encode("utf-8")]


def response_not_found(start_response):
    return response_html(start_response, layout("Not Found", "<h1>Not Found</h1>"), "404 Not Found")


def response_forbidden(start_response):
    return response_html(start_response, layout("Forbidden", "<h1>Forbidden</h1>"), "403 Forbidden")


def response_bad_request(start_response, message):
    return response_html(start_response, layout("Bad Request", f"<h1>Bad Request</h1><p>{esc(message)}</p>"), "400 Bad Request")


def icon(name):
    paths = {
        "journal": '<path d="M4 5a2 2 0 0 1 2-2h14v18H6a2 2 0 0 1-2-2V5Z"/><path d="M4 17h16M9 7v5m4-7v9m4-6v3"/>',
        "calendar": '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 11h18"/>',
        "pin": '<path d="M20 10c0 6-8 12-8 12S4 16 4 10a8 8 0 1 1 16 0Z"/><circle cx="12" cy="10" r="2.5"/>',
        "mic": '<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10v2a7 7 0 0 0 14 0v-2M12 19v3m-4 0h8"/>',
        "search": '<circle cx="10.5" cy="10.5" r="7"/><path d="m16 16 5 5"/>',
        "plus": '<path d="M12 5v14M5 12h14"/>',
        "arrow": '<path d="M5 12h14m-6-6 6 6-6 6"/>',
        "chart": '<path d="M4 3v18h17M8 16v-5m5 5V7m5 9V4"/>',
    }
    return (
        '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" '
        f'aria-hidden="true" focusable="false">{paths[name]}</svg>'
    )


def nav(environ):
    auth = is_authenticated(environ)
    path = environ.get("PATH_INFO", "/")
    items = [("/", "記録一覧", ""), ("/stats", f'{icon("chart")}Stats', "")]
    if auth:
        items.extend([
            ("/settings/links", "リンク元", ""),
            ("/entries/new", f'{icon("plus")}記録を追加', "nav-create"),
        ])
    links = []
    for href, label, class_name in items:
        current = ' aria-current="page"' if path == href else ""
        links.append(f'<a href="{href}" class="{class_name}"{current}>{label}</a>')
    if auth:
        links.append(
            f'<form method="post" action="/logout" class="inline-form">{csrf_input(environ)}<button type="submit" class="nav-logout">ログアウト</button></form>'
        )
    else:
        current = ' aria-current="page"' if path == "/login" else ""
        links.append(f'<a href="/login"{current}>ログイン</a>')
    return "".join(f"<li>{item}</li>" for item in links)


def flash_html(message):
    if not message:
        return ""
    return f'<div class="flash" role="status">{esc(message)}</div>'


def public_base_url(environ):
    if PUBLIC_URL:
        base_url = PUBLIC_URL
    else:
        scheme = "https" if is_secure_request(environ) else "http"
        host = environ.get("HTTP_HOST")
        if not host:
            host = environ.get("SERVER_NAME", "localhost")
            port = environ.get("SERVER_PORT", "")
            if port and port != ("443" if scheme == "https" else "80"):
                host += ":" + port
        base_url = f"{scheme}://{host}"
    try:
        parsed = urlparse(base_url)
        port = parsed.port
    except ValueError:
        return ""
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.params or parsed.query or parsed.fragment
            or any(char.isspace() or ord(char) < 32 for char in base_url)):
        return ""
    return base_url


def metadata_tags(title, environ, description="", canonical_path=None):
    # Only explicitly shareable pages in public mode expose record metadata.
    shareable = APP_MODE == "public" and environ is not None and canonical_path is not None
    description = " ".join((description if shareable else "").split()) or APP_DESCRIPTION
    if len(description) > 160:
        description = description[:159].rstrip() + "…"
    tags = [f'<meta name="description" content="{esc(description)}">']
    if not shareable:
        tags.append('<meta name="robots" content="noindex, nofollow">')
        return "\n  ".join(tags)
    page_title = f"{title} - {APP_TITLE}"
    for name, value in (
        ("og:type", "website"), ("og:site_name", APP_TITLE), ("og:locale", "ja_JP"),
        ("og:title", page_title), ("og:description", description),
    ):
        tags.append(f'<meta property="{name}" content="{esc(value)}">')
    base_url = public_base_url(environ)
    if base_url:
        canonical_url = base_url + canonical_path
        tags.extend([
            f'<link rel="canonical" href="{esc(canonical_url)}">',
            f'<meta property="og:url" content="{esc(canonical_url)}">',
        ])
    for name, value in (
        ("twitter:card", "summary"), ("twitter:title", page_title),
        ("twitter:description", description),
    ):
        tags.append(f'<meta name="{name}" content="{esc(value)}">')
    return "\n  ".join(tags)


def layout(title, content, environ=None, flash_message="", *, description="", canonical_path=None):
    return f"""<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#f6f8f7">
  <title>{esc(title)} - {esc(APP_TITLE)}</title>
  {metadata_tags(title, environ, description, canonical_path)}
  <link rel="stylesheet" href="/static/app.css">
</head>
<body>
  <a class="skip-link" href="#main">本文へスキップ</a>
  <header class="site-header">
    <div class="wrap">
      <div class="brand"><a href="/"><span class="brand-mark">{icon('journal')}</span><span>{esc(APP_TITLE)}</span></a></div>
      <nav aria-label="メインナビゲーション"><ul class="nav">{nav(environ) if environ else ''}</ul></nav>
    </div>
  </header>
  <main id="main" class="wrap" tabindex="-1">
    {flash_html(flash_message)}
    {content}
  </main>
  <footer class="site-footer wrap"><span>{esc(APP_TITLE)}</span><span>音楽と、その日の記憶。</span></footer>
</body>
</html>"""


def render_entry_card(row):
    artists = ""
    if row["artist_items"]:
        artist_links = []
        for name, artist_id in row["artist_items"]:
            artist_links.append(
                f'<a class="typed-link artist-link" href="/artists/{artist_id}/{url_path_segment(name)}">'
                f'{icon("mic")}{esc(name)}</a>'
            )
        artists = " ".join(artist_links)
    summary = esc((row["notes"] or "")[:120])
    summary_html = f'<p class="card-summary">{summary}</p>' if summary else ""
    artists_html = f'<p class="artist-links">{artists}</p>' if artists else ""
    title = esc(row["title"] or "(untitled)")
    event_date = datetime.strptime(row["event_date"], "%Y-%m-%d")
    weekday = ("月", "火", "水", "木", "金", "土", "日")[event_date.weekday()]
    return f"""
<article class="card">
  <time class="card-date" datetime="{esc(row['event_date'])}" aria-label="{event_date.year}年{event_date.month}月{event_date.day}日 {weekday}曜日">
    <span class="date-month">{event_date.year}.{event_date.month:02d}</span>
    <span class="date-day">{event_date.day:02d}</span>
    <span class="date-weekday">{weekday}曜日</span>
  </time>
  <div class="card-content">
      <h2><a class="typed-link event-link" href="/entries/{row['id']}">{title}</a></h2>
      <p class="card-meta">
        <a class="typed-link venue-link" href="/venues/{url_path_segment(row['venue_slug'])}">{icon('pin')}{esc(row['venue_name'])}</a>
      </p>
      {artists_html}
      {summary_html}
  </div>
  <a class="card-open" href="/entries/{row['id']}" aria-label="{title}の詳細">{icon('arrow')}</a>
</article>"""


def render_pagination(params, page, total_count, page_size):
    if total_count <= page_size:
        return ""
    total_pages = max(1, (total_count + page_size - 1) // page_size)
    links = []
    if page > 1:
        links.append(f'<a href="{esc(query_path(params, page - 1))}">前へ</a>')
    for number in range(1, total_pages + 1):
        if number == page:
            links.append(f'<span aria-current="page">{number}</span>')
        else:
            links.append(f'<a href="{esc(query_path(params, number))}">{number}</a>')
    if page < total_pages:
        links.append(f'<a href="{esc(query_path(params, page + 1))}">次へ</a>')
    return f'<nav class="pagination" aria-label="ページネーション">{"".join(links)}</nav>'


def load_entry(conn, entry_id):
    row = conn.execute(
        """
        SELECT e.*, v.name AS venue_name, v.slug AS venue_slug
        FROM entries e
        JOIN venues v ON v.id = e.venue_id
        WHERE e.id = ?
        """,
        (entry_id,),
    ).fetchone()
    if row is None:
        return None
    artists = conn.execute(
        """
        SELECT a.id, a.name, a.slug, a.lastfm_url, ea.billing_order, ea.seen_count_override
        FROM entry_artists ea
        JOIN artists a ON a.id = ea.artist_id
        WHERE ea.entry_id = ?
        ORDER BY ea.billing_order, a.name
        """,
        (entry_id,),
    ).fetchall()
    artists = [dict(row) for row in artists]
    for artist in artists:
        artist["seen_count"] = compute_seen_count(conn, artist["id"], entry_id)
    purchases = conn.execute(
        "SELECT * FROM purchases WHERE entry_id = ? ORDER BY display_order, id",
        (entry_id,),
    ).fetchall()
    links = conn.execute(
        "SELECT * FROM entry_links WHERE entry_id = ? ORDER BY display_order, id",
        (entry_id,),
    ).fetchall()
    return {"entry": row, "artists": artists, "purchases": purchases, "links": links}


def render_entry_form(values, action, submit_label, environ, errors=None):
    errors = errors or []
    artist_inputs = values.get("artists", [""])
    artist_seen_counts = values.get("artist_seen_counts", [""])
    purchase_names = values.get("purchase_names", [""])
    purchase_urls = values.get("purchase_urls", [""])
    purchase_notes = values.get("purchase_notes", [""])
    link_labels = values.get("link_labels", [""])
    link_titles = values.get("link_titles", [""])
    link_urls = values.get("link_urls", [""])
    link_candidate_ids = values.get("link_candidate_ids", [""])
    error_block = ""
    if errors:
        items = "".join(f"<li>{esc(error)}</li>" for error in errors)
        error_block = f'<div class="flash error" role="alert"><ul>{items}</ul></div>'

    artist_rows = []
    max_artist_rows = max(len(artist_inputs), len(artist_seen_counts))
    for idx in range(max_artist_rows):
        artist_rows.append(
            f"""
            <div class="artist-row">
              <input list="artists" name="artists" value="{esc(artist_inputs[idx] if idx < len(artist_inputs) else '')}" placeholder="演者名" aria-label="演者名">
              <input name="artist_seen_counts" value="{esc(artist_seen_counts[idx] if idx < len(artist_seen_counts) else '')}" placeholder="何回目か(任意)" aria-label="何回目か(任意)" inputmode="numeric">
            </div>
            """
        )
    artist_fields = "".join(artist_rows)

    purchase_rows = []
    max_rows = max(1, len(purchase_names), len(purchase_urls), len(purchase_notes))
    for idx in range(max_rows):
        purchase_rows.append(
            f"""
            <div class="purchase-row">
              <input name="purchase_names" value="{esc(purchase_names[idx] if idx < len(purchase_names) else '')}" placeholder="購入物名" aria-label="購入物名">
              <input name="purchase_urls" value="{esc(purchase_urls[idx] if idx < len(purchase_urls) else '')}" placeholder="URL" aria-label="URL">
              <input name="purchase_notes" value="{esc(purchase_notes[idx] if idx < len(purchase_notes) else '')}" placeholder="メモ" aria-label="メモ">
            </div>
            """
        )
    purchase_block = "".join(purchase_rows)

    link_rows = []
    max_links = max(1, len(link_labels), len(link_titles), len(link_urls), len(link_candidate_ids))
    for idx in range(max_links):
        candidate_id = link_candidate_ids[idx] if idx < len(link_candidate_ids) else ""
        candidate_data_attr = f' data-candidate-id="{esc(candidate_id)}"' if candidate_id else ""
        link_rows.append(
            f"""
            <div class="link-row"{candidate_data_attr}>
              <input name="link_labels" value="{esc(link_labels[idx] if idx < len(link_labels) else '')}" placeholder="ラベル" aria-label="ラベル">
              <input name="link_titles" value="{esc(link_titles[idx] if idx < len(link_titles) else '')}" placeholder="タイトル（任意）" aria-label="タイトル（任意）">
              <input type="url" name="link_urls" value="{esc(link_urls[idx] if idx < len(link_urls) else '')}" placeholder="URL" aria-label="URL">
              <input type="hidden" name="link_candidate_ids" value="{esc(link_candidate_ids[idx] if idx < len(link_candidate_ids) else '')}">
            </div>
            """
        )
    link_block = "".join(link_rows)

    return f"""
    {error_block}
    <form method="post" action="{esc(action)}" class="entry-form">
      {csrf_input(environ)}
      <div class="form-basics">
        <label>開催日
          <input type="date" name="event_date" value="{esc(values.get('event_date', ''))}" required>
        </label>
        <label>イベント名
          <input type="text" name="title" value="{esc(values.get('title', ''))}">
        </label>
        <label>会場
          <input type="text" name="venue" value="{esc(values.get('venue', ''))}" required list="venues">
        </label>
      </div>
      <fieldset>
        <legend>関連リンク</legend>
        <div id="link-fields">
          {link_block}
        </div>
        <div class="field-actions">
          <button type="button" class="secondary-button" data-add-link>{icon('plus')}関連リンクを追加</button>
          <button type="button" class="secondary-button" data-load-link-candidates>{icon('search')}候補を読み込む</button>
          <button type="button" class="secondary-button" data-refresh-link-candidates>同期して候補を読み込む</button>
        </div>
        <div id="link-candidates" class="link-candidates" aria-live="polite"></div>
        <p class="hint">ブログは「イベント名@会場名」、Flickr は「yyyy/MM/dd イベント名@会場名」と一致する候補を優先します。</p>
      </fieldset>
      <fieldset>
        <legend>演者</legend>
        <div id="artist-fields">
          {artist_fields}
        </div>
        <button type="button" class="secondary-button" data-add-artist>{icon('plus')}演者を追加</button>
        <p class="hint">演者名は改行区切りでまとめて貼り付けられます（空欄または全選択時）。回数を空欄にすると自動計算します。数値を入れるとその回を基準に以後の回数もつながります。</p>
      </fieldset>
      <fieldset>
        <legend>購入物</legend>
        <div id="purchase-fields">
          {purchase_block}
        </div>
        <button type="button" class="secondary-button" data-add-purchase>{icon('plus')}購入物を追加</button>
        <p class="hint">URL がなくても記録できます。</p>
      </fieldset>
      <label>メモ
        <textarea name="notes" rows="10">{esc(values.get('notes', ''))}</textarea>
      </label>
      {'<label class="continue"><input type="checkbox" name="again" value="1">保存後に続けて新規登録</label>' if action == '/entries' else ''}
      <div class="form-actions">
        <button type="submit">{esc(submit_label)}</button>
        <a class="button-link secondary-button" href="{esc(action) if action != '/entries' else '/'}">キャンセル</a>
      </div>
    </form>
    <template id="artist-row-template">
      <div class="artist-row">
        <input list="artists" name="artists" value="" placeholder="演者名" aria-label="演者名">
        <input name="artist_seen_counts" value="" placeholder="何回目か(任意)" aria-label="何回目か(任意)" inputmode="numeric">
      </div>
    </template>
    <template id="purchase-row-template">
      <div class="purchase-row">
        <input name="purchase_names" value="" placeholder="購入物名" aria-label="購入物名">
        <input name="purchase_urls" value="" placeholder="URL" aria-label="URL">
        <input name="purchase_notes" value="" placeholder="メモ" aria-label="メモ">
      </div>
    </template>
    <template id="link-row-template">
      <div class="link-row">
        <input name="link_labels" value="" placeholder="ラベル" aria-label="ラベル">
        <input name="link_titles" value="" placeholder="タイトル（任意）" aria-label="タイトル（任意）">
        <input type="url" name="link_urls" value="" placeholder="URL" aria-label="URL">
        <input type="hidden" name="link_candidate_ids" value="">
      </div>
    </template>
    <script src="/static/entry.js" defer>    </script>
    """


def collect_form_values(params):
    return {
        "event_date": first(params, "event_date"),
        "title": first(params, "title"),
        "venue": first(params, "venue"),
        "notes": first(params, "notes"),
        "artists": params.get("artists", [""]),
        "artist_seen_counts": params.get("artist_seen_counts", [""]),
        "purchase_names": params.get("purchase_names", [""]),
        "purchase_urls": params.get("purchase_urls", [""]),
        "purchase_notes": params.get("purchase_notes", [""]),
        "link_labels": params.get("link_labels", [""]),
        "link_titles": params.get("link_titles", [""]),
        "link_urls": params.get("link_urls", [""]),
        "link_candidate_ids": params.get("link_candidate_ids", [""]),
    }


def validate_entry_form(values):
    errors = []
    if not values["event_date"]:
        errors.append("開催日は必須です。")
    else:
        try:
            datetime.strptime(values["event_date"], "%Y-%m-%d")
        except ValueError:
            errors.append("開催日の形式が不正です。")
    if not values["venue"].strip():
        errors.append("会場は必須です。")
    artists = [name.strip() for name in values["artists"] if name.strip()]
    if not artists:
        errors.append("演者を 1 件以上入力してください。")
    if len(set(artists)) != len(artists):
        errors.append("同じ演者を重複登録できません。")
    for count in values.get("artist_seen_counts", []):
        count = count.strip()
        if not count:
            continue
        if not count.isdecimal() or len(count) > 19 or not 0 < int(count) < 2**63:
            errors.append("何回目かは 1 以上の整数で入力してください。")
            break
    link_count = max(len(values["link_labels"]), len(values.get("link_titles", [])), len(values["link_urls"]))
    for idx in range(link_count):
        label = values["link_labels"][idx].strip() if idx < len(values["link_labels"]) else ""
        link_url = values["link_urls"][idx].strip() if idx < len(values["link_urls"]) else ""
        if not any([label, link_url]):
            continue
        if not label:
            errors.append("関連リンクのラベルを入力してください。")
            break
        if not link_url:
            errors.append("関連リンク URL を入力してください。")
            break
        if not url_ok(link_url):
            errors.append("関連リンク URL は http/https の URL を入力してください。")
            break
    for url in values["purchase_urls"]:
        if url.strip() and not url_ok(url.strip()):
            errors.append("購入物 URL は http/https の URL を入力してください。")
            break
    return errors


def save_entry(conn, values, entry_id=None):
    venue_id = get_or_create_venue(conn, values["venue"])
    title = values["title"].strip()
    notes = values["notes"].strip()
    if entry_id is None:
        cur = conn.execute(
            """
            INSERT INTO entries(event_date, title, venue_id, notes, visibility, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'private', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            (values["event_date"], title, venue_id, notes),
        )
        entry_id = cur.lastrowid
    else:
        conn.execute(
            """
            UPDATE entries
            SET event_date = ?, title = ?, venue_id = ?, notes = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (values["event_date"], title, venue_id, notes, entry_id),
        )
        conn.execute("DELETE FROM entry_artists WHERE entry_id = ?", (entry_id,))
        conn.execute("DELETE FROM purchases WHERE entry_id = ?", (entry_id,))
        conn.execute("DELETE FROM entry_links WHERE entry_id = ?", (entry_id,))

    artist_names = values["artists"]
    artist_seen_counts = values.get("artist_seen_counts", [])
    artist_rows = max(len(artist_names), len(artist_seen_counts))
    billing_order = 1
    for idx in range(artist_rows):
        artist_name = artist_names[idx].strip() if idx < len(artist_names) else ""
        seen_count_raw = artist_seen_counts[idx].strip() if idx < len(artist_seen_counts) else ""
        if not artist_name:
            continue
        artist_id = get_or_create_artist(conn, artist_name)
        seen_count_override = int(seen_count_raw) if seen_count_raw else None
        conn.execute(
            "INSERT INTO entry_artists(entry_id, artist_id, billing_order, seen_count_override) VALUES (?, ?, ?, ?)",
            (entry_id, artist_id, billing_order, seen_count_override),
        )
        billing_order += 1

    names = values["purchase_names"]
    urls = values["purchase_urls"]
    notes_list = values["purchase_notes"]
    count = max(len(names), len(urls), len(notes_list))
    order = 1
    for idx in range(count):
        name = names[idx].strip() if idx < len(names) else ""
        url = urls[idx].strip() if idx < len(urls) else ""
        note = notes_list[idx].strip() if idx < len(notes_list) else ""
        if not any([name, url, note]):
            continue
        conn.execute(
            """
            INSERT INTO purchases(entry_id, item_name, item_url, notes, display_order)
            VALUES (?, ?, ?, ?, ?)
            """,
            (entry_id, name, url, note, order),
        )
        order += 1

    link_labels = values["link_labels"]
    link_titles = values.get("link_titles", [])
    link_urls = values["link_urls"]
    link_candidate_ids = values.get("link_candidate_ids", [])
    link_count = max(len(link_labels), len(link_titles), len(link_urls), len(link_candidate_ids))
    link_order = 1
    for idx in range(link_count):
        label = link_labels[idx].strip() if idx < len(link_labels) else ""
        link_title = link_titles[idx].strip() if idx < len(link_titles) else ""
        link_url = link_urls[idx].strip() if idx < len(link_urls) else ""
        candidate_id = link_candidate_ids[idx].strip() if idx < len(link_candidate_ids) else ""
        if not any([label, link_url]):
            continue
        conn.execute(
            """
            INSERT INTO entry_links(entry_id, label, url, title, source_candidate_id, display_order)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (entry_id, label, link_url, link_title, int(candidate_id) if candidate_id.isdigit() else None, link_order),
        )
        link_order += 1

    conn.commit()
    return entry_id


def load_entry_form_values(conn, entry_id):
    loaded = load_entry(conn, entry_id)
    if loaded is None:
        return None
    entry = loaded["entry"]
    values = {
        "event_date": entry["event_date"],
        "title": entry["title"] or "",
        "venue": entry["venue_name"],
        "notes": entry["notes"] or "",
        "artists": [row["name"] for row in loaded["artists"]] or [""],
        "artist_seen_counts": [str(row["seen_count_override"] or "") for row in loaded["artists"]] or [""],
        "purchase_names": [row["item_name"] or "" for row in loaded["purchases"]] or [""],
        "purchase_urls": [row["item_url"] or "" for row in loaded["purchases"]] or [""],
        "purchase_notes": [row["notes"] or "" for row in loaded["purchases"]] or [""],
        "link_labels": [row["label"] for row in loaded["links"]] or [""],
        "link_titles": [row["title"] or "" for row in loaded["links"]] or [""],
        "link_urls": [row["url"] for row in loaded["links"]] or [""],
        "link_candidate_ids": [str(row["source_candidate_id"] or "") for row in loaded["links"]] or [""],
    }
    return values


def artist_timeline_rows(conn, artist_id):
    rows = conn.execute(
        """
        SELECT ea.entry_id, ea.seen_count_override, e.event_date, e.created_at, e.id
        FROM entry_artists ea
        JOIN entries e ON e.id = ea.entry_id
        WHERE ea.artist_id = ?
        ORDER BY e.event_date ASC, e.created_at ASC, e.id ASC
        """,
        (artist_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def compute_seen_count(conn, artist_id, entry_id):
    current = 0
    for row in artist_timeline_rows(conn, artist_id):
        override = row["seen_count_override"]
        current = int(override) if override else current + 1
        if row["entry_id"] == entry_id:
            return current
    return None


def entry_filter_parts(params):
    clauses = []
    values = []
    q = first(params, "q").strip()
    artist = first(params, "artist").strip()
    venue = first(params, "venue").strip()
    date_from = first(params, "from").strip()
    date_to = first(params, "to").strip()
    if q:
        like = "%" + q.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        clauses.append(
            """
            (
              e.title LIKE ? ESCAPE '!'
              OR e.notes LIKE ? ESCAPE '!'
              OR v.name LIKE ? ESCAPE '!'
              OR EXISTS (
                SELECT 1 FROM entry_artists qea
                JOIN artists qa ON qa.id = qea.artist_id
                WHERE qea.entry_id = e.id AND qa.name LIKE ? ESCAPE '!'
              )
              OR EXISTS (
                SELECT 1 FROM purchases qp
                WHERE qp.entry_id = e.id AND qp.item_name LIKE ? ESCAPE '!'
              )
              OR EXISTS (
                SELECT 1 FROM entry_links ql
                WHERE ql.entry_id = e.id AND (ql.label LIKE ? ESCAPE '!' OR ql.url LIKE ? ESCAPE '!' OR ql.title LIKE ? ESCAPE '!')
              )
            )
            """
        )
        values.extend([like] * 8)
    if artist:
        clauses.append(
            "EXISTS (SELECT 1 FROM entry_artists fea JOIN artists fa ON fa.id = fea.artist_id WHERE fea.entry_id = e.id AND fa.name = ?)"
        )
        values.append(artist)
    if venue:
        clauses.append("v.name = ?")
        values.append(venue)
    if date_from:
        clauses.append("e.event_date >= ?")
        values.append(date_from)
    if date_to:
        clauses.append("e.event_date <= ?")
        values.append(date_to)
    where = ""
    if clauses:
        where = "WHERE " + " AND ".join(clauses)
    return where, values


def count_entries(conn, params):
    where, values = entry_filter_parts(params)
    return conn.execute(
        f"""
        SELECT COUNT(*)
        FROM entries e
        JOIN venues v ON v.id = e.venue_id
        {where}
        """,
        values,
    ).fetchone()[0]


def list_entries(conn, params, limit=None, offset=0):
    where, values = entry_filter_parts(params)
    pagination = ""
    if limit is not None:
        pagination = "LIMIT ? OFFSET ?"
        values = values + [limit, offset]
    rows = conn.execute(
        f"""
        SELECT e.id, e.event_date, e.title, e.notes, e.venue_id, v.name AS venue_name, v.slug AS venue_slug,
               COUNT(*) OVER (PARTITION BY substr(e.event_date, 1, 7)) AS month_count
        FROM entries e
        JOIN venues v ON v.id = e.venue_id
        {where}
        ORDER BY e.event_date DESC, e.created_at DESC, e.id DESC
        {pagination}
        """,
        values,
    )
    entries = {row["id"]: dict(row, artist_items=[]) for row in rows}
    if entries:
        placeholders = ",".join("?" for _ in entries)
        for entry_id, name, artist_id in conn.execute(
            f"""SELECT ea.entry_id, a.name, a.id FROM entry_artists ea
                JOIN artists a ON a.id = ea.artist_id
                WHERE ea.entry_id IN ({placeholders}) ORDER BY ea.billing_order, ea.id""",
            tuple(entries),
        ):
            entries[entry_id]["artist_items"].append((name, artist_id))
    return list(entries.values())


def monthly_cards(entries):
    month = None
    for row in entries:
        if row["event_date"][:7] != month:
            month = row["event_date"][:7]
            yield f'<h2 class="month">{esc(month[:4])}年{int(month[5:])}月 <small>{row["month_count"]}件</small></h2>'
        yield render_entry_card(row)


def name_options(conn):
    return "".join(
        f'<datalist id="{table}">' + "".join(
            f'<option value="{esc(row["name"])}">' for row in conn.execute(f"SELECT name FROM {table} ORDER BY name")
        ) + "</datalist>"
        for table in ("artists", "venues")
    )


def on_this_day(conn, today):
    rows = conn.execute("""
        SELECT e.id, e.event_date, e.title, v.name
        FROM entries e JOIN venues v ON v.id = e.venue_id
        WHERE substr(e.event_date, 6) = ? AND e.event_date < ?
        ORDER BY e.event_date DESC, e.id DESC
    """, (today[5:], today))
    items = "".join(
        f'<li><a href="/entries/{row["id"]}">{esc(row["event_date"])}　'
        f'{esc(row["title"] or row["name"])}</a></li>' for row in rows
    )
    return f'<details class="memories"><summary>過去の今日</summary><ul>{items}</ul></details>' if items else ""


def page_home(environ, start_response):
    if not can_view(environ):
        return redirect(start_response, "/login")
    conn = get_db()
    params = parse_query(environ)
    total_count = count_entries(conn, params)
    total_pages = max(1, (total_count + ENTRY_PAGE_SIZE - 1) // ENTRY_PAGE_SIZE)
    page = min(positive_int(first(params, "page"), 1), total_pages)
    offset = (page - 1) * ENTRY_PAGE_SIZE
    entries = list_entries(conn, params, ENTRY_PAGE_SIZE, offset)
    options = name_options(conn)
    filtered = any(first(params, key).strip() for key in ("q", "artist", "venue", "from", "to"))
    empty_title = "条件に合う記録がありません" if filtered else "最初のライブを記録しましょう"
    empty_description = "キーワードや日付を変えて、もう一度検索してみてください。" if filtered else "演者、会場、その日の余韻。大切な記憶をここに残せます。"
    empty_action = '<a class="button-link secondary-button" href="/">絞り込みを解除</a>' if filtered else (
        f'<a class="button-link" href="/entries/new">{icon("plus")}記録を追加</a>' if is_authenticated(environ) else ""
    )
    cards = "".join(monthly_cards(entries)) or f'''
        <div class="empty-state"><span class="empty-icon">{icon('journal')}</span>
          <h2>{empty_title}</h2><p class="muted">{empty_description}</p>{empty_action}
        </div>'''
    pagination = render_pagination(params, page, total_count, ENTRY_PAGE_SIZE)
    expanded = any(first(params, key).strip() for key in ("artist", "venue", "from", "to"))
    body = f"""
    <section class="hero">
      <p class="eyebrow">YOUR LIVE ARCHIVE</p>
      <h1>ライブ記録</h1>
      {on_this_day(conn, datetime.now().date().isoformat()) if page == 1 and not filtered else ''}
    </section>
    <form method="get" action="/" class="filters" role="search" aria-label="ライブ記録を検索">
      <label class="filter-keyword">キーワード
        <span class="search-input">{icon('search')}<input type="search" name="q" placeholder="イベント名、メモなど" value="{esc(first(params, 'q'))}"></span>
      </label>
      <details class="advanced" {'open' if expanded else ''}>
        <summary>詳細検索</summary>
        <div class="criteria">
          <label>演者<input type="text" name="artist" placeholder="すべての演者" value="{esc(first(params, 'artist'))}" list="artists"></label>
          <label>会場<input type="text" name="venue" placeholder="すべての会場" value="{esc(first(params, 'venue'))}" list="venues"></label>
          <label>開始日<input type="date" name="from" value="{esc(first(params, 'from'))}"></label>
          <label>終了日<input type="date" name="to" value="{esc(first(params, 'to'))}"></label>
        </div>
      </details>
      <button type="submit">{icon('search')}検索</button>
    </form>
    {options}
    <div class="results-heading">
      <h2 id="entries-heading">{'検索結果' if filtered else 'すべての記録'} <span class="result-count">{total_count:,}<span>件</span></span></h2>
      {'<a href="/" class="clear-filters">絞り込みを解除</a>' if filtered else '<span class="muted">新しい順</span>'}
    </div>
    <div class="archive-tools">
      <label class="compact-toggle"><input type="checkbox">コンパクト表示</label>
      {'<a href="/random">ランダムに振り返る</a>' if total_count and not filtered else ''}
    </div>
    <section class="cards" aria-labelledby="entries-heading">{cards}</section>
    {pagination}
    """
    conn.close()
    filters = [f"{label}: {first(params, key).strip()}" for key, label in (
        ("q", "キーワード"), ("artist", "演者"), ("venue", "会場"),
        ("from", "開始日"), ("to", "終了日"),
    ) if first(params, key).strip()]
    description = f"{' / '.join(filters)}。{total_count:,}件のライブ記録。" if filtered else APP_DESCRIPTION
    return response_html(start_response, layout(
        "ライブ記録の検索結果" if filtered else "ライブ記録", body, environ,
        description=description, canonical_path=query_path(params, page),
    ))


def stats_entries_url(period, **filters):
    params = {key: period[key] for key in ("from", "to") if period[key]}
    params.update(filters)
    return "/?" + urlencode(params) if params else "/"


def stats_bucket_period(key, period):
    if len(key) == 4:
        start, end = f"{key}-01-01", f"{key}-12-31"
    else:
        year, month = map(int, key.split("-"))
        start, end = f"{key}-01", f"{key}-{monthrange(year, month)[1]:02d}"
    return stats_period(date_from=max(start, period["from"] or start),
                        date_to=min(end, period["to"] or end))


def stats_period_url(period):
    start, end = period["from"], period["to"]
    if start and end and start[4:] == "-01-01" and end == start[:4] + "-12-31":
        return "/stats?" + urlencode({"year": start[:4]})
    query = urlencode({key: period[key] for key in ("from", "to") if period[key]})
    return "/stats" + (f"?{query}" if query else "")


def render_stats_chart(rows, label, links=None):
    width, height = (max(460, len(rows) * 56 + 56) if links else max(320, len(rows) * 32 + 44)), 224
    left, top, bottom = 40, 26, 174
    slot = (width - left - 12) / max(1, len(rows))
    maximum = max((row["count"] for row in rows), default=0)
    step = max(1, (maximum + 3) // 4)
    axis_max = max(step, ((maximum + step - 1) // step) * step)
    elements = []
    for count in range(0, axis_max + 1, step):
        y = bottom - (bottom - top) * count / axis_max
        elements.append(f'<path class="chart-grid" d="M{left} {y:.1f}H{width - 12}"/>')
        elements.append(f'<text class="chart-axis" x="{left - 10}" y="{y + 4:.1f}" text-anchor="end">{count}</text>')
    for index, row in enumerate(rows):
        x = left + slot * (index + .5)
        bar_height = (bottom - top) * row["count"] / axis_max
        caption = f'{row["label"]}: {row["count"]:,}件'
        bar = f'''<title>{esc(caption)}</title>
          <rect class="chart-bar{' chart-bar-empty' if not row['count'] else ''}" x="{x - slot * .26:.1f}" y="{bottom - max(2, bar_height):.1f}" width="{slot * .52:.1f}" height="{max(2, bar_height):.1f}" rx="4"/>
          <text class="chart-value" x="{x:.1f}" y="{bottom - bar_height - 8:.1f}" text-anchor="middle">{row['count']}</text>
          <text class="chart-axis" x="{x:.1f}" y="{bottom + 24}" text-anchor="middle">{esc(row['label'])}</text>'''
        elements.append(f'<a href="{esc(links[index])}" aria-label="{esc(caption)}、この期間を集計">{bar}</a>' if links else f'<g>{bar}</g>')
    table_rows = "".join(f'<tr><th scope="row">{esc(row["label"])}</th><td>{row["count"]:,}件</td></tr>' for row in rows)
    return f'''<div class="chart-scroll" tabindex="0" role="region" aria-label="{esc(label)}のグラフ（横にスクロールできます）">
      <svg class="stats-chart" viewBox="0 0 {width} {height}" style="min-width:{width}px" role="{'group' if links else 'img'}" aria-label="{esc(label)}"><title>{esc(label)}</title>{''.join(elements)}</svg>
    </div><details class="chart-data"><summary>数値を表で見る</summary>
      <table class="stats-table"><caption>{esc(label)}</caption><thead><tr><th scope="col">期間・曜日</th><th scope="col">ライブ数</th></tr></thead><tbody>{table_rows}</tbody></table></details>'''


def render_stats_ranking(rows, period, kind):
    maximum = max((row["count"] for row in rows), default=1)
    items = []
    for row in rows[:10]:
        href = stats_entries_url(period, **{kind: row["name"]})
        items.append(f'''<li><a href="{esc(href)}" class="ranking-row">
          <span class="ranking-main"><span class="ranking-name">{esc(row['name'])}</span>
            <span class="ranking-track" aria-hidden="true"><span style="width:{row['count'] / maximum * 100:.2f}%"></span></span>
          </span><span class="ranking-count">{row['count']:,}<small>{'回' if kind == 'artist' else '件'}</small></span>
        </a></li>''')
    return '<ol class="stats-ranking">' + "".join(items) + '</ol>' if items else '<p class="muted">演者の記録がありません。</p>'


def render_stats_heatmap(data, period):
    buckets = data["buckets"]
    artists = data["artists"][:8]
    maximum = max((artist[data["grain"]][bucket["key"]] for artist in artists for bucket in buckets), default=1) or 1
    headings = "".join(f'<th scope="col">{esc(bucket["label"])}</th>' for bucket in buckets)
    rows = []
    for artist in artists:
        cells = []
        for bucket in buckets:
            count = artist[data["grain"]][bucket["key"]]
            level = min(4, max(1, (count * 4 + maximum - 1) // maximum)) if count else 0
            href = stats_entries_url(stats_bucket_period(bucket["key"], period), artist=artist["name"])
            caption = f'{artist["name"]} / {bucket["label"]}: {count}回'
            cells.append(f'<td><a class="heat-cell heat-level-{level}" href="{esc(href)}" title="{esc(caption)}" aria-label="{esc(caption)}">{count if count else "–"}</a></td>')
        rows.append(f'<tr><th scope="row"><a href="{esc(stats_entries_url(period, artist=artist["name"]))}">{esc(artist["name"])}</a></th>{"".join(cells)}</tr>')
    return f'''<div class="heatmap-scroll" tabindex="0" role="region" aria-label="アーティストと時期の表（横にスクロールできます）">
      <table class="stats-heatmap"><caption>よく見た上位8組の{'月別' if data['grain'] == 'months' else '年別'}観覧回数</caption>
        <thead><tr><th scope="col">アーティスト</th>{headings}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>
      <div class="heatmap-legend"><span>少ない</span>{''.join(f'<span class="heat-cell heat-level-{level}" aria-hidden="true"></span>' for level in range(5))}<span>多い</span></div>'''


def page_stats(environ, start_response):
    if not can_view(environ):
        return redirect(start_response, "/login")
    params = parse_query(environ)
    try:
        period = stats_period(first(params, "year"), first(params, "from"), first(params, "to"))
    except ValueError as error:
        body = f'''<section class="single-column"><h1>集計期間を確認してください</h1>
          <p>{esc(str(error))}</p><a class="button-link secondary-button" href="/stats">Stats に戻る</a></section>'''
        return response_html(start_response, layout("Stats", body, environ), "400 Bad Request")
    conn = get_db()
    try:
        data = load_stats(conn, period)
    finally:
        conn.close()
    description = (f"{period['label']}のライブ記録 {data['entries']:,}件。"
                   f"見たアーティスト {len(data['artists']):,}組、訪れた会場 {len(data['venues']):,}か所。"
                   "ライブの足跡を数字で振り返る。")
    page_title = f"Stats · {period['label']}"
    years = sorted(set(data["years"] + ([period["year"]] if period["year"] else [])), reverse=True)
    year_options = '<option value="">全期間</option>' + "".join(
        f'<option value="{esc(year)}"{" selected" if year == period["year"] else ""}>{esc(year)}年</option>' for year in years
    )
    custom = not period["year"]
    body = f'''<section class="hero stats-hero"><p class="eyebrow">YOUR LIVE IN NUMBERS</p>
      <h1>Stats <span>ライブの足跡</span></h1><p class="muted">よく見た演者、通った会場、夢中になった時期。数字から記憶をたどる。</p></section>
    <section class="stats-filters" aria-label="集計期間を選ぶ">
      <form method="get" action="/stats" class="stats-year-form">
        <label for="stats-year">年で振り返る</label><div><select id="stats-year" name="year">{year_options}</select><button type="submit">表示</button></div>
      </form><span class="stats-filter-divider">または</span>
      <form method="get" action="/stats" class="stats-range-form">
        <label>開始日<input type="date" name="from" value="{esc(period['from'] if custom else '')}"></label>
        <label>終了日<input type="date" name="to" value="{esc(period['to'] if custom else '')}"></label>
        <button type="submit" class="secondary-button">この期間を集計</button>
      </form>
    </section>
    <div class="results-heading"><h2>{esc(period['label'])}</h2>
      <div class="stats-period-actions"><a href="{esc(stats_entries_url(period))}">この期間の記録を見る{icon('arrow')}</a>{'<a href="/stats">全期間に戻す</a>' if period['from'] or period['to'] else ''}</div>
    </div>'''
    if not data["entries"]:
        action = '<a class="button-link secondary-button" href="/stats">全期間を見る</a>' if data["years"] else (
            f'<a class="button-link" href="/entries/new">{icon("plus")}記録を追加</a>' if is_authenticated(environ) else ""
        )
        body += f'''<div class="empty-state"><span class="empty-icon">{icon('chart')}</span>
          <h2>{'この期間の記録がありません' if data['years'] else 'ライブの記録から、足跡が見えてきます'}</h2>
          <p class="muted">{'年や日付を変えて振り返ってみてください。' if data['years'] else '記録を追加すると、演者や会場のランキング、時期ごとのグラフが表示されます。'}</p>{action}</div>'''
        return response_html(start_response, layout(
            page_title, body, environ, description=description, canonical_path=stats_period_url(period),
        ))
    metrics = [
        ("ライブ記録", data["entries"], "件", f'{data["first_date"]} 〜 {data["last_date"]}'),
        ("見たアーティスト", len(data["artists"]), "組", f'延べ {data["appearances"]:,} 回の観覧'),
        ("訪れた会場", len(data["venues"]), "か所", "この期間に訪れた会場の種類"),
        ("ライブに行った日", data["days"], "日", f'1記録あたり平均 {data["appearances"] / data["entries"]:.1f} 組'),
    ]
    metric_html = "".join(f'''<div class="stats-metric"><p>{label}</p><div>{count:,}<span>{unit}</span></div><small>{esc(hint)}</small></div>''' for label, count, unit, hint in metrics)
    links = [stats_period_url(stats_bucket_period(bucket["key"], period)) for bucket in data["buckets"]]
    artist_total = len(data["artists"])
    new_percent = data["new_artists"] / artist_total * 100 if artist_total else 0
    top_artist = data["artists"][0] if artist_total else None
    top_artist_html = f'''<a href="{esc(stats_entries_url(period, artist=top_artist['name']))}">{esc(top_artist['name'])}</a><span>{top_artist['count']:,}回</span>''' if top_artist else '演者の記録がありません'
    annual_rows = []
    for year_data in data["annual"]:
        year_period = stats_bucket_period(year_data["year"], period)
        top = "".join(f'''<a class="annual-artist" href="{esc(stats_entries_url(year_period, artist=artist['name']))}">{esc(artist['name'])}<span>{artist['count']}回</span></a>''' for artist in year_data["top"])
        annual_rows.append(f'''<tr><th scope="row"><a href="{esc(stats_period_url(year_period))}">{year_data['year']}年</a></th><td>{year_data['count']:,}件</td><td>{year_data['artist_count']:,}組</td><td><div class="annual-artists">{top or '–'}</div></td></tr>''')
    body += f'''<section class="stats-metrics" aria-label="期間の集計">{metric_html}</section>
    <div class="stats-grid">
      <section class="stats-panel stats-full"><div class="stats-panel-heading"><div><p class="eyebrow">LIVE FREQUENCY</p><h2>ライブ数の推移</h2></div><span class="stats-badge">{'月ごと' if data['grain'] == 'months' else '年ごと'}</span></div>
        <p class="hint">棒を選ぶと、その期間を詳しく集計できます。</p>
        {render_stats_chart(data['buckets'], 'ライブ数の推移', links)}</section>
      <section class="stats-panel"><div class="stats-panel-heading"><div><p class="eyebrow">FAVORITE ARTISTS</p><h2>よく見たアーティスト</h2></div><span class="stats-badge">上位10組</span></div>
        <p class="hint">名前を選ぶと、この期間の出演記録へ。</p>{render_stats_ranking(data['artists'], period, 'artist')}</section>
      <section class="stats-panel"><div class="stats-panel-heading"><div><p class="eyebrow">FAMILIAR PLACES</p><h2>よく行った会場</h2></div><span class="stats-badge">上位10か所</span></div>
        <p class="hint">会場を選ぶと、この期間のライブ記録へ。</p>{render_stats_ranking(data['venues'], period, 'venue')}</section>
      <section class="stats-panel stats-full"><div class="stats-panel-heading"><div><p class="eyebrow">ARTISTS OVER TIME</p><h2>この時期、誰を見ていた？</h2></div><span class="stats-badge">上位8組</span></div>
        <p class="hint">色が濃いほど観覧回数が多い時期。各マスから、その演者の記録をたどれます。</p>{render_stats_heatmap(data, period)}</section>
      <section class="stats-panel"><p class="eyebrow">SEASONAL RHYTHM</p><h2>何月によく行く？</h2>
        <p class="hint">選択した期間のライブ数を、1月〜12月ごとに合計。</p>{render_stats_chart(data['seasons'], '月ごとのライブ数')}</section>
      <section class="stats-panel"><p class="eyebrow">WEEKLY RHYTHM</p><h2>何曜日によく行く？</h2>
        <p class="hint">ライブの開催曜日ごとに集計。</p>{render_stats_chart(data['weekdays'], '曜日ごとのライブ数')}</section>
      <section class="stats-panel"><p class="eyebrow">NEW ENCOUNTERS</p><h2>初めての出会いと再会</h2>
        <div class="stats-discovery"><div class="stats-donut" style="--new-share:{new_percent:.2f}%" role="img" aria-label="初めて見た演者 {data['new_artists']}組、以前にも見た演者 {data['known_artists']}組"><div><strong>{artist_total:,}</strong><span>アーティスト</span></div></div>
          <dl class="stats-legend"><div><dt><i class="legend-new" aria-hidden="true"></i>初めて見た演者</dt><dd>{data['new_artists']:,}<small>組</small></dd></div><div><dt><i class="legend-known" aria-hidden="true"></i>以前にも見た演者</dt><dd>{data['known_artists']:,}<small>組</small></dd></div></dl></div>
        <p class="hint">初めて見たかどうかは、全記録で最初の観覧日がこの期間内かで判定します。</p></section>
      <section class="stats-panel stats-highlights"><p class="eyebrow">A CLOSER LOOK</p><h2>この期間のハイライト</h2>
        <dl><div><dt>いちばん見たアーティスト</dt><dd>{top_artist_html}</dd></div>
          <div><dt>2回以上見たアーティスト</dt><dd><strong>{data['repeat_artists']:,}</strong><span>組 / {artist_total:,}組</span></dd></div>
          <div><dt>ライブがいちばん多かった月</dt><dd><a href="{esc(stats_period_url(stats_bucket_period(data['peak_month']['key'], period)))}">{esc(data['peak_month']['key'])}</a><span>{data['peak_month']['count']:,}件</span></dd></div></dl></section>
      <section class="stats-panel stats-full"><p class="eyebrow">YEAR BY YEAR</p><h2>年ごとの振り返り</h2><p class="hint">選択した期間内の記録から、各年の上位3組を表示。年を選ぶと、その年の集計へ。</p>
        <div class="stats-table-scroll" tabindex="0" role="region" aria-label="年ごとの集計表（横にスクロールできます）"><table class="stats-table annual-table"><caption>年ごとのライブ数とよく見た演者</caption>
          <thead><tr><th scope="col">年</th><th scope="col">ライブ数</th><th scope="col">演者数</th><th scope="col">よく見たアーティスト</th></tr></thead><tbody>{''.join(annual_rows)}</tbody></table></div></section>
    </div><p class="stats-footnote">集計は保存された記録が対象です。ライブ数は1記録につき1件、演者の観覧回数は1記録・1演者につき1回。同日の複数記録も個別に数え、手動指定の通算回数は集計に加算しません。</p>'''
    return response_html(start_response, layout(
        page_title, body, environ, description=description, canonical_path=stats_period_url(period),
    ))


def page_login(environ, start_response, error=""):
    password_notice = ""
    error_block = f'<div class="flash error" role="alert">{esc(error)}</div>' if error else ""
    disabled = ""
    if not ADMIN_PASSWORD:
        password_notice = '<p class="flash error">LIVE_JOURNAL_PASSWORD が未設定のためログインできません。</p>'
        disabled = " disabled"
    body = f"""
    <section class="single-column login-panel">
      <span class="login-mark">{icon('journal')}</span>
      <p class="eyebrow">WELCOME BACK</p>
      <h1>ログイン</h1>
      <p class="muted">ライブの記憶を、少しずつ。</p>
      {password_notice}
      {error_block}
      <form method="post" action="/login" class="entry-form compact">
        <label>ユーザー名
          <input type="text" name="username" value="{esc(ADMIN_USER)}" autocomplete="username" required>
        </label>
        <label>パスワード
          <input type="password" name="password" autocomplete="current-password" required>
        </label>
        <button type="submit"{disabled}>ログイン{icon('arrow')}</button>
      </form>
    </section>
    """
    return response_html(start_response, layout("Login", body, environ))


def handle_login(environ, start_response):
    conn = get_db()
    try:
        retry_after = reserve_attempt(conn, environ.get("REMOTE_ADDR", ""))
    finally:
        conn.close()
    if retry_after:
        return response_html(start_response, "<h1>ログイン試行が多すぎます。時間をおいて再試行してください。</h1>",
                             "429 Too Many Requests", [("Retry-After", str(retry_after))])
    params = parse_body(environ)
    username = first(params, "username")
    password = first(params, "password")
    if ADMIN_PASSWORD and hmac.compare_digest(username, ADMIN_USER) and hmac.compare_digest(password, ADMIN_PASSWORD):
        cookie = session_cookie("live_journal_session", sign_session(username), environ)
        return redirect(start_response, "/", [("Set-Cookie", cookie.output(header="").strip())])
    return page_login(environ, start_response, "ログインに失敗しました。")


def handle_logout(environ, start_response):
    params = parse_body(environ)
    if is_authenticated(environ) and not verify_csrf(environ, params):
        return response_forbidden(start_response)
    conn = get_db()
    try:
        session_store.revoke(conn, session_cookie_value(environ))
    finally:
        conn.close()
    cookie = session_cookie("live_journal_session", "", environ)
    cookie["live_journal_session"]["expires"] = "Thu, 01 Jan 1970 00:00:00 GMT"
    return redirect(start_response, "/login", [("Set-Cookie", cookie.output(header="").strip())])


def require_auth(environ, start_response):
    if not is_authenticated(environ):
        redirect(start_response, "/login")
        return False
    return True


def link_source_values(params):
    return {
        "kind": first(params, "kind", "blog"),
        "name": first(params, "name"),
        "feed_url": first(params, "feed_url"),
        "account_url": first(params, "account_url"),
        "flickr_user_id": first(params, "flickr_user_id"),
        "enabled": "1" if first(params, "enabled") == "1" else "0",
    }


def validate_link_source(values):
    errors = []
    if values["kind"] not in ("blog", "flickr"):
        errors.append("リンク元の種類が不正です。")
    if not values["name"].strip():
        errors.append("表示名を入力してください。")
    if values["kind"] == "blog":
        if not values["feed_url"].strip():
            errors.append("ブログの RSS/Atom URL を入力してください。")
        elif not url_ok(values["feed_url"].strip()):
            errors.append("フィード URL は http/https の URL を入力してください。")
    if values["kind"] == "flickr":
        if values["account_url"].strip() and not url_ok(values["account_url"].strip()):
            errors.append("Flickr アカウント URL は http/https の URL を入力してください。")
        if not values["account_url"].strip() and not values["flickr_user_id"].strip():
            errors.append("Flickr アカウント URL またはユーザー ID を入力してください。")
    return errors


def render_link_source_fields(values):
    kind = values.get("kind", "blog")
    enabled = " checked" if values.get("enabled", "1") == "1" else ""
    return f"""
      <label>種類
        <select name="kind" data-source-kind-select>
          <option value="blog"{' selected' if kind == 'blog' else ''}>ブログ RSS/Atom</option>
          <option value="flickr"{' selected' if kind == 'flickr' else ''}>Flickr アルバム</option>
        </select>
      </label>
      <label>表示名
        <input name="name" value="{esc(values.get('name', ''))}" placeholder="個人ブログ">
      </label>
      <div class="source-field-group" data-source-kind-group="blog">
        <label>ブログの RSS/Atom URL
          <input type="url" name="feed_url" value="{esc(values.get('feed_url', ''))}" placeholder="https://example.com/feed">
        </label>
        <p class="hint">ブログ記事タイトルは「イベント名@会場名」の形式で照合します。</p>
      </div>
      <div class="source-field-group" data-source-kind-group="flickr">
        <label>Flickr アカウント URL
          <input type="url" name="account_url" value="{esc(values.get('account_url', ''))}" placeholder="https://www.flickr.com/photos/example/">
        </label>
        <label>Flickr ユーザー ID（NSID、任意）
          <input name="flickr_user_id" value="{esc(values.get('flickr_user_id', ''))}" placeholder="未入力なら API で解決">
        </label>
        <p class="hint">アルバムタイトルは「yyyy/MM/dd イベント名@会場名」の形式で照合します。</p>
      </div>
      <label class="checkbox-label"><input type="checkbox" name="enabled" value="1"{enabled}> 有効</label>
    """


def render_flickr_api_key_form(environ, configured):
    status = "設定済み" if configured else "未設定"
    return f"""
    <section class="source-card api-key-card">
      <h2>Flickr API key</h2>
      <p>現在の状態: <strong>{status}</strong>。この key はすべての Flickr リンク元で共有します。</p>
      <p class="external-help">API key は <a href="https://www.flickr.com/services/apps/" target="_blank" rel="noopener noreferrer">Flickr App Garden でアプリを作成して取得</a>します。</p>
      <ol class="help-list">
        <li>Flickr にログインして App Garden を開く</li>
        <li>アプリを作成し、表示された API key をコピーする</li>
        <li>下の欄に貼り付けて保存する</li>
      </ol>
      <p class="hint">入力欄は既存の key を表示しません。空欄で保存すると現在値を維持します。</p>
      <form method="post" action="/settings/flickr-api-key" class="entry-form">
        {csrf_input(environ)}
        <label>API key
          <input type="password" name="flickr_api_key" value="" autocomplete="new-password" placeholder="Flickr App Garden で取得した API key">
        </label>
        <label class="checkbox-label"><input type="checkbox" name="clear_flickr_api_key" value="1"> 保存済みの API key を削除する</label>
        <button type="submit">API key を保存</button>
      </form>
    </section>
    """


def page_link_settings(environ, start_response, values=None, errors=None):
    if not require_auth(environ, start_response):
        return [b""]
    conn = get_db()
    sources = conn.execute("SELECT * FROM link_sources ORDER BY kind, name, id").fetchall()
    flickr_key_configured = bool(get_app_setting(conn, "flickr_api_key"))
    lastfm_user = get_app_setting(conn, "lastfm_user")
    flickr_user = get_app_setting(conn, "flickr_user")
    conn.close()
    errors = errors or []
    error_block = ""
    if errors:
        error_block = '<div class="flash error" role="alert"><ul>' + "".join(f"<li>{esc(error)}</li>" for error in errors) + "</ul></div>"
    source_blocks = []
    for source in sources:
        source_values = dict(source)
        source_values["enabled"] = "1" if source["enabled"] else "0"
        last_status = "未取得"
        if source["last_fetched_at"]:
            last_status = f"最終取得: {esc(source['last_fetched_at'])}"
        if source["last_error"]:
            last_status += f" / <span class=\"source-error\">{esc(source['last_error'])}</span>"
        source_blocks.append(
            f"""
            <section class="source-card">
              <form method="post" action="/settings/links/{source['id']}" class="entry-form">
                {csrf_input(environ)}
                {render_link_source_fields(source_values)}
                <div class="actions"><button type="submit">設定を更新</button></div>
              </form>
              <p class="source-status">{last_status}</p>
              <div class="actions">
                <form method="post" action="/settings/links/{source['id']}/refresh" class="inline-form">{csrf_input(environ)}<button type="submit" class="secondary-button">今すぐ更新</button></form>
                <form method="post" action="/settings/links/{source['id']}/delete" class="inline-form" onsubmit="return confirm('このリンク元を削除しますか?');">{csrf_input(environ)}<button type="submit" class="danger">削除</button></form>
              </div>
            </section>
            """
        )
    new_values = values or {"kind": "blog", "name": "", "feed_url": "", "account_url": "", "flickr_user_id": "", "enabled": "1"}
    query = parse_query(environ)
    message = first(query, "message")
    body = f"""
    <section class="single-column">
      <p class="eyebrow">LINK SOURCES</p>
      <h1>リンク元設定</h1>
      <p class="muted">ブログや Flickr を登録すると、記録の追加・編集画面でまとめて同期できます。</p>
      {error_block}
      <section class="source-card">
        <h2>アーティストページの外部リンク</h2>
        <p class="hint">自分のアカウントを設定すると、各アーティストの scrobble 履歴と写真タグへのリンクを表示します。</p>
        <form method="post" action="/settings/artist-links" class="entry-form">
          {csrf_input(environ)}
          <label>Last.fm ユーザー名
            <input name="lastfm_user" value="{esc(lastfm_user)}" placeholder="例: username">
          </label>
          <label>Flickr アカウント名またはユーザー ID（NSID）
            <input name="flickr_user" value="{esc(flickr_user)}" placeholder="例: username または 12345678@N00">
          </label>
          <p class="hint">URL ではなくアカウント名を入力してください。Flickr が空欄の場合は、有効な Flickr リンク元のアカウントを使用します。Last.fm が空欄の場合はリンクを表示しません。</p>
          <button type="submit">外部リンク設定を保存</button>
        </form>
      </section>
      {render_flickr_api_key_form(environ, flickr_key_configured)}
      {''.join(source_blocks) or '<p class="muted">リンク元はまだ登録されていません。</p>'}
      <section class="source-card">
        <h2>リンク元を追加</h2>
        <form method="post" action="/settings/links" class="entry-form">
          {csrf_input(environ)}
          {render_link_source_fields(new_values)}
          <button type="submit">追加</button>
        </form>
      </section>
      <p class="hint">Flickr のアルバム取得には上の API key が必要です。ユーザー ID（NSID）が不明な場合はアカウント URL から解決します。</p>
    </section>
    <script>
      (() => {{
        const updateSourceFields = (select) => {{
          const form = select.closest('form');
          if (!form) return;
          form.querySelectorAll('[data-source-kind-group]').forEach((group) => {{
            group.hidden = group.dataset.sourceKindGroup !== select.value;
          }});
        }};
        document.querySelectorAll('[data-source-kind-select]').forEach((select) => {{
          updateSourceFields(select);
          select.addEventListener('change', () => updateSourceFields(select));
        }});
      }})();
    </script>
    """
    return response_html(start_response, layout("Link Sources", body, environ, message))


def handle_update_artist_links(environ, start_response):
    if not require_auth(environ, start_response):
        return [b""]
    params = parse_body(environ)
    if not verify_csrf(environ, params):
        return response_forbidden(start_response)
    values = {key: first(params, key).strip() for key in ("lastfm_user", "flickr_user")}
    if any(value and (value in (".", "..") or re.search(r"[\s/?#]", value) or ":" in value) for value in values.values()):
        return response_html(start_response, layout("Link Sources", '<p>アカウント名を入力してください。URL や空白は使用できません。</p><a href="/settings/links">設定に戻る</a>', environ), "400 Bad Request")
    conn = get_db()
    for key, value in values.items():
        set_app_setting(conn, key, value)
    conn.commit()
    conn.close()
    return redirect(start_response, "/settings/links?message=" + quote("アーティストページの外部リンク設定を保存しました。"))


def handle_update_flickr_api_key(environ, start_response):
    if not require_auth(environ, start_response):
        return [b""]
    params = parse_body(environ)
    if not verify_csrf(environ, params):
        return response_forbidden(start_response)
    conn = get_db()
    if first(params, "clear_flickr_api_key") == "1":
        delete_app_setting(conn, "flickr_api_key")
        message = "Flickr API key を削除しました。"
    elif first(params, "flickr_api_key").strip():
        set_app_setting(conn, "flickr_api_key", first(params, "flickr_api_key").strip())
        message = "Flickr API key を保存しました。"
    else:
        message = "Flickr API key は変更していません。"
    conn.commit()
    conn.close()
    return redirect(start_response, "/settings/links?message=" + quote(message))


def save_link_source(conn, values, source_id=None):
    if source_id is None:
        cur = conn.execute(
            """
            INSERT INTO link_sources(kind, name, feed_url, account_url, flickr_user_id, enabled, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (values["kind"], values["name"].strip(), values["feed_url"].strip(), values["account_url"].strip(), values["flickr_user_id"].strip(), int(values["enabled"] == "1")),
        )
        source_id = cur.lastrowid
    else:
        conn.execute(
            "UPDATE entry_links SET source_candidate_id = NULL WHERE source_candidate_id IN (SELECT id FROM link_candidates WHERE source_id = ?)",
            (source_id,),
        )
        conn.execute("DELETE FROM link_candidates WHERE source_id = ?", (source_id,))
        conn.execute(
            """
            UPDATE link_sources
            SET kind = ?, name = ?, feed_url = ?, account_url = ?, flickr_user_id = ?, enabled = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (values["kind"], values["name"].strip(), values["feed_url"].strip(), values["account_url"].strip(), values["flickr_user_id"].strip(), int(values["enabled"] == "1"), source_id),
        )
    conn.commit()
    return source_id


def handle_create_link_source(environ, start_response):
    if not require_auth(environ, start_response):
        return [b""]
    params = parse_body(environ)
    if not verify_csrf(environ, params):
        return response_forbidden(start_response)
    values = link_source_values(params)
    errors = validate_link_source(values)
    if errors:
        return page_link_settings(environ, start_response, values, errors)
    conn = get_db()
    save_link_source(conn, values)
    conn.close()
    return redirect(start_response, "/settings/links?message=" + quote("リンク元を追加しました。"))


def handle_update_link_source(environ, start_response, source_id):
    if not require_auth(environ, start_response):
        return [b""]
    params = parse_body(environ)
    if not verify_csrf(environ, params):
        return response_forbidden(start_response)
    values = link_source_values(params)
    errors = validate_link_source(values)
    if errors:
        return page_link_settings(environ, start_response, values, errors)
    conn = get_db()
    if conn.execute("SELECT id FROM link_sources WHERE id = ?", (source_id,)).fetchone() is None:
        conn.close()
        return response_not_found(start_response)
    save_link_source(conn, values, source_id)
    conn.close()
    return redirect(start_response, "/settings/links?message=" + quote("リンク元を更新しました。"))


def handle_refresh_link_source(environ, start_response, source_id):
    if not require_auth(environ, start_response):
        return [b""]
    params = parse_body(environ)
    if not verify_csrf(environ, params):
        return response_forbidden(start_response)
    conn = get_db()
    success, message = refresh_link_source(conn, source_id)
    conn.close()
    return redirect(start_response, "/settings/links?message=" + quote(message))


def handle_delete_link_source(environ, start_response, source_id):
    if not require_auth(environ, start_response):
        return [b""]
    params = parse_body(environ)
    if not verify_csrf(environ, params):
        return response_forbidden(start_response)
    conn = get_db()
    conn.execute("UPDATE entry_links SET source_candidate_id = NULL WHERE source_candidate_id IN (SELECT id FROM link_candidates WHERE source_id = ?)", (source_id,))
    conn.execute("DELETE FROM link_sources WHERE id = ?", (source_id,))
    conn.commit()
    conn.close()
    return redirect(start_response, "/settings/links?message=" + quote("リンク元を削除しました。"))


def handle_link_candidate_api(environ, start_response):
    if not is_authenticated(environ):
        return response_json(start_response, {"error": "認証が必要です。"}, "403 Forbidden")
    refresh = environ["REQUEST_METHOD"] == "POST"
    params = parse_body(environ) if refresh else parse_query(environ)
    if refresh and not verify_csrf(environ, params):
        return response_json(start_response, {"error": "認証情報を確認できません。"}, "403 Forbidden")
    conn = get_db()
    result = {}
    try:
        if refresh:
            sources = conn.execute("SELECT id, name FROM link_sources WHERE enabled = 1 ORDER BY id").fetchall()
            failed = []
            for source in sources:
                success, _ = refresh_link_source(conn, source["id"])
                if not success:
                    failed.append(source["name"])
            result.update(source_count=len(sources), failed=failed)
        result["candidates"] = link_candidate_matches(
            conn, first(params, "event_date"), first(params, "title"), first(params, "venue")
        )
    finally:
        conn.close()
    return response_json(start_response, result)


def page_new_entry(environ, start_response, values=None, errors=None):
    if not require_auth(environ, start_response):
        return [b""]
    conn = get_db()
    options = name_options(conn)
    copy_id = first(parse_query(environ), "copy")
    if values is None and copy_id.isdecimal() and len(copy_id) <= 18:
        source = load_entry_form_values(conn, int(copy_id))
        if source:
            values = collect_form_values({"title": [source["title"]], "venue": [source["venue"]],
                                          "artists": source["artists"]})
    conn.close()
    values = values or {
        "event_date": "",
        "title": "",
        "venue": "",
        "notes": "",
        "artists": [""],
        "artist_seen_counts": [""],
        "purchase_names": [""],
        "purchase_urls": [""],
        "purchase_notes": [""],
        "link_labels": [""],
        "link_titles": [""],
        "link_urls": [""],
        "link_candidate_ids": [""],
    }
    body = f"""
    <section class="single-column">
      <a class="back-link" href="/">{icon('arrow')}記録一覧に戻る</a>
      <p class="eyebrow">NEW ENTRY</p>
      <h1>新規記録</h1>
      {options}
      {render_entry_form(values, "/entries", "保存", environ, errors)}
    </section>
    """
    return response_html(start_response, layout(
        "New Entry", body, environ,
        flash_message="保存しました。" if not errors and first(parse_query(environ), "saved") == "1" else "",
    ))


def handle_create_entry(environ, start_response):
    if not require_auth(environ, start_response):
        return [b""]
    params = parse_body(environ)
    if not verify_csrf(environ, params):
        return response_forbidden(start_response)
    values = collect_form_values(params)
    errors = validate_entry_form(values)
    if errors:
        return page_new_entry(environ, start_response, values, errors)
    conn = get_db()
    entry_id = save_entry(conn, values)
    conn.close()
    if first(params, "again") == "1":
        return redirect(start_response, "/entries/new?saved=1")
    return redirect(start_response, f"/entries/{entry_id}")


def page_entry_detail(environ, start_response, entry_id):
    if not can_view(environ):
        return redirect(start_response, "/login")
    conn = get_db()
    loaded = load_entry(conn, entry_id)
    neighbors = conn.execute("""
        SELECT * FROM (
            SELECT id, lag(id) OVER timeline AS older, lead(id) OVER timeline AS newer
            FROM entries WINDOW timeline AS (ORDER BY event_date, created_at, id)
        ) WHERE id = ?
    """, (entry_id,)).fetchone()
    conn.close()
    if loaded is None:
        return response_not_found(start_response)
    navigation = "".join(
        f'<a href="/entries/{neighbors[key]}">{label}</a>'
        for key, label in (("older", "← 前のライブ"), ("newer", "次のライブ →")) if neighbors[key]
    )
    entry = loaded["entry"]
    artists = "".join(
        f"""
        <li>
          <a class="typed-link artist-link" href="/artists/{row['id']}/{url_path_segment(row['name'])}">{icon('mic')}{esc(row['name'])}</a>
          <span class="pill">{row['seen_count']}回目</span>
          {'<a href="' + esc(safe_external_url(row['lastfm_url'])) + '" target="_blank" rel="noreferrer">Last.fm</a>' if safe_external_url(row['lastfm_url']) else ''}
        </li>
        """
        for row in loaded["artists"]
    )
    purchases = "".join(
        f"<li>{esc(row['item_name'])} {'<a href=\"' + esc(safe_external_url(row['item_url'])) + '\" target=\"_blank\" rel=\"noreferrer\">link</a>' if safe_external_url(row['item_url']) else ''} {esc(row['notes'])}</li>"
        for row in loaded["purchases"]
    ) or "<li>なし</li>"
    links = "".join(
        f'<li>{esc(row["label"])}: <a href="{esc(safe_external_url(row["url"]))}" target="_blank" rel="noreferrer">{esc(row["title"] or safe_external_url(row["url"]))}</a></li>'
        for row in loaded["links"]
        if safe_external_url(row["url"])
    ) or "<li>なし</li>"
    actions = ""
    if is_authenticated(environ):
        actions = f"""
        <div class="actions">
          <a class="button-link" href="/entries/{entry['id']}/edit">編集</a>
          <a class="button-link secondary-button" href="/entries/new?copy={entry['id']}">複製して新規作成</a>
          <form method="post" action="/entries/{entry['id']}/delete" class="inline-form" data-event="{esc(entry['event_date'])} {esc(entry['title'] or entry['venue_name'])}" onsubmit="return confirm(this.dataset.event + ' を削除しますか？')">
            {csrf_input(environ)}
            <button type="submit" class="danger">削除</button>
          </form>
        </div>
        """
    body = f"""
    <article class="single-column entry-detail">
      <a class="back-link" href="/">{icon('arrow')}記録一覧に戻る</a>
      <h1>{esc(entry['title'] or '(untitled)')}</h1>
      <p class="meta-line">
        <span class="typed-link date-item">{icon('calendar')}{esc(entry['event_date'])}</span>
        <a class="typed-link venue-link" href="/venues/{url_path_segment(entry['venue_slug'])}">{icon('pin')}{esc(entry['venue_name'])}</a>
      </p>
      {actions}
      <section>
        <h2>演者</h2>
        <ul>{artists}</ul>
      </section>
      <section>
        <h2>購入物</h2>
        <ul>{purchases}</ul>
      </section>
      <section>
        <h2>リンク</h2>
        <ul>{links}</ul>
      </section>
      <section>
        <h2>メモ</h2>
        <pre class="note">{esc(entry['notes'] or '')}</pre>
      </section>
    <nav class="actions" aria-label="開催日順">{navigation}</nav>
    </article>
    """
    title = entry['title'] or 'ライブ記録'
    description = f"{entry['event_date']} / {entry['venue_name']}。"
    if loaded["artists"]:
        description += "出演: " + " / ".join(row["name"] for row in loaded["artists"]) + "。"
    description += "ライブを見た記録。"
    return response_html(start_response, layout(
        f"{entry['event_date']} {title} at {entry['venue_name']}", body, environ,
        description=description, canonical_path=f"/entries/{entry['id']}",
    ))


def page_edit_entry(environ, start_response, entry_id, values=None, errors=None):
    if not require_auth(environ, start_response):
        return [b""]
    conn = get_db()
    options = name_options(conn)
    entry_values = values or load_entry_form_values(conn, entry_id)
    conn.close()
    if entry_values is None:
        return response_not_found(start_response)
    body = f"""
    <section class="single-column">
      <a class="back-link" href="/">{icon('arrow')}記録一覧に戻る</a>
      <p class="eyebrow">EDIT ENTRY</p>
      <h1>記録を編集</h1>
      {options}
      {render_entry_form(entry_values, f"/entries/{entry_id}", "更新", environ, errors)}
    </section>
    """
    return response_html(start_response, layout("Edit Entry", body, environ))


def handle_update_entry(environ, start_response, entry_id):
    if not require_auth(environ, start_response):
        return [b""]
    params = parse_body(environ)
    if not verify_csrf(environ, params):
        return response_forbidden(start_response)
    values = collect_form_values(params)
    errors = validate_entry_form(values)
    if errors:
        return page_edit_entry(environ, start_response, entry_id, values, errors)
    conn = get_db()
    if load_entry(conn, entry_id) is None:
        conn.close()
        return response_not_found(start_response)
    save_entry(conn, values, entry_id)
    conn.close()
    return redirect(start_response, f"/entries/{entry_id}")


def handle_delete_entry(environ, start_response, entry_id):
    if not require_auth(environ, start_response):
        return [b""]
    params = parse_body(environ)
    if not verify_csrf(environ, params):
        return response_forbidden(start_response)
    conn = get_db()
    conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
    conn.commit()
    conn.close()
    return redirect(start_response, "/")


# 同じ編成の系列にある名義同士を共演者から除く。各行は互いに除外する名義の組。
ARTIST_LINEUPS = (
    ("秘密のコペカチータ", "秘密のコペカチータとザ・チャンス", "秘密のコペカチータとザ・チャンス大阪本店"),
)


def frequent_artists(conn, *, artist_id=None, venue_id=None):
    if artist_id is not None:
        artist = conn.execute("SELECT name FROM artists WHERE id = ?", (artist_id,)).fetchone()
        if artist is None:
            return ""
        name = artist["name"]
        excluded = {name}
        for lineup in ARTIST_LINEUPS:
            if name in lineup:
                excluded.update(lineup)
        placeholders = ", ".join("?" for _ in excluded)
        condition = f"""
            ea.entry_id IN (SELECT entry_id FROM entry_artists WHERE artist_id = ?)
            AND a.name NOT IN ({placeholders})
        """
        params = (artist_id, *excluded)
    else:
        condition = "ea.entry_id IN (SELECT id FROM entries WHERE venue_id = ?)"
        params = (venue_id,)
    rows = conn.execute(f"""
        SELECT a.id, a.name, count(*) AS total
        FROM entry_artists ea JOIN artists a ON a.id = ea.artist_id
        WHERE {condition}
        GROUP BY a.id ORDER BY total DESC, a.name LIMIT 5
    """, params)
    links = " ".join(
        f'<a href="/artists/{row["id"]}/{url_path_segment(row["name"])}">{esc(row["name"])} ({row["total"]}回)</a>'
        for row in rows
    )
    label = "同じライブで見た演者" if artist_id else "この会場でよく見た演者"
    return f'<details open><summary>{label}</summary><p class="meta-line">{links}</p></details>' if links else ""


def page_artist(environ, start_response, artist_ref):
    if not can_view(environ):
        return redirect(start_response, "/login")
    conn = get_db()
    if str(artist_ref).isdigit():
        artist = conn.execute("SELECT * FROM artists WHERE id = ?", (int(artist_ref),)).fetchone()
    else:
        artist = conn.execute("SELECT * FROM artists WHERE slug = ?", (artist_ref,)).fetchone()
    if artist is None:
        conn.close()
        return response_not_found(start_response)
    rows = conn.execute(
        """
        SELECT e.id, e.title, e.event_date, e.venue_id, v.name AS venue_name, v.slug AS venue_slug,
               ea.seen_count_override
        FROM entry_artists ea
        JOIN artists a ON a.id = ea.artist_id
        JOIN entries e ON e.id = ea.entry_id
        JOIN venues v ON v.id = e.venue_id
        WHERE a.id = ?
        ORDER BY e.event_date ASC, e.created_at ASC, e.id ASC
        """,
        (artist["id"],),
    ).fetchall()
    rows = [dict(row) for row in rows]
    count = 0
    for row in rows:
        count = row["seen_count_override"] or count + 1
        row["seen_count"] = count
    related = frequent_artists(conn, artist_id=artist["id"])
    external_links = artist_external_links(conn, artist["name"])
    conn.close()
    links_html = "".join(
        f'<a class="artist-external-link" href="{esc(url)}" '
        f'title="{esc(artist["name"] + " — " + label)}" '
        f'target="_blank" rel="noopener noreferrer">'
        f'<img src="/static/icons/{service}.svg" width="24" height="24" '
        f'alt="{esc(label)}" title="{esc(artist["name"] + " — " + label)}"></a>'
        for service, label, url in external_links
    )
    items = "".join(
        f"""
        <li class="timeline-item">
          <span class="typed-link date-item">{icon('calendar')}{esc(row['event_date'])}</span>
          <a class="typed-link event-link" href="/entries/{row['id']}">{esc(row['title'] or '(untitled)')}</a>
          <a class="typed-link venue-link" href="/venues/{url_path_segment(row['venue_slug'])}">{icon('pin')}{esc(row['venue_name'])}</a>
          <span class="pill">{row['seen_count']}回目</span>
        </li>
        """
        for row in rows
    ) or "<li>記録なし</li>"
    body = f"""
    <section class="single-column">
      <a class="back-link" href="/">{icon('arrow')}記録一覧に戻る</a>
      <p class="eyebrow">ARTIST HISTORY</p>
      <h1>{esc(artist['name'])}</h1>
      <p class="muted">観覧回数 {len(rows)} 回　{esc(rows[0]['event_date'] + ' 〜 ' + rows[-1]['event_date']) if rows else ''}</p>
      {related}
      {'<p class="meta-line">' + links_html + '</p>' if links_html else ''}
      <ul class="timeline-list">{items}</ul>
    </section>
    """
    return response_html(start_response, layout(
        artist["name"], body, environ,
        description=f"{artist['name']}を見たライブの記録。観覧回数 {len(rows):,}回。日付・会場とともに振り返る。",
        canonical_path=f"/artists/{artist['id']}/{url_path_segment(artist['name'])}",
    ))


def page_venue(environ, start_response, venue_ref):
    if not can_view(environ):
        return redirect(start_response, "/login")
    conn = get_db()
    if str(venue_ref).isdigit():
        venue = conn.execute("SELECT * FROM venues WHERE id = ?", (int(venue_ref),)).fetchone()
    else:
        venue = conn.execute("SELECT * FROM venues WHERE slug = ?", (venue_ref,)).fetchone()
    if venue is None:
        conn.close()
        return response_not_found(start_response)
    rows = conn.execute(
        """
        SELECT e.id, e.title, e.event_date, GROUP_CONCAT(a.name, ' / ') AS artists
        FROM entries e
        LEFT JOIN entry_artists ea ON ea.entry_id = e.id
        LEFT JOIN artists a ON a.id = ea.artist_id
        WHERE e.venue_id = ?
        GROUP BY e.id
        ORDER BY e.event_date DESC, e.created_at DESC, e.id DESC
        """,
        (venue["id"],),
    ).fetchall()
    related = frequent_artists(conn, venue_id=venue["id"])
    conn.close()
    items = "".join(
        f"""
        <li class="timeline-item">
          <span class="typed-link date-item">{icon('calendar')}{esc(row['event_date'])}</span>
          <a class="typed-link event-link" href="/entries/{row['id']}">{esc(row['title'] or '(untitled)')}</a>
          <span class="typed-link">{icon('mic')}{esc(row['artists'] or '')}</span>
        </li>
        """
        for row in rows
    ) or "<li>記録なし</li>"
    body = f"""
    <section class="single-column">
      <a class="back-link" href="/">{icon('arrow')}記録一覧に戻る</a>
      <p class="eyebrow">VENUE HISTORY</p>
      <h1>{esc(venue['name'])}</h1>
      <p class="muted">開催記録 {len(rows)} 件　{esc(rows[-1]['event_date'] + ' 〜 ' + rows[0]['event_date']) if rows else ''}</p>
      {related}
      <ul class="timeline-list">{items}</ul>
    </section>
    """
    return response_html(start_response, layout(
        venue["name"], body, environ,
        description=f"{venue['name']}で見たライブの記録 {len(rows):,}件。開催日・イベント・演者を振り返る。",
        canonical_path=f"/venues/{url_path_segment(venue['slug'])}",
    ))


def serve_static(start_response, path):
    static_root = os.path.realpath(os.path.join(BASE_DIR, "static"))
    relative = path[len("/static/"):]
    full = os.path.realpath(os.path.join(static_root, relative))
    if not full.startswith(static_root + os.sep) or not os.path.isfile(full):
        return response_not_found(start_response)
    content_type = {
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml",
    }.get(os.path.splitext(full)[1], "application/octet-stream")
    with open(full, "rb") as f:
        data = f.read()
    start_response("200 OK", [("Content-Type", content_type)])
    return [data]


def application(environ, start_response):
    try:
        return dispatch_request(environ, start_response)
    except InvalidRequestBody as error:
        return response_html(start_response, "<h1>" + error.status + "</h1>", error.status)


def dispatch_request(environ, start_response):
    path = environ.get("PATH_INFO", "")
    method = environ.get("REQUEST_METHOD", "GET")

    if path.startswith("/static/"):
        return serve_static(start_response, path)

    if path == "/login" and method == "GET":
        return page_login(environ, start_response)
    if path == "/login" and method == "POST":
        return handle_login(environ, start_response)
    if path == "/logout" and method == "POST":
        return handle_logout(environ, start_response)
    if path == "/" and method == "GET":
        return page_home(environ, start_response)
    if path == "/random" and method == "GET":
        if not can_view(environ):
            return redirect(start_response, "/login")
        conn = get_db()
        row = conn.execute("SELECT id FROM entries ORDER BY random() LIMIT 1").fetchone()
        conn.close()
        return redirect(start_response, f"/entries/{row['id']}" if row else "/")
    if path == "/stats" and method == "GET":
        return page_stats(environ, start_response)
    if path == "/entries/new" and method == "GET":
        return page_new_entry(environ, start_response)
    if path == "/entries" and method == "POST":
        return handle_create_entry(environ, start_response)
    if path == "/settings/links" and method == "GET":
        return page_link_settings(environ, start_response)
    if path == "/settings/links" and method == "POST":
        return handle_create_link_source(environ, start_response)
    if path == "/settings/flickr-api-key" and method == "POST":
        return handle_update_flickr_api_key(environ, start_response)
    if path == "/settings/artist-links" and method == "POST":
        return handle_update_artist_links(environ, start_response)
    if path == "/api/link-candidates" and method in ("GET", "POST"):
        return handle_link_candidate_api(environ, start_response)

    parts = [part for part in path.split("/") if part]
    if len(parts) == 2 and parts[0] == "entries" and method == "GET":
        try:
            return page_entry_detail(environ, start_response, int(parts[1]))
        except ValueError:
            return response_not_found(start_response)
    if len(parts) == 3 and parts[0] == "entries" and parts[2] == "edit" and method == "GET":
        try:
            return page_edit_entry(environ, start_response, int(parts[1]))
        except ValueError:
            return response_not_found(start_response)
    if len(parts) == 2 and parts[0] == "entries" and method == "POST":
        try:
            return handle_update_entry(environ, start_response, int(parts[1]))
        except ValueError:
            return response_not_found(start_response)
    if len(parts) == 3 and parts[0] == "entries" and parts[2] == "delete" and method == "POST":
        try:
            return handle_delete_entry(environ, start_response, int(parts[1]))
        except ValueError:
            return response_not_found(start_response)
    if len(parts) == 3 and parts[0] == "settings" and parts[1] == "links" and method == "POST":
        try:
            return handle_update_link_source(environ, start_response, int(parts[2]))
        except ValueError:
            return response_not_found(start_response)
    if len(parts) == 4 and parts[0] == "settings" and parts[1] == "links" and parts[3] == "refresh" and method == "POST":
        try:
            return handle_refresh_link_source(environ, start_response, int(parts[2]))
        except ValueError:
            return response_not_found(start_response)
    if len(parts) == 4 and parts[0] == "settings" and parts[1] == "links" and parts[3] == "delete" and method == "POST":
        try:
            return handle_delete_link_source(environ, start_response, int(parts[2]))
        except ValueError:
            return response_not_found(start_response)
    if len(parts) >= 3 and parts[0] == "artists" and parts[1].isdigit() and method == "GET":
        return page_artist(environ, start_response, parts[1])
    if len(parts) == 2 and parts[0] == "artists" and method == "GET":
        return page_artist(environ, start_response, decode_path_segment(parts[1]))
    if len(parts) == 2 and parts[0] == "venues" and method == "GET":
        return page_venue(environ, start_response, decode_path_segment(parts[1]))

    return response_not_found(start_response)


if __name__ == "__main__":
    init_db()
    print(f"Serving on http://{HOST}:{PORT}")
    with make_server(HOST, PORT, application) as server:
        server.serve_forever()
