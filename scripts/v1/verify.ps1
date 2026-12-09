# ==============================================================================
# Academy v1 — 새 PC 6단계 검증 자동화.
# 1) bootstrap  2) deploy -Plan  3) PruneLegacy 후보 미리보기  4) deploy  5) deploy 재실행(No-op)  6) Evidence 위치 안내
# AWS/Cloudflare credentials are supplied by the caller through the intended profile or process environment; this script does not load backend/.env.
# 로그: logs/v1/YYYYMMDD-HHMMSS-verify.log
# ==============================================================================
param([string]$AwsProfile = "")
$ErrorActionPreference = "Stop"
$ScriptRoot = $PSScriptRoot
$RepoRoot = (Resolve-Path (Join-Path $ScriptRoot "..\..")).Path

if ($AwsProfile -and $AwsProfile.Trim() -ne "") {
    $env:AWS_PROFILE = $AwsProfile.Trim()
    if (-not $env:AWS_DEFAULT_REGION) { $env:AWS_DEFAULT_REGION = "ap-northeast-2" }
}
$LogDir = Join-Path $RepoRoot "logs\v1"
$Timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$LogFile = Join-Path $LogDir "$Timestamp-verify.log"

if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir -Force | Out-Null }

function Write-Log { param($Msg) $Msg | Tee-Object -FilePath $LogFile -Append; Write-Host $Msg }
function Run-Step {
    param([string]$Name, [scriptblock]$Run, [string]$FailMessage = "Step failed.")
    Write-Log "`n--- $Name ---"
    try {
        $out = & $Run 2>&1
        $out | ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "ExitCode $LASTEXITCODE" }
        return @{ Ok = $true; Output = $out }
    }
    catch {
        Write-Log "FAIL: $FailMessage"
        Write-Log "Command/Error: $_"
        Write-Log "Log file: $LogFile"
        throw
    }
}

$results = @()
try {
    Write-Log "=== Verify v1 started $Timestamp ==="
    Write-Log "Log: $LogFile"

    # 1) Bootstrap
    $null = Run-Step "1) bootstrap.ps1" {
        Push-Location $RepoRoot
        & (Join-Path $ScriptRoot "bootstrap.ps1")
        Pop-Location
    } "bootstrap failed. Fix env/aws/params then retry."
    $results += [PSCustomObject]@{ Step = "1) bootstrap"; Result = "OK"; Detail = "" }

    # 2) deploy -Plan
    $planOut = $null
    $null = Run-Step "2) deploy.ps1 -Plan" {
        Push-Location $RepoRoot
        $deployArgs = @{ Env = "prod"; Plan = $true }
        if ($AwsProfile) { $deployArgs["AwsProfile"] = $AwsProfile }
        $planOut = & (Join-Path $ScriptRoot "deploy.ps1") @deployArgs 2>&1
        $planOut | ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "ExitCode $LASTEXITCODE" }
        Pop-Location
        $planOut
    } "deploy -Plan failed. Check drift/params."
    $results += [PSCustomObject]@{ Step = "2) deploy -Plan"; Result = "OK"; Detail = "Reports: docs/reports/" }

    # 3) PruneLegacy preview only. Destructive prune is always a separate,
    # explicit operator action after reviewing this candidate table.
    $null = Run-Step "3) deploy.ps1 -Plan -PruneLegacy (preview only)" {
        Push-Location $RepoRoot
        $deployArgs = @{ Env = "prod"; Plan = $true; PruneLegacy = $true }
        if ($AwsProfile) { $deployArgs["AwsProfile"] = $AwsProfile }
        & (Join-Path $ScriptRoot "deploy.ps1") @deployArgs 2>&1 | ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "ExitCode $LASTEXITCODE" }
        Pop-Location
    } "PruneLegacy preview failed. Check log."
    $results += [PSCustomObject]@{ Step = "3) PruneLegacy preview"; Result = "OK"; Detail = "No deletes executed" }

    # 4) deploy Ensure
    $null = Run-Step "4) deploy.ps1" {
        Push-Location $RepoRoot
        $deployArgs = @{ Env = "prod" }
        if ($AwsProfile) { $deployArgs["AwsProfile"] = $AwsProfile }
        & (Join-Path $ScriptRoot "deploy.ps1") @deployArgs 2>&1 | ForEach-Object { Write-Log $_ }
        if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "ExitCode $LASTEXITCODE" }
        Pop-Location
    } "Deploy failed."
    $results += [PSCustomObject]@{ Step = "4) deploy"; Result = "OK"; Detail = "" }

    # 5) deploy 재실행 → No-op
    $step5 = Run-Step "5) deploy.ps1 (rerun, expect No-op)" {
        Push-Location $RepoRoot
        $deployArgs = @{ Env = "prod" }
        if ($AwsProfile) { $deployArgs["AwsProfile"] = $AwsProfile }
        $out = & (Join-Path $ScriptRoot "deploy.ps1") @deployArgs 2>&1 | Out-String
        if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "ExitCode $LASTEXITCODE" }
        Pop-Location
        $out
    } "Second deploy failed."
    $deployOut = if ($step5.Output) { $step5.Output | Out-String } else { "" }
    $noOp = ($deployOut -match "Idempotent|No changes required") -or ($deployOut -match "No changes")
    if (-not $noOp) {
        Write-Log "FAIL: No-op phrase not found in output (Idempotent / No changes required)."
    }
    $results += [PSCustomObject]@{ Step = "5) deploy (No-op)"; Result = if ($noOp) { "OK" } else { "FAIL" }; Detail = if ($noOp) { "No-op confirmed" } else { "See log" } }

    # 6) Evidence 위치
    $results += [PSCustomObject]@{ Step = "6) Evidence"; Result = "-"; Detail = "docs/reports/, deploy stdout" }
}
catch {
    Write-Log "`n=== VERIFY STOPPED ==="
    Write-Log "Failure: $($_.Exception.Message)"
    Write-Log "Log: $LogFile"
    $results | Format-Table -AutoSize
    exit 1
}

Write-Log "`n=== Verify v1 result table ==="
$results | Format-Table -AutoSize
Write-Log "`nLog: $LogFile"

# Write verify.latest.md from current state (drift + evidence snapshot)
$ceOk = $false
$qOk = $false
$ebOk = $false
$asgOk = $false
$apiLtOk = $false
$apiOk = $false
$ssmOk = $false
$reportSaved = $false
$locationPushed = $false
$reportError = $null
try {
    Push-Location $RepoRoot | Out-Null
    $locationPushed = $true
    . (Join-Path $ScriptRoot "core\ssot.ps1")
    . (Join-Path $ScriptRoot "core\aws.ps1")
    . (Join-Path $ScriptRoot "core\diff.ps1")
    . (Join-Path $ScriptRoot "core\evidence.ps1")
    . (Join-Path $ScriptRoot "core\reports.ps1")
    . (Join-Path $ScriptRoot "core\verify_decision.ps1")
    Load-SSOT -Env prod | Out-Null
    $script:PlanMode = $true
    $driftRows = Get-StructuralDrift
    $ev = Get-EvidenceSnapshot -NetprobeJobId "" -NetprobeStatus "see deploy"
    $sb = [System.Text.StringBuilder]::new()
    [void]$sb.AppendLine("## Checks")
    $developmentPairCount = @(Get-DevelopmentBatchInventory).Count
    $ceOk = Test-VerifyDriftRows -Rows $driftRows -ResourceType "Batch CE" -ExpectedCount ($script:SSOT_CE.Count + $developmentPairCount)
    [void]$sb.AppendLine("- Batch CE VALID/ENABLED: $(if ($ceOk) { 'PASS' } else { 'FAIL' })")
    $qOk = Test-VerifyDriftRows -Rows $driftRows -ResourceType "Batch Queue" -ExpectedCount ($script:SSOT_Queue.Count + $developmentPairCount)
    [void]$sb.AppendLine("- Batch Queue ENABLED: $(if ($qOk) { 'PASS' } else { 'FAIL' })")
    $ebOk = Test-VerifyDriftRows -Rows $driftRows -ResourceType "EventBridge" -ExpectedCount $script:SSOT_EventBridgeRule.Count
    [void]$sb.AppendLine("- EventBridge ENABLED: $(if ($ebOk) { 'PASS' } else { 'FAIL' })")
    $asgOk = Test-VerifyDriftRows -Rows $driftRows -ResourceType "ASG" -ExpectedCount $script:SSOT_ASG.Count
    [void]$sb.AppendLine("- ASG desired/min/max (incl. API ASG): $(if ($asgOk) { 'PASS' } else { 'FAIL' })")
    $apiLtRows = @($driftRows | Where-Object { $_.ResourceType -eq "API LT" })
    $apiLtOk = (
        $apiLtRows.Count -ge 1 -and
        @($apiLtRows | Where-Object { $_.Action -ne "NoOp" }).Count -eq 0
    )
    [void]$sb.AppendLine("- API ASG/LT drift: $(if ($apiLtOk) { 'PASS' } else { 'FAIL' })")
    $apiOk = ($ev -and $ev["apiHealth"] -eq "OK")
    [void]$sb.AppendLine("- API health 200: $(if ($apiOk) { 'PASS' } else { 'FAIL' })")
    [void]$sb.AppendLine("- Build: GitHub Actions only (build server 없음) — PASS")
    $ssmOk = ($ev -and $ev["ssmWorkersEnvExists"] -eq "yes")
    [void]$sb.AppendLine("- SSM online: $(if ($ssmOk) { 'PASS' } else { 'FAIL' })")
    [void]$sb.AppendLine("- Netprobe: (see last deploy Evidence)")
    [void]$sb.AppendLine("")
    [void]$sb.AppendLine("## Result table")
    foreach ($r in $results) { [void]$sb.AppendLine("- $($r.Step): $($r.Result) $($r.Detail)") }
    Save-VerifyReport -MarkdownContent $sb.ToString()
    $reportSaved = $true
}
catch {
    $reportError = $_
    Write-Log "FAIL: Could not write verify.latest.md: $_"
}
finally {
    if ($locationPushed) { Pop-Location | Out-Null }
}

try {
    if (-not (Get-Command Assert-VerifyClosure -ErrorAction SilentlyContinue)) {
        . (Join-Path $ScriptRoot "core\verify_decision.ps1")
    }
    Assert-VerifyClosure `
        -NoOp $noOp `
        -BatchCompute $ceOk `
        -BatchQueue $qOk `
        -EventBridge $ebOk `
        -Asg $asgOk `
        -ApiLaunchTemplate $apiLtOk `
        -ApiHealth $apiOk `
        -SsmWorkersEnv $ssmOk `
        -ReportSaved $reportSaved
} catch {
    Write-Log "=== VERIFY FAILED CLOSED ==="
    Write-Log "Failure: $($_.Exception.Message)"
    if ($reportError) { Write-Log "Report error: $reportError" }
    Write-Log "Log: $LogFile"
    exit 1
}

Write-Log "=== Verify v1 done ===`n"
