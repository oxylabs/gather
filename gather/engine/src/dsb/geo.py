"""TLD / country name -> ISO-2 location codes for the Web API (port of the app's wsa/constants.py + helpers.py)."""
from __future__ import annotations

from urllib.parse import urlparse

# App map with fixes: cat (Catalan) -> ES, cg -> CG; the app's US default for unknown TLDs is dropped.
TLD_TO_COUNTRY_ISO = {
    "ad": "AD", "ae": "AE", "al": "AL", "am": "AM", "as": "AS",
    "at": "AT", "az": "AZ", "ba": "BA", "be": "BE", "bf": "BF",
    "bg": "BG", "bi": "BI", "bj": "BJ", "bs": "BS", "by": "BY",
    "ca": "CA", "cd": "CD", "cf": "CF", "cg": "CG",
    "ch": "CH", "ci": "CI", "cl": "CL", "cm": "CM", "cn": "CN",
    "co.ao": "AO", "co.bw": "BW", "co.ck": "CK", "co.cr": "CR",
    "co.id": "ID", "co.il": "IL", "co.in": "IN", "co.jp": "JP",
    "co.ke": "KE", "co.kr": "KR", "co.ls": "LS", "co.ma": "MA",
    "co.mz": "MZ", "co.nz": "NZ", "co.th": "TH", "co.tz": "TZ",
    "co.ug": "UG", "co.uk": "GB", "co.uz": "UZ", "co.ve": "VE",
    "co.vi": "VI", "co.za": "ZA", "co.zm": "ZM", "co.zw": "ZW",
    "ao": "AO", "bw": "BW", "ck": "CK", "cr": "CR", "id": "ID",
    "il": "IL", "in": "IN", "jp": "JP", "ke": "KE", "kr": "KR",
    "ls": "LS", "ma": "MA", "mz": "MZ", "nz": "NZ", "th": "TH",
    "tz": "TZ", "ug": "UG", "uk": "GB", "uz": "UZ", "ve": "VE",
    "vi": "VI", "za": "ZA", "zm": "ZM", "zw": "ZW",
    "gov": "US", "us": "US", "gov.it": "IT", "com": "US",
    "com.af": "AF", "com.ag": "AG", "com.ai": "AI", "com.ar": "AR",
    "com.au": "AU", "com.bd": "BD", "com.bh": "BH", "com.bn": "BN",
    "com.bo": "BO", "com.br": "BR", "com.bz": "BZ", "com.co": "CO",
    "com.cu": "CU", "com.cy": "CY", "com.do": "DO", "com.ec": "EC",
    "com.eg": "EG", "com.et": "ET", "com.fj": "FJ", "com.gh": "GH",
    "com.gi": "GI", "com.gt": "GT", "com.hk": "HK", "com.jm": "JM",
    "com.kh": "KH", "com.kw": "KW", "com.lb": "LB", "com.ly": "LY",
    "com.mm": "MM", "com.mt": "MT", "com.mx": "MX", "com.my": "MY",
    "com.na": "NA", "com.nf": "NF", "com.ng": "NG", "com.ni": "NI",
    "com.np": "NP", "com.om": "OM", "com.pa": "PA", "com.pe": "PE",
    "com.ph": "PH", "com.pk": "PK", "com.pr": "PR", "com.py": "PY",
    "com.qa": "QA", "com.sa": "SA", "com.sb": "SB", "com.sg": "SG",
    "com.sl": "SL", "com.sv": "SV", "com.tj": "TJ", "com.tr": "TR",
    "com.tw": "TW", "com.ua": "UA", "com.uy": "UY", "com.vc": "VC",
    "com.vn": "VN",
    "af": "AF", "ag": "AG", "ai": "AI", "ar": "AR", "au": "AU",
    "bd": "BD", "bh": "BH", "bn": "BN", "bo": "BO", "br": "BR",
    "bz": "BZ", "co": "CO", "cu": "CU", "cy": "CY", "do": "DO",
    "ec": "EC", "eg": "EG", "et": "ET", "fj": "FJ", "gh": "GH",
    "gi": "GI", "gt": "GT", "hk": "HK", "jm": "JM", "kh": "KH",
    "kw": "KW", "lb": "LB", "ly": "LY", "mm": "MM", "mt": "MT",
    "mx": "MX", "my": "MY", "na": "NA", "nf": "NF", "ng": "NG",
    "ni": "NI", "np": "NP", "om": "OM", "pa": "PA", "pe": "PE",
    "ph": "PH", "pk": "PK", "pr": "PR", "py": "PY", "qa": "QA",
    "sa": "SA", "sb": "SB", "sg": "SG", "sl": "SL", "sv": "SV",
    "tj": "TJ", "tr": "TR", "tw": "TW", "ua": "UA", "uy": "UY",
    "vc": "VC", "vn": "VN",
    "cv": "CV", "cz": "CZ", "de": "DE", "dj": "DJ", "dk": "DK",
    "dm": "DM", "dz": "DZ", "ee": "EE", "es": "ES", "fi": "FI",
    "fm": "FM", "fr": "FR", "ga": "GA", "ge": "GE", "gg": "GG",
    "gl": "GL", "gm": "GM", "gp": "GP", "gr": "GR", "gy": "GY",
    "hn": "HN", "hr": "HR", "ht": "HT", "hu": "HU", "ie": "IE",
    "im": "IM", "iq": "IQ", "is": "IS", "it": "IT", "je": "JE",
    "jo": "JO", "kg": "KG", "ki": "KI", "kz": "KZ", "la": "LA",
    "li": "LI", "lk": "LK", "lt": "LT", "lu": "LU", "lv": "LV",
    "md": "MD", "me": "ME", "mg": "MG", "mk": "MK", "ml": "ML",
    "mn": "MN", "ms": "MS", "mu": "MU", "mv": "MV", "mw": "MW",
    "ne": "NE", "nl": "NL", "no": "NO", "nr": "NR", "nu": "NU",
    "pl": "PL", "pn": "PN", "ps": "PS", "pt": "PT", "ro": "RO",
    "rs": "RS", "ru": "RU", "rw": "RW", "sc": "SC", "se": "SE",
    "sh": "SH", "si": "SI", "sk": "SK", "sm": "SM", "sn": "SN",
    "so": "SO", "st": "ST", "td": "TD", "tg": "TG", "tk": "TK",
    "tl": "TL", "tm": "TM", "tn": "TN", "to": "TO", "tt": "TT",
    "vg": "VG", "vu": "VU", "ws": "WS",
}

# ccTLDs mostly used as generic "brand" domains (x.ai, x.co, x.me ...): sending their country as geo is wrong.
BRAND_TLDS = frozenset({
    "ai", "co", "me", "io", "tv", "fm", "ly", "to", "ws", "gg", "sh", "tk",
    "nu", "la", "cc", "so", "st", "vc", "ms", "im", "gl", "ag", "bz", "ac", "sc",
})

# Country names offered by the app UI (wsa/constants.py GEO_LOCATIONS) -> ISO-2.
COUNTRY_NAME_TO_ISO = {
    "afghanistan": "AF", "albania": "AL", "algeria": "DZ", "andorra": "AD", "angola": "AO",
    "argentina": "AR", "armenia": "AM", "australia": "AU", "austria": "AT", "azerbaijan": "AZ",
    "bahamas": "BS", "bahrain": "BH", "bangladesh": "BD", "barbados": "BB", "belarus": "BY",
    "belgium": "BE", "belize": "BZ", "benin": "BJ", "bhutan": "BT",
    "bolivia plurinational state of": "BO", "bolivia": "BO", "bosnia and herzegovina": "BA",
    "botswana": "BW", "brazil": "BR", "brunei darussalam": "BN", "brunei": "BN", "bulgaria": "BG",
    "burkina faso": "BF", "burundi": "BI", "cabo verde": "CV", "cape verde": "CV", "cambodia": "KH",
    "cameroon": "CM", "canada": "CA", "chad": "TD", "chile": "CL", "china": "CN", "colombia": "CO",
    "costa rica": "CR", "croatia": "HR", "cuba": "CU", "cyprus": "CY", "czechia": "CZ",
    "czech republic": "CZ", "denmark": "DK", "djibouti": "DJ", "dominica": "DM",
    "dominican republic": "DO", "ecuador": "EC", "egypt": "EG", "el salvador": "SV",
    "estonia": "EE", "ethiopia": "ET", "fiji": "FJ", "finland": "FI", "france": "FR",
    "gabon": "GA", "gambia": "GM", "georgia": "GE", "germany": "DE", "ghana": "GH",
    "gibraltar": "GI", "greece": "GR", "greenland": "GL", "guatemala": "GT", "guinea": "GN",
    "guyana": "GY", "haiti": "HT", "honduras": "HN", "hong kong": "HK", "hungary": "HU",
    "iceland": "IS", "india": "IN", "indonesia": "ID", "iraq": "IQ", "ireland": "IE",
    "israel": "IL", "italy": "IT", "jamaica": "JM", "japan": "JP", "jersey": "JE",
    "jordan": "JO", "kazakhstan": "KZ", "kenya": "KE", "korea": "KR", "south korea": "KR",
    "kuwait": "KW", "kyrgyzstan": "KG", "latvia": "LV", "lebanon": "LB", "lesotho": "LS",
    "libya": "LY", "liechtenstein": "LI", "lithuania": "LT", "luxembourg": "LU", "macao": "MO",
    "madagascar": "MG", "malawi": "MW", "malaysia": "MY", "maldives": "MV", "mali": "ML",
    "malta": "MT", "mauritius": "MU", "mexico": "MX", "moldova republic of": "MD", "moldova": "MD",
    "monaco": "MC", "mongolia": "MN", "montenegro": "ME", "morocco": "MA", "mozambique": "MZ",
    "myanmar": "MM", "namibia": "NA", "nepal": "NP", "netherlands": "NL", "new zealand": "NZ",
    "nicaragua": "NI", "niger": "NE", "nigeria": "NG", "norway": "NO", "oman": "OM",
    "pakistan": "PK", "panama": "PA", "paraguay": "PY", "peru": "PE", "philippines": "PH",
    "poland": "PL", "portugal": "PT", "puerto rico": "PR", "qatar": "QA",
    "republic of north macedonia": "MK", "north macedonia": "MK", "romania": "RO",
    "russia": "RU", "rwanda": "RW", "saudi arabia": "SA", "senegal": "SN", "serbia": "RS",
    "seychelles": "SC", "sierra leone": "SL", "singapore": "SG", "slovakia": "SK",
    "slovenia": "SI", "somalia": "SO", "south africa": "ZA", "spain": "ES", "sri lanka": "LK",
    "sudan": "SD", "sweden": "SE", "switzerland": "CH", "taiwan province of china": "TW",
    "taiwan": "TW", "tajikistan": "TJ", "tanzania united republic of": "TZ", "tanzania": "TZ",
    "thailand": "TH", "togo": "TG", "tonga": "TO", "trinidad and tobago": "TT", "tunisia": "TN",
    "turkey": "TR", "turkiye": "TR", "turkmenistan": "TM", "uganda": "UG", "ukraine": "UA",
    "united arab emirates": "AE", "united kingdom": "GB", "great britain": "GB", "uk": "GB",
    "united states": "US", "united states of america": "US", "usa": "US", "uruguay": "UY",
    "uzbekistan": "UZ", "vanuatu": "VU", "venezuela bolivarian republic of": "VE",
    "venezuela": "VE", "vietnam": "VN", "viet nam": "VN", "yemen": "YE", "zambia": "ZM",
    "zimbabwe": "ZW",
}

_ISO_CODES = frozenset(COUNTRY_NAME_TO_ISO.values()) | frozenset(TLD_TO_COUNTRY_ISO.values())


def _host_labels(url: str) -> list[str]:
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    return (urlparse(url).hostname or "").lower().rstrip(".").split(".")


def is_amazon(url: str) -> bool:
    """Amazon hosts get no location on the generic /v1/scrape (kept from WSA: wsa/__init__.py:227-229)."""
    return "amazon" in _host_labels(url)[:-1]


def geo_for_url(url: str) -> str | None:
    """ISO-2 country for the URL's TLD (two-label suffixes like co.uk first); None for brand/unknown TLDs
    and for Amazon hosts."""
    labels = _host_labels(url)
    if len(labels) < 2 or is_amazon(url):
        return None
    two = ".".join(labels[-2:])
    if two in TLD_TO_COUNTRY_ISO:
        return TLD_TO_COUNTRY_ISO[two]
    if labels[-1] in BRAND_TLDS:
        return None
    return TLD_TO_COUNTRY_ISO.get(labels[-1])


def normalize_geo(value: str) -> str:
    """Country name or ISO-2 -> ISO-2. Anything else (city/state, zip code, target-specific values) passes through."""
    v = (value or "").strip()
    if len(v) == 2 and v.upper() in _ISO_CODES:
        return v.upper()
    return COUNTRY_NAME_TO_ISO.get(" ".join(v.lower().replace(",", " ").split()), v)
