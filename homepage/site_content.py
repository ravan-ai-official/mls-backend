"""Schema, defaults, and validation for the admin site console.

The public homepage, header, and footer keep their designed layout. This module
only accepts the copy, images, links, order, and visibility an admin may change,
and rejects values that would overflow or break those layouts.

Keep the limits aligned with ``lib/site/validate.ts`` in mls-v3-frontend.
"""

from __future__ import annotations

import re
from homepage.icons import is_library_icon
from mls.services.property_types import parse_home_type
from urllib.parse import urlparse

SCHEMA_VERSION = 1
KEYS = ("homepage", "chrome", "seo", "curated")
CURATED_GROUPS = ("Deals", "By price", "By type", "Rentals", "By city")
CURATED_TYPES = ("Detached", "Semi-Detached", "Townhome", "Condo", "Luxury")
CURATED_TRANSACTIONS = ("sale", "rent", "sold", "precon", "assignment")
# Every home type the public filter sheet offers (lib/search/panelDraft.ts
# HOME_TYPE_TO_UI): MLS adds multiplex, land and commercial; pre-con and
# assignments add the townhome kinds.
CURATED_HOME_TYPES = (
    "detached",
    "semi",
    "townhouse",
    "condo",
    "freehold_townhouse",
    "condo_townhouse",
    "stacked_townhouse",
    "multiplex",
    "land",
    "commercial",
)
# filter: live search results; pins: only pinned MLS® numbers; both: pins
# first, then search results. Older pages have no mode (pins replaced filters).
CURATED_RESULT_MODES = ("filter", "pins", "both")
HERO_IMAGE = "/images/hero/hero-bg.jpg"

QUICK_ICONS = {"buy", "rent", "precon", "sell"}
TYPE_ICONS = {"detached", "semiDetached", "condo", "townhome", "luxury", "openHouse", "rental"}
ADVANTAGE_ICONS = {"mls", "precon", "local", "guidance"}
SOCIALS = ("facebook", "instagram", "youtube", "x", "linkedin")
# Any other profile (TikTok, WhatsApp channel, Pinterest, a blog...) is saved
# as network "custom" with its own label; the footer picks its icon from the link.
CUSTOM_SOCIAL = "custom"
MAX_CUSTOM_SOCIALS = 10
MAX_SOCIALS = len(SOCIALS) + MAX_CUSTOM_SOCIALS
SOCIAL_ICON_KEY = re.compile(r"^[a-z]{1,20}$")

SECTION_IDS = (
    "hero",
    "quickActions",
    "trendingCommunities",
    "featuredListings",
    "propertyTypes",
    "newPrecon",
    "newAssignments",
    "brokerageListings",
    "todaysNew",
    "highReturn",
    "marketDeals",
    "soldBelow",
    "profitableInvestments",
    "schools",
    "incentives",
    "marketIntelligence",
    "neighbourAlerts",
    "alertsCta",
    "thinkingOfSelling",
    "whyHomeAtlas",
    "research",
    "blog",
    "partners",
    "howItWorks",
    "dailyNews",
    "resources",
    "keywords",
)


def _link(label: str, href: str) -> dict:
    return {"label": label, "href": href}


def default_documents() -> dict[str, dict]:
    """Copy that matches the hardcoded site, so the first publish looks unchanged."""
    return {
        "homepage": {"sections": _default_sections()},
        "chrome": _default_chrome(),
        "seo": {
            "title": "HomeAtlas — GTA Real Estate Intelligence",
            "description": (
                "Search active MLS® listings across the Greater Toronto Area, "
                "track market trends, and get an instant home valuation."
            ),
            "shareImageUrl": "",
            "shareImageAlt": "",
        },
        # Empty pages → public site keeps the code defaults in mls-v3 curatedPages.
        "curated": {"pages": []},
    }


def inject_missing_homepage_sections(document: dict) -> dict:
    """Insert newly added default sections into an older published/draft homepage.

    Keeps the existing section order; missing ids (e.g. profitableInvestments)
    are placed after the nearest preceding known section from SECTION_IDS.
    """
    if not isinstance(document, dict):
        return document
    defaults = {s["id"]: s for s in _default_sections()}
    sections = [s for s in (document.get("sections") or []) if isinstance(s, dict) and s.get("id")]
    have = {s["id"] for s in sections}
    missing = [sid for sid in SECTION_IDS if sid not in have and sid in defaults]
    if not missing:
        return document
    for sid in missing:
        idx = SECTION_IDS.index(sid)
        insert_at = len(sections)
        for prev in reversed(SECTION_IDS[:idx]):
            for i, section in enumerate(sections):
                if section.get("id") == prev:
                    insert_at = i + 1
                    break
            else:
                continue
            break
        sections.insert(insert_at, defaults[sid])
    return {**document, "sections": sections}


def _default_sections() -> list[dict]:
    hero_desc = (
        "Search live MLS® listings, discover pre-construction projects, compare "
        "communities, and make informed decisions with real market data and "
        "trusted local expertise."
    )
    return [
        {
            "id": "hero",
            "visible": True,
            "content": {
                "imageUrl": HERO_IMAGE,
                "imageAlt": "Toronto skyline",
                "focalX": 60,
                "scrim": 55,
                "eyebrow": "GTA property intelligence",
                "lines": ["Real Estate,", "Made", "Remarkably", "Smarter."],
                "accentLine": 3,
                "description": hero_desc,
                "tryPrompts": [
                    "3 bed condo under $900K near a subway in Toronto",
                    "Family home in Oakville with a big backyard and double garage",
                    "2 bedroom rental downtown under $3,000/month with parking",
                    "Detached house in Vaughan with a basement apartment",
                ],
            },
        },
        {
            "id": "quickActions",
            "visible": True,
            "content": {
                "items": [
                    {"icon": "buy", "label": "Buy", "description": "Browse MLS® listings", "href": "/listings?transaction_type=sale"},
                    {"icon": "rent", "label": "Rent", "description": "Find rental homes", "href": "/listings?transaction_type=rent"},
                    {"icon": "precon", "label": "Preconstruction", "description": "Invest early", "href": "/listings?transaction_type=precon"},
                    {"icon": "sell", "label": "Sell", "description": "Request a home valuation", "href": "/sell"},
                ]
            },
        },
        {"id": "trendingCommunities", "visible": True, "content": {"eyebrow": "Discover the GTA", "title": "Trending Cities", "actionLabel": "View All", "actionHref": "/communities"}},
        {"id": "featuredListings", "visible": True, "content": {"eyebrow": "Curated for you", "title": "Featured MLS® Listings", "description": "Hand-picked homes from the HomeAtlas team.", "useAutomaticDescription": True, "actionLabel": "View All", "actionHref": "/featured-listings"}},
        {
            "id": "propertyTypes",
            "visible": True,
            "content": {
                "title": "Explore by Property Type",
                "items": [
                    {"icon": "detached", "label": "Detached", "href": "/listings?transaction_type=sale&home_type=detached"},
                    {"icon": "semiDetached", "label": "Semi-Detached", "href": "/listings?transaction_type=sale&home_type=semi"},
                    {"icon": "townhome", "label": "Townhouse", "href": "/listings?transaction_type=sale&home_type=townhouse"},
                    {"icon": "condo", "label": "Condo", "href": "/listings?transaction_type=sale&home_type=condo"},
                    {"icon": "luxury", "label": "Luxury", "href": "/listings?transaction_type=sale&home_type=detached&sqft_min=3500&garages_min=2"},
                    {"icon": "openHouse", "label": "Open House", "href": "/listings?transaction_type=sale&has_open_house=1"},
                ],
            },
        },
        {"id": "newPrecon", "visible": True, "content": {"eyebrow": "Invest ahead", "title": "New Preconstruction Projects", "actionLabel": "View All Projects", "actionHref": "/listings?transaction_type=precon"}},
        {"id": "newAssignments", "visible": True, "content": {"eyebrow": "Exclusive", "title": "New Assignments", "actionLabel": "View all", "actionHref": "/listings?transaction_type=assignment"}},
        {"id": "brokerageListings", "visible": True, "content": {"eyebrow": "Exclusive to HomeAtlas", "title": "Brokerage Listings", "actionLabel": "View all", "actionHref": "/brokerage-listings"}},
        {"id": "todaysNew", "visible": True, "content": {"eyebrow": "Live", "title": "Today's New Listings", "actionLabel": "View All", "actionHref": "/todays-new"}},
        {"id": "highReturn", "visible": True, "content": {"eyebrow": "For investors", "title": "High Return Properties", "description": "Top rental yield opportunities in the GTA — strong cash flow potential", "caption": "Estimated from asking rents of comparable rentals; excludes financing.", "actionLabel": "View All", "actionHref": "/high-return"}},
        {"id": "marketDeals", "visible": True, "content": {"eyebrow": "Below-Market Deals", "title": "GTA Market Deals", "caption": "Largest recent price reductions on active GTA listings"}},
        {"id": "soldBelow", "visible": True, "content": {"eyebrow": "Buyer's opportunity", "title": "Sold Below Last Purchase", "description": "Properties that recently sold below their previous purchase price — potential value opportunities", "actionLabel": "View All Sold Data", "actionHref": "/sold-below-last-purchase"}},
        {
            "id": "profitableInvestments",
            "visible": True,
            "content": {
                "eyebrow": "For investors",
                "title": "Profitable Investments",
                "description": "Homes that sold again for more than their previous sale price in the last 24 months.",
                "actionLabel": "View All",
                "actionHref": "/profitable-investments",
            },
        },
        {
            "id": "schools",
            "visible": True,
            "content": {
                "eyebrow": "Schools & families",
                "title": "GTA Secondary Schools",
                "description": "Published EQAO results for GTA secondary schools. These are school locations, not attendance boundaries.",
                "items": [
                    {"name": "Westmount Collegiate", "community": "Toronto", "rating": 9.2, "listings": 48, "imageUrl": "https://images.unsplash.com/photo-1580587771525-78b9dba3b914?w=800&h=500&fit=crop", "imageAlt": "House exterior", "href": "/listings?city=Toronto"},
                    {"name": "Thornlea Secondary", "community": "Markham", "rating": 8.9, "listings": 32, "imageUrl": "https://images.unsplash.com/photo-1570129477492-45c003edd2be?w=800&h=500&fit=crop", "imageAlt": "House exterior", "href": "/listings?city=Markham"},
                    {"name": "White Oaks Secondary", "community": "Oakville", "rating": 8.7, "listings": 27, "imageUrl": "https://images.unsplash.com/photo-1600596542815-ffad4c1539a9?w=800&h=500&fit=crop", "imageAlt": "House exterior", "href": "/listings?city=Oakville"},
                    {"name": "St. Brother André", "community": "Vaughan", "rating": 8.5, "listings": 41, "imageUrl": "https://images.unsplash.com/photo-1605276373954-0c4a0dac5b12?w=800&h=500&fit=crop", "imageAlt": "House exterior", "href": "/listings?city=Vaughan"},
                ],
            },
        },
        {"id": "incentives", "visible": True, "content": {"eyebrow": "Maximize your savings", "title": "Buyer's Incentives", "description": "Explore government programs and financial incentives available to GTA homebuyers. Choose from multiple options that apply to your situation."}},
        {"id": "marketIntelligence", "visible": True, "content": {"eyebrow": "Know before you move", "title": "Market Intelligence,\nMade Useful."}},
        {
            "id": "neighbourAlerts",
            "visible": True,
            "content": {
                "eyebrow": "For renters & neighbours",
                "title": "When Your Neighbours\nAre Selling",
                "description": "Stay informed about listings near you. Whether you're renting and your landlord is selling, or you're a homeowner tracking your street's value — HomeAtlas keeps you in the loop with instant alerts when nearby homes hit the market.",
                "bullets": [
                    "Get alerted when a home near you is listed or sold",
                    "Renters: know if your building or street is for sale",
                    "Track your neighbourhood's price movement",
                    "First-look at properties before they go live",
                ],
                "whatsappMessage": "Hi, I'd like to know when homes near me are listed.",
            },
        },
        {
            "id": "alertsCta",
            "visible": True,
            "content": {
                "eyebrow": "Stay ahead of the market",
                "title": "Smart alerts",
                "description": "Follow an area and we'll tell you when homes are listed, when prices move, and when they sell. Manage everything from your saved homes at any time.",
                "alerts": [
                    {"key": "newListings", "label": "New listings", "description": "Be first to see new properties in this area"},
                    {"key": "priceChanges", "label": "Price drops", "description": "Get notified when asking prices fall"},
                    {"key": "statusUpdates", "label": "Status updates", "description": "Know when a home sells or is de-listed"},
                ],
            },
        },
        {
            "id": "thinkingOfSelling",
            "visible": True,
            "content": {
                "eyebrow": "Maximize your value",
                "title": "Thinking of Selling?",
                "description": "Get a free home valuation in minutes. Our GTA specialists combine market data with local knowledge to get you the best possible price.",
                "primaryLabel": "Get Free Valuation",
                "primaryHref": "/home-evaluation",
                "secondaryLabel": "Learn More",
                "secondaryHref": "/sell",
                "imageUrl": "https://images.unsplash.com/photo-1600210492486-724fe5c67fb0?w=1200&h=900&fit=crop",
                "imageAlt": "A bright living room",
            },
        },
        {
            "id": "whyHomeAtlas",
            "visible": True,
            "content": {
                "eyebrow": "Our advantage",
                "title": "Why Choose HomeAtlas",
                "items": [
                    {"icon": "mls", "title": "MLS Access", "description": "2,300+ daily-updated MLS listings across the entire GTA, with full data transparency."},
                    {"icon": "precon", "title": "Preconstruction Experts", "description": "First access to new developments with insider pricing and VIP release notifications."},
                    {"icon": "local", "title": "Local Market Knowledge", "description": "Neighbourhood-level data, school ratings, and community insights built in."},
                    {"icon": "guidance", "title": "Personalized Guidance", "description": "Tailored recommendations + dedicated agents who know the GTA inside out."},
                ],
            },
        },
        {
            "id": "research",
            "visible": True,
            "content": {
                "eyebrow": "Data & research",
                "title": "Research & Insights",
                "description": "Explore useful real estate insights and data for the GTA",
                "items": [
                    {"title": "Price Trends", "description": "Find property rates & price trends for top GTA locations.", "imageUrl": "https://images.unsplash.com/photo-1611974789855-9c2a0a7236a3?w=800&h=400&fit=crop", "imageAlt": "Market chart", "href": "/market-trends"},
                    {"title": "City Insights", "description": "Get to know GTA communities before you invest.", "imageUrl": "https://images.unsplash.com/photo-1477959858617-67f85cf4f1df?w=800&h=400&fit=crop", "imageAlt": "City skyline", "href": "/communities"},
                    {"title": "Housing Research", "description": "Find reports on the GTA residential real estate market.", "imageUrl": "https://images.unsplash.com/photo-1460925895917-afdab827c52f?w=800&h=400&fit=crop", "imageAlt": "Research desk", "href": "/blog"},
                ],
            },
        },
        {"id": "blog", "visible": True, "content": {"eyebrow": "From the blog", "title": "Latest from the Blog", "description": "Market updates, buying and selling guides, and news from our team.", "actionLabel": "All articles", "actionHref": "/blog"}},
        {"id": "partners", "visible": True, "content": {"eyebrow": "Your real estate network", "title": "Trusted Connections for\nYour Journey", "description": "We connect you with top-tier professionals to ensure every aspect of your real estate experience is seamless, secure, and exceptional."}},
        {
            "id": "howItWorks",
            "visible": True,
            "content": {
                "eyebrow": "Simple & fast",
                "title": "How it works",
                "description": "Finding, buying, or selling a home in the GTA has never been easier. HomeAtlas guides you every step of the way.",
                "whatsappMessage": "Hi, I'd like some help finding, buying or selling a home in the GTA.",
                "insightsLabel": "View property insights",
                "insightsHref": "/market-trends",
                "steps": [
                    {"title": "Create your free HomeAtlas account", "description": "Set up your preferences, search criteria, and start receiving personalized listing alerts matched to your needs."},
                    {"title": "Discover your perfect GTA property", "description": "Browse 2,300+ daily-updated MLS listings with detailed search, interactive map, and community insights — all in one place."},
                    {"title": "Close with confidence", "description": "Connect with top-rated GTA agents, get expert market guidance, legal support, and full transparency on sold prices and market trends."},
                ],
            },
        },
        {"id": "dailyNews", "visible": True, "content": {"eyebrow": "Stay informed", "title": "Daily Real Estate & Financial News", "description": "Latest updates on GTA market, mortgage rates, and investment trends", "actionLabel": "All News", "actionHref": "/blog", "newsletterTitle": "Get Daily Market Updates in Your Inbox", "newsletterDescription": "GTA market news, rate changes, and investment opportunities — every morning."}},
        {
            "id": "resources",
            "visible": True,
            "content": {
                "eyebrow": "Learn more",
                "title": "Resources & Guides",
                "actionLabel": "View All",
                "actionHref": "/resources",
                "items": [
                    {"tag": "Buy", "title": "The GTA Buying Guide", "description": "Everything first-time buyers need to know about purchasing in the GTA.", "href": "/blog"},
                    {"tag": "Insights", "title": "Market Insights", "description": "Monthly analysis of pricing trends, DOM stats, and neighbourhood reports.", "href": "/market-trends"},
                    {"tag": "Explore", "title": "Neighbourhood Need Guide", "description": "A deep dive into each GTA community: schools, transit, lifestyle.", "href": "/communities"},
                    {"tag": "Sell", "title": "Selling in 2025", "description": "How to price, stage, and sell your home for maximum value this year.", "href": "/sell"},
                ],
            },
        },
        {"id": "keywords", "visible": True, "content": {"eyebrow": "Popular searches", "title": "Search by keywords"}},
    ]


def _default_chrome() -> dict:
    return {
        "announcement": {
            "items": [
                {"text": "New pre-construction projects released this week", "label": "View projects", "href": "/listings?transaction_type=precon"},
                {"text": "MLS® listings updated daily across the GTA", "label": "Browse homes", "href": "/listings?transaction_type=sale"},
                {"text": "Track price movements in your neighbourhood", "label": "See trends", "href": "/market-trends"},
                {"text": "Free, no-obligation home evaluation", "label": "Get your estimate", "href": "/home-evaluation"},
                {"text": "VIP pre-construction access before public launch", "label": "Get VIP access", "href": "/listings?transaction_type=precon"},
            ]
        },
        "nav": {
            "links": [
                _link("Homes", "/listings?transaction_type=sale"),
                _link("Preconstruction", "/listings?transaction_type=precon"),
                _link("Assignments", "/listings?transaction_type=assignment"),
                _link("Map Search", "/map-search"),
                _link("Sell", "/sell"),
                _link("Market Insights", "/market-trends"),
                _link("Cities", "/communities"),
            ],
            "ctaLabel": "Home Evaluation",
            "ctaHref": "/home-evaluation",
        },
        "footer": {
            "bannerEyebrow": "Still looking?",
            "bannerHeading": "Let our team find your perfect home.",
            "bannerLabel": "Browse all homes",
            "bannerHref": "/listings?transaction_type=sale",
            "blurb": "HomeAtlas is a real estate intelligence platform providing GTA home valuations and market data.",
            "socials": [
                {"network": "facebook", "href": "https://www.facebook.com/estate4uprec/"},
                {"network": "instagram", "href": "https://www.instagram.com/estate4uprec/"},
                {"network": "youtube", "href": "https://www.youtube.com/channel/UC7g87rmbTk4N8v5n4QAGfWw"},
            ],
            "columns": [
                # Keep in step with the frontend's lib/site/defaults.json.
                {"heading": "Explore", "links": [_link("Buy a home", "/listings?transaction_type=sale"), _link("Rentals", "/listings?transaction_type=rent"), _link("Preconstruction", "/listings?transaction_type=precon"), _link("Assignments", "/listings?transaction_type=assignment"), _link("Map search", "/map-search"), _link("Recently sold", "/recently-sold"), _link("Cities", "/communities"), _link("Buyer incentives", "/incentives")]},
                {"heading": "Sell", "links": [_link("Home evaluation", "/home-evaluation"), _link("Sell with us", "/sell"), _link("List an assignment", "/sell/list"), _link("Market trends", "/market-trends")]},
                {"heading": "Popular searches", "links": [_link("Power of sale", "/homes/power-of-sale"), _link("Detached under $1M", "/homes/detached-under-1m"), _link("Condos under $500K", "/homes/condos-under-500k"), _link("Luxury homes", "/homes/luxury-homes"), _link("Open houses", "/homes/open-houses"), _link("Condos for rent", "/homes/condos-for-rent")]},
                {"heading": "Company", "links": [_link("Contact", "/contact"), _link("Feedback", "/feedback"), _link("Partners", "/partners"), _link("Blog", "/blog"), _link("Privacy", "/privacy"), _link("Terms", "/terms"), _link("Sitemap", "/site-map")]},
            ],
        },
        "contact": _default_contact(),
        "testimonials": _default_testimonials(),
    }


TESTIMONIALS_MAX = 12
# Links per footer column; the frontend validator uses the same limit. Room for
# the pages the frontend always adds (About, Contact, Feedback, Privacy, Terms).
FOOTER_COLUMN_MAX_LINKS = 10


def _default_testimonials() -> dict:
    # No stock quotes: only real, attributable client reviews are published,
    # and the sell page hides the section while the list is empty.
    return {"eyebrow": "Client stories", "heading": "What our sellers say", "items": []}


def _default_contact() -> dict:
    return {
        "whatsapp": "14168214200",
        "name": "Gunneet Singh",
        "title": "REALTOR®",
        "email": "info@homeatlas.ca",
        "brokerage": "RE/MAX EXCELLENCE REAL ESTATE. BROKERAGE",
        "brokerageLogoUrl": "/images/company/remax-excellence-logo.png",
        "brokerageLogoAlt": "RE/MAX Excellence Real Estate Brokerage",
        "phones": [
            {"label": "Direct", "display": "+1 (416) 821-4200"},
            {"label": "Sales", "display": "+1 (647) 515-2000"},
        ],
        "address": "115 Matheson Blvd W, Unit 102, Mississauga L5R 1C6",
        "mapUrl": "https://maps.app.goo.gl/UCdgZUYWUuVkrRAe9",
        "hours": [
            {"days": "Monday – Friday", "hours": "9:00 AM – 7:00 PM"},
            {"days": "Saturday", "hours": "10:00 AM – 5:00 PM"},
            {"days": "Sunday", "hours": "By appointment"},
        ],
    }


class SiteValidationError(Exception):
    def __init__(self, fields: dict[str, list[str]]):
        self.fields = fields
        super().__init__("Fix the highlighted fields before saving.")


def validate_document(key: str, document: object) -> dict:
    """Return a cleaned document, or raise SiteValidationError."""
    errors: dict[str, list[str]] = {}
    if key not in KEYS:
        raise SiteValidationError({"key": ["Unknown document."]})
    if not isinstance(document, dict):
        raise SiteValidationError({"": ["The document must be an object."]})
    if key == "homepage":
        cleaned = _homepage(document, errors)
    elif key == "chrome":
        cleaned = _chrome(document, errors)
    elif key == "seo":
        cleaned = _seo(document, errors)
    else:
        cleaned = _curated(document, errors)
    if errors:
        raise SiteValidationError(errors)
    return cleaned


def _err(errors: dict, path: str, message: str) -> None:
    errors.setdefault(path, []).append(message)


def _text(value, path: str, errors: dict, max_len: int, *, required: bool = True) -> str:
    if not isinstance(value, str):
        _err(errors, path, "Enter text.")
        return ""
    text = " ".join(value.split()) if "\n" not in value else value.strip()
    if required and not text:
        _err(errors, path, "This field is required.")
    if len(text) > max_len:
        _err(errors, path, f"Keep this to {max_len} characters or fewer so the layout holds.")
    return text


def _multiline(value, path: str, errors: dict, max_len: int, max_lines: int = 2) -> str:
    if not isinstance(value, str):
        _err(errors, path, "Enter text.")
        return ""
    text = value.strip()
    lines = [line.strip() for line in text.split("\n")]
    if not text:
        _err(errors, path, "This field is required.")
    if len(lines) > max_lines:
        _err(errors, path, f"Use at most {max_lines} lines.")
    if len(text) > max_len:
        _err(errors, path, f"Keep this to {max_len} characters or fewer so the layout holds.")
    return "\n".join(lines)


def _link_value(value, path: str, errors: dict, *, allow_empty: bool = False, limit: int | None = 300) -> str:
    if not isinstance(value, str):
        _err(errors, path, "Enter a link.")
        return ""
    href = value.strip()
    if not href and allow_empty:
        return ""
    if not href:
        _err(errors, path, "Enter a link.")
        return ""
    if limit is not None and len(href) > limit:
        _err(errors, path, "This link is too long.")
        return href
    if href.startswith("/") and not href.startswith("//") and "\\" not in href and " " not in href:
        return href
    parsed = urlparse(href)
    if parsed.scheme == "https" and parsed.netloc:
        return href
    _err(errors, path, "Use a site path starting with / or a full https link.")
    return href


def _int(value, path: str, errors: dict, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _err(errors, path, "Enter a number.")
        return lo
    number = int(value) if isinstance(value, int) or float(value).is_integer() else None
    if number is None or number < lo or number > hi:
        _err(errors, path, f"Use a number from {lo} to {hi}.")
        return lo
    return number


def _number(value, path: str, errors: dict, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _err(errors, path, "Enter a number.")
        return lo
    number = float(value)
    if number < lo or number > hi:
        _err(errors, path, f"Use a number from {lo} to {hi}.")
        return lo
    return round(number, 1)


def _icon(value, path: str, errors: dict, built_in: set[str]) -> str:
    """A section's built-in icon key, or any icon from the library ("lucide:…")."""
    if is_library_icon(value):
        return value
    if value not in built_in:
        _err(errors, path, "Choose one of the available icons.")
        return next(iter(built_in))
    return value


def _enum(value, path: str, errors: dict, allowed: set[str]) -> str:
    if value not in allowed:
        _err(errors, path, "Choose one of the available options.")
        return next(iter(allowed))
    return value


def _items(value, path: str, errors: dict, lo: int, hi: int) -> list:
    if not isinstance(value, list):
        _err(errors, path, "Add at least one item.")
        return []
    if len(value) < lo or len(value) > hi:
        _err(errors, path, f"Use between {lo} and {hi} items so the row still fits.")
    return value


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


# Chosen cities lead the rail (at least 8 tiles, more when more are chosen).
# The bound only keeps the saved document small; the city list itself comes
# from the catalogue.
CITY_ORDER_MAX = 100


def _city_order(value, path: str, errors: dict) -> list[str]:
    """Optional: city names that lead the homepage Trending communities rail,
    in order. Missing means fully automatic (most active listings first)."""
    if value is None:
        return []
    if not isinstance(value, list):
        _err(errors, path, "Choose the communities as a list.")
        return []
    if len(value) > CITY_ORDER_MAX:
        _err(errors, path, f"Choose at most {CITY_ORDER_MAX} communities.")
    cleaned: list[str] = []
    seen: set[str] = set()
    for index, city in enumerate(value[:CITY_ORDER_MAX]):
        name = _text(city, f"{path}.{index}", errors, 60)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            cleaned.append(name)
    return cleaned


def _rail(content: dict, path: str, errors: dict, *, description: bool = False, caption: bool = False) -> dict:
    cleaned = {
        "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
        "title": _text(content.get("title"), f"{path}.title", errors, 60),
        "actionLabel": _text(content.get("actionLabel"), f"{path}.actionLabel", errors, 32),
        "actionHref": _link_value(content.get("actionHref"), f"{path}.actionHref", errors),
    }
    if description:
        cleaned["description"] = _text(content.get("description"), f"{path}.description", errors, 180)
    if caption:
        cleaned["caption"] = _text(content.get("caption"), f"{path}.caption", errors, 160)
    return cleaned


def _homepage(document: dict, errors: dict) -> dict:
    raw_sections = document.get("sections")
    if not isinstance(raw_sections, list):
        _err(errors, "sections", "Sections are missing.")
        return {"sections": []}
    by_id = {}
    order: list[str] = []
    for index, raw in enumerate(raw_sections):
        if not isinstance(raw, dict):
            _err(errors, f"sections.{index}", "This section is not valid.")
            continue
        section_id = raw.get("id")
        if section_id not in SECTION_IDS:
            _err(errors, f"sections.{index}.id", "Unknown section.")
            continue
        if section_id in by_id:
            _err(errors, f"sections.{index}.id", "This section is listed twice.")
            continue
        order.append(section_id)
        visible = True if section_id == "hero" else bool(raw.get("visible", True))
        if section_id == "hero" and raw.get("visible") is False:
            _err(errors, "sections.hero.visible", "The hero stays on the page. Hide a section below it instead.")
        content = _section_content(section_id, _obj(raw.get("content")), f"sections.{section_id}", errors)
        by_id[section_id] = {"id": section_id, "visible": visible, "content": content}
    missing = [section_id for section_id in SECTION_IDS if section_id not in by_id]
    if missing:
        _err(errors, "sections", "Every homepage section must be included, even hidden ones.")
    return {"sections": [by_id[section_id] for section_id in order if section_id in by_id]}


def _section_content(section_id: str, content: dict, path: str, errors: dict) -> dict:
    if section_id == "hero":
        lines = content.get("lines")
        cleaned_lines = []
        if not isinstance(lines, list):
            _err(errors, f"{path}.lines", "Add the heading lines.")
        else:
            if not 1 <= len(lines) <= 4:
                _err(errors, f"{path}.lines", "Use 1 to 4 heading lines.")
            for index, line in enumerate(lines[:4]):
                cleaned_lines.append(_text(line, f"{path}.lines.{index}", errors, 22))
        accent = content.get("accentLine", -1)
        if not isinstance(accent, int) or isinstance(accent, bool) or accent < -1 or accent >= max(len(cleaned_lines), 1):
            _err(errors, f"{path}.accentLine", "Pick one heading line for the gold accent, or none.")
            accent = -1
        return {
            "imageUrl": _link_value(content.get("imageUrl"), f"{path}.imageUrl", errors),
            "imageAlt": _text(content.get("imageAlt"), f"{path}.imageAlt", errors, 140),
            "focalX": _int(content.get("focalX"), f"{path}.focalX", errors, 0, 100),
            "scrim": _int(content.get("scrim"), f"{path}.scrim", errors, 40, 70),
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "lines": cleaned_lines,
            "accentLine": accent,
            "description": _text(content.get("description"), f"{path}.description", errors, 220),
        }
    if section_id == "quickActions":
        items = _items(content.get("items"), f"{path}.items", errors, 2, 6)
        return {"items": [_card(item, f"{path}.items.{i}", errors, icon=QUICK_ICONS) for i, item in enumerate(items[:6])]}
    if section_id == "trendingCommunities":
        rail = _rail(content, path, errors)
        rail["cityOrder"] = _city_order(content.get("cityOrder"), f"{path}.cityOrder", errors)
        return rail
    if section_id in {"newPrecon", "newAssignments", "brokerageListings", "todaysNew"}:
        return _rail(content, path, errors)
    if section_id == "featuredListings":
        rail = _rail(content, path, errors, description=True)
        rail["useAutomaticDescription"] = bool(content.get("useAutomaticDescription", True))
        return rail
    if section_id == "propertyTypes":
        # The homepage's property type cards: each link is the search it shows.
        items = _items(content.get("items"), f"{path}.items", errors, 0, 6)
        return {
            "title": _text(content.get("title"), f"{path}.title", errors, 60),
            "items": [
                {
                    "icon": _icon(_obj(item).get("icon"), f"{path}.items.{i}.icon", errors, TYPE_ICONS),
                    "label": _text(_obj(item).get("label"), f"{path}.items.{i}.label", errors, 24),
                    # A search with many filters or a drawn area makes a long link.
                    "href": _link_value(_obj(item).get("href"), f"{path}.items.{i}.href", errors, limit=None),
                }
                for i, item in enumerate(items[:6])
            ],
        }
    if section_id == "highReturn":
        return _rail(content, path, errors, description=True, caption=True)
    if section_id == "marketDeals":
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _text(content.get("title"), f"{path}.title", errors, 60),
            "caption": _text(content.get("caption"), f"{path}.caption", errors, 160),
        }
    if section_id == "soldBelow":
        return _rail(content, path, errors, description=True)
    if section_id == "profitableInvestments":
        return _rail(content, path, errors, description=True)
    if section_id == "blog":
        return _rail(content, path, errors, description=True)
    if section_id == "schools":
        items = _items(content.get("items"), f"{path}.items", errors, 1, 6)
        cleaned = []
        for i, item in enumerate(items[:6]):
            row = _obj(item)
            cleaned.append({
                "name": _text(row.get("name"), f"{path}.items.{i}.name", errors, 60),
                "community": _text(row.get("community"), f"{path}.items.{i}.community", errors, 40),
                "rating": _number(row.get("rating"), f"{path}.items.{i}.rating", errors, 0, 10),
                "listings": _int(row.get("listings"), f"{path}.items.{i}.listings", errors, 0, 9999),
                "imageUrl": _link_value(row.get("imageUrl"), f"{path}.items.{i}.imageUrl", errors),
                "imageAlt": _text(row.get("imageAlt"), f"{path}.items.{i}.imageAlt", errors, 140),
                "href": _link_value(row.get("href"), f"{path}.items.{i}.href", errors),
            })
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _text(content.get("title"), f"{path}.title", errors, 60),
            "description": _text(content.get("description"), f"{path}.description", errors, 160),
            "items": cleaned,
        }
    if section_id == "incentives":
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _text(content.get("title"), f"{path}.title", errors, 60),
            "description": _text(content.get("description"), f"{path}.description", errors, 220),
        }
    if section_id == "marketIntelligence":
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _multiline(content.get("title"), f"{path}.title", errors, 80),
        }
    if section_id == "neighbourAlerts":
        bullets = _items(content.get("bullets"), f"{path}.bullets", errors, 1, 6)
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _multiline(content.get("title"), f"{path}.title", errors, 80),
            "description": _text(content.get("description"), f"{path}.description", errors, 280),
            "bullets": [_text(bullet, f"{path}.bullets.{i}", errors, 90) for i, bullet in enumerate(bullets[:6])],
            "whatsappMessage": _text(content.get("whatsappMessage"), f"{path}.whatsappMessage", errors, 180),
        }
    if section_id == "alertsCta":
        alerts = content.get("alerts")
        keys = ["newListings", "priceChanges", "statusUpdates"]
        cleaned = []
        if not isinstance(alerts, list) or [(_obj(a).get("key")) for a in alerts] != keys:
            _err(errors, f"{path}.alerts", "Keep the three alert types. You can edit their labels.")
        else:
            for i, item in enumerate(alerts):
                row = _obj(item)
                cleaned.append({
                    "key": keys[i],
                    "label": _text(row.get("label"), f"{path}.alerts.{i}.label", errors, 28),
                    "description": _text(row.get("description"), f"{path}.alerts.{i}.description", errors, 80),
                })
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _text(content.get("title"), f"{path}.title", errors, 40),
            "description": _text(content.get("description"), f"{path}.description", errors, 220),
            "alerts": cleaned,
        }
    if section_id == "thinkingOfSelling":
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _text(content.get("title"), f"{path}.title", errors, 48),
            "description": _text(content.get("description"), f"{path}.description", errors, 220),
            "primaryLabel": _text(content.get("primaryLabel"), f"{path}.primaryLabel", errors, 32),
            "primaryHref": _link_value(content.get("primaryHref"), f"{path}.primaryHref", errors),
            "secondaryLabel": _text(content.get("secondaryLabel"), f"{path}.secondaryLabel", errors, 32),
            "secondaryHref": _link_value(content.get("secondaryHref"), f"{path}.secondaryHref", errors),
            "imageUrl": _link_value(content.get("imageUrl"), f"{path}.imageUrl", errors),
            "imageAlt": _text(content.get("imageAlt"), f"{path}.imageAlt", errors, 140),
        }
    if section_id == "whyHomeAtlas":
        items = _items(content.get("items"), f"{path}.items", errors, 2, 6)
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _text(content.get("title"), f"{path}.title", errors, 48),
            "items": [
                {
                    "icon": _icon(_obj(item).get("icon"), f"{path}.items.{i}.icon", errors, ADVANTAGE_ICONS),
                    "title": _text(_obj(item).get("title"), f"{path}.items.{i}.title", errors, 40),
                    "description": _text(_obj(item).get("description"), f"{path}.items.{i}.description", errors, 140),
                }
                for i, item in enumerate(items[:6])
            ],
        }
    if section_id == "research":
        items = _items(content.get("items"), f"{path}.items", errors, 1, 4)
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _text(content.get("title"), f"{path}.title", errors, 48),
            "description": _text(content.get("description"), f"{path}.description", errors, 160),
            "items": [_image_card(item, f"{path}.items.{i}", errors) for i, item in enumerate(items[:4])],
        }
    if section_id == "partners":
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _multiline(content.get("title"), f"{path}.title", errors, 80),
            "description": _text(content.get("description"), f"{path}.description", errors, 220),
        }
    if section_id == "howItWorks":
        steps = _items(content.get("steps"), f"{path}.steps", errors, 2, 4)
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _text(content.get("title"), f"{path}.title", errors, 40),
            "description": _text(content.get("description"), f"{path}.description", errors, 220),
            "whatsappMessage": _text(content.get("whatsappMessage"), f"{path}.whatsappMessage", errors, 180),
            "insightsLabel": _text(content.get("insightsLabel"), f"{path}.insightsLabel", errors, 40),
            "insightsHref": _link_value(content.get("insightsHref"), f"{path}.insightsHref", errors),
            "steps": [
                {
                    "title": _text(_obj(step).get("title"), f"{path}.steps.{i}.title", errors, 70),
                    "description": _text(_obj(step).get("description"), f"{path}.steps.{i}.description", errors, 180),
                }
                for i, step in enumerate(steps[:4])
            ],
        }
    if section_id == "dailyNews":
        rail = _rail(content, path, errors, description=True)
        rail["newsletterTitle"] = _text(content.get("newsletterTitle"), f"{path}.newsletterTitle", errors, 70)
        rail["newsletterDescription"] = _text(content.get("newsletterDescription"), f"{path}.newsletterDescription", errors, 160)
        return rail
    if section_id == "resources":
        items = _items(content.get("items"), f"{path}.items", errors, 1, 6)
        return {
            "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
            "title": _text(content.get("title"), f"{path}.title", errors, 48),
            "actionLabel": _text(content.get("actionLabel"), f"{path}.actionLabel", errors, 32),
            "actionHref": _link_value(content.get("actionHref"), f"{path}.actionHref", errors),
            "items": [
                {
                    "tag": _text(_obj(item).get("tag"), f"{path}.items.{i}.tag", errors, 16),
                    "title": _text(_obj(item).get("title"), f"{path}.items.{i}.title", errors, 48),
                    "description": _text(_obj(item).get("description"), f"{path}.items.{i}.description", errors, 140),
                    "href": _link_value(_obj(item).get("href"), f"{path}.items.{i}.href", errors),
                }
                for i, item in enumerate(items[:6])
            ],
        }
    return {
        "eyebrow": _text(content.get("eyebrow"), f"{path}.eyebrow", errors, 40),
        "title": _text(content.get("title"), f"{path}.title", errors, 48),
    }


def _card(item, path: str, errors: dict, *, icon: set[str]) -> dict:
    row = _obj(item)
    return {
        "icon": _icon(row.get("icon"), f"{path}.icon", errors, icon),
        "label": _text(row.get("label"), f"{path}.label", errors, 24),
        "description": _text(row.get("description"), f"{path}.description", errors, 48),
        "href": _link_value(row.get("href"), f"{path}.href", errors),
    }


def _image_card(item, path: str, errors: dict) -> dict:
    row = _obj(item)
    return {
        "title": _text(row.get("title"), f"{path}.title", errors, 40),
        "description": _text(row.get("description"), f"{path}.description", errors, 140),
        "imageUrl": _link_value(row.get("imageUrl"), f"{path}.imageUrl", errors),
        "imageAlt": _text(row.get("imageAlt"), f"{path}.imageAlt", errors, 140),
        "href": _link_value(row.get("href"), f"{path}.href", errors),
    }


def _pair(item, path: str, errors: dict, *, label_max: int = 40, allow_empty_href: bool = False) -> dict:
    row = _obj(item)
    label = _text(row.get("label"), f"{path}.label", errors, label_max, required=not allow_empty_href)
    href = _link_value(row.get("href"), f"{path}.href", errors, allow_empty=allow_empty_href or not label)
    if bool(label) != bool(href):
        _err(errors, path, "A link needs both a label and an address, or leave both blank.")
    return {"label": label, "href": href}


def _email(value, path: str, errors: dict) -> str:
    if not isinstance(value, str):
        _err(errors, path, "Enter an email address.")
        return ""
    email = value.strip()
    if not email:
        return ""
    if len(email) > 120 or email.count("@") != 1 or " " in email:
        _err(errors, path, "Enter a valid email address.")
    return email


def _detail_rows(value, path: str, errors: dict, defaults: list, *, limit: int, fields: tuple) -> list:
    if value is None:
        return [dict(row) for row in defaults]
    if not isinstance(value, list):
        _err(errors, path, "Add the rows for this section.")
        return [dict(row) for row in defaults]
    if len(value) > limit:
        _err(errors, path, f"Use at most {limit} rows.")
    cleaned = []
    for i, item in enumerate(value[:limit]):
        row = _obj(item)
        parsed = {}
        for key, max_len in fields:
            raw = row.get(key)
            parsed[key] = _text(raw if isinstance(raw, str) else "", f"{path}.{i}.{key}", errors, max_len, required=False)
        if any(parsed.values()):
            if not all(parsed.values()):
                _err(errors, f"{path}.{i}", "Fill in every part of the row, or leave the whole row blank.")
            cleaned.append(parsed)
    return cleaned


def _company_contact(contact: dict, errors: dict, whatsapp: str) -> dict:
    defaults = _default_contact()

    def text_field(key: str, max_len: int) -> str:
        if key not in contact:
            return defaults[key]
        raw = contact.get(key)
        return _text(raw if isinstance(raw, str) else "", f"contact.{key}", errors, max_len, required=False)

    if "mapUrl" not in contact:
        map_url = defaults["mapUrl"]
    else:
        raw_map = contact.get("mapUrl")
        map_url = "" if not isinstance(raw_map, str) or not raw_map.strip() else _link_value(raw_map, "contact.mapUrl", errors, allow_empty=True)
    email = defaults["email"] if "email" not in contact else _email(contact.get("email"), "contact.email", errors)
    # Brokerage logo: missing keeps the default (older publishes); blank hides it.
    if "brokerageLogoUrl" not in contact:
        logo_url = defaults["brokerageLogoUrl"]
    else:
        raw_logo = contact.get("brokerageLogoUrl")
        logo_url = (
            ""
            if not isinstance(raw_logo, str) or not raw_logo.strip()
            else _link_value(raw_logo, "contact.brokerageLogoUrl", errors, allow_empty=True)
        )
    logo_alt = text_field("brokerageLogoAlt", 140)
    if logo_url and not logo_alt.strip():
        _err(errors, "contact.brokerageLogoAlt", "Describe the logo for people who cannot see it.")
    return {
        "whatsapp": whatsapp,
        "name": text_field("name", 80),
        "title": text_field("title", 80),
        "email": email,
        "brokerage": text_field("brokerage", 120),
        "brokerageLogoUrl": logo_url,
        "brokerageLogoAlt": logo_alt,
        "phones": _detail_rows(
            contact.get("phones") if "phones" in contact else None,
            "contact.phones",
            errors,
            defaults["phones"],
            limit=2,
            fields=(("label", 24), ("display", 40)),
        ),
        "address": text_field("address", 160),
        "mapUrl": map_url,
        "hours": _detail_rows(
            contact.get("hours") if "hours" in contact else None,
            "contact.hours",
            errors,
            defaults["hours"],
            limit=4,
            fields=(("days", 40), ("hours", 40)),
        ),
    }


def _chrome(document: dict, errors: dict) -> dict:
    announcement = _obj(document.get("announcement"))
    items = _items(announcement.get("items"), "announcement.items", errors, 1, 6)
    nav = _obj(document.get("nav"))
    links = _items(nav.get("links"), "nav.links", errors, 2, 8)
    footer = _obj(document.get("footer"))
    socials = _items(footer.get("socials"), "footer.socials", errors, 0, MAX_SOCIALS)
    columns = _items(footer.get("columns"), "footer.columns", errors, 1, 4)
    contact = _obj(document.get("contact"))
    whatsapp = contact.get("whatsapp")
    digits = "".join(ch for ch in str(whatsapp or "") if ch.isdigit())
    if not 10 <= len(digits) <= 15:
        _err(errors, "contact.whatsapp", "Enter a WhatsApp number with country code, digits only.")
    cleaned_socials = []
    seen = set()
    custom_count = 0
    for i, item in enumerate(socials[:MAX_SOCIALS]):
        row = _obj(item)
        network = row.get("network")
        if network == CUSTOM_SOCIAL:
            custom_count += 1
            if custom_count > MAX_CUSTOM_SOCIALS:
                _err(errors, f"footer.socials.{i}.network", f"Add at most {MAX_CUSTOM_SOCIALS} other social links.")
                continue
            label = _text(row.get("label"), f"footer.socials.{i}.label", errors, 30)
            href = _link_value(row.get("href"), f"footer.socials.{i}.href", errors)
            if href and not href.startswith("https://"):
                _err(errors, f"footer.socials.{i}.href", "Social links must start with https://.")
            row_out = {"network": CUSTOM_SOCIAL, "label": label, "href": href}
            icon = row.get("icon")
            if isinstance(icon, str) and icon.strip():
                icon = icon.strip()
                # A built-in icon key (see lib/content/socialIcons.ts), a library icon, or an uploaded image.
                if len(icon) > 300 or not (
                    SOCIAL_ICON_KEY.match(icon) or is_library_icon(icon) or icon.startswith("https://")
                ):
                    _err(errors, f"footer.socials.{i}.icon", "Pick an icon from the list or upload one.")
                else:
                    row_out["icon"] = icon
            cleaned_socials.append(row_out)
            continue
        if network not in SOCIALS or network in seen:
            _err(errors, f"footer.socials.{i}.network", "Choose Facebook, Instagram, YouTube, X, or LinkedIn once each.")
            continue
        seen.add(network)
        href = _link_value(row.get("href"), f"footer.socials.{i}.href", errors, allow_empty=True)
        if href and not href.startswith("https://"):
            _err(errors, f"footer.socials.{i}.href", "Social links must start with https://.")
        cleaned_socials.append({"network": network, "href": href})
    cleaned_columns = []
    for i, column in enumerate(columns[:4]):
        row = _obj(column)
        column_links = _items(row.get("links"), f"footer.columns.{i}.links", errors, 1, FOOTER_COLUMN_MAX_LINKS)
        cleaned_columns.append({
            "heading": _text(row.get("heading"), f"footer.columns.{i}.heading", errors, 24),
            "links": [_pair(link, f"footer.columns.{i}.links.{j}", errors) for j, link in enumerate(column_links[:FOOTER_COLUMN_MAX_LINKS])],
        })
    return {
        "announcement": {
            "items": [
                {
                    "text": _text(_obj(item).get("text"), f"announcement.items.{i}.text", errors, 90),
                    **_pair(item, f"announcement.items.{i}", errors, label_max=28, allow_empty_href=True),
                }
                for i, item in enumerate(items[:6])
            ]
        },
        "nav": {
            "links": [_pair(link, f"nav.links.{i}", errors, label_max=24) for i, link in enumerate(links[:8])],
            "ctaLabel": _text(nav.get("ctaLabel"), "nav.ctaLabel", errors, 28),
            "ctaHref": _link_value(nav.get("ctaHref"), "nav.ctaHref", errors),
        },
        "footer": {
            "bannerEyebrow": _text(footer.get("bannerEyebrow"), "footer.bannerEyebrow", errors, 40),
            "bannerHeading": _text(footer.get("bannerHeading"), "footer.bannerHeading", errors, 80),
            "bannerLabel": _text(footer.get("bannerLabel"), "footer.bannerLabel", errors, 32),
            "bannerHref": _link_value(footer.get("bannerHref"), "footer.bannerHref", errors),
            "blurb": _text(footer.get("blurb"), "footer.blurb", errors, 280),
            "socials": cleaned_socials,
            "columns": cleaned_columns,
        },
        "contact": _company_contact(contact, errors, digits),
        "testimonials": _testimonials(document.get("testimonials"), errors),
    }


def _testimonials(value, errors: dict) -> dict:
    """Seller reviews for the sell page. A document saved before this block
    existed gets the empty default instead of an error."""
    default = _default_testimonials()
    if value is None:
        return default
    block = _obj(value)
    raw_items = block.get("items", [])
    if not isinstance(raw_items, list):
        _err(errors, "testimonials.items", "Add the reviews as a list.")
        raw_items = []
    if len(raw_items) > TESTIMONIALS_MAX:
        _err(errors, "testimonials.items", f"Use at most {TESTIMONIALS_MAX} reviews.")
    items = []
    for i, item in enumerate(raw_items[:TESTIMONIALS_MAX]):
        row = _obj(item)
        path = f"testimonials.items.{i}"
        rating = row.get("rating", 0)
        items.append({
            "quote": _text(row.get("quote"), f"{path}.quote", errors, 400),
            "name": _text(row.get("name"), f"{path}.name", errors, 60),
            "detail": _text(row.get("detail", ""), f"{path}.detail", errors, 80, required=False),
            "source": _text(row.get("source", ""), f"{path}.source", errors, 40, required=False),
            "rating": _int(rating if rating is not None else 0, f"{path}.rating", errors, 0, 5),
            "photoUrl": _link_value(row.get("photoUrl", ""), f"{path}.photoUrl", errors, allow_empty=True),
        })
    return {
        "eyebrow": _text(block.get("eyebrow", default["eyebrow"]), "testimonials.eyebrow", errors, 40),
        "heading": _text(block.get("heading", default["heading"]), "testimonials.heading", errors, 80),
        "items": items,
    }


def _seo(document: dict, errors: dict) -> dict:
    image = document.get("shareImageUrl") or ""
    alt = document.get("shareImageAlt") or ""
    if not isinstance(image, str):
        image = ""
    image = image.strip()
    if image:
        image = _link_value(image, "shareImageUrl", errors)
        alt = _text(alt, "shareImageAlt", errors, 140)
    elif alt:
        _err(errors, "shareImageAlt", "Add an image before alt text, or clear the alt text.")
    return {
        "title": _text(document.get("title"), "title", errors, 70),
        "description": _text(document.get("description"), "description", errors, 160),
        "shareImageUrl": image,
        "shareImageAlt": alt if image else "",
    }


def _curated_listing_keys(raw, path: str, errors: dict) -> list[str]:
    """Normalize pinned MLS® / listing keys (max 50). Accepts list or comma text."""
    import re

    parts: list[str] = []
    if raw in (None, ""):
        return []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str):
                parts.extend(re.split(r"[\s,;]+", entry))
    elif isinstance(raw, str):
        parts.extend(re.split(r"[\s,;]+", raw))
    else:
        _err(errors, path, "Pinned listings must be a list of MLS® numbers.")
        return []

    seen: set[str] = set()
    keys: list[str] = []
    key_re = re.compile(r"^[A-Z0-9][A-Z0-9._-]{2,39}$", re.I)
    for part in parts:
        key = part.strip().upper()
        key = re.sub(r"^MLS®?\s*", "", key, flags=re.I).lstrip("#").strip()
        if not key or key in seen:
            continue
        if not key_re.fullmatch(key):
            _err(errors, path, f'"{part.strip()}" does not look like an MLS® number.')
            continue
        seen.add(key)
        keys.append(key)
        if len(keys) > 50:
            _err(errors, path, "Pin at most 50 MLS® numbers.")
            return keys[:50]
    return keys


def _curated(document: dict, errors: dict) -> dict:
    """Keyword / curated listing searches edited in Studio."""
    import re

    raw_pages = document.get("pages")
    if raw_pages is None:
        raw_pages = []
    if not isinstance(raw_pages, list):
        _err(errors, "pages", "Pages must be a list.")
        return {"pages": []}
    if len(raw_pages) > 80:
        _err(errors, "pages", "Keep this to 80 searches or fewer.")

    cleaned_pages: list[dict] = []
    seen_slugs: set[str] = set()
    for index, item in enumerate(raw_pages):
        path = f"pages.{index}"
        if not isinstance(item, dict):
            _err(errors, path, "Each search must be an object.")
            continue
        slug = _text(item.get("slug"), f"{path}.slug", errors, 80)
        if slug and not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
            _err(errors, f"{path}.slug", "Use lowercase letters, numbers, and hyphens only.")
        if slug in seen_slugs:
            _err(errors, f"{path}.slug", "Each slug must be unique.")
        if slug:
            seen_slugs.add(slug)

        group = item.get("group")
        if group not in CURATED_GROUPS:
            _err(errors, f"{path}.group", "Pick a group.")
            group = "Deals"

        query_raw = item.get("query") if isinstance(item.get("query"), dict) else {}
        query = _curated_query(query_raw, f"{path}.query", errors)
        enabled = item.get("enabled")
        if not isinstance(enabled, bool):
            enabled = True

        # Pinned MLS® / listing keys; resultMode says whether they replace or
        # lead the filter results on the public /homes page.
        listing_keys = _curated_listing_keys(
            item.get("listingKeys", item.get("listing_keys")),
            f"{path}.listingKeys",
            errors,
        )
        result_mode = item.get("resultMode")
        if result_mode is not None and result_mode not in CURATED_RESULT_MODES:
            _err(errors, f"{path}.resultMode", "Pick how this search chooses its homes.")
            result_mode = None
        if result_mode in ("pins", "both") and not listing_keys:
            _err(errors, f"{path}.listingKeys", "Add at least one MLS® number, or switch to Filter search.")
        if result_mode == "filter":
            listing_keys = []

        page_out = {
            "slug": slug,
            "label": _text(item.get("label"), f"{path}.label", errors, 60),
            "h1": _text(item.get("h1"), f"{path}.h1", errors, 100),
            "description": _text(item.get("description"), f"{path}.description", errors, 240),
            "group": group,
            "query": query,
            "enabled": enabled,
        }
        if listing_keys:
            page_out["listingKeys"] = listing_keys
        if result_mode:
            page_out["resultMode"] = result_mode
        cleaned_pages.append(page_out)
    return {"pages": cleaned_pages}


# Whole-number filters a keyword page may carry (same names as the frontend
# ListingQuery). Option membership (basement, ownership, ...) is checked in
# lib/site/validate.ts; here we only keep the shape safe.
CURATED_INT_KEYS = (
    "priceMin",
    "priceMax",
    "bedsMin",
    "bedsPlusMin",
    "bathsMin",
    "sqftMin",
    "sqftMax",
    "lotSizeMin",
    "lotSizeMax",
    "yearBuiltMin",
    "yearBuiltMax",
    "garagesMin",
    "storiesMin",
    "storiesMax",
    "feeMin",
    "feeMax",
    "soldWithinDays",
    "occupancyYearMin",
    "occupancyYearMax",
    "preconPropertyId",
)
CURATED_TEXT_KEYS = {
    # Free-text search box: address, city, postal code or MLS number.
    "search": 120,
    "buildingType": 40,
    "ownership": 40,
    "basement": 20,
    "neighbourhood": 80,
    "developerName": 80,
    "builderName": 80,
    "salesStage": 40,
}
CURATED_BOOL_KEYS = ("openHouse", "livestream", "hasParking", "hasLocker")
# Multi-choice MLS chips (values as in lib/search/mlsFilters.ts).
CURATED_CHOICE_LIST_KEYS = {
    "unitFloors": {"1-5", "6-10", "11-20", "21-30", "31+", "ph"},
    "units": {"2", "3", "4", "5+"},
    "lotAcres": {"0-1", "1-5", "5-10", "10-50", "50+"},
    # House storeys chips (lib/search/mlsFilters.ts STOREY_OPTIONS).
    "storeys": {"1", "1.5", "2", "2.5", "3+", "split"},
}
# The listings panel's "Sort by" (lib/types/domain.ts LISTING_SORTS); "newest"
# is the default and is not stored.
CURATED_SORTS = {"price-asc", "price-desc", "beds-desc", "sqft-desc"}
CURATED_DATE_KEYS = ("soldFrom", "soldTo")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_POSTAL_RE = re.compile(r"^[A-Za-z]\d[A-Za-z](?: ?\d[A-Za-z]\d)?$")


def _curated_query(query: dict, path: str, errors: dict) -> dict:
    status = query.get("status")
    status_text = ""
    if status is not None and status != "":
        status_text = _text(status, f"{path}.status", errors, 40, required=False)

    transaction = query.get("transaction")
    if transaction in (None, ""):
        transaction_out = None
    elif transaction in CURATED_TRANSACTIONS:
        transaction_out = transaction
    else:
        _err(errors, f"{path}.transaction", "Choose a transaction type.")
        transaction_out = None

    type_value = query.get("type")
    if type_value in (None, ""):
        type_out = None
    elif type_value in CURATED_TYPES:
        type_out = type_value
    else:
        _err(errors, f"{path}.type", "Pick a property type.")
        type_out = None

    home_types_raw = query.get("homeTypes")
    if isinstance(home_types_raw, str):
        home_types_raw = home_types_raw.split(",")
    home_types: list[str] = []
    if isinstance(home_types_raw, list):
        for value in home_types_raw:
            text = value.strip() if isinstance(value, str) else ""
            if not text:
                continue
            # A group ("detached") or a property type from the database
            # ("other.Modular Home"), whose name keeps its case.
            key = text.lower() if text.lower() in CURATED_HOME_TYPES else parse_home_type(text)
            if key is None:
                _err(errors, f"{path}.homeTypes", "Pick one of the listed home types.")
                continue
            if key not in home_types:
                home_types.append(key)
    elif home_types_raw not in (None, ""):
        _err(errors, f"{path}.homeTypes", "Home types must be a list.")

    def _opt_int(key: str, minimum: int = 0) -> int | None:
        value = query.get(key)
        if value in (None, ""):
            return None
        try:
            number = int(value)
        except (TypeError, ValueError):
            _err(errors, f"{path}.{key}", "Enter a whole number.")
            return None
        if number < minimum:
            _err(errors, f"{path}.{key}", f"Must be at least {minimum}.")
            return None
        return number

    keywords_raw = query.get("keywords")
    keywords: list[str] = []
    if isinstance(keywords_raw, list):
        for i, word in enumerate(keywords_raw):
            if not isinstance(word, str):
                _err(errors, f"{path}.keywords.{i}", "Enter text.")
                continue
            cleaned = " ".join(word.split())
            if not cleaned:
                continue
            if len(cleaned) > 80:
                _err(errors, f"{path}.keywords.{i}", "Keep each keyword to 80 characters or fewer.")
            keywords.append(cleaned)
        if len(keywords) > 20:
            _err(errors, f"{path}.keywords", "Use at most 20 keyword phrases.")
            keywords = keywords[:20]
    elif keywords_raw not in (None, ""):
        _err(errors, f"{path}.keywords", "Keywords must be a list.")

    postal_raw = query.get("postalCodes")
    if isinstance(postal_raw, str):
        postal_raw = postal_raw.split(",")
    postal_codes: list[str] = []
    if isinstance(postal_raw, list):
        for code in postal_raw:
            cleaned = " ".join(code.split()).upper() if isinstance(code, str) else ""
            if not cleaned:
                continue
            if not _POSTAL_RE.match(cleaned):
                _err(errors, f"{path}.postalCodes", f"Invalid postal code: {cleaned[:10]}")
                continue
            if cleaned not in postal_codes:
                postal_codes.append(cleaned)
        if len(postal_codes) > 20:
            _err(errors, f"{path}.postalCodes", "Use at most 20 postal codes.")
            postal_codes = postal_codes[:20]
    elif postal_raw not in (None, ""):
        _err(errors, f"{path}.postalCodes", "Postal codes must be a list.")

    city = query.get("city")
    city_out = _text(city, f"{path}.city", errors, 400, required=False) if city not in (None, "") else None
    # Search region key (lib/constants/areas.ts, e.g. "peel"); cities narrow it.
    area = query.get("area")
    area_out = None
    if area not in (None, ""):
        if isinstance(area, str) and re.fullmatch(r"[a-z][a-z-]{1,39}", area.strip()):
            area_out = area.strip()
        else:
            _err(errors, f"{path}.area", "Pick a region.")

    out: dict = {}
    if status_text:
        out["status"] = status_text
    if transaction_out:
        out["transaction"] = transaction_out
    if type_out:
        out["type"] = type_out
    if home_types:
        out["homeTypes"] = home_types
    for key in CURATED_INT_KEYS:
        number = _opt_int(key)
        if number is not None:
            out[key] = number
    if city_out:
        out["city"] = city_out
    if area_out:
        out["area"] = area_out
    for key, max_len in CURATED_TEXT_KEYS.items():
        value = query.get(key)
        if value in (None, ""):
            continue
        text = _text(value, f"{path}.{key}", errors, max_len, required=False)
        if text:
            out[key] = text
    listed_since = query.get("listedSince")
    if listed_since not in (None, ""):
        if isinstance(listed_since, str) and _DATE_RE.match(listed_since):
            out["listedSince"] = listed_since
        else:
            _err(errors, f"{path}.listedSince", "Use a YYYY-MM-DD date.")
    for key in CURATED_DATE_KEYS:
        value = query.get(key)
        if value in (None, ""):
            continue
        if isinstance(value, str) and _DATE_RE.match(value):
            out[key] = value
        else:
            _err(errors, f"{path}.{key}", "Use a YYYY-MM-DD date.")
    if out.get("soldFrom") and out.get("soldTo") and out["soldFrom"] > out["soldTo"]:
        _err(errors, f"{path}.soldTo", "Pick a date after From.")
    for key, allowed in CURATED_CHOICE_LIST_KEYS.items():
        raw = query.get(key)
        if raw in (None, "", []):
            continue
        items = raw if isinstance(raw, list) else [raw]
        values: list[str] = []
        for item in items:
            if not isinstance(item, str) or item not in allowed:
                _err(errors, f"{path}.{key}", "Pick one of the listed options.")
                break
            if item not in values:
                values.append(item)
        else:
            out[key] = values
    if postal_codes:
        out["postalCodes"] = postal_codes
    if keywords:
        out["keywords"] = keywords
    for key in CURATED_BOOL_KEYS:
        if query.get(key) is True:
            out[key] = True
    sort = query.get("sort")
    if sort not in (None, "", "newest", "relevance"):
        if isinstance(sort, str) and sort in CURATED_SORTS:
            out["sort"] = sort
        else:
            _err(errors, f"{path}.sort", "Pick one of the listed options.")
    # Open house and livestream are either/or on the public page.
    if out.get("livestream"):
        out.pop("openHouse", None)
    return out
