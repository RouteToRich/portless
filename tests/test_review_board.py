"""The review-board skill: briefs exist and accepted findings land in TRACKER.md once
(.claude/skills/portless-review-board)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "portless-review-board"
_spec = importlib.util.spec_from_file_location("append_findings", SKILL / "scripts" / "append_findings.py")
af = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(af)

TRACKER = """# PortLess tracker

**Goal: trades that run themselves.**

## Where we stand

<!-- counts:start -->
<!-- counts:end -->

# Your tasks

## 1. First

- [ ] **Y01 · Escrow watcher alert** `now` `setting`

# Claude's tasks

## A. First

- [x] **C07 · Funnel analytics** `grow` `build`

# Already built

- Things.
"""


def test_the_skill_has_its_members_and_judge():
    assert (SKILL / "SKILL.md").read_text(encoding="utf-8").startswith("---\nname: portless-review-board")
    members = {p.stem for p in (SKILL / "members").glob("*.md")}
    assert members == {"trader", "cfo", "compliance", "operations", "counterparty", "ceo", "engineer", "operator"}
    for m in members:
        text = (SKILL / "members" / f"{m}.md").read_text(encoding="utf-8")
        assert "**Checklist**" in text and "## Learned" in text and f'"member": "{m}"' in text
    assert "judged.json" in (SKILL / "judge.md").read_text(encoding="utf-8")


def _judged():
    return {"date": "2026-11-19", "findings": [
        {"id": "B-01", "status": "accepted", "title": "Supplier payout fee not reconciled", "priority": "P0", "owner": "Eng",
         "fix": "Compare the Payoneer fee with the assumed %", "why_money": "a hidden fee eats the margin",
         "evidence": "services/escrow_guard/service.py:700"},
        {"id": "B-02", "status": "accepted", "title": "Funnel analytics", "priority": "P1"},          # already done
        {"id": "B-03", "status": "rejected", "title": "Nice colours", "reason": "no money"},
        {"id": "B-04", "status": "accepted", "title": "Buyer reply rate per corridor on the radar", "priority": "P2",
         "owner": "Biz"},
        {"id": "B-05", "status": "accepted", "title": "Escrow watcher alert", "priority": "P1"},      # already open
    ]}


def test_accepted_findings_become_tasks_once():
    new, added, skipped = af.append(TRACKER, _judged())
    assert added == ["B-01", "B-04"] and skipped == ["B-02", "B-05"]
    tasks = {t["id"]: t for t in af.tracker.parse(new)}
    assert set(tasks) == {"Y01", "Y02", "C07", "C08"}
    eng, biz = tasks["C08"], tasks["Y02"]
    assert (eng["title"], eng["when"], eng["kind"], eng["group"]) == (
        "Supplier payout fee not reconciled", "now", "build", "Review-board findings")
    assert eng["Why"] == "a hidden fee eats the margin."
    assert eng["Do"] == ("Compare the Payoneer fee with the assumed %. Evidence: services/escrow_guard/service.py:700. "
                         "(review-board B-01 2026-11-19)")
    assert (biz["who"], biz["when"], biz["kind"]) == ("you", "grow", "decision")
    again, added2, _ = af.append(new, _judged())
    assert added2 == [] and again == new


def test_a_second_board_adds_to_the_same_group():
    first, _, _ = af.append(TRACKER, _judged())
    second, added, _ = af.append(first, {"date": "2026-12-01", "findings": [
        {"id": "B-01", "status": "accepted", "title": "Another gap", "priority": "P1", "owner": "QA"}]})
    assert added == ["B-01"] and second.count(af.GROUP) == first.count(af.GROUP)
    assert af.tracker.parse(second)[-1]["id"] == "C09"


def test_the_cli_writes_both_files(tmp_path, monkeypatch):
    md, page = tmp_path / "TRACKER.md", tmp_path / "TRACKER.html"
    md.write_text(TRACKER, encoding="utf-8")
    monkeypatch.setattr(af.tracker, "MD", md)
    monkeypatch.setattr(af.tracker, "PAGE", page)
    judged = tmp_path / "judged.json"
    judged.write_text(json.dumps(_judged()), encoding="utf-8")
    assert af.main([str(judged), "--dry-run"]) == 0 and not page.exists()
    assert af.main([str(judged)]) == 0
    assert "C08 · Supplier payout fee" in md.read_text(encoding="utf-8") and af.tracker.up_to_date()
