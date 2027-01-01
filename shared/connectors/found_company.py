"""Is what a web search found a person, a phone number, a mailbox, a company that trades?

A reader of company sites returns what is printed there: menu words where a person should be
("My Orders", role "My Recent Purchases"), a template's phone number (+1 555 555 5556), the
mailbox for cancelled orders, a trade fair or a portal where an importer should be. Every rule
here comes from companies read by hand in the live directory (2027-01-01). Pure functions,
used when a search answer comes in (``shared.connectors.apify``) and when a stored company is
read (``services.trade_min.directory.clean_record``).
"""
from __future__ import annotations

import re
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------

_TITLE = re.compile(
    r"^(?:(?:herr|frau|mr|mrs|ms|miss|sir|dr|prof|profesor|professor|ing|dipl|mag|chef|sig|sr|sra|"
    r"monsieur|madame|señor|señora|kontakt|contact|inhaber(?:in)?|owner|ceo|geschäftsführer(?:in)?)\b\.?[\s:-]*)+",
    re.IGNORECASE)
_PARTICLES = frozenset("van von de der den del della di da do dos du la le el al bin bint ibn abu y e und zu ter ten "
                       "of".split()) - {"of"}
_NAME_WORD = re.compile(r"^[^\W\d_](?:[^\W\d_]|['’.\-])*$")
# Words of menus, products, roles and offices: no person's name has one.
_NOT_IN_A_NAME = frozenset("""
about academy account accounts agrar agri agro europe and anfrage ansprechpartner assistant bank banana basmati beliebte best
blog browse building bulk business buy buyer buyers call capsicum careers cart categories category certificate
certification certifications chain chairman chilli chili chocolate clients coconut code committee commodities
company contact contacts cookie cookies corn corporate coriander cumin curriculum customer customers data
department design detail details development digital director directory discover dispatch email enquiry erfahrung
europe executive expert explore export exporter exporters exports favourites fabric financial find food foods
footer form free fresh frozen fruit fruits garlic general get glycerine global group growth guide head healthy
holding home  how ihr impex import importer importers imports industries industry information ingredients
international items kontakt latest leadership leads learn legal lights limited list local location log login
logistics ltd mail management manager manufacturer manufacturing market marketing markets masala media menu
message middle mill mobile more myrecent naturals lanka network new news no number oil oils olive onion online
opening orders organic outsourcing overseas oxide packaging paper partner partners plattformen policy post
powder prawns premium press  prices private procurement product production products project purchases
quality quick quote quotes ready recent red registration request requirement research resources responsible 
sales science search seafood secretary seed seeds semi send senior service services shop shopping shrimp snacks
social software solution solutions sourcing spice spices   stock stories supplier suppliers supply
support team technology terms tools trade trader traders trading trust us vegetable vegetables verified vice
view vitae wax web website weltweite wheat who wholesale why with world your you we are acid dyes sulphur leaf
 essential sweet grapes pomegranate  yellow other  nuts pvt llp gmbh inc llc president mill works it
agri calendar crop eine hygienic name reach sitemap verify verified übersicht
""".split())
_ROLE_OF_OTHERS = re.compile(
    r"\b(?:chain owner|customer|client|happy|testimonial|head of catering|restaurant|supervisory board|aufsichtsrat|"
    r"export partner|fotograf|photograph\w*|bewertung|review(?:er)?)\b", re.IGNORECASE)
_ROLE_WORD = re.compile(
    r"\b(?:direct\w*|manag\w*|ceo|cfo|coo|cto|founder|owner|inhaber|president|head|chief|officer|sales|einkauf|verkauf|"
    r"vertrieb|purchas\w*|procure\w*|buy\w*|export|import|logist\w*|partner|assisten\w*|geschäfts\w*|prokurist|vorstand|"
    r"leit\w*|gerente|jefe|comercial|compras|ventas|responsable|trader|trading|account|secretary|agent|executive|"
    r"administra\w*|quality|operations|marketing|specialist|coordinator|dirigeant|gérant|achat\w*|commercial|proprietor)\b",
    re.IGNORECASE)


def _squash(text: str | None) -> str:
    return re.sub(r"[\W_]", "", (text or "").lower())


def person_name(name: str | None, *, site: str | None = None) -> str | None:
    """A person's name without "Herr" / "CEO:" in front, or None when the words are not one."""
    text = " ".join(str(name or "").split()).strip(" ,;:|-–/")
    text = _TITLE.sub("", text).strip(" ,;:|-–/")
    words = text.split()
    if not 2 <= len(words) <= 5 or len(text) > 50:
        return None
    for i, w in enumerate(words):
        low = w.lower().strip(".'’")
        if not _NAME_WORD.match(w) or low in _NOT_IN_A_NAME:
            return None
        if low in ("my", "our") and i == 0:
            return None  # "My Orders"; "Linh Duong My" is a person
        if low in _PARTICLES:
            continue
        if not (w[0].isupper() or ord(w[0]) > 0x24F):  # scripts without capitals (Arabic, Hindi) have no upper case
            return None
    if sum(w.lower() not in _PARTICLES for w in words[:-1]) < 1:
        return None  # "La Lejau", "De Vesting"; "Khang Le" has a first name
    if site and len(words) <= 3 and _squash(text) == _squash(site):
        return None  # "Yana Export" on yanaexport.in is the company
    return text


def clean_people(people: Iterable[Any] | None, *, site: str | None = None) -> list[dict[str, Any]]:
    """The rows that are people of the company. A mailbox printed beside words that are no name is
    kept as a mailbox without a name. Works on rows with ``title`` (reader) and ``role`` (stored)."""
    out: list[dict[str, Any]] = []
    for p in people or []:
        if not isinstance(p, dict):
            continue
        row = dict(p)
        key = "title" if "title" in row else "role"
        role = " ".join(str(row.get(key) or "").split())
        if _ROLE_OF_OTHERS.search(role):
            continue  # a customer who praised the company, the photographer, the supervisory board
        raw = str(row.get("name") or "")
        name = person_name(raw, site=site)
        owner = re.match(r"^(?:inhaber(?:in)?|owner|ceo)\s*:\s*([^\W\d_][\w'’-]+)$", role, re.IGNORECASE)
        if name and owner:  # "Gopal Arvindbhai | Inhaber: Desai" → the surname slipped into the role
            name, role = f"{name} {owner.group(1)}", role.split(":")[0].strip()
        if name is None and not row.get("email"):
            continue
        if role and (len(role.split()) > 9 or not _ROLE_WORD.search(role)
                     or re.match(r"^(?:the|and|of|as|for|our|your|from|ist|wird|als)\b", role, re.IGNORECASE)):
            role = ""
        row["name"], row[key] = name, role.strip(" ,;:&(-)") or None
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# Phone numbers and mailboxes
# ---------------------------------------------------------------------------

def _run(digits: str, step: int) -> int:
    """Longest run of digits that each differ by ``step`` (0 = the same digit)."""
    best = cur = 1
    for a, b in zip(digits, digits[1:]):
        cur = cur + 1 if int(b) - int(a) == step else 1
        best = max(best, cur)
    return best


def is_placeholder_phone(phone: str | None) -> bool:
    """A number nobody answers: a template's (+84 123456789, +1 555 555 5556), or too short / long."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if not digits:
        return False
    return (_run(digits, 0) >= 7 or _run(digits, 1) >= 7 or _run(digits, -1) >= 7
            or len(digits) < 7 or len(digits) > 15)


_FREE_MAIL = frozenset({"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "gmx.de", "web.de", "aol.com",
                        "icloud.com", "mail.com", "live.com", "yandex.com", "protonmail.com"})
_SAMPLE_BOX = frozenset({"info", "email", "mail", "name", "yourname", "your", "example", "test", "user", "contact",
                         "sales", "support", "admin", "youremail", "yourmail", "abc", "xyz"})
# Mailboxes with one purpose, never the purchase or sales desk.
_WRONG_DESK = re.compile(
    r"^(?:no-?reply|do-?not-?reply|privacy|datenschutz|dpo|gdpr|dsgvo|abuse|postmaster|webmaster|hostmaster|widerruf|"
    r"revoke|unsubscribe|returns?|retouren|investors?|ir|funds?|press|presse|media|newsroom|careers?|jobs?|hr|karriere|"
    r"bewerbung|recruit(?:ing|ment)?|empleo|legal|compliance|whistleblow\w*|nutrition|sustainability|nachhaltigkeit)@",
    re.IGNORECASE)


def is_sample_mailbox(email: str | None) -> bool:
    """"info@gmail.com" belongs to nobody the company knows."""
    local, _, domain = str(email or "").lower().partition("@")
    return domain in _FREE_MAIL and local in _SAMPLE_BOX


def is_wrong_desk(email: str | None) -> bool:
    return bool(_WRONG_DESK.match(str(email or "")))


def trade_mailbox(best: str | None, others: Iterable[str] = ()) -> str | None:
    """The address to write to: the best one unless it is a sample or the wrong desk, else the
    next usable one, else None (a purchase question sent to "widerruf@" only annoys)."""
    for e in [best, *others]:
        if e and not is_sample_mailbox(e) and not is_wrong_desk(e):
            return e
    return None


# ---------------------------------------------------------------------------
# Companies that do not trade
# ---------------------------------------------------------------------------

NOT_A_TRADER = "not_a_trader"

# Trade fairs, portals, B2B platforms, company registers, software, retail shops and associations
# that the live searches kept as buyers or suppliers.
NOT_A_TRADER_DOMAINS = (
    "fairtrade-messe.", "anuga.", "koelnmesse.", "conxemar.", "aecoc", "holland-onions.", "german-seed-alliance.",
    "freshdi.", "ventorai.", "sourceready.", "tradeholding.", "yorso.", "einforma.", "chemeurope.", "chemie.de",
    "leroma.", "plytik.", "mundus-agri.", "tracegains.", "thefreshloaf.", "desertcart.", "worldwebtrade.",
    "worldsindia.", "indianbusinessportal.", "gfebusiness.", "addressguru.", "dial4trade.", "timurnetwork.",
    "wlw.", "wer-liefert-was.", "thomasnet.", "ebay.", "etsy.", "walmart.", "noon.com", "foodcom.experts",
    "tridge.", "selinawamucii.", "hellotrade.", "exportbureau.", "bizbuysell.", "trustpilot.", "pinterest.",
    "reddit.", "quora.", "medium.com", "crunchbase.", "zoominfo.", "apollo.io", "rocketreach.",
)
_NOT_A_TRADER_TEXT = re.compile(
    r"\b(?:trade fair|fachmesse|trade show|expo(?:sition)? (?:centre|center|calendar)|b2b (?:marketplace|platform|portal|suppliers)|"
    r"sourcing platform|verified suppliers directory|expert vetted|trustworthy \w+(?: \w+)? suppliers|"
    r"verified \w+(?: \w+)? (?:importers|buyers|suppliers)|lieferanten und anbieter|"
    r"consulte tel[eé]fono|company register)\b|"
    r"\b(?:messe|tradefair|messegesellschaft)\s+(?:gmbh|ag)\b|"
    r"^\s*(?:best|top)\s+(?:\d+\s+)?[\w ]{0,30}(?:suppliers|importers|exporters|buyers)\s*$", re.IGNORECASE)


def is_not_a_trader(domain: str | None, *texts: str | None) -> bool:
    """A fair, portal, register, association or article instead of a company that buys or sells."""
    host = (domain or "").lower().removeprefix("www.")
    if host and any(host.startswith(d) or f".{d}" in f".{host}" for d in NOT_A_TRADER_DOMAINS):
        return True
    return any(_NOT_A_TRADER_TEXT.search(t) for t in texts if t)


# ---------------------------------------------------------------------------
# Names that are page titles
# ---------------------------------------------------------------------------

_GENERIC = frozenset("""
a an and at bulk buy by chilli chili chillies cumin dried exporter exporters exports find food foods for fresh
frozen fried from garlic glycerin glycerine glycerol grain importer importers in india kashmiri manufacturer manufacturers
mirch of onion onions online or organic pepper powder prawn prawns premium product products pure quality raw red
rice sale seafood shop shrimp shrimps spice spices supplier suppliers the to trader traders turmeric uae uk usa
vegetable vegetables vg wheat wholesale wholesaler wholesalers distributor distributors with business company white
black green yellow best top leading trusted dubai germany spain spanish german europe
""".split())
_BY_NAME = re.compile(r"\b(?:by|from)\s+(?P<name>[A-Z][\w&'.-]*(?:\s+[A-Z][\w&'.-]*){0,4})\s*$")
_WITHIN = re.compile(
    r"((?:[A-Z][\w'.-]*\s+(?:&\s+)?){1,5}[A-Z][\w'.-]*),?\s+(?:Inc|LLC|Ltd|Limited|Corp|GmbH)\.?$")


def is_page_title(name: str | None) -> bool:
    """"Seafood Supplier, Frozen Food Importer, Frozen Prawns, UK": only trade and product words."""
    words = re.findall(r"[^\W\d_]+", (name or "").lower())
    return len(words) >= 2 and all(w in _GENERIC for w in words)


def name_in_title(name: str | None) -> str | None:
    """The company inside a page title, None when the text holds none."""
    text = " ".join(str(name or "").split())
    if (m := _BY_NAME.search(text)) and not is_page_title(m.group("name")) and len(text.split()) >= 4:
        return m.group("name")
    if text[:1].islower() and (m := _WITHIN.search(text)):
        return text[m.start(1):].replace(", ", " ")
    return None
