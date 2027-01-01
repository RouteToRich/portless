"""TRACKER.md is the one task list and TRACKER.html is the page made from it (scripts/tracker.py)."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("tracker", ROOT / "scripts" / "tracker.py")
tr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tr)

SMALL = """# T

**Goal: trades.**

## Phases

| Phase | What | Ready | Focus | Your tasks | Claude's tasks |
|---|---|---|---|---|---|
| 1. Start | begin | built | Y01 | Y01 to Y02 | C01 |

<!-- ready:start -->
<!-- ready:end -->

| Step | Ready | Missing |
|---|---|---|
| Find | Works today | Y01 |
| Pay | Needs a real trial | C01 |

<!-- counts:start -->
<!-- counts:end -->

# Your tasks

## 1. First

- [ ] **Y01 · Open <b>an</b> account** `now` `account`
  - Why: money & "trust".
  - Do: set `A_KEY=<value>`.
- [ ] **Y02 · Second** `later` `setting`
  - After: Y01, C01

# Claude's tasks

## A. First

- [x] **C01 · Build it** `first trade` `build`

# Already built

- Things.
"""


def text() -> str:
    return tr.MD.read_text(encoding="utf-8")


def test_the_page_is_up_to_date():
    assert tr.up_to_date(), "run python -X utf8 scripts/tracker.py build"


def test_the_real_list_is_complete_and_its_links_work():
    tasks = tr.parse(text())
    ids = {t["id"] for t in tasks}
    assert {t["who"] for t in tasks} == {"you", "claude"}
    assert set(re.findall(r"\b[YC]\d{2,3}\b", text())) <= ids
    for t in tasks:
        assert t.get("Why") or t.get("Do") or t.get("After"), f"{t['id']} explains nothing"
        assert t["id"] not in tr.after(t)


def test_every_task_is_in_one_phase_and_only_later_work_waits_for_phase_5():
    tasks = {t["id"]: t for t in tr.parse(text())}
    rows = [[c.strip() for c in ln.strip("|").split("|")] for ln in text().splitlines() if re.match(r"\| \d\. ", ln)]
    phases = [tr._ids(r[4]) + tr._ids(r[5]) for r in rows]
    assert sorted(i for p in phases for i in p) == sorted(tasks)
    for n, (row, ids) in enumerate(zip(rows, phases), 1):
        assert tr._ids(row[3]) and set(tr._ids(row[3])) <= set(ids)
        assert {tasks[i]["when"] for i in ids} <= ({"now", "first trade"} if n < 5 else {"grow", "later"})


def test_every_step_says_how_ready_it_is():
    steps = text().split("## How ready is each step", 1)[1].split("\n## ", 1)[0]
    rows = [ln.split("|")[2].strip() for ln in steps.splitlines() if ln.startswith("|")][2:]
    assert len(rows) == 12 and set(rows) <= set(tr.READY)
    assert "**Of 12 steps**" in steps


def test_no_circle_of_waiting_tasks():
    waits = {t["id"]: set(tr.after(t)) for t in tr.parse(text())}
    while free := [i for i, w in waits.items() if not w]:
        for i in free:
            del waits[i]
        for w in waits.values():
            w.difference_update(free)
    assert not waits, f"these wait for each other: {sorted(waits)}"


def test_the_old_lists_are_gone():
    for name in ("todo", "todo1.txt", "needed/todo", "PRODUCTION_TRACKER.md"):
        assert not (ROOT / name).exists()


def test_the_page_needs_nothing_from_the_internet_and_shows_every_task():
    page = tr.PAGE.read_text(encoding="utf-8")
    assert not re.search(r"(src|href)=\"(https?:)?//", page)
    assert page.count('<article class="task') == len(tr.parse(text()))
    assert "{{" not in page and "contenteditable" not in page and "<textarea" not in page


def test_text_is_escaped_and_ticks_come_from_the_file():
    page = tr.page(SMALL)
    assert "Open &lt;b&gt;an&lt;/b&gt; account" in page and "<code>A_KEY=&lt;value&gt;</code>" in page
    assert re.search(r'id="c-C01" checked', page) and not re.search(r'id="c-Y01" checked', page)
    assert 'data-after="Y01 C01"' in page and 'data-ids="Y01 Y02 C01" data-focus="Y01"' in page
    assert '<span class="ready trial">Needs a real trial</span>' in page


def test_done_and_open_change_only_the_mark(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tr, "MD", tmp_path / "T.md")
    monkeypatch.setattr(tr, "PAGE", tmp_path / "T.html")
    tr.MD.write_text(SMALL, encoding="utf-8")
    assert tr.main(["build"]) == 0
    before = text()
    assert "**1 of 3 tasks done.**" in before and "| Now | 1 | 0 |" in before
    assert "**Of 2 steps** · works today: 1, needs a real trial: 1." in before
    assert tr.main(["done", "y01,"]) == 0
    assert "- [x] **Y01" in text() and "**2 of 3 tasks done.**" in text() and tr.main(["--check"]) == 0
    assert tr.main(["open", "Y01"]) == 0 and text() == before
    assert tr.main(["done", "Y99"]) == 1 and "Y99" in capsys.readouterr().err and text() == before
    tr.PAGE.write_text("old", encoding="utf-8")
    assert tr.main(["--check"]) == 1 and tr.main([]) == 2


@pytest.mark.parametrize("old, new", [
    ("**Y02", "**Y01"), ("Y01, C01", "Y77"), ("`later`", "`soon`"), ("**Y02", "**C02"), ("- After:", "- Then:"),
])
def test_a_wrong_line_is_named(old, new):
    with pytest.raises(ValueError, match="line|ids"):
        tr.parse(SMALL.replace(old, new))
