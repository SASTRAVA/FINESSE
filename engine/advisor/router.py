from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException

from ..auth.rbac import role_of
from ..db.storage import PlatformStorage, storage
from ..llm.provider import DataEgressBlocked
from ..safety_state import emergency_stop_active
from .models import KPIInput, OutcomeInput
from .service import AdvisorOutputRejected, PersonalIntelligenceAdvisor

_REVIEW_ROLES = {"CEO", "COO", "Administrator", "admin"}


def create_router(current_user: Callable, repository: PlatformStorage = storage,
                  advisor_service: PersonalIntelligenceAdvisor | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/v1/intelligence", tags=["personal-intelligence"])
    service = advisor_service or PersonalIntelligenceAdvisor(repository)

    def principal(user: dict) -> tuple[str, str]:
        tenant_id, actor_id = user.get("tenant_id"), user.get("sub")
        if (not isinstance(tenant_id, str) or not tenant_id.strip()
                or not isinstance(actor_id, str) or not actor_id.strip()):
            raise HTTPException(401, "authenticated tenant context is required")
        return tenant_id, actor_id

    def require_reviewer(user: dict) -> None:
        if (user.get("role") not in _REVIEW_ROLES
                and role_of(str(user.get("role", ""))).tier < 3):
            raise HTTPException(403, "tenant reviewer role is required")

    def require_running() -> None:
        if emergency_stop_active():
            raise HTTPException(503, "platform emergency stop is active")

    @router.get("/kpis")
    async def list_kpis(user: dict = Depends(current_user)):  # noqa: B008
        require_reviewer(user)
        tenant_id, _ = principal(user)
        return {"kpis": service.list_kpis(tenant_id)}

    @router.put("/kpis/{kpi_id}")
    async def upsert_kpi(kpi_id: str, body: KPIInput,
                         user: dict = Depends(current_user)):  # noqa: B008
        require_running()
        require_reviewer(user)
        tenant_id, actor_id = principal(user)
        try:
            return service.upsert_kpi(tenant_id, kpi_id, body, actor_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/recommendations")
    async def generate_recommendations(user: dict = Depends(current_user)):  # noqa: B008
        require_running()
        require_reviewer(user)
        tenant_id, actor_id = principal(user)
        try:
            result = await service.recommend(
                tenant_id, actor_id, str(user.get("role", "")))
        except DataEgressBlocked as exc:
            raise HTTPException(503, str(exc)) from exc
        except AdvisorOutputRejected as exc:
            raise HTTPException(502, str(exc)) from exc
        return result.model_dump(mode="json")

    @router.get("/recommendations")
    async def list_recommendations(user: dict = Depends(current_user)):  # noqa: B008
        require_reviewer(user)
        tenant_id, _ = principal(user)
        return {"recommendations": service.list_recommendations(tenant_id)}

    @router.post("/recommendations/{recommendation_id}/outcomes")
    async def record_outcome(recommendation_id: str, body: OutcomeInput,
                             user: dict = Depends(current_user)):  # noqa: B008
        require_running()
        tenant_id, actor_id = principal(user)
        recommendation = service.get_recommendation(tenant_id, recommendation_id)
        if recommendation is None:
            raise HTTPException(404, "recommendation not found")
        if (recommendation.get("created_by") != actor_id
                and user.get("role") not in _REVIEW_ROLES
                and role_of(str(user.get("role", ""))).tier < 3):
            raise HTTPException(403, "recommendation owner or tenant reviewer required")
        try:
            return service.record_outcome(
                tenant_id, recommendation_id, body.model_dump(), actor_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    @router.get("/recommendations/{recommendation_id}/outcomes")
    async def list_outcomes(recommendation_id: str,
                            user: dict = Depends(current_user)):  # noqa: B008
        tenant_id, actor_id = principal(user)
        recommendation = service.get_recommendation(tenant_id, recommendation_id)
        if recommendation is None:
            raise HTTPException(404, "recommendation not found")
        if (recommendation.get("created_by") != actor_id
                and user.get("role") not in _REVIEW_ROLES
                and role_of(str(user.get("role", ""))).tier < 3):
            raise HTTPException(403, "recommendation owner or tenant reviewer required")
        return {"outcomes": service.list_outcomes(tenant_id, recommendation_id)}

    return router
