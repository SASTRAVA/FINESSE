from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


KPIStatus = Literal["ON_TRACK", "AT_RISK", "OFF_TRACK", "ACHIEVED", "NOT_SET"]
OutcomeStatus = Literal["ACCEPTED", "REJECTED", "COMPLETED"]


class KPIInput(StrictModel):
    metric_name: str = Field(min_length=1, max_length=120)
    current_value: float
    target_value: float
    unit: str = Field(min_length=1, max_length=40)
    timeframe: str = Field(min_length=1, max_length=80)
    status: KPIStatus

    @model_validator(mode="after")
    def validate_values(self) -> KPIInput:
        if not math.isfinite(self.current_value) or not math.isfinite(self.target_value):
            raise ValueError("KPI values must be finite numbers")
        return self


class EvidencePointer(StrictModel):
    source_type: Literal["kpi", "document"]
    source_id: str = Field(min_length=1, max_length=512)
    source_name: str = Field(min_length=1, max_length=256)
    connector_id: str | None = None


class RecommendationDraft(StrictModel):
    priority: int = Field(ge=1, le=5)
    recommendation: str = Field(min_length=1, max_length=2000)
    supporting_evidence: list[EvidencePointer] = Field(min_length=1, max_length=8)
    assumptions: list[str] = Field(max_length=10)
    risks: list[str] = Field(max_length=10)
    estimated_effort: str = Field(min_length=1, max_length=200)
    success_metric: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_lists(self) -> RecommendationDraft:
        if any(not item for item in self.assumptions + self.risks):
            raise ValueError("assumptions and risks must not contain empty entries")
        return self


class RecommendationBatch(StrictModel):
    recommendations: list[RecommendationDraft] = Field(min_length=1, max_length=5)


class SupportingEvidence(StrictModel):
    source_type: Literal["kpi", "document"]
    source_id: str
    source_name: str
    evidence: str = Field(min_length=1, max_length=1200)
    connector_id: str | None = None


class RecommendationRecord(StrictModel):
    recommendation_id: str
    priority: int = Field(ge=1, le=5)
    recommendation: str
    supporting_evidence: list[SupportingEvidence] = Field(min_length=1, max_length=8)
    assumptions: list[str]
    risks: list[str]
    estimated_effort: str
    success_metric: str
    status: Literal["PROPOSED", "ACCEPTED", "REJECTED", "COMPLETED"]
    created_at: float
    created_by: str


class AdvisorResponse(StrictModel):
    status: Literal["READY", "INSUFFICIENT_EVIDENCE"]
    recommendations: list[RecommendationRecord] = Field(max_length=5)
    detail: str = Field(min_length=1, max_length=300)


class OutcomeInput(StrictModel):
    status: OutcomeStatus
    actual_outcome: str | None = Field(default=None, max_length=1000)
    actual_value: float | None = None
    actual_unit: str | None = Field(default=None, max_length=40)

    @model_validator(mode="after")
    def validate_measurement(self) -> OutcomeInput:
        if self.status == "COMPLETED" and not self.actual_outcome and self.actual_value is None:
            raise ValueError("completed outcomes require an actual measured result")
        if self.actual_value is not None and not self.actual_unit:
            raise ValueError("actual_unit is required with actual_value")
        if self.actual_value is not None and not math.isfinite(self.actual_value):
            raise ValueError("actual_value must be finite")
        return self
