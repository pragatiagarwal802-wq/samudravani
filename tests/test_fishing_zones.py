"""Fishing zones without satellite credentials: fine Open-Meteo SST, reach-limited peaks, honest answers.

tests/data/openmeteo_sst_veraval_20261218.json is a real Open-Meteo marine response near Veraval
(18 Dec 2026): [requested lat, requested lon, returned lat, returned lon, day-mean SST or null].
"""
from __future__ import annotations

import json
import os
from datetime import datetime

import numpy as np
import pytest

from models.schemas import FishingZone, Location, RiskQuery, TimeWindow
from providers.openmeteo import NATIVE_SST_DEG, OpenMeteoSstProvider
from services.config import load_config
from services.fields import GriddedField
from services.fishing_service import FishingService

HERE = os.path.dirname(os.path.abspath(__file__))
VERAVAL = (20.8, 70.25)
WINDOW = TimeWindow(start=datetime(2026, 12, 18, 6), end=datetime(2026, 12, 19, 6))


@pytest.fixture(autouse=True)
def openmeteo_on(monkeypatch):
    monkeypatch.setenv("OPENMETEO_ENABLED", "1")


def veraval_points():
    with open(os.path.join(HERE, "data", "openmeteo_sst_veraval_20261218.json")) as f:
        return json.load(f)


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self):
        return self._body


class FakeMarine:
    """Answers like the marine API from the recorded Veraval points (unknown cells: null)."""

    def __init__(self, limit_first=0):
        self.calls, self.locations, self.limit_first = 0, 0, limit_first
        self.table = {(round(p[0], 3), round(p[1], 3)): p for p in veraval_points()}

    def get(self, url, params, timeout):
        self.calls += 1
        if self.limit_first:
            self.limit_first -= 1
            return FakeResponse(429, {"error": True, "reason": "Minutely API request limit exceeded."})
        lats = [float(x) for x in params["latitude"].split(",")]
        lons = [float(x) for x in params["longitude"].split(",")]
        self.locations += len(lats)
        rows = []
        for la, lo in zip(lats, lons):
            p = self.table.get((round(la, 3), round(lo, 3)), [la, lo, la, lo, None])
            times = [f"2026-12-18T{h:02d}:00" for h in range(24)] + [f"2026-12-19T{h:02d}:00" for h in range(24)]
            rows.append({"latitude": p[2], "longitude": p[3],
                         "hourly": {"time": times, "sea_surface_temperature": [p[4]] * len(times)}})
        return FakeResponse(200, rows)


def query():
    return RiskQuery(location=Location(lat=VERAVAL[0], lon=VERAVAL[1], name="Veraval"), window=WINDOW)


def test_provider_uses_native_grid_and_drops_land():
    fake = FakeMarine()
    result = OpenMeteoSstProvider(session=fake).fetch(query())
    assert result.status.value == "OK", result.message
    grid = GriddedField.from_payload(result.grids["sst"])
    assert np.allclose(np.diff(grid.lat), NATIVE_SST_DEG, atol=1e-3)
    # 21.125, 70.2083 is inland; Open-Meteo snapped it to another cell and returned 25.13 degC
    assert np.isnan(grid.nearest(21.125, 70.2083))
    # an open-sea cell keeps its value
    assert abs(grid.nearest(20.5417, 70.7083) - 26.358) < 1e-6
    # nothing is reported on land
    from services.routing_service import load_geojson_land_mask
    land = load_geojson_land_mask(os.path.join(HERE, "..", "data", "land_west_india.geojson"))
    for i, la in enumerate(grid.lat):
        for j, lo in enumerate(grid.lon):
            if np.isfinite(grid.values[i, j]):
                assert not land.is_land(la, lo)


def test_provider_memoises_cells_between_requests():
    fake = FakeMarine()
    provider = OpenMeteoSstProvider(session=fake)
    provider.fetch(query())
    first = fake.locations
    assert 0 < first <= 400
    provider.fetch(query())
    assert fake.locations == first  # second refresh within memo time: no new locations


def test_provider_waits_out_rate_limit_once():
    slept = []
    fake = FakeMarine(limit_first=1)
    result = OpenMeteoSstProvider(session=fake, sleep=slept.append).fetch(query())
    assert result.status.value == "OK"
    assert slept == [61]


def test_veraval_front_beyond_range_still_gives_reachable_zone():
    """The front strengthens just past 60 km; the best reachable cell must still be a zone."""
    fake = FakeMarine()
    grid = GriddedField.from_payload(OpenMeteoSstProvider(session=fake).fetch(query()).grids["sst"])
    result = FishingService(load_config()).score(grid, None, origin=VERAVAL)
    assert result.candidate_cells > 0
    assert result.zones, result.notes
    for z in result.zones:
        assert FishingService._km(VERAVAL[0], VERAVAL[1], z.lat, z.lon) <= 60.0
        assert any("SST front" in r for r in z.reasons)


def test_ask_explains_model_basis_and_empty_results():
    from services.ask_service import AskService
    from types import SimpleNamespace

    zone = FishingZone(lat=20.5417, lon=70.7083, score=0.58, components={}, reasons=[], source_cell=[0, 0],
                       basis="model", data_sources={"sst": "openmeteo_sst"})
    status = SimpleNamespace(value="PROCEED")
    with_zone = SimpleNamespace(fishing_zones=[zone], plan=SimpleNamespace(target_zone=None, status=status, caveats=[]))
    svc = AskService(forecast=lambda lat, lon: None, plan=lambda lat, lon, name: with_zone)
    text = svc._fishing(with_zone, "en", "Veraval", VERAVAL)
    assert "forecast sea temperature" in text and "km" in text

    no_front = SimpleNamespace(fishing_zones=[], plan=SimpleNamespace(target_zone=None, status=status,
                                                                     caveats=["Chl-a unavailable; scored from SST only."]))
    assert "no strong front" in svc._fishing(no_front, "en", "Veraval", VERAVAL)
    no_data = SimpleNamespace(fishing_zones=[], plan=SimpleNamespace(
        target_zone=None, status=status, caveats=["No SST or Chl-a field supplied; no zones computed."]))
    assert "not available" in svc._fishing(no_data, "en", "Veraval", VERAVAL)


def test_coast_cells_without_gradient_do_not_block_front_cells():
    """Beside land the gradient is undefined and the score falls back to SST preference (1.0);
    such cells cannot be zones and must not out-rank the front cells next to them.
    Here a 3-cell-wide channel between two coasts: every front cell touches such a cell."""
    lat = np.round(20.0 + np.arange(5) * NATIVE_SST_DEG, 4)
    lon = np.round(70.0 + np.arange(9) * NATIVE_SST_DEG, 4)
    km_per_cell = NATIVE_SST_DEG * 111.0
    values = 26.0 + 0.06 * km_per_cell * np.arange(9)[None, :] * np.ones((5, 1))  # 0.06 degC/km front
    values[0, :] = np.nan
    values[4, :] = np.nan
    field = GriddedField(lat, lon, values, "sst", "degC")
    result = FishingService(load_config()).score(field, None, origin=(float(lat[2]), float(lon[4])))
    assert result.candidate_cells > 0
    assert result.zones


class ShiftedMarine(FakeMarine):
    """Open-Meteo as served on 28 Dec 2026: cell centres at n / 12 instead of (n + 0.5) / 12.
    Any requested point is answered from its nearest cell; SST rises to the east (0.06 degC/km)."""

    def __init__(self, phase=0.0):
        super().__init__()
        self.phase = phase

    def _snap(self, x):
        return (round(x / NATIVE_SST_DEG - self.phase) + self.phase) * NATIVE_SST_DEG

    def get(self, url, params, timeout):
        self.calls += 1
        lats = [float(x) for x in params["latitude"].split(",")]
        lons = [float(x) for x in params["longitude"].split(",")]
        self.locations += len(lats)
        times = [f"2026-12-18T{h:02d}:00" for h in range(24)] + [f"2026-12-19T{h:02d}:00" for h in range(24)]
        rows = []
        for la, lo in zip(lats, lons):
            cla, clo = self._snap(la) + 5e-6, self._snap(lo) + 5e-6  # float32 noise, as in real replies
            rows.append({"latitude": cla, "longitude": clo,
                         "hourly": {"time": times, "sea_surface_temperature": [25.0 + 6.2 * (clo - 70.0)] * len(times)}})
        return FakeResponse(200, rows)


@pytest.mark.parametrize("phase", [0.0, 0.25, 0.5])
def test_provider_follows_the_grid_open_meteo_serves(phase):
    """The served grid moved by half a cell in Dec 2026, which made every sea cell look like land."""
    fake = ShiftedMarine(phase)
    provider = OpenMeteoSstProvider(session=fake)
    result = provider.fetch(query())
    assert result.status.value == "OK", result.message
    grid = GriddedField.from_payload(result.grids["sst"])
    assert np.isfinite(grid.values).sum() > 50
    offsets = (grid.lat / NATIVE_SST_DEG - phase + 0.5) % 1 - 0.5
    assert np.allclose(offsets, 0, atol=0.02)
    zones = FishingService(load_config()).score(grid, None, origin=VERAVAL).zones
    assert zones
    seen = fake.locations
    provider.fetch(query())
    assert fake.locations == seen  # the detected grid is memoised too


def test_provider_redetects_the_grid_after_it_moves():
    fake = ShiftedMarine(0.5)
    provider = OpenMeteoSstProvider(session=fake, memo_hours=6)
    assert provider.fetch(query()).status.value == "OK"
    fake.phase = 0.0
    provider._memo.clear()  # e.g. a new day: cells are requested again, the old grid is still remembered
    moved = provider.fetch(query())
    assert moved.status.value == "OK", moved.message
