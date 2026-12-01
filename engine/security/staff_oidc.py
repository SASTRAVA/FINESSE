"""Fail-closed OIDC verification for narrowly scoped SASTRAVA staff approvals."""
from __future__ import annotations

import threading
import time
from urllib.parse import urlsplit

import httpx
import jwt
from jwt import PyJWTError

from ..config import cfg

_ASYMMETRIC_ALGORITHMS = {"EdDSA", "ES256", "ES384", "PS256", "RS256", "RS384"}
_MAX_JWKS_BYTES = 1024 * 1024
_JWKS_CACHE_SECONDS = 300


class StaffOIDCConfigurationError(ValueError):
    """Staff OIDC is not configured with trusted verification settings."""


class StaffOIDCVerificationError(ValueError):
    """A staff identity token could not be verified."""


class StaffOIDCVerifier:
    def __init__(self, *, config=cfg, jwks_loader=None):
        self.config = config
        self._jwks_loader = jwks_loader or self._fetch_jwks
        self._jwks: dict | None = None
        self._jwks_expires_at = 0.0
        self._cached_jwks_url = ""
        self._lock = threading.Lock()

    def _settings(self) -> tuple[str, str, str, str, str]:
        issuer = str(self.config.STAFF_OIDC_ISSUER or "").strip()
        audience = str(self.config.STAFF_OIDC_AUDIENCE or "").strip()
        jwks_url = str(self.config.STAFF_OIDC_JWKS_URL or "").strip()
        staff_claim = str(self.config.STAFF_OIDC_STAFF_ID_CLAIM or "").strip()
        algorithm = str(self.config.STAFF_OIDC_ALGORITHM or "").strip()
        try:
            issuer_parts = urlsplit(issuer)
            jwks_parts = urlsplit(jwks_url)
        except ValueError as exc:
            raise StaffOIDCConfigurationError(
                "staff OIDC issuer or JWKS URL is invalid") from exc
        if (not issuer or issuer_parts.scheme != "https" or not issuer_parts.netloc
                or issuer_parts.query or issuer_parts.fragment):
            raise StaffOIDCConfigurationError(
                "STAFF_OIDC_ISSUER must be a valid HTTPS issuer URL")
        if (not audience or len(audience) > 512
                or any(ord(char) < 32 for char in audience)):
            raise StaffOIDCConfigurationError("STAFF_OIDC_AUDIENCE is invalid")
        if (jwks_parts.scheme != "https" or not jwks_parts.netloc
                or jwks_parts.query or jwks_parts.fragment):
            raise StaffOIDCConfigurationError(
                "STAFF_OIDC_JWKS_URL must be a valid HTTPS URL")
        if not staff_claim or len(staff_claim) > 128 or any(
                ord(char) < 33 for char in staff_claim):
            raise StaffOIDCConfigurationError(
                "STAFF_OIDC_STAFF_ID_CLAIM is invalid")
        if algorithm not in _ASYMMETRIC_ALGORITHMS:
            raise StaffOIDCConfigurationError(
                "STAFF_OIDC_ALGORITHM must pin an approved asymmetric algorithm")
        return issuer, audience, jwks_url, staff_claim, algorithm

    @staticmethod
    def _fetch_jwks(url: str) -> dict:
        try:
            with httpx.Client(timeout=5.0, follow_redirects=False) as client:
                response = client.get(url)
                response.raise_for_status()
                if len(response.content) > _MAX_JWKS_BYTES:
                    raise StaffOIDCVerificationError("staff OIDC JWKS exceeds the size limit")
                document = response.json()
        except StaffOIDCVerificationError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise StaffOIDCVerificationError("staff OIDC JWKS is unavailable or invalid") from exc
        if (not isinstance(document, dict) or not isinstance(document.get("keys"), list)
                or not document["keys"] or len(document["keys"]) > 100):
            raise StaffOIDCVerificationError("staff OIDC JWKS has an invalid key set")
        return document

    def _get_jwks(self, jwks_url: str, *, refresh: bool = False) -> dict:
        with self._lock:
            if (not refresh and self._jwks and self._cached_jwks_url == jwks_url
                    and self._jwks_expires_at > time.monotonic()):
                return self._jwks
            document = self._jwks_loader(jwks_url)
            self._jwks = document
            self._cached_jwks_url = jwks_url
            self._jwks_expires_at = time.monotonic() + _JWKS_CACHE_SECONDS
            return document

    def verify(self, token: str) -> str:
        issuer, audience, jwks_url, staff_claim, algorithm = self._settings()
        if not isinstance(token, str) or not token or len(token) > 16_384:
            raise StaffOIDCVerificationError("staff OIDC token is missing or oversized")
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if (header.get("alg") != algorithm or algorithm not in _ASYMMETRIC_ALGORITHMS
                    or not isinstance(kid, str) or not kid or len(kid) > 256):
                raise StaffOIDCVerificationError(
                    "staff OIDC token algorithm or key ID is not accepted")
            document = self._get_jwks(jwks_url)
            matching = [
                key for key in document["keys"]
                if isinstance(key, dict) and key.get("kid") == kid
                and key.get("use", "sig") == "sig"
                and key.get("alg", algorithm) == algorithm
            ]
            if len(matching) != 1:
                document = self._get_jwks(jwks_url, refresh=True)
                matching = [
                    key for key in document["keys"]
                    if isinstance(key, dict) and key.get("kid") == kid
                    and key.get("use", "sig") == "sig"
                    and key.get("alg", algorithm) == algorithm
                ]
            if len(matching) != 1:
                raise StaffOIDCVerificationError("staff OIDC signing key is not trusted")
            signing_key = jwt.PyJWK.from_dict(
                matching[0], algorithm=algorithm).key
            claims = jwt.decode(
                token,
                signing_key,
                algorithms=[algorithm],
                issuer=issuer,
                audience=audience,
                options={"require": ["exp", "iss", "aud"]},
            )
        except StaffOIDCVerificationError:
            raise
        except (PyJWTError, TypeError, ValueError, KeyError) as exc:
            raise StaffOIDCVerificationError("staff OIDC token verification failed") from exc
        staff_id = claims.get(staff_claim)
        if (not isinstance(staff_id, str) or not staff_id.strip()
                or len(staff_id) > 256
                or any(ord(char) < 32 or ord(char) == 127 for char in staff_id)):
            raise StaffOIDCVerificationError(
                "verified staff token is missing a valid staff identity")
        return staff_id


staff_oidc_verifier = StaffOIDCVerifier()
