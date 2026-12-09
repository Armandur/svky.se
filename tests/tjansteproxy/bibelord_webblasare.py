import sys
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

origin, cookie, operation, *paths = sys.argv[1:]
LISTA = f"{origin}/admin/tjanster"


def publicera(sida, prefix, mal):
    sida.goto(LISTA)
    sida.get_by_label("Prefix", exact=True).fill(prefix)
    sida.get_by_label("Godkänt mål").select_option(mal)
    sida.get_by_role("button", name="Spara utkast").click()
    sida.get_by_role("link", name="Förhandsvisa aktivering").click()
    expect(sida.get_by_role("heading", name="Förhandsvisning")).to_be_visible()
    expect(sida.get_by_text(f"/{prefix}", exact=True)).to_be_visible()
    sida.get_by_role("button", name="Aktivera", exact=True).click()
    expect(sida.get_by_role("heading", name=f"/{prefix}", exact=True)).to_be_visible()


def oppna_widget(browser, prefix, bredd):
    sida = browser.new_page(viewport={"width": bredd, "height": 844})
    sida.clock.install()
    vag = f"{origin}/{prefix}"
    fel = []
    sida.on("requestfailed", lambda request: fel.append((request.url, request.failure)))
    sida.on("pageerror", lambda error: fel.append(str(error)))
    svar = sida.goto(vag)
    assert svar.status == 200 and sida.url == vag and svar.request.redirected_from is None
    assert svar.headers["content-security-policy"].startswith("sandbox allow-scripts;")
    assert sida.evaluate("self.origin") == "null"
    expect(sida.locator("blockquote")).to_have_text("Första provversen Andra raden")
    expect(sida.locator("figcaption")).to_have_text("Prov 1:1")
    assert sida.evaluate(
        "document.fonts.ready.then(() => Array.from(document.fonts,font => font.status))"
    ) == ["loaded", "loaded"]
    assert sida.locator("figure").evaluate("el => el.style.fontSize")
    assert sida.evaluate("document.documentElement.scrollWidth === innerWidth")
    assert not fel, fel
    return sida, vag, fel


with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
    kontext = browser.new_context(viewport={"width": 390, "height": 844})
    if cookie:
        kontext.add_cookies([{"name": "session", "value": cookie, "url": origin}])
    sida = kontext.new_page()
    if operation == "publicera":
        publicera(sida, "bibelord", "bibelord-rss")
        sida.set_viewport_size({"width": 1280, "height": 850})
        publicera(sida, "andraord", "bibelord-rss")
        publicera(sida, "tjansteprov", "stubb")
    elif operation == "inaktivera":
        sida.goto(LISTA)
        sida.get_by_role("link", name="/bibelord", exact=True).click()
        sida.get_by_role("link", name="Inaktivera", exact=True).click()
        sida.get_by_role("button", name="Inaktivera", exact=True).click()
    elif operation == "aterstall":
        sida.goto(LISTA)
        sida.get_by_role("link", name="/bibelord", exact=True).click()
        sida.get_by_role("link", name="Återställ revision 1", exact=True).click()
        sida.get_by_role("button", name="Återställ", exact=True).click()
        expect(sida.get_by_text("Återställde revision 1", exact=False)).to_be_visible()
    elif operation == "versbyte":
        widgets = [
            oppna_widget(browser, "bibelord", 390),
            oppna_widget(browser, "andraord", 1280),
        ]
        revision = widgets[0][0].locator("#screen-refresh").get_attribute("data-revision")
        kalla, nasta = map(Path, paths)
        nasta.replace(kalla)
        # Vänta på att servern har läst källan innan webbläsarens klocka går vidare.
        for _ in range(50):
            with urlopen(f"{origin}/bibelord/widget/revision", timeout=5) as svar:
                if svar.read().decode() != revision:
                    break
            widgets[0][0].wait_for_timeout(100)
        else:
            raise AssertionError("Serverns revision ändrades inte efter versbytet.")
        for widget, vag, fel in widgets:
            with widget.expect_response(f"{vag}/widget/revision") as revision_svar:
                widget.clock.fast_forward(60_000)
            assert revision_svar.value.status == 200
            expect(widget.locator("blockquote")).to_have_text("Nästa provvers")
            expect(widget.locator("figcaption")).to_have_text("Prov 2:2")
            assert widget.url == vag
            assert not fel, fel
    else:
        raise ValueError(f"Okänt provsteg {operation}")
    browser.close()
