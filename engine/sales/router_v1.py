"""Authenticated, tenant-scoped, sandbox-first sales and platform APIs."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from datetime import datetime

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWTError

from ..auth.security import (
    build_login_response,
    decode_token,
    make_gatekeeper_approval,
    make_token,
    mfa_required_for,
    verify_gatekeeper_approval,
)
from ..auth.users import users
from ..config import cfg, vercel_missing_auth_environment
from ..db.storage import storage
from ..db.tenant_secrets import TenantSecretStore
from ..knowledge.universal_catalog import REPOSITORY_SEEDS, certify_candidate
from ..mcp.base import mcp
from ..orchestra.automation_worker import automation_scheduler
from ..orchestra.jobs import jobs
from ..orchestra.langgraph_conjunction import conjunction_engine
from ..provisioning.manifest import ManifestRejected, manifest_digest
from ..provisioning.models import AutomationPackManifest
from ..portable.signatures import SignatureVerificationError
from ..rag.store import store as vector_store
from ..safety_state import activate_emergency_stop, emergency_stop_active
from ..security.toolchain import (
    create_target_challenge,
    safe_scan_profile,
    verify_target_challenge,
)
from ..security.staff_oidc import (
    StaffOIDCConfigurationError,
    StaffOIDCVerificationError,
    staff_oidc_verifier,
)
from .analytics import funnel
from .command_parser import parse_sales_command
from .email_engine import generate_email_draft
from .lead_engine import generate_sandbox_leads
from .models import (
    AgentCommandIn,
    AutomationReviewerGrantIn,
    CampaignCreateIn,
    CampaignPlanIn,
    ConsentIn,
    EmailDraftIn,
    LeadGenerateIn,
    LoginIn,
    MemoryPatternIn,
    VoiceCallIn,
)
from .providers import (
    CalendarSync,
    EmailDelivery,
    LeadEnrichment,
    ProviderPolicyError,
    VoiceDelivery,
    build_voice_callback_url,
    create_calendar_invite,
    scrub_external_secrets,
    scrub_provider_text,
    verify_twilio_signature,
    verify_webhook_signature,
)
from .services_catalog import SERVICES, get_service
from .voice_engine import prepare_voice_call

router = APIRouter(prefix="/api/v1", tags=["enterprise-platform"])
_bearer = HTTPBearer(auto_error=False)
_CAMPAIGN_ROLES = {"CEO", "COO", "Sales Manager", "sales_manager", "admin"}
_READ_ROLES = {"CEO", "COO", "Sales Manager", "Sales Representative", "Analyst",
               "sales_manager", "sales_rep", "analyst", "admin"}
_AUTOMATION_REVIEW_ROLES = {"CEO", "Administrator", "admin"}


def current_sales_user(credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    if credentials is None:
        raise HTTPException(401, "missing token")
    user = decode_token(credentials.credentials)
    if not user:
        raise HTTPException(401, "invalid or expired token")
    try:
        if mfa_required_for(user.get("tenant_id", "default"), user.get("tier", 1)) \
                and "mfa" not in user.get("amr", []):
            raise HTTPException(403, "MFA_REQUIRED")
    except RuntimeError as exc:
        raise HTTPException(503, "MFA policy storage is unavailable") from exc
    return user


def _tenant(user: dict) -> str:
    return str(user.get("tenant_id") or "default")


def _require_role(user: dict, allowed: set[str]) -> None:
    if user.get("role") not in allowed and user.get("tier", 0) < 4:
        raise HTTPException(403, "role is not authorized for this sales action")


def _require_not_stopped() -> None:
    if emergency_stop_active():
        raise HTTPException(503, "platform emergency stop is active")


@router.get("/services")
async def list_services(_user: dict = Depends(current_sales_user)):
    return {"services": list(SERVICES)}


@router.post("/auth/login")
async def sales_login(body: LoginIn):
    missing = vercel_missing_auth_environment() if cfg.IS_VERCEL else []
    if missing:
        raise HTTPException(
            503,
            "Vercel authentication setup is incomplete. Configure: " + ", ".join(missing),
        )
    from ..main import login_throttle
    account = login_throttle.normalize_account(body.email)
    if not login_throttle.allowed(account=account):
        raise HTTPException(429, "too many login attempts for this account")
    account_user = users.authenticate(body.email, body.password, body.tenant_id)
    if account_user is None:
        login_throttle.failed(account=account)
        raise HTTPException(401, "bad credentials")
    login_throttle.succeeded(account=account)
    try:
        return build_login_response(account_user)
    except RuntimeError as exc:
        raise HTTPException(
            503,
            "MFA could not start because production authentication storage is unavailable. "
            "Check /api/health for missing production settings.",
        ) from exc


@router.post("/auth/refresh")
async def refresh_sales_token(user: dict = Depends(current_sales_user)):
    return {"access_token": make_token(user["sub"], user["role"], user.get("tier", 1),
                                       user.get("tenant_id", "default"),
                                       amr=user.get("amr", ["pwd"])),
            "token_type": "bearer"}


@router.post("/auth/logout")
async def logout_sales(user: dict = Depends(current_sales_user)):
    tenant_id, jti = user.get("tenant_id"), user.get("jti")
    if isinstance(tenant_id, str) and isinstance(jti, str) and jti:
        storage.put("revoked_sessions", tenant_id, jti, {
            "status": "REVOKED", "sub": user.get("sub"),
            "expires_at": user.get("exp", 0),
        })
    return {"logged_out": True}


@router.get("/users/me")
async def sales_user_profile(user: dict = Depends(current_sales_user)):
    record = users.get(user["sub"], _tenant(user))
    if record is None:
        raise HTTPException(404, "user not found")
    return record.public()


@router.get("/services/{service_id}")
async def service_details(service_id: str, _user: dict = Depends(current_sales_user)):
    service = get_service(service_id)
    if service is None:
        raise HTTPException(404, "service not found")
    return service


@router.get("/icps")
async def list_icps(_user: dict = Depends(current_sales_user)):
    return {"icps": []}


@router.post("/agent/commands")
async def agent_command(body: AgentCommandIn, user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, _READ_ROLES)
    parsed = parse_sales_command(body.command, tainted=body.tainted)
    if parsed["status"] != "parsed":
        return parsed
    if parsed["action"] == "lead_generation":
        _require_role(user, _CAMPAIGN_ROLES | {"Sales Representative", "sales_rep"})
        leads = generate_sandbox_leads(
            service_id=parsed["service_id"], geography=parsed["geography"],
            tenant_id=_tenant(user))
        for lead in leads:
            storage.put("leads", _tenant(user), lead["id"], lead)
        return {"status": "completed", "sandbox": True, "leads": leads}
    return {"status": "awaiting_approval", "sandbox": True, **parsed}


@router.post("/orchestra/conjunction")
async def run_conjunction(body: AgentCommandIn, user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    state = await conjunction_engine.run(
        directive=body.command, actor_sub=user["sub"], actor_role=user["role"],
        tenant_id=_tenant(user), allowed_lanes=[user.get("role", "general")],
        sensitivity=body.sensitivity, tainted=body.tainted)
    return dict(state)


@router.post("/memory/patterns")
async def learn_memory_pattern(body: MemoryPatternIn,
                               user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    if not body.human_confirmed:
        raise HTTPException(400, "explicit human confirmation is required")
    from ..auth.rbac import role_of
    from ..orchestra.memory import shared_memory
    lane = role_of(user["role"]).lane
    confidence = await shared_memory.learn_pattern(
        pattern=body.pattern, role=user["role"], actor=user["sub"],
        user_id=user["sub"], lane=lane, sensitivity=body.sensitivity,
        tenant_id=_tenant(user), tainted=False)
    return {"recorded": True, "confidence": confidence, "tainted": False}


@router.post("/leads/generate")
async def generate_leads_route(body: LeadGenerateIn,
                               user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, _CAMPAIGN_ROLES | {"Sales Representative", "sales_rep"})
    leads = generate_sandbox_leads(
        service_id=body.service_id, geography=body.geography, industry=body.industry,
        count=body.count, tenant_id=_tenant(user))
    for lead in leads:
        storage.put("leads", _tenant(user), lead["id"], lead)
    return {"sandbox": True, "leads": leads}


@router.post("/campaigns/plan")
async def plan_campaign(body: CampaignPlanIn, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES | {"Sales Representative", "sales_rep"})
    leads = generate_sandbox_leads(
        service_id=body.service_id, geography=body.geography, industry=body.industry,
        count=body.count, tenant_id=_tenant(user))
    return {"status": "draft", "sandbox": True, "name": body.name,
            "service_id": body.service_id, "lead_preview": leads}


@router.post("/campaigns")
async def create_campaign(body: CampaignCreateIn, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES | {"Sales Representative", "sales_rep"})
    if get_service(body.service_id) is None:
        raise HTTPException(400, "unknown service")
    for lead_id in body.lead_ids:
        lead = storage.get("leads", _tenant(user), lead_id)
        if lead is None:
            raise HTTPException(404, "campaign contains an unknown lead")
        if lead.get("service_id") != body.service_id:
            raise HTTPException(400, "campaign lead does not match service")
    campaign_id = str(time.time_ns())
    campaign = {"id": campaign_id, "tenant_id": _tenant(user), "name": body.name,
                "service_id": body.service_id, "lead_ids": body.lead_ids,
                "status": "draft", "delivery_enabled": False,
                "created_by": user["sub"]}
    storage.put("campaigns", _tenant(user), campaign_id, campaign)
    return campaign


@router.get("/campaigns")
async def list_campaigns(user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    return {"campaigns": storage.list("campaigns", _tenant(user), limit=1000)}


@router.get("/campaigns/{campaign_id}")
async def get_campaign(campaign_id: str, user: dict = Depends(current_sales_user)):
    campaign = storage.get("campaigns", _tenant(user), campaign_id)
    if campaign is None:
        raise HTTPException(404, "campaign not found")
    return campaign


def _campaign_transition(user: dict, campaign_id: str, target: str,
                         allowed: set[str]) -> dict:
    campaign = storage.get("campaigns", _tenant(user), campaign_id)
    if campaign is None:
        raise HTTPException(404, "campaign not found")
    if campaign["status"] not in allowed:
        raise HTTPException(409, f"campaign cannot move from {campaign['status']} to {target}")
    campaign["status"] = target
    campaign["updated_at"] = time.time()
    storage.put("campaigns", _tenant(user), campaign_id, campaign)
    return campaign


@router.post("/campaigns/{campaign_id}/approve")
async def approve_campaign(campaign_id: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    return _campaign_transition(user, campaign_id, "approved", {"draft", "paused"})


@router.post("/campaigns/{campaign_id}/pause")
async def pause_campaign(campaign_id: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    return _campaign_transition(user, campaign_id, "paused", {"approved", "dry_run_queued"})


@router.post("/campaigns/{campaign_id}/resume")
async def resume_campaign(campaign_id: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    return _campaign_transition(user, campaign_id, "approved", {"paused"})


@router.post("/campaigns/{campaign_id}/cancel")
async def cancel_campaign(campaign_id: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    return _campaign_transition(
        user, campaign_id, "cancelled", {"draft", "approved", "paused", "dry_run_queued"})


@router.post("/campaigns/{campaign_id}/match-services")
async def match_campaign_services(campaign_id: str, user: dict = Depends(current_sales_user)):
    campaign = storage.get("campaigns", _tenant(user), campaign_id)
    if campaign is None:
        raise HTTPException(404, "campaign not found")
    service = get_service(campaign["service_id"])
    return {"campaign_id": campaign_id, "matches": [service] if service else []}


@router.get("/leads")
async def list_leads(user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    return {"leads": storage.list("leads", _tenant(user), limit=1000)}


@router.get("/leads/search")
async def search_leads(q: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    query = q.casefold().strip()
    rows = storage.list("leads", _tenant(user), limit=1000)
    return {"leads": [lead for lead in rows if query in
                      f"{lead.get('company', '')} {lead.get('industry', '')} "
                      f"{lead.get('geography', '')}".casefold()]}


@router.post("/leads/bulk-import")
async def bulk_import_leads(body: dict, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES | {"Sales Representative", "sales_rep"})
    if not body.get("authorization_confirmed"):
        raise HTTPException(403, "authorization to import the supplied records is required")
    records = body.get("leads")
    if not isinstance(records, list) or len(records) > 500:
        raise HTTPException(422, "leads must be a list of at most 500 records")
    imported, seen = [], set()
    for item in records:
        if not isinstance(item, dict):
            raise HTTPException(422, "each lead record must be an object")
        domain = str(item.get("domain", "")).strip().casefold()
        if not re.fullmatch(r"[a-z0-9.-]{1,253}", domain):
            raise HTTPException(422, "each lead requires a valid domain")
        if domain in seen:
            continue
        seen.add(domain)
        lead_id = hashlib.sha256(f"{_tenant(user)}:{domain}".encode()).hexdigest()[:20]
        lead = {
            "id": lead_id, "tenant_id": _tenant(user),
            "company": str(item.get("company", ""))[:200],
            "domain": domain, "name": str(item.get("name", ""))[:120],
            "email": str(item.get("email", ""))[:320],
            "service_id": str(item.get("service_id", ""))[:80],
            "status": "discovered", "fit_score": 0,
            "source_metadata": {"provider": "authorized_user_import",
                                "verified": False, "record_type": "unverified"},
            "eligible_for_outreach": False,
        }
        storage.put("leads", _tenant(user), lead_id, lead)
        imported.append(lead_id)
    return {"imported": len(imported), "lead_ids": imported}


@router.get("/leads/export")
async def export_leads(include_contact_data: bool = False,
                       user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    if include_contact_data and user.get("tier", 0) < 3:
        raise HTTPException(403, "contact-data export is restricted to executives")
    fields = ("id", "company", "domain", "service_id", "status", "fit_score")
    if include_contact_data:
        fields += ("name", "email")
    records = storage.list("leads", _tenant(user), limit=1000)
    return {"leads": [{key: item.get(key) for key in fields} for item in records]}


@router.get("/leads/{lead_id}")
async def get_lead(lead_id: str, user: dict = Depends(current_sales_user)):
    lead = storage.get("leads", _tenant(user), lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    return lead


@router.post("/leads/{lead_id}/verify")
async def verify_lead(lead_id: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES | {"Sales Representative", "sales_rep"})
    lead = storage.get("leads", _tenant(user), lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    return {"verified": False, "status": "unknown",
            "detail": "Synthetic sandbox contact data is intentionally unverified."}


@router.post("/leads/{lead_id}/score")
async def rescore_lead(lead_id: str, user: dict = Depends(current_sales_user)):
    lead = storage.get("leads", _tenant(user), lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    return {"score": lead.get("fit_score", 0), "components": lead.get("score_components", {})}


@router.post("/leads/{lead_id}/approve")
async def approve_lead(lead_id: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    lead = storage.get("leads", _tenant(user), lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    if lead.get("source_metadata", {}).get("verified") is not True:
        raise HTTPException(409, "unverified sandbox leads cannot be approved for outreach")
    lead["eligible_for_outreach"] = True
    lead["status"] = "eligible"
    storage.put("leads", _tenant(user), lead_id, lead)
    return lead



@router.post("/email/generate")
async def draft_email(body: EmailDraftIn, user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, _CAMPAIGN_ROLES | {"Sales Representative", "sales_rep"})
    lead = storage.get("leads", _tenant(user), body.lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    try:
        draft = generate_email_draft(lead, body.service_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    message_id = f"{body.lead_id}:{body.service_id}"
    storage.put("email_messages", _tenant(user), message_id,
                {"id": message_id, "lead_id": body.lead_id, **draft})
    return {"id": message_id, **draft}


@router.get("/email/templates")
async def email_templates(user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    return {"templates": [{"service_id": service["id"], "template": service["template"]}
                          for service in SERVICES]}


@router.post("/email/generate-batch")
async def generate_email_batch(body: dict, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES | {"Sales Representative", "sales_rep"})
    campaign = storage.get("campaigns", _tenant(user), str(body.get("campaign_id", "")))
    if campaign is None:
        raise HTTPException(404, "campaign not found")
    messages = []
    for lead_id in campaign["lead_ids"]:
        lead = storage.get("leads", _tenant(user), lead_id)
        if lead is None:
            continue
        draft = generate_email_draft(lead, campaign["service_id"])
        message_id = f"{campaign['id']}:{lead_id}"
        record = {"id": message_id, "campaign_id": campaign["id"],
                  "lead_id": lead_id, **draft}
        storage.put("email_messages", _tenant(user), message_id, record)
        messages.append(record)
    return {"status": "draft", "messages": messages}


@router.post("/email/campaigns/{campaign_id}/start")
async def start_email_campaign(campaign_id: str, user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, _CAMPAIGN_ROLES)
    campaign = storage.get("campaigns", _tenant(user), campaign_id)
    if campaign is None:
        raise HTTPException(404, "campaign not found")
    if campaign.get("status") != "approved":
        raise HTTPException(409, "campaign approval is required")
    campaign["status"] = "dry_run_queued"
    campaign["delivery_enabled"] = False
    storage.put("campaigns", _tenant(user), campaign_id, campaign)
    return {"status": campaign["status"], "sent": False, "dry_run": True}


@router.post("/email/unsubscribe")
async def unsubscribe_email(body: dict, user: dict = Depends(current_sales_user)):
    contact_id = str(body.get("contact_id", ""))
    if not contact_id:
        raise HTTPException(422, "contact_id is required")
    from .compliance import suppress_contact
    suppress_contact(_tenant(user), contact_id, reason="unsubscribe")
    return {"unsubscribed": True, "suppressed": True}


@router.post("/webhooks/email/events")
async def email_event(body: dict, user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    event_id, message_id = str(body.get("event_id", "")), str(body.get("message_id", ""))
    event = str(body.get("event", ""))
    if not event_id or not message_id:
        raise HTTPException(422, "event_id and message_id are required")
    if event not in {"sent", "delivered", "bounced", "replied", "complained"}:
        raise HTTPException(422, "unknown email event")
    if storage.get("email_events", _tenant(user), event_id):
        return {"accepted": True, "duplicate": True}
    message = storage.get("email_messages", _tenant(user), message_id)
    if message is None:
        raise HTTPException(404, "message not found")
    rank = {"draft": 0, "sent": 1, "delivered": 2, "replied": 3,
            "bounced": 3, "complained": 4}
    if rank[event] >= rank.get(message["status"], 0):
        message["status"] = event
        storage.put("email_messages", _tenant(user), message_id, message)
    storage.put("email_events", _tenant(user), event_id,
                {"id": event_id, "message_id": message_id, "event": event})
    return {"accepted": True, "duplicate": False}


@router.post("/email/preview")
async def preview_email(body: EmailDraftIn, user: dict = Depends(current_sales_user)):
    return await draft_email(body, user)


@router.get("/email/messages")
async def list_email_messages(user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    return {"messages": storage.list("email_messages", _tenant(user), limit=1000)}


@router.get("/email/messages/{message_id}")
async def get_email_message(message_id: str, user: dict = Depends(current_sales_user)):
    message = storage.get("email_messages", _tenant(user), message_id)
    if message is None:
        raise HTTPException(404, "message not found")
    return message


@router.post("/webhooks/email/replies")
async def receive_email_reply(body: dict, user: dict = Depends(current_sales_user)):
    event_id = str(body.get("event_id", ""))
    if not event_id:
        raise HTTPException(422, "event_id is required")
    if storage.get("email_events", _tenant(user), event_id):
        return {"accepted": True, "duplicate": True}
    storage.put("email_events", _tenant(user), event_id, {
        "id": event_id, "event": "replied", "tainted": True,
        "content_received": bool(body.get("body")),
    })
    return {"accepted": True, "tainted": True, "campaign_triggered": False}


@router.post("/email/send")
async def send_email_dry_run(body: dict, user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, _CAMPAIGN_ROLES)
    if body.get("tainted"):
        raise HTTPException(400, "untrusted context cannot initiate email delivery")
    message_id = str(body.get("message_id", ""))
    message = storage.get("email_messages", _tenant(user), message_id) if message_id else None
    if message is None:
        raise HTTPException(404, "draft message not found")
    lead = storage.get("leads", _tenant(user), str(message.get("lead_id", "")))
    if lead is None:
        raise HTTPException(404, "lead not found")
    if (not lead.get("eligible_for_outreach")
            or lead.get("email_verification_status") != "verified"):
        raise HTTPException(403, "lead must be verified and approved for email outreach")
    if message.get("campaign_id"):
        campaign = storage.get("campaigns", _tenant(user), message["campaign_id"])
        if not campaign or campaign.get("status") != "approved":
            raise HTTPException(409, "campaign approval is required before delivery")
    consent = storage.get("consent_records", _tenant(user), lead["id"])
    if (not body.get("consent_confirmed") or not consent
            or not consent.get("consented")
            or consent.get("purpose") not in {"email_campaign", "email_marketing"}
            or storage.get("suppression_entries", _tenant(user), lead["id"])):
        raise HTTPException(403, "documented email consent and non-suppressed status are required")
    idempotency_key = str(body.get("idempotency_key") or "")
    if not idempotency_key:
        raise HTTPException(422, "idempotency_key is required")
    try:
        result = await EmailDelivery().deliver(
            tenant_id=_tenant(user), message_id=message_id,
            recipient=str(lead.get("email", "")), subject=str(message["subject"]),
            body=str(message["body"]), idempotency_key=idempotency_key,
            unsubscribe_url=f"{cfg.PUBLIC_BASE_URL}/api/v1/email/unsubscribe/"
                            f"{_email_unsubscribe_token(_tenant(user), lead['id'])}")
    except ProviderPolicyError as exc:
        raise HTTPException(503, str(exc)) from exc
    if result.get("sent"):
        message["status"] = "sent"
        storage.put("email_messages", _tenant(user), message_id, message)
    return result


@router.post("/voice/calls")
async def voice_call(body: VoiceCallIn, user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, _CAMPAIGN_ROLES)
    if body.tainted:
        raise HTTPException(400, "untrusted context cannot initiate voice calling")
    lead = storage.get("leads", _tenant(user), body.lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    parsed = parse_sales_command(body.command)
    if (parsed.get("status") != "parsed" or parsed.get("action") != "voice_call"
            or parsed.get("service_id") != body.service_id):
        raise HTTPException(400, "a matching explicit voice command is required")
    try:
        result = prepare_voice_call(
            lead=lead, service_id=body.service_id, tenant_id=_tenant(user),
            authorized_role=True, explicit_command=True, confirmed=body.confirmed,
            consent_confirmed=body.consent_confirmed, approved_script=body.approved_script,
            handoff_requested=body.handoff_requested, local_hour=datetime.now().hour)
    except (PermissionError, ValueError) as exc:
        raise HTTPException(403, str(exc)) from exc
    if result.get("status") == "queued":
        from .compliance import calling_eligibility
        eligible, reason = calling_eligibility(
            tenant_id=_tenant(user), contact_id=lead["id"],
            consent_confirmed=body.consent_confirmed, local_hour=datetime.now().hour)
        if not eligible:
            raise HTTPException(403, reason)
        if (cfg.VOICE_LIVE_ENABLED and not cfg.SALES_DRY_RUN
                and not body.idempotency_key):
            raise HTTPException(422, "idempotency_key is required for live voice calls")
        script = ("Hello, this is an automated assistant calling on behalf of SASTRAVA "
                  f"about {get_service(body.service_id)['name']}. We are calling to ask "
                  "whether your organization would like to discuss this service. You may "
                  "request a person or say stop to opt out.")
        args = {"lead_id": body.lead_id, "service_id": body.service_id,
                "script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest()}
        authorization = make_gatekeeper_approval(
            user["sub"], "twilio_call", args, tenant_id=_tenant(user), ttl_s=60)
        if not verify_gatekeeper_approval(
                authorization, user["sub"], "twilio_call", args, tenant_id=_tenant(user)):
            raise HTTPException(403, "voice command authorization could not be verified")
        key = body.idempotency_key or f"{lead['id']}:{time.time_ns()}"
        call_id = "call:" + hashlib.sha256(f"{_tenant(user)}:{key}".encode()).hexdigest()[:32]
        if not storage.put_if_absent("calls", _tenant(user), call_id, {
                "id": call_id, "status": "delivery_reserved", "lead_id": lead["id"]}):
            previous = storage.get("calls", _tenant(user), call_id) or {}
            if previous.get("status") == "delivery_reserved":
                return {"id": call_id, "status": "delivery_uncertain",
                        "call_placed": False,
                        "detail": "A prior provider attempt requires manual reconciliation."}
            return previous
        try:
            delivery = await VoiceDelivery().start_call(
                tenant_id=_tenant(user), contact_id=lead["id"],
                to=str(lead.get("phone", "")), script=script,
                authorization_verified=True)
        except ProviderPolicyError as exc:
            raise HTTPException(503, str(exc)) from exc
        result.update(delivery)
    else:
        call_id = f"{lead['id']}:{time.time_ns()}"
    storage.put("calls", _tenant(user), call_id, {"id": call_id, **result})
    return {"id": call_id, **result}


@router.post("/voice/commands")
async def voice_command(body: AgentCommandIn, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    parsed = parse_sales_command(body.command, tainted=body.tainted)
    if parsed.get("action") != "voice_call" or parsed["status"] != "parsed":
        return parsed if parsed["status"] != "parsed" else {
            "status": "rejected", "reason": "an explicit voice command is required"}
    return {"status": "awaiting_confirmation", "call_started": False, **parsed}


@router.post("/voice/campaigns/{campaign_id}/start")
async def start_voice_campaign(campaign_id: str, body: dict,
                               user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, _CAMPAIGN_ROLES)
    campaign = storage.get("campaigns", _tenant(user), campaign_id)
    if campaign is None:
        raise HTTPException(404, "campaign not found")
    parsed = parse_sales_command(str(body.get("command", "")),
                                 tainted=bool(body.get("tainted")))
    if (parsed.get("status") != "parsed" or parsed.get("action") != "voice_call"
            or not body.get("confirmed")):
        return {"status": "awaiting_confirmation", "calls_started": 0}
    return {"status": "dry_run_only", "calls_started": 0,
            "detail": "Live telephony is not configured in the safe-foundations build."}


@router.get("/voice/calls/{call_id}")
async def get_voice_call(call_id: str, user: dict = Depends(current_sales_user)):
    record = storage.get("calls", _tenant(user), call_id)
    if record is None:
        raise HTTPException(404, "call not found")
    return record


@router.post("/voice/calls/{call_id}/hangup")
async def hangup_voice_call(call_id: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    record = storage.get("calls", _tenant(user), call_id)
    if record is None:
        raise HTTPException(404, "call not found")
    record["status"] = "cancelled"
    record["call_placed"] = False
    storage.put("calls", _tenant(user), call_id, record)
    return record


@router.post("/voice/calls/{call_id}/transfer")
async def transfer_voice_call(call_id: str, body: dict,
                              user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    record = storage.get("calls", _tenant(user), call_id)
    if record is None:
        raise HTTPException(404, "call not found")
    record["human_handoff"] = "requested"
    storage.put("calls", _tenant(user), call_id, record)
    activity_id = f"{call_id}:handoff"
    storage.put("activities", _tenant(user), activity_id, {
        "id": activity_id, "type": "human_handoff", "actor_sub": user["sub"],
        "notes": str(body.get("notes", ""))[:500]})
    return {"transferred": True, "call_placed": False, "activity_id": activity_id}


@router.post("/voice/calls/{call_id}/summarize")
async def summarize_voice_call(call_id: str, body: dict,
                               user: dict = Depends(current_sales_user)):
    record = storage.get("calls", _tenant(user), call_id)
    if record is None:
        raise HTTPException(404, "call not found")
    record["summary"] = scrub_provider_text(str(body.get("summary", ""))[:2000])
    record["summary_tainted"] = True
    storage.put("calls", _tenant(user), call_id, record)
    return {"id": call_id, "summary_tainted": True}


@router.post("/webhooks/voice/events")
async def voice_event(body: dict, user: dict = Depends(current_sales_user)):
    event_id = str(body.get("event_id", ""))
    if not event_id:
        raise HTTPException(422, "event_id is required")
    if storage.get("email_events", _tenant(user), "voice:" + event_id):
        return {"accepted": True, "duplicate": True}
    storage.put("email_events", _tenant(user), "voice:" + event_id,
                {"id": "voice:" + event_id, "type": "voice_event",
                 "event": str(body.get("event", ""))[:60]})
    return {"accepted": True, "duplicate": False}


@router.post("/webhooks/voice/transcripts")
async def voice_transcript(body: dict, user: dict = Depends(current_sales_user)):
    transcript = str(body.get("transcript", ""))
    return {"received": bool(scrub_provider_text(transcript)),
            "tainted": True, "campaign_triggered": False}


@router.post("/webhooks/voice/recordings")
async def voice_recording(_body: dict, _user: dict = Depends(current_sales_user)):
    raise HTTPException(501, "recording ingestion is disabled in the safe-foundations build")


@router.get("/voice/sessions")
async def voice_sessions(user: dict = Depends(current_sales_user)):
    return {"sessions": storage.list("calls", _tenant(user), limit=500)}


@router.get("/analytics/funnel")
async def analytics_funnel(user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    return funnel(_tenant(user))


@router.get("/analytics/overview")
async def analytics_overview(user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    return {"funnel": funnel(_tenant(user)),
            "campaigns": len(storage.list("campaigns", _tenant(user), limit=1000))}


@router.get("/analytics/campaigns/{campaign_id}")
async def campaign_analytics(campaign_id: str, user: dict = Depends(current_sales_user)):
    campaign = storage.get("campaigns", _tenant(user), campaign_id)
    if campaign is None:
        raise HTTPException(404, "campaign not found")
    return {"campaign_id": campaign_id, "status": campaign["status"],
            "lead_count": len(campaign.get("lead_ids", [])),
            "delivery_enabled": False}


@router.get("/audit-logs")
async def audit_logs(user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    return {"audit_logs": storage.list("audit_logs", _tenant(user), limit=1000)}


@router.get("/jobs/dlq")
async def list_dead_letter_jobs(user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    return {"queue": [record for record in storage.list("jobs", _tenant(user), limit=1000)
                      if record.get("status") in {"dead_letter", "needs_reconciliation"}]}


@router.post("/automations/{pack_id}/{automation_id}/run")
async def run_manual_automation(pack_id: str, automation_id: str,
                                user: dict = Depends(current_sales_user),
                                idempotency_key: str | None = Header(
                                    default=None, alias="Idempotency-Key")):
    if not idempotency_key:
        raise HTTPException(400, "Idempotency-Key header is required")
    try:
        job = automation_scheduler.enqueue_manual(
            _tenant(user), pack_id, automation_id,
            actor_sub=str(user.get("sub", "")),
            actor_role=str(user.get("role", "")),
            request_key=idempotency_key)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except (ManifestRejected, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"job_id": job.id, "status": job.status, "idempotency_key": job.idempotency_key}


@router.get("/automations/runs/pending-approval")
async def pending_automation_approvals(user: dict = Depends(current_sales_user)):
    _require_role(user, _AUTOMATION_REVIEW_ROLES)
    tenant_id = _tenant(user)
    records = storage.list("jobs", tenant_id, limit=1000)
    pending = [{
        "job_id": item["id"],
        "pack_id": item.get("payload", {}).get("pack_id"),
        "automation_id": item.get("payload", {}).get("automation_id"),
        "manifest_version": item.get("payload", {}).get("manifest_version"),
        "trigger": item.get("payload", {}).get("trigger"),
        "requested_by": item.get("actor_sub"),
        "created_at": item.get("created_at"),
        "action_preview": _approval_action_preview(tenant_id, item),
    } for item in records if item.get("status") == "PENDING_APPROVAL"]
    return {"runs": pending}


def _approval_action_preview(tenant_id: str, job: dict) -> dict | None:
    payload = job.get("payload")
    if not isinstance(payload, dict):
        return None
    pack_id = payload.get("pack_id")
    version = payload.get("manifest_version")
    digest = payload.get("manifest_sha256")
    automation_id = payload.get("automation_id")
    if not all(isinstance(value, str) and value for value in (
            pack_id, version, digest, automation_id)):
        return None
    record = automation_scheduler.repository.get(
        "tenant_automation_packs", tenant_id, f"{pack_id}:{version}")
    if not isinstance(record, dict) or record.get("manifest_sha256") != digest:
        return None
    try:
        manifest = AutomationPackManifest.model_validate(record.get("manifest"))
        if (manifest.pack_id != pack_id or manifest.version != version
                or manifest_digest(manifest) != digest):
            return None
    except (TypeError, ValueError):
        return None
    automation = next(
        (item for item in manifest.automations
         if item.automation_id == automation_id), None)
    if (automation is None or not automation.approval_required
            or automation.trigger != payload.get("trigger")):
        return None
    return {
        "name": automation.name,
        "description": automation.description,
        "trigger": automation.trigger,
        "external_side_effects": automation.external_side_effects,
        "steps": [{
            "number": index,
            "capability": step.capability,
            "input_fields": sorted(step.inputs),
        } for index, step in enumerate(automation.steps, start=1)],
    }


@router.get("/portable/status")
async def portable_status(user: dict = Depends(current_sales_user)):
    tenant_id = _tenant(user)
    repository = automation_scheduler.repository
    registry = automation_scheduler.registry
    active_packs = []
    for pack_id, _pin in repository.list_items_page(
            "tenant_automation_pack_pins", tenant_id):
        try:
            manifest = registry.get_active(tenant_id, pack_id)
        except (KeyError, ManifestRejected, ValueError) as exc:
            raise HTTPException(503, "active automation pack status is unavailable") from exc
        if manifest is None:
            continue
        active_packs.append({
            "pack_id": manifest.pack_id,
            "version": manifest.version,
            "tier": manifest.tier,
        })

    license_status = {
        "required": cfg.DEPLOYMENT_MODE == "portable_ssd",
        "status": "not_required",
        "expires_at": None,
        "pack_id": None,
        "pack_version": None,
        "tier": None,
    }
    if cfg.DEPLOYMENT_MODE == "portable_ssd":
        from ..portable.license_gate import (
            parse_public_keyring,
            validate_license_pack_pin,
            validate_portable_license,
        )
        try:
            claims = validate_portable_license(
                required=True,
                license_file=cfg.PORTABLE_LICENSE_FILE,
                public_key=cfg.PORTABLE_LICENSE_PUBLIC_KEY,
                keyring=parse_public_keyring(cfg.PORTABLE_LICENSE_KEYRING),
                tenant_id=cfg.PORTABLE_TENANT_ID,
            )
            if claims is None or claims["tenant_id"] != tenant_id:
                raise HTTPException(403, "portable license is not available for this tenant")
            validate_license_pack_pin(claims, registry)
        except SignatureVerificationError as exc:
            raise HTTPException(503, "portable license status is unavailable") from exc
        license_status = {
            "required": True,
            "status": "valid",
            "expires_at": claims["expires_at"],
            "pack_id": claims["pack_id"],
            "pack_version": claims["pack_version"],
            "tier": claims["tier"],
        }
    return {"license": license_status, "active_packs": active_packs}


@router.post("/jobs/{job_id}/approve")
async def approve_automation_job(job_id: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _AUTOMATION_REVIEW_ROLES)
    reviewer_id = str(user.get("sub", ""))
    try:
        job = automation_scheduler.approve_job(_tenant(user), job_id, reviewer_id)
    except KeyError as exc:
        raise HTTPException(404, "job not found") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return job.__dict__


@router.post("/jobs/{job_id}/reject")
async def reject_automation_job(job_id: str, user: dict = Depends(current_sales_user)):
    _require_role(user, _AUTOMATION_REVIEW_ROLES)
    reviewer_id = str(user.get("sub", ""))
    try:
        job = automation_scheduler.reject_job(_tenant(user), job_id, reviewer_id)
    except KeyError as exc:
        raise HTTPException(404, "job not found") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return job.__dict__


async def _verified_staff_reviewer(
        credentials: HTTPAuthorizationCredentials | None, tenant_id: str) -> str:
    if credentials is None or credentials.scheme.casefold() != "bearer":
        raise HTTPException(401, "missing staff OIDC bearer token")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", tenant_id):
        raise HTTPException(404, "tenant not found")
    try:
        return await asyncio.to_thread(staff_oidc_verifier.verify, credentials.credentials)
    except StaffOIDCConfigurationError as exc:
        raise HTTPException(503, "SASTRAVA staff OIDC is not configured securely") from exc
    except StaffOIDCVerificationError as exc:
        raise HTTPException(401, "invalid SASTRAVA staff identity token") from exc


@router.post("/automations/staff/{tenant_id}/jobs/{job_id}/approve")
async def approve_automation_job_as_staff(
        tenant_id: str, job_id: str,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    staff_id = await _verified_staff_reviewer(credentials, tenant_id)
    try:
        job = automation_scheduler.approve_job_as_staff(tenant_id, job_id, staff_id)
    except KeyError as exc:
        raise HTTPException(404, "job not found") from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (ManifestRejected, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return job.__dict__


@router.post("/automations/staff/{tenant_id}/jobs/{job_id}/reject")
async def reject_automation_job_as_staff(
        tenant_id: str, job_id: str,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    staff_id = await _verified_staff_reviewer(credentials, tenant_id)
    try:
        job = automation_scheduler.reject_job_as_staff(tenant_id, job_id, staff_id)
    except KeyError as exc:
        raise HTTPException(404, "job not found") from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (ManifestRejected, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return job.__dict__


@router.get("/automations/sastrava-reviewer-grants")
async def list_sastrava_reviewer_grants(user: dict = Depends(current_sales_user)):
    _require_role(user, _AUTOMATION_REVIEW_ROLES)
    return {"grants": automation_scheduler.list_sastrava_reviewer_grants(_tenant(user))}


@router.post("/automations/sastrava-reviewer-grants")
async def grant_sastrava_reviewer(body: AutomationReviewerGrantIn,
                                  user: dict = Depends(current_sales_user)):
    _require_role(user, _AUTOMATION_REVIEW_ROLES)
    try:
        return automation_scheduler.grant_sastrava_reviewer(
            _tenant(user), body.staff_id, str(user.get("sub", "")))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/automations/sastrava-reviewer-grants/{staff_id}")
async def revoke_sastrava_reviewer(staff_id: str,
                                   user: dict = Depends(current_sales_user)):
    _require_role(user, _AUTOMATION_REVIEW_ROLES)
    try:
        return automation_scheduler.revoke_sastrava_reviewer(
            _tenant(user), staff_id, str(user.get("sub", "")))
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, user: dict = Depends(current_sales_user)):
    job = jobs.get(_tenant(user), job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    return job.__dict__


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, user: dict = Depends(current_sales_user)):
    try:
        return jobs.cancel(_tenant(user), job_id).__dict__
    except KeyError as exc:
        raise HTTPException(404, "job not found") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/calendar/slots")
async def calendar_slots(_user: dict = Depends(current_sales_user)):
    return {"available": False, "slots": [],
            "detail": "No calendar provider is configured."}


@router.get("/calendar/meetings")
async def calendar_meetings(user: dict = Depends(current_sales_user)):
    return {"meetings": storage.list("meetings", _tenant(user), limit=1000)}


def _email_unsubscribe_token(tenant_id: str, contact_id: str) -> str:
    return jwt.encode({
        "purpose": "email_unsubscribe", "tenant_id": tenant_id, "contact_id": contact_id,
        "exp": int(time.time()) + 31536000,
    }, cfg.JWT_SECRET, algorithm="HS256")


@router.get("/email/unsubscribe/{token}")
@router.post("/email/unsubscribe/{token}")
async def unsubscribe_from_email(token: str):
    try:
        claims = jwt.decode(token, cfg.JWT_SECRET, algorithms=["HS256"])
    except PyJWTError as exc:
        raise HTTPException(400, "unsubscribe link is invalid or expired") from exc
    if (claims.get("purpose") != "email_unsubscribe" or not claims.get("tenant_id")
            or not claims.get("contact_id")):
        raise HTTPException(400, "unsubscribe link is invalid")
    from .compliance import suppress_contact
    suppress_contact(claims["tenant_id"], claims["contact_id"], reason="unsubscribe")
    return {"unsubscribed": True}


@router.post("/calendar/meetings")
async def create_meeting(body: dict, user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    meeting_id = f"meeting:{time.time_ns()}"
    attendee = str(body.get("attendee", ""))
    organizer = str(user.get("email") or user.get("sub", ""))
    if not body.get("subject") or len(str(body["subject"])) > 200:
        raise HTTPException(422, "a meeting subject of at most 200 characters is required")
    try:
        ics = create_calendar_invite(
            uid=meeting_id, subject=str(body["subject"]),
            start=str(body.get("start", "")), end=str(body.get("end", "")),
            organizer=organizer, attendee=attendee)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    meeting = {"id": meeting_id, "subject": str(body["subject"]),
               "start": str(body["start"]), "end": str(body["end"]),
               "organizer": organizer, "attendee": attendee, "status": "local"}
    sync = {"status": "local_only", "synced": False}
    if body.get("sync_confirmed"):
        contact_id = str(body.get("contact_id", ""))
        consent = storage.get("consent_records", _tenant(user), contact_id)
        if (not contact_id or not consent or not consent.get("consented")
                or consent.get("purpose") not in {"calendar_invite", "calendar_sync"}):
            raise HTTPException(403, "recorded consent is required for external calendar sync")
        sync_key = str(body.get("idempotency_key", ""))
        if (cfg.CALENDAR_SYNC_ENABLED and cfg.CALENDAR_PROVIDER != "local"
                and (not sync_key or len(sync_key) > 200)):
            raise HTTPException(422, "a bounded idempotency_key is required for calendar sync")
        try:
            sync = await CalendarSync().sync(
                meeting, tenant_id=_tenant(user), idempotency_key=sync_key or meeting_id)
        except ProviderPolicyError as exc:
            raise HTTPException(503, str(exc)) from exc
    meeting["sync"] = sync
    storage.put("meetings", _tenant(user), meeting_id, meeting)
    return {"meeting": meeting, "ics": ics}


@router.post("/leads/{lead_id}/enrich")
async def enrich_lead(lead_id: str, body: dict, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES)
    lead = storage.get("leads", _tenant(user), lead_id)
    if lead is None:
        raise HTTPException(404, "lead not found")
    consent = storage.get("consent_records", _tenant(user), lead_id)
    suppression = storage.get("suppression_entries", _tenant(user), lead_id)
    if (not body.get("consent_confirmed") or not consent or not consent.get("consented")
            or consent.get("purpose") != "lead_enrichment"
            or suppression):
        raise HTTPException(403, "current consent and non-suppressed status are required")
    domain = str(lead.get("domain") or lead.get("website") or "")
    domain = re.sub(r"^https?://", "", domain).split("/", 1)[0]
    try:
        result = await LeadEnrichment().enrich(domain, tenant_id=_tenant(user))
    except ProviderPolicyError as exc:
        raise HTTPException(503, str(exc)) from exc
    if result.get("enriched"):
        result["data"] = scrub_external_secrets(result["data"])
        if len(json.dumps(result.get("data"), ensure_ascii=True)) > 32000:
            raise HTTPException(502, "enrichment response exceeds the 32 KB limit")
        lead["enrichment"] = {"data": result["data"], "tainted": True,
                              "received_at": time.time()}
        storage.put("leads", _tenant(user), lead_id, lead)
    return result


@router.post("/webhooks/providers/email")
async def provider_email_webhook(request: Request):
    body = await _provider_webhook_body(request, "email_webhook_signing_secret")
    tenant_id, event_id = str(body.get("tenant_id", "")), str(body.get("event_id", ""))
    if not event_id or len(event_id) > 200:
        raise HTTPException(422, "event_id is required and must not exceed 200 characters")
    event = str(body.get("event", "")).casefold()
    contact_id = str(body.get("contact_id", ""))
    if event in {"unsubscribe", "opt_out", "stop"} and (
            not contact_id or len(contact_id) > 200):
        raise HTTPException(422, "contact_id is required for an opt-out event")
    if event in {"unsubscribe", "opt_out", "stop"}:
        from .compliance import suppress_contact
        suppress_contact(tenant_id, contact_id, reason="provider_opt_out")
    if not storage.put_if_absent("email_events", tenant_id, "provider:" + event_id, {
            "id": event_id, "event": "received", "tainted": True,
            "content_received": bool(body.get("body"))}):
        return {"accepted": True, "duplicate": True}
    return {"accepted": True, "duplicate": False, "tainted": True}


@router.post("/webhooks/providers/voice")
async def provider_voice_webhook(request: Request):
    if request.headers.get("content-type", "").startswith(
            "application/x-www-form-urlencoded"):
        return await _twilio_voice_status_webhook(request)
    body = await _provider_webhook_body(request, "voice_webhook_signing_secret")
    tenant_id, event_id = str(body.get("tenant_id", "")), str(body.get("event_id", ""))
    if not event_id or len(event_id) > 200:
        raise HTTPException(422, "event_id is required and must not exceed 200 characters")
    event = str(body.get("event", "")).casefold()
    contact_id = str(body.get("contact_id", ""))
    if event in {"unsubscribe", "opt_out", "stop"} and (
            not contact_id or len(contact_id) > 200):
        raise HTTPException(422, "contact_id is required for an opt-out event")
    if event in {"unsubscribe", "opt_out", "stop"}:
        from .compliance import suppress_contact
        suppress_contact(tenant_id, contact_id, reason="provider_opt_out")
    if not storage.put_if_absent("email_events", tenant_id, "voice-provider:" + event_id, {
            "id": event_id, "event": str(body.get("event", ""))[:60]}):
        return {"accepted": True, "duplicate": True}
    transcript = scrub_provider_text(str(body.get("transcript", "")))
    return {"accepted": True, "duplicate": False, "transcript_received": bool(transcript),
            "transcript_persisted": False, "tainted": True}


@router.post("/webhooks/providers/voice/opt-out")
async def provider_voice_opt_out_webhook(request: Request):
    return await _twilio_voice_opt_out_webhook(request)


async def _twilio_voice_status_webhook(request: Request):
    tenant_id = request.query_params.get("tenant_id", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", tenant_id):
        raise HTTPException(422, "valid tenant_id query parameter is required")
    form = await _verified_twilio_form(request, tenant_id, opt_out=False)
    call_sid, status = str(form.get("CallSid", "")), str(form.get("CallStatus", ""))
    if not call_sid or len(call_sid) > 100 or not status or len(status) > 60:
        raise HTTPException(422, "CallSid and CallStatus are required")
    event_id = f"twilio-status:{call_sid}:{status}"
    storage.put_if_absent("email_events", tenant_id, event_id, {
        "id": event_id, "type": "voice_status", "event": status})
    return {"accepted": True}


async def _twilio_voice_opt_out_webhook(request: Request) -> Response:
    tenant_id = request.query_params.get("tenant_id", "")
    contact_id = request.query_params.get("contact_id", "")
    if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", tenant_id)
            or not contact_id or len(contact_id) > 200):
        raise HTTPException(422, "valid tenant_id and contact_id are required")
    form = await _verified_twilio_form(request, tenant_id, opt_out=True,
                                       contact_id=contact_id)
    call_sid = str(form.get("CallSid", ""))
    if not call_sid or len(call_sid) > 100:
        raise HTTPException(422, "CallSid is required")
    speech = str(form.get("SpeechResult", "")).casefold()
    digits = str(form.get("Digits", ""))
    opted_out = digits == "9" or bool(re.search(
        r"\b(?:stop|unsubscribe|remove me|opt[\s-]?out)\b", speech))
    if opted_out:
        from .compliance import suppress_contact
        suppress_contact(tenant_id, contact_id, reason="voice_opt_out")
        event_id = "voice-opt-out:" + hashlib.sha256(
            f"{tenant_id}:{contact_id}:{call_sid}".encode()).hexdigest()
        storage.put_if_absent("email_events", tenant_id, event_id, {
            "id": event_id, "type": "voice_opt_out", "contact_id": contact_id})
        xml = "<Response><Say>Your opt-out was recorded. Goodbye.</Say><Hangup/></Response>"
    else:
        xml = "<Response><Say>Thank you. Goodbye.</Say><Hangup/></Response>"
    return Response(content=xml, media_type="application/xml")


async def _verified_twilio_form(request: Request, tenant_id: str, *,
                                opt_out: bool, contact_id: str = ""):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > 100_000:
        raise HTTPException(413, "voice callback exceeds 100 KB")
    auth_token = TenantSecretStore().get(tenant_id, "twilio_auth_token")
    if auth_token is None and tenant_id == "default":
        auth_token = cfg.TWILIO_AUTH_TOKEN
    if not auth_token:
        raise HTTPException(503, "tenant Twilio callback credential is not configured")
    if not cfg.VOICE_WEBHOOK_URL:
        raise HTTPException(503, "VOICE_WEBHOOK_URL is not configured")
    callback_url = build_voice_callback_url(
        cfg.VOICE_WEBHOOK_URL, tenant_id=tenant_id,
        suffix="/opt-out" if opt_out else "",
        contact_id=contact_id if opt_out else "")
    form = await request.form()
    parameters = [(key, str(value)) for key, value in form.multi_items()]
    if not verify_twilio_signature(
            callback_url, parameters, request.headers.get("x-twilio-signature", ""),
            auth_token):
        raise HTTPException(401, "invalid Twilio callback signature")
    return form


async def _provider_webhook_body(request: Request, secret_name: str) -> dict:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > 1_000_000:
        raise HTTPException(413, "provider webhook payload exceeds 1 MB")
    raw = await request.body()
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(400, "invalid webhook payload") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "provider webhook payload must be an object")
    tenant_id = str(body.get("tenant_id", ""))
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", tenant_id):
        raise HTTPException(422, "tenant_id is required")
    secret = TenantSecretStore().get(tenant_id, secret_name)
    if secret is None and tenant_id == "default":
        secret = cfg.WEBHOOK_SIGNING_SECRET
    if secret is None:
        raise HTTPException(503, "tenant-specific webhook signing secret is not configured")
    if not verify_webhook_signature(
            raw, request.headers.get("x-finesse-signature", ""), secret):
        raise HTTPException(401, "invalid provider webhook signature")
    return body


_PROVIDER_SECRET_NAMES = {
    "smtp_password", "email_webhook_token", "twilio_account_sid", "twilio_auth_token",
    "twilio_caller_id",
    "enrichment_api_token", "calendar_api_token", "email_webhook_signing_secret",
    "voice_webhook_signing_secret",
}


@router.put("/settings/provider-secrets")
async def set_provider_secret(body: dict, user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, {"CEO", "COO"})
    name, secret = str(body.get("name", "")), body.get("secret")
    if name not in _PROVIDER_SECRET_NAMES or not isinstance(secret, str) or not secret:
        raise HTTPException(422, "a supported secret name and non-empty secret are required")
    if len(secret.encode("utf-8")) > 4096:
        raise HTTPException(422, "provider secret exceeds the 4096-byte limit")
    if name.endswith("signing_secret") and len(secret.encode("utf-8")) < 32:
        raise HTTPException(422, "webhook signing secrets must contain at least 32 bytes")
    try:
        TenantSecretStore().put(_tenant(user), name, secret)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    storage.put("audit_logs", _tenant(user), f"secret:{name}:{time.time_ns()}", {
        "event": "provider_secret_updated", "name": name, "actor_sub": user["sub"],
        "at": time.time()})
    return {"stored": True, "name": name, "secret_returned": False}


@router.delete("/settings/provider-secrets/{name}")
async def delete_provider_secret(name: str, user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, {"CEO", "COO"})
    if name not in _PROVIDER_SECRET_NAMES:
        raise HTTPException(404, "provider secret not found")
    deleted = TenantSecretStore().delete(_tenant(user), name)
    storage.put("audit_logs", _tenant(user), f"secret-delete:{name}:{time.time_ns()}", {
        "event": "provider_secret_deleted", "name": name, "actor_sub": user["sub"],
        "at": time.time()})
    return {"deleted": deleted, "name": name}


@router.post("/compliance/check")
async def compliance_check(body: dict, user: dict = Depends(current_sales_user)):
    contact_id = str(body.get("contact_id", ""))
    consent = storage.get("consent_records", _tenant(user), contact_id)
    suppressed = storage.get("suppression_entries", _tenant(user), contact_id)
    return {"eligible": bool(consent and consent.get("consented") and not suppressed),
            "consented": bool(consent and consent.get("consented")),
            "suppressed": bool(suppressed)}


@router.get("/suppression-list")
async def suppression_list(user: dict = Depends(current_sales_user)):
    return {"items": storage.list("suppression_entries", _tenant(user), limit=1000)}


@router.get("/catalog/repositories")
async def catalog_repositories(user: dict = Depends(current_sales_user)):
    _require_role(user, _READ_ROLES)
    return {"repositories": list(REPOSITORY_SEEDS)}


@router.post("/catalog/repositories/certify")
async def certify_repository(body: dict, user: dict = Depends(current_sales_user)):
    _require_role(user, {"CEO", "Security Auditor"})
    name = str(body.get("full_name", ""))
    if not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", name):
        raise HTTPException(422, "full_name must use owner/repository syntax")
    evidence = body.get("evidence", {})
    if not isinstance(evidence, dict):
        raise HTTPException(422, "evidence must be an object")
    result = certify_candidate(evidence)
    storage.put("catalog_repositories", _tenant(user), name,
                {"full_name": name, **result})
    return {"full_name": name, **result}


@router.get("/memory/patterns")
async def memory_patterns(user: dict = Depends(current_sales_user)):
    owner = user["sub"]
    macros = [tool.name for tool in mcp.all()
              if tool.name.startswith("learned_macro_")
              and getattr(tool, "tenant_id", None) == _tenant(user)
              and (getattr(tool, "owner_sub", None) == owner
                   or user.get("role") in {"CEO", "COO"})]
    return {"learned_macro_tools": macros, "items": []}


@router.post("/security/verify-target")
async def security_verify_target(body: dict, user: dict = Depends(current_sales_user)):
    _require_role(user, _CAMPAIGN_ROLES | {"Security Auditor"})
    domain = str(body.get("domain", ""))
    observed = body.get("observed_value")
    if not observed:
        challenge = create_target_challenge(domain)
        storage.put("gatekeeper_approvals", _tenant(user), "target:" + challenge["domain"], {
            "id": "target:" + challenge["domain"], "domain": challenge["domain"],
            "challenge": challenge, "verified": False,
        })
        return {"challenge": challenge, "verified": False}
    challenge = body.get("challenge")
    if not isinstance(challenge, dict):
        raise HTTPException(422, "challenge object is required")
    source = body.get("source", "")
    verified = verify_target_challenge(challenge, str(observed), source=source)
    if verified and challenge.get("domain") == domain.rstrip(".").lower():
        storage.put("gatekeeper_approvals", _tenant(user), "target:" + domain.lower(), {
            "id": "target:" + domain.lower(), "domain": domain.lower(),
            "verified": True, "expires_at": int(challenge["issued_at"]) + 900,
        })
    return {"verified": verified}


@router.post("/security/scans")
async def prepare_security_scan(body: dict, user: dict = Depends(current_sales_user)):
    _require_not_stopped()
    _require_role(user, {"CEO", "COO", "Security Auditor"})
    domain = str(body.get("domain", "")).rstrip(".").lower()
    authorization = storage.get(
        "gatekeeper_approvals", _tenant(user), "target:" + domain) if domain else None
    if (not body.get("authorization_confirmed") or not authorization
            or not authorization.get("verified")
            or authorization.get("expires_at", 0) < time.time()):
        raise HTTPException(403, "verified target ownership and written authorization are required")
    if not body.get("safe_harbor_attested") or not body.get("rfc9116_attested"):
        raise HTTPException(403, "safe-harbor and RFC 9116 attestations are required")
    tool_name = str(body.get("tool", "nuclei"))
    try:
        args = safe_scan_profile(tool_name, list(body.get("args", [])))
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    scan_id = str(time.time_ns())
    scan = {"id": scan_id, "status": "AUTHORIZED_DRY_RUN_PLAN", "executed": False,
            "registered_tools": 16, "tool": tool_name, "args": args, "dry_run": True}
    storage.put("scan_tasks", _tenant(user), scan_id, scan)
    return scan


@router.get("/security/tools")
async def security_tools(user: dict = Depends(current_sales_user)):
    _require_role(user, {"CEO", "COO", "Security Auditor"})
    from ..security.toolchain import SECURITY_TOOLS
    return {"tools": [tool.__dict__ for tool in SECURITY_TOOLS]}


@router.post("/admin/emergency-stop")
async def emergency_stop(user: dict = Depends(current_sales_user)):
    _require_role(user, {"CEO"})
    activate_emergency_stop()
    return {"active": True}


@router.post("/privacy/consent")
async def record_consent(body: ConsentIn, user: dict = Depends(current_sales_user)):
    record = {"contact_id": body.contact_id, "purpose": body.purpose,
              "consented": body.consented, "actor_sub": user["sub"],
              "evidence_reference": body.evidence_reference,
              "recorded_at": time.time()}
    storage.put("consent_records", _tenant(user), body.contact_id, record)
    if not body.consented:
        from .compliance import suppress_contact
        suppress_contact(_tenant(user), body.contact_id, reason="consent_withdrawn")
    return {"recorded": True, "consented": record["consented"]}


@router.delete("/privacy/tenant-data")
async def erase_tenant_data(body: dict, user: dict = Depends(current_sales_user)):
    _require_role(user, {"CEO", "COO"})
    if body.get("confirm_tenant_id") != _tenant(user):
        raise HTTPException(400, "explicit matching tenant confirmation is required")
    if user.get("sub") != body.get("actor_sub"):
        raise HTTPException(403, "requesting actor confirmation did not match")
    deleted = storage.delete_tenant(_tenant(user))
    vectors_deleted = await vector_store.delete_tenant(_tenant(user))
    return {"deleted_records": deleted, "deleted_vectors": vectors_deleted,
            "tenant_id": _tenant(user)}
