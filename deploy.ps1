# ==============================================================================
# Yeshiva Recorder - Git-Based Remote Deployment Script
# ==============================================================================

param(
    [string]$Server = "lessons@192.168.1.244",
    [string]$RemoteDir = "/home/lessons/yeshiva-recorder"
)

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  Yeshiva Recorder - Remote Git Deployment" -ForegroundColor Cyan
Write-Host "  Server:    $Server" -ForegroundColor Gray
Write-Host "  Directory: $RemoteDir" -ForegroundColor Gray
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "==> [1/2] Syncing origin/main, installing deps, applying keep-alive, and restarting services..." -ForegroundColor Cyan

$RemoteCommand = "cd $RemoteDir && git fetch origin && git pull --ff-only origin main && ./venv/bin/pip install -q -r requirements.txt && chmod +x setup_server_keepalive.sh && bash setup_server_keepalive.sh && sudo systemctl restart web.service recorder.service && systemctl is-active web.service recorder.service"

ssh -t $Server $RemoteCommand
$ExitCode = $LASTEXITCODE

Write-Host ""
Write-Host "==> [2/2] Checking deployment result..." -ForegroundColor Cyan

if ($ExitCode -eq 0) {
    Write-Host "==========================================================" -ForegroundColor Green
    Write-Host "  SUCCESS: Server updated from Git and services active!   " -ForegroundColor Green
    Write-Host "==========================================================" -ForegroundColor Green
    exit 0
} else {
    Write-Host "==========================================================" -ForegroundColor Red
    Write-Host "  [ERROR] Deployment failed with exit code $ExitCode" -ForegroundColor Red
    Write-Host "==========================================================" -ForegroundColor Red
    exit $ExitCode
}
