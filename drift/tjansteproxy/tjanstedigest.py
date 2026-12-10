"""Läser tjänsternas digest från Docker, Compose och GHCR."""

import hashlib
import json
import logging
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
GHCR = re.compile(r"ghcr\.io/([a-z0-9]+(?:(?:[._/]|__|-+)[a-z0-9]+)+)")
KALLA = re.compile(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
REVISION = re.compile(r"[0-9a-f]{40}")
MANIFESTTYPER = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
CACHEFIL = "tjanstedigest-ghcr.json"
CACHETID = timedelta(minutes=5)


class Registeromdirigering(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise ValueError("GHCR svarade med en omdirigering utan HTTPS.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _registersvar(vag: str, *, token=None, accept="application/json", digest=None):
    begaran = Request(f"https://ghcr.io{vag}", headers={"Accept": accept})
    if token:
        begaran.add_unredirected_header("Authorization", f"Bearer {token}")
    with build_opener(Registeromdirigering()).open(begaran, timeout=3) as svar:
        kropp = svar.read(2_000_001)
        if len(kropp) > 2_000_000:
            raise ValueError("GHCR gav ett för stort svar.")
        innehall = "sha256:" + hashlib.sha256(kropp).hexdigest()
        if innehall != (digest or svar.headers.get("Docker-Content-Digest") or innehall):
            raise ValueError("Digesten stämmer inte med svaret från GHCR.")
    return json.loads(kropp), innehall


def _kalla(etiketter: dict) -> str:
    return (
        etiketter.get("org.opencontainers.image.source") or etiketter.get("se.svky.mal.kalla") or ""
    ).rstrip("/")


def _ghcr_main(repo: str, kalla: str, plattform: tuple, nu: datetime) -> dict:
    data = {"hamtad": nu.isoformat()}
    try:
        parametrar = urlencode({"service": "ghcr.io", "scope": f"repository:{repo}:pull"})
        tokensvar, _ = _registersvar(f"/token?{parametrar}")
        token = tokensvar["token"]
        if not isinstance(token, str) or not token:
            raise ValueError("GHCR gav ingen registertoken.")
        bas = f"/v2/{repo}"
        manifest, data["digest"] = _registersvar(
            f"{bas}/manifests/main", token=token, accept=MANIFESTTYPER
        )
        if "manifests" in manifest:
            system, arkitektur, variant = plattform
            [referens] = [
                post["digest"]
                for post in manifest["manifests"]
                if (p := post.get("platform", {})).get("os") == system
                and p.get("architecture") == arkitektur
                and (not variant or p.get("variant") == variant)
            ]
            if not DIGEST.fullmatch(referens):
                raise ValueError("GHCR gav en ogiltig plattformsdigest.")
            manifest, _ = _registersvar(
                f"{bas}/manifests/{referens}", token=token, accept=MANIFESTTYPER, digest=referens
            )
        configdigest = manifest["config"]["digest"]
        if not DIGEST.fullmatch(configdigest):
            raise ValueError("GHCR gav en ogiltig digest för imagekonfigurationen.")
        config, _ = _registersvar(f"{bas}/blobs/{configdigest}", token=token, digest=configdigest)
        etiketter = config["config"]["Labels"]
        revision = etiketter["org.opencontainers.image.revision"]
        if not REVISION.fullmatch(revision) or _kalla(etiketter).lower() != kalla.lower():
            raise ValueError("GHCR gav ingen giltig revision från källrepot.")
        data.update(revision=revision, commitlank=f"{kalla}/commit/{revision}")
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as fel:
        logging.warning("Kunde inte läsa hela GHCR-läget för %s (%s).", repo, type(fel).__name__)
        data["fel"] = "Kunde inte läsa main i GHCR."
        if "digest" in data:
            data["fel"] = "Kunde inte läsa revisionen för main i GHCR."
    return data


def _kord_digest(referens: str, repo: str, image: dict) -> str | None:
    forrad, _, fast_digest = referens.partition("@")
    if forrad.split(":")[0] == repo and DIGEST.fullmatch(fast_digest):
        return fast_digest
    digestar = set()
    for ref in image.get("RepoDigests") or []:
        namn, _, digest = ref.partition("@")
        if namn == repo and DIGEST.fullmatch(digest):
            digestar.add(digest)
    if len(digestar) == 1:
        return digestar.pop()
    return None


def _compose_las(mal_idn: set, filnamn: str | None, docker) -> dict:
    if not filnamn:
        return {}
    lasta = {}
    avsandarrepo = os.environ.get("SVKY_REPO", "Armandur/svky.se")
    github = f"https://github.com/{avsandarrepo}"
    for fil in sorted(Path.cwd().glob(f"*/{filnamn}")):
        try:
            config = docker(
                "compose", "-f", str(fil), "config", "--no-env-resolution", "--format", "json"
            )
        except (subprocess.SubprocessError, OSError, ValueError):
            logging.warning("Kunde inte läsa digest ur Compose-filen %s.", fil.name)
            continue
        for tjanst in config["services"].values():
            mal_id = (tjanst.get("labels") or {}).get("se.svky.mal.id")
            if mal_id not in mal_idn:
                continue
            digest = tjanst.get("image", "").partition("@")[2]
            if not DIGEST.fullmatch(digest):
                continue
            rutin = None
            if (fil.parent / "README.md").is_file() and KALLA.fullmatch(github):
                mapp = fil.parent.relative_to(Path.cwd()).as_posix()
                if re.fullmatch(r"[a-zA-Z0-9_.-]+", mapp):
                    rutin = f"{github}/blob/main/{mapp}/README.md#byt-digest"
            uppgift = {"last": digest, "rutin": rutin}
            lasta[mal_id] = uppgift if mal_id not in lasta else {}
    return lasta


def _las_cache(fil: Path, nu: datetime) -> dict:
    try:
        cache = json.loads(fil.read_text())
        return {
            nyckel: varde
            for nyckel, varde in cache.items()
            if timedelta(0) <= nu - datetime.fromisoformat(varde["hamtad"]) < CACHETID
        }
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        logging.warning("Kunde inte läsa GHCR-cachen för tjänstemål.")
        return {}


def samla_digestar(
    mal_idn: set, containrar: dict, filnamn: str | None, tillstand: Path, docker, skriv_cache
) -> dict:
    if not mal_idn:
        return {}
    lasta = _compose_las(mal_idn, filnamn, docker)
    nu = datetime.now(UTC)
    cache = _las_cache(tillstand / CACHEFIL, nu)
    cache_andrad = False
    digestar = {}
    for mal_id in sorted(mal_idn):
        data = digestar[mal_id] = lasta.get(mal_id, {})
        container = containrar.get(mal_id)
        if not container:
            data["fel"] = "Kunde inte läsa imageuppgifter utan en körande container."
            continue
        referens = container["Config"].get("Image", "")
        repo = GHCR.fullmatch(referens.split("@")[0].split(":")[0])
        if not repo:
            data["saknas"] = "Containern saknar en GHCR-image."
            continue
        try:
            [image] = docker("image", "inspect", container["Image"])
        except (subprocess.SubprocessError, OSError, ValueError, KeyError):
            logging.warning("Kunde inte läsa Docker-imagen för mål %s.", mal_id)
            data["fel"] = "Kunde inte läsa containerns imageuppgifter."
            continue
        data["kor"] = _kord_digest(referens, repo[0], image)
        etiketter = image["Config"].get("Labels") or {}
        kalla = _kalla(etiketter)
        if not KALLA.fullmatch(kalla):
            data["saknas"] = "Imagen saknar en giltig GitHub-länk i källetiketten."
            continue
        plattform = (image.get("Os"), image.get("Architecture"), image.get("Variant"))
        nyckel = json.dumps([repo[1], kalla.lower(), plattform])
        if nyckel not in cache:
            cache[nyckel] = _ghcr_main(repo[1], kalla, plattform, nu)
            cache_andrad = True
        data["main"] = cache[nyckel]
    if cache_andrad:
        try:
            skriv_cache(cache)
        except (OSError, ValueError):
            logging.warning("Kunde inte spara GHCR-cachen för tjänstemål.")
    return digestar
