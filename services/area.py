"""The sea a voyage can reach, and the worst conditions there.

A safety verdict must describe the worst water the boat may meet. Averages over the data box do
not: calm inshore cells hide rough offshore ones. The voyage plan and the 5-day outlook both use
the functions here, on the same grid cells, so the app's screens agree with each other.

Two wave figures are used:
  wave_height     the single worst cell and hour
  wave_sustained  what at least two cells reach for at least SUSTAINED_HOURS hours; one rough cell for
                  one hour is a rough patch, not a rough sea
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

import numpy as np

from services.fields import KM_PER_DEG, GriddedField

LatLon = Tuple[float, float]
SUSTAINED_HOURS = 3
SUSTAINED_CELLS = 2
CELL_DEG = 0.5  # spacing of the forecast cells (providers/openmeteo.py)
LOW_IS_BAD = {"visibility"}
HAZARDS = ("wave_height", "wind_speed", "wind_gust", "visibility", "current_speed")
IST = timezone(timedelta(hours=5, minutes=30))
_EPOCH = datetime(1970, 1, 1)
_COMPASS = ("north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west")


class Worst(NamedTuple):
    value: float
    lat: float
    lon: float
    at: Optional[float]  # hours since 1970-01-01 UTC


# --- one value per cell -----------------------------------------------------------------------

def per_cell(data: Dict[str, np.ndarray], times: Sequence[datetime]) -> Dict[str, np.ndarray]:
    """Hourly (cell, hour) arrays -> per cell: the worst value of each hazard, when it occurs
    ("<name>_at", hours since 1970 UTC) and wave_sustained."""
    hours = np.array([(t - _EPOCH).total_seconds() / 3600.0 for t in times])
    out: Dict[str, np.ndarray] = {}
    for name in HAZARDS:
        a = data.get(name)
        if a is None or a.size == 0 or not np.isfinite(a).any():
            continue
        bad = np.where(np.isfinite(a), -a if name in LOW_IS_BAD else a, -np.inf)
        k = bad.argmax(axis=1)
        some = np.isfinite(a).any(axis=1)
        out[name] = np.where(some, a[np.arange(len(a)), k], np.nan)
        out[name + "_at"] = np.where(some, hours[k], np.nan)
    if "wave_height" in out:
        a = np.where(np.isfinite(data["wave_height"]), data["wave_height"], -np.inf)
        n = np.isfinite(data["wave_height"]).sum(axis=1)
        idx = np.clip(np.minimum(n, SUSTAINED_HOURS) - 1, 0, None)
        third = -np.sort(-a, axis=1)[np.arange(len(a)), idx]
        out["wave_sustained"] = np.where(n > 0, third, np.nan)
    return out


# --- worst over cells ---------------------------------------------------------------------------

def pick(name: str, values, lats, lons, at=None) -> Optional[Worst]:
    """The worst cell for a hazard; for wave_sustained the SUSTAINED_CELLS-th worst."""
    v = np.asarray(values, dtype="float64")
    ok = np.flatnonzero(np.isfinite(v))
    if ok.size == 0:
        return None
    order = ok[np.argsort(v[ok] if name in LOW_IS_BAD else -v[ok], kind="stable")]
    i = order[min(SUSTAINED_CELLS, order.size) - 1] if name == "wave_sustained" else order[0]
    t = None if at is None or not np.isfinite(at[i]) else float(at[i])
    return Worst(float(v[i]), float(lats[i]), float(lons[i]), t)


def _mask(field: GriddedField, points: Sequence[LatLon], radius_km: float, land) -> np.ndarray:
    """Cells any part of which lies within radius_km of a point (cells can be ~50 km wide).
    Cells centred on land are left out unless every cell in the area is."""
    half_lat = abs(float(np.median(np.diff(field.lat)))) / 2
    half_lon = abs(float(np.median(np.diff(field.lon)))) / 2
    area = np.zeros(field.values.shape, dtype=bool)
    for la, lo in points:
        dy = np.maximum(np.abs(field.lat - la) - half_lat, 0.0)[:, None] * KM_PER_DEG
        dx = np.maximum(np.abs(field.lon - lo) - half_lon, 0.0)[None, :] * KM_PER_DEG * math.cos(math.radians(la))
        area |= np.hypot(dy, dx) <= radius_km
    area &= np.isfinite(field.values)
    if land is not None and area.any():
        sea = area.copy()
        for i, j in np.argwhere(area):
            sea[i, j] = not land.is_land(float(field.lat[i]), float(field.lon[j]))
        if sea.any():
            return sea
    return area


def worst_in_fields(fields: Dict[str, GriddedField], points: Sequence[LatLon], radius_km: float,
                    land=None) -> Dict[str, Worst]:
    """Worst reachable value per hazard from gridded per-cell figures (the voyage plan)."""
    out: Dict[str, Worst] = {}
    for name in HAZARDS + ("wave_sustained",):
        f = fields.get(name)
        if f is None or not points:
            continue
        m = _mask(f, points, radius_km, land)
        ii, jj = np.nonzero(m)
        at = fields.get(name + "_at")
        w = pick(name, f.values[m], f.lat[ii], f.lon[jj],
                 at.values[m] if at is not None and at.values.shape == f.values.shape else None)
        if w is not None:
            out[name] = w
    return out


def worst_in_points(data: Dict[str, np.ndarray], times: Sequence[datetime],
                    points: Sequence[LatLon]) -> Dict[str, Worst]:
    """The same from hourly (cell, hour) arrays (the 5-day outlook)."""
    cells = per_cell(data, times)
    lats, lons = [p[0] for p in points], [p[1] for p in points]
    found = {n: pick(n, cells[n], lats, lons, cells.get(n + "_at")) for n in HAZARDS + ("wave_sustained",) if n in cells}
    return {n: w for n, w in found.items() if w is not None}


# --- where to look --------------------------------------------------------------------------------

def reach_cells(lat: float, lon: float, reach_km: float, land=None, search_deg: float = 1.0) -> List[LatLon]:
    """Centres of the sea cells the plan would use for this port: the same grid (query box of
    +/- search_deg snapped to 0.25 deg by DataService, CELL_DEG spacing) and the same area."""
    def axis(x):
        lo, hi = math.floor((x - search_deg) / 0.25) * 0.25, math.ceil((x + search_deg) / 0.25) * 0.25
        return np.arange(lo, hi + 1e-9, CELL_DEG)

    la, lo = axis(lat), axis(lon)
    f = GriddedField(la, lo, np.ones((la.size, lo.size)))
    return [(float(la[i]), float(lo[j])) for i, j in np.argwhere(_mask(f, [(lat, lon)], reach_km, land))]


def along(waypoints: Sequence[LatLon], step_km: float = 10.0) -> List[LatLon]:
    """Points at most step_km apart along a track."""
    out: List[LatLon] = list(waypoints[:1])
    for a, b in zip(waypoints, waypoints[1:]):
        km = _km(a, b)
        n = max(1, math.ceil(km / step_km))
        out += [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(1, n + 1)]
    return out


def _km(a: LatLon, b: LatLon) -> float:
    return math.hypot((b[0] - a[0]) * KM_PER_DEG,
                      (b[1] - a[1]) * KM_PER_DEG * math.cos(math.radians((a[0] + b[0]) / 2)))


def describe(w: Worst, port: LatLon, max_km: Optional[float] = None) -> str:
    """'Worst about 40 km south-west of the port, around 14:00.' (Indian time)"""
    km = _km(port, (w.lat, w.lon))
    if km < 20:
        where = "near the port"
    else:
        dy = w.lat - port[0]
        dx = (w.lon - port[1]) * math.cos(math.radians(port[0]))
        side = _COMPASS[int(round(math.degrees(math.atan2(dx, dy)) / 45.0)) % 8]
        km = min(km, max_km) if max_km else km  # a cell can stretch past the boat's range
        where = f"about {int(round(km / 10.0) * 10)} km {side} of the port"
    if w.at is None:
        return f"Worst {where}."
    t = (_EPOCH + timedelta(hours=w.at)).replace(tzinfo=timezone.utc).astimezone(IST)
    return f"Worst {where}, around {t:%H:%M}."


def places(worst: Dict[str, Worst], port: LatLon, max_km: Optional[float] = None) -> Dict[str, str]:
    """Where and when, per hazard; the sustained-wave rule points at the single worst cell."""
    out = {n: describe(w, port, max_km) for n, w in worst.items()}
    if "wave_height" in out:
        out["wave_sustained"] = out["wave_height"]
    return out
