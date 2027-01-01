"""The code stays healthy (TRACKER C34): a test for every repaired fault, tests that notice mistakes, typed money
parts, a report per release, and a test system that cannot touch the live one."""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from shared import test_system as sut

ROOT = Path(__file__).resolve().parent.parent
CASES = (ROOT / "docs/testing/TEST_CASES.md").read_text(encoding="utf-8")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── a test for every fault repaired ──────────────────────────────────────────

def test_every_repaired_fault_names_a_test_that_exists():
    rows = re.findall(r"^\| ((?:DEF|DEC)-\d+) \|[^|]*\|[^|]*\|([^|]*)\|([^|]*)\|$", CASES, re.M)
    assert len(rows) >= 43
    known = set(re.findall(r"@(TC-[A-Z0-9]+-\d+)", CASES))
    for fault, tests, state in rows:
        if state.strip().startswith("Closed"):
            continue
        files = re.findall(r"`([\w/]+\.py)`", tests)
        cases = re.findall(r"TC-[A-Z0-9]+-\d+", tests)
        assert files or cases or "TC-E2E" in tests, f"{fault} was repaired without a test"
        assert all((ROOT / f).exists() or (ROOT / "tests" / f).exists() for f in files), fault
        assert set(cases) <= known, f"{fault}: {set(cases) - known}"


# ── the tests notice mistakes ────────────────────────────────────────────────

def test_a_mistake_is_made_in_one_place_only():
    mc = _load("mutation_check")
    source = "def f(a, b):\n    logger.info('x', 5)\n    return a + b if a < b and True else 'x' + 'y'\n"
    found = mc.count(source)
    assert found.seen == 4 and set(found.lines) == {3}  # + < and True: no log line, no text
    import ast
    changed = {ast.unparse(mc.Mutator(n).visit(ast.parse(source))) for n in range(found.seen)}
    assert len(changed) == 4 and ast.unparse(ast.parse(source)) not in changed
    assert any("a - b" in c for c in changed) and any("a <= b" in c for c in changed)


def test_the_mistake_check_covers_modules_and_tests_that_exist():
    mc = _load("mutation_check")
    for module, tests in mc.MODULES.items():
        assert (ROOT / module).exists() and tests and all((ROOT / "tests" / t).exists() for t in tests), module


def test_an_unnoticed_mistake_is_printed_and_too_many_fail(monkeypatch, capsys):
    mc = _load("mutation_check")
    monkeypatch.setattr(mc, "_run", lambda module, n: True)  # the tests always pass: nothing is noticed
    assert mc.main(["--only", "shared/currency", "--per-module", "2", "--workers", "1"]) == 1
    out = capsys.readouterr().out
    assert out.count("NOT NOTICED shared/currency.py line ") == 2 and "0 of 2 mistakes caught" in out
    monkeypatch.setattr(mc, "_run", lambda module, n: n is None)
    assert mc.main(["--only", "shared/currency", "--per-module", "2", "--workers", "1"]) == 0
    monkeypatch.setattr(mc, "_run", lambda module, n: False)
    assert mc.main(["--only", "shared/currency"]) == 2


# ── types, workflows, report ─────────────────────────────────────────────────

def test_the_workflows_check_the_types_and_write_the_release_report():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "python -m mypy" in ci
    smoke = yaml.safe_load((ROOT / ".github/workflows/post-deploy-smoke.yml").read_text(encoding="utf-8"))["jobs"]["smoke"]["steps"]
    assert smoke[0]["with"]["fetch-depth"] == 0
    assert any("release_report.py" in s.get("run", "") and "GITHUB_STEP_SUMMARY" in s["run"] for s in smoke)
    weekly = yaml.safe_load((ROOT / ".github/workflows/test-the-tests.yml").read_text(encoding="utf-8"))
    assert weekly[True]["schedule"] and "mutation_check.py" in weekly["jobs"]["mutations"]["steps"][-1]["run"]


def test_the_typed_files_exist():
    import configparser
    ini = configparser.ConfigParser()
    ini.read(ROOT / "mypy.ini", encoding="utf-8")
    files = [f.strip() for f in ini["mypy"]["files"].replace("\n", "").split(",")]
    assert len(files) > 15 and all((ROOT / f).exists() for f in files)


def test_the_release_report_names_tasks_parts_and_tests():
    rr = _load("release_report")
    text = rr.report("Money back\n", "services/escrow_guard/service.py\ntests/test_x.py\n",
                     "-- [ ] **C90 · New**\n+- [x] **C90 · New**\n-- [x] **C1 · Old**\n+- [x] **C1 · Old**\n",
                     "+async def test_a():\n+def test_b():\n-def test_c():\n")
    assert "- Money back" in text and "**Tasks finished:** C90 · New\n" in text
    assert "Money 1, Tests 1" in text and "**Tests:** +1" in text
    assert "- nothing" in rr.report("", "", "", "")


def test_a_first_push_reports_the_last_commit(monkeypatch, capsys):
    rr = _load("release_report")
    asked = []
    monkeypatch.setattr(rr, "_git", lambda *a: asked.append(a) or "")
    assert rr.main(["0" * 40 + "..abc"]) == 0 and "HEAD~1..HEAD" in asked[0]
    asked.clear()
    rr.main(["a..b"])
    assert "a..b" in asked[0] and "What went live" in capsys.readouterr().out


# ── the test system ──────────────────────────────────────────────────────────

@pytest.fixture
def clean(monkeypatch):
    for k in list(os.environ):
        if k.endswith("_MONGO_DB_NAME"):
            monkeypatch.delenv(k)
    for k in (*sut.REAL_KEYS, "ENV_PROFILE", "INTEGRATION_MODE", "APIFY_TOKEN_AUTODISCOVER", "KNOWLEDGE_ENABLED"):
        monkeypatch.setenv(k, "x")   # restored after the test, whatever prepare() writes
        monkeypatch.delenv(k)
    monkeypatch.setenv("TEST_SYSTEM", "true")
    monkeypatch.setenv("MONGO_DB_NAME", "portless_test")
    return monkeypatch


def test_a_test_system_answers_from_stubs(clean):
    sut.prepare()
    assert os.environ["INTEGRATION_MODE"] == "sandbox" and os.environ["KNOWLEDGE_ENABLED"] == "false"
    assert os.environ["GMAIL_APP_PASSWORD"] == ""


@pytest.mark.parametrize("key,value,reason", [
    ("MONGO_DB_NAME", "portless", "a database of its own"), ("MONGO_DB_NAME", "", "a database of its own"),
    ("DEALS_MONGO_DB_NAME", "portless", "DEALS_MONGO_DB_NAME names the live database"),
    ("ENV_PROFILE", "production", "must not be production"), ("INTEGRATION_MODE", "live", "must be sandbox"),
    ("GMAIL_APP_PASSWORD", "abcd", "GMAIL_APP_PASSWORD is a real key"), ("TAZAPAY_API_KEY", "k", "TAZAPAY_API_KEY is a real key"),
])
def test_a_test_system_that_could_touch_the_live_one_does_not_start(clean, key, value, reason):
    clean.setenv(key, value)
    with pytest.raises(SystemExit, match=reason):
        sut.prepare()


def test_every_other_installation_is_left_alone(monkeypatch):
    monkeypatch.delenv("TEST_SYSTEM", raising=False)
    monkeypatch.setenv("MONGO_DB_NAME", "portless")
    before = dict(os.environ)
    sut.prepare()
    assert dict(os.environ) == before


def test_the_health_answer_says_that_it_is_a_test_system(monkeypatch):
    from fastapi.testclient import TestClient
    from app import app
    client = TestClient(app)
    assert "test_system" not in client.get("/health").json()
    monkeypatch.setenv("TEST_SYSTEM", "true")
    assert client.get("/health").json()["test_system"] == "true"


def test_the_real_app_refuses_to_start_on_the_live_database():
    done = subprocess.run([sys.executable, "-X", "utf8", "-c", "import app"], cwd=ROOT, capture_output=True, text=True, timeout=100,
                          env={**os.environ, "TEST_SYSTEM": "true", "MONGO_DB_NAME": "portless"})
    assert done.returncode != 0 and "The test system does not start" in done.stderr
