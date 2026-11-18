"""Every Amazon retail marketplace SP-API serves, in one place.

`region` decides the SP-API host and which refresh token is used: a seller authorises an app
per region, so a North America token is refused (HTTP 403) on the Europe host.
`timezone` is only used to work out "yesterday" in the marketplace's own calendar.

Sellers API `getMarketplaceParticipations` also lists pseudo-marketplaces ("Non-Amazon US",
"Amazon Pay", "Invoicing Shadow Marketplace"). They are not storefronts and have no Business
Reports, so only the IDs below are ever synchronised.
"""

from __future__ import annotations

from dataclasses import dataclass

REGION_HOSTS = {
    "na": "https://sellingpartnerapi-na.amazon.com",
    "eu": "https://sellingpartnerapi-eu.amazon.com",
    "fe": "https://sellingpartnerapi-fe.amazon.com",
}


@dataclass(frozen=True)
class Marketplace:
    code: str            # what the `marketplace` column stores
    marketplace_id: str  # what SP-API calls it
    country: str
    domain: str
    region: str          # na | eu | fe
    currency: str
    timezone: str

    @property
    def host(self) -> str:
        return REGION_HOSTS[self.region]


_ALL = (
    Marketplace("US", "ATVPDKIKX0DER", "United States", "amazon.com", "na", "USD", "America/Los_Angeles"),
    Marketplace("CA", "A2EUQ1WTGCTBG2", "Canada", "amazon.ca", "na", "CAD", "America/Los_Angeles"),
    Marketplace("MX", "A1AM78C64UM0Y8", "Mexico", "amazon.com.mx", "na", "MXN", "America/Mexico_City"),
    Marketplace("BR", "A2Q3Y263D00KWC", "Brazil", "amazon.com.br", "na", "BRL", "America/Sao_Paulo"),
    Marketplace("UK", "A1F83G8C2ARO7P", "United Kingdom", "amazon.co.uk", "eu", "GBP", "Europe/London"),
    Marketplace("DE", "A1PA6795UKMFR9", "Germany", "amazon.de", "eu", "EUR", "Europe/Berlin"),
    Marketplace("FR", "A13V1IB3VIYZZH", "France", "amazon.fr", "eu", "EUR", "Europe/Paris"),
    Marketplace("IT", "APJ6JRA9NG5V4", "Italy", "amazon.it", "eu", "EUR", "Europe/Rome"),
    Marketplace("ES", "A1RKKUPIHCS9HS", "Spain", "amazon.es", "eu", "EUR", "Europe/Madrid"),
    Marketplace("NL", "A1805IZSGTT6HS", "Netherlands", "amazon.nl", "eu", "EUR", "Europe/Amsterdam"),
    Marketplace("SE", "A2NODRKZP88ZB9", "Sweden", "amazon.se", "eu", "SEK", "Europe/Stockholm"),
    Marketplace("PL", "A1C3SOZRARQ6R3", "Poland", "amazon.pl", "eu", "PLN", "Europe/Warsaw"),
    Marketplace("BE", "AMEN7PMS3EDWL", "Belgium", "amazon.com.be", "eu", "EUR", "Europe/Brussels"),
    Marketplace("IE", "A28R8C7NBKEWEA", "Ireland", "amazon.ie", "eu", "EUR", "Europe/Dublin"),
    Marketplace("TR", "A33AVAJ2PDY3EV", "Turkey", "amazon.com.tr", "eu", "TRY", "Europe/Istanbul"),
    Marketplace("AE", "A2VIGQ35RCS4UG", "United Arab Emirates", "amazon.ae", "eu", "AED", "Asia/Dubai"),
    Marketplace("SA", "A17E79C6D8DWNP", "Saudi Arabia", "amazon.sa", "eu", "SAR", "Asia/Riyadh"),
    Marketplace("EG", "ARBP9OOSHTCHU", "Egypt", "amazon.eg", "eu", "EGP", "Africa/Cairo"),
    Marketplace("IN", "A21TJRUUN4KGV", "India", "amazon.in", "eu", "INR", "Asia/Kolkata"),
    Marketplace("ZA", "AE08WJ6YKNBMC", "South Africa", "amazon.co.za", "eu", "ZAR", "Africa/Johannesburg"),
    Marketplace("JP", "A1VC38T7YXB528", "Japan", "amazon.co.jp", "fe", "JPY", "Asia/Tokyo"),
    Marketplace("AU", "A39IBJ37TRP1C6", "Australia", "amazon.com.au", "fe", "AUD", "Australia/Sydney"),
    Marketplace("SG", "A19VAU5U5O7RUS", "Singapore", "amazon.sg", "fe", "SGD", "Asia/Singapore"),
)

BY_CODE: dict[str, Marketplace] = {m.code: m for m in _ALL}
BY_ID: dict[str, Marketplace] = {m.marketplace_id: m for m in _ALL}
ALIASES = {"GB": "UK", "UAE": "AE"}


def all_marketplaces() -> tuple[Marketplace, ...]:
    return _ALL


def lookup(value: str) -> Marketplace | None:
    """A code (US, UK/GB), or an Amazon marketplace ID."""
    value = value.strip()
    code = ALIASES.get(value.upper(), value.upper())
    return BY_CODE.get(code) or BY_ID.get(value)
