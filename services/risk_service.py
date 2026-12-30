"""Deterministic voyage-risk classification from config/risk_config.yaml `voyage_rules`.

verdict = worst triggered rule (BE_ALERT < CAUTION < HIGH_RISK < DO_NOT_VENTURE), SAFE if
none triggered. Missing sensors never count as safe: if nothing triggered and
fewer than missing_data.min_variables_required distinct variables were
evaluated, the verdict is INSUFFICIENT_DATA (gusts and wind
speed count as one). BE_ALERT is not a warning: the trip is fine, but some rougher water is in reach.
A rule with `unless: x` only applies when reading x is missing. A triggered hazard is always
reported, even when data is otherwise thin.
"""
from __future__ import annotations

import operator
from collections import defaultdict
from typing import Any, Collection, Dict, Iterable, List, Mapping, Optional

from models.schemas import ProviderResult, TriggeredRule, VoyageRisk, VoyageRiskAssessment
from services.config import load_config

_OPS = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt}
_RANK = {VoyageRisk.SAFE: 0, VoyageRisk.BE_ALERT: 1, VoyageRisk.CAUTION: 2, VoyageRisk.HIGH_RISK: 3,
         VoyageRisk.DO_NOT_VENTURE: 4}
# readings that are another view of the same measurement, not separate evidence
_SAME = {"wind_gust": "wind_speed", "wave_sustained": "wave_height"}


class RiskService:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        cfg = config or load_config()
        self.rules: List[dict] = cfg["voyage_rules"]
        self.min_vars: int = cfg.get("missing_data", {}).get("min_variables_required", 1)
        self.low_is_bad = {r["variable"] for r in self.rules if r["op"] in ("<", "<=")}
        for r in self.rules:
            if r["op"] not in _OPS:
                raise ValueError(f"rule {r['id']}: unsupported operator {r['op']!r}")
            if VoyageRisk(r["verdict"]) not in _RANK or r["verdict"] == "SAFE":
                raise ValueError(f"rule {r['id']}: verdict must be BE_ALERT, CAUTION, HIGH_RISK or DO_NOT_VENTURE")

    def worst_case_readings(self, results: Iterable[ProviderResult],
                            covered: Collection[str] = ()) -> Dict[str, float]:
        """Collapse provider observations to one value per variable: the worst case
        (min for variables whose rules trigger on low values, else max). For `covered` variables,
        averages from providers that also supply a grid are skipped: the grid was read instead."""
        vals: Dict[str, List[float]] = defaultdict(list)
        for res in results:
            for o in res.observations:
                if o.variable in covered and o.variable in res.grids:
                    continue
                if o.value is not None:
                    vals[o.variable].append(o.value)
        return {k: (min(v) if k in self.low_is_bad else max(v)) for k, v in vals.items()}

    def assess(self, readings: Mapping[str, Optional[float]],
               places: Optional[Mapping[str, str]] = None) -> VoyageRiskAssessment:
        """`places` adds a sentence per variable saying where and when it is worst."""
        wanted = sorted({r["variable"] for r in self.rules} - {"wave_sustained"})
        evaluated = sorted(v for v in wanted if readings.get(v) is not None)
        missing = [v for v in wanted if v not in evaluated]
        n_independent = len({_SAME.get(v, v) for v in evaluated})

        triggered: List[TriggeredRule] = []
        for r in self.rules:
            if r.get("unless") and readings.get(r["unless"]) is not None:
                continue
            val = readings.get(r["variable"])
            if val is not None and _OPS[r["op"]](val, r["threshold"]):
                triggered.append(TriggeredRule(
                    rule_id=r["id"], variable=r["variable"], value=float(val), op=r["op"],
                    threshold=float(r["threshold"]), verdict=VoyageRisk(r["verdict"]),
                    message=" ".join(filter(None, [r["message"].format(value=val, kmh=val * 3.6, threshold=r["threshold"]),
                                                   (places or {}).get(r["variable"])])),
                ))

        # an alert adds nothing once a warning covers the same hazard
        warned = {_SAME.get(t.variable, t.variable) for t in triggered if t.verdict is not VoyageRisk.BE_ALERT}
        triggered = [t for t in triggered if t.verdict is not VoyageRisk.BE_ALERT
                     or _SAME.get(t.variable, t.variable) not in warned]

        if triggered and (n_independent >= self.min_vars
                          or any(t.verdict is not VoyageRisk.BE_ALERT for t in triggered)):
            verdict = max((t.verdict for t in triggered), key=_RANK.__getitem__)
            top = [t for t in triggered if t.verdict == verdict]
            explanation = f"{verdict.value}: " + " ".join(t.message for t in top)
        elif n_independent < self.min_vars:
            verdict = VoyageRisk.INSUFFICIENT_DATA
            explanation = (f"INSUFFICIENT_DATA: only {n_independent} of the required {self.min_vars} "
                           f"variables available (missing: {', '.join(missing)}).")
        else:
            verdict = VoyageRisk.SAFE
            explanation = "SAFE: no rule triggered for " + ", ".join(evaluated) + "."
            if missing:
                explanation += f" Not evaluated (no data): {', '.join(missing)}."
        return VoyageRiskAssessment(verdict=verdict, triggered=triggered, evaluated_variables=evaluated,
                                    missing_variables=missing, explanation=explanation)
