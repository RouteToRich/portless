"""Human product name for an HS code — what a counterparty reads in an e-mail.

The catalogue's ``name`` is the operator's word for the product line and wins.
Otherwise a curated display map (deliberately NOT ``trade_intel._HS_TO_KEYWORD``:
those are search keywords like "glycerol alcohol" or "ground pepper spices",
which read badly in a letter). ``None`` when nothing is known — callers then
fall back to ``"the HS <code> product"`` instead of inventing a name.
"""
from __future__ import annotations

# 8-digit (Indian ITC-HS tariff line) entries are looked up first, then 6-digit, then the 4-digit heading.
_DISPLAY: dict[str, str] = {
    "10063010": "parboiled rice",
    "10063020": "basmati rice",
    "10063090": "non-basmati rice",
    "100610": "paddy rice",
    "100620": "brown rice",
    "100640": "broken rice",
    "090411": "black pepper",
    "090412": "ground black pepper",
    "090421": "dried chillies",
    "090422": "chilli powder",
    "0904": "pepper",
    "0902": "tea",
    "0901": "coffee",
    "0908": "nutmeg, mace and cardamom",
    "0909": "cumin seeds",
    "090831": "cardamom",
    "090921": "coriander seeds",
    "090922": "ground coriander",
    "090931": "cumin seeds",
    "090932": "ground cumin",
    "090961": "fennel seeds",
    # 0910 mixes ginger, saffron, turmeric and other spices: curated per subheading
    "091011": "dried ginger",
    "091012": "ground ginger",
    "091020": "saffron",
    "091030": "turmeric",
    "091091": "spice mixtures",
    "0910": "spices",
    "071220": "dried onions",
    "071290": "dried vegetables",
    "070310": "onions",
    "070320": "garlic",
    "070390": "leeks",
    "080111": "desiccated coconut",
    "080112": "coconuts",
    "080119": "coconuts",
    "080121": "brazil nuts",
    "080122": "brazil nuts",
    "090811": "nutmeg",
    "090812": "ground nutmeg",
    "090821": "mace",
    "090822": "ground mace",
    "090832": "ground cardamom",
    "090962": "ground fennel",
    "120740": "sesame seeds",
    "120760": "safflower seeds",
    "030611": "frozen rock lobster",
    "030612": "frozen lobster",
    "030614": "frozen crab",
    "080131": "cashew nuts in shell",
    "080132": "cashew kernels",
    "030617": "frozen shrimp",
    "1001": "wheat",
    "1005": "maize",
    "1006": "rice",
    "100630": "milled rice",
    "1207": "sesame seeds",
    "0801": "cashew nuts",
    "0703": "onions",
    "1701": "sugar",
    "1513": "coconut oil",
    "1515": "vegetable oil",
    "1520": "crude glycerine",
    "290511": "methanol",
    "290543": "mannitol",
    "290544": "sorbitol",
    "290545": "refined glycerine",
    "0306": "shrimp",
    "5201": "raw cotton",
    "5205": "cotton yarn",
    "6109": "cotton T-shirts",
    "3004": "pharmaceutical formulations",
}


# Headings that hold several products: their name never stands for a 6-digit code below them.
MIXED_HEADINGS = frozenset({"0306", "0703", "0801", "0908", "0909", "0910", "1207", "2905"})


def curated(hs: str) -> str | None:
    """The curated name of a code: its own line, else its heading's when the heading is one product."""
    own = _DISPLAY.get(hs[:8]) or _DISPLAY.get(hs[:6])
    if own or (len(hs) >= 6 and hs[:4] in MIXED_HEADINGS):
        return own
    return _DISPLAY.get(hs[:4])


def product_label(hs_code: str | None) -> str | None:
    hs = str(hs_code or "").strip()
    if not hs:
        return None
    try:
        from shared.catalogue import product_name_for
        name = product_name_for(hs)
        if name and name.strip() and not name.strip().isdigit():
            return name.strip()
    except Exception:  # noqa: BLE001 — catalogue not loaded / unavailable
        pass
    return curated(hs)


def product_phrase(hs_code: str | None) -> str:
    """``"crude glycerine"`` or, when unknown, ``"the HS 1520 product"``."""
    return product_label(hs_code) or f"the HS {hs_code} product"


def product_title(hs_code: str | None) -> str:
    """Subject-line form: ``"Crude glycerine"`` / ``"HS 1520"`` (never ``"Hs 1520"``)."""
    label = product_label(hs_code)
    if not label:
        return f"HS {hs_code}"
    return label[:1].upper() + label[1:]
