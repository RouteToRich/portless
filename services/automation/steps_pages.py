"""Browser steps for the pages an outside company opens (private page of an order, public request page)
and for the daily pages of the console. The outside pages come from the backend itself, without a sign-in."""
from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlparse

from .engine import Ctx, step
from .steps_ui import _TIMEOUT, _clickable, _console, _path, _text, _visible, ui


def _date(text: str) -> str:
    """``{in 40 days}`` as the date a date field takes."""
    m = re.fullmatch(r"\{in (\d+) days\}", text)
    return (date.today() + timedelta(days=int(m.group(1)))).isoformat() if m else text


@step(r'I open the private page of the "(buyer|supplier)"')
async def private_page(ctx: Ctx, role: str) -> None:
    from services.deals.repository import get_repository
    from services.portal import links
    deal = await get_repository().get(ctx.ids["D"])
    url = await links.link(deal, role)
    assert url, f"no private page for the {role}"
    console = _console(ctx)
    await console.run(console.page.goto(urlparse(url).path, wait_until="domcontentloaded"))


@step(r'I open the link in the last e-mail')
async def link_in_mail(ctx: Ctx) -> None:
    found = re.search(r"https://portless-qa\.invalid(/\S+)", ctx.emails[-1]["body"]) if ctx.emails else None
    assert found, f"no link in the last e-mail; {len(ctx.emails)} written"
    console = _console(ctx)
    await console.run(console.page.goto(found.group(1), wait_until="domcontentloaded"))


@ui(r'I press "([^"]+)" as "([^"]+)"')
async def press_as(ctx: Ctx, console: Any, button: str, name: str) -> None:
    """The form this button belongs to: write the name, tick the box, press. Nothing else is filled in."""
    form = console.page.locator("form").filter(has=console.page.get_by_role("button", name=button, exact=True)).first
    await form.locator('input[name="name"]').fill(name, timeout=_TIMEOUT)
    tick = form.locator('input[name="agree"]')
    if await tick.count():
        await tick.check(timeout=_TIMEOUT)
    await form.get_by_role("button", name=button, exact=True).click(timeout=_TIMEOUT)
    await console.page.wait_for_load_state("domcontentloaded")


@step(r"the buyer sent a photo of the goods")
async def photo_sent(ctx: Ctx) -> None:
    from services.deals.repository import get_repository
    from services.portal import files, links
    deal = await get_repository().get(ctx.ids["D"])
    page = links.Page(deal=deal, role="buyer", email=ctx.ids["buyer_mail"], path="")
    assert (await files.save(page, "bags.jpg", b"\xff\xd8\xff" + b"0" * 60_000))["saved"]


@ui(r'I report ([\d.]+) tonnes? as bad as "([^"]+)"')
async def report_bad(ctx: Ctx, console: Any, tonnes: str, name: str) -> None:
    page = console.page
    await page.get_by_text("There is a problem with the goods").click(timeout=_TIMEOUT)
    form = page.locator("form").filter(has=page.get_by_role("button", name="Report the problem", exact=True))
    await form.locator('input[name="name"]').fill(name, timeout=_TIMEOUT)
    await form.locator('textarea[name="text"]').fill("Some bags are wet inside", timeout=_TIMEOUT)
    await form.locator('input[name="quantity"]').fill(tonnes, timeout=_TIMEOUT)
    await form.get_by_role("button", name="Report the problem", exact=True).click(timeout=_TIMEOUT)
    await page.wait_for_load_state("domcontentloaded")


@ui(r'the page does not contain "([^"]+)"')
async def not_in_source(ctx: Ctx, console: Any, text: str) -> None:
    """Not only not visible: not in what was sent to the browser either."""
    wanted = _text(ctx, text)
    assert wanted.lower() not in (await console.page.content()).lower(), f"{wanted!r} is on {_path(console.page)}"


@ui(r"the page reads from right to left")
async def right_to_left(ctx: Ctx, console: Any) -> None:
    assert await console.page.locator("html").get_attribute("dir") == "rtl"


@step(r'the page does not name the (buyer|supplier)')
async def does_not_name(ctx: Ctx, side: str) -> None:
    from services.deals.repository import get_repository
    from services.portal import links
    deal = await get_repository().get(ctx.ids["D"])
    party = links.party(deal, side)
    console = _console(ctx)
    source = (await console.run(console.page.content())).lower()
    for fact in (party.legal_name, party.email):
        assert fact and fact.lower() not in source, f"the page shows the {side}'s {fact!r}"


@ui(r'I choose "([^"]+)" in "([^"]+)"')
async def choose(ctx: Ctx, console: Any, option: str, label: str) -> None:
    await console.page.get_by_label(re.compile("^" + re.escape(label))).first.select_option(label=option, timeout=_TIMEOUT)


@ui(r'I fill the box "([^"]+)" with "([^"]*)"')
async def fill_exact(ctx: Ctx, console: Any, label: str, value: str) -> None:
    """A label that is also part of another one ("Port" and the list with "Portugal")."""
    await console.page.get_by_label(label, exact=True).first.fill(_text(ctx, value), timeout=_TIMEOUT)


@ui(r'I tick "([^"]+)"')
async def tick_box(ctx: Ctx, console: Any, label: str) -> None:
    await console.page.get_by_label(re.compile(re.escape(label))).first.check(timeout=_TIMEOUT)


@ui(r'I open the card "([^"]+)" and press "([^"]+)"')
async def press_in_card(ctx: Ctx, console: Any, words: str, button: str) -> None:
    """The one row or card that holds these words: its own button, not another company's."""
    page = console.page
    card = page.locator("[data-testid]").filter(has_text=_text(ctx, words)).filter(
        has=page.get_by_role("button", name=button, exact=True).or_(page.get_by_role("link", name=button, exact=True)))
    assert await _visible(card.last), f"no card with {words!r} and a button {button!r} on {_path(page)}"
    inside = card.last
    await inside.get_by_role("button", name=button, exact=True).or_(inside.get_by_role("link", name=button, exact=True)).first.click(timeout=_TIMEOUT)


@ui(r'in the dialog I fill "([^"]+)" with "([^"]*)"')
async def dialog_fill(ctx: Ctx, console: Any, label: str, value: str) -> None:
    await console.page.get_by_role("dialog").first.get_by_label(re.compile("^" + re.escape(label))).first.fill(_date(_text(ctx, value)), timeout=_TIMEOUT)


@ui(r'in the dialog I press "([^"]+)"')
async def dialog_press(ctx: Ctx, console: Any, button: str) -> None:
    await console.page.get_by_role("dialog").first.get_by_role("button", name=button, exact=True).first.click(timeout=_TIMEOUT)


@ui(r'I click the first "([^"]+)"')
async def click_first(ctx: Ctx, console: Any, name: str) -> None:
    await (await _clickable(console.page, _text(ctx, name))).click(timeout=_TIMEOUT)


@step(r"the exporter facts are set")
async def exporter_facts(ctx: Ctx) -> None:
    """Without them an agreement is a draft and is never sent."""
    import os
    facts = {"PORTLESS_ADDRESS": "QA desk, Chennai, India (automation)", "PORTLESS_IEC": "AABCP1234E", "PORTLESS_GSTIN": "33AABCP1234E1Z5",
             "PORTLESS_PAN": "AABCP1234E", "PORTLESS_SIGNATORY_NAME": "QA Signatory", "PORTLESS_SIGNATORY_TITLE": "Director",
             "PORTLESS_CONTRACT_LAW": "Laws of England and Wales", "PORTLESS_LUT_ARN": "AD330326000000X", "PORTLESS_AD_CODE": "0000000-0000000"}
    before = {k: os.environ.get(k) for k in facts}
    os.environ.update(facts)

    def restore() -> None:
        for k, v in before.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    ctx.undo.append(restore)


@ui(r'in the dialog I fill the reason "([^"]+)"')
async def dialog_reason(ctx: Ctx, console: Any, reason: str) -> None:
    await console.page.get_by_test_id("reason-text").fill(_text(ctx, reason), timeout=_TIMEOUT)


@step(r"I wait like a person who fills in a form")
async def like_a_person(ctx: Ctx) -> None:
    """The request page refuses a form that was sent faster than a person can write."""
    await asyncio.sleep(4.2)
