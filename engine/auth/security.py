"""JWT + password hashing. Thin wrappers so the rest of the code stays clean."""
from __future__ import annotations
import time
import hashlib
import json
import secrets
import threading
import re
from collections import defaultdict
from typing import Optional

import jwt
import bcrypt

from ..config import cfg
from ..db.storage import storage


class LoginThrottle:
    """Account/IP sliding-window throttle with an optional Redis shared backend."""

    def __init__(self, limit: int = 5, window_s: int = 900, *,
                 redis_client=None, redis_url: str | None = None):
        self.limit = limit
        self.window_s = window_s
        self._by_ip: dict[str, list[float]] = {}
        self._by_account: dict[str, list[float]] = {}
        self._lockout_until: dict[str, float] = {}
        self._strikes: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()
        self._redis = redis_client
        if self._redis is None and (redis_url or cfg.REDIS_URL):
            try:
                import redis
            except ImportError as exc:
                raise RuntimeError("REDIS_URL is set but the redis package is unavailable") from exc
            self._redis = redis.Redis.from_url(redis_url or cfg.REDIS_URL, decode_responses=True)

    @staticmethod
    def normalize_account(account: str) -> str:
        return account.strip().casefold()

    def _prune(self, now: float) -> None:
        for attempts in (self._by_ip, self._by_account):
            expired = []
            for key, stamps in attempts.items():
                current = [stamp for stamp in stamps if now - stamp < self.window_s]
                if current:
                    attempts[key] = current
                else:
                    expired.append(key)
            for key in expired:
                del attempts[key]

    @staticmethod
    def _account_key(account: str) -> str:
        digest = hashlib.sha256(account.encode("utf-8")).hexdigest()
        return f"rl:login:acct:{digest}"

    @staticmethod
    def _redis_key(kind: str, identity: str) -> str:
        return (LoginThrottle._account_key(identity) if kind == "acct"
                else f"rl:login:ip:{identity}")

    def _redis_allowed(self, ip: str | None, account: str) -> bool:
        now = time.time()
        for kind, identity in (("ip", ip or ""), ("acct", account)):
            if not identity:
                continue
            key = self._redis_key(kind, identity)
            if self._redis.exists(key + ":lock"):
                return False
            self._redis.zremrangebyscore(key, 0, now - self.window_s)
            if self._redis.zcard(key) >= self.limit:
                return False
        return True

    def allowed(self, *, ip: str | None = None, account: str | None = None) -> bool:
        normalized = self.normalize_account(account) if account else ""
        if self._redis is not None:
            return self._redis_allowed(ip, normalized)
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            if any(self._lockout_until.get(key, 0) > now for key in (ip, normalized) if key):
                return False
            for key in (ip, normalized):
                locked_until = self._lockout_until.get(key) if key else None
                if locked_until is not None and locked_until <= now:
                    self._lockout_until.pop(key, None)
                    self._by_ip.pop(key, None)
                    self._by_account.pop(key, None)
            return ((not ip or len(self._by_ip.get(ip, ())) < self.limit)
                    and (not normalized
                         or len(self._by_account.get(normalized, ())) < self.limit))

    def failed(self, *, ip: str | None = None, account: str | None = None) -> None:
        normalized = self.normalize_account(account) if account else ""
        if self._redis is not None:
            now = time.time()
            for kind, identity in (("ip", ip or ""), ("acct", normalized)):
                if not identity:
                    continue
                key = self._redis_key(kind, identity)
                self._redis.zadd(key, {secrets.token_hex(8): now})
                self._redis.expire(key, self.window_s)
                self._redis.zremrangebyscore(key, 0, now - self.window_s)
                if self._redis.zcard(key) >= self.limit:
                    strikes = self._redis.incr(key + ":strikes")
                    self._redis.expire(key + ":strikes", self.window_s * 4)
                    lockout = min(self.window_s, 30 * (2 ** min(strikes - 1, 5)))
                    self._redis.setex(key + ":lock", lockout, "1")
                    self._redis.delete(key)
            return
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            for key, attempts in ((ip, self._by_ip), (normalized, self._by_account)):
                if not key:
                    continue
                values = attempts.setdefault(key, [])
                values.append(now)
                if len(values) >= self.limit:
                    self._strikes[key] += 1
                    lockout = min(self.window_s, 30 * (2 ** min(self._strikes[key] - 1, 5)))
                    self._lockout_until[key] = now + lockout
                    attempts.pop(key, None)

    def succeeded(self, *, ip: str | None = None, account: str | None = None) -> None:
        normalized = self.normalize_account(account) if account else ""
        if self._redis is not None:
            for kind, identity in (("ip", ip or ""), ("acct", normalized)):
                if identity:
                    key = self._redis_key(kind, identity)
                    self._redis.delete(key, key + ":lock", key + ":strikes")
            return
        with self._lock:
            if ip:
                self._by_ip.pop(ip, None)
                self._lockout_until.pop(ip, None)
                self._strikes.pop(ip, None)
            if normalized:
                self._by_account.pop(normalized, None)
                self._lockout_until.pop(normalized, None)
                self._strikes.pop(normalized, None)


def _b(pw: str) -> bytes:
    # bcrypt hard-limits secrets to 72 bytes; truncate deterministically.
    return pw.encode("utf-8")[:72]


def hash_pw(pw: str) -> str:
    return bcrypt.hashpw(_b(pw), bcrypt.gensalt()).decode("utf-8")


def verify_pw(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(_b(pw), hashed.encode("utf-8"))
    except Exception:  # noqa: BLE001
        return False


def make_token(email: str, role: str, tier: int, tenant_id: str = "default", *,
               amr: tuple[str, ...] | list[str] = ("pwd",)) -> str:
    if cfg.JWT_ALGORITHM not in {"HS256", "EDDSA"}:
        raise RuntimeError("JWT_ALGORITHM must be HS256 or EdDSA")
    if not isinstance(tenant_id, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9_-]{0,127}", tenant_id):
        raise ValueError("tenant_id must use lowercase letters, digits, hyphens, or underscores")
    now = int(time.time())
    payload = {
        "sub": email, "role": role, "tier": tier, "tenant_id": tenant_id,
        "amr": list(amr), "iat": now,
        "jti": secrets.token_urlsafe(18),
        "exp": now + cfg.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }
    if cfg.JWT_ALGORITHM == "EDDSA":
        from ..security.jwks_manager import jwks_manager
        token = jwks_manager.sign(payload)
    else:
        token = jwt.encode(payload, cfg.JWT_SECRET, algorithm="HS256")
    storage.put("auth_sessions", tenant_id, payload["jti"], {
        "sub": email, "status": "ACTIVE", "expires_at": payload["exp"],
    })
    return token


def mfa_required_for(tenant_id: str, tier: int) -> bool:
    if tier >= 3:
        return True
    tenant_id = str(tenant_id or "default")
    policy = storage.get("tenant_identity_settings", tenant_id, tenant_id)
    return bool(policy and policy.get("require_mfa"))


def make_mfa_challenge(user, *, enrollment_required: bool) -> dict:
    """Create a tenant-bound, five-minute, single-use password-stage challenge."""
    tenant_id = str(user.tenant_id)
    now = int(time.time())
    for _ in range(3):
        jti = secrets.token_urlsafe(24)
        expires_at = now + 300
        record = {"status": "ISSUED", "purpose": "mfa_login", "sub": user.email,
                  "tenant_id": tenant_id, "expires_at": expires_at,
                  "enrollment_required": enrollment_required}
        if storage.put_if_absent("auth_challenges", tenant_id, jti, record):
            payload = {
                "sub": user.email, "role": user.role, "tier": user.tier,
                "tenant_id": tenant_id, "amr": ["pwd"], "mfa_pending": True,
                "mfa_enrollment_required": enrollment_required,
                "purpose": "mfa_login", "jti": jti, "iat": now, "nbf": now,
                "exp": expires_at,
            }
            if cfg.JWT_ALGORITHM == "EDDSA":
                from ..security.jwks_manager import jwks_manager
                token = jwks_manager.sign(payload)
            else:
                token = jwt.encode(payload, cfg.JWT_SECRET, algorithm="HS256")
            return {"mfa_required": True, "challenge_token": token,
                    "enrollment_required": enrollment_required, "expires_in": 300}
    raise RuntimeError("could not reserve an MFA challenge")


def build_login_response(user, *, token_field: str = "access_token") -> dict:
    """Issue password sessions or a step-up challenge according to tenant policy."""
    if mfa_required_for(user.tenant_id, user.tier):
        from ..security.mfa import mfa_service

        status = mfa_service.status(user.tenant_id, user.email)
        challenge = make_mfa_challenge(user, enrollment_required=not status["enrolled"])
        return {**challenge, "token_type": "bearer", "user": user.public()}
    return {token_field: make_token(user.email, user.role, user.tier, user.tenant_id),
            "token_type": "bearer", "user": user.public()}


def consume_mfa_challenge(payload: dict) -> bool:
    """Atomically consume a valid challenge after its factor has been verified."""
    if (payload.get("purpose") != "mfa_login" or payload.get("mfa_pending") is not True
            or payload.get("tier", 0) < 1 or "mfa" in payload.get("amr", [])):
        return False
    record = storage.take_once("auth_challenges", str(payload.get("tenant_id", "")),
                               str(payload.get("jti", "")))
    return bool(record and record.get("purpose") == "mfa_login"
                and record.get("sub") == payload.get("sub"))


def decode_token(token: str) -> Optional[dict]:
    try:
        if cfg.JWT_ALGORITHM == "EDDSA":
            from ..security.jwks_manager import jwks_manager
            payload = jwks_manager.verify(token)
        elif cfg.JWT_ALGORITHM == "HS256":
            payload = jwt.decode(token, cfg.JWT_SECRET, algorithms=["HS256"])
        else:
            return None
        tenant_id, jti = payload.get("tenant_id"), payload.get("jti")
        if not isinstance(tenant_id, str) or not re.fullmatch(
                r"[a-z0-9][a-z0-9_-]{0,127}", tenant_id):
            return None
        if tenant_id and jti:
            revoked = storage.get("revoked_sessions", tenant_id, jti)
            if revoked and revoked.get("status") == "REVOKED":
                return None
        return payload
    except Exception:  # noqa: BLE001
        return None


def make_gatekeeper_approval(email: str, tool: str, args: dict, *,
                             tenant_id: str = "default", ttl_s: int = 900) -> str:
    """Mint a short-lived, action-bound approval after an authenticated human confirms."""
    if ttl_s < 1 or ttl_s > 900:
        raise ValueError("Gatekeeper approval TTL must be between 1 and 900 seconds")
    now = int(time.time())
    nonce = secrets.token_urlsafe(24)
    args_hash = hashlib.sha256(
        json.dumps(args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    record = {
        "nonce": nonce, "tenant_id": tenant_id, "requester_sub": email,
        "tool_name": tool, "args_sha256": args_hash, "status": "ISSUED",
        "expires_at": now + ttl_s,
    }
    if cfg.REDIS_URL:
        import redis
        client = redis.Redis.from_url(cfg.REDIS_URL, decode_responses=True)
        created = client.set(_gatekeeper_redis_key(tenant_id, nonce),
                             json.dumps(record, separators=(",", ":")), nx=True, ex=ttl_s)
        if not created:
            raise RuntimeError("could not reserve a unique Gatekeeper approval nonce")
    else:
        storage.put("gatekeeper_approvals", tenant_id, nonce, record)
    payload = {
        "sub": email, "purpose": "gatekeeper_approval", "tool": tool,
        "args_sha256": args_hash, "tenant_id": tenant_id,
        "nonce": nonce, "iat": now, "exp": now + ttl_s,
    }
    return jwt.encode(payload, cfg.JWT_SECRET, algorithm="HS256")


def verify_gatekeeper_approval(token: str, email: str, tool: str, args: dict, *,
                               tenant_id: str = "default") -> bool:
    try:
        payload = jwt.decode(token, cfg.JWT_SECRET, algorithms=["HS256"])
    except Exception:  # noqa: BLE001
        return False
    expected = hashlib.sha256(
        json.dumps(args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if not (payload.get("purpose") == "gatekeeper_approval"
            and payload.get("sub") == email and payload.get("tool") == tool
            and payload.get("tenant_id") == tenant_id
            and payload.get("args_sha256") == expected):
        return False
    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        return False
    expected_record = {
        "nonce": nonce, "requester_sub": email, "tool_name": tool,
        "args_sha256": expected, "status": "CONSUMED",
    }
    if cfg.REDIS_URL:
        import redis
        client = redis.Redis.from_url(cfg.REDIS_URL, decode_responses=True)
        key = _gatekeeper_redis_key(tenant_id, nonce)
        consume_script = """
        local raw = redis.call('GET', KEYS[1])
        if not raw then return 0 end
        local record = cjson.decode(raw)
        if record.nonce ~= ARGV[1] or record.tenant_id ~= ARGV[2]
          or record.requester_sub ~= ARGV[3] or record.tool_name ~= ARGV[4]
          or record.args_sha256 ~= ARGV[5] or record.status ~= 'ISSUED' then return 0 end
        redis.call('DEL', KEYS[1])
        return 1
        """
        try:
            return bool(client.eval(consume_script, 1, key, nonce, tenant_id,
                                    email, tool, expected))
        except redis.RedisError:
            return False
    return storage.consume_once("gatekeeper_approvals", tenant_id, nonce, expected_record)


def _gatekeeper_redis_key(tenant_id: str, nonce: str) -> str:
    tenant_digest = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()
    return f"finesse:gatekeeper:{tenant_digest}:{nonce}"
