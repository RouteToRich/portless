"""The browser cases on every change: what counts as a failure, the workflow, and pages without a sign-in."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from services.automation import browser, catalogue, engine, steps, steps_pages  # noqa: F401 — steps registers every step
from tests.factories import run

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("browser_tests", ROOT / "scripts" / "browser_tests.py")
bt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bt)


def _rows(**counts):
    return [{"tc_id": f"TC-{s}-{i}", "status": s, "error": "why"} for s, n in counts.items() for i in range(n)]


@pytest.mark.parametrize("rows, code, said", [
    (_rows(passed=5, not_automated=2), 0, "5 passed"), (_rows(passed=5, failed=1), 1, "FAILED TC-failed-0[0]: why"),
    (_rows(passed=5, needs_browser=1), 1, "FAILED TC-needs_browser-0"), (_rows(passed=5, not_automated=3), 1, "at most 2 are allowed"),
    ([], 1, "nothing was tested")], ids=["good", "failed", "no-browser", "more-gaps", "nothing"])
def test_verdict(rows, code, said):
    got, lines = bt.verdict(rows, most=2)
    assert got == code and said in "\n".join(lines)


def test_a_worker_that_dies_is_a_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(bt.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="", stderr="crashed"))
    assert bt.run_phase("ui-daily", "", {}, tmp_path)[0]["error"].endswith("crashed")

    def late(*a, **k):
        raise bt.subprocess.TimeoutExpired("worker", 1)
    monkeypatch.setattr(bt.subprocess, "run", late)
    assert bt.run_phase("ui-daily", "", {}, tmp_path)[0]["status"] == "failed"


def test_every_new_page_has_a_case_with_all_its_steps():
    assert "ui-daily" in bt.phases("") and bt.phases("TC-UI-20") == ["ui-daily"]
    ours = [c for c in catalogue.load()[1] if c.phase == "ui-daily"]
    missing = [s.text for c in ours for row in c.iterations() for s in (x.filled(row) for x in c.steps) if engine.find_step(s.text) is None]
    assert len(ours) >= 12 and missing == []


def test_both_repositories_run_it():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    flow = (ROOT / ".github/workflows/browser.yml").read_text(encoding="utf-8")
    assert ci["jobs"]["browser"]["uses"] == "./.github/workflows/browser.yml"
    assert "scripts/browser_tests.py" in flow and "secrets." not in flow


def test_outside_pages_are_asked_without_a_sign_in():
    asked, given = [], []

    class Backend:
        async def request(self, method, path, content=None, headers=None):
            asked.append((method, path, headers))
            return httpx.Response(303, headers={"location": "/p/D/buyer/x?done=asked"}) if method == "POST" else httpx.Response(200, text="page")

    class Route:
        def __init__(self, method, path):
            self.request = SimpleNamespace(method=method, url=browser.BASE + path, post_data_buffer=b"a=1",
                                           headers={"content-type": "x", "authorization": "Bearer staff"})

        async def fulfill(self, **kw):
            given.append(kw)
    console = browser.Console(None, Backend())
    console.persona = "staff"
    run(console._route(Route("GET", "/p/D/buyer/x")))
    run(console._route(Route("POST", "/request")))
    assert [a[:2] for a in asked] == [("GET", "/p/D/buyer/x"), ("POST", "/request")] and all(a[2] == {"content-type": "x"} for a in asked)
    assert given[0]["body"] == b"page" and 'location.replace("/p/D/buyer/x?done=asked")' in given[1]["body"]
