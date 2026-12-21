"""Decision 127 — a query naming a place this GCS holds no record of is refused.

WHAT THIS MODULE DECIDES

Whether the administrative place names in a Geocode query — its county (A2)
and its community (any of A3, A4, Post_Comm, the fields decision 76's cascade
reads) — appear anywhere in the data this GCS has been provisioned with. Where
the query names a county the data never mentions, or names community values of
which the data mentions none, conversion.geocode() ends the request with no
candidates, and the existing paths answer 468 (307 where GCS_REFERRAL_URI is
configured, §3.6.2) on BOTH interfaces. Nothing is scored. Spec §15.1 step 4a.

WHY, IN ONE PARAGRAPH

Found from the i3 demo portal against the lab child ESInet (central North
Dakota; no Cass County record at all): "1717 4th Street North, Fargo, Cass
County" returned 200 with a Bismarck address point at confidence 69.3, and
"405 12th Avenue South, Fargo" returned 405 12th Avenue NW, Mandan. Each wrong
answer is exactly what §6.5 is built to produce — house number and street
match, Community is capped at 0.15 (decision 80), A2 is one weighted term of
seven (decision 78) — and decision 86 already showed no per-candidate score can
tell a confused caller's true match from a wrong-town false positive. What
decision 86's case analysis assumed, and an out-of-area query breaks, is that
the caller's true address is somewhere in the provisioned data. When it is
not, whatever ranks first is wrong by construction, and the only evidence of
that is an ABSENCE: the caller named a place the data never mentions. No
candidate can carry that evidence. The data as a whole does, so it is read
there — once per load, into PlaceNames below.

WHAT IT IS NOT

Not a coverage region (§3.1, §3.6, decision 4). Nothing here holds, derives or
exchanges a boundary, and nothing judges which GCS is authoritative. The
refusal is the same 468 as every other conversion failure, with decision 114's
fixed body, so "no such address" and "not my jurisdiction" remain
indistinguishable on the wire. The test reads names from the address layers
the GCS already holds — §3.1's own principle, serving only from the data in
front of it, extended to not substituting a place it holds for one it does not.

Not a candidate-set gate (§6.2). Like decision 119's rung-1 applicability
test, it decides whether this GCS can answer the question at all, not which
records may answer it. §6.2's "the only candidate-set gates are Add_Number and
UnitValue" stands, and decision 82's three comparison classes — which classify
how a query element is compared with a RECORD — are untouched: this compares a
query element with the data as a whole.

THE MEMBERSHIP TEST, AND WHY IT IS NOT _community_qualifies

Both sides are normalized with scoring.normalize_place — the one definition
decision 129 also uses for the A2 term — and a query value is known if it
equals a held name exactly after normalization, or reaches
_PLACE_KNOWN_MIN_EDIT_SIM transposition-aware edit similarity (decision 74's
primitive, scoring._edit_distance) to ANY held name. No Soundex.

scoring._community_qualifies looks like the obvious thing to reuse and is
deliberately not reused. It answers a PAIRWISE question — does this query
value resemble this one candidate's — and its loose Soundex-OR-edit-0.5 is
tuned for that. Asked whether a value resembles ANY of hundreds of names it
almost always finds a lookalike, and the false-accept rate grows with the
size of the set. Decision 127 records the Session 21 measurements in full;
see _PLACE_KNOWN_MIN_EDIT_SIM's own comment for the numbers that chose 0.75.

ONE CONSEQUENCE WORTH KNOWING BEFORE TOUCHING THIS

Held names are built from EVERY loaded record, not only records in force at
the request instant. §3.4's temporal filter is a per-request test on records
and stays one (decision 127 item 2); a place named only by expired records is
still a place this data knows, and refusing it would turn a record's expiry
into a place's disappearance.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from src.engine.models import CivicAddress
from src.engine.scoring import _edit_distance, normalize_place
from src.gis.records import RCLRecord, SSAPRecord

#: Decision 127 — the transposition-aware edit similarity at which a query
#: place name counts as one the data holds, after normalize_place on both
#: sides. MEASURED, NOT TUNED, and not a deployment knob (no .env binding):
#: two GCSs holding the same data should agree about which queries they can
#: answer.
#:
#: Session 21 measurement, against the lab release data 2026-12-20 (child: 13
#: county names, 109 community names; parent: 65 and 1,037). False accepts are
#: out-of-area names — each dataset's names absent from the other — tested
#: against the other's set; false rejects are seeded single-edit typos (one
#: substitution, deletion, insertion or adjacent transposition) of in-area
#: names tested against their own set:
#:
#:   _community_qualifies (Soundex OR edit >= 0.5), unnormalized — 344 of the
#:     parent's 979 out-of-area community names passed the child set (Minot
#:     via Makoti, Williston via Wilton); 51 of 52 parent-only counties passed
#:     via the shared " County" suffix (Cass County ~ Mountrail County at
#:     exactly 0.500); and bare in-area counties were rejected (23 of 65 on
#:     the parent, Cass among them).
#:   Soundex AND edit >= T, normalized — 0-0.2% false accepts, but 54-64% of
#:     typos rejected at T 0.70-0.80, almost all failing Soundex outright: one
#:     changed consonant ("Bismack", "Burleih") changes the code.
#:   Edit >= 0.75 alone, normalized (ADOPTED) — 0.8% of 498 parent-only
#:     communities accepted against the child set; 0 counties under any rule
#:     once normalized; 0-3.1% of typos rejected; no regression fixture value
#:     rejected. The child->parent direction measured 8% on only 25 names, too
#:     small a sample to read much into.
#:
#: The typos were uniform random edits rather than a keyboard model, which
#: overstates first-letter and sound-changing typos — 3.1% is a ceiling, not
#: an estimate. Decision 127 accepts that cost (Costs, item 2): a 468 tells the
#: call-taker to re-enter the address; a confident answer in the wrong town may
#: not be noticed until a unit is en route.
_PLACE_KNOWN_MIN_EDIT_SIM = 0.75

#: The query fields the community arm reads — decision 76's cascade, exactly
#: what the scorer reads (scoring._community_query). A5 and MSAGComm are not
#: here because the scorer does not read them (decision 76); A1 and Country
#: are not here because decision 82 left them as binary weighted terms.
_COMMUNITY_QUERY_FIELDS: tuple[str, ...] = ("A3", "A4", "Post_Comm")


@dataclass(frozen=True)
class PlaceNames:
    """Decision 127 item 2 — the normalized place names one load holds.

    Built once per load by provisioning.build_snapshot() and carried in the
    GisSnapshot beside the layers and the reverse index, so a request that
    reads the snapshot once (decision 125) tests the query against names from
    the same load it will score against — never one load's names with the
    next load's records.

    `counties`: every SSAP A2 and RCL A2_L / A2_R, normalized with
    county=True. `communities`: every SSAP A3, A4, Post_Comm and RCL A3_L/R,
    A4_L/R, PostComm_L/R, normalized without the county strip — the same
    fields, on the record side, that decision 76's cascade resolves Community
    from.

    Stored normalized rather than raw because the membership test compares
    normalized values and nothing else reads these sets; normalizing a
    statewide layer's few thousand distinct names once per load is cheaper
    than doing it per request, and it makes "exact after normalization" a set
    lookup.

    A straddling centerline (one side's A2 naming the neighbouring county)
    puts that neighbour in `counties`. Not compensated for, deliberately
    (decision 127, Costs item 3): the name genuinely is in the data. On the
    lab child that admits Ward, Stark, Kidder and a few others to the A2 arm;
    the community arm still applies wherever a community is supplied.
    """

    counties: frozenset[str] = frozenset()
    communities: frozenset[str] = frozenset()

    @classmethod
    def build(cls, ssap: Iterable[SSAPRecord], rcl: Iterable[RCLRecord]) -> "PlaceNames":
        counties: set[str] = set()
        communities: set[str] = set()

        def add(target: set[str], value: Optional[str], *, county: bool = False) -> None:
            normalized = normalize_place(value, county=county)
            if normalized:
                target.add(normalized)

        for record in ssap:
            add(counties, record.A2, county=True)
            for name in (record.A3, record.A4, record.Post_Comm):
                add(communities, name)
        for record in rcl:
            for s in ("L", "R"):
                add(counties, getattr(record, f"A2_{s}", None), county=True)
                for prefix in ("A3", "A4", "PostComm"):
                    add(communities, getattr(record, f"{prefix}_{s}", None))
        return cls(counties=frozenset(counties), communities=frozenset(communities))


def is_known(value: str, held: frozenset[str], *, county: bool = False) -> bool:
    """Decision 127 item 3 — exact after normalization, or edit similarity at
    or above _PLACE_KNOWN_MIN_EDIT_SIM to ANY held name. No Soundex.

    The length prefilter is an exact bound, not an approximation: OSA
    distance is at least the length difference, so where
    |len(a) - len(b)| > (1 - T) * max(len(a), len(b)) the similarity cannot
    reach T and the DP is skipped. It changes no answer; it keeps the
    unknown-value case — the one that must scan the whole set — affordable
    against a statewide community list of a thousand names.

    A value that normalizes to nothing is treated as known: there is no name
    in it to be absent from the data, and refusing it would refuse a
    punctuation mark. unknown_place() never passes one in, but the contract
    is stated here so it does not depend on the caller.
    """
    normalized = normalize_place(value, county=county)
    if not normalized or normalized in held:
        return True
    floor = _PLACE_KNOWN_MIN_EDIT_SIM
    length = len(normalized)
    for name in held:
        longest = max(length, len(name))
        if abs(length - len(name)) > (1.0 - floor) * longest:
            continue
        if 1.0 - _edit_distance(normalized, name) / longest >= floor:
            return True
    return False


def unknown_place(query: CivicAddress, places: PlaceNames) -> Optional[str]:
    """Decision 127's rule. The reason the query is refused, or None.

    The returned string is for the LOG only — field and value, so an operator
    can see which name was not held. It never reaches the wire: the 468 body
    is decision 114's fixed text, identical on every path, and §6.4's paths
    stay indistinguishable to a consumer.

    The two arms:

    A2 — fires when the query supplies A2 and it is not known.

    Community — fires when the query supplies at least one of A3, A4,
    Post_Comm and NONE of the supplied values is known. "Any known passes"
    rather than "every value must be known" is decision 127 item 1's own
    wording, and for a reason: a caller who gives an unrecognised township as
    A3 alongside a recognised postal community has named a place this GCS
    holds, and refusing them would be decision 127 overreaching into
    decision 80's territory (a held-but-mismatched community is priced by
    the cap, not refused).

    AN ARM WHOSE HELD SET IS EMPTY NEVER FIRES (decision 127 item 2). Data
    that provisions no county names at all cannot be said to lack the
    caller's county; refusing every query that names one would turn a
    provisioning gap into an outage. The same guard keeps an unloaded or
    empty snapshot — startup before the first load, or a test that installs
    no data — from refusing everything, which leaves those paths answering
    exactly as they did before this decision.

    A query naming neither a county nor a community is unaffected. A value
    that normalizes to nothing counts as not supplied.
    """
    if places.counties and query.A2 is not None and normalize_place(query.A2, county=True):
        if not is_known(query.A2, places.counties, county=True):
            return f"A2={query.A2!r} is not a county held in the provisioned data"

    if places.communities:
        supplied = [
            (field, getattr(query, field))
            for field in _COMMUNITY_QUERY_FIELDS
            if getattr(query, field) is not None and normalize_place(getattr(query, field))
        ]
        if supplied and not any(is_known(value, places.communities) for _, value in supplied):
            named = ", ".join(f"{field}={value!r}" for field, value in supplied)
            return f"{named}: no community named is held in the provisioned data"

    return None


__all__ = ["PlaceNames", "is_known", "unknown_place"]
