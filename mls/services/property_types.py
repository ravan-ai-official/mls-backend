"""The property types a search offers: the board's own, straight from the rows.

``board_property_type`` is what TRREB calls a listing ("Condo Apartment",
"Modular Home"). The Home type dropdown lists every value the listings have,
so a type the board adds tomorrow appears by itself. A picked type travels in
the ``home_type`` param as ``"<group>.<board type>"`` ("other.Modular Home");
the plain groups ("detached", "condo") keep working for saved searches and
older links. The group only decides which extra filters a type has.

Listings with no board type (not on TRREB) get the closest one from their
building type and ``home_type``, by rules that never overlap: each listing has
exactly one type, so an option's count is the number of homes it returns.
"""
from __future__ import annotations

from functools import lru_cache

from django.db.models import Case, CharField, F, Q, Value, When

from mls.services.listing_classify import HOME_TYPES, classify_home_type

SEPARATOR = "."
OTHER = "Other"

# Board types whose words alone would put them in the wrong group.
_GROUPS = {
    "common element condo": "condo",
    "leasehold condo": "condo",
    "phased condo": "condo",
    "rural residential": "detached",
    "cottage": "detached",
    "locker": "other",
    "other": "other",
}

# Not whole houses or apartments. Their building is often a detached house, so
# the plain groups would otherwise return a basement unit or a room under it.
_NOT_A_HOUSE = (
    "Modular Home", "MobileTrailer", "Lower Level", "Upper Level", "Room", "Shared Room", "Timeshare", "Locker",
)

_NO_BOARD_TYPE = Q(board_property_type__isnull=True) | Q(board_property_type="")
_MODULAR = Q(structure_type__icontains="modular")
_MOBILE = Q(structure_type__icontains="mobile")
_CONDO_OWNED = Q(common_interest__istartswith="condo")


def _by_structure(home_type: str, named: dict[str, str], rest: str) -> dict[str, Q]:
    """``named``: building-type word -> type; ``rest`` is every other one."""
    base = Q(home_type=home_type)
    out: dict[str, Q] = {}
    taken = Q()
    for word, label in named.items():
        match = Q(structure_type__icontains=word)
        out[label] = base & match & ~taken if taken else base & match
        taken |= match
    out[rest] = base & ~taken
    return out


_FACTORY_BUILT = _MODULAR | _MOBILE
_HOUSE_LIKE = ("detached", "semi", "other")
# Type for a listing with no board type. Mutually exclusive.
_FALLBACK: dict[str, Q] = {
    "Modular Home": Q(home_type__in=_HOUSE_LIKE) & _MODULAR,
    "MobileTrailer": Q(home_type__in=_HOUSE_LIKE) & _MOBILE & ~_MODULAR,
    "Detached": Q(home_type="detached") & ~_FACTORY_BUILT,
    "Semi-Detached": Q(home_type="semi") & ~_FACTORY_BUILT,
    "Condo Townhouse": Q(home_type="townhouse") & _CONDO_OWNED,
    "Att/Row/Townhouse": Q(home_type="townhouse") & ~_CONDO_OWNED,
    "Condo Apartment": Q(home_type="condo"),
    "Vacant Land": Q(home_type="land"),
    **_by_structure(
        "multiplex", {"duplex": "Duplex", "triplex": "Triplex", "fourplex": "Fourplex"}, "Multiplex"
    ),
    **_by_structure("commercial", {"office": "Office", "retail": "Commercial Retail"}, "Commercial"),
    OTHER: (Q(home_type="other") & ~_FACTORY_BUILT) | Q(home_type__isnull=True),
}


@lru_cache(maxsize=512)
def group_of_label(label: str) -> str:
    """The home-type group of a board type, known or new."""
    key = " ".join(label.lower().split())
    return _GROUPS.get(key) or classify_home_type(property_sub_type=key)


def token_for(label: str) -> str:
    return f"{group_of_label(label)}{SEPARATOR}{label}"


def parse_home_type(raw) -> str | None:
    """A ``home_type`` value as a plain group or a full type; None if neither."""
    text = str(raw or "").strip()
    if text.lower() in HOME_TYPES:
        return text.lower()
    group, separator, label = text.partition(SEPARATOR)
    label = label.strip()
    if not separator or group.strip().lower() not in HOME_TYPES or not label or len(label) > 100:
        return None
    return token_for(label)


def group_of(home_type: str) -> str:
    return home_type.partition(SEPARATOR)[0]


def label_q(label: str) -> Q:
    """Listings of one property type."""
    q = Q(board_property_type=label)
    fallback = _FALLBACK.get(label)
    return q | (_NO_BOARD_TYPE & fallback) if fallback is not None else q


def labels_q(home_types) -> Q:
    q = Q()
    for value in home_types:
        label = value.partition(SEPARATOR)[2]
        if label:
            q |= label_q(label)
    return q


def label_expression() -> Case:
    """Each listing's property type, by the same rules as ``label_q``."""
    return Case(
        When(board_property_type__gt="", then=F("board_property_type")),
        *(When(q, then=Value(label)) for label, q in _FALLBACK.items()),
        default=Value(OTHER),
        output_field=CharField(),
    )


def group_q(group: str) -> Q:
    """Listings of a plain group, by what they are rather than their building."""
    q = Q(home_type=group)
    if group == "commercial":
        return q
    part = Q(board_property_type__in=_NOT_A_HOUSE)
    if group == "other":
        return q | (part & ~Q(home_type="commercial"))
    return q & ~part


def group_of_row(home_type: str | None, label: str) -> str | None:
    """``group_q`` for one row."""
    if home_type and home_type != "commercial" and label in _NOT_A_HOUSE:
        return "other"
    return home_type


def type_options(rows) -> list[dict]:
    """Dropdown options from ``{property_label, n}`` rows, most homes first."""
    counts: dict[str, int] = {}
    for row in rows:
        label = row["property_label"]
        # A comma separates values in the param, so such a type could not be picked.
        if label and "," not in label:
            counts[label] = counts.get(label, 0) + row["n"]
    return [
        {"value": token_for(label), "label": label, "group": group_of_label(label), "count": n}
        for label, n in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
