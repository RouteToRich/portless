"""Add the review board's accepted findings to TRACKER.md as tasks and rebuild TRACKER.html.

    python -X utf8 .claude/skills/portless-review-board/scripts/append_findings.py docs/reviews/<date>-board/judged.json [--dry-run]

Owner Eng / QA → a task for Claude (C..), Ops / Legal / Biz → a task for the owner (Y..), in the
group "Review-board findings" with the next free number. P0 → now, P1 → first trade, P2 → grow.
A finding whose title is already a task, or whose board id and date were added before, is skipped.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "scripts"))
import tracker  # noqa: E402

GROUP = "## Review-board findings"
WHEN = {"P0": "now", "P1": "first trade", "P2": "grow"}
KIND = {"Eng": "build", "QA": "test", "Ops": "setting", "Legal": "paper", "Biz": "decision"}


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split())


def _line(text: str) -> str:
    return " ".join(text.split()).rstrip(".")


def _task(tid: str, f: dict, date: str) -> str:
    owner = f.get("owner") if f.get("owner") in KIND else "Eng"
    out = [f"- [ ] **{tid} · {_line(f['title']).replace('*', '')}** `{WHEN.get(f.get('priority', ''), 'first trade')}` `{KIND[owner]}`"]
    if f.get("why_money"):
        out.append(f"  - Why: {_line(f['why_money'])}.")
    seen = f"Evidence: {_line(f['evidence'])}. " if f.get("evidence") else ""
    out.append(f"  - Do: {_line(f.get('fix') or f['title'])}. {seen}(review-board {f.get('id', '?')} {date})")
    return "\n".join(out)


def append(text: str, judged: dict) -> tuple[str, list[str], list[str]]:
    """(new tracker text, added board ids, skipped board ids)."""
    date = judged.get("date", "")
    tasks = tracker.parse(text)
    titles = {_norm(t["title"]) for t in tasks}
    last = {k: max((int(t["id"][1:]) for t in tasks if t["id"][0] == k), default=0) for k in "YC"}
    new: dict[str, list[str]] = {"Y": [], "C": []}
    added, skipped = [], []
    for f in judged.get("findings", []):
        if f.get("status") != "accepted" or not f.get("title"):
            continue
        bid = f.get("id", "?")
        if f"(review-board {bid} {date})" in text or _norm(f["title"]) in titles:
            skipped.append(bid)
            continue
        titles.add(_norm(f["title"]))
        k = "Y" if f.get("owner") in ("Ops", "Legal", "Biz") else "C"
        last[k] += 1
        new[k].append(_task(f"{k}{last[k]:02d}", f, date))
        added.append(bid)
    for k, start, end in (("Y", "\n# Your tasks\n", "\n# Claude's tasks\n"), ("C", "\n# Claude's tasks\n", "\n# Already built")):
        if not new[k]:
            continue
        a = text.index(start)
        b = text.index(end, a)
        part = text[a:b].rstrip("\n")
        part += ("\n" if GROUP in part else f"\n\n{GROUP}\n\n") + "\n".join(new[k]) + "\n"
        text = text[:a] + part + text[b:]
    tracker.parse(text)  # still a valid tracker
    return text, added, skipped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("judged")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    judged = json.loads(Path(args.judged).read_text(encoding="utf-8"))
    text, added, skipped = append(tracker.MD.read_text(encoding="utf-8"), judged)
    if added and not args.dry_run:
        tracker.build(text)
    print(f"added {len(added)}: {', '.join(added) or '-'} · skipped (already listed) {len(skipped)}: {', '.join(skipped) or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
