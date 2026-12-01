"""Verify a FINESSE full-stack environment without contacting external providers.

By default only loopback endpoints are queried. Pass --allow-remote explicitly to
check a public HTTPS deployment that you own and are authorized to test.

Examples:
    python scripts/verify_full_stack.py --skip-services
    python scripts/verify_full_stack.py --require-services \
        --qdrant-url http://127.0.0.1:6333 \
        --redis-url redis://127.0.0.1:6379/0 \
        --postgres-dsn postgresql://finesse:PASSWORD@127.0.0.1:5432/finesse
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _loopback(url: str) -> bool:
    host = _host_of(url)
    if host in LOOPBACK_HOSTS:
        return True
    try:
        return socket.gethostbyname(host).startswith("127.")
    except (OSError, socket.gaierror):
        return False


def _http_get(url: str, timeout: float) -> tuple[int, str, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "finesse-verify/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(200_000).decode("utf-8", "replace")
            return response.status, dict(response.headers), body
    except urllib.error.HTTPError as exc:
        body = exc.read(20_000).decode("utf-8", "replace")
        return exc.code, dict(exc.headers), body


def _record(results: list[dict[str, Any]], name: str, ok: bool,
            detail: str = "", fatal: bool = True) -> None:
    results.append({"check": name, "ok": bool(ok), "fatal": fatal, "detail": detail})


def check_http(base: str, timeout: float, allow_remote: bool,
               results: list[dict[str, Any]]) -> None:
    if not allow_remote and not _loopback(base):
        _record(results, "http.baseloopback", False,
                "refusing non-loopback URL without --allow-remote")
        return
    endpoints = {
        "health": "/health",
        "readyz": "/readyz",
        "api-health": "/api/health",
        "runtime": "/api/v1/platform/runtime",
        "workspace": "/workspace/",
    }
    for name, path in endpoints.items():
        url = base.rstrip("/") + path
        try:
            status, _headers, body = _http_get(url, timeout)
        except Exception as exc:  # noqa: BLE001 - diagnostic script
            _record(results, f"http.{name}", False, f"{type(exc).__name__}: {exc}")
            continue
        ok = status == 200 and (name != "workspace" or "root" in body.lower())
        detail = f"GET {path} -> {status}"
        if name == "readyz" and status != 200:
            detail += " (backend not ready; check DATABASE_URL/REDIS_URL/QDRANT_URL)"
        if name == "runtime":
            try:
                payload = json.loads(body)
                detail += "; setup_ready=" + str(payload.get("setup_ready"))
            except json.JSONDecodeError:
                detail += "; non-JSON body"
        _record(results, f"http.{name}", ok, detail)


def check_qdrant(url: str, timeout: float, allow_remote: bool,
                 results: list[dict[str, Any]], required: bool) -> None:
    if not url:
        _record(results, "qdrant", not required, "not configured", fatal=False)
        return
    if not allow_remote and not _loopback(url):
        _record(results, "qdrant", False, "non-loopback URL without --allow-remote")
        return
    try:
        status, _headers, body = _http_get(url.rstrip("/") + "/healthz", timeout)
        _record(results, "qdrant", status == 200, f"healthz -> {status}: {body[:120]}")
    except Exception as exc:  # noqa: BLE001
        _record(results, "qdrant", False, f"{type(exc).__name__}: {exc}")


def check_redis(url: str, results: list[dict[str, Any]], required: bool) -> None:
    if not url:
        _record(results, "redis", not required, "not configured", fatal=False)
        return
    try:
        import redis  # type: ignore[import-not-found]
    except ImportError:
        _record(results, "redis", False, "python redis package not installed")
        return
    try:
        client = redis.Redis.from_url(url, socket_connect_timeout=3)
        pong = client.ping()
        _record(results, "redis", bool(pong), f"PING -> {pong}")
    except Exception as exc:  # noqa: BLE001
        _record(results, "redis", False, f"{type(exc).__name__}: {exc}")


def check_postgres(dsn: str, results: list[dict[str, Any]], required: bool) -> None:
    if not dsn:
        _record(results, "postgres", not required, "not configured", fatal=False)
        return
    try:
        import psycopg  # type: ignore[import-not-found]
    except ImportError:
        _record(results, "postgres", False, "psycopg package not installed")
        return
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version()")
                version = str(cur.fetchone()[0])
        _record(results, "postgres", True, version[:160])
    except Exception as exc:  # noqa: BLE001
        _record(results, "postgres", False, f"{type(exc).__name__}: {exc}")


def check_gpu(results: list[dict[str, Any]]) -> None:
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available():
            name = torch.cuda.get_device_name(0)
            gib = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
            _record(results, "gpu", True, f"{name} ({gib:.1f} GiB)", fatal=False)
            return
    except ImportError:
        pass
    try:
        output = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total",
                                 "--format=csv,noheader"], capture_output=True,
                                text=True, timeout=5, check=True).stdout.strip()
        _record(results, "gpu", True, output, fatal=False)
        return
    except (FileNotFoundError, subprocess.SubprocessError):
        pass
    _record(results, "gpu", False, "no CUDA GPU detected", fatal=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.getenv("FINESSE_BASE_URL", "http://127.0.0.1:8600"))
    parser.add_argument("--qdrant-url", default=os.getenv("QDRANT_URL", ""))
    parser.add_argument("--redis-url", default=os.getenv("REDIS_URL", ""))
    parser.add_argument("--postgres-dsn", default=os.getenv("DATABASE_URL", ""))
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--skip-services", action="store_true",
                        help="do not require Postgres/Redis/Qdrant checks")
    parser.add_argument("--allow-remote", action="store_true",
                        help="allow non-loopback URLs (only for deployments you own)")
    args = parser.parse_args()

    required_services = not args.skip_services
    results: list[dict[str, Any]] = []
    check_http(args.base_url, args.timeout, args.allow_remote, results)
    check_qdrant(args.qdrant_url, args.timeout, args.allow_remote, results, required_services)
    check_redis(args.redis_url, results, required_services)
    check_postgres(args.postgres_dsn, results, required_services)
    check_gpu(results)

    passed = sum(1 for item in results if item["ok"])
    failed = [item for item in results if not item["ok"] and item["fatal"]]
    report = {
        "ok": not failed,
        "passed": passed,
        "total": len(results),
        "checks": results,
    }
    print(json.dumps(report, indent=2))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
