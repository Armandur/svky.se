"""Kör båda skripten mot riktiga Git- och SQLite-data med en Docker-attrapp."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

REPOROT = Path(__file__).resolve().parents[1]
KANDIDAT = "ghcr.io/armandur/svky.se@sha256:" + "c" * 64
PROD = "ghcr.io/armandur/svky.se@sha256:" + "d" * 64


def _skript(fil, skal, kod):
    fil.write_text(f"#!{skal}\n{dedent(kod)}")
    fil.chmod(0o755)


def _git(yta, *args):
    return subprocess.check_output(["git", "-C", str(yta), *args], text=True).strip()


def _docker():
    import hashlib
    import re

    args = sys.argv[1:]
    yta = Path.cwd()
    lage = json.loads((yta / "scenario.json").read_text())
    with (yta / "docker.log").open("a") as logg:
        print(" ".join(args), file=logg)
    kandidat = lage["kandidat"]
    prod = lage["prod"]

    def image_id(digest):
        return "sha256:" + digest[-64:]

    def korande(projekt):
        tillstand = yta / (projekt + ".json")
        if tillstand.exists():
            return json.loads(tillstand.read_text())
        if projekt == "stage":
            return "stage1", lage.get("stage_image", kandidat)
        return "prod1", lage.get("prod_image", prod)

    def spara(projekt, id_, digest):
        (yta / (projekt + ".json")).write_text(json.dumps([id_, digest]))

    def apphash(digest):
        return hashlib.sha256(digest.encode()).hexdigest()

    if args[0] == "compose":
        stage = args[args.index("-p") + 1] == "svky-staging"
        projekt = "stage" if stage else "prod"
        envfil = Path(args[args.index("--env-file") + 1])
        kommando = args[args.index("--env-file") + 2]
        digest = os.environ.get("SVKY_IMAGE") or re.search(
            r"^SVKY_IMAGE=(.*)$", envfil.read_text(), re.M
        ).group(1)
        id_, _ = korande(projekt)
        if kommando == "ps":
            print(id_)
        elif kommando == "config":
            if "--hash" in args:
                print("svky", apphash(digest))
            else:
                composefil = Path(args[args.index("-f") + 1])
                konfig = json.loads(composefil.read_text())
                app = konfig["services"]["svky"]
                app["image"] = lage.get(
                    "stage_config_image" if stage else "prod_config_image", digest
                )
                if not stage and lage.get("prod_config_publicering_av"):
                    app["environment"]["TJANS_PUBLICERING"] = "0"
                print(json.dumps(konfig))
        elif kommando == "pull" and lage.get("pull_fel"):
            sys.exit(1)
        elif kommando == "up":
            if stage:
                spara(projekt, "stage2", digest)
                sys.exit(lage.get("stage_startfel", 0))
            if digest == kandidat:
                spara(projekt, "prod2", digest)
                if lage.get("andra_schema"):
                    with sqlite3.connect("data/links.db") as db:
                        db.execute("INSERT INTO schema_version VALUES (16)")
                if lage.get("tappa_schema"):
                    with sqlite3.connect("data/links.db") as db:
                        db.execute("DROP TABLE schema_version")
                if lage.get("signal"):
                    os.kill(os.getppid(), 15)
                sys.exit(lage.get("startfel", 0))
            if lage.get("backfel"):
                sys.exit(1)
            spara(projekt, "prod3", prod)
    elif args[:2] == ["image", "inspect"]:
        if "revision" in args[-2] and lage.get("revisionsfel"):
            sys.exit(lage["revisionsfel"])
        print(lage.get("revision") if "revision" in args[-2] else image_id(args[-1]))
    elif args[0] == "ps":
        print(korande("stage" if "project=svky-staging" in " ".join(args) else "prod")[0])
    elif args[0] == "inspect":
        projekt = "stage" if args[-1].startswith("stage") else "prod"
        _, digest = korande(projekt)
        if "config-hash" in args[-2]:
            hash_ = (
                lage.get("stage_hash", apphash(digest)) if projekt == "stage" else apphash(digest)
            )
            print("true", digest, image_id(digest), hash_)
        elif "State.Status" in args[-2]:
            print(f"{digest} (running)")
        elif args[-2] == "{{.Config.Image}}":
            print(digest)
        elif args[-2] == "{{.State.Running}} {{.Config.Image}}":
            print("true", digest)
        elif args[-2] == "{{.State.Running}} {{.Image}}":
            print("true", image_id(digest))
        else:
            print("true", digest, image_id(digest))
    elif args[0] == "run":
        assert "--network" in args and "none" in args and "--read-only" in args
        assert "--pull" in args and "never" in args
        assert args[-3:] == ["-m", "app.namninventering", "/backup.db"]
        mount = args[args.index("--mount") + 1]
        backup = re.fullmatch(r"type=bind,src=(.*),dst=/backup.db,readonly", mount)[1]
        assert Path(backup).resolve() != (yta / "data/links.db").resolve()
        if lage.get("inventeringsfel"):
            sys.exit(125)
        sys.exit(subprocess.call([sys.executable, "-m", "app.namninventering", backup]))
    elif args[0] == "exec":
        assert "TJANS_PUBLICERING" in args[-1]
        assert "links.db-wal" in args[-1] and "links.db-shm" in args[-1]
        sys.exit(lage.get("wal_fel", 0))
    elif args[0] == "stop" and lage.get("stoppfel"):
        sys.exit(1)


@pytest.fixture
def arbetsyta(tmp_path):
    import inspect

    yta = tmp_path
    (yta / "data").mkdir()
    (yta / "data-staging").mkdir()
    (yta / "drift").mkdir()
    (yta / "bin").mkdir()
    (yta / "steg").mkdir()
    (yta / ".env").write_text(f"SECRET_KEY=prov\nSVKY_IMAGE={PROD}\n")
    (yta / ".env.staging").write_text(f"SECRET_KEY=prov\nSVKY_IMAGE={KANDIDAT}\n")
    for fil in ("svky-promotera.sh", "svky-uppdatera-staging.sh", "svky-driftskontroll.sh"):
        shutil.copy(REPOROT / "drift" / fil, yta / "drift" / fil)
    _skript(
        yta / "drift/svky-verifiera.sh",
        "/usr/bin/env bash",
        """
        [ ! -e avvisad-signatur ]
    """,
    )
    _skript(
        yta / "drift/svky-digest.sh",
        "/usr/bin/env bash",
        f"""
        echo {KANDIDAT}
    """,
    )
    kod = inspect.getsource(_docker)
    _skript(
        yta / "bin/docker",
        sys.executable,
        "import json, os, sqlite3, subprocess, sys\nfrom pathlib import Path\n"
        + kod
        + "\n_docker()\n",
    )
    _skript(yta / "bin/curl", "/usr/bin/env bash", "\n[ -e frisk ]\n")
    _skript(yta / "bin/sleep", "/usr/bin/env bash", "\nexit 0\n")
    for fil, data in [
        ("docker-compose.yml", "data"),
        ("docker-compose.staging.yml", "data-staging"),
    ]:
        (yta / fil).write_text(
            json.dumps(
                {
                    "services": {
                        "svky": {
                            "environment": {"TJANS_PUBLICERING": "1"},
                            "volumes": [
                                {"type": "bind", "source": str(yta / data), "target": "/app/data"},
                                {
                                    "type": "volume",
                                    "target": "/app/tjanstestatus",
                                    "read_only": True,
                                },
                            ],
                        }
                    }
                }
            )
        )
    with sqlite3.connect(yta / "data/links.db") as db:
        for tabell in ("links", "bundles"):
            db.execute(f"CREATE TABLE {tabell} (id INTEGER, code TEXT, status INTEGER)")
        db.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
        db.executemany("INSERT INTO schema_version VALUES (?)", [(7,), (17,)])
    _git(yta, "init", "-q")
    _git(yta, "add", "drift", "docker-compose.yml", "docker-compose.staging.yml")
    _commit(yta, "Matchande driftkod")
    _scenario(yta, kandidat=KANDIDAT, prod=PROD, revision=_git(yta, "rev-parse", "HEAD"))
    return yta


def _commit(yta, amne, *args):
    _git(
        yta,
        "-c",
        "user.name=Prov",
        "-c",
        "user.email=prov@example.net",
        "commit",
        "-qm",
        amne,
        *args,
    )


def _scenario(yta, **falt):
    fil = yta / "scenario.json"
    lage = json.loads(fil.read_text()) if fil.exists() else {}
    fil.write_text(json.dumps({**lage, **falt}))


def _kor(yta, *args, staging=False):
    miljo = {
        **os.environ,
        "PATH": f"{yta / 'bin'}:{os.environ['PATH']}",
        "PYTHONPATH": str(REPOROT),
        "SVKY_ARBETSKATALOG": str(yta),
        "SVKY_STEGKATALOG": str(yta / "steg"),
        "SVKY_PROD_VANTA": "1",
        "SVKY_STAGING_VANTA": "1",
        "SVKY_STAGING_LASFIL": str(yta / "staging.las"),
        "SVKY_STAGING_OSIGNERAD_FIL": str(yta / "osignerad-sedan"),
        "NTFY_URL": "",
        "NTFY_TOKEN": "",
    }
    fil = "svky-uppdatera-staging.sh" if staging else "svky-promotera.sh"
    return subprocess.run(
        ["bash", str(yta / "drift" / fil), *args],
        capture_output=True,
        text=True,
        env=miljo,
        timeout=30,
    )


def _dockerlogg(yta):
    fil = yta / "docker.log"
    return fil.read_text() if fil.exists() else ""


def _steg(yta):
    return json.loads((yta / "steg/promotera.json").read_text())


def _utan_byte(yta):
    assert PROD in (yta / ".env").read_text()
    assert " up -d " not in _dockerlogg(yta)


def test_torrkorning_anvander_backup_utan_bestaende_skrivningar(arbetsyta):
    r = _kor(arbetsyta)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Inga namnkrockar." in r.stdout and "Torrkörning" in r.stdout
    _utan_byte(arbetsyta)
    assert not (arbetsyta / "backups").exists()
    assert not (arbetsyta / ".env.forra").exists()
    assert not list((arbetsyta / "steg").iterdir())


def test_osignerad_kandidat_stoppar_fore_inventering(arbetsyta):
    (arbetsyta / "avvisad-signatur").touch()
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0 and "signatur" in r.stdout
    assert " run " not in _dockerlogg(arbetsyta)
    assert not (arbetsyta / "backups").exists()
    _utan_byte(arbetsyta)


def test_olasbar_backup_stoppar_fore_bytet(arbetsyta):
    sqlite = shutil.which("sqlite3")
    assert sqlite
    _skript(
        arbetsyta / "bin/sqlite3",
        "/usr/bin/env bash",
        f"""
        if [[ "$*" == *integrity_check* ]]; then echo malformed; exit 0; fi
        exec {sqlite} "$@"
    """,
    )
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0 and "backupen går inte att läsa" in r.stdout
    _utan_byte(arbetsyta)


@pytest.mark.parametrize("skarpt", [False, True])
def test_kandidatens_inventering_hittar_normaliserad_krock_i_wal(arbetsyta, skarpt):
    db = sqlite3.connect(arbetsyta / "data/links.db")
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO links VALUES (7, ' Gammal ', 3)")
        db.execute("INSERT INTO bundles VALUES (9, 'GAMMAL', 2)")
        db.commit()
        r = _kor(arbetsyta, *(["--ja"] if skarpt else []))
    finally:
        db.close()
    assert r.returncode != 0, r.stdout + r.stderr
    assert "'gammal': link #7" in r.stdout and "bundle #9" in r.stdout
    _utan_byte(arbetsyta)
    if skarpt:
        assert "'gammal': link #7" in _steg(arbetsyta)["fel"]


def test_tjansteutkast_stoppar_ny_appvag(arbetsyta):
    from app.namnkatalog import installera_namnkatalog

    with sqlite3.connect(arbetsyta / "data/links.db") as db:
        installera_namnkatalog(db)
        db.execute("DELETE FROM name_registry WHERE name='swish'")
        db.execute("INSERT INTO name_registry VALUES ('swish', 'service', 28)")
    r = _kor(arbetsyta)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "'swish': appväg, service #28" in r.stdout
    _utan_byte(arbetsyta)


def test_fel_i_inventeringen_stoppar_ocksa(arbetsyta):
    _scenario(arbetsyta, inventeringsfel=True)
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0 and "namninventering gick inte att köra" in r.stdout
    _utan_byte(arbetsyta)


def test_nyare_utcheckning_mot_aldre_staging_stoppar_med_bada_commitarna(arbetsyta):
    kandidat = _git(arbetsyta, "rev-parse", "--short=8", "HEAD")
    _commit(arbetsyta, "Nyare driftkod", "--allow-empty")
    head = _git(arbetsyta, "rev-parse", "--short=8", "HEAD")
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0 and "Utcheckningen ligger före staging" in r.stdout
    assert f"{head} (Nyare driftkod)" in r.stdout
    assert f"{kandidat} (Matchande driftkod)" in r.stdout
    _utan_byte(arbetsyta)
    assert not (arbetsyta / "backups").exists()


@pytest.mark.parametrize("fil", ["docker-compose.yml", "drift/svky-promotera.sh"])
def test_lokal_driftfil_avviker_trots_matchande_head(arbetsyta, fil):
    with (arbetsyta / fil).open("a") as f:
        f.write("\n# Lokal ändring\n")
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0 and f"Driftfilen {fil} avviker" in r.stdout
    _utan_byte(arbetsyta)


@pytest.mark.parametrize(
    ("scenario", "besked"),
    [
        ({"stage_config_image": PROD}, "Effektiv Compose använder inte kandidatens digest"),
        ({"prod_config_publicering_av": True}, "Effektiv Compose saknar TJANS_PUBLICERING=1"),
        ({"stage_hash": "annan-hash"}, "stagings körande app avviker"),
    ],
)
def test_effektiv_compose_och_korande_staging_maste_matcha(arbetsyta, scenario, besked):
    _scenario(arbetsyta, **scenario)
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0 and besked in r.stdout
    _utan_byte(arbetsyta)


def test_samma_digest_i_env_men_annan_korande_prod_stoppar(arbetsyta):
    (arbetsyta / ".env").write_text(f"SVKY_IMAGE={KANDIDAT}\n")
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0 and "produktionens körande app avviker" in r.stdout
    assert " up -d " not in _dockerlogg(arbetsyta)


def test_samma_digest_med_matchande_korande_prod_hoppar_over_byte(arbetsyta):
    (arbetsyta / ".env").write_text(f"SVKY_IMAGE={KANDIDAT}\n")
    _scenario(arbetsyta, prod_image=KANDIDAT)
    r = _kor(arbetsyta, "--ja")
    assert r.returncode == 0 and "redan den versionen" in r.stdout
    assert not (arbetsyta / "backups").exists()
    assert " up -d " not in _dockerlogg(arbetsyta)


def test_pullfel_lamnar_env_och_app_ororda(arbetsyta):
    _scenario(arbetsyta, pull_fel=True)
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0 and "kunde inte hämta kandidatens image" in r.stdout
    _utan_byte(arbetsyta)


@pytest.mark.parametrize("scenario", [{}, {"startfel": 1}, {"signal": True}])
def test_backar_vid_fel_efter_envbytet_med_oforandrat_schema(arbetsyta, scenario):
    _scenario(arbetsyta, **scenario)
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0, r.stdout + r.stderr
    assert f"Tillbaka på {PROD}" in r.stdout, r.stdout + r.stderr
    assert PROD in (arbetsyta / ".env").read_text()
    assert list((arbetsyta / "backups").glob("*.db"))
    assert _steg(arbetsyta)["utfall"] == "fel"


@pytest.mark.parametrize(
    ("scenario", "schema"),
    [
        ({"andra_schema": True}, "[7, 16, 17]"),
        ({"tappa_schema": True}, "[okänt]"),
    ],
)
def test_backar_inte_om_schemalistan_andrats_eller_inte_kan_lasas(arbetsyta, scenario, schema):
    _scenario(arbetsyta, **scenario)
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0, r.stdout + r.stderr
    assert "Schemat före var [7, 17]" in r.stdout and f"Schemat nu är {schema}" in r.stdout
    assert f".env anger {KANDIDAT}" in r.stdout and f"Docker visar {KANDIDAT}" in r.stdout
    assert KANDIDAT in (arbetsyta / ".env").read_text()
    assert _steg(arbetsyta)["utfall"] == "fel"


def test_misslyckad_backning_visar_bade_env_och_container(arbetsyta):
    _scenario(arbetsyta, backfel=True)
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0, r.stdout + r.stderr
    assert f".env anger {PROD}" in r.stdout and f"Docker visar {KANDIDAT}" in r.stdout
    assert ".env.forra" in _steg(arbetsyta)["fel"]


def test_frisk_app_utan_wal_ger_fel_i_tjansteberedskap(arbetsyta):
    (arbetsyta / "frisk").touch()
    _scenario(arbetsyta, wal_fel=1)
    r = _kor(arbetsyta, "--ja")
    assert r.returncode != 0, r.stdout + r.stderr
    steg = _steg(arbetsyta)
    assert "hälsa" in steg["klara"] and "tjänsteberedskap" not in steg["klara"]
    assert "WAL/SHM" in steg["fel"]


def test_lyckad_promotering_visar_hela_forloppet(arbetsyta):
    (arbetsyta / "frisk").touch()
    r = _kor(arbetsyta, "--ja")
    assert r.returncode == 0, r.stdout + r.stderr
    assert KANDIDAT in (arbetsyta / ".env").read_text()
    forlopp = _steg(arbetsyta)
    assert forlopp["klara"] == forlopp["alla"]
    assert forlopp["utfall"] == "klar" and forlopp["pagaende"] is None
    assert forlopp["uppdaterad"]
    assert (arbetsyta / "steg/promotera.json").stat().st_mode & 0o004
    logg = _dockerlogg(arbetsyta)
    assert logg.index("app.namninventering") < logg.index(" up -d ")


def test_staging_vagrar_ny_image_med_aldre_driftkod(arbetsyta, tmp_path_factory):
    gammal = _git(arbetsyta, "rev-parse", "HEAD")
    origin = tmp_path_factory.mktemp("origin")
    _git(arbetsyta, "clone", "-q", str(arbetsyta), str(origin))
    _commit(origin, "Ny stagingkandidat", "--allow-empty")
    ny = _git(origin, "rev-parse", "HEAD")
    _git(arbetsyta, "remote", "add", "origin", str(origin))
    _scenario(arbetsyta, revision=ny, stage_image=PROD)
    (arbetsyta / ".env.staging").write_text(f"SVKY_IMAGE={PROD}\n")
    r = _kor(arbetsyta, staging=True)
    assert r.returncode == 42, r.stdout + r.stderr
    assert f"{gammal[:8]} (Matchande driftkod)" in r.stdout
    assert f"{ny[:8]} (Ny stagingkandidat)" in r.stdout
    assert "Hämta driftkod" in r.stdout
    assert _git(arbetsyta, "rev-parse", "HEAD") == gammal
    git_status = subprocess.run(
        ["git", "-C", str(arbetsyta), "cat-file", "-e", ny], capture_output=True
    )
    assert git_status.returncode != 0, "timern skrev kandidatens Git-objekt till utcheckningen"
    assert PROD in (arbetsyta / ".env.staging").read_text()
    assert " up -d " not in _dockerlogg(arbetsyta)


@pytest.mark.parametrize(
    ("scenario", "kod", "besked"),
    [
        ({}, 43, "Bygget för "),
        ({"revision": ""}, 44, "saknar en giltig OCI-revision"),
        ({"revisionsfel": "No such image"}, 45, "Kunde inte läsa imagens OCI-revision"),
        ({"revisionsfel": "dial tcp: lookup docker: no such host"}, 47, "Nätfel"),
    ],
)
def test_staging_anger_varfor_revisionen_inte_matchar(arbetsyta, scenario, kod, besked):
    _commit(arbetsyta, "Driftkod före bygget", "--allow-empty")
    head = _git(arbetsyta, "rev-parse", "--short=8", "HEAD")
    _scenario(arbetsyta, **scenario)
    envfil = arbetsyta / ".env.staging"
    env_fore = envfil.read_bytes()
    r = _kor(arbetsyta, staging=True)
    assert r.returncode == kod, r.stdout + r.stderr
    sparat = (arbetsyta / "steg/staging-revision.txt").read_text()
    assert sparat.startswith(f"{kod}\n") and besked in sparat and besked in r.stdout
    assert "Hämta driftkod" not in sparat
    if kod == 43:
        assert f"Bygget för {head} (Driftkod före bygget) är inte klart." in sparat
    assert envfil.read_bytes() == env_fore
    assert " up -d " not in _dockerlogg(arbetsyta)


@pytest.mark.parametrize(("envdigest", "startfel"), [(PROD, 0), (PROD, 1), (KANDIDAT, 0)])
def test_staging_startar_matchande_image_och_redovisar_fel(arbetsyta, envdigest, startfel):
    (arbetsyta / ".env.staging").write_text(f"SVKY_IMAGE={envdigest}\n")
    (arbetsyta / ".env.staging.forra").write_text(f"SVKY_IMAGE={PROD}\n")
    (arbetsyta / "frisk").touch()
    minnesfil = arbetsyta / "osignerad-sedan"
    minnesfil.write_text(f"{KANDIDAT} 123\n")
    _scenario(arbetsyta, stage_image=PROD, stage_startfel=startfel)
    r = _kor(arbetsyta, staging=True)
    assert r.returncode == startfel, r.stdout + r.stderr
    assert KANDIDAT in (arbetsyta / ".env.staging").read_text()
    assert PROD in (arbetsyta / ".env.staging.forra").read_text()
    assert not minnesfil.exists()
    if startfel:
        assert f".env.staging anger {KANDIDAT}" in r.stdout
        assert f"Docker visar {KANDIDAT}" in r.stdout
