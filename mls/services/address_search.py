"""Address search for the home-valuation form (and anything else that needs it).

People type or paste an address the way they saw it: "84 Dorset Drive,
Brampton, ON L6T 2Y9", "84 dorset dr", "Dorset Drive Brampton". Stored
addresses differ in spelling (Drive / Dr), in what they include (TRREB adds
city, province and postal code; DDF often has the street only) and in order.

So the query is split into the street part (house number and street words),
which must match the stored address, and the locality (city, province,
postal code), which only ranks the results. Every condition is a substring
match on UPPER(unparsed_address), which the trigram index from migration
0088 answers in milliseconds instead of a scan of the whole table.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from django.db.models import Q

# Long and short spellings of street types and directions. A query word in
# either form matches both.
STREET_WORDS = {
    "DRIVE": "DR", "STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "CRESCENT": "CRES",
    "COURT": "CRT", "BOULEVARD": "BLVD", "PLACE": "PL", "CIRCLE": "CIR", "TRAIL": "TRL",
    "LANE": "LN", "PARKWAY": "PKWY", "TERRACE": "TERR", "SQUARE": "SQ", "HEIGHTS": "HTS",
    "GARDENS": "GDNS", "HIGHWAY": "HWY", "SIDEROAD": "SDRD", "CRESCENTS": "CRES",
    "GROVE": "GRV", "POINT": "PT", "MOUNT": "MT", "CIRCUIT": "CRCT",
}
_SHORT_TO_LONG = {short: long for long, short in STREET_WORDS.items()}
# Words that say nothing about which street: directions, province, filler.
_IGNORED = {
    "N", "S", "E", "W", "NORTH", "SOUTH", "EAST", "WEST", "ON", "ONT", "ONTARIO", "CANADA",
    "UNIT", "APT", "SUITE", "STE", "#",
}
_DIRECTIONS = {"N", "S", "E", "W", "NORTH", "SOUTH", "EAST", "WEST"}
_POSTAL = re.compile(r"\b([A-Z]\d[A-Z])\s?(\d[A-Z]\d)?\b")
_NUMBER = re.compile(r"^\d+[A-Z]?$")
_WORD = re.compile(r"[A-Z0-9]+(?:'[A-Z]+)?")
MIN_WORD = 3  # shorter words (other than "Dr", "St", ...) do not narrow the search
MAX_CANDIDATES = 200


@dataclass
class AddressQuery:
    number: str | None = None
    street_words: list[str] = field(default_factory=list)
    locality_words: list[str] = field(default_factory=list)
    directions: set[str] = field(default_factory=set)
    postal: str | None = None

    @property
    def usable(self) -> bool:
        return bool(self.street_words or self.number)


def parse_address(text: str) -> AddressQuery:
    raw = (text or "").upper()
    query = AddressQuery()
    postal = _POSTAL.search(raw)
    if postal and postal.group(2):
        query.postal = postal.group(1) + postal.group(2)
        raw = raw[: postal.start()] + " " + raw[postal.end():]
    street_part, _, locality = raw.partition(",")
    query.directions = {w[0] for w in _WORD.findall(street_part) if w in _DIRECTIONS}
    words = [w for w in _WORD.findall(street_part) if w not in _IGNORED]
    # "5 - 84 Dorset Dr": the house number is the last number before the street words.
    numbers = [i for i, w in enumerate(words) if _NUMBER.match(w)]
    first_word = next((i for i, w in enumerate(words) if not _NUMBER.match(w)), None)
    if numbers:
        before = [i for i in numbers if first_word is None or i < first_word]
        index = before[-1] if before else numbers[0]
        query.number = words[index]
    query.street_words = [w for w in words if not _NUMBER.match(w)]
    query.locality_words = [w for w in _WORD.findall(locality) if w not in _IGNORED and not _NUMBER.match(w)]
    return query


def _word_q(word: str) -> Q | None:
    forms = {word}
    if word in STREET_WORDS:
        forms.add(STREET_WORDS[word])
    if word in _SHORT_TO_LONG:
        forms.add(_SHORT_TO_LONG[word])
    if all(len(f) < MIN_WORD for f in forms) and word not in _SHORT_TO_LONG:
        return None  # "A", "OF": too short to narrow anything
    q = Q()
    for form in forms:
        q |= Q(unparsed_address__icontains=form)
    return q


def _conditions(query: AddressQuery, *, street_words: list[str]) -> Q | None:
    q = Q()
    used = False
    words = list(street_words)
    if query.number and words:
        # "84 DORSET": number and first street word together (precise, indexable).
        # The number must stand alone: "1 YONGE" is not 501 Yonge.
        phrase = f"{query.number} {words[0]}"
        q &= Q(unparsed_address__icontains=phrase)
        q &= Q(unparsed_address__iregex=rf"(^|[^0-9A-Z]){re.escape(phrase)}")
        words = words[1:]
        used = True
    elif query.number:
        q &= Q(street_number__iexact=query.number)
        used = True
    for word in words:
        word_q = _word_q(word)
        if word_q is not None:
            q &= word_q
            used = True
    return q if used else None


def search_addresses(text: str, *, limit: int = 10) -> list:
    """Properties whose address matches ``text``, best first, one per address."""
    from mls.models import Property

    query = parse_address(text)
    if not query.usable:
        return []
    fields = (
        "listing_key", "unparsed_address", "city", "postal_code", "latitude", "longitude",
        "modification_timestamp",
    )
    attempts = [query.street_words]
    if "," not in (text or ""):
        # "Dorset Drive Brampton": the city may be part of the typed words.
        attempts += [query.street_words[:n] for n in range(len(query.street_words) - 1, 0, -1)]
    elif len(query.street_words) > 1:
        attempts.append(query.street_words[:1])
    rows = []
    for words in attempts:
        condition = _conditions(query, street_words=words)
        if condition is None:
            continue
        rows = list(
            Property.objects.filter(condition)
            .only(*fields)
            .order_by("-modification_timestamp")[:MAX_CANDIDATES]
        )
        if rows:
            break
    return _rank(rows, query, limit)


def _norm(value: str | None) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", (value or "").upper()).strip()


def _rank(rows: list, query: AddressQuery, limit: int) -> list:
    locality = set(query.locality_words) | {w for w in query.street_words}

    def score(row) -> tuple:
        postal = _norm(row.postal_code).replace(" ", "")
        city_words = set(_norm(row.city).split())
        words = _norm((row.unparsed_address or "").split(",")[0]).split()
        sides = {w[0] for w in words if w in _DIRECTIONS}
        return (
            bool(query.postal) and postal == query.postal,
            bool(city_words & locality),
            # "10 King": King Street before Kingston Road, and the side of the
            # street asked for before the other one.
            not query.street_words or query.street_words[0] in words,
            not query.directions or (sides == query.directions),
            row.latitude is not None and row.longitude is not None,
        )

    ordered = sorted(rows, key=score, reverse=True)  # stable: newest first within a tie
    seen: set[str] = set()
    out = []
    for row in ordered:
        key = f"{_norm(row.unparsed_address)}|{_norm(row.city)}"
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
        if len(out) >= limit:
            break
    return out
