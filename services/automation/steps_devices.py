"""The console on a phone and without a mouse (tracker C26): facts measured in the page, for every page alike."""
from __future__ import annotations

from typing import Any

from .engine import Ctx
from .steps_ui import _text, ui

PHONE = {"width": 390, "height": 844}

_OUTSIDE = """() => {
  const width = window.innerWidth, out = [];
  const shown = (e) => { const s = getComputedStyle(e), r = e.getBoundingClientRect();
    return s.visibility !== 'hidden' && s.display !== 'none' && +s.opacity > 0 && r.width > 0 && r.height > 0; };
  // A wide table may scroll inside its own frame; the page itself must not.
  const frame = (e) => { for (let p = e.parentElement; p && p.tagName !== 'MAIN' && p !== document.body; p = p.parentElement)
      if (/auto|scroll/.test(getComputedStyle(p).overflowX) && p.scrollWidth > p.clientWidth) return true; return false; };
  for (const e of document.querySelectorAll('button,a,input,select,textarea,h1,h2,h3,p,span,td,label,[role=tab]')) {
    if (e.closest('aside') || e.querySelector('button,a,input,p,span') || !shown(e)) continue;
    const r = e.getBoundingClientRect();
    if ((r.right > width + 1 || r.left < -1) && !frame(e))
      out.push(`${e.tagName.toLowerCase()} "${(e.innerText || e.placeholder || e.getAttribute('aria-label') || '').trim().slice(0, 40)}" ${Math.round(r.left)}-${Math.round(r.right)}`);
  }
  const main = document.querySelector('main');
  if (main && main.scrollWidth > main.clientWidth + 1) out.unshift(`the page is ${main.scrollWidth} wide, the screen shows ${main.clientWidth}`);
  if (out.length === 1 && main) for (const e of main.querySelectorAll('*')) {  // no words outside: name the widest box
    if (e.getBoundingClientRect().right > width + 1 && !frame(e) && ![...e.children].some((c) => c.getBoundingClientRect().right > width + 1))
      out.push(`${e.tagName.toLowerCase()}.${String(e.className).slice(0, 60)} "${(e.innerText || '').slice(0, 30)}"`);
  }
  return [...new Set(out)];
}"""

_SMALL = """() => [...document.querySelectorAll('input,select,textarea')].filter((e) => e.offsetParent && !/checkbox|radio/.test(e.type)
  && parseFloat(getComputedStyle(e).fontSize) < 16).map((e) => e.placeholder || e.getAttribute('aria-label') || e.name || e.id || e.tagName)"""

_MOUSE_ONLY = """() => {
  const keys = 'a[href],button,input,select,textarea,summary,label,option,[tabindex]:not([tabindex="-1"]),[role=tab],[role=menuitem]';
  const out = [];
  for (const e of document.querySelectorAll('body *')) {
    if (getComputedStyle(e).cursor !== 'pointer' || !e.getBoundingClientRect().width) continue;
    if (e.parentElement && getComputedStyle(e.parentElement).cursor === 'pointer') continue;  // the outermost one counts
    if (!e.closest(keys)) out.push(`${e.tagName.toLowerCase()} "${(e.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 50)}"`);
  }
  return [...new Set(out)];
}"""

_NAMELESS = """() => {
  const name = (e) => (e.innerText || '').trim() || e.getAttribute('aria-label') || e.title || e.placeholder
    || (e.labels && [...e.labels].map((l) => l.innerText).join('').trim())
    || (e.getAttribute('aria-labelledby') || '').split(' ').map((i) => document.getElementById(i)?.innerText || '').join('').trim()
    || e.querySelector('img[alt],svg[aria-label],svg title')?.textContent || '';
  return [...document.querySelectorAll('button,a[href],input:not([type=hidden]),select,textarea,[role=button]')]
    .filter((e) => e.getBoundingClientRect().width && !name(e)).map((e) => e.outerHTML.slice(0, 140));
}"""


async def _each_tab(page: Any, script: str) -> list[str]:
    """The page as it opens, and every tab of it."""
    await page.wait_for_timeout(400)
    found = list(await page.evaluate(script))
    for i in range(await page.get_by_role("tab").count()):
        tab = page.get_by_role("tab").nth(i)
        label = (await tab.inner_text()).strip()
        await tab.click()
        await page.wait_for_timeout(350)
        found += [f"[{label}] {x}" for x in await page.evaluate(script)]
    return list(dict.fromkeys(found))


@ui(r"the screen is a phone")
async def phone(ctx: Ctx, console: Any) -> None:
    await console.page.set_viewport_size(PHONE)


@ui(r"everything on the page fits the screen")
async def fits(ctx: Ctx, console: Any) -> None:
    found = await _each_tab(console.page, _OUTSIDE)
    assert not found, f"{len(found)} outside the screen: " + " | ".join(found[:12])


@ui(r"no field makes the phone zoom in")
async def no_zoom(ctx: Ctx, console: Any) -> None:
    found = await _each_tab(console.page, _SMALL)
    assert not found, "iPhones zoom into fields under 16 px: " + " | ".join(found[:12])


@ui(r"everything that can be clicked can be reached with the keyboard")
async def keyboard(ctx: Ctx, console: Any) -> None:
    found = await _each_tab(console.page, _MOUSE_ONLY)
    assert not found, f"{len(found)} only for the mouse: " + " | ".join(found[:12])


@ui(r"every button and field has a name")
async def named(ctx: Ctx, console: Any) -> None:
    found = await _each_tab(console.page, _NAMELESS)
    assert not found, f"{len(found)} without a name: " + " | ".join(found[:8])


@ui(r'I press "([^"]+)" on the keyboard')
async def press(ctx: Ctx, console: Any, key: str) -> None:
    await console.page.keyboard.press(key)


@ui(r'the keyboard reaches "([^"]+)"')
async def reaches(ctx: Ctx, console: Any, words: str) -> None:
    words = _text(ctx, words)
    for _ in range(80):
        await console.page.keyboard.press("Tab")
        if words in await console.page.evaluate("() => (document.activeElement?.innerText || '') + (document.activeElement?.getAttribute('aria-label') || '')"):
            return
    raise AssertionError(f"80 times Tab and never on {words!r}")


@ui(r"the keyboard focus can be seen")
async def focus_seen(ctx: Ctx, console: Any) -> None:
    seen = await console.page.evaluate("""() => { const s = getComputedStyle(document.activeElement);
      return (s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0) || s.boxShadow !== 'none'; }""")
    assert seen, "nothing shows where the keyboard is"
