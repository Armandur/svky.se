import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from app.tjansterevision import MAL_ID, Tjanstevag

# Exakta, okodade sökvägar. En punkt i ett filnamn är vanlig.
_VAG = re.compile(r"(?:/[a-zA-Z0-9_-][a-zA-Z0-9._-]*)+")
_ORIGIN = re.compile(r"https?://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?")
_INTERNA = {"admin", "healthz", "internal", "metrics"}
_DRIFTVARDAR = {"caddy", "caddy-tjanster", "localhost", "mailpit", "publicerare", "svky"}
_SVARSHUVUDEN = [
    "Set-Cookie",
    "Clear-Site-Data",
    "Service-Worker-Allowed",
    "Access-Control-Allow-Credentials",
    "Access-Control-Allow-Origin",
    "Content-Security-Policy-Report-Only",
    "Reporting-Endpoints",
    "Report-To",
    "NEL",
    "Alt-Svc",
    "Refresh",
]


@dataclass(frozen=True)
class Mal:
    namn: str
    vard: str
    port: int
    halsovag: str
    publika_vagar: dict[str, str]
    cors: list[str]

    def __post_init__(self):
        if not isinstance(self.namn, str) or not self.namn.strip():
            raise ValueError("Målet behöver ett visningsnamn.")
        if (
            not isinstance(self.vard, str)
            or not MAL_ID.fullmatch(self.vard)
            or self.vard in _DRIFTVARDAR
        ):
            raise ValueError("Målet behöver ett internt tjänstenamn.")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("Målet behöver en giltig port.")
        if not _ar_vag(self.halsovag):
            raise ValueError("Målet behöver en giltig hälsoväg.")
        if not isinstance(self.publika_vagar, dict) or "/" not in self.publika_vagar:
            raise ValueError("Målet behöver en publik ingång vid prefixets rot.")
        for publik, intern in self.publika_vagar.items():
            if not _ar_vag(publik) or not _ar_vag(intern):
                raise ValueError("Målet behöver exakta publika vägar och omskrivningar.")
            if _ar_intern(publik) or _ar_intern(intern) or intern == self.halsovag:
                raise ValueError("En intern väg får inte ingå i det publika gränssnittet.")
        if not isinstance(self.cors, list) or any(
            not isinstance(vag, str) or vag not in self.publika_vagar for vag in self.cors
        ):
            raise ValueError("CORS kan bara gälla godkända publika vägar.")

    @property
    def adress(self) -> str:
        return f"{self.vard}:{self.port}"

    @property
    def fingeravtryck(self) -> str:
        data = (self.vard, self.port, self.halsovag, self.publika_vagar, sorted(self.cors))
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _ar_vag(vag: str) -> bool:
    return isinstance(vag, str) and (vag == "/" or bool(_VAG.fullmatch(vag)))


def _ar_intern(vag: str) -> bool:
    return bool(_INTERNA.intersection(vag.lower().split("/")))


def las_malregister(fil: Path) -> dict[str, Mal]:
    return tolka_malregister(json.loads(fil.read_text()))


def tolka_malregister(data: object) -> dict[str, Mal]:
    if not isinstance(data, dict):
        raise ValueError("Målregistret behöver ett objekt med mål-ID:n.")
    mal = {}
    for mal_id, post in data.items():
        if not MAL_ID.fullmatch(mal_id):
            raise ValueError("Målregistret innehåller ett ogiltigt mål-ID.")
        try:
            mal[mal_id] = Mal(**post)
        except (TypeError, ValueError) as fel:
            raise ValueError(f"Mål {mal_id} har en ogiltig konfiguration.") from fel
    return mal


def _policy(origin: str, prefix: str) -> str:
    tillaten = f"{origin}/{prefix}/"
    return (
        "sandbox allow-scripts; default-src 'none'; base-uri 'none'; form-action 'none'; "
        f"script-src {tillaten}; style-src {tillaten}; font-src {tillaten}; "
        f"img-src {tillaten}; connect-src {tillaten}"
    )


def _publik_vag(extern: str, intern: str, mal: Mal, policy: str, cors: bool, prefix: str) -> dict:
    rubriker = {
        "Content-Security-Policy": [policy],
        "Referrer-Policy": ["no-referrer"],
        "X-Content-Type-Options": ["nosniff"],
    }
    borttagna = _SVARSHUVUDEN.copy()
    if cors:
        rubriker["Access-Control-Allow-Origin"] = ["*"]
        borttagna.remove("Access-Control-Allow-Origin")
    return {
        "match": [{"path": [extern], "method": ["GET", "HEAD"]}],
        "handle": [
            {"handler": "rewrite", "uri": intern},
            {
                "handler": "reverse_proxy",
                "upstreams": [{"dial": mal.adress}],
                "transport": {"protocol": "http", "response_header_timeout": "5s"},
                "headers": {
                    "request": {
                        "set": {"X-Forwarded-Prefix": [prefix]},
                        "delete": [
                            "Cookie",
                            "Authorization",
                            "Proxy-Authorization",
                            "Tailscale-*",
                            "Forwarded",
                            "X-Forwarded-For",
                            "X-Real-IP",
                            "Referer",
                        ],
                    },
                    "response": {"set": rubriker, "delete": borttagna},
                },
                # CSP:s vägbegränsning gäller före en omdirigering.
                "handle_response": [
                    {
                        "match": {"status_code": [300, 301, 302, 303, 305, 306, 307, 308]},
                        "routes": [
                            {"handle": [{"handler": "static_response", "status_code": 502}]}
                        ],
                    }
                ],
            },
        ],
        "terminal": True,
    }


def _appens_proxyindex(regler: list[dict]) -> list[int]:
    return [
        index
        for index, regel in enumerate(regler)
        if not regel.get("match")
        for hanterare in regel.get("handle", [])
        if hanterare.get("handler") == "reverse_proxy"
        and hanterare.get("upstreams") == [{"dial": "svky:8000"}]
    ]


def _plats_fore_appproxy(config: dict, vard: str | None) -> tuple[list[dict], int]:
    servrar = config["apps"]["http"]["servers"]
    serverregler = [server.get("routes", []) for server in servrar.values()]
    if vard is None:
        # Staging tar emot trafik från Tailscale Serve utan en värdmatchning.
        kandidater = serverregler
    else:
        matchningar = [
            regel
            for regler in serverregler
            for regel in regler
            if any(vard in match.get("host", []) for match in regel.get("match", []))
        ]
        if len(matchningar) != 1 or matchningar[0]["match"] != [{"host": [vard]}]:
            raise ValueError(f"Caddy behöver en entydig värdmatchning för {vard}.")
        hanterare = matchningar[0].get("handle", [])
        if len(hanterare) != 1 or hanterare[0].get("handler") != "subroute":
            raise ValueError(f"Caddy behöver en entydig väg under {vard}.")
        kandidater = [hanterare[0].get("routes", [])]

    platser = [(regler, index) for regler in kandidater for index in _appens_proxyindex(regler)]
    if len(platser) != 1:
        raise ValueError("Caddy behöver en entydig väg till kortlänksappens proxy.")
    return platser[0]


def bygg_config(
    bas: dict, origin: str, vagar: tuple[Tjanstevag, ...], mal: dict[str, Mal], *, vard: str | None
) -> dict:
    if not _ORIGIN.fullmatch(origin):
        raise ValueError("Publikt ursprung behöver ett fast värdnamn med http eller https.")
    config = deepcopy(bas)
    regler, index = _plats_fore_appproxy(config, vard)
    tjanster = []
    for vag in vagar:
        if vag.target_id not in mal:
            raise ValueError(f"Mål {vag.target_id} är inte godkänt.")
        valt_mal = mal[vag.target_id]
        prefix = f"/{vag.prefix}"
        policy = _policy(origin, vag.prefix)
        undervagar = [
            _publik_vag(
                prefix if publik == "/" else prefix + publik,
                omskrivning,
                valt_mal,
                policy,
                publik in valt_mal.cors,
                prefix,
            )
            for publik, omskrivning in sorted(valt_mal.publika_vagar.items())
        ]
        undervagar.append({"handle": [{"handler": "static_response", "status_code": 404}]})
        tjanster.append(
            {
                "match": [{"path": [prefix, f"{prefix}/*"]}],
                "handle": [{"handler": "subroute", "routes": undervagar}],
                "terminal": True,
            }
        )
    regler[index:index] = tjanster
    return config
