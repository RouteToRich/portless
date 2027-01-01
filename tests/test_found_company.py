"""What a buyer or supplier search may keep (todo C27). Every example was read on the live
directory of 30/31 December 2026."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.trade_min import directory, quality, scan_plan, service
from services.trade_min.schemas import CounterpartyRecord
from shared import hs_names, product_label
from shared.connectors import apify
from shared.connectors import found_company as fc
from shared.connectors.trade_intel import hs_keyword

BEFORE = datetime(2026, 12, 31, tzinfo=timezone.utc)
AFTER = datetime(2027, 1, 5, tzinfo=timezone.utc)


def rec(role="buyer", **kw):
    base = dict(id=f"{role}:x", role=role, name="Euro Impex", country="DE", website="https://euroimpex.de/",
                email="info@euroimpex.de", source="apify_company_search", sources=["apify_company_search"],
                hs_codes=["070310"], markets=["DE"], first_seen_at=BEFORE, last_seen_at=BEFORE)
    return CounterpartyRecord(**{**base, **kw})


# -- people --------------------------------------------------------------------

@pytest.mark.parametrize("name, want", [
    ("Walter Schütte", "Walter Schütte"), ("Herr Tamer Sadik", "Tamer Sadik"), ("Dr. Andreas Götz", "Andreas Götz"),
    ("Franz Xaver Ladenburger", "Franz Xaver Ladenburger"), ("Anne-Katrin Steinborn", "Anne-Katrin Steinborn"),
    ("Linh Duong My", "Linh Duong My"), ("Khang Le", "Khang Le"), ("Omar bin Rashid", "Omar bin Rashid"), ("Jan van der Berg", "Jan van der Berg"),
    ("John Green", "John Green"), ("Anna Price", "Anna Price"), ("M. O'Neill", "M. O'Neill"), ("محمد علي", "محمد علي"),
    ("Profesor Joaquín Abellán", "Joaquín Abellán"),
])
def test_people_are_kept_without_their_title(name, want):
    assert fc.person_name(name) == want


@pytest.mark.parametrize("name", [
    "My Orders", "Weltweite Plattformen", "Curriculum Vitae", "Marketing Association", "How It", "Post Buying Request",
    "Whatsapp No", "Banana Importer", "Who We Are", "Adobe Stock", "Founder Nachbar Holding", "Senior Vice President",
    "Food Science", "Get In Touch", "Local Supplier", "Operation Contacts", "Jahren Ihr", "East Europe", "Bank Details",
    "Green Chilli Importer", "Stage Lights", "Paraffin Wax", "Send Message", "La Lejau", "Info", "", None, "Ab 12",
    "the sales team", "Crop Calendar", "Hygienic Packaging", "Global Reach", "Verify Elysium", "Trade Name", "Eine Übersicht",
])
def test_menu_words_are_not_people(name):
    assert fc.person_name(name) is None


def test_the_company_itself_is_not_a_person():
    assert fc.person_name("Yana Export", site="yanaexport") is None
    assert fc.person_name("Botanika Bharat", site="botanikabharat") is None


def test_people_rows():
    rows = fc.clean_people([
        {"name": "Fatima Syed", "role": "Supermarket Chain Owner, UAE"},  # a customer who praised them
        {"name": "Gopal Arvindbhai", "role": "Inhaber: Desai"},
        {"name": "Global Trade", "role": "Export &", "email": "export@nani-spices.com"},
        {"name": "Rampal Inani", "role": "the experienced Director of the enterprise. The"},
        {"name": "Ralf Pohle", "role": "Geschäftsführer"},
        {"name": "My Orders", "role": "My Recent Purchases"}, "junk",
    ])
    assert [(r["name"], r["role"]) for r in rows] == [
        ("Gopal Arvindbhai Desai", "Inhaber"), (None, "Export"), ("Rampal Inani", None), ("Ralf Pohle", "Geschäftsführer")]
    assert rows[1]["email"] == "export@nani-spices.com"
    assert fc.clean_people([{"name": "Ralf Pohle", "title": "CEO"}])[0]["title"] == "CEO"
    assert fc.clean_people(None) == []


# -- phone numbers and mailboxes -------------------------------------------------

@pytest.mark.parametrize("phone, bad", [
    ("+15555555556", True), ("+84123456789", True), ("+123456789", True), ("+919976543211", True), ("12345", True),
    ("+494058963980", False), ("+97145644106", False), ("+918377007766", False), ("+18002237054", False), (None, False),
])
def test_template_phone_numbers(phone, bad):
    assert fc.is_placeholder_phone(phone) is bad


def test_the_mailbox_written_to():
    assert fc.trade_mailbox("widerruf@lumitos.com") is None
    assert fc.trade_mailbox("investors@ofi.com", ["sales@ofi.com"]) == "sales@ofi.com"
    assert fc.trade_mailbox("info@gmail.com") is None
    assert fc.trade_mailbox("gleeimpex@gmail.com") == "gleeimpex@gmail.com"
    assert fc.trade_mailbox("info@kagerer.de") == "info@kagerer.de"
    assert fc.trade_mailbox(None) is None


# -- companies that do not trade ---------------------------------------------------

@pytest.mark.parametrize("domain, text", [
    ("fairtrade-messe.de", ""), ("www.anuga.de", ""), ("yorso.com", ""), ("freshdi.com", ""), ("chemie.de", ""),
    ("x.de", "10 Trustworthy Onion Suppliers: Expert Vetted List"), ("x.de", "E422 Organic glycerin/glycerol B2B suppliers"),
    ("x.com", "Verified seafood importers & buyers in Germany (2026)"), ("x.com", "Best Onion Suppliers"),
    ("x.de", "Glycerin: Lieferanten und Anbieter in Deutschland"), ("x.de", "Messe GmbH & Co. KG"),
])
def test_fairs_portals_and_lists_are_not_traders(domain, text):
    assert fc.is_not_a_trader(domain, text)


@pytest.mark.parametrize("domain, text", [
    ("euroimpex.de", "Onions"), ("kagerer.de", "KAGERER & Co. GmbH"), ("quirchfoods.com", "Frozen Seafood Distributor & Importer"),
    ("grainstar-ast.ae", "Wheat trader in UAE, wheat exporter"), ("biochemie.de", "Glycerin"), ("monarchchemicals.co.uk",
     "UK Glycerine Supplier and Distributor"), ("blackrockdmcc.ae", "Top Quality Wheat suppliers in UAE is Black Rock"), (None, None),
])
def test_real_traders_are_kept(domain, text):
    assert not fc.is_not_a_trader(domain, text)


# -- names -------------------------------------------------------------------------

@pytest.mark.parametrize("row, want", [
    ({"domain": "wiserfoodsuk.com", "name": "Seafood Supplier, Frozen Food Importer, Frozen Prawns, UK"}, "Wiser Foods UK"),
    ({"domain": "biloxishrimpco.com", "name": "with the creation of Biloxi Freezing & Processing, Inc"}, "Biloxi Freezing & Processing Inc"),
    ({"domain": "spiceswholesale.co.uk", "name": "Kashmiri Mirch Chilli Powder Wholesale by CHILLIESontheWEB"}, "CHILLIESontheWEB"),
    ({"domain": "vegetableglycerine.co.uk", "name": "Vegetable Glycerine, Glycerol, Glycerin or VG"}, "Vegetableglycerine"),
    ({"domain": "chanbros.co.uk", "name": "Chan Brothers Ltd", "legal_name": "Chan Brothers Ltd"}, "Chan Brothers Ltd"),
    ({"domain": "paradiseseafood.co.uk", "name": "Paradise Seafood"}, "Paradise Seafood"),
])
def test_page_titles_are_not_names(row, want):
    assert apify._company_name(row) == want


def test_a_search_answer_is_cleaned():
    rows = apify.refine_companies([
        {"domain": "ofi.com", "page_title": "ofi", "email": "investors@ofi.com", "emails": ["investors@ofi.com", "na@ofi.com"],
         "phone": "+15555555556", "people": [{"name": "My Orders", "title": "x"}, {"name": "Rishi Kalra", "title": "CFO"}]},
        {"domain": "spiganord.com", "page_title": "Food Sector", "email": "info@gmail.com", "phone": "+84123456789"},
        {"domain": "freshdi.com", "page_title": "Freshdi", "email": "hoan@freshdi.com"},
    ])
    assert [r["domain"] for r in rows] == ["ofi.com"]  # nobody to reach at the second, the third is a portal
    assert rows[0]["email"] == "na@ofi.com" and rows[0]["phone"] is None
    assert [p["name"] for p in rows[0]["people"]] == ["Rishi Kalra"]


@pytest.mark.asyncio
async def test_the_reader_is_told_which_product_to_look_for(monkeypatch):
    sent = {}

    async def run(self, actor_input, *, max_items=None):
        sent.update(actor_input)
        return []

    monkeypatch.setattr(apify.ApifyCompanySearchConnector, "run", run)
    conn = apify.ApifyCompanySearchConnector()
    await conn.quote({"keyword": "onions", "countries": ["DE"], "role": "buyer", "hs_code": "070310",
                      "products": ["onions", "Zwiebeln", "onions"]})
    assert sent["products"] == ["onions", "Zwiebeln"] and sent["hsCodes"] == ["070310"]
    await conn.quote({"keyword": "garlic", "countries": ["DE"]})
    assert sent["products"] == ["garlic"]
    assert service._site_words("090422", "chilli powder")[:1] == ["chilli powder"]
    assert "paprika" in service._site_words("090422", "chilli powder")


# -- the right product for a code -----------------------------------------------------

@pytest.mark.parametrize("code, want", [
    ("290545", "glycerine"), ("290543", "mannitol"), ("070320", "garlic"), ("070310", "onions"), ("0703", "onions"),
    ("090921", "coriander seeds"), ("090931", "cumin seeds"), ("030617", "frozen shrimp"), ("100630", "rice"),
    ("090811", "nutmeg"), ("0909.21", "coriander seeds"),
])
def test_the_search_word_is_the_codes_product(code, want):
    assert hs_keyword(code) == want


def test_a_mixed_heading_never_names_a_code():
    assert product_label.product_label("120799") is None
    assert product_label.product_label("070390") == "leeks"
    assert hs_names.display_name("080121") == "brazil nuts"
    assert hs_names._from_official("Spices; mace, neither crushed nor ground") == "mace"


def test_the_default_scan_asks_for_glycerine():
    from services.trade_min.config import DEFAULT_CONFIG
    assert "290545" in DEFAULT_CONFIG.default_hs_codes and "290543" not in DEFAULT_CONFIG.default_hs_codes


# -- stored companies -------------------------------------------------------------------

def test_a_stored_company_is_cleaned_when_read():
    r = directory.clean_record(rec(
        website="https://brake.co.uk", name="Brake", country="GB", email="nutrition@brake.co.uk", phone="+15555555556",
        hs_codes=["070320"], people=[{"name": "My Orders", "role": "My Recent Purchases", "source": "website"},
                                     {"name": "Jo", "email": "jo@brake.co.uk", "source": "reply"}]))
    assert r.email is None and r.phone is None and r.hs_codes == ["070310"]
    assert [p["name"] for p in r.people] == ["Jo"]  # who wrote to us stays
    assert directory.clean_record(r) is r


def test_a_portal_is_out_of_every_prospect():
    b = directory.clean_record(rec(name="Anuga", website="https://www.anuga.de/", email="anuga@koelnmesse.de"))
    s = directory.clean_record(rec("supplier", name="World Web Trade", website="https://www.worldwebtrade.com/"))
    assert set(b.flags) >= {"not_a_trader", "role_suspect"} and set(s.flags) >= {"not_a_trader", "product_mismatch"}
    from services.trade_min.counterparty_profile import blocked_reason
    assert "trade fair" in blocked_reason(b) and "trade fair" in blocked_reason(s)


def test_an_indian_company_is_never_a_buyer_abroad():
    r = directory.clean_record(rec(name="Ret Export", website="https://retexport.com/", email="info@retexport.com",
                                   phone="+917970445574", country=None, markets=[]))
    assert r.country == "IN" and "role_suspect" in r.flags
    assert quality.looks_like_indian_exporter(SimpleNamespace(
        company_id="x.com", website=None, phone=None, buyer_name="X", fit_reason=None, buyer_country="IN"), "DE")


def test_what_staff_entered_is_left_alone():
    r = rec("supplier", source="manual", sources=["manual"], name="Wholesale Spices", email="info@gmail.com",
            website="https://anuga.de", phone="+15555555556", country="DE", markets=["DE"])
    assert directory.clean_record(r) is r


def test_codes_are_corrected_once_and_only_for_the_old_searches():
    old = rec(hs_codes=["290543", "090422"])
    assert directory.clean_record(old).hs_codes == ["290545", "090422"]
    assert directory.clean_record(rec(hs_codes=["070320"], last_seen_at=AFTER)).hs_codes == ["070320"]
    assert directory.clean_record(rec(hs_codes=["290543"], source="apify_b2b", sources=["apify_b2b"])).hs_codes == ["290543"]
    # an onion company now found for garlic too sells both
    both = directory._merge(rec(hs_codes=["070320"]), rec(hs_codes=["070320"], last_seen_at=AFTER))
    assert both.hs_codes == ["070310", "070320"]


@pytest.mark.asyncio
async def test_portals_are_counted_not_moved_to_the_suppliers():
    directory.reset_directory()
    store = await directory.get_directory()
    await store.upsert(rec(id="buyer:portal", name="Agri Suppliers", website="https://indianbusinessportal.in", country="IN",
                           email="ibp@fieo.org"))
    counts = await directory.clean_roles()
    assert counts == {"moved_to_suppliers": 0, "excluded_from_outreach": 1}
    directory.reset_directory()


@pytest.mark.asyncio
async def test_the_plan_forgets_the_old_mannitol_corridor(monkeypatch):
    from services.trade_min import repository, scan_reports

    def opp(code, at):
        return SimpleNamespace(hs_code=code, market="ES", scanned_at=at, opportunity_id=code, scan_cost=None, profit=None)

    now = datetime(2027, 1, 9, tzinfo=timezone.utc)

    class Repo:
        rows = [opp("290543", BEFORE), opp("070320", BEFORE)]

        async def list_active(self, **_):
            return self.rows

    async def repo():
        return Repo()

    async def recent():
        return []

    monkeypatch.setattr(repository, "get_repository", repo)
    monkeypatch.setattr(scan_reports, "recent", recent)
    codes = {r["hs_code"] for r in (await scan_plan.build_plan(now))["corridors"]}
    assert "290543" not in codes and {"070320", "290545"} <= codes
    Repo.rows = [opp("290543", now - timedelta(days=1))]
    assert "290543" in {r["hs_code"] for r in (await scan_plan.build_plan(now))["corridors"]}
