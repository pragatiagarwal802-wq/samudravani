"""Risk agent: the worst conditions over the window, anywhere the boat may go, against RiskService rules.

The boat may go anywhere within fishing.max_distance_km of the port or, with a fixed destination,
along the route to it. Provider observations are averages over the whole data box, so on their own
they hide rough patches; for each variable the worse of the average and the worst reachable cell counts.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from models.state import VoyageState
from services.area import along, worst_in_area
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
        readings = service.worst_case_readings(results)
        points, radius = area(state)
        for name, field in (state.get("hazard_fields") or {}).items():
            low = name in service.low_is_bad
            worst = worst_in_area(field, points, radius, low_is_bad=low, land=land)
            if worst is not None:
                known = [readings[name]] if readings.get(name) is not None else []
                readings[name] = (min if low else max)([worst] + known)
        assessment = service.assess(readings)
        return {"risk": assessment, "trace": [f"risk_agent: {assessment.verdict.value} (worst within {radius:.0f} km of "
                                              + ("the port" if state["request"].destination is None else "the route") + ")"]}

    return risk_agent
