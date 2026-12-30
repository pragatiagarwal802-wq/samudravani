"""Risk agent: the worst conditions over the window, anywhere the boat may go, against RiskService rules.

The boat may go anywhere within fishing.max_distance_km of the port or, with a fixed destination,
along the route to it. Provider observations are averages over the whole data box and hide rough
patches, so where a provider also gives a grid, the reachable cells of the grid count instead.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from models.state import VoyageState
from services.area import along, places, worst_in_fields
from services.risk_service import RiskService

ROUTE_CORRIDOR_KM = 15.0
DEFAULT_REACH_KM = 60.0


def make_risk_agent(service: RiskService, config: Optional[Dict[str, Any]] = None, land=None):
    reach_km = float(((config or {}).get("fishing") or {}).get("max_distance_km") or DEFAULT_REACH_KM)

    def area(state: VoyageState):
        req = state["request"]
        origin = (req.origin.lat, req.origin.lon)
        if req.destination is None:
            return [origin], reach_km
        found = [c.route for c in state.get("candidates", []) if c.route.found]
        track = [(w.lat, w.lon) for w in found[0].waypoints] if found else [origin, (req.destination.lat, req.destination.lon)]
        return along(track), ROUTE_CORRIDOR_KM

    def risk_agent(state: VoyageState) -> dict:
        results = list(state.get("ocean_results", [])) + list(state.get("weather_results", []))
        points, radius = area(state)
        worst = worst_in_fields(state.get("hazard_fields") or {}, points, radius, land=land)
        readings = service.worst_case_readings(results, covered=set(worst))
        for name, w in worst.items():
            known = [readings[name]] if readings.get(name) is not None else []
            readings[name] = (min if name in service.low_is_bad else max)([w.value] + known)
        origin = (state["request"].origin.lat, state["request"].origin.lon)
        where = places(worst, origin, reach_km if state["request"].destination is None else None)
        assessment = service.assess(readings, places=where)
        return {"risk": assessment, "trace": [f"risk_agent: {assessment.verdict.value} (worst within {radius:.0f} km of "
                                              + ("the port" if state["request"].destination is None else "the route") + ")"]}

    return risk_agent
