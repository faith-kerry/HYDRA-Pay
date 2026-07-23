<#
Starts ngrok + the Flask app together, then patches .env's CALLBACK_BASE_URL
with the fresh ngrok URL (free ngrok URLs change on every restart, so this
step is what keeps Daraja callbacks pointed at the right place).

Usage: from the mpesa-converter folder, run  .\start.ps1
#>

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$envPath = Join-Path $root ".env"
$ngrokExe = Join-Path $root "..\..\ngrok-v3-stable-windows-amd64\ngrok.exe"

if (-not (Test-Path $ngrokExe)) {
    Write-Error "ngrok.exe not found at $ngrokExe"
    exit 1
}
if (-not (Test-Path $envPath)) {
    Write-Error ".env not found at $envPath. Copy .env.example to .env and fill it in first."
    exit 1
}

# Stop any previous run of this app / a stale ngrok, without touching unrelated python processes
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match "app\.py" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-Process ngrok -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1

Write-Host "Starting ngrok tunnel..." -ForegroundColor Cyan
Start-Process -FilePath $ngrokExe -ArgumentList "http 5000" -WindowStyle Normal

$publicUrl = $null
for ($i = 0; $i -lt 15; $i++) {
    Start-Sleep -Seconds 1
    try {
        $tunnels = Invoke-RestMethod -Uri "http://127.0.0.1:4040/api/tunnels" -TimeoutSec 2
        $https = $tunnels.tunnels | Where-Object { $_.proto -eq "https" } | Select-Object -First 1
        if ($https) { $publicUrl = $https.public_url; break }
    } catch {}
}

if (-not $publicUrl) {
    Write-Error "Could not get a public ngrok URL after 15s. Is ngrok authenticated? Run: ngrok config add-authtoken <token>"
    exit 1
}

Write-Host "ngrok URL: $publicUrl" -ForegroundColor Green

$envContent = Get-Content $envPath -Raw -Encoding UTF8
$envContent = $envContent -replace "CALLBACK_BASE_URL=.*", "CALLBACK_BASE_URL=$publicUrl"
[System.IO.File]::WriteAllText($envPath, $envContent, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "Updated .env with the new CALLBACK_BASE_URL" -ForegroundColor Green

Write-Host "Starting Flask app..." -ForegroundColor Cyan
Start-Process -FilePath "py" -ArgumentList "app.py" -WorkingDirectory $root -WindowStyle Normal

Start-Sleep -Seconds 2
Write-Host ""
Write-Host "Ready:" -ForegroundColor Yellow
Write-Host "  Local:    http://127.0.0.1:5000"
Write-Host "  Public:   $publicUrl"
Write-Host "  Callback: $publicUrl/callback"
Write-Host ""
Write-Host "If you use C2B, register these with Daraja's C2B register-URL endpoint:" -ForegroundColor DarkGray
Write-Host "  Validation:   $publicUrl/c2b_validation"
Write-Host "  Confirmation: $publicUrl/c2b_callback"
Write-Host ""
Write-Host "Webhook URLs to register with each provider's dashboard:" -ForegroundColor DarkGray
Write-Host "  Flutterwave: $publicUrl/flw/webhook"
Write-Host "  NOWPayments (IPN callback URL): $publicUrl/crypto/webhook"
