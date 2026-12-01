"""Authenticated feature smoke test for a running FINESSE API.

Exercises the real HTTP surfaces (login/MFA, runtime, RAG, orchestration,
sales dry-run, consulting catalog and WebSocket tickets) without contacting any
external provider. Provider/model-dependent routes are reported but non-fatal
unless --require-provider-features is passed.

Example:
    python scripts/feature_smoke.py \
        --email ceo@example.invalid --password 'local-test-password'
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def _details(value: Any, limit: int = 300) -> str:
    text = json.dumps(value, default=str, ensure_ascii=False) if not isinstance(value, str) else value
    return text[:limit] + ("..." if len(text) > limit else "")


def request(method: str, url: str, *, token: str | None = None,
            body: Any = None, timeout: float = 30.0) -> tuple[int, Any, dict[str, str]]:
    payload = None
    headers = {"Accept": "application/json", "User-Agent": "finesse-feature-smoke/1.0"}
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=payload, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read(500_000).decode("utf-8", "replace")
            content_type = response.headers.get("Content-Type", "")
            parsed: Any = json.loads(raw) if raw and "json" in content_type else raw
            return response.status, parsed, dict(response.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read(50_000).decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = raw
        return exc.code, parsed, dict(exc.headers)


def totp(secret_b32: str, now: float | None = None) -> str:
    padded = secret_b32 + "=" * ((8 - len(secret_b32) % 8) % 8)
    secret = base64.b32decode(padded, casefold=True)
    counter = int((now if now is not None else time.time()) // 30)
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(binary % 1_000_000).zfill(6)


def record(results: list[dict[str, Any]], name: str, ok: bool, detail: str,
           *, fatal: bool = True) -> None:
    results.append({"check": name, "ok": bool(ok), "fatal": fatal, "detail": detail})


def save_mfa_secret(path: str | None, secret: str) -> None:
    """Persist the enrolled TOTP seed for repeat smoke runs without printing it."""
    if not path:
        return
    target = Path(path)
    lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    lines = [line for line in lines if not line.startswith("FINESSE_MFA_SECRET=")]
    lines.append("FINESSE_MFA_SECRET=" + secret)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        target.chmod(0o600)
    except OSError:
        pass


def expect(results: list[dict[str, Any]], name: str, status: int, body: Any,
           *, fatal: bool = True, predicate: Any = None, note: str = "") -> bool:
    ok = status == 200 and (predicate(body) if predicate else True)
    detail = f"HTTP {status}" + (f"; {note}" if note else "")
    if not ok:
        detail += f"; body={_details(body)}"
    record(results, name, ok, detail, fatal=fatal)
    return ok


def login(base: str, email: str, password: str, tenant: str,
          mfa_secret: str | None, results: list[dict[str, Any]],
          timeout: float, save_secret_to: str | None = None) -> str | None:
    status, body, _ = request(
        "POST", base + "/api/v1/auth/login",
        body={"email": email, "password": password, "tenant_id": tenant},
        timeout=timeout)
    if status != 200:
        record(results, "auth.login", False, f"HTTP {status}; body={_details(body)}")
        return None

    if not body.get("mfa_required"):
        token = body.get("access_token") or body.get("token")
        record(results, "auth.login", bool(token), "direct JWT issued")
        return token or None

    challenge = body.get("challenge_token")
    enrollment = bool(body.get("enrollment_required"))
    secret = mfa_secret
    if enrollment:
        status, enrolled, _ = request(
            "POST", base + "/api/auth/mfa/enroll", token=challenge, timeout=timeout)
        if status != 200 or not enrolled.get("secret"):
            record(results, "auth.mfa_enroll", False,
                   f"HTTP {status}; body={_details(enrolled)}")
            return None
        secret = enrolled["secret"]
        save_mfa_secret(save_secret_to, secret)
        record(results, "auth.mfa_enroll", True, "new TOTP seed enrolled")
    elif not secret:
        record(results, "auth.mfa_secret", False,
               "MFA is already enrolled; set FINESSE_MFA_SECRET or use a fresh data dir")
        return None

    status, verified, _ = request(
        "POST", base + "/api/auth/mfa/verify", token=challenge,
        body={"code": totp(secret)}, timeout=timeout)
    if status == 401 and "replayed" in _details(verified).lower():
        # A factor rejects reuse of a TOTP counter. Wait for the next 30s window
        # and retry the still-valid password-stage challenge.
        time.sleep(30 - (time.time() % 30) + 1)
        status, verified, _ = request(
            "POST", base + "/api/auth/mfa/verify", token=challenge,
            body={"code": totp(secret)}, timeout=timeout)
    token = verified.get("access_token") or verified.get("token") if status == 200 else None
    record(results, "auth.mfa_verify", bool(token),
           f"HTTP {status}" + ("" if token else f"; body={_details(verified)}"))
    return token or None


def check_ws(base: str, token: str, results: list[dict[str, Any]]) -> None:
    try:
        from websockets.sync.client import connect  # type: ignore[import-not-found]
    except ImportError:
        record(results, "ws.connect", False, "websockets package not installed",
               fatal=False)
        return

    status, ticket_body, _ = request("POST", base + "/api/ws-ticket", token=token)
    ticket = ticket_body.get("ticket") if status == 200 else None
    record(results, "ws.ticket", bool(ticket),
           f"HTTP {status}" + ("" if ticket else f"; body={_details(ticket_body)}"))
    if not ticket:
        return

    uri = "ws" + base[4:] + "/ws?ticket=" + urllib.parse.quote(ticket)
    try:
        with connect(uri, origin=base, open_timeout=5, close_timeout=2):
            pass
        record(results, "ws.connect", True, "authenticated origin-checked handshake")
    except Exception as exc:  # noqa: BLE001 - diagnostic script
        record(results, "ws.connect", False, f"{type(exc).__name__}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.getenv("FINESSE_BASE_URL", "http://127.0.0.1:8600"))
    parser.add_argument("--email", default=os.getenv("CEO_EMAIL", "ceo@sastrava.ai"))
    parser.add_argument("--password", default=os.getenv("CEO_PASSWORD", ""))
    parser.add_argument("--tenant-id", default="default")
    parser.add_argument("--mfa-secret", default=os.getenv("FINESSE_MFA_SECRET", ""))
    parser.add_argument("--save-mfa-secret-to", default="",
                        help="append the enrolled TOTP seed to this existing env file")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--require-provider-features", action="store_true",
                        help="make orchestration/LLM routes fatal")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    if not args.password:
        print("ERROR: pass --password or set CEO_PASSWORD", file=sys.stderr)
        return 2

    results: list[dict[str, Any]] = []
    provider_fatal = args.require_provider_features

    token = login(base, args.email, args.password, args.tenant_id,
                  args.mfa_secret or None, results, args.timeout,
                  args.save_mfa_secret_to or None)
    if not token:
        print(json.dumps({"ok": False, "checks": results}, indent=2))
        return 1

    expect(results, "runtime", *request("GET", base + "/api/v1/platform/runtime",
                                        timeout=args.timeout)[:2],
           predicate=lambda b: b.get("setup_ready") is True)
    expect(results, "auth.me", *request("GET", base + "/api/me", token=token,
                                        timeout=args.timeout)[:2],
           predicate=lambda b: str(b.get("email", "")).lower() == args.email.lower(),
           note="identity matched")
    expect(results, "status", *request("GET", base + "/api/status", token=token,
                                       timeout=args.timeout)[:2],
           predicate=lambda b: "backend" in b)
    expect(results, "workspace", *request("GET", base + "/workspace/",
                                          timeout=args.timeout)[:2],
           predicate=lambda b: "root" in b.lower())

    marker = "FINESSE-SMOKE-" + secrets.token_hex(6)
    status, injected, _ = request(
        "POST", base + "/api/inject/text", token=token,
        body={"title": "Full-environment smoke note",
              "text": f"{marker} verifies tenant-scoped RAG indexing and retrieval.",
              "sensitivity": "internal"}, timeout=args.timeout)
    expect(results, "rag.inject", status, injected,
           predicate=lambda b: bool((b.get("indexed") or {}).get("chunks")))

    status, found, _ = request(
        "POST", base + "/api/tools/call", token=token,
        body={"name": "vault_search", "args": {"query": marker, "limit": 5},
              "approve": False}, timeout=args.timeout)
    expect(results, "rag.search", status, found,
           predicate=lambda b: b.get("ok") is True and bool(b.get("data")),
           note=f"marker={marker}, returned={len(found.get('data') or []) if isinstance(found, dict) else 0}")

    expect(results, "catalog.consulting", *request(
        "GET", base + "/api/sastrava/catalog", token=token, timeout=args.timeout)[:2],
        predicate=lambda b: bool(b.get("services")))
    status, services, _ = request("GET", base + "/api/v1/services", token=token,
                                  timeout=args.timeout)
    service_id = ""
    if status == 200 and services.get("services"):
        first = services["services"][0]
        service_id = str(first.get("id") or first.get("service_id") or "")
    expect(results, "catalog.services", status, services,
           predicate=lambda _b: bool(service_id), note=f"service_id={service_id}")

    expect(results, "orchestra.swarms", *request(
        "GET", base + "/api/swarms", token=token, timeout=args.timeout)[:2],
        predicate=lambda b: isinstance(b.get("sessions"), (list, dict)) or "active" in b)
    expect(results, "jobs.dlq", *request(
        "GET", base + "/api/v1/jobs/dlq", token=token, timeout=args.timeout)[:2],
        predicate=lambda b: isinstance(b.get("queue"), list))

    if service_id:
        status, leads, _ = request(
            "POST", base + "/api/v1/leads/generate", token=token,
            body={"service_id": service_id, "geography": "Sandbox Region",
                  "industry": "startup", "count": 2}, timeout=args.timeout)
        lead_rows = leads.get("leads") or []
        expect(results, "sales.leads.generate", status, leads,
               predicate=lambda b: b.get("sandbox") is True and bool(lead_rows))

        status, campaign, _ = request(
            "POST", base + "/api/v1/campaigns", token=token,
            body={"name": "Kaggle smoke campaign", "service_id": service_id,
                  "lead_ids": [str(x["id"]) for x in lead_rows if x.get("id")]},
            timeout=args.timeout)
        campaign_id = str(campaign.get("id") or "") if status == 200 else ""
        expect(results, "sales.campaign.create", status, campaign,
               predicate=lambda b: b.get("status") == "draft" and b.get("delivery_enabled") is False)

        if campaign_id:
            status, approved, _ = request(
                "POST", base + f"/api/v1/campaigns/{campaign_id}/approve",
                token=token, timeout=args.timeout)
            expect(results, "sales.campaign.approve", status, approved,
                   predicate=lambda b: b.get("status") == "approved")

            status, email, _ = request(
                "POST", base + f"/api/v1/email/campaigns/{campaign_id}/start",
                token=token, timeout=args.timeout)
            expect(results, "sales.email.dry_run", status, email,
                   predicate=lambda b: b.get("dry_run") is True and b.get("sent") is False)

            command = f"Call campaign {campaign_id} for Software Development in Sandbox Region"
            status, voice, _ = request(
                "POST", base + f"/api/v1/voice/campaigns/{campaign_id}/start",
                token=token, body={"command": command, "confirmed": True,
                                   "tainted": False}, timeout=args.timeout)
            expect(results, "sales.voice.dry_run", status, voice,
                   predicate=lambda b: b.get("dry_run") is True
                   or b.get("status") in {"dry_run_only", "awaiting_confirmation"})

    status, conjunction, _ = request(
        "POST", base + "/api/v1/orchestra/conjunction", token=token,
        body={"command": "Summarize available FINESSE capabilities",
              "tainted": False, "sensitivity": "internal"}, timeout=args.timeout)
    expect(results, "orchestra.conjunction", status, conjunction,
           predicate=lambda b: "stage" in b or "final_response" in b,
           fatal=provider_fatal, note="provider/model dependent when enabled")

    status, intake, _ = request(
        "POST", base + "/api/sastrava/intake", token=token,
        body={"service_line": "software_delivery",
              "brief": "Describe a safe software delivery engagement.",
              "organization": "Smoke Test", "objective": "Verify consulting intake",
              "audience": "operators", "constraints": [], "sensitivity": "internal"},
        timeout=args.timeout)
    expect(results, "consulting.intake", status, intake,
           predicate=lambda b: b.get("service_line") == "software_delivery",
           fatal=provider_fatal, note="provider/model dependent when enabled")

    check_ws(base, token, results)

    passed = sum(1 for item in results if item["ok"])
    failed = [item for item in results if not item["ok"] and item["fatal"]]
    report = {"ok": not failed, "passed": passed, "total": len(results),
              "provider_features_required": provider_fatal, "checks": results}
    print(json.dumps(report, indent=2))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
