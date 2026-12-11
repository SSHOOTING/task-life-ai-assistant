$ErrorActionPreference = "Stop"
Set-StrictMode -Version 2.0

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$localRoot = [System.IO.Path]::GetFullPath((Join-Path $repo ".local"))
$smokeRoot = [System.IO.Path]::GetFullPath(
    (Join-Path $localRoot ("ci-package-smoke-" + [guid]::NewGuid().ToString("N")))
)
$localPrefix = $localRoot.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
if (-not $smokeRoot.StartsWith($localPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Unsafe smoke-test path: $smokeRoot"
}

$zipPath = (Resolve-Path (Join-Path $repo "dist\goal-of-ours-mvp.zip")).Path
$shaPath = "$zipPath.sha256"
if (-not (Test-Path -LiteralPath $shaPath)) {
    throw "Missing checksum file: $shaPath"
}
$expectedSha = (Get-Content -LiteralPath $shaPath -Raw).Trim().Split()[0].ToLowerInvariant()
$actualSha = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($expectedSha -ne $actualSha) {
    throw "Release checksum mismatch."
}

$python = (Get-Command python -ErrorAction Stop).Source
$extractRoot = Join-Path $smokeRoot "package"
$dbPath = Join-Path $smokeRoot "smoke.db"
$stdoutPath = Join-Path $smokeRoot "smoke.out.log"
$stderrPath = Join-Path $smokeRoot "smoke.err.log"

try {
    New-Item -ItemType Directory -Path $extractRoot -Force | Out-Null
    Expand-Archive -LiteralPath $zipPath -DestinationPath $extractRoot -Force

    $required = @(
        "mvp\app.py",
        "mvp\identity.py",
        "mvp\wechat_sender.py",
        "mvp\web\index.html",
        "mvp\web\connected.html",
        "mvp\web\backend-bridge.js",
        "mvp\web\login.html",
        "mvp\migrations\002_channel_identity_delivery.sql"
    )
    foreach ($relative in $required) {
        $path = Join-Path $extractRoot $relative
        if (-not (Test-Path -LiteralPath $path)) {
            throw "Release is missing required file: $relative"
        }
    }

    $forbidden = Get-ChildItem -LiteralPath $extractRoot -Recurse -File | Where-Object {
        $_.Name -eq ".env" -or
        $_.Extension -in @(".db", ".log", ".pyc") -or
        $_.FullName -match "\\__pycache__\\" -or
        $_.Name -match "secret|cookie|token"
    }
    if ($forbidden) {
        throw "Release contains forbidden file: $($forbidden[0].FullName)"
    }

    $env:LLM_MODE = "mock"
    $env:PYTHONIOENCODING = "utf-8"
    $env:PYTHONUTF8 = "1"
    Push-Location $extractRoot
    try {
        & $python -m compileall -q mvp
        if ($LASTEXITCODE -ne 0) {
            throw "Compile failed with exit code $LASTEXITCODE."
        }

        $process = Start-Process `
            -FilePath $python `
            -ArgumentList @("-m", "mvp.app", "--demo", "--db", $dbPath) `
            -WorkingDirectory $extractRoot `
            -RedirectStandardOutput $stdoutPath `
            -RedirectStandardError $stderrPath `
            -WindowStyle Hidden `
            -Wait `
            -PassThru
        if ($process.ExitCode -ne 0) {
            if (Test-Path -LiteralPath $stderrPath) {
                Get-Content -LiteralPath $stderrPath | Write-Host
            }
            throw "Packaged app demo failed with exit code $($process.ExitCode)."
        }
        $demoOutput = Get-Content -LiteralPath $stdoutPath -Raw
        if ($demoOutput -notmatch '"status": "recorded"') {
            throw "Packaged app demo did not record the fixed case."
        }
    }
    finally {
        Pop-Location
    }

    Write-Host "SMOKE package checksum and required files: OK"
    Write-Host "SMOKE packaged compile and fixed case: OK"
    Write-Host "SMOKE release_sha256=$actualSha"
}
finally {
    $resolved = [System.IO.Path]::GetFullPath($smokeRoot)
    if ($resolved.StartsWith($localPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue
    }
}
