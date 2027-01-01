"""Five worked example trades, calculated by the same functions the app uses.

    python -X utf8 scripts/example_trades.py           # write docs/operations/EXAMPLE_TRADES.md
    python -X utf8 scripts/example_trades.py --check   # exit 1 when the page no longer fits the code

Companies are invented. Purchase prices sit inside published price levels of December 2026 (``source``);
buyer prices, freight and all other costs are the app's own estimates or assumptions, never quotes.
"""
from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PAGE = ROOT / "docs" / "operations" / "EXAMPLE_TRADES.md"

from shared import catalogue  # noqa: E402
from shared.orchestration import container_choice, landed_cost, trade_costs  # noqa: E402

USD_INR = 92.4
FLOOR_PCT = 8.0
ESCROW_FEE_PCT = 1.0
STAGES = (("the order is placed with the supplier", 0.30), ("the inspection is passed", 0.40), ("the goods are exported", 0.20),
          ("the buyer accepts the goods", 0.10))
_BUFFERS = {"contingency", "fx_buffer"}
_SETTINGS = ("LANDED_", "TRADE_COST_", "CONTAINER_", "INSURANCE_", "REEFER_", "FX_BUFFER", "VAS_", "DEALMAKER_PO_MARGIN", "QC_")


@dataclass(frozen=True)
class Supplier:
    name: str
    town: str
    quantity_mt: float
    price: float
    """USD per MT; an INR price is entered as INR / USD_INR."""
    inr: float | None = None


@dataclass(frozen=True)
class Trade:
    key: str
    title: str
    lesson: str
    product: catalogue.ProductLine
    market: str
    port: str
    suppliers: tuple[Supplier, ...]
    buyer_first: float
    buyer_final: float
    source: str
    basis: str = "FOB"
    loaded_mt: float | None = None

    @property
    def quantity_mt(self) -> float:
        return sum(s.quantity_mt for s in self.suppliers)


def _product(hs: str, name: str, **kw: Any) -> catalogue.ProductLine:
    return catalogue.ProductLine(product_id=hs, hs_code=hs, name=name, **kw)


TRADES = (
    Trade("rice", "Basmati rice to the Emirates", "The plain case: one supplier, heavy goods, a short sea trip.",
          _product("100630", "1121 basmati rice, steam"), "AE", "Jebel Ali",
          (Supplier("Example Rice Mills", "Karnal, Haryana 132001", 50, 1200),), 1340, 1420,
          "1,170 to 1,260 USD/MT FOB Mundra for 1121 steam, November and December 2026"),
    Trade("turmeric", "Turmeric to Germany, bought at the supplier's gate",
          "The supplier quotes in rupees and ex works, so the truck to the port and the port handling are our cost.",
          _product("091030", "Turmeric fingers, double polished", container_mt=18, m3_per_mt=1.8), "DE", "Hamburg",
          (Supplier("Example Spices", "Erode, Tamil Nadu 638001", 18, round(196000 / USD_INR, 2), 196000),), 2750, 2720,
          "about 2,290 to 2,410 USD/MT FOB for polished fingers, late December 2026; ex works is a little lower", basis="EXW"),
    Trade("shrimp", "Frozen shrimp to Japan", "Refrigerated boxes cost more, and the buyer's first price is refused.",
          _product("030617", "Frozen vannamei shrimp", container_type="reefer"), "JP", "Yokohama",
          (Supplier("Example Seafoods", "Kakinada, Andhra Pradesh 533001", 24, 7050),), 7500, 8100,
          "7.03 USD/kg average for India's vannamei exports in 2025-26"),
    Trade("groundnut", "Groundnuts to Vietnam from two suppliers",
          "One buyer wants more than one supplier can give. Each supplier has its own price, containers, inspection and payments.",
          _product("120242", "Groundnut kernels, bold 40/50"), "VN", "Cat Lai",
          (Supplier("Example Agro One", "Rajkot, Gujarat 360001", 60, 1270),
           Supplier("Example Agro Two", "Jamnagar, Gujarat 361001", 40, 1295)), 1480, 1520,
          "1,245 to 1,300 USD/MT FOB for bold grades, 23 November 2026"),
    Trade("psyllium", "Psyllium husk to the United States, a little less loaded than ordered",
          "Light goods fill the box before they reach its weight, so each tonne carries more freight. "
          "The inspector counts 400 kg too little, and the buyer gets that money back.",
          _product("121190", "Psyllium husk 98 %", container_mt=12, m3_per_mt=3.4), "US", "New York",
          (Supplier("Example Husk Mill", "Siddhpur, Gujarat 384151", 22, 7600),), 8700, 8800,
          "7,400 to 7,900 USD/MT FOB Mundra for 98 % husk, 31 December 2026; 22 MT in a 40' high cube", loaded_mt=21.6),
)


@dataclass
class Result:
    trade: Trade
    supplier_price: float
    sheet: trade_costs.CostSheet
    costs: dict[str, float]
    lowest: float
    first_margin: float
    sale: float
    purchase: float
    margin_pct: float
    profit: float
    buffers: float
    boxes: list[tuple[str, dict[str, int], float]] = field(default_factory=list)
    money_back: float = 0.0
    supplier_less: float = 0.0


@contextmanager
def _defaults(trade: Trade) -> Iterator[None]:
    """The built-in settings and this product only, whatever the computer's own settings say."""
    clean = {k: v for k, v in os.environ.items() if not k.upper().startswith(_SETTINGS)}
    with patch.dict(os.environ, clean, clear=True), \
            patch.object(catalogue, "_state", catalogue.Catalogue(products=[trade.product])):
        yield


def _boxes(trade: Trade) -> list[tuple[str, dict[str, int], float]]:
    kind = trade.product.container_type or "dry"
    sizes = container_choice.EQUIPMENT[kind]
    base = landed_cost.freight_per_mt(trade.market) * (1.6 if kind == "reefer" else 1.0) * sizes[0]["payload_t"]
    options = [{"code": o["code"], "usd": base * (1.4 if o["size"] == 40 else 1.0),
                "tonnes": container_choice.tonnes_per_box(o, trade.product.m3_per_mt)} for o in sizes]
    out = []
    for s in trade.suppliers:
        plan = container_choice.plan_mix(s.quantity_mt, options)
        out.append((s.name, plan["boxes"], plan["fill_pct"]))
    return out


def work_out(trade: Trade) -> Result:
    with _defaults(trade):
        qty = trade.quantity_mt
        purchase = sum(s.price * s.quantity_mt for s in trade.suppliers)
        price = purchase / qty
        sheet = trade_costs.build(
            quantity_mt=qty, market=trade.market, freight_usd_per_mt=None, freight_is_quote=False,
            qc_usd_per_mt=landed_cost.inspection_usd_per_shipment() * len(trade.suppliers) / qty,
            qc_is_quote=False, supplier_address=trade.suppliers[0].town, supplier_price_basis=trade.basis,
            escrow_fee_pct=ESCROW_FEE_PCT, usd_inr_rate=USD_INR, hs_code=trade.product.hs_code,
            packing={"standard_ok": True}, supplier_currency="INR", sale_incoterm="CIF")
        costs = trade_costs.cost_usd(sheet, trade.buyer_final, qty)
        sale = round(trade.buyer_final * qty, 2)
        profit = round(sale - purchase - sum(costs.values()), 2)
        r = Result(trade, price, sheet, costs, trade_costs.min_buyer_price(sheet, price, FLOOR_PCT),
                   trade_costs.net_margin_pct(sheet, trade.buyer_first, price), sale, round(purchase, 2),
                   trade_costs.net_margin_pct(sheet, trade.buyer_final, price), profit,
                   round(sum(v for k, v in costs.items() if k in _BUFFERS), 2), _boxes(trade))
        if trade.loaded_mt:
            missing = qty - trade.loaded_mt
            r.money_back = round(missing * trade.buyer_final, 2)
            r.supplier_less = round(missing * price, 2)
        return r


def _usd(x: float) -> str:
    return f"{x:,.0f}"


def _page_of(r: Result, n: int) -> list[str]:
    t = r.trade
    out = [f"## {n}. {t.title}", "", t.lesson, "",
           f"- **Goods:** {t.quantity_mt:g} MT {t.product.name} (HS {t.product.hs_code}), sold CIF {t.port}"]
    for s in t.suppliers:
        rupees = f" (INR {s.inr:,.0f})" if s.inr else ""
        out.append(f"- **Supplier:** {s.name}, {s.town}: {s.quantity_mt:g} MT at USD {s.price:,.2f}{rupees} per MT {t.basis}")
    out.append(f"- **Price level found:** {t.source}")
    for name, boxes, fill in r.boxes:
        who = f" ({name})" if len(r.boxes) > 1 else ""
        out.append(f"- **Containers{who}:** " + ", ".join(f"{k} × {c}" for c, k in boxes.items()) + f", {fill:g} % full")
    out += ["", "| What | USD per MT | USD in all |", "|---|---:|---:|",
            f"| Buyer pays | {t.buyer_final:,.2f} | {_usd(r.sale)} |",
            f"| Supplier gets | {r.supplier_price:,.2f} | {_usd(r.purchase)} |"]
    labels = {line.key: line.label for line in r.sheet.lines}
    for key, usd in r.costs.items():
        out.append(f"| {labels[key]} | {usd / t.quantity_mt:,.2f} | {_usd(usd)} |")
    out += [f"| **Left for PortLess** | **{r.profit / t.quantity_mt:,.2f}** | **{_usd(r.profit)}** ({r.margin_pct:.1f} %) |", ""]
    verdict = "too low, so PortLess asks for more" if r.first_margin < FLOOR_PCT else "enough"
    lowest = f"The lowest price that still leaves {FLOOR_PCT:g} % is USD {r.lowest:,.2f} per MT."
    out.append(f"{lowest} The buyer first offered USD {t.buyer_first:,.0f}, which leaves {r.first_margin:.1f} %: {verdict}."
               f" Agreed: USD {t.buyer_final:,.0f}.")
    out += ["", f"USD {_usd(r.buffers)} of the costs are only kept aside for surprises. If nothing goes wrong, "
                f"the profit is USD {_usd(r.profit + r.buffers)}.", ""]
    paid = [(name, round(r.sale * pct, 2)) for name, pct in STAGES]
    out += ["Money leaves the escrow in four steps: " + ", ".join(f"USD {_usd(a)} when {n}" for n, a in paid) + ".", ""]
    if t.loaded_mt:
        out += [f"Only {t.loaded_mt:g} MT are loaded. After a person approves it, the buyer gets USD {_usd(r.money_back)} back and the "
                f"supplier is paid USD {_usd(r.supplier_less)} less. PortLess earns USD {_usd(r.money_back - r.supplier_less)} "
                "less before costs, and the order goes on.", ""]
    return out


def page() -> str:
    results = [work_out(t) for t in TRADES]
    out = ["# Five example trades", "",
           "Use these to learn how a trade earns money, to train someone new, and to check the first real trade against.", "",
           "**What is real and what is not.** The purchase prices lie inside price levels published in December 2026 or the source "
           "named. The companies are invented. The buyer's prices are assumptions. Freight and all other costs are the app's own "
           "estimates with its built-in settings: get a real quote before you promise a price. Import duty is paid by the buyer "
           "and is not in these tables.", "",
           f"Exchange rate used: {USD_INR:g} rupees per US dollar. This page is written by `scripts/example_trades.py`; do not change "
           "it by hand.", "",
           "| Trade | Buyer pays (USD) | Left for PortLess (USD) | Margin |", "|---|---:|---:|---:|"]
    out += [f"| {r.trade.title} | {_usd(r.sale)} | {_usd(r.profit)} | {r.margin_pct:.1f} % |" for r in results] + [""]
    for n, r in enumerate(results, 1):
        out += _page_of(r, n)
    return "\n".join(out).rstrip() + "\n"


def main(argv: list[str]) -> int:
    text = page()
    if "--check" in argv:
        same = PAGE.exists() and PAGE.read_text(encoding="utf-8").replace("\r\n", "\n") == text
        print("example trades: " + ("up to date" if same else "changed, run scripts/example_trades.py"))
        return 0 if same else 1
    PAGE.write_text(text, encoding="utf-8", newline="\n")
    print(f"written: {PAGE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
