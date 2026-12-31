"""Uptime check, response-time budgets and coverage gate scripts (scripts/uptime_check.py,
scripts/perf_budget.py, scripts/coverage_gate.py) and their workflows."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def test_uptime_healthy_and_stale_and_down():
    up = _load("uptime_check")

    def healthy(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        assert request.headers["authorization"] == "Bearer T"
        return httpx.Response(200, json={"ok": True, "watchers": [{"name": "deal_watcher", "stale": False}], "stale": []})

    assert await up.check("https://b", "T", transport=httpx.MockTransport(healthy)) == []

    def stale(request):
        if request.url.path == "/health":
            return httpx.Response(200)
        return httpx.Response(200, json={"watchers": [{"name": "escrow_watcher", "stale": True}], "stale": ["escrow_watcher"]})

    assert await up.check("https://b", "T", transport=httpx.MockTransport(stale)) == ["stale watcher(s): escrow_watcher"]

    def down(request):
        raise httpx.ConnectError("refused")

    out = await up.check("https://b", "T", transport=httpx.MockTransport(down))
    assert out[0].startswith("/health unreachable")


async def test_uptime_alert_only_with_telegram():
    up = _load("uptime_check")
    sent = []

    def tg(request):
        sent.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    assert await up.alert("x", None, None) is False
    assert await up.alert("x", "BOT", "42", transport=httpx.MockTransport(tg)) is True
    assert sent == ["/botBOT/sendMessage"]


async def test_perf_budget_over_and_within():
    perf = _load("perf_budget")

    def ok(request):
        return httpx.Response(200, json={})

    out = await perf.measure("https://b", "T", runs=2, transport=httpx.MockTransport(ok))
    assert out["over"] == [] and out["failed"] == [] and len(out["rows"]) == len(perf.BUDGETS_MS)
    out = await perf.measure("https://b", "T", runs=1, scale=0.0, transport=httpx.MockTransport(ok))
    assert len(out["over"]) == len(perf.BUDGETS_MS)  # a zero budget: everything is over

    def broken(request):
        return httpx.Response(500)

    out = await perf.measure("https://b", "T", runs=1, transport=httpx.MockTransport(broken))
    assert out["failed"] and all("HTTP 500" in f for f in out["failed"])


def test_coverage_gate():
    gate = _load("coverage_gate")

    def f(cov, tot):
        return {"summary": {"covered_lines": cov, "num_statements": tot, "covered_branches": 0, "num_branches": 0}}

    report = {"files": {p: f(100, 100) for p in [*gate.MONEY_MIN, *gate.FULL]} | {"services/automation/x.py": f(0, 1000)}}
    assert gate.gate(report) == []  # automation excluded from the overall figure
    report["files"]["services/escrow_guard/service.py"] = f(50, 100)
    misses = gate.gate(report)
    assert any("escrow_guard/service.py: 50.0%" in m for m in misses)
    report["files"]["services/automation/safety.py"] = f(99, 100)  # the guard is held at 100 % too
    assert any("automation/safety.py: 99.0%" in m for m in gate.gate(report))


async def test_a_watcher_that_runs_but_cannot_work_is_not_an_outage(capsys):
    up = _load("uptime_check")
    rows = [{"name": "inbound_mail", "stale": True, "problem": "sign-in refused"}, {"name": "deal_watcher", "stale": True, "problem": None}]
    answer = httpx.MockTransport(lambda r: httpx.Response(200, json={"watchers": rows, "stale": ["inbound_mail", "deal_watcher"]}))
    assert await up.check("https://b", "T", transport=answer) == ["stale watcher(s): deal_watcher"]
    said = capsys.readouterr().out
    assert "inbound_mail" in said and "refused" not in said  # the log is public


async def test_uptime_looks_again_before_it_calls_an_outage(monkeypatch):
    up = _load("uptime_check")
    monkeypatch.setattr(up.asyncio, "sleep", _none)
    told = []

    async def alert(text, *_a):
        told.append(text)
    monkeypatch.setattr(up, "alert", alert)
    answers = iter([["/health unreachable: x"], []])

    async def check(*_a, **_k):
        return next(answers)
    monkeypatch.setattr(up, "check", check)
    assert await up.main(["--base", "https://b", "--token", "T"]) == 0 and not told
    answers = iter([["/health answered 500"]] * 3)
    assert await up.main(["--base", "https://b", "--token", "T"]) == 1
    assert "DOWN" in told[0]


async def _none(*_a, **_k):
    return None


def test_a_check_without_its_keys_is_red(monkeypatch, capsys):
    keys = _load("need_keys")
    monkeypatch.setenv("KEY_A", "secret-value")
    monkeypatch.delenv("KEY_B", raising=False)
    assert keys.main(["KEY_A"]) == 0
    assert keys.main(["KEY_A", "--nice", "KEY_B"]) == 0 and "::warning::not set: KEY_B" in capsys.readouterr().out
    assert keys.main(["KEY_A", "KEY_B"]) == 1
    said = capsys.readouterr().out
    assert "::error::" in said and "KEY_B" in said and "secret-value" not in said


def test_the_checks_sign_in_with_the_jobs_own_identity(monkeypatch):
    tok = _load("github_token")
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL", raising=False)
    assert tok.token_for_checks("mine") == "mine" and tok.token_for_checks(None) is None
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://gh.invalid/t?x=1")
    monkeypatch.setattr(tok, "github_token", lambda: "job")
    assert tok.token_for_checks("") == "job"


def _workflow(name):
    text = (ROOT / f".github/workflows/{name}.yml").read_text(encoding="utf-8")
    return text, yaml.safe_load(text)


def test_no_check_is_green_without_checking():
    from shared.auth import scheduler_token
    for name in scheduler_token.CHECK_WORKFLOWS:
        text, flow = _workflow(name)
        assert flow["permissions"]["id-token"] == "write", name
        assert "secrets.PORTLESS" not in text and "scripts/need_keys.py" in text
        for job in flow["jobs"].values():
            assert not any("if" in step for step in job["steps"]), name  # nothing is skipped quietly
    assert "need_keys.py MONGO_URI" in _workflow("nightly-automation")[0]
    assert "--wait-commit" in _workflow("post-deploy-smoke")[0]


def test_the_timers_fit_the_free_minutes():
    """2,000 minutes a month in a private repository; a run counts as at least one."""
    def runs(name):
        minute, hour, *_rest = _workflow(name)[1][True]["schedule"][0]["cron"].split()
        assert minute.isdigit()
        return 24 // int(hour[2:]) if hour.startswith("*/") else len(hour.split(","))
    minutes = runs("uptime") * 1 + runs("watchers") * 2 + runs("scheduled-scans") * 15
    assert minutes * 30 <= 2000


def test_workflows_wired():
    nightly = yaml.safe_load((ROOT / ".github/workflows/nightly-automation.yml").read_text(encoding="utf-8"))
    assert "performance" in nightly["jobs"]
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "scripts/coverage_gate.py" in ci
