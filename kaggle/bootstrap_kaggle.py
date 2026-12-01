"""Bootstrap and verify the full FINESSE stack inside a Kaggle notebook.

Kaggle UI prerequisites (cannot be toggled from Python):
  * Settings -> Internet: ON
  * Settings -> Accelerator: GPU T4 x2 / P100 (GPU quota required)
  * Settings -> Persistence: optional, for /kaggle/working artifacts

Free Kaggle sessions provide roughly 30 GB system RAM and a shared GPU. This
script reports what is actually attached and fails loudly if GPU is absent when
--require-gpu is used. It never runs scanners or contacts provider APIs.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any


def _work_dir() -> Path:
    """Use Kaggle's working dir when present, otherwise a writable local fallback."""
    configured = os.getenv("KAGGLE_WORKING_DIR", "").strip()
    if configured:
        path = Path(configured)
    elif Path("/kaggle").exists():
        path = Path("/kaggle/working")
    else:
        path = Path(tempfile.gettempdir()) / "finesse-kaggle-working"
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


WORK = _work_dir()
REPO = WORK / "FINESSE"
ENV_FILE = REPO / ".env"
PID_FILE = WORK / "finesse_api.pid"
LOG_FILE = WORK / "finesse_api.log"
QDRANT_DIR = WORK / "qdrant-runtime"

QDRANT_VERSION = "v1.15.5"
QDRANT_URL = (
    "https://github.com/qdrant/qdrant/releases/download/"
    f"{QDRANT_VERSION}/qdrant-x86_64-unknown-linux-gnu.tar.gz"
)


def log(message: str) -> None:
    print(f"[finesse-kaggle] {message}", flush=True)


_SECRET_MARKERS = ("PASSWORD", "SECRET", "TOKEN", "API_KEY")
_SECRET_FLAGS = {"--password", "--secret", "--token", "--api-key", "--mfa-secret"}


def _redacted_command(command: Sequence[str]) -> str:
    safe: list[str] = []
    redact_next = False
    for argument in command:
        if redact_next:
            safe.append("[REDACTED]")
            redact_next = False
            continue
        if argument.lower() in _SECRET_FLAGS:
            safe.append(argument)
            redact_next = True
            continue
        if "=" in argument and any(
                marker in argument.split("=", 1)[0].upper() for marker in _SECRET_MARKERS):
            key = argument.split("=", 1)[0]
            safe.append(f"{key}=[REDACTED]")
            continue
        if any(marker in argument.upper() for marker in _SECRET_MARKERS):
            safe.append("[REDACTED]")
            continue
        safe.append(argument)
    return shlex.join(safe)


def run(command: Sequence[str], *, cwd: Path | None = None,
        env: dict[str, str] | None = None, input_text: str | None = None,
        check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    if isinstance(command, str):
        raise TypeError("run expects an argument sequence; shell commands are not supported")
    args = [str(argument) for argument in command]
    display = _redacted_command(args)
    log(f"$ {display}")
    process = subprocess.run(args, cwd=cwd, env=env, input=input_text, text=True,
                             capture_output=capture, check=False)
    if check and process.returncode != 0:
        raise RuntimeError(f"command failed ({process.returncode}): {display}")
    return process


def _system_command(command: Sequence[str], *, is_root: bool | None = None) -> list[str]:
    if is_root is None:
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    return list(command) if is_root else ["sudo", *command]


def _postgres_command(command: Sequence[str], *, is_root: bool | None = None) -> list[str]:
    if is_root is None:
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if is_root:
        return ["runuser", "-u", "postgres", "--", *command]
    return ["sudo", "-u", "postgres", *command]


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _full_stack_services_ready() -> bool:
    for port in (5432, 6379):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
        except OSError:
            return False
    try:
        with urllib.request.urlopen("http://127.0.0.1:6333/healthz", timeout=1) as response:
            return response.status == 200
    except (OSError, TimeoutError):
        return False


def env_from_file(path: Path) -> dict[str, str]:
    values = dict(os.environ)
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def memory_report() -> dict[str, Any]:
    info: dict[str, Any] = {}
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith(("MemTotal:", "MemAvailable:")):
                key, value = line.split(":", 1)
                info[key] = round(int(value.strip().split()[0]) / 1024 / 1024, 2)
    try:
        import psutil  # type: ignore[import-not-found]

        info["psutil_total_gib"] = round(psutil.virtual_memory().total / 1024 ** 3, 2)
    except ImportError:
        pass
    return info


def gpu_report() -> dict[str, Any]:
    result: dict[str, Any] = {"cuda": False, "devices": []}
    try:
        import torch  # type: ignore[import-not-found]

        result["torch"] = torch.__version__
        result["cuda"] = bool(torch.cuda.is_available())
        if result["cuda"]:
            result["devices"] = [torch.cuda.get_device_name(i)
                                 for i in range(torch.cuda.device_count())]
    except ImportError:
        result["torch"] = None
    if not result["devices"]:
        try:
            output = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total",
                                     "--format=csv,noheader"], capture_output=True,
                                    text=True, timeout=5, check=True).stdout.strip()
            result["devices"] = output.splitlines()
            result["cuda"] = True
        except (FileNotFoundError, subprocess.SubprocessError):
            pass
    return result


def preflight(require_gpu: bool = False) -> dict[str, Any]:
    usage = shutil.disk_usage(WORK)
    report = {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "workdir": str(WORK),
        "disk_free_gib": round(usage.free / 1024 ** 3, 2),
        "memory_gib": memory_report(),
        "gpu": gpu_report(),
        "node": shutil.which("node"),
        "docker": shutil.which("docker"),
    }
    print(json.dumps(report, indent=2))
    if require_gpu and not report["gpu"]["cuda"]:
        raise RuntimeError(
            "No CUDA GPU detected. In Kaggle: Settings -> Accelerator -> GPU T4 x2 "
            "or P100, then restart the session. GPU quota is weekly and not guaranteed."
        )
    return report


def clone_repo() -> Path:
    if (REPO / "engine" / "main.py").exists():
        log(f"repository already present at {REPO}; leaving it untouched")
        return REPO
    WORK.mkdir(parents=True, exist_ok=True)
    run(["git", "clone", "--depth", "1", "https://github.com/SASTRAVA/FINESSE.git", str(REPO)])
    return REPO


def install_python() -> None:
    run([sys.executable, "-m", "pip", "install", "-q", "--upgrade", "pip"])
    run([sys.executable, "-m", "pip", "install", "-q",
         "-r", "requirements-local.txt", "-r", "requirements-dev.txt"], cwd=REPO)
    log("python dependencies installed")


def ensure_node() -> str:
    node = shutil.which("node")
    npm = shutil.which("npm")
    if node and npm:
        version = subprocess.run(["node", "--version"], capture_output=True,
                                 text=True, check=True).stdout.strip().lstrip("v")
        major = int(version.split(".")[0])
        if major >= 18:
            return npm
        log(f"node {version} is too old for Vite 6; installing Node 20")
    target = WORK / "node20"
    if not (target / "bin" / "npm").exists():
        url = "https://nodejs.org/dist/v20.18.1/node-v20.18.1-linux-x64.tar.xz"
        archive = WORK / "node20.tar.xz"
        log(f"downloading {url}")
        urllib.request.urlretrieve(url, archive)
        target.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive) as tar:
            tar.extractall(target, filter="data")
        for child in target.iterdir():
            if child.is_dir() and (child / "bin" / "npm").exists():
                for item in child.iterdir():
                    shutil.move(str(item), str(target / item.name))
                shutil.rmtree(child)
                break
    return str(target / "bin" / "npm")


def build_frontend() -> None:
    npm = ensure_node()
    run([npm, "ci"], cwd=REPO / "frontend")
    run([npm, "run", "build"], cwd=REPO / "frontend")
    log("React workspace built into engine/web/react-ui")


def ensure_system_services() -> dict[str, Any]:
    """Best-effort PostgreSQL + Redis install/start on Debian-family Kaggle images."""
    status: dict[str, Any] = {"postgres": False, "redis": False}
    if sys.platform != "linux" or not Path("/etc/debian_version").exists():
        log("non-Kaggle/Windows host detected; skipping apt services")
        return status
    try:
        run(_system_command(["apt-get", "update", "-qq"]))
        install_env = dict(os.environ)
        install_env["DEBIAN_FRONTEND"] = "noninteractive"
        run(_system_command(["apt-get", "install", "-y", "-qq",
                             "postgresql", "redis-server"]), env=install_env)
    except RuntimeError as exc:
        log(f"apt service install failed ({exc}); full-stack mode unavailable")
        return status

    for command in (["service", "postgresql", "start"],
                    ["pg_ctlcluster", "16", "main", "start"],
                    ["pg_ctlcluster", "15", "main", "start"]):
        result = run(_system_command(command), check=False)
        if result.returncode == 0:
            break
    password = os.getenv("POSTGRES_PASSWORD") or secrets.token_hex(24)
    os.environ["POSTGRES_PASSWORD"] = password

    def psql_scalar(sql: str) -> str:
        command = _postgres_command(
            ["psql", "-v", "ON_ERROR_STOP=1", "-tAc", sql])
        return run(command, check=False, capture=True).stdout.strip()

    if psql_scalar("SELECT 1 FROM pg_roles WHERE rolname='finesse'"):
        role_sql = f"ALTER ROLE finesse WITH PASSWORD {_sql_literal(password)};"
    else:
        role_sql = f"CREATE ROLE finesse LOGIN PASSWORD {_sql_literal(password)};"
    role = run(_postgres_command(["psql", "-v", "ON_ERROR_STOP=1"]),
               check=False, capture=True, input_text=role_sql)
    if psql_scalar("SELECT 1 FROM pg_database WHERE datname='finesse'"):
        database = subprocess.CompletedProcess(args="database exists", returncode=0)
    else:
        database = run(_postgres_command(
            ["createdb", "-O", "finesse", "finesse"]), check=False)
    status["postgres"] = role.returncode == 0 and database.returncode == 0

    redis_result = run(_system_command(
        ["redis-server", "--daemonize", "yes", "--save", "", "--appendonly", "no"]),
        check=False)
    status["redis"] = redis_result.returncode == 0
    log(f"system services: postgres={status['postgres']} redis={status['redis']}")
    return status


def ensure_qdrant() -> bool:
    binary = QDRANT_DIR / "qdrant"
    if not binary.exists():
        QDRANT_DIR.mkdir(parents=True, exist_ok=True)
        archive = WORK / "qdrant.tar.gz"
        log(f"downloading Qdrant {QDRANT_VERSION}")
        urllib.request.urlretrieve(QDRANT_URL, archive)
        with tarfile.open(archive) as tar:
            tar.extractall(QDRANT_DIR, filter="data")
        for file in QDRANT_DIR.rglob("qdrant"):
            if file.is_file():
                shutil.move(str(file), str(binary))
                break
        binary.chmod(0o755)
    if subprocess.run([str(binary), "--version"], capture_output=True, check=False).returncode != 0:
        return False
    try:
        with urllib.request.urlopen("http://127.0.0.1:6333/healthz", timeout=1) as response:
            if response.status == 200:
                log("Qdrant server is already healthy")
                return True
    except (OSError, TimeoutError) as exc:
        log(f"Qdrant health probe did not respond: {exc}")
    storage = QDRANT_DIR / "storage"
    storage.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["QDRANT__STORAGE__STORAGE_PATH"] = str(storage)
    env["QDRANT__SERVICE__HTTP_PORT"] = "6333"
    with (WORK / "qdrant.log").open("ab") as qdrant_log:
        process = subprocess.Popen(
            [str(binary)], env=env, stdin=subprocess.DEVNULL,
            stdout=qdrant_log, stderr=subprocess.STDOUT, start_new_session=True)
    (WORK / "qdrant.pid").write_text(str(process.pid), encoding="utf-8")
    for _ in range(40):
        try:
            with urllib.request.urlopen("http://127.0.0.1:6333/healthz", timeout=1) as response:
                if response.status == 200:
                    log("Qdrant server is healthy")
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    return False


def secret(name: str, length: int = 32) -> str:
    return os.getenv(name) or secrets.token_hex(length)


def write_env(full_stack: bool) -> Path:
    if full_stack and not _full_stack_services_ready():
        log("full-stack services are unavailable; using SQLite + embedded Qdrant")
        full_stack = False
    values = {
        "FINESSE_ENV": "development",
        "HOST": "127.0.0.1",
        "PORT": "8600",
        "CORS_ORIGINS": "http://localhost:8600,http://127.0.0.1:8600",
        "TRUSTED_PROXY_IPS": "",
        "JWT_SECRET": secret("JWT_SECRET"),
        "CEO_EMAIL": os.getenv("CEO_EMAIL", "ceo@kaggle.local"),
        "CEO_PASSWORD": secret("CEO_PASSWORD", 24),
        "KMS_MASTER_KEY": secret("KMS_MASTER_KEY"),
        "WEBHOOK_SIGNING_SECRET": secret("WEBHOOK_SIGNING_SECRET"),
        "PUBLIC_BASE_URL": "http://127.0.0.1:8600",
        "SALES_DRY_RUN": "true",
        "SALES_LIVE_OUTREACH_ENABLED": "false",
        "EMAIL_LIVE_ENABLED": "false",
        "VOICE_LIVE_ENABLED": "false",
        "EMBEDDINGS_BACKEND": os.getenv("EMBEDDINGS_BACKEND", "local"),
        "QDRANT_MODE": "embedded",
        "QDRANT_COLLECTION": "sastrava_brain",
        "DEPLOYMENT_MODE": "server",
        "ALLOW_CONFIDENTIAL_EXTERNAL_EGRESS": "false",
        "REDACT_PII_ON_EXTERNAL_LLM": "true",
        "FINESSE_DATA_DIR": str(WORK / "finesse-data"),
        "VAULT_PATH": str(WORK / "finesse-vault"),
    }
    for key in ("NVIDIA_API_KEY", "GROQ_API_KEY", "LOCAL_LLM_BASE_URL",
                "LOCAL_LLM_MODEL", "OPENAI_API_KEY", "ELEVENLABS_API_KEY"):
        if os.getenv(key):
            values[key] = os.environ[key]
    if full_stack:
        values.update({
            "DATABASE_URL": os.getenv(
                "DATABASE_URL",
                f"postgresql://finesse:{os.getenv('POSTGRES_PASSWORD', '')}@127.0.0.1:5432/finesse"),
            "REDIS_URL": os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
            "QDRANT_MODE": "server",
            "QDRANT_URL": os.getenv("QDRANT_URL", "http://127.0.0.1:6333"),
        })
    lines = [f"{key}={value}" for key, value in values.items()]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(ENV_FILE, 0o600)
    log(f"wrote {ENV_FILE} (mode 0600; never commit it)")
    return ENV_FILE


def start_api() -> int:
    env = env_from_file(ENV_FILE)
    os.environ.update(env)
    log_file = LOG_FILE.open("ab")
    process = subprocess.Popen(
        [sys.executable, "run.py"], cwd=REPO, env=os.environ.copy(),
        stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT,
        start_new_session=True)
    PID_FILE.write_text(str(process.pid), encoding="utf-8")
    log(f"API started with PID {process.pid}; log: {LOG_FILE}")
    for attempt in range(120):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8600/health", timeout=2) as response:
                if response.status == 200:
                    log("API health check passed")
                    return process.pid
        except Exception:  # noqa: BLE001
            time.sleep(1)
    raise RuntimeError(f"API did not become healthy; inspect {LOG_FILE}")


def stop_api() -> None:
    if not PID_FILE.exists():
        log("no API pid file")
        return
    pid = int(PID_FILE.read_text(encoding="utf-8"))
    try:
        os.kill(pid, 15)
        log(f"stopped API PID {pid}")
    except ProcessLookupError:
        log(f"API PID {pid} was already stopped")
    PID_FILE.unlink(missing_ok=True)


def run_tests() -> None:
    env = env_from_file(ENV_FILE)
    os.environ.update(env)
    run([sys.executable, "-m", "pytest", "tests/", "-q"], cwd=REPO)
    run([sys.executable, "finesse_e2e_production_tests.py"], cwd=REPO)


def verify(skip_services: bool = True) -> None:
    env = env_from_file(ENV_FILE)
    os.environ.update(env)
    command = [sys.executable, "scripts/verify_full_stack.py"]
    configured_full_stack = all(
        env.get(name) for name in ("DATABASE_URL", "REDIS_URL", "QDRANT_URL")
    )
    if skip_services or not configured_full_stack:
        command.append("--skip-services")
    run(command, cwd=REPO)


def feature_smoke(require_provider_features: bool = False) -> None:
    env = env_from_file(ENV_FILE)
    os.environ.update(env)
    command = [sys.executable, "scripts/feature_smoke.py",
               "--email", env.get("CEO_EMAIL", "ceo@sastrava.ai"),
               "--password", env.get("CEO_PASSWORD", ""),
               "--save-mfa-secret-to", str(ENV_FILE)]
    if env.get("FINESSE_MFA_SECRET"):
        command += ["--mfa-secret", env["FINESSE_MFA_SECRET"]]
    if require_provider_features:
        command.append("--require-provider-features")
    run(command, cwd=REPO)


def start_tunnel() -> None:
    token = os.getenv("CLOUDFLARE_TUNNEL_TOKEN")
    if not token:
        log("CLOUDFLARE_TUNNEL_TOKEN not set; Kaggle session stays loopback-only")
        return
    binary = WORK / "cloudflared"
    if not binary.exists():
        url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
        urllib.request.urlretrieve(url, binary)
        binary.chmod(0o755)
    log_file = (WORK / "cloudflared.log").open("ab")
    process = subprocess.Popen(
        [str(binary), "tunnel", "--no-autoupdate", "run", "--token", token],
        stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT,
        start_new_session=True)
    (WORK / "cloudflared.pid").write_text(str(process.pid), encoding="utf-8")
    log(f"Cloudflare tunnel started with PID {process.pid}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["preflight", "clone", "install", "frontend",
                                            "services", "env", "api-start", "api-stop",
                                            "tests", "verify", "smoke", "tunnel", "all"])
    parser.add_argument("--full-stack", action="store_true",
                        help="use PostgreSQL/Redis/Qdrant services instead of local fallbacks")
    parser.add_argument("--require-gpu", action="store_true")
    parser.add_argument("--skip-services", action="store_true")
    parser.add_argument("--require-provider-features", action="store_true",
                        help="make LLM/provider-dependent smoke checks fatal")
    args = parser.parse_args()

    if args.command == "preflight":
        preflight(args.require_gpu)
    elif args.command == "clone":
        clone_repo()
    elif args.command == "install":
        install_python()
    elif args.command == "frontend":
        build_frontend()
    elif args.command == "services":
        status = ensure_system_services()
        status["qdrant"] = ensure_qdrant() if args.full_stack else None
        print(json.dumps(status, indent=2))
    elif args.command == "env":
        write_env(args.full_stack)
    elif args.command == "api-start":
        start_api()
    elif args.command == "api-stop":
        stop_api()
    elif args.command == "tests":
        run_tests()
    elif args.command == "verify":
        verify(args.skip_services)
    elif args.command == "smoke":
        feature_smoke(args.require_provider_features)
    elif args.command == "tunnel":
        start_tunnel()
    elif args.command == "all":
        preflight(args.require_gpu)
        clone_repo()
        install_python()
        build_frontend()
        if args.full_stack:
            services = ensure_system_services()
            services["qdrant"] = ensure_qdrant()
            full_stack = all(services.get(name) is True
                             for name in ("postgres", "redis", "qdrant"))
        else:
            full_stack = False
        write_env(full_stack)
        start_api()
        run_tests()
        verify(skip_services=not full_stack)
        feature_smoke(args.require_provider_features)
        start_tunnel()
    return 0


if __name__ == "__main__":
    sys.exit(main())
