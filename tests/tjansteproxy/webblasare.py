import sys

from playwright.sync_api import expect, sync_playwright

origin = sys.argv[1]
with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
    for bredd in (390, 1280):
        sida = browser.new_page(viewport={"width": bredd, "height": 850})
        laddade = {}
        sida.on("requestfailed", lambda svar, fel=laddade: fel.setdefault(svar.url, svar.failure))
        svar = sida.goto(f"{origin}/bibelord")
        assert svar is not None and svar.status == 200
        expect(sida.locator("#vers")).to_have_text("Provvers")
        expect(sida.locator("body")).to_have_attribute("data-revision", "revision-ett")
        assert sida.evaluate("self.origin") == "null"
        assert (
            sida.evaluate("document.fonts.ready.then(() => [...document.fonts][0].status)")
            == "loaded"
        )
        assert not laddade, laddade
        print(f"Chromium {bredd} px: widget, revision, webbtypsnitt och opak origin.")
        sida.close()
