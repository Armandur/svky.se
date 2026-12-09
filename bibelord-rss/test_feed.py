import json
import tempfile
import unittest
from html import unescape
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from feed import API_URL, Feed, FeedServer, SourceError, fetch_verse

PROVNYCKEL = "syntetisk-provnyckel"

PAYLOAD = {
    "text": "Frid & glädje <br>    första  raden    \r\n    andra   raden\ntredje      sista",
    "links": [
        {"link_text": "Ps 1:1", "link": "https://www.bibeln.se/bibel/PSA.1.1"},
        {"link_text": "bibeln.se", "link": "https://www.bibeln.se"},
    ],
}


class FeedTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "verse.json"
        self.feed = Feed(self.path)

    def test_source_response(self):
        with patch("feed.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = json.dumps(PAYLOAD).encode()
            verse = fetch_verse(PROVNYCKEL)
            self.assertEqual(verse["text"], PAYLOAD["text"])
            self.assertEqual(verse["reference"], "Ps 1:1")
            self.assertEqual(verse["link"], PAYLOAD["links"][0]["link"])
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, API_URL)
            self.assertEqual(request.get_header("Svkauthsvc-apikey"), PROVNYCKEL)
            self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 10)

            for payload in (
                {"text": " ", "links": PAYLOAD["links"]},
                {**PAYLOAD, "links": [PAYLOAD["links"][1]]},
                {
                    **PAYLOAD,
                    "links": [
                        {**PAYLOAD["links"][0], "link": "https://bibeln.se.example/bibel/PSA.1.1"}
                    ],
                },
            ):
                response.read.return_value = json.dumps(payload).encode()
                with self.subTest(payload=payload), self.assertRaises(SourceError):
                    fetch_verse("")

            response.read.return_value = PROVNYCKEL.encode()
            with self.assertRaises(SourceError) as raised:
                fetch_verse(PROVNYCKEL)
            self.assertEqual(str(raised.exception), "Källsvaret saknar ett giltigt bibelord.")
            self.assertIsNone(raised.exception.__context__)

    def test_source_errors_keep_key_out_of_exceptions_and_logs(self):
        for error, expected in (
            (
                HTTPError(API_URL, 401, PROVNYCKEL, {}, None),
                "Bibelordets källa avvisade API-nyckeln (HTTP 401).",
            ),
            (
                HTTPError(API_URL, 403, PROVNYCKEL, {}, None),
                "Bibelordets källa avvisade API-nyckeln (HTTP 403).",
            ),
            (
                HTTPError(API_URL, 500, PROVNYCKEL, {}, None),
                "Kunde inte hämta bibelordet (HTTP 500).",
            ),
            (TimeoutError(PROVNYCKEL), "Kunde inte hämta bibelordet (TimeoutError)."),
        ):
            with self.subTest(expected=expected), patch("feed.build_opener") as opener:
                opener.return_value.open.side_effect = error
                with self.assertRaises(SourceError) as raised:
                    fetch_verse(PROVNYCKEL)
                self.assertEqual(str(raised.exception), expected)
                self.assertIsNone(raised.exception.__context__)

                with self.assertLogs(level="WARNING") as logs:
                    self.feed.refresh(PROVNYCKEL)
                self.assertEqual(logs.output, [f"WARNING:root:{expected}"])
                self.assertIsNone(self.feed.entry)
                self.assertFalse(self.path.exists())

    def test_verse_survives_error_and_restart_and_only_changes_guid_at_verse_change(self):
        verse = {
            "text": PAYLOAD["text"],
            "reference": "Ps 1:1",
            "link": PAYLOAD["links"][0]["link"],
        }
        with patch("feed.fetch_verse", return_value=verse) as source:
            self.feed.refresh("")
            first_xml = self.feed.xml
            self.assertEqual(set(first_xml), {None, "text", "referens"})
            file_before_failure = self.path.read_bytes()

            source.side_effect = URLError("Provfel")
            with self.assertLogs(level="WARNING"):
                self.feed.refresh("")
            self.assertEqual(self.path.read_bytes(), file_before_failure)
            self.assertEqual(self.feed.xml, first_xml)

            restarted = Feed(self.path)
            self.assertEqual(restarted.xml, first_xml)
            source.side_effect = None
            restarted.refresh("")
            self.assertEqual(restarted.xml, first_xml)

            source.return_value = {**verse, "text": "Nästa bibelord"}
            restarted.refresh("")
            for variant, xml in restarted.xml.items():
                with self.subTest(variant=variant):
                    first_item = ET.fromstring(first_xml[variant]).find("channel/item")
                    item = ET.fromstring(xml).find("channel/item")
                    self.assertNotEqual(item.findtext("guid"), first_item.findtext("guid"))
                    if variant == "text":
                        self.assertEqual(item.findtext("description"), "Nästa bibelord")

    def test_http_routes(self):
        with FeedServer(("127.0.0.1", 0), self.feed, "/reserv") as server:
            server_thread = Thread(target=server.serve_forever)
            server_thread.start()
            base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                for path, code in (
                    ("/", 404),
                    ("/verse.json", 404),
                    ("/widget-assets/index.html", 404),
                    ("/rss.xml", 503),
                    ("/rss.xml?visa=text", 503),
                    ("/rss.xml?visa=referens", 503),
                ):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(base_url + path, timeout=5)
                    self.assertEqual(error.exception.code, code)
                    error.exception.close()

                widget_url = base_url + "/widget"
                with urlopen(widget_url, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn(
                        "Bibelordet är inte tillgängligt just nu.", response.read().decode()
                    )
                with urlopen(base_url + "/healthz", timeout=5) as response:
                    self.assertEqual((response.status, response.read()), (200, b"OK\n"))

                verse = {
                    "text": PAYLOAD["text"],
                    "reference": "Ps 1:1",
                    "link": PAYLOAD["links"][0]["link"],
                }
                with patch("feed.fetch_verse", return_value=verse):
                    self.feed.refresh("")

                with urlopen(widget_url, timeout=5) as response:
                    self.assertEqual(response.headers.get_content_type(), "text/html")
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    html = response.read()
                self.assertIn(b"<blockquote>Frid &amp; gl", html)
                self.assertIn(b"&lt;br&gt;\nf", html)
                self.assertIn(b"<figcaption>Ps 1:1</figcaption>", html)
                self.assertIn(b'href="/reserv/widget-assets/widget.css?', html)
                for header, prefix in (
                    ("/bibelord", b"/bibelord"),
                    ("/andraord", b"/andraord"),
                    ("//annan.example", b"/reserv"),
                    ('/fel"><script>', b"/reserv"),
                ):
                    with self.subTest(header=header):
                        request = Request(widget_url, headers={"X-Forwarded-Prefix": header})
                        with urlopen(request, timeout=5) as response:
                            body = response.read()
                        self.assertIn(b'src="' + prefix + b"/widget-assets/widget.js?", body)
                        self.assertIn(b'data-revision-url="' + prefix + b'/widget/revision"', body)
                with urlopen(widget_url + "/revision", timeout=5) as response:
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    revision = response.read()
                self.assertRegex(revision, rb"^[a-f0-9]{20}$")
                self.assertIn(b'data-revision="' + revision + b'"', html)
                with urlopen(Request(widget_url, method="HEAD"), timeout=5) as response:
                    self.assertEqual(int(response.headers["Content-Length"]), len(html))
                    self.assertEqual(response.read(), b"")
                for style in ("Regular", "Italic"):
                    with urlopen(
                        f"{base_url}/widget-assets/Spectral-{style}.ttf", timeout=5
                    ) as response:
                        self.assertEqual(response.headers.get_content_type(), "font/ttf")
                        self.assertEqual(response.read(4), b"\x00\x01\x00\x00")
                with urlopen(base_url + "/widget-assets/OFL.txt", timeout=5) as response:
                    self.assertIn(b"SIL OPEN FONT LICENSE", response.read())

                guids = set()
                verse_lines = [
                    "Frid & glädje <br>",
                    "första  raden",
                    "andra   raden",
                    "tredje",
                    "sista",
                ]
                for query, lines in (
                    ("", [*verse_lines, verse["reference"]]),
                    ("?visa=text", verse_lines),
                    ("?visa=referens", [verse["reference"]]),
                ):
                    with self.subTest(query=query):
                        url = base_url + "/rss.xml" + query
                        with urlopen(url, timeout=5) as response:
                            self.assertEqual(
                                response.headers.get_content_type(), "application/rss+xml"
                            )
                            body = response.read()
                        rss = ET.fromstring(body)
                        self.assertEqual(rss.attrib["version"], "2.0")
                        (item,) = rss.findall("channel/item")
                        self.assertIsNone(item.find("title"))
                        description = item.find("description")
                        self.assertEqual(len(description), 0)
                        self.assertEqual(
                            [unescape(line) for line in description.text.split("<br>")], lines
                        )
                        self.assertEqual(item.findtext("link"), verse["link"])
                        self.assertTrue(item.findtext("pubDate"))
                        self.assertEqual(item.find("guid").attrib["isPermaLink"], "false")
                        guids.add(item.findtext("guid"))
                        with urlopen(Request(url, method="HEAD"), timeout=5) as response:
                            self.assertEqual(int(response.headers["Content-Length"]), len(body))
                            self.assertEqual(response.read(), b"")
                self.assertEqual(len(guids), 3)
                self.assertNotIn(None, guids)

                for query in ("?visa=annat", "?visa=text&visa=referens"):
                    with urlopen(base_url + "/rss.xml" + query, timeout=5) as response:
                        self.assertEqual(response.read(), self.feed.xml[None])

                with patch("feed.fetch_verse", return_value={**verse, "text": "Nästa bibelord"}):
                    self.feed.refresh("")
                with urlopen(widget_url + "/revision", timeout=5) as response:
                    self.assertNotEqual(response.read(), revision)
            finally:
                server.shutdown()
                server_thread.join()
