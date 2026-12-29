$ErrorActionPreference = "Stop"

# Exercise the normal entry point with synthetic AWS/GitHub responses only.
function Invoke-WebRequest {
    param($Uri)
    if ($Uri -like "*/health" -and $scenario -eq "db-down") { return @{ StatusCode = 503; Content = "{}" } }
    if ($Uri -like "*/health" -and $invalidResponses.ContainsKey($scenario)) {
        return @{ StatusCode = 200; Content = $invalidResponses[$scenario] }
    }
    @{ StatusCode = 200; Content = '{"status":"healthy","database":"connected","service":"academy-api"}' }
}

function gh {
    $global:LASTEXITCODE = 0
    $release = @{
        databaseId = 101; name = "Release"; headBranch = "main"; headSha = "123456789abc"
        createdAt = "2026-11-20T10:30:00Z"; status = "completed"; conclusion = "success"
    }
    if ($args -contains "--workflow") {
        if (($args -join " ") -notmatch "--workflow v1-build-and-push-latest.yml --branch main") {
            throw "Unexpected release query"
        }
        if ($scenario -eq "unavailable") { $global:LASTEXITCODE = 1; return "[]" }
        if ($scenario -eq "missing") { return "[]" }
        if ($scenario -eq "waiting") { $release.status = "waiting"; $release.conclusion = "" }
        return ConvertTo-Json -AsArray $release -Compress
    }
    $cron = $release.Clone()
    $cron.databaseId = 102
    $cron.name = "Dev Alerts Cron"
    $cron.conclusion = "failure"
    ConvertTo-Json -InputObject @($cron, $release) -Compress
}

function aws {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq "ecr" -and $args[1] -eq "describe-images") {
        if ($args -contains "--no-paginate" -or $args -contains "--max-items") { throw "Truncated ECR query" }
        if ($args -notcontains "academy-video-worker") { return "0" }
        switch ($scenario) {
            "unavailable" { $global:LASTEXITCODE = 1; return "100" }
            "missing" { return }
            "no-data" { return "100", "invalid" }
            "waiting" { return "100" }
            default { return "100", "52" }
        }
    }
    if ($args[0] -eq "rds" -and $args[1] -eq "describe-db-instances") {
        return '{"DBInstances":[{"DBInstanceStatus":"backing-up"}]}'
    }
    if ($args[0] -ne "cloudwatch" -or $args[1] -ne "describe-alarms") { return "{}" }
    if ($args -notcontains "MetricAlarm" -or $args -notcontains "CompositeAlarm") { throw "Incomplete alarm query" }
    if ($scenario -eq "unavailable") { $global:LASTEXITCODE = 1; return "{}" }
    $composites = @(@{ AlarmName = "academy-api-UserImpact"; StateValue = $alarmState })
    if ($scenario -eq "missing") { $composites = @() }
    $control = @{ AlarmName = "autoscaling"; ActionsEnabled = $true; AlarmActions = @("scalingPolicy"); StateValue = "ALARM" }
    ConvertTo-Json -Depth 4 -Compress -InputObject @{ MetricAlarms = @($control); CompositeAlarms = $composites }
}

function Read-HealthOutput($scenario, $alarmState) {
    (& "$PSScriptRoot/run-ops-healthcheck.ps1" *>&1) -join "`n"
}

function Assert-Contains($output, $expected) {
    if (-not $output.Contains($expected)) { throw "Missing healthcheck output: $expected" }
}

$invalidResponses = @{
    "html" = "<html/>"
    "split-array" = '[{"service":"academy-api"},{"status":"healthy"},{"database":"connected"}]'
    "singleton-array" = '[{"service":"academy-api","status":"healthy","database":"connected"}]'
    "array-fields" = '{"service":["academy-api"],"status":["healthy"],"database":["connected"]}'
}
$output = Read-HealthOutput "normal" "OK"
Assert-Contains $output "Release #101 (main@12345678)"
Assert-Contains $output "Dev Alerts Cron #102"
Assert-Contains $output "academy-api-UserImpact: OK"
Assert-Contains $output "academy-api: 0개 이미지"
Assert-Contains $output "academy-video-worker: 152개 이미지"
Assert-Contains $output "ECR academy-video-worker에 이미지 152개"
Assert-Contains $output "backing-up (백업 진행 중, API의 DB 연결 확인됨)"
if ($output.Contains("RDS 상태가 'backing-up'")) { throw "Healthy backup raised an incident" }
if ([regex]::Matches($output, "Release #101").Count -ne 1) { throw "Release printed multiple times" }

$output = Read-HealthOutput "waiting" "ALARM"
Assert-Contains $output "UTC — waiting"
Assert-Contains $output "CloudWatch 알람 발생: academy-api-UserImpact"
Assert-Contains $output "academy-video-worker: 100개 이미지"
if ($output.Contains("ECR academy-video-worker에 이미지")) { throw "100 images exceeded threshold" }
if ($output.Contains("CloudWatch 알람 발생: autoscaling")) { throw "Scaling control raised an incident" }

$output = Read-HealthOutput "no-data" "INSUFFICIENT_DATA"
Assert-Contains $output "CloudWatch 알람 데이터 부족: academy-api-UserImpact"
Assert-Contains $output "ECR academy-video-worker 이미지 수 응답 오류"

$output = Read-HealthOutput "missing" ""
Assert-Contains $output "최근 운영 배포 실행 내역 없음"
Assert-Contains $output "academy-api-UserImpact 경보를 확인할 수 없음"
Assert-Contains $output "ECR academy-video-worker 이미지 수 응답 없음"

$output = Read-HealthOutput "unavailable" ""
Assert-Contains $output "최근 운영 배포 조회 실패"
Assert-Contains $output "CloudWatch 알람 조회 실패"
Assert-Contains $output "ECR academy-video-worker 이미지 수 조회 실패"
if ($output.Contains("academy-video-worker: 100개 이미지")) { throw "Partial ECR response accepted" }
Assert-Contains $output "Dev Alerts Cron #102"
foreach ($scenario in (@("db-down") + $invalidResponses.Keys)) {
    $output = Read-HealthOutput $scenario "OK"
    Assert-Contains $output "RDS 상태가 'backing-up' — 즉시 확인 필요"
}
Write-Output "PASS: production release, ECR pagination, CloudWatch alarms and RDS backup health"
