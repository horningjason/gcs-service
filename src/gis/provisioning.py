"""GIS data loading and hot-reload for the two layers STA-006.3 Table 4-1
marks Required for the GCS: SiteStructureAddressPoint and RoadCenterLine.

Backed by i3_fe_core.gis.DatasetCache — GcsDatasetSpec below is the seam that
plugs the GCS GeoPackage into that shared cache/reload engine, exactly as
LVF's LvfDatasetSpec does.

SCOPE OF THIS MODULE

This module owns loading, caching and reload state. It owns no knowledge of
what the columns mean: src/gis/records.py holds the column selection and the
row -> record conversion, and this module calls into it.

Reload success/failure NOTIFICATION is the caller's job via the on_success /
on_failure callbacks passed to watch(), not this module's — same split LVF
uses. This module has no dependency on state notifiers or metrics.

Unlike LVF there is no boundary layer and no coverage derivation: the GCS is
not provisioned with service boundary layers, has no coverage region, and
derives none (spec §3.3, §3.6, decision 4). Decision 127's held place names
(GisSnapshot.places) are not a coverage region either: they are the names the
two address layers already carry, read once per load, with no geometry
attached — see src/engine/places.py.

It also triggers src/gis/field_stats.py's recompute after every (re)load —
the §6.5/§10.6 deployment-discriminative-weight measurement described
there — so a hot GIS reload picks up new field distributions without a
restart.

CACHE SIZE

The first implementation held every source column of every row as a plain
dict, which produced a 128 MB JSON cache against a 45 MB GeoPackage. Two
changes in records.py fixed that at source — explicit column selection and
null omission on serialise. See that module's docstring for the measurements.

ONE SNAPSHOT, PUBLISHED IN ONE ASSIGNMENT (decision 125)

Both layers and the reverse-search index (src/gis/spatial_index.py) live in a
single frozen GisSnapshot, built completely off to the side and then bound to
`_snapshot` in one statement. A request calls snapshot() once and reads
everything from what it got, so it sees all of one load or all of the next,
never a mix.

That was already the intent before the index existed — ssap_records()'s
docstring promised "a consistent snapshot" — but the two layers were rebound
one after the other, and a request reading ssap_records() then rcl_records()
across a reload could pair new address points with old centerlines. Harmless
enough while each list stood alone. Not once an index holds positions into
those lists: new index against old list is the wrong record, or an
IndexError. The single binding closes both.

The cost is a slower reload — GisRecord construction for every record and the
R-tree build move here from the request path — during which requests keep
answering from the previous snapshot and /ready reports 503 as before. Memory
briefly holds both snapshots per worker.

field_stats (src/gis/field_stats.py) is still recomputed into its own module
state rather than carried in the snapshot. It feeds scoring weights, not
record identity, so a request straddling a reload can at worst score one load
with the other's weights — the pre-existing behaviour, left as it was.
"""

from __future__ import annotations

import datetime
import logging
import os
from dataclasses import dataclass
from typing import Any, Callable, Optional

from i3_fe_core.gis import DatasetCache

from src.engine.places import PlaceNames
from src.gis import field_stats as gis_field_stats
from src.gis import records as gis_records
from src.gis.records import RCLRecord, SSAPRecord
from src.gis.spatial_index import ReverseIndex

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# GIS data store (populated at startup)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GisSnapshot:
    """Everything one load produced. Never mutated; replaced whole.

    `places` is decision 127's held place names (src/engine/places.py),
    built here rather than lazily on first request for the same reason the
    index is: a request reads the snapshot once, and the names it is tested
    against must come from the same load as the records it is scored
    against."""

    ssap: list[SSAPRecord]
    rcl: list[RCLRecord]
    index: ReverseIndex
    places: PlaceNames


def build_snapshot(ssap: list[SSAPRecord], rcl: list[RCLRecord]) -> GisSnapshot:
    """Build (but do not publish) a snapshot. Tests install one directly with
    monkeypatch.setattr(provisioning, "_snapshot", build_snapshot(...)), and
    get decision 127's place names with it — there is no second step a test
    could forget, so a test's synthetic records are exactly the names its
    queries are tested against."""
    return GisSnapshot(
        ssap=ssap,
        rcl=rcl,
        index=ReverseIndex.build(ssap, rcl),
        places=PlaceNames.build(ssap, rcl),
    )


_snapshot: GisSnapshot = build_snapshot([], [])

_gis_last_loaded: Optional[datetime.datetime] = None
_cache: Optional[DatasetCache] = None


def _publish(ssap: list[SSAPRecord], rcl: list[RCLRecord]) -> None:
    """Recompute field stats, build the snapshot, then bind it in one step."""
    global _snapshot
    gis_field_stats.recompute(ssap, rcl)
    _snapshot = build_snapshot(ssap, rcl)


def _read_layer(gpkg_path: str, layer_name: str, converter) -> list[Any]:
    """Read one GeoPackage layer into records via `converter`."""
    import geopandas as gpd

    gdf = gpd.read_file(gpkg_path, layer=layer_name, engine="pyogrio")
    geom_col = gdf.geometry.name
    return [converter(row, fid, geom_col) for fid, row in gdf.iterrows()]


class GcsDatasetSpec:
    """DatasetSpec adapter: plugs the GCS GeoPackage layers into
    i3_fe_core.gis.DatasetCache."""

    def __init__(self, gpkg_path: str) -> None:
        self._gpkg_path = gpkg_path

    @property
    def source_path(self) -> str:
        return self._gpkg_path

    @property
    def cache_key(self) -> str:
        return "gcs"

    def populate_from_source(self, now: datetime.datetime) -> None:
        global _gis_last_loaded

        ssap_layer = os.environ.get("GCS_SSAP_LAYER", "SiteStructureAddressPoint")
        rcl_layer = os.environ.get("GCS_RCL_LAYER", "RoadCenterLine")
        # A layer that fails to load keeps its previous contents.
        ssap, rcl = _snapshot.ssap, _snapshot.rcl

        for layer_name, store_name, converter in (
            (ssap_layer, "SSAP", gis_records.row_to_ssap),
            (rcl_layer, "RCL", gis_records.row_to_rcl),
        ):
            try:
                rows = _read_layer(self._gpkg_path, layer_name, converter)
            except Exception as exc:
                # Both layers are Required for the GCS (STA-006.3 Table 4-1),
                # but a missing one is reported rather than fatal: the ladder
                # degrades (no SSAP means no rung 1; no RCL means no rungs 2/3)
                # and /ready gates on the combined count.
                log.warning("Could not load %s layer %r: %s", store_name, layer_name, exc)
                continue
            if store_name == "SSAP":
                ssap = rows
            else:
                rcl = rows
            log.info("Loaded %d %s records from %r", len(rows), store_name, layer_name)

        _publish(ssap, rcl)
        _gis_last_loaded = now

    def populate_from_cache(self, payload: dict, now: datetime.datetime) -> None:
        global _gis_last_loaded
        ssap = [gis_records.dict_to_ssap(d) for d in payload["ssap"]]
        rcl = [gis_records.dict_to_rcl(d) for d in payload["rcl"]]
        _publish(ssap, rcl)
        _gis_last_loaded = now
        log.info("Loaded from cache: %d SSAP, %d RCL", len(ssap), len(rcl))

    def serialize(self) -> dict:
        snap = _snapshot
        return {
            "ssap": [gis_records.ssap_to_dict(r) for r in snap.ssap],
            "rcl": [gis_records.rcl_to_dict(r) for r in snap.rcl],
        }


def load(gpkg_path: str, now: datetime.datetime) -> None:
    """Load GIS data — from the JSON cache when the GeoPackage mtime is
    unchanged, otherwise from the GeoPackage itself."""
    global _cache
    _cache = DatasetCache(
        GcsDatasetSpec(gpkg_path),
        poll_interval_seconds=int(os.environ.get("GCS_GPKG_POLL_INTERVAL_SECONDS", "60")),
    )
    _cache.load(now)


def watch(
    get_now: Callable[[], datetime.datetime],
    on_success: Callable[[], None],
    on_failure: Callable[[Exception], None],
) -> None:
    """Blocking loop (run in a daemon thread): poll the GeoPackage mtime and
    hot-reload on change. No-op if load() has not been called."""
    if _cache is not None:
        _cache.watch(get_now, on_success, on_failure)


def is_reloading() -> bool:
    """True while a hot-reload is in flight. /ready reports 503 on this so the
    load balancer holds traffic off a worker that cannot convert yet
    (spec §3.9.4)."""
    return _cache.is_reloading if _cache is not None else False


def is_loaded() -> bool:
    snap = _snapshot
    return bool(snap.ssap or snap.rcl)


def ssap_count() -> int:
    return len(_snapshot.ssap)


def rcl_count() -> int:
    return len(_snapshot.rcl)


def snapshot() -> GisSnapshot:
    """The current load, whole. A request calls this ONCE and reads every
    layer and the index from the result; see ONE SNAPSHOT in the module
    docstring for why calling ssap_records() and rcl_records() separately is
    not equivalent across a reload."""
    return _snapshot


def ssap_records() -> list[SSAPRecord]:
    """The loaded address points, from the current snapshot. For callers that
    need one layer only; a caller reading both layers uses snapshot()."""
    return _snapshot.ssap


def rcl_records() -> list[RCLRecord]:
    """The loaded centerlines. See ssap_records()."""
    return _snapshot.rcl


def last_loaded() -> Optional[datetime.datetime]:
    return _gis_last_loaded
