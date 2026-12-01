from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from engine.advisor.models import KPIInput, OutcomeInput
from engine.advisor.service import (
    AdvisorOutputRejected,
    PersonalIntelligenceAdvisor,
)
from engine.audit.pg_audit import HashChainedAuditLog
from engine.db.storage import PlatformStorage
from engine.llm.provider import LLM, DataEgressBlocked
from engine.provisioning.manifest import AutomationPackRegistry
from engine.provisioning.models import TenantBusinessProfile


class FakeRetriever:
    def __init__(self, hits=None):
        self.hits = list(hits or [])
        self.calls = []

    async def retrieve(self, query, **kwargs):
        self.calls.append({"query": query, **kwargs})
        return list(self.hits)


class FakeLLM:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def chat(self, system, prompt, **kwargs):
        self.calls.append({"system": system, "prompt": prompt, **kwargs})
        return self.response


def _profile(preference="cloud"):
    return TenantBusinessProfile(
        industry="services", goals=["grow recurring revenue"],
        constraints=["limited hiring"], approved_connectors=[],
        llm_preference=preference)


def _response(*, evidence=None):
    return json.dumps({"recommendations": [{
        "priority": 1,
        "recommendation": "Test a retention offer for accounts with falling renewals.",
        "supporting_evidence": [{
            "source_type": "kpi",
            "source_id": "monthly-renewals",
            "source_name": "Monthly renewals",
            "connector_id": None,
        }] if evidence is None else evidence,
        "assumptions": ["The current renewal trend continues."],
        "risks": ["The offer could reduce margin."],
        "estimated_effort": "Two weeks",
        "success_metric": "Increase renewal rate by 5 percentage points.",
    }]})


def _setup(tmp_path, *, preference="cloud", hits=None, response=None):
    repository = PlatformStorage(str(tmp_path / "intelligence.db"))
    audit = HashChainedAuditLog(repository)
    AutomationPackRegistry(repository).save_profile("tenant-a", _profile(preference))
    kpi = KPIInput(
        metric_name="Monthly renewals", current_value=72, target_value=85,
        unit="percent", timeframe="quarterly", status="AT_RISK")
    advisor = PersonalIntelligenceAdvisor(
        repository, retriever_client=FakeRetriever(hits),
        llm_client=FakeLLM(response or _response()), audit=audit)
    advisor.upsert_kpi("tenant-a", "monthly-renewals", kpi, "ceo-a")
    return repository, audit, advisor


def test_advisor_uses_tenant_kpis_and_acl_checked_document_hits(tmp_path):
    hit = {
        "payload": {
            "tenant_id": "tenant-a", "source_type": "GDRIVE",
            "external_file_id": "drive-file-71", "title": "Renewal report Q3",
            "connector_id": "drive-main", "text": "Renewal rate fell to 72 percent.",
            "sensitivity": "internal",
        },
        "score": 0.9,
    }
    repository, audit, advisor = _setup(
        tmp_path, hits=[hit],
        response=_response(evidence=[
            {"source_type": "kpi", "source_id": "monthly-renewals",
             "source_name": "Monthly renewals", "connector_id": None},
            {"source_type": "document", "source_id": "drive-file-71",
             "source_name": "Renewal report Q3", "connector_id": "drive-main"},
        ]))

    result = asyncio.run(advisor.recommend("tenant-a", "ceo-a", "CEO"))

    assert result.status == "READY"
    citations = result.recommendations[0].supporting_evidence
    assert {item.source_id for item in citations} == {
        "monthly-renewals", "drive-file-71"}
    document = next(item for item in citations if item.source_type == "document")
    assert document.source_name == "Renewal report Q3"
    assert document.evidence == "Renewal rate fell to 72 percent."
    assert advisor.retriever.calls[0]["tenant_id"] == "tenant-a"
    assert advisor.retriever.calls[0]["user_id"] == "ceo-a"
    assert advisor.llm.calls[0]["tenant_id"] == "tenant-a"
    assert advisor.llm.calls[0]["user_id"] == "ceo-a"
    assert advisor.llm.calls[0]["backend_preference"] == "cloud"
    assert advisor.list_kpis("tenant-b") == []
    assert repository.get(
        "advisor_recommendations", "tenant-b",
        result.recommendations[0].recommendation_id) is None
    assert audit.verify("tenant-a")


@pytest.mark.parametrize("evidence", [
    [],
    [{"source_type": "kpi", "source_id": "tenant-b-kpi",
      "source_name": "Other tenant revenue", "connector_id": None}],
])
def test_advisor_rejects_uncited_or_fabricated_evidence(tmp_path, evidence):
    _, _, advisor = _setup(tmp_path, response=_response(evidence=evidence))
    with pytest.raises(AdvisorOutputRejected, match="structured evidence validation"):
        asyncio.run(advisor.recommend("tenant-a", "ceo-a", "CEO"))
    assert advisor.list_recommendations("tenant-a") == []


def test_local_profile_fails_closed_without_cloud_fallback(tmp_path):
    repository = PlatformStorage(str(tmp_path / "local-only.db"))
    AutomationPackRegistry(repository).save_profile("tenant-a", _profile("local"))
    advisor = PersonalIntelligenceAdvisor(
        repository, retriever_client=FakeRetriever(),
        llm_client=FakeLLM(_response()))
    advisor.upsert_kpi("tenant-a", "monthly-renewals", KPIInput(
        metric_name="Monthly renewals", current_value=72, target_value=85,
        unit="percent", timeframe="quarterly", status="AT_RISK"), "ceo-a")

    class CloudClient:
        def __init__(self):
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(
                create=self.create_completion))

        async def create_completion(self, **kwargs):
            self.calls += 1
            return SimpleNamespace(choices=[])

    cloud = CloudClient()
    llm_client = LLM()
    llm_client._local = None
    llm_client._nim = cloud
    llm_client._groq = None
    llm_client._jarvis = None
    llm_client._lane_clients = {}
    advisor.llm = llm_client

    with pytest.raises(DataEgressBlocked, match="local inference is required"):
        asyncio.run(advisor.recommend("tenant-a", "ceo-a", "CEO"))
    assert cloud.calls == 0


def test_local_profile_does_not_fall_back_when_local_inference_fails(tmp_path):
    repository = PlatformStorage(str(tmp_path / "local-failure.db"))
    AutomationPackRegistry(repository).save_profile("tenant-a", _profile("local"))
    advisor = PersonalIntelligenceAdvisor(
        repository, retriever_client=FakeRetriever(),
        llm_client=FakeLLM(_response()))
    advisor.upsert_kpi("tenant-a", "monthly-renewals", KPIInput(
        metric_name="Monthly renewals", current_value=72, target_value=85,
        unit="percent", timeframe="quarterly", status="AT_RISK"), "ceo-a")

    class ProviderClient:
        def __init__(self, *, fails):
            self.calls = 0
            self.fails = fails
            self.chat = SimpleNamespace(completions=SimpleNamespace(
                create=self.create_completion))

        async def create_completion(self, **kwargs):
            self.calls += 1
            if self.fails:
                raise RuntimeError("local inference unavailable")
            return SimpleNamespace(choices=[])

    local = ProviderClient(fails=True)
    cloud = ProviderClient(fails=False)
    llm_client = LLM()
    llm_client._local = local
    llm_client._nim = cloud
    llm_client._groq = None
    llm_client._jarvis = None
    llm_client._lane_clients = {}
    advisor.llm = llm_client

    with pytest.raises(RuntimeError, match="local inference unavailable"):
        asyncio.run(advisor.recommend("tenant-a", "ceo-a", "CEO"))
    assert local.calls == 1
    assert cloud.calls == 0


def test_cold_start_returns_structured_insufficient_evidence_without_llm(tmp_path):
    repository = PlatformStorage(str(tmp_path / "cold-start.db"))
    AutomationPackRegistry(repository).save_profile("tenant-a", _profile())
    llm_client = FakeLLM(_response())
    advisor = PersonalIntelligenceAdvisor(
        repository, retriever_client=FakeRetriever([{
            "payload": {
                "source_type": "UPLOAD", "title": "Local draft",
                "text": "Potential opportunity to increase revenue.",
            },
            "score": 0.9,
        }]), llm_client=llm_client)

    result = asyncio.run(advisor.recommend("tenant-a", "ceo-a", "CEO"))

    assert result.status == "INSUFFICIENT_EVIDENCE"
    assert result.recommendations == []
    assert "not enough accessible" in result.detail
    assert llm_client.calls == []


def test_outcome_log_tracks_status_and_actual_measured_result_per_tenant(tmp_path):
    repository, audit, advisor = _setup(tmp_path)
    recommendation = asyncio.run(
        advisor.recommend("tenant-a", "ceo-a", "CEO")).recommendations[0]
    accepted = advisor.record_outcome(
        "tenant-a", recommendation.recommendation_id,
        OutcomeInput(status="ACCEPTED").model_dump(), "ceo-a")
    completed = advisor.record_outcome(
        "tenant-a", recommendation.recommendation_id,
        OutcomeInput(status="COMPLETED", actual_value=79,
                     actual_unit="percent").model_dump(), "ceo-a")

    assert accepted["status"] == "ACCEPTED"
    assert completed["actual_value"] == 79
    assert advisor.get_recommendation(
        "tenant-a", recommendation.recommendation_id)["status"] == "COMPLETED"
    assert [item["status"] for item in advisor.list_outcomes(
        "tenant-a", recommendation.recommendation_id)] == ["ACCEPTED", "COMPLETED"]
    assert advisor.list_outcomes("tenant-b", recommendation.recommendation_id) == []
    assert repository.get(
        "advisor_recommendations", "tenant-b",
        recommendation.recommendation_id) is None
    assert audit.verify("tenant-a")


def test_completed_outcome_requires_a_measured_result():
    with pytest.raises(ValueError, match="actual measured result"):
        OutcomeInput(status="COMPLETED")
