"""Every case of docs/testing/TEST_CASES.md that needs no browser and no model, against a real MongoDB.

    docker run -d -p 27101:27017 mongo:7        # one server per worker, throw-away
    python -X utf8 scripts/catalogue_tests.py mongodb://127.0.0.1:27101 [mongodb://127.0.0.1:27102 ...] [--only TC-RSK]
    python -X utf8 scripts/catalogue_tests.py --memory 4          # without a database

The database is emptied first, so only a server on this computer is accepted: never the live one. Each
server gets one worker (two workers would take each other's watcher locks). Browser cases have their own
script (browser_tests.py); the LLM journeys run on Mondays and Thursdays (nightly-automation.yml).

A case tagged ``@known-defect`` is expected to fail: it is listed, and it fails the run once it passes, so
the tag is taken off. Exit 0 when nothing else failed, 1 otherwise.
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
from queue import Empty, Queue
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

NOT_AUTOMATED_MAX = 1
"""TC-RSK-066 waits for the owner's decision DEC-10. Never raise this number."""
PHASE_LIMIT_MINUTES = 15
_LOCAL = {"localhost", "127.0.0.1", "::1"}


def assert_local(uri: str) -> None:
    host = urlparse(uri).hostname
    if not uri.startswith("mongodb://") or host not in _LOCAL or "," in uri:
        raise SystemExit(f"refused: only a throw-away MongoDB on this computer, not {host}")


def verdict(rows: list[dict[str, Any]], known: set[str], most: int = NOT_AUTOMATED_MAX) -> tuple[int, list[str]]:
    """Pure: exit code and the lines to print."""
    counts = Counter(r["status"] for r in rows)
    failed = [r for r in rows if r["status"] == "failed"]
    expected = {r["tc_id"] for r in failed if r["tc_id"] in known}
    lines = [f"{counts['passed']} passed · {len(failed)} failed ({len(expected)} known) · {counts['not_automated']} not automated"]
    bad = [r for r in failed if r["tc_id"] not in known]
    lines += [f"FAILED {r['tc_id']}[{r.get('iteration', 0)}]: {(r.get('error') or '')[:600]}" for r in bad]
    lines += [f"known defect {tc}" for tc in sorted(expected)]
    fixed = sorted(known & {r["tc_id"] for r in rows if r["status"] == "passed"} - expected)
    lines += [f"FIXED {tc}: take its @known-defect tag off" for tc in fixed]
    code = 1 if bad or fixed else 0
    if counts["not_automated"] > most:
        lines += [f"no step for {r['tc_id']}: {(r.get('error') or '')[:200]}" for r in rows if r["status"] == "not_automated"]
        code = 1
    if not counts["passed"]:
        lines.append("no case passed: nothing was tested")
        code = 1
    return code, lines


def plan(only: str) -> tuple[list[str], set[str]]:
    """The chapters with such cases, the longest first, and the cases expected to fail."""
    from services.automation import catalogue
    size: Counter[str] = Counter()
    known: set[str] = set()
    for case in catalogue.load()[1]:
        if case.layer == "ui" or any(t.startswith("@journey:") for t in case.tags):
            continue
        if only and not case.tc_id.startswith(tuple(only.split(","))):
            continue
        size[case.phase] += len(case.iterations())
        if "@known-defect" in case.tags:
            known.add(case.tc_id)
    if "e2e" in size:  # whole trades: few cases, the longest chapter
        size["e2e"] += 1000
    return [p for p, _ in size.most_common()], known


def run_phase(phase: str, only: str, env: dict[str, str], folder: Path) -> list[dict[str, Any]]:
    report = folder / f"{phase}.json"
    command = [sys.executable, "-X", "utf8", "-m", "services.automation.worker", "--run-id", f"cases-{phase}-{os.getpid()}",
               "--scope", "catalogue", "--phase", phase, "--report", str(report)]
    if only:
        command += ["--only", only]
    try:
        out = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=PHASE_LIMIT_MINUTES * 60)
        if report.exists():
            rows = json.loads(report.read_text(encoding="utf-8"))
            return [r for r in rows if r["status"] != "needs_browser" and not str(r["tc_id"]).startswith("UC-") and r["tc_id"] != "TC-E2E-000"]
        why = (out.stdout + out.stderr)[-1500:]
    except subprocess.TimeoutExpired:
        why = f"not finished after {PHASE_LIMIT_MINUTES} minutes"
    return [{"tc_id": phase, "status": "failed", "error": f"the worker gave no report: {why}"}]


def empty(uri: str) -> None:
    import pymongo
    from services.automation.safety import AUTOMATION_DB
    client: Any = pymongo.MongoClient(uri, serverSelectionTimeoutMS=30_000)
    client.drop_database(AUTOMATION_DB)
    client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("servers", nargs="*", help="mongodb:// addresses of throw-away servers on this computer")
    parser.add_argument("--memory", type=int, default=0, help="this many workers without a database")
    parser.add_argument("--only", default="", help="case ids, or their beginnings, separated by commas")
    parser.add_argument("--report", default="", help="also write every result to this file")
    args = parser.parse_args()
    if bool(args.servers) == bool(args.memory):
        parser.error("name the servers, or --memory N")
    from services.automation.safety import worker_env
    envs = []
    for uri in args.servers:
        assert_local(uri)
        empty(uri)
        envs.append({**worker_env(use_mongo=True), "MONGO_URI": uri})
    envs += [worker_env(use_mongo=False) for _ in range(args.memory)]
    for env in envs:
        env.update({"LLM_GATEWAY_URL": "", "AUTOMATION_BROWSER": "off"})
    names, known = plan(args.only)
    todo: Queue[str] = Queue()
    for name in names:
        todo.put(name)

    def worker(env: dict[str, str], folder: Path) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        while True:
            try:
                rows += run_phase(todo.get_nowait(), args.only, env, folder)
            except Empty:
                return rows
    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(len(envs)) as pool:
        rows = [row for part in pool.map(lambda env: worker(env, Path(folder)), envs) for row in part]
    if args.report:
        Path(args.report).write_text(json.dumps(rows), encoding="utf-8")
    code, lines = verdict(rows, known)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
