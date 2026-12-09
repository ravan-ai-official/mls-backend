"""Shared OData filters for DDF / AMPRE listing catalogue sync."""

# CREA DDF has no PropertyType field — type is carried on PropertySubType
# (observed values include Single Family, Industrial, Agriculture, Retail…).
# Sync everything except agriculture / industrial.
# Note: 'Farm' is NOT a valid DDF PropertySubType enum constant (HTTP 400),
# but the writer still rejects it if a payload somehow carries it.
EXCLUDE_AG_INDUSTRY_CLAUSE = (
    "PropertySubType ne 'Agriculture' "
    "and PropertySubType ne 'Industrial'"
)

# Lowercased PropertySubType values the catalogue sync must not persist.
# Open-house parent repair can still *see* these in DDF; it deletes local
# photo-less stubs instead of leaving empty Active cards on the site.
EXCLUDED_PROPERTY_SUBTYPES = frozenset({
    "agriculture",
    "farm",
    "industrial",
})


def and_filters(*parts: str | None) -> str | None:
    """Join non-empty OData filter fragments with ``and``."""
    bits = [p.strip() for p in parts if p and str(p).strip()]
    if not bits:
        return None
    return " and ".join(bits)
