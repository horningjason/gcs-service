"""Decision 125 — the degree-space pre-filter (src/gis/spatial_index.py), the
single-binding GIS snapshot (src/gis/provisioning.py), and the load-time
data-quality filing pass (src/app/lifecycle.py).

The property worth defending is that the pre-filter is invisible: §10.2
licenses a degree box only as "an optimisation, not a unit", so the moment it
excludes a record the exact geodesic test would have admitted, the service has
quietly acquired a second, smaller radius nobody configured. The tests below
check that property directly — the box against geodesic circles, and the
indexed search against a brute-force reference — rather than trusting the
derivation in the module docstring.
"""

from __future__ import annotations

import random

import pytest

from src.engine import geometry
from src.engine.models import RclGisRecord, SsapGisRecord
from src.gis import provisioning
from src.gis.records import RCLRecord, SSAPRecord
from src.gis.spatial_index import ReverseIndex, degree_box
from src.reverse import origin as shapes
from src.reverse import search


# ---------------------------------------------------------------------------
# The box is a superset of the geodesic circle
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("lat", [0.0, 25.0, 46.81, 60.0, 75.0, -46.81, 85.0])
@pytest.mark.parametrize("radius_m", [10.0, 250.0, 5_000.0])
def test_every_point_at_the_radius_lies_inside_the_box(lat, radius_m):
    """Walk the geodesic circle itself at fine bearing steps. A box that
    clipped any part of it would make §10.2's radius latitude-dependent —
    exactly the failure §10.2 forbids degree-space radii for."""
    lon = -100.79
    window = degree_box(lon, lat, radius_m)
    assert window is not None
    min_lon, min_lat, max_lon, max_lat = window
    for bearing in range(0, 360, 2):
        plon, plat, _ = geometry.GEOD.fwd(lon, lat, bearing, radius_m)
        assert min_lon <= plon <= max_lon
        assert min_lat <= plat <= max_lat


def test_near_a_pole_the_box_gives_way_to_a_full_scan():
    """Past ~89 degrees a lon/lat rectangle cannot contain the circle at all;
    None tells the index to return everything rather than guess."""
    assert degree_box(0.0, 89.5, 250.0) is None


def test_across_the_antimeridian_the_box_gives_way_to_a_full_scan():
    assert degree_box(179.9999, 0.0, 250.0) is None


# ---------------------------------------------------------------------------
# Indexed search agrees with brute force
# ---------------------------------------------------------------------------

def _brute_force(origin, ssap, rcl, radius_m):
    """The pre-decision-125 pass, reduced to what decides membership and
    measure: every record, exact geodesic tests, no pre-filter."""
    found = []
    for record in ssap:
        gis = SsapGisRecord.from_record(record)
        if gis.position is None:
            continue
        d = geometry.distance_m(origin.longitude, origin.latitude,
                                gis.position.longitude, gis.position.latitude)
        if d <= radius_m:
            found.append((gis.nguid, d))
    for record in rcl:
        gis = RclGisRecord.from_record(record)
        if not gis.is_located or gis.is_multipart:
            continue
        p = geometry.project_onto_path(
            geometry.vertices_of(gis.geometry), origin.longitude, origin.latitude)
        if p.offset_m <= radius_m:
            found.append((gis.nguid, p.offset_m))
    return sorted(found)


def test_the_indexed_search_returns_exactly_what_a_full_scan_returns():
    """Decision 125's whole claim, on synthetic data dense enough that many
    records sit just inside and just outside the radius of each probe."""
    rng = random.Random(125)
    lon0, lat0 = -100.79, 46.81
    ssap = [
        SSAPRecord(fid=i, NGUID=f"{{S-{i}}}",
                   geometry_wkt=f"POINT ({lon0 + rng.uniform(-0.02, 0.02)} "
                                f"{lat0 + rng.uniform(-0.02, 0.02)})")
        for i in range(1500)
    ]
    rcl = []
    for i in range(400):
        x, y = lon0 + rng.uniform(-0.02, 0.02), lat0 + rng.uniform(-0.02, 0.02)
        legs = [(x, y)]
        for _ in range(rng.randint(1, 4)):
            x += rng.uniform(-0.003, 0.003)
            y += rng.uniform(-0.003, 0.003)
            legs.append((x, y))
        rcl.append(RCLRecord(fid=i, NGUID=f"{{R-{i}}}", geometry_wkt=(
            "LINESTRING (" + ", ".join(f"{a} {b}" for a, b in legs) + ")")))
    index = ReverseIndex.build(ssap, rcl)

    for _ in range(60):
        origin = shapes.Point(lon0 + rng.uniform(-0.02, 0.02),
                              lat0 + rng.uniform(-0.02, 0.02)).origin()
        radius = rng.choice([25.0, 120.0, 250.0, 600.0])
        indexed = sorted(
            (h.nguid, h.distance_m)
            for h in search.search(origin, index=index, radius_m=radius)
        )
        assert indexed == _brute_force(origin, ssap, rcl, radius)


def test_results_come_back_in_source_order_so_exact_ties_stay_stable():
    """§10.3's sort is stable and NGUID can tie (two null NGUIDs at the same
    distance). Iterating in R-tree order would let the same request order such
    a tie differently from one load to the next."""
    points = [SSAPRecord(fid=i, NGUID=None, geometry_wkt="POINT (-100.79 46.81)")
              for i in range(20)]
    index = ReverseIndex.build(points, [])
    near = index.ssap_near(-100.79, 46.81, 250.0)
    assert [g.fid for g in near] == list(range(20))


# ---------------------------------------------------------------------------
# What is indexed
# ---------------------------------------------------------------------------

def test_unsearchable_records_are_held_out_of_the_index_but_kept_for_filing():
    """A record with no geometry has nowhere to sit in a spatial index, and a
    multi-part segment has no traversal order (decision 53). Neither could
    ever be a hit; both must still reach the load-time filing pass."""
    index = ReverseIndex.build(
        [SSAPRecord(fid=1, NGUID="{S-1}", geometry_wkt=None)],
        [RCLRecord(fid=2, NGUID="{R-2}", geometry_wkt=(
            "MULTILINESTRING ((-100.80 46.81, -100.79 46.81),"
            " (-100.78 46.81, -100.77 46.81))"))],
    )
    assert index.ssap == () and index.rcl == ()
    assert {(layer, rec.fid) for layer, rec in index.flagged} == {("SSAP", 1), ("RCL", 2)}


def test_a_missing_nguid_is_flagged_and_still_searchable():
    """R3 makes a record ineligible for §10.4's tie-break, not for search."""
    index = ReverseIndex.build(
        [SSAPRecord(fid=1, NGUID=None, geometry_wkt="POINT (-100.79 46.81)")], [])
    assert len(index.ssap) == 1
    assert [rec.fid for _, rec in index.flagged] == [1]


# ---------------------------------------------------------------------------
# The snapshot is replaced whole
# ---------------------------------------------------------------------------

def test_a_request_holding_a_snapshot_is_untouched_by_a_reload(monkeypatch):
    """The reason the index lives inside the snapshot: a request that read
    the old index must also read the old lists, or index positions point at
    the wrong records."""
    monkeypatch.setattr(provisioning.gis_field_stats, "recompute", lambda s, r: None)
    old_point = SSAPRecord(fid=1, NGUID="{OLD}", geometry_wkt="POINT (-100.79 46.81)")
    monkeypatch.setattr(provisioning, "_snapshot",
                        provisioning.build_snapshot([old_point], []))
    held = provisioning.snapshot()

    provisioning._publish(
        [SSAPRecord(fid=9, NGUID="{NEW}", geometry_wkt="POINT (-100.70 46.81)")], [])

    assert held.ssap == [old_point]
    assert [g.nguid for g in held.index.ssap] == ["{OLD}"]
    assert [g.nguid for g in provisioning.snapshot().index.ssap] == ["{NEW}"]


# ---------------------------------------------------------------------------
# Load-time filing (decision 99 as amended by decision 125)
# ---------------------------------------------------------------------------

def _flagged_snapshot(monkeypatch):
    monkeypatch.setattr(provisioning, "_snapshot", provisioning.build_snapshot(
        [SSAPRecord(fid=1, NGUID=None, geometry_wkt="POINT (-100.79 46.81)"),
         SSAPRecord(fid=2, NGUID="{S-2}", geometry_wkt=None),
         SSAPRecord(fid=3, NGUID="{S-3}", geometry_wkt="POINT (-100.79 46.81)")],
        [RCLRecord(fid=4, NGUID="{R-4}", geometry_wkt=(
            "MULTILINESTRING ((-100.80 46.81, -100.79 46.81),"
            " (-100.78 46.81, -100.77 46.81))"))],
    ))


def _patched_fire(monkeypatch, *, leader):
    from src.app import lifecycle
    calls = []
    monkeypatch.setattr(lifecycle, "fire_gis_dr", lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setattr(lifecycle, "is_leader", lambda: leader)
    return lifecycle, calls


def test_the_load_time_pass_files_each_flagged_condition_once(monkeypatch):
    """Same tokens, severities and detail text the per-request call sites
    always filed — a receiving SI sees a different cadence, not a different
    vocabulary. The clean record (fid 3) files nothing."""
    _flagged_snapshot(monkeypatch)
    lifecycle, calls = _patched_fire(monkeypatch, leader=True)

    lifecycle.file_load_time_data_quality_reports()

    filed = sorted((args[0].value, kw["detail"]) for args, kw in calls)
    assert filed == [
        ("BadGeometry", "multi-part segment: no defined traversal order"),
        ("BadGeometry", "no usable geometry"),
        ("OmittedField", "NGUID"),
    ]


def test_only_the_leader_files_load_time_reports(monkeypatch):
    """Every worker loads the same GeoPackage; a non-leader filing too would
    multiply every report by GCS_WORKERS."""
    _flagged_snapshot(monkeypatch)
    lifecycle, calls = _patched_fire(monkeypatch, leader=False)

    lifecycle.file_load_time_data_quality_reports()

    assert calls == []
