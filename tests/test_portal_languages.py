"""Pages and messages in the reader's language: every sentence a buyer or supplier can meet has a
translation in every language, with the same blanks to fill; the choice is remembered; Arabic runs
from right to left; agents and forwarders stay in English."""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from string import Formatter

import pytest

from services.portal import actions, facts, files, i18n, links, whatsapp
from tests.test_private_pages import BUYER, _link, _url, world  # noqa: F401

HERE = Path(i18n.__file__).parent
OTHERS = [x for x in i18n.LANGUAGES if x != "en"]


def _refusals(module: str) -> set[str]:
    """The literal texts of ``Refused(...)``, ``_need(ok, ...)``, ``_plain(...)``, ``why=`` and ``t(...)`` in a module."""
    out: set[str] = set()
    for node in ast.walk(ast.parse((HERE / module).read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", getattr(node.func, "attr", ""))
        wanted = {"Refused": node.args[:1], "_need": node.args[1:2], "_plain": node.args[:2], "t": node.args[:1], "ValueError": node.args[:1] if module == "whatsapp.py" else []}.get(name, [])
        wanted = [*wanted, *(k.value for k in node.keywords if k.arg == "why")]
        for a in wanted:
            for x in ([a.body, a.orelse] if isinstance(a, ast.IfExp) else [a]):
                if isinstance(x, ast.Constant) and isinstance(x.value, str) and x.value:
                    out.add(x.value)
    return out


def sentences() -> set[str]:
    from shared.orchestration import inspection_plan
    out: set[str] = set()
    for name in ("shared", "buyer", "supplier", "request", "confirm", "plain", "base"):
        text = (HERE / "templates" / f"{name}.html.j2").read_text(encoding="utf-8")
        for m in re.finditer(r"""\b_b?\(("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""", text):
            out.add(ast.literal_eval(m.group(1)))
    for module in ("actions.py", "files.py", "facts.py", "router.py", "buyer_requests.py", "links.py", "whatsapp.py"):
        out |= _refusals(module)
    agent_only = {"checklist_sent", "bill_saved", "charges_saved", "quote_saved", "booking_saved", "news_saved"}
    out |= {v for k, v in actions.DONE.items() if k not in agent_only}
    out |= {actions._CHANGED, links._KEEP, links._DOES["buyer"], links._DOES["supplier"]}
    out |= set(whatsapp.NEWS.values()) | set(files.FIELDS.values()) | set(facts._VOYAGE.values())
    out |= set(facts._BUYER_DOCS.values()) | set(facts._SUPPLIER_DOCS.values()) | set(facts._RHYTHM.values())
    out |= {"passed", "not passed", "done, report on its way", "planned"}
    out |= {inspection_plan.META[t][k] for t in inspection_plan.ORDER for k in ("label", "when")}
    source = (HERE / "facts.py").read_text(encoding="utf-8")
    for block in re.findall(r"_steps\(\{(.*?)\}\)", source, re.DOTALL):
        out |= set(re.findall(r'"([A-Z][^"]+)":', block))
    out |= {f"{m}" for m in "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()}
    return out


def _blanks(text: str) -> list[str]:
    return sorted(f for _, f, _, _ in Formatter().parse(text) if f)


@pytest.mark.parametrize("lang", OTHERS)
def test_every_sentence_is_translated_with_the_same_blanks(lang):
    table, wanted = i18n.table(lang), sentences()
    assert not wanted - set(table), "sentences without a translation"
    assert not set(table) - wanted, "translations of sentences nobody shows any more"
    assert all(v.strip() and _blanks(k) == _blanks(v) for k, v in table.items())
    script = {"ar": "\u0600-\u06ff", "hi": "\u0900-\u097f", "ta": "\u0b80-\u0bff"}[lang]
    assert [k for k, v in table.items() if not re.search(f"[{script}]", v)] == []


def test_a_sentence_without_translation_stays_english_and_values_are_escaped():
    i18n.use("ar")
    assert i18n.t("Never translated {n}", n=3) == "Never translated 3"
    assert "<b>&lt;i&gt;</b>" in i18n.bold("Order {order}", order="<i>")
    assert i18n.use("xx") == "en" and i18n.direction() == "ltr" and i18n.direction("ar") == "rtl"
    assert i18n.day("2027-01-12") == "12 Jan 2027" and i18n.day("soon") == "soon" and i18n.day(None) == ""
    i18n.use("hi")
    assert i18n.day("2027-01-12T10:00:00Z") == "12 जनवरी 2027"
    i18n.use("en")


@pytest.mark.parametrize("header, lang", [
    ("ar-AE,ar;q=0.9,en;q=0.8", "ar"), ("en-US,ta;q=0.9", "en"), ("de-DE,ta;q=0.5,hi;q=0.7", "hi"), ("de", None), ("", None),
    (None, None), ("*;q=banana,,,;", None), ("x" * 5000, None)])
def test_the_browser_says_which_language(header, lang):
    assert i18n.from_browser(header) == lang


def test_the_choice_is_remembered_and_arabic_runs_from_the_right(world):
    url, ar = _url(world), i18n.table("ar")
    first = world.client.get(url, headers={"accept-language": "hi-IN,hi"})
    assert '<html lang="hi" dir="ltr"' in first.text and i18n.table("hi")["Accept the invoice"] in first.text
    chosen = world.client.get(url + "?lang=ar", headers={"accept-language": "hi"})
    assert '<html lang="ar" dir="rtl"' in chosen.text and ar["Accept the invoice"] in chosen.text
    again = world.client.get(url, headers={"accept-language": "hi"})
    assert '<html lang="ar" dir="rtl"' in again.text
    assert world.client.get(url + "?lang=zz").text.count('dir="rtl"')  # an unknown one changes nothing
    # what the reader does wrong is told in the same language; the figures stay as they are
    refused = world.client.post(f"{url}/accept-invoice", data={"name": "Ali"})
    assert refused.status_code == 409 and ar["Please tick the box to accept the invoice."] in refused.text
    assert "100,000.00" in refused.text and "PI-1" in refused.text
    assert ar["The documents are in English, and the English text is the one that counts."] in refused.text
    bad = world.client.post(f"{url}/files", content=b"nothing")
    assert bad.json()["detail"] == ar["Only photos (JPG, PNG, WebP) and PDF files can be sent here."]


def test_no_english_sentence_is_left_on_a_translated_page(world):
    for role in ("buyer", "supplier"):
        text = world.client.get(_url(world, role) + "?lang=ta").text
        shown = re.sub(r"<(script|style)\b.*?</\1>", "", text, flags=re.DOTALL)
        left = [k for k in sentences() if len(k) > 14 and "{" not in k and f">{k}<" in shown]
        assert left == []


async def test_the_email_says_the_news_twice(world):
    from services.portal import links as li
    deal = await world.deals.get("D-1")
    plain = await li.line_for("D-1", "buyer", BUYER, whatsapp.NEWS["pi_issued"])
    assert "العربية" not in plain and i18n.table("ar")[links._KEEP] not in plain
    await li.change("D-1", "buyer", set_={"lang": "ar"})
    both = await li.line_for("D-1", "buyer", BUYER, whatsapp.NEWS["pi_issued"])
    assert links._KEEP in both and i18n.table("ar")[links._KEEP] in both
    assert i18n.table("ar")[whatsapp.NEWS["pi_issued"]] in both and both.count(await _link(world)) == 2
    assert await li.line_for(deal.deal_id, "buyer", "stranger@x.test") == ""


if __name__ == "__main__":
    print(json.dumps(sorted(sentences()), indent=0, ensure_ascii=False))


def test_english_facts_keep_their_order_inside_arabic(world):  # noqa: F811
    """Without the marks a browser prints "25 kg bags" as "kg bags 25"."""
    assert 'dir="rtl"' in world.client.get(_url(world) + "?lang=ar").text
    here = Path(actions.__file__).parent / "templates"
    for name in ("buyer", "supplier", "confirm"):
        source = (here / f"{name}.html.j2").read_text(encoding="utf-8")
        assert not re.search(r"<dd>\{\{ [\w.]*(packing|address|product|company)", source), name
        assert not re.search(r"(?<!<bdi>)\{\{ \"%g\"\|format\([\w.]+\) \}\} MT", source), name
