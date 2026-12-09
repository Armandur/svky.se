"""Promoteringen: att den vägrar rätt saker, och i rätt ordning.

Skillnaden mot en vanlig deploy är kontrollerna, inte kommandona. Proven
riktar sig därför mot dem, och mot ordningen mellan dem - en backup som tas
efter bytet är ingen backup, och en signaturkontroll efter bytet är ingen
grind.
"""

import os
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest

REPOROT = Path(__file__).resolve().parents[1]
SKRIPT = REPOROT / "drift/svky-promotera.sh"
KOD = SKRIPT.read_text()

KANDIDAT = "ghcr.io/armandur/svky.se@sha256:" + "c" * 64
PROD = "ghcr.io/armandur/svky.se@sha256:" + "d" * 64


def _attrapp(sokvag: Path, kropp: str) -> None:
    sokvag.write_text(f"#!/usr/bin/env bash\n{kropp}\n")
    sokvag.chmod(sokvag.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def arbetsyta(tmp_path):
    (tmp_path / "drift").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / ".env").write_text(f"SECRET_KEY=prov\nSVKY_IMAGE={PROD}\n")
    _attrapp(tmp_path / "drift/svky-verifiera.sh", "exit 0")
    # docker-attrapp: ps ger ett id, inspect ger kandidaten
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    _attrapp(bin_ / "docker", f'''
case "$*" in
  run*RESERVED_CODES*)
     # Kandidatens kodlista. Exitkoden läggs i koder-exit.txt så ett prov
     # kan pröva vad som händer när imagen inte går att läsa.
     cat "$SVKY_ARBETSKATALOG/koder.txt" 2>/dev/null || echo '["nyheter","swish"]'
     exit $(cat "$SVKY_ARBETSKATALOG/koder-exit.txt" 2>/dev/null || echo 0) ;;
  *" ps -q svky"*) echo "container123" ;;
  *inspect*revision*) echo "abc1234" ;;
  *inspect*) echo "{KANDIDAT}" ;;
  *) echo "docker $*" >> "$PWD/docker-anrop.log" ;;
esac
''')
    # Schemafrågan besvaras ur en fil, en rad per anrop, så ett prov kan
    # låta schemat flytta sig mitt i körningen.
    (tmp_path / "schemasvar.txt").write_text("7\n7\n")
    _attrapp(bin_ / "sqlite3", '''
case "$*" in
  *integrity_check*) echo ok ;;
  *sqlite_schema*) echo 0 ;;
  *"FROM links WHERE lower(trim(code"*)
     # Krockarna, en rad per träff. Exitkoden separat: tom utdata från en
     # FALLERAD fråga får aldrig läsas som "inga krockar".
     cat "$SVKY_ARBETSKATALOG/krockar.txt" 2>/dev/null || true
     exit $(cat "$SVKY_ARBETSKATALOG/krockar-exit.txt" 2>/dev/null || echo 0) ;;
  *schema_version*)
     n=$(cat "$SVKY_ARBETSKATALOG/schemaraknare" 2>/dev/null || echo 1)
     sed -n "${n}p" "$SVKY_ARBETSKATALOG/schemasvar.txt"
     echo $((n + 1)) > "$SVKY_ARBETSKATALOG/schemaraknare" ;;
esac''')
    _attrapp(bin_ / "curl", "exit 1")  # hälsan svarar aldrig
    # Kör alla hälsokontroller utan att vänta mellan försöken.
    _attrapp(bin_ / "sleep", "exit 0")
    return tmp_path


def _kor(arbetsyta: Path, *args) -> subprocess.CompletedProcess:
    miljo = {
        **os.environ,
        "PATH": f"{arbetsyta / 'bin'}:{os.environ['PATH']}",
        "SVKY_ARBETSKATALOG": str(arbetsyta),
        "SVKY_STEGKATALOG": os.devnull,
        "SVKY_PROD_VANTA": "1",
    }
    return subprocess.run(
        ["bash", str(SKRIPT), *args], capture_output=True, text=True,
        env=miljo, timeout=60,
    )


def test_torrkorning_andrar_ingenting(arbetsyta):
    """Utan --ja ska skriptet bara berätta. Ett verktyg som gör något innan
    man bett om det slutar man köra."""
    r = _kor(arbetsyta)

    assert r.returncode == 0
    assert "Torrkörning" in r.stdout
    assert PROD in (arbetsyta / ".env").read_text(), "bytte version utan --ja"


def test_osignerad_kandidat_stoppar_allt(arbetsyta):
    _attrapp(arbetsyta / "drift/svky-verifiera.sh", 'echo "no signatures found"; exit 10')

    r = _kor(arbetsyta, "--ja")

    assert r.returncode != 0
    assert PROD in (arbetsyta / ".env").read_text(), "bytte trots avvisad signatur"
    assert not (arbetsyta / "backups").exists(), "tog backup innan signaturen var godkänd"


def test_olasbar_backup_stoppar_bytet(arbetsyta):
    """En backup som inte går att läsa är ingen backup. Kontrollen sker före
    bytet, så ingenting ska ha ändrats när den faller."""
    _attrapp(arbetsyta / "bin/sqlite3",
             'case "$*" in *sqlite_schema*) echo 0 ;; *integrity_check*) echo "malformed" ;; esac')

    r = _kor(arbetsyta, "--ja")

    assert r.returncode != 0
    assert "går inte att läsa" in r.stdout
    assert PROD in (arbetsyta / ".env").read_text()


def test_rullar_tillbaka_nar_halsan_uteblir(arbetsyta):
    """Omvänd avvägning mot staging: en trasig produktion får inte stå kvar
    medan någon felsöker. Gäller när schemat är OFÖRÄNDRAT."""
    r = _kor(arbetsyta, "--ja")

    assert r.returncode != 0
    assert "Rullar tillbaka" in r.stdout
    assert PROD in (arbetsyta / ".env").read_text(), "lämnade produktionen på den nya"


# Migrationerna körs av appen vid uppstart, så den nya versionen kan hinna
# flytta schemat innan hälsan faller. En tyst återgång sätter då den GAMLA
# appen mot ett NYARE schema, och _drop_col finns redan i kodbasen.
def test_rullar_INTE_tillbaka_nar_schemat_flyttat_sig(arbetsyta):
    (arbetsyta / "schemasvar.txt").write_text("7\n8\n")

    r = _kor(arbetsyta, "--ja")

    assert r.returncode != 0
    assert "RULLAR INTE TILLBAKA" in r.stdout
    assert "7 till 8" in r.stdout
    ny = (arbetsyta / ".env").read_text()
    assert KANDIDAT in ny, "rullade tillbaka trots att schemat ändrats"
    assert "backups/" in r.stdout, "sa inte var dumpen finns"


def test_schemaversionen_lases_fore_bytet():
    """Läses den efter bytet har migrationen redan kört, och jämförelsen
    mäter ingenting."""
    fore = KOD.index("SCHEMA_FORE=")
    byte = KOD.index("docker compose up -d svky")
    assert fore < byte


def test_gor_ingenting_nar_versionen_redan_kors(arbetsyta):
    (arbetsyta / ".env").write_text(f"SECRET_KEY=prov\nSVKY_IMAGE={KANDIDAT}\n")

    r = _kor(arbetsyta, "--ja")

    assert r.returncode == 0
    assert "redan den versionen" in r.stdout


# --- ordningen i koden, inte bara utfallet -------------------------------

def test_signaturen_kontrolleras_fore_backupen_och_bytet():
    verifiera = KOD.index("svky-verifiera.sh")
    backup = KOD.index(".backup")
    byte = KOD.index("docker compose up -d svky")
    assert verifiera < backup < byte, "kontrollerna sker i fel ordning"


def test_foregaende_version_loggas_fore_bytet():
    """Efteråt är den borta ur env-filen, och vägen tillbaka med den."""
    loggning = KOD.index("Föregående version")
    byte = KOD.index("docker compose up -d svky")
    assert loggning < byte


def test_kandidaten_lases_ur_containern_inte_ur_env_filen():
    """En kandidat från i förrgår säger ingenting om det som körs nu."""
    assert "docker inspect --format '{{.Config.Image}}'" in KOD
    assert 'KANDIDAT=$(grep' not in KOD


def test_databasen_nedgraderas_aldrig():
    """En alembic-liknande nedgradering kan kasta data. Rollbacken rör bara
    appen, och det ska synas i koden."""
    assert "up -d svky" in KOD
    for ord_ in ("downgrade", "restore", "DROP TABLE"):
        assert ord_ not in KOD


def test_regeln_star_dar_migrationer_skrivs():
    """En regel i en doc ingen öppnar är ingen regel. Den ska stå i
    kommentaren ovanför MIGRATIONS-listan också."""
    db = (REPOROT / "app/database.py").read_text()
    assert "BAKÅTKOMPATIBEL" in db
    assert "docs/migrationer.md" in db
    assert (REPOROT / "docs/migrationer.md").exists()


def test_krockande_kod_stoppar_promoteringen(arbetsyta):
    """En kod som reserveras i efterhand tar en adress någon kan ha tryckt.

    Efter bytet skuggar sidan länken och den slutar gå att klicka på - tyst,
    för ingenting i appen märker det. Grinden ska stå före bytet, inte efter.
    """
    (arbetsyta / "krockar.txt").write_text("links: nyheter (status 3, ägare 4)\n")

    r = _kor(arbetsyta, "--ja")

    assert r.returncode != 0
    assert "nyheter" in r.stderr
    assert "AVBRUTET" in r.stdout + r.stderr
    assert not (arbetsyta / "docker-anrop.log").exists() or \
        "compose up" not in (arbetsyta / "docker-anrop.log").read_text()


def test_krocken_syns_redan_i_torrkorningen(arbetsyta):
    """Grinden ligger före --ja. Att först få veta vid skarp körning gör
    torrkörningen till en sämre kopia av den skarpa."""
    (arbetsyta / "krockar.txt").write_text("bundles: swish (status 1, ägare 2)\n")

    r = _kor(arbetsyta)

    assert r.returncode != 0
    assert "swish" in r.stderr
    assert "Torrkörning" not in r.stdout


def test_tjansteutkast_stoppar_ny_appvag(arbetsyta):
    # Utan uppslag i katalogen ger torrkörningen exitkod 0.
    # Använd SQLite på riktigt så provet mäter frågan skriptet bygger.
    from app.namnkatalog import installera_namnkatalog, reservera_tjanstenamn

    sqlite = shutil.which("sqlite3")
    assert sqlite
    (arbetsyta / "bin/sqlite3").unlink()
    with sqlite3.connect(arbetsyta / "data/links.db") as db:
        for tabell in ("links", "bundles"):
            db.execute(f"CREATE TABLE {tabell} (id INTEGER, code TEXT, status INTEGER, owner_id INTEGER)")
        installera_namnkatalog(db)
        reservera_tjanstenamn(db, 28, "Ny-tjanst")
    (arbetsyta / "koder.txt").write_text('["ny-tjanst"]')

    r = _kor(arbetsyta)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "tjänst: ny-tjanst (post 28)" in r.stderr
    assert "Torrkörning" not in r.stdout

    (arbetsyta / "koder.txt").write_text('["ny-tjanst-annat"]')
    r = _kor(arbetsyta)
    assert r.returncode == 0, r.stdout + r.stderr


def test_frageuttag_som_faller_stoppar_ocksa(arbetsyta):
    """En kontroll som faller får aldrig läsas som ett godkänt svar.

    Tom utdata betyder inga krockar, och exakt samma tomma utdata kommer
    från en databas som inte gick att öppna.
    """
    (arbetsyta / "krockar-exit.txt").write_text("1\n")
    (arbetsyta / "krockar.txt").write_text("unable to open database file\n")

    r = _kor(arbetsyta, "--ja")

    assert r.returncode != 0
    assert "kunde inte fråga produktionsdatan" in r.stdout + r.stderr
    # Orsaken ska med i MENINGEN, inte bara till stderr. Meningen är det
    # driftytan visar, och ett fel utan orsak är samma återvändsgränd som
    # en hänvisning till journalen.
    assert "unable to open database" in (r.stdout + r.stderr).lower()


def test_olasbar_image_stoppar_ocksa(arbetsyta):
    """Kodlistan kommer ur kandidaten. Går den inte att läsa vet vi inte
    vilka koder som blir upptagna - och då ska ingenting bytas."""
    (arbetsyta / "koder-exit.txt").write_text("1\n")

    r = _kor(arbetsyta, "--ja")

    assert r.returncode != 0
    assert "kunde inte läsa reserverade koder" in r.stdout + r.stderr


def test_ren_kontroll_slapper_igenom(arbetsyta):
    """Utan det här provet hade en trasig kontroll sett ut som ett
    fungerande skydd: allt stoppas, alltså inga krockar släpps förbi."""
    r = _kor(arbetsyta)

    assert r.returncode == 0
    assert "inga krockar" in r.stdout
    assert "Torrkörning" in r.stdout


def test_bada_tabellerna_fragas():
    """Både links och bundles har unika koder. En krock i endera är en länk
    någon tryckt som slutar fungera."""
    assert "rad('links')" in KOD
    assert "rad('bundles')" in KOD
    assert "FROM {tabell} WHERE lower(trim(code" in KOD


def test_databasen_lases_pa_varden_inte_i_containern():
    """Första ansatsen monterade databasen read-only i kandidaten och föll:
    SQLite behöver skapa en -shm-fil bredvid en WAL-databas även för att
    läsa. Felet såg ut som saknad läsrätt."""
    assert "-v " not in KOD[KOD.index("2b."):KOD.index("Reserverade:")]
    assert "sqlite3 -readonly -separator" in KOD


def test_bara_stdout_fangas_fran_imagen():
    """Appen skriver en UserWarning om SECRET_KEY vid import. Med 2>&1 hade
    en LYCKAD kontroll rapporterats som en krock."""
    avsnitt = KOD[KOD.index("KODER=$(docker run"):KOD.index("Bygg SQL")]
    assert "2>/dev/null" in avsnitt
    assert "2>&1" not in avsnitt


def test_kontrollen_fragar_kandidatens_lista():
    """Det är den NYA versionen som avgör vilka koder som blir upptagna.
    Frågas den gamla listan missas precis de koder som just tillkommit."""
    assert '--entrypoint python "$KANDIDAT"' in KOD
    assert "from app.config import RESERVED_CODES" in KOD


def test_kontrollen_ligger_fore_bytet():
    """Ordningen är hela poängen. En kontroll efter docker compose up är
    ingen grind, bara en efterhandsanmärkning."""
    assert KOD.index("RESERVED_CODES") < KOD.index('mv "$TMP" "$ENVFIL"')
    assert KOD.index("RESERVED_CODES") < KOD.index('!= "--ja"')


def _steg(arbetsyta: Path) -> dict:
    import json

    fil = arbetsyta / "steg/promotera.json"
    return json.loads(fil.read_text()) if fil.exists() else {}


@pytest.fixture
def stegyta(arbetsyta):
    """Arbetsytan med stegfilen pekad in i tmp_path."""
    (arbetsyta / "steg").mkdir()
    return arbetsyta


def _kor_med_steg(arbetsyta: Path, *args) -> subprocess.CompletedProcess:
    miljo = {
        **os.environ,
        "PATH": f"{arbetsyta / 'bin'}:{os.environ['PATH']}",
        "SVKY_ARBETSKATALOG": str(arbetsyta),
        "SVKY_STEGKATALOG": str(arbetsyta / "steg"),
        "SVKY_PROD_VANTA": "1",
    }
    return subprocess.run(
        ["bash", str(SKRIPT), *args], capture_output=True, text=True,
        env=miljo, timeout=60,
    )


def test_forloppet_bockar_av_stegen(stegyta):
    """Driftytan stod tyst i minuter och sa sedan bara att versionen var
    oförändrad. Stegen är svaret på vad som faktiskt hände under tiden."""
    _kor_med_steg(stegyta, "--ja")

    forlopp = _steg(stegyta)

    assert forlopp["klara"][:3] == ["kandidat", "signatur", "reserverade koder"]
    assert "backup" in forlopp["klara"]
    assert forlopp["alla"][-1] == "klar"


def test_stoppad_kod_syns_som_fel_i_forloppet(stegyta):
    """Orsaken ska stå i förloppet, inte bara i journalen.

    Det var hela poängen: en promotering som stoppades sa 'produktionens
    version är oförändrad, läs journalen' och ingenting mer.
    """
    (stegyta / "krockar.txt").write_text("links: nyheter (status 3, ägare 4)\n")

    _kor_med_steg(stegyta, "--ja")

    forlopp = _steg(stegyta)
    assert forlopp["utfall"] == "fel"
    # Krocken själv, inte bara "något gick fel". Meningen är det driftytan
    # visar, och den ska räcka för att veta vilken länk som stod i vägen.
    assert "nyheter" in forlopp["fel"]
    assert "ägare 4" in forlopp["fel"]
    # Signaturen hann bli klar, kodkontrollen inte. Skillnaden är det som
    # säger var det tog stopp.
    assert "signatur" in forlopp["klara"]
    assert "reserverade koder" not in forlopp["klara"]


def test_rollback_star_inte_i_steglistan():
    """Rollback hör till felvägen. I 'steg X av N' för en lyckad publicering
    hade den fått listan att se längre ut än den är."""
    assert "rollback" not in KOD[KOD.index("STEG_ALLA=("):KOD.index("STEG_KLARA=()")]


def test_tidsstampeln_skrivs_vid_varje_steg(stegyta):
    """'startad' ensam rör sig aldrig, och ett dött jobb hade sett pågående
    ut för evigt."""
    _kor_med_steg(stegyta)

    assert _steg(stegyta)["uppdaterad"]


def test_stegfilen_ar_lasbar_for_ytan(stegyta):
    """Ytan kör som någon annan än jobbet. En fil den inte kan läsa är samma
    sak som ingen fil."""
    _kor_med_steg(stegyta)

    lage = (stegyta / "steg/promotera.json").stat().st_mode
    assert lage & stat.S_IROTH, "stegfilen är inte läsbar för andra"


def test_avslutat_jobb_sager_klar(stegyta):
    """Ett jobb som gått hela vägen ska inte stå kvar som pågående.

    Felsökningsdatan bär utfallet, och 'kor' för en avslutad promotering
    säger att något fortfarande händer.
    """
    (stegyta / "bin/curl").write_text("#!/usr/bin/env bash\nexit 0\n")
    (stegyta / "bin/curl").chmod(0o755)

    _kor_med_steg(stegyta, "--ja")

    forlopp = _steg(stegyta)
    assert forlopp["klara"] == forlopp["alla"]
    assert forlopp["utfall"] == "klar"
    assert forlopp["pagaende"] is None
