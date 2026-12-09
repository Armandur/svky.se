from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer

from app import tjanster
from app.config import SECRET_KEY
from app.csrf import get_csrf_secret, validate_csrf_token
from app.database import get_db
from app.deps import get_admin_or_redirect
from app.namnkatalog import normalisera_namn
from app.templating import templates
from app.tjansterevision import las_onskad_revision
from app.tjanstestatus import las_status

_Admin = Annotated[dict, Depends(get_admin_or_redirect)]

router = APIRouter(prefix="/tjanster")
_signering = URLSafeTimedSerializer(SECRET_KEY, salt="tjansteforhandsvisning")
_GRANSKNINGSALDER = 15 * 60
_ÅTGÄRDER = {
    "aktivera": "Aktivera",
    "inaktivera": "Inaktivera",
    "aterstall": "Återställ",
}


def _appnamn(request):
    return {
        normalisera_namn(segment)
        for route in request.app.routes
        if (segment := route.path.split("/", 2)[1]) and "{" not in segment
    }


def _rendera(request, user, mall, statuskod=200, **data):
    return templates.TemplateResponse(
        request,
        f"admin/{mall}.html",
        {"user": user, **data},
        status_code=statuskod,
        headers={"Cache-Control": "private, no-store"},
    )


def _till_detalj(service_id):
    return RedirectResponse(f"/admin/tjanster/{service_id}", status_code=303)


def _tjanst(db, service_id):
    rad = tjanster.hamta_tjanst(db, service_id)
    if rad is None:
        raise HTTPException(404)
    return rad


async def _falt(request, *namn):
    async with request.form() as form:
        token = form.get("csrf_token")
        if not isinstance(token, str) or not validate_csrf_token(token, get_csrf_secret(request)):
            raise HTTPException(403)
        vantade = {*namn, "csrf_token"}
        if set(form) != vantade or len(form.multi_items()) != len(vantade):
            raise tjanster.Tjanstefel("Formuläret innehåller fel fält. Öppna sidan igen.", 400)
        falt = {nyckel: form[nyckel] for nyckel in namn}
        if not all(isinstance(varde, str) for varde in falt.values()):
            raise tjanster.Tjanstefel("Formuläret innehåller fel fält. Öppna sidan igen.", 400)
        return falt


def _logga_fel(user, atgard, service_id, fel):
    with get_db(write_lock=True) as db:
        tjanster.logga(db, user["id"], atgard, service_id, utfall="Avvisad", orsak=str(fel))


def _lista(request, user, fel=None):
    with get_db() as db:
        poster = tjanster.lista_tjanster(db)
        onskad, _ = las_onskad_revision(db)
    return _rendera(
        request,
        user,
        "tjanster",
        fel.statuskod if fel else 200,
        poster=poster,
        status=las_status(),
        onskad=onskad,
        fel=fel,
    )


def _detalj(request, user, service_id, fel=None):
    with get_db() as db:
        db.execute("BEGIN")
        post = _tjanst(db, service_id)
        revisioner = tjanster.historik(db, service_id)
        audit = tjanster.audit(db, service_id)
        onskad, _ = las_onskad_revision(db)
    return _rendera(
        request,
        user,
        "tjanstedetalj",
        fel.statuskod if fel else 200,
        post=post,
        revisioner=revisioner,
        audit=audit,
        status=las_status(),
        onskad=onskad,
        fel=fel,
    )


@router.get("")
def lista(request: Request, user: _Admin):
    return _lista(request, user)


@router.post("")
async def skapa(request: Request, user: _Admin):
    try:
        falt = await _falt(request, "prefix", "target_id")
        with get_db(write_lock=True) as db:
            service_id = tjanster.skapa_utkast(
                db, **falt, appnamn=_appnamn(request), status=las_status()
            )
            tjanster.logga(
                db,
                user["id"],
                "Skapa utkast",
                service_id,
                utfall="Sparat",
                target_id=falt["target_id"],
            )
    except tjanster.Tjanstefel as fel:
        _logga_fel(user, "Skapa utkast", None, fel)
        return _lista(request, user, fel)
    return _till_detalj(service_id)


@router.get("/{service_id}")
def detalj(request: Request, service_id: int, user: _Admin):
    return _detalj(request, user, service_id)


@router.post("/{service_id}/utkast")
async def spara_utkast(request: Request, service_id: int, user: _Admin):
    try:
        falt = await _falt(request, "target_id", "utkastversion")
        with get_db(write_lock=True) as db:
            post = _tjanst(db, service_id)
            tjanster.byt_utkast(db, post, **falt, status=las_status())
            tjanster.logga(
                db,
                user["id"],
                "Spara utkast",
                service_id,
                utfall="Sparat",
                target_id=falt["target_id"],
                tidigare_mal=post["utkast"],
            )
    except tjanster.Tjanstefel as fel:
        _logga_fel(user, "Spara utkast", service_id, fel)
        return _detalj(request, user, service_id, fel)
    return _till_detalj(service_id)


def _forslag(db, post, atgard, revision):
    if atgard == "aktivera" and post["utkast"]:
        return post["utkast"], post["utkastversion"], True
    if atgard == "inaktivera" and post["aktiv"]:
        return post["target_id"], post["revision"], False
    if atgard == "aterstall":
        kand = db.execute(
            "SELECT target_id, aktiv FROM service_revisions WHERE service_id=? AND revision=?",
            (post["id"], revision),
        ).fetchone()
        if kand and revision != post["revision"]:
            return kand["target_id"], revision, bool(kand["aktiv"])
    raise tjanster.Tjanstefel("Det finns ingen sådan ändring att granska.")


def _granskningsdata(db, request, user, post, atgard, forslag, onskad, status):
    target_id, kalla, aktiv = forslag
    mal = None
    if atgard != "inaktivera":
        tjanster.kontrollera_prefix(db, post["prefix"], _appnamn(request), post["id"])
        mal = tjanster.kontrollera_mal(status, target_id)
    return {
        "admin_id": user["id"],
        "service_id": post["id"],
        "atgard": atgard,
        "aktiv": aktiv,
        "kalla": kalla,
        "prefix": post["prefix"],
        "target_id": target_id,
        "namn": mal["namn"] if mal else None,
        "onskad_revision": onskad,
    }


def _forhandsvisning(request, user, service_id, atgard, revision, konflikt=None):
    status = las_status()
    with get_db() as db:
        db.execute("BEGIN")
        post = _tjanst(db, service_id)
        onskad, _ = las_onskad_revision(db)
        target_id = None
        aktiv = None
        signatur = None
        hinder = None
        try:
            forslag = _forslag(db, post, atgard, revision)
            target_id, _, aktiv = forslag
            granskat = _granskningsdata(db, request, user, post, atgard, forslag, onskad, status)
            signatur = _signering.dumps(granskat)
        except tjanster.Tjanstefel as fel:
            hinder = fel
    return _rendera(
        request,
        user,
        "tjansteforhandsvisning",
        konflikt.statuskod if konflikt else 200,
        post=post,
        atgard=atgard,
        rubrik=_ÅTGÄRDER[atgard],
        revision=revision,
        onskad=onskad,
        target_id=target_id,
        aktiv=aktiv,
        mal=status["mal"].get(target_id) if status else None,
        status=status,
        hinder=hinder,
        konflikt=konflikt,
        signatur=signatur,
    )


def _kontrollera_atgard(atgard, revision):
    if atgard not in _ÅTGÄRDER or (atgard == "aterstall") != (revision is not None):
        raise HTTPException(404)


@router.get("/{service_id}/forhandsvisa/{atgard}")
def forhandsvisa(
    request: Request, service_id: int, atgard: str, user: _Admin, revision: int | None = None
):
    _kontrollera_atgard(atgard, revision)
    return _forhandsvisning(request, user, service_id, atgard, revision)


def _las_signatur(signatur):
    try:
        return _signering.loads(signatur, max_age=_GRANSKNINGSALDER)
    except BadSignature as fel:
        raise tjanster.Tjanstefel(tjanster.GRANSKA_IGEN) from fel


@router.post("/{service_id}/forhandsvisa/{atgard}")
async def publicera(
    request: Request, service_id: int, atgard: str, user: _Admin, revision: int | None = None
):
    _kontrollera_atgard(atgard, revision)
    try:
        falt = await _falt(request, "granskning")
        granskat = _las_signatur(falt["granskning"])
        with get_db(write_lock=True) as db:
            post = _tjanst(db, service_id)
            onskad, raw = las_onskad_revision(db)
            forslag = _forslag(db, post, atgard, revision)
            aktuellt = _granskningsdata(
                db, request, user, post, atgard, forslag, onskad, las_status()
            )
            if granskat != aktuellt:
                raise tjanster.Tjanstefel(tjanster.GRANSKA_IGEN)
            ny_revision = tjanster.skapa_revision(db, aktuellt, raw)
            tjanster.logga(
                db,
                user["id"],
                _ÅTGÄRDER[atgard],
                service_id,
                utfall="Begärd",
                target_id=aktuellt["target_id"],
                aktiv=aktuellt["aktiv"],
                tidigare_mal=post["target_id"],
                revision=ny_revision,
                tidigare_revision=onskad,
                aterstalld_revision=revision,
            )
    except tjanster.Tjanstefel as fel:
        _logga_fel(user, _ÅTGÄRDER[atgard], service_id, fel)
        return _forhandsvisning(request, user, service_id, atgard, revision, konflikt=fel)
    return _till_detalj(service_id)
