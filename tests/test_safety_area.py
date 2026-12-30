"""Safety verdicts use the worst water the boat can reach, not an average over the data box."""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pytest

from models.schemas import VoyageRisk
from services.area import along, describe, per_cell, pick, reach_cells, worst_in_fields, Worst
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
    calm = {"wave_height": 1.0, "wind_speed": 8.0, "visibility": 15.0, "current_speed": 0.3}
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
                            reach_km=60.0,
                            area=lambda la, lo: reach_cells(la, lo, 60.0, LAND)).forecast(20.8, 70.25, 2, now)
    assert port_only.days[0].verdict is VoyageRisk.SAFE
    assert reach.days[0].verdict is VoyageRisk.CAUTION and reach.days[0].max_wave_m == 3.0
    assert reach.hours[0].wave_height == 1.0  # the hourly strip still shows the port


def test_area_helpers():
    cells = reach_cells(VERAVAL.lat, VERAVAL.lon, 60.0, LAND)
    assert 3 <= len(cells) <= 9 and not any(LAND.is_land(*p) for p in cells)
    track = along([(20.0, 70.0), (21.0, 70.0)], step_km=10)
    assert len(track) == 13 and track[-1] == (21.0, 70.0)
    f = {"wave_height": GriddedField(LATS, LONS, np.where(IS_LAND, np.nan, 2.0), "wave_height", "m")}
    assert worst_in_fields(f, [(20.8, 70.25)], 10.0)["wave_height"].value == 2.0
    assert worst_in_fields(f, [(10.0, 60.0)], 10.0) == {}  # nothing there


# --- the milder level and the sustained-wave rule --------------------------------------------

HOURS = [datetime(2026, 9, 27) + timedelta(hours=h) for h in range(24)]


def assess(waves):
    """Verdict for hourly waves (cell, hour)."""
    cells = per_cell({"wave_height": waves}, HOURS)
    n = len(waves)
    r = {k: pick(k, cells[k], [20.0] * n, [70.0] * n).value for k in ("wave_height", "wave_sustained")}
    return RiskService().assess({**r, "wind_speed": 5.0, "visibility": 15.0})


def sea(cells, hours, high, low=1.0):
    w = np.full((6, 24), low)
    w[:cells, 5:5 + hours] = high
    return w


@pytest.mark.parametrize("cells, hours, high, verdict", [
    (0, 0, 0.0, "SAFE"),
    (6, 24, 1.9, "SAFE"),
    (1, 1, 2.1, "BE_ALERT"),       # one patch for an hour is mentioned, not warned about
    (1, 24, 3.0, "BE_ALERT"),      # rough all day, but in one cell only
    (6, 2, 3.0, "BE_ALERT"),       # everywhere, but for less than 3 hours
    (2, 3, 2.7, "CAUTION"),        # two cells for three hours
    (1, 1, 4.0, "HIGH_RISK"),      # serious levels still use the single worst spot
    (1, 1, 6.0, "DO_NOT_VENTURE"),
])
def test_wave_levels(cells, hours, high, verdict):
    assert assess(sea(cells, hours, high)).verdict.value == verdict


def test_alert_is_dropped_once_the_same_hazard_is_a_warning():
    a = assess(sea(6, 24, 3.0))
    assert [t.rule_id for t in a.triggered] == ["wave_caution"]
    both = RiskService().assess({"wave_height": 3.0, "wave_sustained": 3.0, "wind_speed": 9.5})
    assert [t.rule_id for t in both.triggered] == ["wave_caution", "wind_alert"]


def test_alert_alone_does_not_hide_missing_data():
    assert RiskService().assess({"wind_speed": 9.5}).verdict is VoyageRisk.INSUFFICIENT_DATA
    assert RiskService().assess({"wind_speed": 11.0}).verdict is VoyageRisk.CAUTION  # a hazard is always reported


def test_alert_plan_is_good_to_go_and_says_where(tmp_path):
    waves = np.where((np.abs(LAT - 20.5) < 0.06) & (np.abs(LON - 69.95) < 0.06), 2.3, 1.0)
    plan = run(service(tmp_path, "alert", wave_height=waves), origin=VERAVAL)["plan"]
    assert plan.risk.verdict is VoyageRisk.BE_ALERT and plan.status is PlanStatus.PROCEED
    msg = plan.risk.triggered[0].message
    assert msg.startswith("Waves up to 2.3 m possible. Worst about") and "south-west of the port" in msg
    for lang in ("hi", "gu"):
        loc = LocalizationService().localize_plan(plan, lang)
        assert loc.untranslated == [] or not any("Waves" in x or "Worst" in x for x in loc.untranslated)
        assert "Worst" not in loc.triggered[0].message and "2.3" in loc.triggered[0].message
        assert "BE_ALERT" in loc.risk_text


def test_place_sentences_translate_in_every_direction():
    loc, port = LocalizationService(), (20.8, 70.25)
    for dla, dlo in ((0.4, 0), (0.4, 0.4), (0, 0.4), (-0.4, 0.4), (-0.4, 0), (-0.4, -0.4), (0, -0.4), (0.4, -0.4), (0, 0)):
        for at in (None, (datetime(2026, 9, 27, 8, 30) - datetime(1970, 1, 1)).total_seconds() / 3600):
            text = describe(Worst(2.0, port[0] + dla, port[1] + dlo, at), port, 60.0)
            assert (at is None) != ("14:00" in text)  # 08:30 UTC is 14:00 in India
            assert all(loc.translate(text, lang)[1] for lang in ("hi", "gu"))
    assert "about 60 km" in describe(Worst(2.0, 20.0, 69.5, None), port, 60.0)  # never past the range


def test_plan_and_outlook_look_at_the_same_cells():
    """Same grid as the Open-Meteo provider builds for the plan's (snapped) query."""
    from agents._common import build_query
    from models.schemas import TimeWindow, VoyageRequest
    from providers.openmeteo import OpenMeteoProvider
    from services.area import _mask

    for port in (VERAVAL, PORBANDAR):
        req = VoyageRequest(origin=port, window=TimeWindow(start=HOURS[0], end=HOURS[-1]), search_radius_deg=1.0)
        holder = type("S", (), {"tile_deg": 0.25})()
        box = DataService._snap(holder, build_query(req)).bbox
        la, lo = OpenMeteoProvider()._axes(box)
        f = GriddedField(la, lo, np.ones((la.size, lo.size)))
        plan_cells = {(la[i], lo[j]) for i, j in np.argwhere(_mask(f, [(port.lat, port.lon)], 60.0, LAND))}
        assert plan_cells == set(reach_cells(port.lat, port.lon, 60.0, LAND))


def test_ask_answer_for_an_alert_day_is_not_a_warning():
    from types import SimpleNamespace
    from services.ask_service import AskService

    msg = "Waves up to 2.3 m possible."
    plan = SimpleNamespace(plan=SimpleNamespace(risk=SimpleNamespace(verdict=VoyageRisk.BE_ALERT, triggered=[SimpleNamespace(message=msg)])),
                           localized={})
    text = AskService(forecast=None, plan=None)._safety(None, plan, "en", "Veraval", 0)
    assert text.startswith("You can go out") and msg in text and "Warning" not in text
