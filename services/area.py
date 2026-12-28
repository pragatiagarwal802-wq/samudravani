"""Where a voyage can take the boat, and the worst conditions found there.

A safety verdict must describe the worst water the boat may meet. Averages over the data box do
not: calm inshore cells hide rough offshore ones. These helpers pick the sea the boat can reach
and take the worst cell in it.
"""
from __future__ import annotations

import math
from typing import List, Optional, Sequence, Tuple

import numpy as np

from services.fields import KM_PER_DEG, GriddedField

LatLon = Tuple[float, float]


def _cells_within(field: GriddedField, point: LatLon, radius_km: float) -> np.ndarray:
    """Cells any part of which lies within radius_km of the point (cells can be ~50 km wide)."""
    half_lat = abs(float(np.median(np.diff(field.lat)))) / 2
    half_lon = abs(float(np.median(np.diff(field.lon)))) / 2
    dy = np.maximum(np.abs(field.lat - point[0]) - half_lat, 0.0)[:, None] * KM_PER_DEG
    dx = np.maximum(np.abs(field.lon - point[1]) - half_lon, 0.0)[None, :] * KM_PER_DEG * math.cos(math.radians(point[0]))
    return np.hypot(dy, dx) <= radius_km


def worst_in_area(field: Optional[GriddedField], points: Sequence[LatLon], radius_km: float,
                  low_is_bad: bool = False, land=None) -> Optional[float]:
    """Worst value within radius_km of any of the points; None when there is no data there.
    Cells centred on land are ignored unless every cell in the area is."""
    if field is None or not points:
        return None
    area = np.zeros(field.values.shape, dtype=bool)
    for p in points:
        area |= _cells_within(field, p, radius_km)
    area &= np.isfinite(field.values)
    if land is not None and area.any():
        sea = area.copy()
        for i, j in np.argwhere(area):
            sea[i, j] = not land.is_land(float(field.lat[i]), float(field.lon[j]))
        if sea.any():
            area = sea
    if not area.any():
        return None
    vals = field.values[area]
    return float(vals.min() if low_is_bad else vals.max())


def along(waypoints: Sequence[LatLon], step_km: float = 10.0) -> List[LatLon]:
    """Points at most step_km apart along a track."""
    out: List[LatLon] = list(waypoints[:1])
    for a, b in zip(waypoints, waypoints[1:]):
        km = math.hypot((b[0] - a[0]) * KM_PER_DEG,
                        (b[1] - a[1]) * KM_PER_DEG * math.cos(math.radians((a[0] + b[0]) / 2)))
        n = max(1, math.ceil(km / step_km))
        out += [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(1, n + 1)]
    return out


def reach_points(lat: float, lon: float, reach_km: float, land=None, bearings: int = 8) -> List[LatLon]:
    """The port, then sea points around it near the limit of the boat's range."""
    r = 0.85 * reach_km
    pts = [(lat, lon)]
    for k in range(bearings):
        a = 2 * math.pi * k / bearings
        p = (round(lat + r * math.cos(a) / KM_PER_DEG, 4),
             round(lon + r * math.sin(a) / (KM_PER_DEG * math.cos(math.radians(lat))), 4))
        if land is None or not land.is_land(*p):
            pts.append(p)
    return pts
