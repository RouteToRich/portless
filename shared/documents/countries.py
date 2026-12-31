"""Country names as documents print them."""
from __future__ import annotations

_COUNTRY = {
    "AE": "United Arab Emirates", "SA": "Saudi Arabia", "QA": "Qatar", "OM": "Oman", "KW": "Kuwait", "BH": "Bahrain",
    "US": "United States", "GB": "United Kingdom", "DE": "Germany", "NL": "Netherlands", "FR": "France", "IT": "Italy",
    "ES": "Spain", "BE": "Belgium", "SG": "Singapore", "MY": "Malaysia", "ID": "Indonesia", "VN": "Vietnam",
    "BD": "Bangladesh", "LK": "Sri Lanka", "NP": "Nepal", "KE": "Kenya", "NG": "Nigeria", "ZA": "South Africa",
    "EG": "Egypt", "IR": "Iran", "IQ": "Iraq", "TR": "Turkey", "CN": "China", "JP": "Japan", "KR": "South Korea",
    "AU": "Australia", "CA": "Canada", "BJ": "Benin", "SN": "Senegal", "CI": "Côte d'Ivoire", "GH": "Ghana",
    "TZ": "Tanzania", "MZ": "Mozambique", "PH": "Philippines", "TH": "Thailand", "IN": "India",
}


def country_name(code: str | None) -> str:
    c = (code or "").strip()
    return _COUNTRY.get(c.upper(), c)
