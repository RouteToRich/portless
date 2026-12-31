"""Every browser case (``@ui`` in docs/testing/TEST_CASES.md) against the real console bundle, in Chromium.

    cd ../portless-ui && VITE_PORTLESS_ACCOUNT_ID=qa npx vite build --outDir dist-qa
    python -X utf8 scripts/browser_tests.py [--workers 3] [--only TC-UI-2] [--ui <bundle folder>]

Needs no database, no model and no key: the app runs in memory inside each worker (the automation worker,
``services/automation``), so nothing real is touched. The cases are split by chapter and run at the same time.
Exit 0 when none failed, 1 when one failed or could not get a browser, or when more cases than
``NOT_AUTOMATED_MAX`` have a step nobody has automated (lower that number when some are done, never raise it).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

NOT_AUTOMATED_MAX = 56
CASE_LIMIT_MINUTES = 15


def verdict(rows: list[dict[str, Any]], most: int = NOT_AUTOMATED_MAX) -> tuple[int, list[str]]:
    """Pure: exit code and the lines to print."""
    counts = Counter(r["status"] for r in rows)
    lines = [" · ".join(f"{counts[k]} {k.replace('_', ' ')}" for k in ("passed", "failed", "not_automated", "needs_browser"))]
    lines += [f"FAILED {r['tc_id']}[{r.get('iteration', 0)}]: {(r.get('error') or '')[:600]}" for r in rows if r["status"] in ("failed", "needs_browser")]
    bad = counts["failed"] + counts["needs_browser"]
    if counts["not_automated"] > most:
        lines.append(f"{counts['not_automated']} cases have a step nobody has automated; at most {most} are allowed")
        bad += 1
    if not counts["passed"]:
        lines.append("no case passed: nothing was tested")
        bad += 1
    return (1 if bad else 0), lines


def phases(only: str) -> list[str]:
    """The chapters with browser cases, the longest first."""
    from services.automation import catalogue
    size: Counter[str] = Counter()
    for case in catalogue.load()[1]:
        if case.layer == "ui" and (not only or case.tc_id.startswith(tuple(only.split(",")))):
            size[case.phase] += len(case.iterations())
    return [p for p, _ in size.most_common()]


def run_phase(phase: str, only: str, env: dict[str, str], folder: Path) -> list[dict[str, Any]]:
    report = folder / f"{phase}.json"
    command = [sys.executable, "-X", "utf8", "-m", "services.automation.worker", "--run-id", f"browser-{phase}-{os.getpid()}",
               "--scope", "catalogue", "--tag", "ui", "--phase", phase, "--report", str(report)]
    if only:
        command += ["--only", only]
    try:
        out = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=CASE_LIMIT_MINUTES * 60)
        if report.exists():
            return json.loads(report.read_text(encoding="utf-8"))
        why = (out.stdout + out.stderr)[-1500:]
    except subprocess.TimeoutExpired:
        why = f"not finished after {CASE_LIMIT_MINUTES} minutes"
    return [{"tc_id": phase, "status": "failed", "error": f"the worker gave no report: {why}"}]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--only", default="", help="case ids, or their beginnings, separated by commas")
    parser.add_argument("--ui", default="", help="folder of the console bundle (default ../portless-ui/dist-qa)")
    args = parser.parse_args()
    from services.automation.safety import worker_env
    env = worker_env(use_mongo=False)
    env.update({"LLM_GATEWAY_URL": "", "AUTOMATION_BROWSER": "auto"})
    for name in ("PLAYWRIGHT_BROWSERS_PATH",):
        if os.environ.get(name):
            env[name] = os.environ[name]
    if args.ui:
        env["AUTOMATION_UI_DIST"] = str(Path(args.ui).resolve())
    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(args.workers) as pool:
        parts = pool.map(lambda p: run_phase(p, args.only, env, Path(folder)), phases(args.only))
        rows = [row for part in parts for row in part]
    code, lines = verdict(rows)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
