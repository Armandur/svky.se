from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


class Stubb(BaseHTTPRequestHandler):
    def do_GET(self):
        vag = urlsplit(self.path).path
        svar = {
            "/healthz": ("text/plain", b"frisk"),
            "/admin": ("text/plain", b"stubbsidan-for-drift"),
            "/widget": (
                "text/html",
                b"""<!doctype html>
                <meta charset="utf-8"><title>Tjansteprov</title>
                <link rel="stylesheet" href="/bibelord/widget.css">
                <script defer src="/bibelord/widget.js"></script>
                <p id="vers">Provvers</p>""",
            ),
            "/widget/revision": ("text/plain", b"revision-ett"),
            "/rss.xml": ("text/plain", self.path.encode()),
            "/widget.js": (
                "text/javascript",
                b"""var req = new XMLHttpRequest();
                req.open('GET', '/bibelord/revision');
                req.onload = function () {
                    document.body.dataset.revision = req.responseText;
                };
                req.send();""",
            ),
            "/widget.css": (
                "text/css",
                b"""@font-face {
                font-family: Provfont; src: url(/bibelord/font.woff2) format('woff2');
                } p { font-family: Provfont; }""",
            ),
        }
        if vag == "/font.woff2":
            fil = Path("/fonts/spectral-300-latin.woff2")
            svar[vag] = ("font/woff2", fil.read_bytes())
        if vag == "/omdirigering":
            self.send_response(302)
            self.send_header("Location", "/admin")
            self.end_headers()
            return
        if vag not in svar:
            self.send_error(404)
            return
        innehallstyp, body = svar[vag]
        self.send_response(200)
        self.send_header("Content-Type", innehallstyp)
        self.send_header("Content-Security-Policy", "default-src 'self'")
        self.send_header("Set-Cookie", "provcookie=fran-stubben")
        self.send_header("Clear-Site-Data", '"cookies"')
        self.send_header("Service-Worker-Allowed", "/")
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("X-Stubb-Fick-Cookie", str(bool(self.headers.get("Cookie"))))
        self.send_header("X-Stubb-Fick-Auth", str(bool(self.headers.get("Authorization"))))
        self.end_headers()
        self.wfile.write(body)


ThreadingHTTPServer(("0.0.0.0", 8080), Stubb).serve_forever()
