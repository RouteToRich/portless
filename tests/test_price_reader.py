"""Prices in a counterparty's own words, per metric ton (shared/price_reader.py)."""
from __future__ import annotations

import pytest

from shared import price_reader as pr


@pytest.mark.parametrize("text, said", [
    ("USD 1.22 per kg", "USD 1220 per MT"), ("Rs. 8,640 per quintal", "Rs. 86400 per MT"),
    ("1.225,00 USD/MT", "1225.00 USD/MT"), ("USD 1 225 per MT", "USD 1225 per MT"), ("USD 1.225 per MT", "USD 1225 per MT"),
    ("18,000 USD for 20 MT", "900 USD per MT"), ("USD 1,200 per MT for 20 MT", "USD 1,200 per MT for 20 MT"),
    ("USD 0.50 per lb", "USD 1102.31 per MT")])
def test_written_out_per_metric_ton(text, said):
    assert said in pr.per_mt(text)


def test_a_total_needs_the_quantity():
    assert "USD 1225 per MT" in pr.per_mt("USD 24,500 total", quantity_mt=20)
    assert pr.LEFT_OUT in pr.per_mt("USD 24,500 total") and "24,500" in pr.per_mt("USD 24,500 total", keep_unknown=True)
    assert "USD 1225 per MT" in pr.per_mt("Total value: USD 24,500 for the order of 20 MT")


def test_another_currency_is_never_read_as_dollars():
    assert "4,500" not in pr.per_mt("AED 4,500 per tonne")
    assert pr.names_foreign_currency("we can do EUR 1,100") and not pr.names_foreign_currency("USD 1,100 or INR 90,000")
    assert pr.foreign_amounts("AED 4,500 per MT") == [("AED", 4500.0)]
    assert pr.per_mt(None) == "" and pr.foreign_amounts("") == []


async def test_the_reply_reader_uses_it():
    from services.email_processor.service import _extract_price
    assert await _extract_price("Our price is USD 1.22 per kg") == 1220.0
    assert await _extract_price("We offer USD 24,400 total", quantity_mt=20) == 1220.0
    assert await _extract_price("AED 4,500 per tonne is our best") is None


@pytest.mark.parametrize("text, ours", [
    ("We accept USD 1.25 per kg", True), ("We accept USD 1.20 per kg", False),
    ("We accept GBP 5 per MT", False), ("We accept", True)])
def test_an_acceptance_names_our_price_or_none(text, ours):
    from agents.negotiation_agent.guards import acceptance_price_consistent
    assert acceptance_price_consistent(text, 1250.0) is ours


@pytest.mark.parametrize("text, yes", [("Aceptamos su oferta", True), ("Nous acceptons votre offre", True),
                                       ("Nous n'acceptons pas", False), ("Aceptamos si baja el precio", False)])
def test_acceptance_in_other_languages(text, yes):
    from agents.negotiation_agent.guards import is_explicit_acceptance
    assert is_explicit_acceptance(text) is yes
