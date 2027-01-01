"""The one task list: TRACKER.md is the source, TRACKER.html the page made from it.

    python -X utf8 scripts/tracker.py build            # rebuild the page and the counts
    python -X utf8 scripts/tracker.py done Y01 C03     # mark tasks as done, then rebuild
    python -X utf8 scripts/tracker.py open Y01         # take a mark back
    python -X utf8 scripts/tracker.py --check          # exit 1 when the page is out of date

A task is ``- [ ] **Y01 · Title** `when` `kind``` with indented ``- Why: / Do: / Done when: / Result: / After:``
lines. Y = the owner, C = Claude. "After" names the tasks that must be finished first.
"""
from __future__ import annotations

import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MD, PAGE, SHELL = ROOT / "TRACKER.md", ROOT / "TRACKER.html", ROOT / "scripts" / "tracker_page.html"
WHEN = {"now": "Now", "first trade": "Before the first real trade", "grow": "After the first trades", "later": "Later"}
KINDS = ("account", "setting", "decision", "paper", "data", "check", "build", "test")
TASK = re.compile(r"^- \[([ x])\] \*\*([YC]\d{2,3}) · (.+?)\*\* `([^`]+)` `([^`]+)`$")
FACT = re.compile(r"^  - (Why|Do|Done when|Result|After): (.+)$")
START, END = "<!-- counts:start -->", "<!-- counts:end -->"
READY_START, READY_END = "<!-- ready:start -->", "<!-- ready:end -->"
# How ready a step is for a real trade: the words of the table, and the colour on the page.
READY = {"Works today": "ok", "Works in part": "part", "Needs your setup": "setup", "Needs a real trial": "trial",
         "Needs your decision": "choice", "After the first trade": "wait"}


def parse(text: str) -> list[dict]:
    """Every task in order. A line that looks like a task but does not follow the form is an error."""
    tasks: list[dict] = []
    who = group = ""
    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith("# "):
            who, group = {"# Your tasks": "you", "# Claude's tasks": "claude"}.get(line, ""), ""
        elif line.startswith("## "):
            group = line[3:]
        elif who and re.match(r"\s*- \[", line):
            m = TASK.match(line)
            if not m or m[4] not in WHEN or m[5] not in KINDS or (m[2][0] == "Y") != (who == "you"):
                raise ValueError(f"line {n} is not a task: {line}")
            tasks.append({"id": m[2], "done": m[1] == "x", "title": m[3], "when": m[4], "kind": m[5], "who": who, "group": group})
        elif who and tasks and (f := FACT.match(line)):
            tasks[-1][f[1]] = f[2]
        elif who and line.startswith(" "):
            raise ValueError(f"line {n} is not a fact of a task: {line}")
    ids = [t["id"] for t in tasks]
    twice = {i for i in ids if ids.count(i) > 1}
    unknown = {a for t in tasks for a in after(t)} - set(ids)
    if twice or unknown:
        raise ValueError(f"ids used twice: {sorted(twice)}; unknown ids: {sorted(unknown)}")
    return tasks


def after(task: dict) -> list[str]:
    return re.findall(r"[YC]\d{2,3}", task.get("After", ""))


def counts(tasks: list[dict]) -> str:
    rows = [f"| {label} | " + " | ".join(
        str(sum(t["who"] == w and t["when"] == key and not t["done"] for t in tasks)) for w in ("you", "claude")) + " |"
        for key, label in WHEN.items()]
    done = sum(t["done"] for t in tasks)
    return "\n".join([START, f"**{done} of {len(tasks)} tasks done.** Still open:", "",
                      "| When | You | Claude |", "|---|---:|---:|", *rows, END])


def ready(text: str) -> str:
    """One sentence from the second column of the step table."""
    found = re.findall(rf"^\| [^|]+ \| ({'|'.join(READY)}) \|", text, re.M)
    parts = ", ".join(f"{name.lower()}: {found.count(name)}" for name in READY if name in found)
    return "\n".join([READY_START, f"**Of {len(found)} steps** · {parts}.", READY_END])


def with_counts(text: str) -> str:
    text = re.sub(re.escape(READY_START) + ".*?" + re.escape(READY_END), lambda _: ready(text), text, count=1, flags=re.S)
    return re.sub(re.escape(START) + ".*?" + re.escape(END), lambda _: counts(parse(text)), text, count=1, flags=re.S)


def inline(text: str) -> str:
    out = []
    for i, part in enumerate(text.split("`")):
        if i % 2:
            out.append(f"<code>{html.escape(part)}</code>")
            continue
        part = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(part, quote=False))
        out.append(re.sub(r"\b([YC]\d{2,3})\b", r'<a href="#\1">\1</a>', part))
    return "".join(out)


def _ids(cell: str) -> list[str]:
    """``Y01 to Y03, C37`` → every id."""
    out: list[str] = []
    for a, b in re.findall(r"([YC]\d{2,3})(?: to ([YC]\d{2,3}))?", cell):
        out += [f"{a[0]}{n:02d}" for n in range(int(a[1:]), int(b[1:] if b else a[1:]) + 1)]
    return out


def _cell(text: str) -> str:
    return f'<span class="ready {READY[text]}">{text}</span>' if text in READY else inline(text)


def _table(lines: list[str]) -> str:
    rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in lines if not re.match(r"^\|[\s:|-]+\|$", ln)]
    if rows[0][0] == "Phase":  # a card each; the bar, the open tasks and "Focus now" follow the ticks
        return '<div class="phases">' + "".join(
            f'<article class="phase" data-ids="{" ".join(_ids(r[4]) + _ids(r[5]))}" data-focus="{" ".join(_ids(r[3]))}">'
            f'<h3>{inline(r[0])} <span class="tag"></span></h3><p>{inline(r[1])}.</p><p class="soft"><b>PortLess:</b> {inline(r[2])}.</p>'
            f'<div class="bar"><i></i></div><p class="left soft"></p><div class="first"></div>'
            f'<button type="button" data-phase="{n}">Show its tasks</button></article>'
            for n, r in enumerate(rows[1:], 1)) + "</div>"
    cells = [f"<tr>{''.join(f'<{tag}>{_cell(c)}</{tag}>' for c in r)}</tr>" for r, tag in zip(rows, ["th"] + ["td"] * len(rows))]
    return f'<div class="wrap"><table>{"".join(cells)}</table></div>'


def render(text: str) -> str:
    """Headings, paragraphs, lists and tables; enough for this file."""
    out: list[str] = []
    for block in re.split(r"\n\s*\n", re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()):
        lines = block.strip().splitlines()
        while lines and (m := re.match(r"^(#{1,2}) (.+)$", lines[0])):
            out.append(f"<h2>{inline(m[2])}</h2>")
            lines = lines[1:]
        if not lines:
            continue
        if lines[0].startswith("|"):
            out.append(_table(lines))
        elif lines[0].startswith("- "):
            out.append("<ul>" + "".join(f"<li>{inline(ln[2:])}</li>" for ln in lines) + "</ul>")
        else:
            out.append(f"<p>{inline(' '.join(lines))}</p>")
    return "\n".join(out)


def _sentence(text: str) -> str:
    return inline(text[0].upper() + text[1:])


def _card(t: dict) -> str:
    facts = "".join(f"<p><b>{name}:</b> {_sentence(t[key])}</p>" for key, name in (("Do", "What to do"), ("Done when", "Done when"), ("Result", "Result")) if t.get(key))
    urgent = ' class="now"' if t["when"] == "now" else ""
    return (f'<article class="task {t["who"]}" id="{t["id"]}" data-who="{t["who"]}" data-when="{t["when"]}" data-done="{int(t["done"])}" '
            f'data-after="{" ".join(after(t))}"><input type="checkbox" id="c-{t["id"]}"{" checked" if t["done"] else ""}><div>'
            f'<label for="c-{t["id"]}"><span class="id">{t["id"]}</span> {html.escape(t["title"], quote=False)}</label>'
            f'<div class="meta"><span{urgent}>{WHEN[t["when"]]}</span><span>{t["kind"].capitalize()}</span><span class="waits"></span></div>'
            + (f'<p class="why">{_sentence(t["Why"])}</p>' if t.get("Why") else "")
            + (f"<details><summary>How</summary>{facts}</details>" if facts else "") + "</div></article>")


def page(text: str) -> str:
    tasks = parse(text)
    head, rest = text.split("\n# Your tasks\n", 1)
    rest = rest[rest.index("\n# Already built"):]
    intro, overview = head.split("\n## ", 1)
    title, *body = intro.strip().split("\n\n")
    groups: dict[tuple[str, str], list[dict]] = {}
    for t in tasks:
        groups.setdefault((t["who"], t["group"]), []).append(t)
    notes = {g: m.strip() for g, m in re.findall(r"^## (.+)\n\n((?!- \[)[^\n#]+)\n", text, re.M)}
    shown = "".join(
        f'<section class="group"><h3>{"You" if who == "you" else "Claude"}: {html.escape(group, quote=False)}</h3>'
        + (f'<p class="soft">{inline(notes[group])}</p>' if group in notes else "") + "".join(map(_card, rows)) + "</section>"
        for (who, group), rows in groups.items())
    goal = body[0].strip("*").removeprefix("Goal: ")
    parts = {"INTRO": f'<h1>{inline(title[2:])}</h1><p class="goal"><b>Goal:</b> {_sentence(goal)}</p>'
                      '<p class="soft">Tick a task when it is finished. Ticks stay in this browser; '
                      '"Copy my changes" puts them into a message for Claude. The text cannot be changed here.</p>',
             "OVERVIEW": render("## " + overview), "TASKS": shown, "REST": render(rest)}
    return re.sub(r"\{\{(\w+)\}\}", lambda m: parts[m[1]], SHELL.read_text(encoding="utf-8"))


def mark(text: str, ids: list[str], done: bool) -> str:
    known = {t["id"] for t in parse(text)}
    if wrong := [i for i in ids if i not in known]:
        raise ValueError(f"no such task: {', '.join(wrong)}")
    for i in ids:
        text = re.sub(rf"^- \[[ x]\] \*\*{i} ", f"- [{'x' if done else ' '}] **{i} ", text, flags=re.M)
    return text


def build(text: str) -> None:
    text = with_counts(text)
    MD.write_text(text, encoding="utf-8", newline="\n")
    PAGE.write_text(page(text), encoding="utf-8", newline="\n")


def up_to_date() -> bool:
    text = MD.read_text(encoding="utf-8")
    return with_counts(text) == text and PAGE.exists() and PAGE.read_text(encoding="utf-8") == page(text)


def main(argv: list[str]) -> int:
    if argv == ["--check"]:
        ok = up_to_date()
        print("tracker up to date" if ok else "tracker out of date: run python -X utf8 scripts/tracker.py build")
        return 0 if ok else 1
    if not argv or argv[0] not in ("build", "done", "open") or (argv[0] != "build" and len(argv) < 2):
        print(__doc__)
        return 2
    try:
        text = MD.read_text(encoding="utf-8")
        build(text if argv[0] == "build" else mark(text, [a.upper().strip(",") for a in argv[1:]], argv[0] == "done"))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    tasks = parse(MD.read_text(encoding="utf-8"))
    print(f"{sum(t['done'] for t in tasks)} of {len(tasks)} tasks done")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
