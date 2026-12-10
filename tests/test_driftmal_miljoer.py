import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from test_driftmal import ENHETER, PRODUKTION, SAMLARE, STAGING
from test_driftmal import prov as prov


def _lage(prov, lage):
    prov.lage.write_text(json.dumps(lage))


def _sektion(prov, miljo):
    html = prov.http("GET", "/")[1]
    ankare = miljo.lagesnyckel.replace("_", "-")
    return html.split(f'id="{ankare}">', 1)[1].split("</section>", 1)[0]


def test_samma_mal_id_kan_godkannas_och_aterkallas_i_bada_miljoerna(prov):
    prov.register.write_bytes(b"{  }\n")
    prov.prod_register.write_bytes(b"{ }\n\n")
    prov.samla()
    steg = (
        ("godkann-mal", prov.register, prov.prod_register, {"andra": 8081}),
        ("godkann-mal-produktion", prov.prod_register, prov.register, {"andra": 8082}),
        ("aterkalla-mal", prov.register, prov.prod_register, {}),
        ("aterkalla-mal-produktion", prov.prod_register, prov.register, {}),
    )
    for op, register, andra_registret, vantat in steg:
        fore = andra_registret.read_bytes()
        andra_miljon = STAGING if register == prov.prod_register else PRODUKTION
        andra_kvittot = prov.katalog / andra_miljon.resultat
        tidigare_kvitto = andra_kvittot.read_bytes() if andra_kvittot.exists() else None
        prov.begar(op, "andra", miljo=andra_miljon.namn.lower())
        assert [p.name for p in prov.markorer.iterdir()] == [op]
        process, svar = prov.jobb(op)
        assert process.returncode == 0, svar
        assert {k: m["port"] for k, m in json.loads(register.read_bytes()).items()} == vantat
        assert andra_registret.read_bytes() == fore
        assert (andra_kvittot.read_bytes() if andra_kvittot.exists() else None) == tidigare_kvitto
        miljo = PRODUKTION if register == prov.prod_register else STAGING
        assert svar["besked"] in _sektion(prov, miljo)


@pytest.mark.parametrize("bekrafta", [None, "nej", ["ja", "ja"], ["ja", ""]])
def test_produktionsgodkannande_kraver_exakt_bekraftelse(prov, bekrafta):
    op = "godkann-mal-produktion"
    prov.samla()
    falt = prov.falt("andra", op)
    if bekrafta is None:
        del falt["bekrafta"]
    else:
        falt["bekrafta"] = bekrafta
    kod, svar = prov.http("POST", f"/begar/{op}", falt)
    assert kod == 400
    assert "Kryssa i rutan för att godkänna målet i produktion." in svar
    assert list(prov.markorer.iterdir()) == []


def test_granskningsversionen_ar_bunden_till_miljon(prov):
    prov.samla()
    lage = json.loads(prov.lage.read_text())
    lage[PRODUKTION.lagesnyckel] = lage[STAGING.lagesnyckel]
    _lage(prov, lage)
    falt = {**prov.falt("andra"), "bekrafta": "ja"}
    kod, svar = prov.http("POST", "/begar/godkann-mal-produktion", falt)
    assert kod == 409
    assert "Läget har ändrats." in svar
    assert list(prov.markorer.iterdir()) == []


@pytest.mark.parametrize("miljo", [STAGING, PRODUKTION], ids=["staging", "produktion"])
@pytest.mark.parametrize(
    "fall, fel",
    [
        ("projekt", "fel Compose-etiketter"),
        ("tjanst", "fel Compose-etiketter"),
        ("nat", "fel målnät"),
        ("dubbla-nat", "fel målnät"),
        ("skrivbar", "skrivskyddad registerkatalog"),
        ("korsad", "fel registerkatalog"),
        ("delad", "varsin registerkatalog"),
    ],
)
def test_jobbet_avvisar_felkopplad_publicerare(prov, miljo, fall, fel):
    prod = miljo == PRODUKTION
    annan = STAGING if prod else PRODUKTION
    egna_registret = prov.prod_register if prod else prov.register
    andra_registret = prov.register if prod else prov.prod_register
    egna_registret.write_bytes(b"{  }\n")
    andra_registret.write_bytes(b"{ }\n\n")
    op = "godkann-mal-produktion" if prod else "godkann-mal"
    prov.samla()
    prov.begar(op, "andra")
    publicerare = prov.docker["prod_publicerare" if prod else "publicerare"]
    if fall == "projekt":
        publicerare["Config"]["Labels"]["com.docker.compose.project"] = annan.projekt
    elif fall == "tjanst":
        publicerare["Config"]["Labels"]["com.docker.compose.service"] = "svky"
    elif fall == "nat":
        publicerare["NetworkSettings"]["Networks"] = {annan.nat: {}}
    elif fall == "dubbla-nat":
        publicerare["NetworkSettings"]["Networks"][annan.nat] = {}
    elif fall == "skrivbar":
        publicerare["Mounts"][0]["RW"] = True
    else:
        publicerare["Mounts"][0]["Source"] = str(andra_registret.parent)
        if fall == "delad":
            prov.docker["registerkataloger"][miljo.projekt] = str(andra_registret.parent)
    prov.skriv_docker()
    process, kvitto = prov.jobb(op)
    assert process.returncode == 1
    assert fel in kvitto["besked"]
    assert egna_registret.read_bytes() == b"{  }\n"
    assert andra_registret.read_bytes() == b"{ }\n\n"


def test_gammal_lagesfil_stoppar_bade_formularet_och_jobbet(prov):
    prov.samla()
    op = "godkann-mal-produktion"
    falt = prov.falt("andra", op)
    lage = json.loads(prov.lage.read_text())
    lage["hamtad"] = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    _lage(prov, lage)
    assert prov.http("POST", f"/begar/{op}", falt)[0] == 409
    assert list(prov.markorer.iterdir()) == []
    (prov.markorer / op).write_text("andra")
    process, kvitto = prov.jobb(op)
    assert process.returncode == 1
    assert "Lägesfilen är för gammal." in kvitto["besked"]
    assert not prov.prod_register.exists()


def test_composefel_visar_inte_innehall_fran_env(prov):
    hemlighet = "syntetisk_hemlighet_fran_provets_dotenv"
    (prov.katalog / ".env").write_text(f"SECRET_KEY={hemlighet}\n")
    op = "godkann-mal-produktion"
    prov.samla()
    prov.begar(op, "andra")
    prov.docker["configfel"] = PRODUKTION.projekt
    prov.skriv_docker()
    process, kvitto = prov.jobb(op)
    assert process.returncode == 1
    assert "giltig registerkälla" in kvitto["besked"]
    assert not prov.prod_register.exists()
    samlaren = prov._kor(str(SAMLARE))
    for utdata in (
        process.stdout,
        process.stderr,
        samlaren.stdout,
        samlaren.stderr,
        (prov.katalog / PRODUKTION.resultat).read_text(),
        prov.http("GET", "/lage.json")[1],
        prov.http("GET", "/")[1],
    ):
        assert hemlighet not in utdata


def test_produktion_utan_publicerare_lamnar_staging_redo(prov):
    prov.docker["prod_publicerare"] = None
    prov.skriv_docker()
    prov.samla()
    produktion = _sektion(prov, PRODUKTION)
    assert "Produktion har ingen tillgänglig publicerare." in produktion
    assert 'class="varning"' not in produktion
    assert "Godkänn i produktion" not in produktion
    prov.begar("godkann-mal", "andra")
    assert prov.jobb("godkann-mal")[0].returncode == 0


def test_samlaren_och_utrullningen_tacker_alla_registerenheter(prov):
    utrullning = (SAMLARE.parent / "svky-rulla-ut-drift.sh").read_text()
    installera = re.search(r'ENHETER="([^"]+)"', utrullning)[1].split()
    aktivera = re.search(r'PATHENHETER="([^"]+)"', utrullning)[1].split()
    jamfor = re.search(r"for e in ([^;]+); do\n    _jamfor", SAMLARE.read_text())[1]
    prov.samla()
    lage = json.loads(prov.lage.read_text())
    enheter = list(ENHETER.glob("svky-begaran-*-mal*.path"))
    assert len(enheter) == 4
    for enhet in enheter:
        assert enhet.name in installera
        assert enhet.name in aktivera
        assert enhet.name in jamfor
        assert f"{enhet.stem}=active" in lage["begaran_lagen"].split()
    assert "svky-begaran-tjanstemal@.service" in installera
