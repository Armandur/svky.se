"""Admin-routes - sammansatt paket.

Varje submodul hanterar ett ansvarsområde:
  links.py     - länklista, skapa, detalj, aktivera/deaktivera, uppdatera
  users.py     - användarlista, rättigheter, massöverlåtelse, inloggningslänk
  bundles.py   - samlingshantering (visa, redigera, inaktivera, konvertera)
  takeovers.py - överlåtelseförfrågningar (godkänn/avvisa via panel och e-post)
  featured.py  - snabblänkar på startsidan (featured links)
  domains.py   - tillåtna måldomäner för kortlänkar
  gravplatser.py - gravplatsernas sökvägar, låsta när skylten är tryckt
  domain_requests.py - ansökningar om extern länkning
  settings.py  - om-sidan och integritetssidan (markdown-redigering)
  stats.py     - klick- och sidvisningsstatistik
  flytt.py     - flytta allt från en användare, förhandsvisning före flytten
  klick.py     - nollställ en länks klickstatistik, förhandsvisning före radering
  helpers.py   - interna hjälpfunktioner
"""

from fastapi import APIRouter

from . import (
    bundles,
    domain_requests,
    domains,
    featured,
    flytt,
    gravplatser,
    klick,
    links,
    settings,
    stats,
    takeovers,
    tjanster,
    transfers,
    users,
)

router = APIRouter(prefix="/admin")

router.include_router(links.router)
router.include_router(users.router)
router.include_router(bundles.router)
router.include_router(takeovers.router)
router.include_router(featured.router)
router.include_router(domains.router)
router.include_router(settings.router)
router.include_router(stats.router)
router.include_router(transfers.router)
router.include_router(domain_requests.router)
router.include_router(gravplatser.router)
router.include_router(klick.router)
router.include_router(flytt.router)
router.include_router(tjanster.router)
