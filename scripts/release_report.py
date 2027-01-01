"""A short report per release (TRACKER C34): what went live, in the words of the tracker and the commits.

  python -X utf8 scripts/release_report.py <before>..<after>

Written by post-deploy-smoke.yml onto the page of its run, next to the result of the check.
"""
from __future__ import annotations

import re
import subprocess
import sys

AREAS = (("Money", ("services/escrow_guard/", "services/dealmaker/", "shared/orchestration/chargebacks", "shared/orchestration/trade_costs",
                    "shared/orchestration/order_lines", "shared/fx_", "shared/currency")),
         ("Negotiation and e-mails", ("agents/", "services/email_", "shared/orchestration/notifications", "shared/orchestration/outreach")),
         ("Radar, buyers and suppliers", ("services/trade_min/", "services/sourcing/", "services/match_engine/", "shared/connectors/")),
         ("Inspection, ship and customs", ("services/shield_link/", "services/docugen/", "shared/documents/", "shared/orchestration/cha")),
         ("Pages for buyers and suppliers", ("services/portal/",)),
         ("Checks and rules", ("shared/orchestration/compliance", "shared/orchestration/export_certs", "shared/auth/")),
         ("Tests", ("tests/", "docs/testing/", ".github/")))


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def report(commits: str, files: str, tracker_diff: str, tests_diff: str) -> str:
    """Pure: the texts git gives → the report."""
    out = ["## What went live", ""]
    out += [f"- {line}" for line in commits.splitlines() if line.strip()] or ["- nothing"]
    done = [m[1] for m in re.finditer(r"^\+- \[x\] \*\*([^*]+)\*\*", tracker_diff, re.M)]
    was = set(re.findall(r"^-- \[x\] \*\*([^*]+)\*\*", tracker_diff, re.M))
    if done := [d for d in done if d not in was]:
        out += ["", "**Tasks finished:** " + "; ".join(done)]
    touched = {name: n for name, starts in AREAS if (n := sum(f.startswith(starts) for f in files.splitlines()))}
    if touched:
        out += ["", "**Parts changed (files):** " + ", ".join(f"{k} {v}" for k, v in touched.items())]
    added = len(re.findall(r"^\+\s*(?:async )?def test_", tests_diff, re.M)) - len(re.findall(r"^-\s*(?:async )?def test_", tests_diff, re.M))
    if added:
        out += ["", f"**Tests:** {added:+d}"]
    return "\n".join(out) + "\n"


def main(argv: list[str]) -> int:
    span = argv[0] if argv else "HEAD~1..HEAD"
    if re.match(r"0{40}\.\.", span) or not span.split("..")[0]:
        span = "HEAD~1..HEAD"   # a new branch, or started by hand: the last commit
    print(report(_git("log", "--format=%s", span), _git("diff", "--name-only", span),
                 _git("diff", "-U0", span, "--", "TRACKER.md"), _git("diff", "-U0", span, "--", "tests")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
