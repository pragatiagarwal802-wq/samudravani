"""Weather agent: wave and wind data from Open-Meteo (forecast grid), ERA5 (reanalysis grid) and ASCAT
(satellite winds). For each grid the first provider that has it wins, so forecasts take priority."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from agents._common import build_query, grids_to_fields, status_warnings
from models.state import VoyageState
from services.data_service import DataService


HAZARDS = ("wave_height", "wind_speed", "wind_gust", "visibility", "current_speed")


def make_weather_agent(data: DataService):
    def weather_agent(state: VoyageState) -> dict:
        query = build_query(state["request"])
        names = ("openmeteo", "era5", "ascat")
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            results = list(pool.map(lambda name: data.get(name, query), names))
        fields = grids_to_fields(results)
        return {
            "weather_results": results,
            "wave_field": fields.get("wave_height"),
            "wind_speed_field": fields.get("wind_speed"),
            "wind_from_field": fields.get("wind_from_deg"),
            "hazard_fields": {k: fields[k] for k in HAZARDS if k in fields},
            "warnings": status_warnings(results),
            "trace": ["weather_agent: " + ", ".join(f"{r.provider}={r.status.value}" for r in results)
                      + f", grids={sorted(fields)}"],
        }

    return weather_agent
