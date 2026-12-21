"""Decision 127 — a query naming a place this GCS holds no record of is refused
(468, or 307 with a referral) before anything is scored; plus the one place-
name normalization decisions 127 and 129 share.

The HTTP cases install the REAL forward scorer (src/engine/scoring.score)
rather than scoring_stubs.perfect, unlike the rest of tests/conformance. That
is deliberate and narrow: several cases here assert that a query the place
test lets through "still matches" — decision 80's "Lincoln" for Bismarck, a
typo like "Manden" — and with a stub scoring every record 100 that assertion
would hold whether or not the place test existed. Under the real scorer it
holds only if the query clears GCS_MIN_MATCH_SCORE on its merits, which is
the behaviour decision 127 promises to leave alone. field_stats is reset to
unmeasured (every factor 1.0) so the scores do not depend on whatever another
test module loaded.

The fixture data is the lab child ESInet in miniature: Bismarck, Mandan and
Lincoln, in Burleigh and Morton counties, and nothing in Cass County — the
shape that produced the defect.
"""

from __future__ import annotations

import os

import pytest
from starlette.testclient import TestClient

from src.engine import places, scoring
from src.engine.models import CivicAddress
from src.engine.places import PlaceNames, is_known, unknown_place
from src.engine.scoring import normalize_place
from src.gis import field_stats
from src.gis.records import RCLRecord, SSAPRecord
from tests.conformance import scoring_stubs
from tests.conformance.test_admission import presence, tuple_

os.environ.setdefault("GCS_AMBIGUITY_TOLERANCE_M", "150.0")

GEOCODE = "/Gcs/v1/Geocode"
GEOCODE_ENH = "/Gcs/v1/GeocodeEnhanced"

LON, LAT = -100.883898, 46.828121


# ---------------------------------------------------------------------------
# normalize_place — the shared normalization (decisions 127, 129)
# ---------------------------------------------------------------------------

def test_every_spelling_of_a_county_with_or_without_its_suffix_normalizes_to_one_value():
    """Decision 129's reason for existing: the suffix every county name shares
    must not decide a comparison, so whether the caller typed it — or typed it
    in capitals, or with doubled spacing — cannot matter."""
    forms = ["Cass County", "cass", "CASS  COUNTY", "Cass", " cass county "]
    assert {normalize_place(f, county=True) for f in forms} == {"cass"}


def test_spacing_and_case_variants_the_provisioned_data_itself_disagrees_on_compare_equal():
    """The parent release spells LaMoure County one way on its centerlines and
    another on its address points. A normalization that kept internal spacing
    or case would make the data disagree with itself."""
    forms = ["LaMoure", "Lamoure", "La Moure", "LA MOURE"]
    assert {normalize_place(f) for f in forms} == {"lamoure"}
    assert normalize_place("LaMoure County", county=True) == "lamoure"


def test_punctuation_is_dropped_but_digits_are_kept():
    assert normalize_place("St. Anthony") == normalize_place("St Anthony") == "stanthony"
    assert normalize_place("Township 139-80") == "township13980"


def test_the_county_suffix_is_stripped_only_for_a2_and_only_when_trailing():
    """A community can legitimately contain the word ("County Line") and is
    never stripped; for A2 only a TRAILING "county" is the shared suffix."""
    assert normalize_place("Cass County") == "casscounty"
    assert normalize_place("County Line", county=True) == "countyline"


def test_a_bare_county_is_not_erased_to_nothing():
    """Stripping the suffix exists to remove what every value shares, not to
    turn a value the caller supplied into one they did not."""
    assert normalize_place("County", county=True) == "county"


def test_absence_stays_absence():
    """None is "no opinion" (decision 61's sparseness posture) and must stay
    distinguishable from a value."""
    assert normalize_place(None) is None
    assert normalize_place(None, county=True) is None
    assert normalize_place(" ., ") == ""


# ---------------------------------------------------------------------------
# PlaceNames — what one load holds (decision 127 item 2)
# ---------------------------------------------------------------------------

def _ssap(fid=1, **kwargs) -> SSAPRecord:
    kwargs.setdefault("NGUID", f"{{SSAP-{fid}}}")
    kwargs.setdefault("geometry_wkt", f"POINT ({LON} {LAT})")
    kwargs.setdefault("Country", "US")
    kwargs.setdefault("A1", "ND")
    kwargs.setdefault("A2", "Burleigh County")
    kwargs.setdefault("A3", "Bismarck")
    kwargs.setdefault("Post_Comm", "Bismarck")
    kwargs.setdefault("St_Name", "4th")
    kwargs.setdefault("St_PreDir", "North")
    kwargs.setdefault("St_PosTyp", "Street")
    kwargs.setdefault("Add_Number", 1717)
    return SSAPRecord(fid=fid, **kwargs)


def _rcl(fid=9, **kwargs) -> RCLRecord:
    kwargs.setdefault("NGUID", f"{{RCL-{fid}}}")
    kwargs.setdefault(
        "geometry_wkt",
        f"LINESTRING ({LON - 0.004} {LAT - 0.0005}, {LON + 0.004} {LAT - 0.0005})",
    )
    kwargs.setdefault("St_Name", "4th")
    kwargs.setdefault("St_PosTyp", "Street")
    kwargs.setdefault("St_PosDir", "Northeast")
    kwargs.setdefault("A2_L", "Morton County")
    kwargs.setdefault("A2_R", "Morton County")
    kwargs.setdefault("A3_L", "Mandan")
    kwargs.setdefault("A3_R", "Mandan")
    kwargs.setdefault("PostComm_L", "Mandan")
    kwargs.setdefault("PostComm_R", "Mandan")
    kwargs.setdefault("FromAddr_L", 1700)
    kwargs.setdefault("ToAddr_L", 1798)
    kwargs.setdefault("Parity_L", "E")
    kwargs.setdefault("FromAddr_R", 1701)
    kwargs.setdefault("ToAddr_R", 1799)
    kwargs.setdefault("Parity_R", "O")
    return RCLRecord(fid=fid, **kwargs)


def _child_like_records():
    """Bismarck and Lincoln address points (Burleigh), a Mandan centerline
    (Morton). No Cass County, no Fargo — the lab child's shape."""
    ssap = [
        _ssap(1),
        _ssap(2, NGUID="{SSAP-lincoln}", A3="Lincoln", Post_Comm="Bismarck",
              St_Name="Lincoln", St_PreDir=None, St_PosTyp="Road", Add_Number=110),
    ]
    rcl = [_rcl(9)]
    return ssap, rcl


def test_held_names_come_from_both_layers_and_both_sides_normalized():
    ssap = [_ssap(1, A4="Apple Valley")]
    rcl = [_rcl(9, A2_L="Morton County", A2_R="Oliver County",
                A3_L=None, A3_R="Mandan", A4_L="Harmon", PostComm_L="Saint Anthony")]
    names = PlaceNames.build(ssap, rcl)
    assert names.counties == frozenset({"burleigh", "morton", "oliver"})
    assert {"bismarck", "applevalley", "mandan", "harmon", "saintanthony"} <= names.communities


def test_a5_and_msagcomm_are_not_held_names():
    """Decision 127 item 1 — the community arm reads what the scorer reads
    (decision 76's cascade). A name that exists only as A5 or MSAGComm is a
    name the scorer would never compare, so it cannot vouch for a query."""
    names = PlaceNames.build(
        [_ssap(1, A3=None, Post_Comm=None, A5="Hidden Hamlet", MSAGComm="MSAG ONLY")],
        [],
    )
    assert "hiddenhamlet" not in names.communities
    assert "msagonly" not in names.communities


def test_the_snapshot_carries_its_own_place_names():
    """Decision 127 item 2 / decision 125 — built by build_snapshot, so a test
    that installs records gets their names with no second step to forget."""
    from src.gis import provisioning

    snap = provisioning.build_snapshot(*_child_like_records())
    assert "burleigh" in snap.places.counties
    assert "fargo" not in snap.places.communities


# ---------------------------------------------------------------------------
# The membership test and the rule (decision 127 items 1 and 3)
# ---------------------------------------------------------------------------

NAMES = PlaceNames.build(*_child_like_records())


def test_a_single_edit_typo_of_a_held_name_is_known():
    """Decision 127 measured 0-3.1% typo rejects at 0.75. These are the two
    typos the Soundex-AND alternative rejected outright, which is why that
    alternative lost — "Burleih" and "Manden" change a consonant's code."""
    assert is_known("Manden", NAMES.communities)
    assert is_known("Burleih", NAMES.counties, county=True)
    assert is_known("Bismack", NAMES.communities)


def test_no_soundex_collision_is_enough_on_its_own():
    """Decision 127 item 3 — "No Soundex." The Bug 1 names are absent outright;
    under _community_qualifies' pairwise OR, "Cass County" passed via the
    shared suffix against Mountrail County. Normalized, with edit similarity
    alone, neither has any held lookalike."""
    assert not is_known("Fargo", NAMES.communities)
    assert not is_known("Cass County", NAMES.counties, county=True)


def test_the_floor_is_the_measured_value_and_is_inclusive():
    """0.75 is decision 127's measured value, and "reaches" in its wording
    means at-or-above: one edit over four characters is exactly 0.75 and is
    known; two edits over four (0.50) is not."""
    assert places._PLACE_KNOWN_MIN_EDIT_SIM == 0.75
    held = frozenset({"abcd"})
    assert is_known("abcx", held)
    assert not is_known("abxy", held)


def test_an_unknown_county_alone_is_refused():
    reason = unknown_place(CivicAddress(A2="Cass County"), NAMES)
    assert reason is not None and "A2" in reason


def test_an_unknown_community_alone_is_refused():
    reason = unknown_place(CivicAddress(A3="Fargo"), NAMES)
    assert reason is not None and "Fargo" in reason


def test_one_held_community_among_several_supplied_passes_the_arm():
    """Decision 127 item 1 — "passes if ANY supplied community value is
    known": an unrecognised township as A3 beside a recognised postal
    community is a place this GCS holds."""
    assert unknown_place(CivicAddress(A3="Unheardof Township", Post_Comm="Bismarck"), NAMES) is None


def test_an_arm_whose_held_set_is_empty_never_fires():
    """Decision 127 item 2 — data provisioning no county names at all cannot be
    said to lack the caller's county; refusing would turn a provisioning gap
    into an outage."""
    no_counties = PlaceNames.build([_ssap(1, A2=None)], [])
    assert no_counties.counties == frozenset()
    assert unknown_place(CivicAddress(A2="Cass County", A3="Bismarck"), no_counties) is None
    assert unknown_place(CivicAddress(A2="Cass County", A3="Fargo"), PlaceNames()) is None


def test_a_query_naming_no_place_is_unaffected():
    assert unknown_place(CivicAddress(St_Name="4th", Add_Number=1717), NAMES) is None


def test_a1_country_a5_and_msagcomm_are_never_checked():
    """Decision 127 item 1 — A1/Country stay as decision 82 left them, and the
    scorer does not read A5 or MSAGComm."""
    query = CivicAddress(Country="CA", A1="MN", A5="Nowhere", MSAGComm="NOWHERE", A3="Bismarck")
    assert unknown_place(query, NAMES) is None


# ---------------------------------------------------------------------------
# End to end — 468 / 307 on both interfaces, and what still answers
# ---------------------------------------------------------------------------

class _FakeNtpClient:
    is_healthy = True
    offset = 0.0

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None


def _client_for(monkeypatch, ssap, rcl):
    from src import server
    from src.gis import provisioning

    field_stats.recompute([], [])
    scoring_stubs.install(monkeypatch, forward=scoring.score)
    monkeypatch.setattr(server, "NtpClient", lambda **kwargs: _FakeNtpClient())
    monkeypatch.setenv("GCS_GPKG_PATH", "")
    monkeypatch.setattr(provisioning, "_snapshot", provisioning.build_snapshot(ssap, rcl))
    return TestClient(server.app)


@pytest.fixture()
def child(monkeypatch):
    with _client_for(monkeypatch, *_child_like_records()) as c:
        yield c


def _civic(**elements) -> str:
    inner = "".join(f"<ca:{k}>{v}</ca:{k}>" for k, v in elements.items() if v is not None)
    return ('<ca:civicAddress xmlns:ca="urn:ietf:params:xml:ns:pidf:geopriv10:civicAddr">'
            f"{inner}</ca:civicAddress>")


FARGO = dict(country="US", A1="ND", RD="4th", STS="Street", POD="North", HNO="1717")


@pytest.mark.parametrize("named", [
    {"A3": "Fargo", "A2": "Cass County"},
    {"A3": "Fargo"},
    {"A2": "Cass County"},
], ids=["A3+A2", "A3-only", "A2-only"])
@pytest.mark.parametrize("path", [GEOCODE, GEOCODE_ENH], ids=["strict", "enhanced"])
def test_a_fargo_query_against_data_holding_no_fargo_returns_468(child, path, named):
    """The Session 21 defect, every way the caller might have named the place.
    Before decision 127 each of these answered 200 with a Bismarck point —
    the house number and street matched, and A2/Community could only lower
    the score, not refuse it. The body is decision 114's fixed reason, so this
    path stays indistinguishable from every other §6.4 path."""
    resp = child.post(path, content=presence(tuple_(_civic(**FARGO, **named))))
    from src.api.status import _NO_RESULT_REASON

    assert resp.status_code == 468
    assert resp.json() == {"reason": _NO_RESULT_REASON}


@pytest.mark.parametrize("path", [GEOCODE, GEOCODE_ENH], ids=["strict", "enhanced"])
def test_the_refusal_becomes_a_307_where_a_referral_is_configured(child, monkeypatch, path):
    """§3.6.2 — the refusal is a conversion failure like any other, so the
    configured referral travels on it. Not a special case: decision 127 reuses
    the empty-candidate path precisely so this falls out."""
    from src import runtime_state

    monkeypatch.setattr(runtime_state, "_referral_uri", "https://gcs2.example.com/Gcs/v1")
    resp = child.post(
        path,
        content=presence(tuple_(_civic(**FARGO, A3="Fargo", A2="Cass County"))),
        follow_redirects=False,
    )
    assert resp.status_code == 307
    assert resp.headers["location"] == "https://gcs2.example.com/Gcs/v1"


@pytest.mark.parametrize("named", [
    {"A3": "Manden", "A2": "Morton County"},
    {"A3": "Mandan", "A2": "Morton"},
], ids=["community-typo", "bare-county"])
def test_a_typo_or_bare_county_for_a_held_place_still_answers(child, named):
    """The cost side of decision 127's measurement: a misspelling within 0.75
    of a held name is not refused, and a bare county name is the same county
    (decision 129's normalization, shared)."""
    civic = _civic(country="US", A1="ND", RD="4th", STS="Street", POD="Northeast",
                   HNO="1702", **named)
    resp = child.post(GEOCODE_ENH, content=presence(tuple_(civic)))
    assert resp.status_code == 200, resp.text


def test_a_county_typo_for_a_held_county_still_answers(child):
    civic = _civic(country="US", A1="ND", A2="Burleih County", A3="Bismarck",
                   RD="4th", STS="Street", PRD="North", HNO="1717")
    resp = child.post(GEOCODE, content=presence(tuple_(civic)))
    assert resp.status_code == 200, resp.text


def test_a_held_but_wrong_town_is_still_served_as_decision_80_requires(child):
    """Decision 80's caller — "Lincoln" for an address actually in Bismarck —
    names a place the data DOES hold, so decision 127 does not touch them: the
    Community term is capped and the true match still clears the floor."""
    civic = _civic(country="US", A1="ND", A2="Burleigh County", A3="Lincoln",
                   RD="4th", STS="Street", PRD="North", HNO="1717")
    resp = child.post(GEOCODE_ENH, content=presence(tuple_(civic)))
    assert resp.status_code == 200, resp.text
    top = resp.json()["candidates"][0]
    assert "Bismarck" in top["pidfLo"]
    assert top["matchScoreBreakdown"]["Community"] <= 15.0


def test_an_unknown_a3_beside_a_held_postal_community_is_not_refused(child):
    civic = _civic(country="US", A1="ND", A3="Unheardof Township", PCN="Bismarck",
                   RD="4th", STS="Street", PRD="North", HNO="1717")
    resp = child.post(GEOCODE, content=presence(tuple_(civic)))
    assert resp.status_code == 200, resp.text


def test_a_query_a2_is_not_refused_when_the_data_holds_no_county_at_all(monkeypatch):
    """The empty-arm rule end to end: data with no A2 anywhere answers a query
    that names a county, exactly as it did before decision 127."""
    ssap = [_ssap(1, A2=None)]
    with _client_for(monkeypatch, ssap, []) as c:
        civic = _civic(country="US", A1="ND", A2="Cass County", A3="Bismarck",
                       RD="4th", STS="Street", PRD="North", HNO="1717")
        resp = c.post(GEOCODE, content=presence(tuple_(civic)))
    assert resp.status_code == 200, resp.text


def test_a_query_naming_no_place_still_answers(child):
    civic = _civic(country="US", A1="ND", RD="4th", STS="Street", PRD="North", HNO="1717")
    resp = child.post(GEOCODE, content=presence(tuple_(civic)))
    assert resp.status_code == 200, resp.text


def test_an_unknown_place_with_no_scorer_injected_is_still_454(monkeypatch):
    """The scorer is resolved before the place test (conversion.geocode), so a
    service that cannot convert at all says so on every query — an unknown
    place must not make a misconfigured service look healthy."""
    from src.engine import scoring_registry

    with _client_for(monkeypatch, *_child_like_records()) as c:
        monkeypatch.setattr(scoring_registry, "_forward", None)
        resp = c.post(GEOCODE, content=presence(tuple_(_civic(**FARGO, A3="Fargo"))))
    assert resp.status_code == 454
