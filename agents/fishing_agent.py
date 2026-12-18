"""Fishing agent: ranks candidate zones with FishingService (front-derived cells only)."""
from __future__ import annotations

from models.state import VoyageState
from services.fishing_service import FishingService

SATELLITE = {"copernicus", "mosdac"}


def make_fishing_agent(service: FishingService):
    def fishing_agent(state: VoyageState) -> dict:
        req = state["request"]
        origin = (req.origin.lat, req.origin.lon) if req.destination is None else None
        result = service.score(state.get("sst_field"), state.get("chl_field"), origin=origin)
        sources = {k: v for k, v in (state.get("field_sources") or {}).items() if k in ("sst", "chl")}
        if sources:
            basis = "satellite" if set(sources.values()) <= SATELLITE else "model"
            for z in result.zones:
                z.basis, z.data_sources = basis, dict(sources)
            if basis == "model" and result.zones:
                result.notes.append("Zones come from forecast-model sea temperature (no satellite chlorophyll); "
                                    "treat them as indicative.")
        return {
            "fishing": result,
            "trace": [f"fishing_agent: {len(result.zones)} zones from {result.candidate_cells} candidate cells"
                      + (f" ({', '.join(f'{k}={v}' for k, v in sorted(sources.items()))})" if sources else "")],
        }

    return fishing_agent
