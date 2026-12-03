import html
from io import BytesIO

import cairosvg
import pytest
import zxingcpp
from PIL import Image

from app.swish import Swishbetalning, Swishfel, applank, qr_strang, url_strang

MEDDELANDE = "Act Svenska kyrkan (via webb)"
C_REFERENS = "C9001223;;Act+Svenska+kyrkan+%28via+webb%29;2"
URL_REFERENS = (
    "https://app.swish.nu/1/p/sw/?sw=9001223&msg=Act%20Svenska%20kyrkan%20(via%20webb)&src=qr"
)


@pytest.mark.parametrize("mottagare", ["9001223", "900 1223", "90 01 22-3"])
@pytest.mark.parametrize(("kodformat", "referens"), [("c", C_REFERENS), ("url", URL_REFERENS)])
def test_generatorn_kodar_90_nummer_i_bada_formaten(client, mottagare, kodformat, referens):
    params = {
        "mottagare": mottagare,
        "meddelande": MEDDELANDE,
        "fritt_belopp": "1",
        "format": kodformat,
    }

    sida = client.get("/swish", params=params)
    assert sida.status_code == 200
    assert html.escape(referens) in sida.text
    assert 'id="gen-dela" hidden' in sida.text
    assert 'id="gen-utan-applank" >' in sida.text

    data = client.get("/swish-data", params=params).json()
    assert data["lage"] == "ok"
    assert data["mottagare"] == "9001223"
    assert data["kodstrang"] == referens
    assert data["applank"] is None

    for andelse in ("png", "svg"):
        bild = client.get(f"/swish-kod.{andelse}", params=params)
        assert bild.status_code == 200
        png = (
            cairosvg.svg2png(bytestring=bild.content, output_width=900)
            if andelse == "svg"
            else bild.content
        )
        kod = zxingcpp.read_barcode(Image.open(BytesIO(png)).convert("RGB"))
        assert kod is not None
        assert kod.text == referens


@pytest.mark.parametrize("mottagare", ["070 123", "900122", "9101223"])
def test_halvskrivet_nummer_ger_tomlage_men_ingen_bild(client, mottagare):
    params = {"mottagare": mottagare, "fritt_belopp": "1"}
    data = client.get("/swish-data", params=params).json()
    assert data == {"lage": "tom", "fel": None, "kodstrang": None, "applank": None}

    sida = client.get("/swish", params=params)
    assert 'id="gen-fardig" hidden' in sida.text
    assert 'id="gen-fel" >' in sida.text
    assert "sjusiffrigt nummer som börjar på 90" in sida.text
    assert client.get("/swish-kod.png", params=params).status_code == 404
    assert client.get("/swish-kod.svg", params=params).status_code == 404


@pytest.mark.parametrize("mottagare", ["90012233", "90012234567", "90a01223", "90１1223"])
def test_felaktiga_nummer_ger_besked_och_ingen_bild(client, mottagare):
    params = {"mottagare": mottagare, "fritt_belopp": "1"}
    sida = client.get("/swish", params=params)
    assert 'id="gen-fardig" hidden' in sida.text
    assert 'id="gen-fel" >' in sida.text
    data = client.get("/swish-data", params=params).json()
    assert data["lage"] == "fel"
    assert "sjusiffrigt nummer som börjar på 90" in data["fel"]
    assert data["fel"] in sida.text
    assert data["kodstrang"] is None
    assert client.get("/swish-kod.png", params=params).status_code == 404
    assert client.get("/swish-kod.svg", params=params).status_code == 404


def test_ovriga_floeden_kraver_fortfarande_tio_siffror():
    betalning = Swishbetalning("9001223", belopp="100")
    for kodning in (qr_strang, url_strang, applank):
        with pytest.raises(Swishfel, match="tio siffror"):
            kodning(betalning)
