import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from app.namnkatalog import (
    installera_namnkatalog,
    kontrollera_namn,
    oppna_for_inventering,
    synka_appnamn,
)
from app.tjanster import installera_tjanster
from app.tjansterevision import installera_tjansterevision

DATABASE_PATH = os.environ.get("DATABASE_PATH", "data/links.db")

# Kommaseparerade adresser som ska vara admin. Läses vid varje uppstart.
# Finns för miljöer med färsk databas - staging seedas om, och att köra en
# UPDATE för hand efter varje omstart är ett handgrepp som glöms bort.
ADMIN_EMAILS = os.environ.get("ADMIN_EMAILS", "")


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")  # P2.3: bättre läs/skriv-samtidighet
    conn.execute("PRAGMA synchronous = NORMAL")  # snabbare, crash-safe i WAL
    return conn


@contextmanager
def get_db(*, write_lock: bool = False):
    conn = get_connection()
    try:
        if write_lock:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    databas = Path(DATABASE_PATH)
    if databas.is_file():
        with oppna_for_inventering(databas) as lasare:
            kontrollera_namn(lasare)
    os.makedirs(
        os.path.dirname(DATABASE_PATH) if os.path.dirname(DATABASE_PATH) else ".", exist_ok=True
    )
    with get_connection() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id         INTEGER PRIMARY KEY,
                email      TEXT UNIQUE NOT NULL,
                is_admin   INTEGER DEFAULT 0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                last_login DATETIME
            );

            CREATE TABLE IF NOT EXISTS links (
                id           INTEGER PRIMARY KEY,
                code         TEXT UNIQUE NOT NULL,
                target_url   TEXT NOT NULL,
                owner_id     INTEGER REFERENCES users(id),
                status       INTEGER DEFAULT 0,
                note         TEXT,
                created_at   DATETIME DEFAULT CURRENT_TIMESTAMP,
                last_used_at DATETIME
            );

            CREATE TABLE IF NOT EXISTS tokens (
                id         INTEGER PRIMARY KEY,
                token      TEXT UNIQUE NOT NULL,
                user_id    INTEGER REFERENCES users(id),
                link_id    INTEGER REFERENCES links(id),
                purpose    TEXT NOT NULL,
                expires_at DATETIME NOT NULL,
                used_at    DATETIME
            );

            CREATE TABLE IF NOT EXISTS clicks (
                id         INTEGER PRIMARY KEY,
                link_id    INTEGER REFERENCES links(id),
                clicked_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id         INTEGER PRIMARY KEY,
                action     TEXT NOT NULL,
                actor_id   INTEGER REFERENCES users(id),
                link_id    INTEGER REFERENCES links(id),
                detail     TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS rate_limits (
                id         INTEGER PRIMARY KEY,
                ip         TEXT NOT NULL,
                action     TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS page_views (
                id         INTEGER PRIMARY KEY,
                path       TEXT NOT NULL,
                viewed_at  DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS easter_egg_triggers (
                id           INTEGER PRIMARY KEY,
                kalla        TEXT NOT NULL,
                triggered_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS takeover_requests (
                id               INTEGER PRIMARY KEY,
                link_id          INTEGER NOT NULL REFERENCES links(id),
                requester_email  TEXT NOT NULL,
                reason           TEXT,
                status           TEXT NOT NULL DEFAULT 'pending',
                created_at       DATETIME DEFAULT CURRENT_TIMESTAMP,
                resolved_at      DATETIME
            );

            CREATE TABLE IF NOT EXISTS site_settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS transfer_requests (
                id              INTEGER PRIMARY KEY,
                link_id         INTEGER NOT NULL REFERENCES links(id),
                from_user_id    INTEGER NOT NULL REFERENCES users(id),
                to_email        TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'pending',
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
                resolved_at     DATETIME
            );

            CREATE TABLE IF NOT EXISTS domain_permission_requests (
                id              INTEGER PRIMARY KEY,
                user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                permission      TEXT NOT NULL DEFAULT 'external_urls',
                reason          TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'pending',
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
                resolved_at     DATETIME
            );

            CREATE TABLE IF NOT EXISTS schema_version (
                version INTEGER PRIMARY KEY
            );

            CREATE INDEX IF NOT EXISTS idx_page_views_viewed_at ON page_views(viewed_at);
            CREATE INDEX IF NOT EXISTS idx_links_code ON links(code);
            CREATE INDEX IF NOT EXISTS idx_tokens_token ON tokens(token);
            CREATE INDEX IF NOT EXISTS idx_clicks_link_id ON clicks(link_id);
            CREATE INDEX IF NOT EXISTS idx_takeover_link ON takeover_requests(link_id);
            CREATE INDEX IF NOT EXISTS idx_takeover_status ON takeover_requests(status);
            CREATE INDEX IF NOT EXISTS idx_transfer_link ON transfer_requests(link_id);
            CREATE INDEX IF NOT EXISTS idx_transfer_status ON transfer_requests(status);
            CREATE INDEX IF NOT EXISTS idx_domain_permission_status
                ON domain_permission_requests(status);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_domain_permission_pending_user
                ON domain_permission_requests(user_id, permission)
                WHERE status='pending';
        """)
        default_integritet = (
            "## Vad lagrar tjänsten?\n\n"
            "För att tjänsten ska fungera sparas följande:\n\n"
            "- **E-postadress** - används för att verifiera att du är anställd inom Svenska "
            "kyrkan och för att kunna logga in. Adressen kopplas till de kortlänkar och "
            "samlingar du skapar.\n"
            "- **Kortlänkar och samlingar** - kod, mål-URL, titel och en valfri notering.\n"
            "- **Inloggningstidpunkt** - senaste gången du loggade in.\n"
            "- **Åtgärdslogg** - en enkel spårbarhetslogg över vem som skapat, ändrat eller "
            "avaktiverat länkar (för felsökning och moderering).\n\n"
            "Utöver detta loggas **klickstatistik** per kortlänk samt **sidvisningar** av "
            "samlingar. Endast en tidsstämpel sparas - inga IP-adresser, ingen användaragent, "
            "ingen referer-header och ingen koppling till den som klickat.\n\n"
            "## Vad lagras inte?\n\n"
            "- Inga lösenord (inloggning sker via engångslänk till din e-post)\n"
            "- Inga IP-adresser, användaragenter eller referer-headrar från besökare\n"
            "- Inga cookies utöver den sessionscookie som krävs när du är inloggad\n"
            "- Ingen spårning, ingen analytics och inga tredjepartsskript\n\n"
            "## Vilka system används?\n\n"
            "- **Server och databas:** [Hetzner Online GmbH](https://www.hetzner.com/), "
            "datacenter i Helsingfors, Finland (inom EU). Databasen är en SQLite-fil på "
            "samma server.\n"
            "- **E-postutskick:** [Lettermint](https://lettermint.co) (Nederländerna, inom EU) "
            "skickar verifierings- och inloggningslänkar. Lettermint behandlar mottagarens "
            "e-postadress och mailens innehåll som led i leveransen - lagringstiderna framgår "
            "av Lettermints [dokumentation om data retention]"
            "(https://lettermint.co/docs/platform/emails/data-retention).\n\n"
            "## Hur länge sparas uppgifterna?\n\n"
            "- **Konto och länkar** sparas så länge kontot är aktivt.\n"
            "- **Engångs-tokens** (verifiering, magic link, överlåtelse) raderas automatiskt "
            "efter 30 dagar.\n"
            "- **Åtgärdsloggen** sparas i upp till 2 år.\n"
            "- **Klickstatistik** sparas tills vidare (innehåller inga personuppgifter).\n\n"
            "## Dina data\n\n"
            "Under **Mina länkar** (när du är inloggad) kan du:\n\n"
            "- **Se allt** som är kopplat till ditt konto\n"
            "- **Exportera dina uppgifter** som en JSON-fil\n"
            "- **Redigera eller avaktivera** dina länkar och samlingar\n"
            "- **Radera ditt konto** - innan kontot raderas får du välja att överlåta eller "
            "avaktivera dina länkar. Raderingen bekräftas via e-post.\n\n"
            "## Kontakt\n\n"
            "Tjänsten drivs privat och är inte en officiell tjänst från Svenska kyrkan "
            "nationellt. Frågor hanteras av:\n\n"
            "**rasmus.pettersson-vik@svenskakyrkan.se**"
        )
        conn.execute(
            "INSERT OR IGNORE INTO site_settings (key, value) VALUES ('integritet_content', ?)",
            (default_integritet,),
        )

        default_about = (
            "## Vad är det här?\n\n"
            "svky.se är en intern URL-förkortare för anställda inom Svenska kyrkan. "
            "Tjänsten gör det enkelt att skapa korta, minnesvärda länkar till sidor "
            "under svenskakyrkan.se - utan att behöva kontakta IT.\n\n"
            "## Vem driver det?\n\n"
            "Tjänsten drivs privat av **Armandur**. Den är inte en officiell "
            "tjänst från Svenska kyrkan nationellt, men är öppen för alla medarbetare med "
            "en @svenskakyrkan.se-adress.\n\n"
            "## Varför finns den?\n\n"
            "Behovet av att dela korta, snygga länkar inom organisationen är stort - oavsett "
            "om det gäller interna dokument, konfirmationsgrupper, kampanjer eller "
            "informationssidor. Det ska vara enkelt och snabbt.\n\n"
            "## Tekniken\n\n"
            "Byggt med Python och FastAPI, kör på en liten server hos Hetzner. "
            "Inga lösenord lagras - inloggning och verifiering sker via engångslänkar "
            "till din e-post.\n\n"
            "---\n\n"
            "☕ **Uppskatta tjänsten?** Tjänsten kostar en slant i månaden att driva. "
            "Om du vill bidra till kostnaderna är en tia välkommen via Swish till "
            "**[sätt upp ett riktigt nummer i /admin/om]**. Inget krav - bara tack!"
        )
        conn.execute(
            "INSERT OR IGNORE INTO site_settings (key, value) VALUES ('about_content', ?)",
            (default_about,),
        )

        default_changelog = (
            "## Så här funkar sidan\n\n"
            "Här skriver en administratör vad som ändrats i tjänsten - nya "
            "funktioner, rättade fel och planerade driftstopp. Nyast överst.\n\n"
            "Texten redigeras under **Nyheter** i adminmenyn och skrivs i "
            "markdown, precis som om-sidan.\n"
        )
        conn.execute(
            "INSERT OR IGNORE INTO site_settings (key, value) VALUES ('changelog_content', ?)",
            (default_changelog,),
        )
        conn.commit()
        _run_migrations(conn)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            kontrollera_namn(conn)
            synka_appnamn(conn)
        _seed_admins(conn)


def _seed_admins(conn: sqlite3.Connection) -> None:
    """Ger adresserna i ADMIN_EMAILS adminrätt vid uppstart.

    GER bara, tar aldrig ifrån. Att stryka en adress ur variabeln degraderar
    alltså ingen - avsättning sker i adminytan, där den syns i audit-loggen.
    Ett omvänt beteende hade gjort en felstavad miljövariabel till en tyst
    utelåsning av alla administratörer samtidigt.

    Kontot skapas om det saknas, så en färsk stagingdatabas går att logga in
    på direkt. Ingen ny angreppsyta: den som kan sätta variabeln kan redan
    läsa SECRET_KEY ur samma fil och signera vilken session som helst.
    """
    adresser = [a.strip().lower() for a in ADMIN_EMAILS.split(",") if a.strip()]
    if not adresser:
        return
    for adress in adresser:
        conn.execute("INSERT OR IGNORE INTO users (email) VALUES (?)", (adress,))
        conn.execute("UPDATE users SET is_admin=1 WHERE email=?", (adress,))
    conn.commit()


# ---------------------------------------------------------------------------
# Versionerade migrationer
#
# Regler:
#  - Nya migrationer läggs ALLTID SIST i MIGRATIONS-listan - aldrig infogas
#    mellan existerande.
#  - Varje funktion är idempotent: ALTER TABLE tolererar "duplicate column name"
#    och DROP COLUMN tolererar "no such column". Övriga fel propageras.
#  - CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS är redan idempotenta.
#  - En migration ska vara BAKÅTKOMPATIBEL EN VERSION: föregående version av
#    appen måste fungera mot det nya schemat. Promoteringen rullar tillbaka
#    appen om hälsan faller, och vägrar göra det när schema_version flyttat
#    sig - en migration som bryter regeln förvandlar då ett misslyckat bygge
#    till en manuell återläsning. Expand/contract i docs/migrationer.md.
# ---------------------------------------------------------------------------


def _alter(conn: sqlite3.Connection, sql: str) -> None:
    """Kör ALTER TABLE ADD COLUMN; ignorerar 'duplicate column name'."""
    try:
        conn.execute(sql)
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e):
            raise


def _drop_col(conn: sqlite3.Connection, sql: str) -> None:
    """Kör ALTER TABLE DROP COLUMN; ignorerar 'no such column'."""
    try:
        conn.execute(sql)
    except sqlite3.OperationalError as e:
        if "no such column" not in str(e):
            raise


def _mig_001_baseline(conn: sqlite3.Connection) -> None:
    """Lägg till snabblänks-flaggor på links och domänbegränsnings-flaggor på users."""
    _alter(conn, "ALTER TABLE links ADD COLUMN is_featured INTEGER DEFAULT 0")
    _alter(conn, "ALTER TABLE links ADD COLUMN featured_title TEXT")
    _alter(conn, "ALTER TABLE links ADD COLUMN featured_icon TEXT")
    _alter(conn, "ALTER TABLE links ADD COLUMN featured_sort INTEGER DEFAULT 0")
    _alter(conn, "ALTER TABLE users ADD COLUMN allow_any_domain INTEGER DEFAULT 0")
    _alter(conn, "ALTER TABLE users ADD COLUMN allow_external_urls INTEGER DEFAULT 0")


def _mig_002_bundles(conn: sqlite3.Connection) -> None:
    """Skapa bundle-tabeller och tillhörande index."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bundles (
            id          INTEGER PRIMARY KEY,
            code        TEXT UNIQUE NOT NULL,
            name        TEXT NOT NULL,
            description TEXT,
            theme       TEXT NOT NULL DEFAULT 'rich',
            kodformat   TEXT NOT NULL DEFAULT 'c',
            owner_id    INTEGER REFERENCES users(id),
            status      INTEGER DEFAULT 1,
            created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at  DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS bundle_sections (
            id          INTEGER PRIMARY KEY,
            bundle_id   INTEGER NOT NULL REFERENCES bundles(id) ON DELETE CASCADE,
            name        TEXT NOT NULL,
            sort_order  INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS bundle_items (
            id          INTEGER PRIMARY KEY,
            bundle_id   INTEGER NOT NULL REFERENCES bundles(id) ON DELETE CASCADE,
            section_id  INTEGER REFERENCES bundle_sections(id) ON DELETE SET NULL,
            title       TEXT NOT NULL,
            url         TEXT NOT NULL,
            icon        TEXT,
            description TEXT,
            sort_order  INTEGER DEFAULT 0,
            created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS bundle_transfers (
            id          INTEGER PRIMARY KEY,
            bundle_id   INTEGER NOT NULL REFERENCES bundles(id) ON DELETE CASCADE,
            to_email    TEXT NOT NULL,
            token       TEXT UNIQUE NOT NULL,
            created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
            used_at     DATETIME
        );

        CREATE TABLE IF NOT EXISTS bundle_views (
            id          INTEGER PRIMARY KEY,
            bundle_id   INTEGER NOT NULL REFERENCES bundles(id) ON DELETE CASCADE,
            viewed_at   DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS bundle_takeover_requests (
            id               INTEGER PRIMARY KEY,
            bundle_id        INTEGER NOT NULL REFERENCES bundles(id),
            -- OBS: saknar ON DELETE CASCADE (SQLite kräver tabellrekreation).
            -- Samlingar raderas inte ur DB (bara disabled). Om radering läggs
            -- till i framtiden: DELETE FROM bundle_takeover_requests WHERE
            -- bundle_id=? innan DELETE FROM bundles.
            requester_email  TEXT NOT NULL,
            reason           TEXT,
            status           TEXT NOT NULL DEFAULT 'pending',
            created_at       DATETIME DEFAULT CURRENT_TIMESTAMP,
            resolved_at      DATETIME
        );

        CREATE INDEX IF NOT EXISTS idx_bundles_code ON bundles(code);
        CREATE INDEX IF NOT EXISTS idx_bundle_items_bundle ON bundle_items(bundle_id);
        CREATE INDEX IF NOT EXISTS idx_bundle_sections_bundle ON bundle_sections(bundle_id);
        CREATE INDEX IF NOT EXISTS idx_bundle_transfers_token ON bundle_transfers(token);
        CREATE INDEX IF NOT EXISTS idx_bundle_views_bundle ON bundle_views(bundle_id);
        CREATE INDEX IF NOT EXISTS idx_bundle_views_viewed_at ON bundle_views(viewed_at);
        CREATE INDEX IF NOT EXISTS idx_bundle_takeover_bundle ON bundle_takeover_requests(bundle_id);
        CREATE INDEX IF NOT EXISTS idx_bundle_takeover_status ON bundle_takeover_requests(status);
    """)


def _mig_003_bundles_extra(conn: sqlite3.Connection) -> None:
    """Lägg till link_ids_to_transfer på bundle_transfers och body_md på bundles."""
    _alter(conn, "ALTER TABLE bundle_transfers ADD COLUMN link_ids_to_transfer TEXT")
    _alter(conn, "ALTER TABLE bundles ADD COLUMN body_md TEXT")


def _mig_004_featured_external(conn: sqlite3.Connection) -> None:
    """Skapa tabellen för externa snabblänkar på startsidan."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS featured_external (
            id          INTEGER PRIMARY KEY,
            title       TEXT NOT NULL,
            url         TEXT NOT NULL,
            icon        TEXT,
            sort_order  INTEGER DEFAULT 0,
            created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_featured_external_sort ON featured_external(sort_order);
    """)


def _mig_005_drop_referer(conn: sqlite3.Connection) -> None:
    """Ta bort referer-kolumner (data minimization, GDPR art. 5.1.c)."""
    _drop_col(conn, "ALTER TABLE clicks DROP COLUMN referer")
    _drop_col(conn, "ALTER TABLE page_views DROP COLUMN referer")
    _drop_col(conn, "ALTER TABLE bundle_views DROP COLUMN referer")


def _mig_006_indexes(conn: sqlite3.Connection) -> None:
    """Lägg till saknade index för rate_limit-lookups och klickstatistik."""
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS idx_rate_limits_lookup
            ON rate_limits(ip, action, created_at);
        CREATE INDEX IF NOT EXISTS idx_clicks_clicked_at
            ON clicks(clicked_at);
    """)


def _mig_007_bundle_transfer_cancelled(conn: sqlite3.Connection) -> None:
    """Lägg till cancelled_at på bundle_transfers för att skilja avbrutna från använda."""
    _alter(conn, "ALTER TABLE bundle_transfers ADD COLUMN cancelled_at DATETIME")


def _mig_008_allowed_domains(conn: sqlite3.Connection) -> None:
    """Skapa tabell för admin-hanterade tillåtna måldomäner; seeda svenskakyrkan.se.

    include_subdomains=1 → även *.domän tillåts.
    allow_free_url=1     → frågeparametrar och fria sökvägssegment tillåts
                           (för interna system som Luvit-portalen).
    """
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS allowed_domains (
            id                 INTEGER PRIMARY KEY,
            domain             TEXT UNIQUE NOT NULL,
            include_subdomains INTEGER NOT NULL DEFAULT 1,
            allow_free_url     INTEGER NOT NULL DEFAULT 0,
            note               TEXT,
            created_at         DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.execute(
        """INSERT OR IGNORE INTO allowed_domains (domain, include_subdomains, allow_free_url, note)
           VALUES ('svenskakyrkan.se', 1, 0, 'Svenska kyrkans publika webbplats')"""
    )


def _mig_009_domain_permission_requests(conn: sqlite3.Connection) -> None:
    """Skapa ansökningar om rätt att använda externa mål-URL:er."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS domain_permission_requests (
            id              INTEGER PRIMARY KEY,
            user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            permission      TEXT NOT NULL DEFAULT 'external_urls',
            reason          TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'pending',
            created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
            resolved_at     DATETIME
        );
        CREATE INDEX IF NOT EXISTS idx_domain_permission_status
            ON domain_permission_requests(status);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_domain_permission_pending_user
            ON domain_permission_requests(user_id, permission)
            WHERE status='pending';
    """)


def _mig_010_borttagen(conn: sqlite3.Connection) -> None:
    """Nummer 10 är förbrukat och får aldrig återanvändas.

    Här låg Swish-kolumnerna på links, byggda 2026-09-08 och rivna samma
    dag: ansatsen blev en länktyp när den skulle bli en generator. Staging
    hann köra migrationen, så dess schema_version står på 10. Ett nytt
    innehåll under samma nummer hade aldrig körts där, och felet syns först
    när något saknas i databasen.

    De tomma kolumnerna ligger kvar på staging. Nullbara och oanvända gör de
    ingen skada, och en DROP COLUMN är en större risk än ett par tomma fält.
    """


def _mig_011_swish_items(conn: sqlite3.Connection) -> None:
    """Swish-samlingens poster, och tryckräkningen per ändamål.

    Samlingen själv är en vanlig bundle med theme='swish'. Bara posterna
    får en egen tabell: en swishpost bär mottagare, belopp, meddelande och
    låsmask, medan bundle_items bär title och url. Att tränga in den ena i
    den andra gör båda sämre.

    swish_taps räknar tryck på knappen, inte skanningar. En QR-kod läses av
    Swish-appen utan att passera oss, så skanningar går inte att räkna alls
    - se docs och samlingssidan.
    """
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS swish_items (
            id                    INTEGER PRIMARY KEY,
            bundle_id             INTEGER NOT NULL REFERENCES bundles(id) ON DELETE CASCADE,
            title                 TEXT NOT NULL,
            description           TEXT,
            mottagare             TEXT NOT NULL,
            belopp                TEXT,
            meddelande            TEXT,
            fri_mottagare         INTEGER NOT NULL DEFAULT 0,
            fritt_belopp          INTEGER NOT NULL DEFAULT 0,
            fritt_meddelande      INTEGER NOT NULL DEFAULT 0,
            sort_order            INTEGER DEFAULT 0,
            created_at            DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_swish_items_bundle
            ON swish_items(bundle_id, sort_order, id);

        CREATE TABLE IF NOT EXISTS swish_taps (
            id            INTEGER PRIMARY KEY,
            swish_item_id INTEGER NOT NULL REFERENCES swish_items(id) ON DELETE CASCADE,
            tapped_at     DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_swish_taps_item
            ON swish_taps(swish_item_id, tapped_at);
    """)


def _mig_012_visa_mottagare(conn: sqlite3.Connection) -> None:
    """Val per swishpost om numret ska stå som läsbar text på samlingssidan.

    Av som förval. Den som inte kan skanna, eller som fått sidan uppläst,
    kan då knappa in numret själv i Swish-appen. Valet är ägarens och sitter
    per post, för en samling kan blanda ett församlingsnummer med ett som
    hör till en enskild insamling.

    Döljer INGENTING när flaggan är av: applänken i href bär numret i
    klartext ändå, se applank(). Kolumnen styr läsbarhet för människan.
    """
    _alter(conn, "ALTER TABLE swish_items ADD COLUMN visa_mottagare INTEGER NOT NULL DEFAULT 0")


def _mig_013_easter_egg_triggers(conn: sqlite3.Connection) -> None:
    """Räknare för hur ofta ormen kryper fram.

    Ny tabell, så föregående version av appen fungerar oförändrat mot det
    här schemat - den skriver bara inga rader. Se rollback-regeln överst.
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS easter_egg_triggers (
               id           INTEGER PRIMARY KEY,
               kalla        TEXT NOT NULL,
               triggered_at DATETIME DEFAULT CURRENT_TIMESTAMP
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_easter_egg_triggered_at "
        "ON easter_egg_triggers(triggered_at)"
    )


def _mig_014_bundle_kodformat(conn: sqlite3.Connection) -> None:
    """Format på Swish-koderna, valt för HELA samlingen.

    Per samling och inte per post: valet hänger på var koden sitter, inte
    på vem som får pengarna. En anslagstavla vill ha samma format för hela
    tavlan. Beslut Rasmus 2026-09-11, se TASK-1767.

    Förvalet 'c' ger varje befintlig samling exakt den kod den hade förut.
    Kolumnen är ny, så föregående version av appen kör oförändrat vidare.
    """
    _alter(conn, "ALTER TABLE bundles ADD COLUMN kodformat TEXT NOT NULL DEFAULT 'c'")


def _mig_015_gravplatser(conn: sqlite3.Connection) -> None:
    """Nodträd, gravplatser med frusen sökväg, alias, ägarskap och visningar.

    Bara nya tabeller, så föregående version av appen kör oförändrat vidare
    mot det här schemat - den läser dem aldrig. Se rollback-regeln överst.

    parent_id är 0 och inte NULL för rotnoderna. SQLite räknar varje NULL som
    unik i ett unikt index, så NULL hade släppt igenom två stift med samma
    segment.

    segment och sokvag lagras NFC-normaliserade och i gemener. Den vikningen
    görs i Python (app/gravplats.py), aldrig i SQL: SQLites LOWER() är
    ASCII-only och lämnar SÄ orört.
    """
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS gravnoder (
            id          INTEGER PRIMARY KEY,
            parent_id   INTEGER NOT NULL DEFAULT 0,
            niva        TEXT NOT NULL,
            segment     TEXT NOT NULL,
            namn        TEXT,
            kod         TEXT,
            prefixmall  TEXT,
            sokmall     TEXT,
            kartmall    TEXT,
            tema        TEXT,
            telefon     TEXT,
            epost       TEXT,
            url         TEXT,
            parish_id   TEXT,
            skp_kod     TEXT,
            pensionerad INTEGER NOT NULL DEFAULT 0,
            created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_gravnoder_segment
            ON gravnoder(parent_id, segment);

        CREATE TABLE IF NOT EXISTS gravplatser (
            id         INTEGER PRIMARY KEY,
            nod_id     INTEGER NOT NULL,
            sokvag     TEXT NOT NULL,
            nummer     TEXT NOT NULL,
            tryckt_at  DATETIME,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_gravplatser_sokvag
            ON gravplatser(sokvag);
        CREATE INDEX IF NOT EXISTS idx_gravplatser_nod ON gravplatser(nod_id);

        CREATE TABLE IF NOT EXISTS gravplats_alias (
            id           INTEGER PRIMARY KEY,
            gravplats_id INTEGER NOT NULL,
            sokvag       TEXT NOT NULL,
            created_at   DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_gravplats_alias_sokvag
            ON gravplats_alias(sokvag);

        CREATE TABLE IF NOT EXISTS nod_agare (
            nod_id     INTEGER NOT NULL,
            user_id    INTEGER NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (nod_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS gravplats_views (
            id           INTEGER PRIMARY KEY,
            gravplats_id INTEGER NOT NULL,
            viewed_at    DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_gravplats_views_at
            ON gravplats_views(viewed_at);
    """)


# Nya migrationer läggs ALLTID SIST - aldrig infogas mellan existerande.
MIGRATIONS: list[tuple[int, object]] = [
    (1, _mig_001_baseline),
    (2, _mig_002_bundles),
    (3, _mig_003_bundles_extra),
    (4, _mig_004_featured_external),
    (5, _mig_005_drop_referer),
    (6, _mig_006_indexes),
    (7, _mig_007_bundle_transfer_cancelled),
    (8, _mig_008_allowed_domains),
    (9, _mig_009_domain_permission_requests),
    (10, _mig_010_borttagen),
    (11, _mig_011_swish_items),
    (12, _mig_012_visa_mottagare),
    (13, _mig_013_easter_egg_triggers),
    (14, _mig_014_bundle_kodformat),
    (15, _mig_015_gravplatser),
    (17, installera_namnkatalog),
    (18, installera_tjansterevision),
    (19, installera_tjanster),
]


def _run_migrations(conn: sqlite3.Connection) -> None:
    """Kör alla migrationer som ännu inte registrerats i schema_version."""
    tillampade = {version for (version,) in conn.execute("SELECT version FROM schema_version")}
    for version, fn in sorted(MIGRATIONS):
        if version not in tillampade:
            fn(conn)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
            conn.commit()


def log_page_view(path: str) -> None:
    conn = get_connection()
    try:
        conn.execute("INSERT INTO page_views (path) VALUES (?)", (path,))
        conn.commit()
    finally:
        conn.close()


def log_easter_egg(kalla: str) -> None:
    """Räkna en gång som ormen kröp fram på beställningssidan.

    Bara tidsstämpel och vilken gren av formuläret som gav felet. Ingen IP,
    ingen e-postadress, ingen URL - samma linje som clicks och page_views.
    Vem som skrev fel adress är ingens sak, hur ofta det händer är kul.

    Raden skrivs bara när felet FAKTISKT var självreferensen. Flaggan i
    orders.py sätts vid varje URL-fel och är False för de flesta av dem.
    """
    conn = get_connection()
    try:
        conn.execute("INSERT INTO easter_egg_triggers (kalla) VALUES (?)", (kalla,))
        conn.commit()
    finally:
        conn.close()


def run_periodic_cleanup() -> None:
    """Rensa transienta rader som inte ska ligga kvar länge.

    Token-policy per purpose:
    - 'login', 'verify', 'delete_account': raderas direkt när de är använda
      eller utgångna - de fyller ingen funktion efter det.
    - Övriga tokens (t.ex. framtida purposes): raderas 7 dagar efter
      utgångstid för att kunna visa "redan hanterad"-sidor.

    Notera: de flesta transfer/takeover-tokens är signerade med itsdangerous
    och lagras inte i tokens-tabellen alls.
    """
    with get_db() as db:
        db.execute(
            """DELETE FROM tokens
                WHERE purpose IN ('login', 'verify', 'delete_account')
                  AND (used_at IS NOT NULL OR expires_at < datetime('now'))"""
        )
        db.execute("DELETE FROM tokens WHERE expires_at < datetime('now', '-7 days')")
        db.execute("DELETE FROM rate_limits WHERE created_at < datetime('now', '-1 day')")
