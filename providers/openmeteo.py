"""Open-Meteo forecast provider: wind, gusts, rain, visibility, waves, currents and SST.

ERA5 is reanalysis published about five days late, so it cannot describe a voyage
window that starts now. Open-Meteo serves hourly forecasts (weather up to 16 days,
marine up to ~8 days, plus recent past days) from national weather models
(ECMWF, NCEP, Meteo-France WAM ...), with no API key.

  weather  https://api.open-meteo.com/v1/forecast
  marine   https://marine-api.open-meteo.com/v1/marine

The free API is for non-commercial use; production/commercial use needs an
Open-Meteo subscription (set OPENMETEO_API_KEY and the customer-* base URLs via
OPENMETEO_WEATHER_URL / OPENMETEO_MARINE_URL).

The provider samples the query box on a regular grid (OPENMETEO_GRID_DEG, default
0.5 deg, close to the wave model's resolution) and returns:
  observations  hourly box means of each variable
  grids         wave_height, wind_speed, wind_gust and current_speed as the per-cell maximum over
                the window and visibility as the minimum, "<name>_at" with the hour it happens, and
                wave_sustained (services/area.py); the risk agent takes the worst reachable cell,
                wind_from_deg as the per-cell vector mean (same shape as ERA5's grids),
                sst as the per-cell mean (a coarse fallback when no satellite SST is configured)
"""
from __future__ import annotations

import os
import warnings
from datetime import datetime
from typing import Dict, List, Optional, Sequence

import numpy as np

from models.schemas import Observation, ProviderResult, ProviderStatus, RiskQuery
from providers._util import to_utc_naive
from providers.base import DataProvider
from services.area import per_cell
from services.fields import GriddedField

WEATHER_VARS = ["wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "precipitation", "visibility"]
MARINE_VARS = ["wave_height", "wave_direction", "wave_period", "ocean_current_velocity", "sea_surface_temperature"]
BATCH = 50           # locations per request; large batches time out
MAX_POINTS = 300     # grid is coarsened beyond this (each location counts against the rate limit)


def _urls():
    return (os.environ.get("OPENMETEO_WEATHER_URL", "https://api.open-meteo.com/v1/forecast"),
            os.environ.get("OPENMETEO_MARINE_URL", "https://marine-api.open-meteo.com/v1/marine"))


def fetch_hourly(lats: Sequence[float], lons: Sequence[float], start: datetime, end: datetime,
                 session=None, timeout: float = 60) -> Dict[str, object]:
    """Hourly series for each (lat, lon) pair, UTC, clipped to [start, end].

    Returns {"time": [datetime...], var: ndarray (n_points, n_hours), ...} using the output
    names and units below. Missing values are NaN.
      wind_speed m/s, wind_from_deg deg, wind_gust m/s, precipitation mm/h, visibility km,
      wave_height m, wave_from_deg deg, wave_period s, current_speed m/s, sst degC
    """
    import requests

    http = session or requests
    weather_url, marine_url = _urls()
    key = os.environ.get("OPENMETEO_API_KEY")
    common = {"timezone": "GMT", "start_date": f"{start:%Y-%m-%d}", "end_date": f"{end:%Y-%m-%d}"}
    if key:
        common["apikey"] = key

    def get(url, variables, extra):
        rows = []
        for i in range(0, len(lats), BATCH):
            params = {**common, **extra, "hourly": ",".join(variables),
                      "latitude": ",".join(f"{x:.4f}" for x in lats[i:i + BATCH]),
                      "longitude": ",".join(f"{x:.4f}" for x in lons[i:i + BATCH])}
            for attempt in (1, 2):  # one retry: the free API occasionally stalls
                try:
                    r = http.get(url, params=params, timeout=timeout)
                    break
                except requests.exceptions.Timeout:
                    if attempt == 2:
                        raise
            if r.status_code != 200:
                raise RuntimeError(f"{url} HTTP {r.status_code}: {r.text[:200]}")
            js = r.json()
            rows += js if isinstance(js, list) else [js]
        return rows

    weather = get(weather_url, WEATHER_VARS, {"wind_speed_unit": "ms"})
    marine = get(marine_url, MARINE_VARS, {"cell_selection": "sea"})

    times = [datetime.fromisoformat(t) for t in weather[0]["hourly"]["time"]]
    keep = [i for i, t in enumerate(times) if start <= t <= end]

    def cube(rows, name, scale=1.0):
        out = np.full((len(rows), len(keep)), np.nan)
        for p, row in enumerate(rows):
            series = row.get("hourly", {}).get(name) or []
            idx = {t: k for k, t in enumerate(row.get("hourly", {}).get("time", []))}
            for c, i in enumerate(keep):
                k = idx.get(weather[0]["hourly"]["time"][i])
                v = series[k] if k is not None and k < len(series) else None
                out[p, c] = np.nan if v is None else float(v) * scale
        return out

    return {
        "time": [times[i] for i in keep],
        "wind_speed": cube(weather, "wind_speed_10m"),
        "wind_from_deg": cube(weather, "wind_direction_10m"),
        "wind_gust": cube(weather, "wind_gusts_10m"),
        "precipitation": cube(weather, "precipitation"),
        "visibility": cube(weather, "visibility", 1 / 1000.0),
        "wave_height": cube(marine, "wave_height"),
        "wave_from_deg": cube(marine, "wave_direction"),
        "wave_period": cube(marine, "wave_period"),
        "current_speed": cube(marine, "ocean_current_velocity", 1 / 3.6),  # km/h -> m/s
        "sst": cube(marine, "sea_surface_temperature"),
    }


def _nanmean(a, axis):
    with warnings.catch_warnings():  # all-NaN slices (e.g. land cells) are expected
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmean(a, axis=axis)


def _nanmax(a, axis):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmax(a, axis=axis)


class OpenMeteoProvider(DataProvider):
    name = "openmeteo"

    # output name -> (observation variable, unit); only these feed the risk agent
    OBS = {
        "wave_height": ("wave_height", "m"),
        "wind_speed": ("wind_speed", "m/s"),
        "wind_gust": ("wind_gust", "m/s"),
        "visibility": ("visibility", "km"),
        "current_speed": ("current_speed", "m/s"),
        "precipitation": ("precipitation", "mm/h"),
        "sst": ("sea_surface_temp", "degC"),
    }

    def __init__(self, half_width: float = 0.5, grid_deg: Optional[float] = None, session=None):
        self.half_width = half_width
        self.grid_deg = float(grid_deg or os.environ.get("OPENMETEO_GRID_DEG", 0.5))
        self._session = session  # test hook

    @staticmethod
    def enabled() -> bool:
        return os.environ.get("OPENMETEO_ENABLED", "1") != "0"

    def health(self) -> dict:
        ok = self.enabled()
        return {"configured": ok, "detail": "public API, no key needed" if ok else "disabled (OPENMETEO_ENABLED=0)"}

    def _axes(self, box):
        step = self.grid_deg
        while True:
            lat = np.round(np.arange(box.south, box.north + 1e-9, step), 4)
            lon = np.round(np.arange(box.west, box.east + 1e-9, step), 4)
            if lat.size * lon.size <= MAX_POINTS:
                break
            step *= 1.5
        if lat.size < 2:
            lat = np.array([box.south, box.north]) if box.north > box.south else np.array([box.south - step, box.south])
        if lon.size < 2:
            lon = np.array([box.west, box.east]) if box.east > box.west else np.array([box.west, box.west + step])
        return lat, lon

    def fetch(self, query: RiskQuery) -> ProviderResult:
        if not self.enabled():
            return ProviderResult(provider=self.name, status=ProviderStatus.NOT_AVAILABLE,
                                  message="Open-Meteo is disabled (OPENMETEO_ENABLED=0).")
        box = query.region(self.half_width)
        start, end = to_utc_naive(query.window.start), to_utc_naive(query.window.end)
        lat, lon = self._axes(box)
        la2, lo2 = np.meshgrid(lat, lon, indexing="ij")
        try:
            data = fetch_hourly(la2.ravel().tolist(), lo2.ravel().tolist(), start, end, session=self._session)
        except Exception as exc:  # network, HTTP and decode failures
            return ProviderResult(provider=self.name, status=ProviderStatus.ERROR, message=f"Open-Meteo request failed: {exc}")
        times: List[datetime] = data["time"]
        if not times:
            return ProviderResult(provider=self.name, status=ProviderStatus.NOT_AVAILABLE,
                                  message="Open-Meteo returned no hours inside the requested window.")

        obs: List[Observation] = []
        for name, (var, unit) in self.OBS.items():
            means = _nanmean(data[name], axis=0)  # box mean per hour
            for t, v in zip(times, means):
                if np.isfinite(v):
                    obs.append(Observation(variable=var, value=float(v), unit=unit, timestamp=t, source=self.name))
        if not obs:
            return ProviderResult(provider=self.name, status=ProviderStatus.NOT_AVAILABLE,
                                  message="Open-Meteo returned no values for the box.")

        shape = (lat.size, lon.size)
        grids = {}
        try:
            wave = _nanmax(data["wave_height"], axis=1).reshape(shape)
            wind = _nanmax(data["wind_speed"], axis=1).reshape(shape)
            rad = np.deg2rad(data["wind_from_deg"])
            from_deg = (np.rad2deg(np.arctan2(_nanmean(np.sin(rad), 1), _nanmean(np.cos(rad), 1))) % 360.0).reshape(shape)
            grids["wave_height"] = GriddedField(lat, lon, wave, "wave_height", "m").to_payload()
            grids["wind_speed"] = GriddedField(lat, lon, wind, "wind_speed", "m/s").to_payload()
            grids["wind_from_deg"] = GriddedField(lat, lon, from_deg, "wind_from_deg", "deg").to_payload()
            units = {"wind_gust": "m/s", "current_speed": "m/s", "visibility": "km", "wave_sustained": "m"}
            for name, vals in per_cell(data, times).items():  # incl. "<name>_at": when the worst hour is
                if name not in grids:
                    grids[name] = GriddedField(lat, lon, vals.reshape(shape), name, units.get(name, "h")).to_payload()
            if np.isfinite(data["sst"]).any():  # coarse fallback for the ocean agent's front detection
                grids["sst"] = GriddedField(lat, lon, _nanmean(data["sst"], 1).reshape(shape), "sst", "degC").to_payload()
        except ValueError:
            grids = {}
        missing = [n for n in ("wave_height", "wind_speed") if not np.isfinite(data[n]).any()]
        return ProviderResult(
            provider=self.name, status=ProviderStatus.PARTIAL if missing else ProviderStatus.OK,
            observations=obs, grids=grids,
            message=(f"no {', '.join(missing)} in the box" if missing else None),
        )


# --- fine SST for front detection ---------------------------------------------------------------

NATIVE_SST_DEG = 1.0 / 12.0  # Open-Meteo marine SST grid spacing (~9 km)
DEFAULT_PHASE = (0.5, 0.5)   # first guess for the cell centres, (n + phase) / 12; the served phase is detected
_SNAP_TOL_DEG = 0.01         # a returned cell farther than this from the requested centre = land point


class _RateLimited(RuntimeError):
    pass


class OpenMeteoSstProvider(DataProvider):
    """Sea-surface temperature on Open-Meteo's native ~9 km marine grid, for the fishing agent.

    The general provider samples every 0.5 deg, which averages SST fronts away (0 candidate
    cells near Veraval). This one requests only `sea_surface_temperature`, at native cell
    centres within `radius_km` of the query location, so fronts survive. It is model SST (no
    chlorophyll), a coarse stand-in for satellite SST, and is only used when Copernicus and
    MOSDAC are not configured.

    Land is excluded twice: points Open-Meteo snaps to another (sea) cell are dropped, and so
    are points inside the land polygons (LAND_POLYGONS_GEOJSON, default data/land_west_india.geojson).
    Open-Meteo has moved this grid by half a cell before (Dec 2026), so the position of the cell
    centres is read from a one-point request instead of assumed, and read again if most sea
    points come back from other cells.
    Each cell's value is memoised per UTC day for `memo_hours` (SST changes slowly), so the
    four home ports share requests and hourly refreshes stay far below the free-tier limits
    (600 locations/minute, 10,000/day). A rate-limit reply is waited out once.
    """

    name = "openmeteo_sst"

    def __init__(self, radius_km: Optional[float] = None, land=None, session=None,
                 memo_hours: float = 6.0, sleep=None, max_points: int = 400):
        self.radius_km = float(radius_km or os.environ.get("OPENMETEO_SST_RADIUS_KM", 75))
        self._land = land
        self._land_loaded = land is not None
        self._session = session
        self.memo_s = memo_hours * 3600.0
        self._memo: Dict[tuple, tuple] = {}  # (lat, lon, day) -> (fetched_at, value or None)
        self._phase: Optional[tuple] = None  # (detected_at, (lat phase, lon phase))
        self._sleep = sleep
        self.max_points = max_points

    def health(self) -> dict:
        ok = OpenMeteoProvider.enabled()
        return {"configured": ok, "detail": "public API, no key needed (model SST, ~9 km)" if ok
                else "disabled (OPENMETEO_ENABLED=0)"}

    def _land_mask(self):
        if not self._land_loaded:
            self._land_loaded = True
            default = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data",
                                   "land_west_india.geojson")
            path = os.environ.get("LAND_POLYGONS_GEOJSON", default)
            if path and os.path.exists(path):
                from services.routing_service import load_geojson_land_mask
                self._land = load_geojson_land_mask(path)
        return self._land

    def _grid_phase(self, lat0: float, lon0: float, start: datetime, end: datetime) -> tuple:
        """Where the served cell centres sit, as fractions of a cell: centre = (n + phase) * step.
        Every reply carries the centre of the cell it came from, so one point is enough (a land
        point is answered from a sea cell of the same grid)."""
        import time

        if self._phase and time.time() - self._phase[0] <= self.memo_s:
            return self._phase[1]
        step = NATIVE_SST_DEG
        qlat, qlon = ((np.floor(x / step) + p) * step for x, p in zip((lat0, lon0), DEFAULT_PHASE))
        row = self._request_patiently([float(qlat)], [float(qlon)], start, end)[0]
        phase = tuple(round(float(row.get(k, q)) / step % 1.0, 2) % 1.0
                      for k, q in (("latitude", qlat), ("longitude", qlon)))
        self._phase = (time.time(), phase)
        return phase

    def _axes(self, box, lat0: float, lon0: float, phase: tuple = DEFAULT_PHASE):
        step = NATIVE_SST_DEG

        def centres(low, high, p):
            return np.round((np.arange(np.ceil(low / step - p), np.floor(high / step - p) + 1) + p) * step, 4)

        lat, lon = centres(box.south, box.north, phase[0]), centres(box.west, box.east, phase[1])
        la2, lo2 = np.meshgrid(lat, lon, indexing="ij")
        dy = (la2 - lat0) * 111.2
        dx = (lo2 - lon0) * 111.2 * np.cos(np.deg2rad(lat0))
        inside = np.hypot(dx, dy) <= self.radius_km
        return lat, lon, inside

    def _request(self, lats: List[float], lons: List[float], start: datetime, end: datetime) -> List[dict]:
        import requests

        http = self._session or requests
        _, marine_url = _urls()
        params = {"hourly": "sea_surface_temperature", "cell_selection": "sea", "timezone": "GMT",
                  "start_date": f"{start:%Y-%m-%d}", "end_date": f"{end:%Y-%m-%d}",
                  "latitude": ",".join(f"{x:.4f}" for x in lats), "longitude": ",".join(f"{x:.4f}" for x in lons)}
        key = os.environ.get("OPENMETEO_API_KEY")
        if key:
            params["apikey"] = key
        r = http.get(marine_url, params=params, timeout=60)
        if r.status_code == 429 or (r.status_code == 400 and "limit" in r.text.lower()):
            raise _RateLimited(r.text[:200])
        if r.status_code != 200:
            raise RuntimeError(f"{marine_url} HTTP {r.status_code}: {r.text[:200]}")
        js = r.json()
        return js if isinstance(js, list) else [js]

    def _request_patiently(self, lats: List[float], lons: List[float], start: datetime, end: datetime) -> List[dict]:
        import time

        try:
            return self._request(lats, lons, start, end)
        except _RateLimited:
            (self._sleep or time.sleep)(61)  # free tier: per-minute location budget
            return self._request(lats, lons, start, end)

    def fetch(self, query: RiskQuery) -> ProviderResult:
        if not OpenMeteoProvider.enabled():
            return ProviderResult(provider=self.name, status=ProviderStatus.NOT_AVAILABLE,
                                  message="Open-Meteo is disabled (OPENMETEO_ENABLED=0).")
        remembered = self._phase is not None
        result, moved = self._fetch_grid(query)
        if moved:
            self._phase = None  # never keep a grid position that did not match
            if remembered:      # the grid moved since it was detected: look again, once
                result, _ = self._fetch_grid(query)
        return result

    def _fetch_grid(self, query: RiskQuery):
        """(result, whether most sea points were answered from other cells, i.e. the grid moved)."""
        import time

        start, end = to_utc_naive(query.window.start), to_utc_naive(query.window.end)
        try:
            phase = self._grid_phase(query.location.lat, query.location.lon, start, end)
        except Exception as exc:
            return ProviderResult(provider=self.name, status=ProviderStatus.ERROR,
                                  message=f"Open-Meteo SST request failed: {exc}"), False
        lat, lon, inside = self._axes(query.region(), query.location.lat, query.location.lon, phase)
        if lat.size < 2 or lon.size < 2 or not inside.any():
            return ProviderResult(provider=self.name, status=ProviderStatus.NOT_AVAILABLE,
                                  message="Query box is smaller than the ~9 km SST grid."), False
        land = self._land_mask()
        values = np.full(inside.shape, np.nan)
        todo = []
        now = time.time()
        for i, j in np.argwhere(inside):
            if land is not None and land.is_land(float(lat[i]), float(lon[j])):
                continue
            hit = self._memo.get((float(lat[i]), float(lon[j]), f"{start:%Y-%m-%d}"))
            if hit and now - hit[0] <= self.memo_s:
                values[i, j] = np.nan if hit[1] is None else hit[1]
            else:
                todo.append((int(i), int(j)))
        todo = todo[: self.max_points]
        n_snapped = 0
        try:
            for b in range(0, len(todo), BATCH):
                chunk = todo[b:b + BATCH]
                lats, lons = [float(lat[i]) for i, _ in chunk], [float(lon[j]) for _, j in chunk]
                rows = self._request_patiently(lats, lons, start, end)
                for (i, j), qlat, qlon, row in zip(chunk, lats, lons, rows):
                    v = None
                    snapped = abs(row.get("latitude", qlat) - qlat) > _SNAP_TOL_DEG or \
                        abs(row.get("longitude", qlon) - qlon) > _SNAP_TOL_DEG
                    n_snapped += snapped
                    hourly = row.get("hourly", {})
                    if not snapped:
                        series = [x for t, x in zip(hourly.get("time", []), hourly.get("sea_surface_temperature") or [])
                                  if x is not None and start <= datetime.fromisoformat(t) <= end]
                        if not series:  # window inside one day but between model hours: use the day
                            series = [x for x in hourly.get("sea_surface_temperature") or [] if x is not None]
                        v = float(np.mean(series)) if series else None
                    self._memo[(float(lat[i]), float(lon[j]), f"{start:%Y-%m-%d}")] = (now, v)
                    values[i, j] = np.nan if v is None else v
        except Exception as exc:
            return ProviderResult(provider=self.name, status=ProviderStatus.ERROR,
                                  message=f"Open-Meteo SST request failed: {exc}"), False
        moved = n_snapped > len(todo) / 2
        n = int(np.isfinite(values).sum())
        if n < 4:
            return ProviderResult(provider=self.name, status=ProviderStatus.NOT_AVAILABLE,
                                  message="Open-Meteo returned too few sea cells for SST fronts."
                                          + (" Its grid did not match the requested points." if moved else "")), moved
        mean = float(np.nanmean(values))
        obs = [Observation(variable="sea_surface_temp", value=mean, unit="degC", timestamp=start, source=self.name)]
        grid = GriddedField(lat, lon, values, "sst", "degC").to_payload()
        return ProviderResult(provider=self.name, status=ProviderStatus.OK, observations=obs, grids={"sst": grid},
                              message=f"model SST on a ~9 km grid, {n} sea cells within {self.radius_km:.0f} km"), moved
