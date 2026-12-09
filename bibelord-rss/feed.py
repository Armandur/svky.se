import json
import logging
import os
import re
from datetime import UTC, datetime
from email.utils import format_datetime
from hashlib import sha256
from html import escape
from http import HTTPStatus
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from threading import Thread
from time import sleep
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import NAMESPACE_URL, uuid4, uuid5
from xml.etree import ElementTree as ET

SOURCE_PAGE = "https://www.svenskakyrkan.se/bibeln/dagens-bibelord"
API_URL = "https://www.svenskakyrkan.se/webapi/api-v3/bibleword"
FEED_PATH = "/rss.xml"
FEED_VARIANTS = (None, "text", "referens")
PUBLIC_PREFIX = re.compile(r"/[a-z0-9][a-z0-9-]{0,59}")
POLL_SECONDS = 30 * 60
MAX_RESPONSE_BYTES = 64 * 1024
INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
VERSE_LINE_BREAK = re.compile(r"[ \t]*(?:\r\n?|\n)[ \t]*| {4,}")
WIDGET_DIR = Path(__file__).with_name("widget")
WIDGET_TEMPLATE = Template((WIDGET_DIR / "index.html").read_text(encoding="utf-8"))
WIDGET_ASSETS = {
    "/widget-assets/" + name: ((WIDGET_DIR / name).read_bytes(), content_type)
    for name, content_type in (
        ("widget.css", "text/css; charset=utf-8"),
        ("widget.js", "text/javascript; charset=utf-8"),
        ("screen-refresh.js", "text/javascript; charset=utf-8"),
        ("Spectral-Regular.ttf", "font/ttf"),
        ("Spectral-Italic.ttf", "font/ttf"),
        ("OFL.txt", "text/plain; charset=utf-8"),
    )
}
WIDGET_BUILD = sha256(
    WIDGET_TEMPLATE.template.encode("utf-8") + b"".join(body for body, _ in WIDGET_ASSETS.values())
).hexdigest()[:12]


def widget_revision(entry):
    guid = entry["guid"] if entry is not None else ""
    return sha256(f"{WIDGET_BUILD}:{guid}".encode()).hexdigest()[:20]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SourceError(ValueError):
    pass


def require_text(value):
    if not isinstance(value, str) or not value.strip() or INVALID_XML.search(value):
        raise ValueError("Källfältet saknar giltig text.")
    return value.strip()


def validate_verse(payload):
    citation = payload["links"][0]
    link = require_text(citation["link"])
    url = urlsplit(link)
    if (
        url.scheme != "https"
        or url.netloc not in {"bibeln.se", "www.bibeln.se"}
        or not url.path.startswith("/bibel/")
        or not url.path.removeprefix("/bibel/")
        or any(char.isspace() for char in link)
    ):
        raise ValueError("Bibelhänvisningen saknar en giltig länk.")
    return {
        "text": require_text(payload["text"]),
        "reference": require_text(citation["link_text"]),
        "link": link,
    }


def fetch_verse(api_key):
    request = Request(API_URL, headers={"Accept": "application/json"})
    request.add_unredirected_header("SvkAuthSvc-ApiKey", api_key)
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        if error.code in (401, 403):
            message = f"Bibelordets källa avvisade API-nyckeln (HTTP {error.code})."
        else:
            message = f"Kunde inte hämta bibelordet (HTTP {error.code})."
        error.close()
    except (OSError, HTTPException, ValueError) as error:
        message = f"Kunde inte hämta bibelordet ({type(error).__name__})."
    else:
        return _parse_verse(body)
    raise SourceError(message)


def _parse_verse(body):
    if len(body) > MAX_RESPONSE_BYTES:
        raise SourceError("Källsvaret är för stort.")
    try:
        return validate_verse(json.loads(body))
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        pass
    raise SourceError("Källsvaret saknar ett giltigt bibelord.")


def render_rss(entry, variant):
    verse = entry["verse"]
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Dagens bibelord"
    ET.SubElement(channel, "link").text = SOURCE_PAGE
    ET.SubElement(channel, "description").text = "Dagens bibelord från Svenska kyrkan."
    ET.SubElement(channel, "language").text = "sv"
    item = ET.SubElement(channel, "item")
    lines = [] if variant == "referens" else VERSE_LINE_BREAK.split(verse["text"])
    if variant != "text":
        lines.append(verse["reference"])
    ET.SubElement(item, "description").text = "<br>".join(
        escape(line, quote=False) for line in lines
    )
    ET.SubElement(item, "link").text = verse["link"]
    guid = entry["guid"]
    if variant is not None:
        guid = uuid5(NAMESPACE_URL, f"{guid}?visa={variant}").urn
    ET.SubElement(item, "guid", isPermaLink="false").text = guid
    ET.SubElement(item, "pubDate").text = format_datetime(
        datetime.fromisoformat(entry["published_at"]), usegmt=True
    )
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)


def render_feeds(entry):
    return {variant: render_rss(entry, variant) for variant in FEED_VARIANTS}


class Feed:
    def __init__(self, path):
        self.path = path
        self.entry = None
        self.xml = {}
        try:
            entry = json.loads(path.read_bytes())
            xml = render_feeds(entry)
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, KeyError) as error:
            logging.warning("Kunde inte läsa sparat bibelord (%s).", type(error).__name__)
            return
        self.entry = entry
        self.xml = xml

    def refresh(self, api_key):
        try:
            verse = fetch_verse(api_key)
            now = datetime.now(UTC).isoformat(timespec="seconds")
            entry = self.entry
            changed = entry is None or any(
                entry["verse"][field] != verse[field] for field in ("text", "reference")
            )
            if changed:
                entry = {"guid": f"urn:uuid:{uuid4()}", "published_at": now}
            entry = {**entry, "verse": verse, "checked_at": now}
            xml = render_feeds(entry)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self.path)
        except SourceError as error:
            logging.warning("%s", error)
            return
        except (
            OSError,
            HTTPException,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            RecursionError,
        ) as error:
            logging.warning("Kunde inte uppdatera bibelordet (%s).", type(error).__name__)
            return
        self.entry = entry
        self.xml = xml
        if changed:
            logging.info("Publicerade ett nytt bibelord.")

    def poll(self, api_key):
        while True:
            self.refresh(api_key)
            sleep(POLL_SECONDS)


class FeedServer(ThreadingHTTPServer):
    def __init__(self, address, feed, public_prefix=""):
        if public_prefix and not PUBLIC_PREFIX.fullmatch(public_prefix):
            raise ValueError("Ange ett giltigt publikt prefix för Bibelord.")
        self.feed = feed
        self.public_prefix = public_prefix
        super().__init__(address, FeedHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address


class FeedHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self.serve_path(include_body=True)

    def do_HEAD(self):
        self.serve_path(include_body=False)

    def serve_path(self, include_body):
        path, _, query = self.path.partition("?")
        if path == FEED_PATH:
            self.send_feed(query, include_body)
        elif path == "/widget":
            self.send_widget(include_body)
        elif path == "/healthz":
            self.send_document(b"OK\n", "text/plain; charset=utf-8", include_body, cache="no-store")
        elif path == "/widget/revision":
            revision = widget_revision(self.server.feed.entry).encode("ascii")
            self.send_document(
                revision, "text/plain; charset=utf-8", include_body, cache="no-store"
            )
        elif path in WIDGET_ASSETS:
            body, content_type = WIDGET_ASSETS[path]
            self.send_document(body, content_type, include_body, cache="public, max-age=3600")
        else:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def send_feed(self, query, include_body):
        variants = parse_qs(query, keep_blank_values=True).get("visa", [])
        variant = variants[0] if len(variants) == 1 else None
        feeds = self.server.feed.xml
        xml = feeds.get(variant, feeds.get(None))
        if xml is None:
            self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Retry-After", str(POLL_SECONDS))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        self.send_document(xml, "application/rss+xml; charset=utf-8", include_body)

    def send_widget(self, include_body):
        entry = self.server.feed.entry
        forwarded_prefix = self.headers.get("X-Forwarded-Prefix", "")
        prefix = (
            forwarded_prefix
            if PUBLIC_PREFIX.fullmatch(forwarded_prefix)
            else self.server.public_prefix
        )
        if entry is None:
            verse, reference = "Bibelordet är inte tillgängligt just nu.", ""
        else:
            verse = VERSE_LINE_BREAK.sub("\n", entry["verse"]["text"])
            reference = entry["verse"]["reference"]
        html = WIDGET_TEMPLATE.substitute(
            prefix=prefix,
            verse=escape(verse, quote=False),
            reference=escape(reference, quote=False),
            build=WIDGET_BUILD,
            revision=widget_revision(entry),
        ).encode("utf-8")
        self.send_document(
            html,
            "text/html; charset=utf-8",
            include_body,
            cache="no-store",
        )

    def send_document(self, body, content_type, include_body, *, cache="public, max-age=300"):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache)
        if content_type.startswith("text/html"):
            self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if include_body:
            self.wfile.write(body)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    api_key = os.environ.get("SVK_WEBAPI_KEY")
    if not api_key:
        logging.warning("SVK_WEBAPI_KEY saknas. Bibelord uppdateras inte.")
    feed = Feed(Path("/data/verse.json"))
    public_prefix = os.environ.get("BIBELORD_PUBLIC_PREFIX", "")
    with FeedServer(("0.0.0.0", 8080), feed, public_prefix) as server:
        if api_key:
            Thread(target=feed.poll, args=(api_key,), daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    main()
