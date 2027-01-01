"""Container tracking per shipping line: free keys, what staff must do for the others (C25)."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shared import readiness
from shared.connectors import apify, apify_usage, tracking_lines as tl

KEYS = ("MAERSK_CONSUMER_KEY", "HAPAG_LLOYD_CLIENT_ID", "HAPAG_LLOYD_CLIENT_SECRET", "CMA_CGM_API_KEY")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    apify_usage.reset_for_tests()


@pytest.mark.parametrize("numbers,carrier,slug", [
    (["MSCU1234566"], None, "msc"), (["hlxu8123451"], "", "hapag-lloyd"), (["TCLU1234567"], "CMA CGM", "cma-cgm"),
    (["MSCU1234566"], "Hapag Lloyd", "hapag-lloyd"), (["TCLU1234567"], "forwarder", None), (["BKG-1", "ONEU1234566"], None, "one"),
    (["X"], "MAEU", "maersk")])
def test_line_of(numbers, carrier, slug):
    line = tl.line_of(numbers, carrier)
    assert (line.slug if line else None) == slug


def test_one_prefix_one_line():
    prefixes = [p for line in tl.LINES for p in line.prefixes]
    assert len(prefixes) == len(set(prefixes))


def test_keys_switch_a_line_on(monkeypatch):
    assert tl.key_lines() == "" and tl.overview()["automatic"] == ["MSC"]
    monkeypatch.setenv("HAPAG_LLOYD_CLIENT_ID", "id")
    monkeypatch.setenv("CMA_CGM_API_KEY", "your_cma_cgm_api_key_here")
    assert "Hapag-Lloyd" in tl.overview()["needs_key"]  # one of its two keys is missing
    monkeypatch.setenv("HAPAG_LLOYD_CLIENT_SECRET", "s")
    assert tl.key_lines() == "hapag-lloyd: id:s" and tl.overview()["needs_key"] == ["Maersk", "CMA CGM"]
    hapag, cma, one = (tl.line_of([n]) for n in ("HLXU1", "CMAU1", "ONEU1"))
    assert tl.what_to_do(hapag) == "" and "api-portal.cma-cgm.com" in tl.what_to_do(cma)
    assert "by hand" in tl.what_to_do(one) and "not known" in tl.what_to_do(None)


def _connector(monkeypatch, rows, output=None):
    monkeypatch.setenv("APIFY_TOKEN", "t")
    c = apify.ApifyCarrierTrackingConnector()
    monkeypatch.setattr(type(c), "configured", property(lambda self: True))
    monkeypatch.setattr(c, "run", AsyncMock(return_value=rows))
    monkeypatch.setattr(c, "run_output", AsyncMock(return_value=output or {}))
    return c


async def test_a_line_nobody_can_read_starts_no_run(monkeypatch):
    c = _connector(monkeypatch, [])
    out = await c.quote({"container_number": "CMAU5382066"})
    assert out["not_tracked"][0]["problem"] == "needs_key" and "CMA_CGM_API_KEY" in out["not_tracked"][0]["detail"]
    assert (await c.quote({"container_number": "ONEU1234566"}))["not_tracked"][0]["problem"] == "by_hand"
    c.run.assert_not_called()


async def test_the_free_key_goes_to_our_actor(monkeypatch):
    monkeypatch.setenv("CMA_CGM_API_KEY", "k-1")
    c = _connector(monkeypatch, [{"trackingNumber": "CMAU5382066", "status": "ARRIVED"}])
    out = await c.quote({"container_number": "CMAU5382066"})
    assert out["shipments"][0]["milestone"] == "ARRIVED"
    assert c.run.call_args.args[0]["carrierApiKeys"] == "cma-cgm: k-1"


async def test_one_refusing_line_does_not_stop_the_others(monkeypatch):
    monkeypatch.setenv("CMA_CGM_API_KEY", "k-1")
    c = _connector(monkeypatch, [], {"ok": False, "sourceError": "blocked"})
    assert (await c.quote({"container_number": "MSCU1234566"}))["source_refused"]
    assert (await c.quote({"container_number": "MSCU1234566"}))["paused"]
    c.run.return_value = [{"trackingNumber": "CMAU5382066", "status": "DELIVERED"}]
    assert (await c.quote({"container_number": "CMAU5382066"}))["shipments"][0]["delivered"]


@pytest.mark.parametrize("problem,status,noted", [("needs_key", "not_tracked", True), ("lookupFailed", "no_event", False)])
async def test_staff_read_on_the_order_what_to_do(monkeypatch, problem, status, noted):
    from services.deals import repository as deals
    from services.shield_link import service
    order = SimpleNamespace(order_type="FREIGHT", status="BOOKED", container_number="CMAU5382066", ext_ref=None, tpo_id="F-1",
                            provider="forwarder", provider_payload={}, last_milestone=None)
    fields = AsyncMock()
    monkeypatch.setattr(service, "get_repository", lambda: SimpleNamespace(list_by_deal=AsyncMock(return_value=[order])))
    monkeypatch.setattr(deals, "get_repository", lambda: SimpleNamespace(set_fields=fields))
    monkeypatch.setattr("shared.connectors.registry.get_connector", lambda n: SimpleNamespace(quote=AsyncMock(
        return_value={"shipments": [], "not_tracked": [{"ref": "x", "problem": problem, "detail": "CMA CGM needs its free key"}]})))
    out = await service.poll_tracking("D-1")
    assert out["status"] == status and out["detail"] == "CMA CGM needs its free key"
    assert fields.called is noted
    if noted:
        assert "needs its free key" in fields.call_args.args[1]["freight_status_detail"]


def test_system_health_names_the_lines(monkeypatch):
    monkeypatch.setenv("APIFY_TOKEN", "t")
    row = next(c for c in readiness.evaluate()["checks"] if c["id"] == "carrier_tracking")
    assert "MSC" in row["detail"] and "Hapag-Lloyd" in row["detail"] and "by hand" in row["detail"]
