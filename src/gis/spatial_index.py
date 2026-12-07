"""Degree-space R-tree pre-filter ahead of §10's exact geodesic search.

WHY THIS EXISTS (decision 125)

§10.1's one pass used to be literal: every reverse request parsed the WKT of
every SiteStructureAddressPoint and every RoadCenterLine in the deployment and
measured a true geodesic distance to each — for a centerline, two geodesic
solves per vertex leg — before §10.2's radius discarded all but a handful.
Against the statewide data (78,237 SSAP, 19,703 RCL) that was 6.6 s a request
for a 250 m answer, CPU-bound inside an `async def` handler, so the worker's
event loop served nothing else meanwhile. Forward geocoding never paid this:
decision 69's house-number gate rejects nearly every record before geometry
is touched.

§10.2 sanctions exactly this repair and nothing more: "A degree-space bounding
box remains available as an index pre-filter ahead of exact distance
computation — an optimisation, not a unit." The radius is still measured in
geodesic metres by src/reverse/search.py, unchanged; this module only decides
which records that measurement is worth running on.

THE BOX NEVER EXCLUDES A RECORD THE EXACT TEST WOULD ADMIT

A pre-filter that is merely "usually right" would turn §10.2's radius into a
second, unstated one, so the box is derived to be a provable superset:

  * Latitude. A geodesic is never shorter than the meridian arc between the
    latitudes of its ends, and a degree of meridian is at least 110,574 m
    (the equator, where meridional curvature is tightest). Dividing the
    radius by 110,000 m over-reaches that bound.

  * Longitude. Every point on a geodesic of length <= r from the origin is
    itself within r, so lies between the box's latitude limits; along any
    such path a degree of longitude is at least (pi/180)*a*cos(phi_max) >=
    111,319 m * cos(phi_max), phi_max being the box's most poleward
    latitude. Dividing by 111,000 m * cos(phi_max) over-reaches that.

  * Centerlines. search.py admits a centerline when the geodesic distance to
    a point on one of its legs, interpolated linearly in lon/lat, is within
    the radius. That point lies inside the segment's own envelope, and inside
    the box, so the envelope intersects the box: the R-tree's envelope test
    returns every centerline the exact test could admit.

Where the box would reach a pole or cross the antimeridian the bounds above
stop being a rectangle, and the query falls back to every indexed record —
correct, merely unaccelerated, and unreachable for a North Dakota deployment.

Results come back in source-list order, not R-tree order. §10.3's sort is
stable and its last key (NGUID) can tie, so iterating candidates in a
different order could otherwise reorder exact ties between two runs of the
same request.

WHAT IS INDEXED, AND WHAT IS NOT

Only records the search could ever return: an address point with a position
(decision 55), and a single-part centerline (decision 53) with a readable
vertex path. Everything else is held in `flagged` for the once-per-load
discrepancy pass (src/app/lifecycle.py, decision 125) — a record with no
geometry has nowhere to sit in a spatial index, which is the reason that pass
exists rather than a side effect of it.

GisRecord construction (WKT parse, flag assessment) moves from per-request to
per-load here as well. The objects are frozen dataclasses over immutable
Shapely geometries, so one instance is safely shared by every request that
reads the snapshot holding it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

import numpy as np
from shapely import STRtree, box

from src.engine import geometry
from src.engine.models import GisRecord, RclGisRecord, SsapGisRecord
from src.gis.records import RCLRecord, SSAPRecord

#: Lower bounds on metres per degree; see the module docstring. Rounded DOWN
#: from 110,574 and 111,319 so the box over-reaches rather than under-reaches.
_MIN_M_PER_DEG_LAT = 110_000.0
_MIN_M_PER_DEG_LON_AT_EQUATOR = 111_000.0

#: Beyond this the box stops being a usable rectangle; query everything.
_POLAR_LIMIT_DEG = 89.0


@dataclass(frozen=True, slots=True)
class RclEntry:
    """A searchable centerline with its vertex path already extracted."""

    record: RclGisRecord
    vertices: tuple[geometry.Vertex, ...]


@dataclass(frozen=True)
class ReverseIndex:
    """Searchable records of both layers, an R-tree over each, and the
    records left out of both."""

    ssap: tuple[SsapGisRecord, ...]
    rcl: tuple[RclEntry, ...]
    #: Every record carrying any DataQualityFlag, searchable or not, tagged
    #: with its layer ("SSAP" / "RCL") for the load-time filing pass.
    flagged: tuple[tuple[str, GisRecord], ...]
    _ssap_tree: Optional[STRtree]
    _rcl_tree: Optional[STRtree]

    @classmethod
    def build(
        cls, ssap: Iterable[SSAPRecord], rcl: Iterable[RCLRecord]
    ) -> "ReverseIndex":
        flagged: list[tuple[str, GisRecord]] = []

        points: list[SsapGisRecord] = []
        for record in ssap:
            gis = SsapGisRecord.from_record(record)
            if gis.flags:
                flagged.append(("SSAP", gis))
            if gis.is_located and gis.position is not None:
                points.append(gis)

        lines: list[RclEntry] = []
        for record in rcl:
            gis = RclGisRecord.from_record(record)
            if gis.flags:
                flagged.append(("RCL", gis))
            if not gis.is_located or gis.is_multipart:
                continue
            try:
                vertices = geometry.vertices_of(gis.geometry)
            except ValueError:
                continue
            lines.append(RclEntry(record=gis, vertices=tuple(vertices)))

        return cls(
            ssap=tuple(points),
            rcl=tuple(lines),
            flagged=tuple(flagged),
            _ssap_tree=STRtree([g.geometry for g in points]) if points else None,
            _rcl_tree=STRtree([e.record.geometry for e in lines]) if lines else None,
        )

    def ssap_near(
        self, lon: float, lat: float, radius_m: float
    ) -> list[SsapGisRecord]:
        """Address points that MAY lie within `radius_m`, in source order.
        A superset: search.py still applies the exact geodesic test."""
        return [self.ssap[i] for i in _query(self._ssap_tree, len(self.ssap), lon, lat, radius_m)]

    def rcl_near(self, lon: float, lat: float, radius_m: float) -> list[RclEntry]:
        """Centerlines whose envelope MAY come within `radius_m`, in source
        order. A superset, as ssap_near."""
        return [self.rcl[i] for i in _query(self._rcl_tree, len(self.rcl), lon, lat, radius_m)]


def _query(
    tree: Optional[STRtree], size: int, lon: float, lat: float, radius_m: float
) -> Sequence[int]:
    if tree is None:
        return ()
    window = degree_box(lon, lat, radius_m)
    if window is None:
        return range(size)
    return np.sort(tree.query(box(*window))).tolist()


def degree_box(
    lon: float, lat: float, radius_m: float
) -> Optional[tuple[float, float, float, float]]:
    """(min_lon, min_lat, max_lon, max_lat) containing every point within
    `radius_m` geodesic metres of (lon, lat), or None where no such rectangle
    exists in lon/lat (pole, antimeridian). See the module docstring for the
    derivation."""
    dlat = radius_m / _MIN_M_PER_DEG_LAT
    phi_max = abs(lat) + dlat
    if phi_max >= _POLAR_LIMIT_DEG:
        return None
    dlon = radius_m / (_MIN_M_PER_DEG_LON_AT_EQUATOR * math.cos(math.radians(phi_max)))
    if lon - dlon < -180.0 or lon + dlon > 180.0:
        return None
    return (lon - dlon, lat - dlat, lon + dlon, lat + dlat)
