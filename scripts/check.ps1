param(
    [string]$AddonRoot = "",
    [ValidateSet("Strict", "Smoke")]
    [string]$VisualMode = "Strict",
    [switch]$SeasonalOnlineChecks,
    [switch]$SeasonalWCLChecks,
    [switch]$DependencyAdvisoryChecks
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "native-command.ps1")

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $RepoRoot

if (-not $AddonRoot) {
    $AddonRootCandidates = @(
        (Join-Path $RepoRoot "..\..\ApplicantScout-Addon"),
        (Join-Path $RepoRoot "..\ApplicantScout-Addon")
    )
    $AddonRoot = $AddonRootCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $AddonRoot) {
        throw "Could not find ApplicantScout-Addon checkout. Pass -AddonRoot explicitly."
    }
}
$AddonRoot = (Resolve-Path $AddonRoot).Path

$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Ruff = Join-Path $RepoRoot ".venv\Scripts\ruff.exe"
$Pyright = Join-Path $RepoRoot ".venv\Scripts\pyright.exe"

if (-not (Test-Path $Python)) {
    throw "Missing venv Python: $Python"
}
if (-not (Test-Path $Ruff)) {
    throw "Missing ruff: $Ruff. Install with: .venv\Scripts\python -m pip install -e `".[dev]`" -c constraints-release.txt"
}
if (-not (Test-Path $Pyright)) {
    throw "Missing pyright: $Pyright. Install with: .venv\Scripts\python -m pip install -e `".[dev]`" -c constraints-release.txt"
}

$LuacCandidates = @(
    (Get-Command luac5.1 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source),
    "C:\ProgramData\chocolatey\lib\lua51\tools\luac5.1.exe"
) | Where-Object { $_ -and (Test-Path $_) }

$Luac = $LuacCandidates | Select-Object -First 1
if (-not $Luac) {
    throw "Missing luac 5.1. Install with: choco install lua51 -y"
}

$Lua51Candidates = @(
    (Get-Command lua5.1 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source),
    "C:\ProgramData\chocolatey\lib\lua51\tools\lua5.1.exe"
) | Where-Object { $_ -and (Test-Path $_) }

$Lua51 = $Lua51Candidates | Select-Object -First 1
if (-not $Lua51) {
    throw "Missing lua 5.1. Install with: choco install lua51 -y"
}

if ($DependencyAdvisoryChecks) {
    Write-Host "== Release dependency advisories =="
    Invoke-NativeChecked -Label "Release dependency advisories" -Command {
        & $Python scripts\check_dependency_advisories.py
    }
}

Write-Host "== Python tests =="
Invoke-NativeChecked -Label "Python tests" -Command {
    & $Python -m pytest tests --native-lua51 $Lua51 --native-addon-root $AddonRoot
}

Write-Host "== Python tests (real display) =="
Invoke-NativeChecked -Label "Python tests (real display)" -Command {
    # Layout-sensitive real_display tests need native font metrics, so they
    # skip under the suite's default offscreen platform and run here instead.
    $env:APSCOUT_REAL_DISPLAY = "1"
    Remove-Item Env:\QT_QPA_PLATFORM -ErrorAction SilentlyContinue
    try {
        & $Python -m pytest tests -m real_display --native-lua51 $Lua51 --native-addon-root $AddonRoot
    }
    finally {
        Remove-Item Env:\APSCOUT_REAL_DISPLAY -ErrorAction SilentlyContinue
    }
}

if ($SeasonalOnlineChecks) {
    Write-Host "== Seasonal online checks =="
    Invoke-NativeChecked -Label "Seasonal activity IDs" -Command {
        & $Python scripts\seasonal\get_mplus_activity_ids.py --check
    }
    Invoke-NativeChecked -Label "Seasonal challenge map IDs" -Command {
        & $Python scripts\seasonal\get_mplus_challenge_map_ids.py --check
    }
    Invoke-NativeChecked -Label "Raider.IO active season and dungeon order" -Command {
        & $Python scripts\seasonal\verify_rio_season.py
    }
}
else {
    Write-Host "== Seasonal online checks skipped =="
}

if ($SeasonalWCLChecks) {
    Write-Host "== Seasonal WCL check (spends one authenticated query) =="
    Invoke-NativeChecked -Label "Seasonal WCL zones and encounters" -Command {
        & $Python scripts\seasonal\verify_wcl_season.py --confirm-spend-wcl-quota
    }
}
else {
    Write-Host "== Seasonal WCL check skipped =="
}

Write-Host "== Overlay visual baselines =="
Invoke-NativeChecked -Label "Overlay visual baselines" -Command {
    $VisualModeArg = $VisualMode.ToLowerInvariant()
    & $Python scripts\render_overlay_fixture.py --check --all --visual-mode $VisualModeArg
}

Write-Host "== Settings dialog visual baselines =="
Invoke-NativeChecked -Label "Settings dialog visual baselines" -Command {
    $VisualModeArg = $VisualMode.ToLowerInvariant()
    & $Python scripts\render_settings_dialog_fixture.py --check --all --visual-mode $VisualModeArg
}

if ($VisualMode -eq "Strict") {
    Write-Host "== Public visual assets =="
    Invoke-NativeChecked -Label "Public visual assets" -Command {
        & $Python scripts\export_public_visual_assets.py --addon-root $AddonRoot --check
    }
}
else {
    Write-Host "== Public visual assets skipped in Smoke mode =="
}

Write-Host "== Ruff =="
Invoke-NativeChecked -Label "Ruff" -Command {
    & $Ruff check .
}

Write-Host "== Pyright =="
Invoke-NativeChecked -Label "Pyright" -Command {
    & $Pyright --warnings
}

Write-Host "== Lua syntax =="
Push-Location $AddonRoot
try {
    Invoke-NativeChecked -Label "Lua syntax" -Command {
        & $Luac -p ApplicantScout.lua libs\qrencode.lua
    }
}
finally {
    Pop-Location
}

Write-Host "== Addon Python contract tests =="
Push-Location $AddonRoot
try {
    $AddonContractArgs = @()
    $AddonPytestConfig = Join-Path $AddonRoot "tests\conftest.py"
    if ((Test-Path $AddonPytestConfig) -and
        (Select-String -LiteralPath $AddonPytestConfig -Pattern "--companion-root" -SimpleMatch -Quiet)) {
        $AddonContractArgs = @("--companion-root", $RepoRoot, "--lua51", $Lua51)
    }
    Invoke-NativeChecked -Label "Addon Python contract tests" -Command {
        & $Python -m pytest -q tests @AddonContractArgs
    }
}
finally {
    Pop-Location
}

Write-Host "All checks passed."
