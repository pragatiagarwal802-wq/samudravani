"""Safety verdicts use the worst water the boat can reach, not an average over the data box."""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pytest

from models.schemas import VoyageRisk
from services.area import along, reach_points, worst_in_area
from services.fields import GriddedField
from services.forecast_service import ForecastService
from services.localization_service import LocalizationService
from services.risk_service import RiskService
from tests.test_pipeline import (
    IS_LAND, LAND, LAT, LATS, LON, LONS, PORBANDAR, VERAVAL, FakeProvider, _grid, _obs, run,
)
from models.schemas import PlanStatus, ProviderResult, ProviderStatus
from services.data_service import DataService


def service(tmp_path, name, **grids):
    """One provider whose observations are box averages (as Open-Meteo's are) next to its grids."""
    fields = {"wave_height": np.full(LAT.shape, 1.0), "wind_speed": np.full(LAT.shape, 6.0), **grids}
    units = {"wave_height": "m", "visibility": "km"}
    front = np.tanh((LAT - 21.0) / 0.1)
    weather = ProviderResult(
        provider="openmeteo", status=ProviderStatus.OK,
        observations=_obs("openmeteo", **{k: float(np.mean(v[~IS_LAND])) for k, v in fields.items()}),
        grids={k: _grid(k, units.get(k, "m/s"), v) for k, v in fields.items()})
    ocean = ProviderResult(provider="mosdac", status=ProviderStatus.OK, observations=[],
                           grids={"sst": _grid("sst", "degC", 28.0 + front),
                                  "chl": _grid("chl", "mg/m3", 10 ** (-0.5 + 0.3 * front))})
    return DataService([FakeProvider("openmeteo", weather), FakeProvider("mosdac", ocean)],
                       db_path=str(tmp_path / f"{name}.sqlite"))


def km_from(p):
    return np.hypot((LAT - p.lat) * 111.0, (LON - p.lon) * 111.0 * np.cos(np.deg2rad(p.lat)))


def test_rough_patch_within_reach_is_not_averaged_away(tmp_path):
    waves = np.where((km_from(VERAVAL) > 40) & (km_from(VERAVAL) < 55) & (LON < 70.0), 4.5, 1.0)
    assert np.mean(waves[~IS_LAND]) < 2.5  # the old verdict: SAFE
    plan = run(service(tmp_path, "rough", wave_height=waves), origin=VERAVAL)["plan"]
    assert plan.risk.verdict is VoyageRisk.HIGH_RISK
    assert plan.status is PlanStatus.NOT_RECOMMENDED
    assert plan.risk.triggered[0].value == pytest.approx(4.5)


def test_rough_water_beyond_reach_does_not_stop_the_trip(tmp_path):
    waves = np.where(km_from(VERAVAL) > 80, 4.5, 1.0)
    waves = np.where((LAT < 20.1) & (km_from(VERAVAL) > 80), waves, 1.0)
    assert run(service(tmp_path, "far", wave_height=waves), origin=VERAVAL)["plan"].risk.verdict is VoyageRisk.SAFE


def test_low_visibility_uses_the_minimum(tmp_path):
    vis = np.where(km_from(VERAVAL) < 20, 0.4, 15.0)
    plan = run(service(tmp_path, "fog", visibility=vis), origin=VERAVAL)["plan"]
    assert plan.risk.verdict is VoyageRisk.DO_NOT_VENTURE
    assert any(t.rule_id == "vis_stop" for t in plan.risk.triggered)


def test_port_to_port_checks_the_route(tmp_path):
    near_veraval = np.where(km_from(VERAVAL) < 20, 3.0, 1.0)  # rough only at the far end of the trip
    plan = run(service(tmp_path, "route", wave_height=near_veraval), origin=PORBANDAR, destination=VERAVAL)["plan"]
    assert plan.risk.verdict is VoyageRisk.CAUTION


def test_gusts_can_raise_the_verdict_and_are_translated():
    svc, loc = RiskService(), LocalizationService()
    calm = {"wave_height": 1.0, "wind_speed": 9.0, "visibility": 15.0, "current_speed": 0.3}
    assert svc.assess({**calm, "wind_gust": 12.0}).verdict is VoyageRisk.SAFE
    for gust, verdict in ((16.0, VoyageRisk.CAUTION), (23.0, VoyageRisk.HIGH_RISK), (31.0, VoyageRisk.DO_NOT_VENTURE)):
        a = svc.assess({**calm, "wind_gust": gust})
        assert a.verdict is verdict
        for t in a.triggered:
            for lang in ("hi", "gu"):
                text, ok = loc.translate(t.message, lang)
                assert ok and "Gusts" not in text and "gusts" not in text


def test_wind_and_gusts_are_one_piece_of_evidence():
    assert RiskService().assess({"wind_speed": 5.0, "wind_gust": 8.0}).verdict is VoyageRisk.INSUFFICIENT_DATA


def test_daily_outlook_uses_the_worst_reachable_point():
    def fetch(lats, lons, start, end):
        ts = [t for t in (start + timedelta(hours=h) for h in range(24 * 8)) if t <= end]
        n = (len(lats), len(ts))
        offshore = np.array([abs(la - 20.8) + abs(lo - 70.25) > 0.01 for la, lo in zip(lats, lons)])[:, None]
        const = lambda v: np.full(n, float(v))
        return {"time": ts, "wind_speed": const(6), "wind_from_deg": const(250), "wind_gust": const(9),
                "precipitation": const(0), "visibility": const(15), "wave_height": np.where(offshore, 3.0, 1.0) * np.ones(n),
                "wave_from_deg": const(240), "wave_period": const(7), "current_speed": const(0.4), "sst": const(28)}

    now = datetime(2026, 9, 27, 3)
    port_only = ForecastService(RiskService(), fetch=fetch).forecast(20.8, 70.25, 2, now)
    reach = ForecastService(RiskService(), fetch=fetch,
                            area=lambda la, lo: reach_points(la, lo, 60.0, LAND)).forecast(20.8, 70.25, 2, now)
    assert port_only.days[0].verdict is VoyageRisk.SAFE
    assert reach.days[0].verdict is VoyageRisk.CAUTION and reach.days[0].max_wave_m == 3.0
    assert reach.hours[0].wave_height == 1.0  # the hourly strip still shows the port


def test_area_helpers():
    pts = reach_points(VERAVAL.lat, VERAVAL.lon, 60.0, LAND)
    assert pts[0] == (VERAVAL.lat, VERAVAL.lon) and 3 <= len(pts) <= 9
    assert not any(LAND.is_land(*p) for p in pts)
    track = along([(20.0, 70.0), (21.0, 70.0)], step_km=10)
    assert len(track) == 13 and track[-1] == (21.0, 70.0)
    f = GriddedField(LATS, LONS, np.where(IS_LAND, np.nan, 2.0), "wave_height", "m")
    assert worst_in_area(f, [(20.8, 70.25)], 10.0) == 2.0
    assert worst_in_area(f, [(10.0, 60.0)], 10.0) is None  # nothing there
