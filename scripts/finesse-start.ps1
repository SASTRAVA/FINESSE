param(
    [string]$EnvFile = ".env.portable",
    [int]$Port = 8600,
    [int]$WaitSeconds = 180
)
$ErrorActionPreference = "Stop"
if ($WaitSeconds -le 0) { throw "WaitSeconds must be a positive number of seconds." }
$root = Split-Path -Parent $PSScriptRoot
Push-Location $root
try {
$compose = "deploy/compose.portable.yaml"
if (-not (Test-Path -LiteralPath $EnvFile) -or -not (Test-Path -LiteralPath $compose)) {
    throw "Portable env and Compose files must exist. Copy .env.portable.example to .env.portable first."
}
if (-not [System.IO.Path]::IsPathRooted($EnvFile)) {
    $EnvFile = Join-Path $root $EnvFile
}
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker CLI was not found. Install Docker Engine with the Compose plugin, then retry."
}
docker info *> $null
if ($LASTEXITCODE -ne 0) { throw "Docker Engine is not running or this account cannot access it." }
docker compose version *> $null
if ($LASTEXITCODE -ne 0) { throw "Docker Compose plugin is unavailable. Update Docker Desktop or Docker Engine." }
python scripts/portable_preflight.py --env-file $EnvFile --compose-file $compose
if ($LASTEXITCODE -ne 0) { throw "Portable host preflight failed." }
$ssdRoot = python -c "from dotenv import dotenv_values; import sys; print(dotenv_values(sys.argv[1]).get('FINESSE_SSD_ROOT') or '')" $EnvFile
if ($LASTEXITCODE -ne 0 -or -not $ssdRoot) { throw "FINESSE_SSD_ROOT could not be read from the portable environment." }
$drive = [System.IO.Path]::GetPathRoot($ssdRoot).TrimEnd('\').TrimEnd(':')
$volume = Get-PSDrive -Name $drive -PSProvider FileSystem -ErrorAction SilentlyContinue
if (-not $volume -or $volume.Free -le 0) { throw "Could not verify free space on the encrypted SSD volume $drive`:" }
$Port = [int](python -c "from dotenv import dotenv_values; import sys; print(dotenv_values(sys.argv[1]).get('FINESSE_PORT') or '8600')" $EnvFile)
docker compose --env-file $EnvFile -f $compose config --quiet
if ($LASTEXITCODE -ne 0) { throw "Portable Compose configuration is invalid." }
docker image inspect finesse-portable:local *> $null
if ($LASTEXITCODE -ne 0) {
    docker compose --env-file $EnvFile -f $compose build api
    if ($LASTEXITCODE -ne 0) { throw "FINESSE image build failed. Check network access and Docker build output." }
}
docker image inspect ollama/ollama:0.40.17 *> $null
if ($LASTEXITCODE -ne 0) {
    throw "Ollama image is unavailable. Load the staged portable-runtime\images\finesse-images.tar bundle first."
}
docker compose --env-file $EnvFile -f $compose up -d
if ($LASTEXITCODE -ne 0) { throw "Portable services failed to start. Check Docker image availability and Compose output." }
$deadline = (Get-Date).AddSeconds($WaitSeconds)
do {
    try {
        $ready = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/ready" -TimeoutSec 3
        if ($ready.status -eq "ready") {
            Start-Process "http://127.0.0.1:$Port/workspace/"
            Write-Output "FINESSE is ready on loopback port $Port."
            exit 0
        }
    } catch { Start-Sleep -Seconds 2 }
} while ((Get-Date) -lt $deadline)
docker compose --env-file $EnvFile -f $compose ps
throw "FINESSE did not become ready within $WaitSeconds seconds. Review the readiness checks above and Docker Compose status."
} finally {
    Pop-Location
}
