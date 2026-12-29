$ErrorActionPreference = "Stop"

# Exercise the wrapper, including AWS exit handling and JSON verdicts, with no network or SSM.
function Invoke-WebRequest {
    param($Uri)
    # Stop before the separate HttpClient redirect probe if the test target was lost.
    if ($Uri -notmatch '^http://(api|front)\.invalid/') {
        Write-Host "Unexpected HTTP target in synthetic canary"
        exit 1
    }
    if ($Uri -eq $probeUri) {
        if ($probeCode -eq 0) { throw "PRIVATE_HEALTH_BODY" }
        return @{ StatusCode = $probeCode; Content = $probeBody }
    }
    if ($Uri -like "*/healthz") { return @{ StatusCode = 200; Content = $validLiveness } }
    if ($Uri -like "*/health") { return @{ StatusCode = 200; Content = $validHealth } }
    $status = if ($Uri -like "*/token/") { 401 } else { 200 }
    return @{ StatusCode = $status; Content = "{}" }
}

function aws {
    $global:LASTEXITCODE = 0
    switch ("$($args[0]) $($args[1])") {
        "sts get-caller-identity" { return '{"Account":"test"}' }
        "autoscaling describe-auto-scaling-groups" {
            return '{"AutoScalingGroups":[{"MinSize":1,"DesiredCapacity":1,"MaxSize":1,"Instances":[{"HealthStatus":"Healthy","LifecycleState":"InService"}]}]}'
        }
        "elbv2 describe-target-groups" { return '{"TargetGroups":[{"TargetGroupArn":"test"}]}' }
        "elbv2 describe-target-health" { return '{"TargetHealthDescriptions":[{"TargetHealth":{"State":"healthy"}}]}' }
        "rds describe-db-instances" { return '{"DBInstances":[{"DBInstanceStatus":"available"}]}' }
        "elasticache describe-replication-groups" { return '{"ReplicationGroups":[{"Status":"available"}]}' }
        "sqs get-queue-url" { return '{"QueueUrl":"test"}' }
        "sqs get-queue-attributes" { return '{"Attributes":{"ApproximateNumberOfMessages":"0","ApproximateNumberOfMessagesNotVisible":"0"}}' }
        "batch describe-job-queues" { return '{"jobQueues":[{"state":"ENABLED","status":"VALID"}]}' }
        "batch describe-compute-environments" { return '{"computeEnvironments":[{"state":"ENABLED","status":"VALID"}]}' }
        "cloudwatch describe-alarms" {
            $impact = @{ AlarmName = "academy-api-UserImpact"; StateValue = "OK" }
            $inventory = @{
                MetricAlarms = @(
                    @{ AlarmName = "TargetTracking-test-AlarmLow-001"; StateValue = "ALARM"; AlarmActions = @("scalingPolicy") }
                    @{ AlarmName = "test-sqs-scale-in"; StateValue = "ALARM"; AlarmActions = @("scalingPolicy") }
                    @{ AlarmName = "ai-worker-queue-low"; StateValue = "ALARM"; Namespace = "AWS/SQS"
                        MetricName = "ApproximateNumberOfMessagesVisible"; ComparisonOperator = "LessThanThreshold"; ActionsEnabled = $false }
                    @{ AlarmName = "idle-queue"; StateValue = "INSUFFICIENT_DATA" }
                )
                CompositeAlarms = @($impact)
            }
            switch ($scenario) {
                "impact" { $impact.StateValue = "ALARM" }
                "insufficient" { $impact.StateValue = "INSUFFICIENT_DATA" }
                "missing" { $inventory.CompositeAlarms = @() }
                "metric" { $inventory.MetricAlarms += @{ AlarmName = "api-5xx"; StateValue = "ALARM" } }
                "composite" { $inventory.CompositeAlarms += @{ AlarmName = "api-errors"; StateValue = "ALARM" } }
                "denied" { $global:LASTEXITCODE = 1 }
                "empty" { return }
                "partial" { $inventory.Remove("MetricAlarms") }
                "missing-composites" { $inventory.Remove("CompositeAlarms") }
                "truncated" { $inventory.NextToken = "more" }
                "malformed" { $impact.StateValue = @("OK") }
                "duplicate" { $inventory.CompositeAlarms += $impact }
            }
            if ($args -notcontains "CompositeAlarm") { $inventory.Remove("CompositeAlarms") }
            if ($args -notcontains "MetricAlarm" -and $args -contains "--alarm-types") { $inventory.Remove("MetricAlarms") }
            if ($args -contains "--state-value") {
                foreach ($group in @("MetricAlarms", "CompositeAlarms")) {
                    if ($inventory.ContainsKey($group)) {
                        $inventory[$group] = @($inventory[$group] | Where-Object StateValue -eq "ALARM")
                    }
                }
            }
            return ConvertTo-Json -Depth 6 -Compress -InputObject $inventory
        }
        default { throw "Unexpected AWS operation" }
    }
}

function Assert-CanaryResult($scenario, $expectedStatus, $expectedDetail, $expectedExit, $mode = "Quick") {
    # Plain HTTP skips the separate direct HttpClient redirect probe.
    $raw = & "$PSScriptRoot/run-production-canary.ps1" -Mode $mode -Json -SkipRemoteDjango -AwsProfile "synthetic" `
        -ApiBaseUrl "http://api.invalid" -FrontBaseUrl "http://front.invalid"
    $exitCode = $LASTEXITCODE
    if ($raw -match "PRIVATE_HEALTH_BODY") { throw "Health payload exposed in canary output" }
    $result = $raw | ConvertFrom-Json
    $rows = @($result.rows | Where-Object Name -eq "cloudwatch_service_alarms")
    $verdict = if ($expectedStatus -eq "WARN") { "WARNING" } else { $expectedStatus }
    if ($rows.Count -ne 1 -or $rows[0].Status -ne $expectedStatus -or $rows[0].Detail -notlike "*$expectedDetail*" -or
        $exitCode -ne $expectedExit -or $result.verdict -ne $verdict) {
        throw "$scenario ($mode) exit=$exitCode verdict=$($result.verdict) row=$($rows | ConvertTo-Json -Compress)"
    }
}

function Assert-HealthFailure($endpoint, $probeBody, $probeCode = 200) {
    $probeUri = "http://api.invalid/$endpoint"
    $raw = & "$PSScriptRoot/run-production-canary.ps1" -Json -SkipAws -SkipRemoteDjango -AwsProfile "synthetic" `
        -ApiBaseUrl "http://api.invalid" -FrontBaseUrl "http://front.invalid" *>&1
    $exitCode = $LASTEXITCODE
    if ($raw -match "PRIVATE_HEALTH_BODY") { throw "Health response or error exposed in canary output" }
    $result = $raw | ConvertFrom-Json
    $failed = @($result.rows | Where-Object Status -eq "FAIL")
    if ($exitCode -ne 1 -or $result.verdict -ne "FAIL" -or $failed.Count -ne 1 -or $failed[0].Name -ne "api_$endpoint") {
        throw "$endpoint HTTP $probeCode expected only api_$endpoint to fail, got $($result.verdict) exit=$exitCode"
    }
}

$validLiveness = '{"status":"ok","service":"academy-api","extra":"PRIVATE_HEALTH_BODY"}'
$validHealth = '{"status":"healthy","service":"academy-api","database":"connected","extra":"PRIVATE_HEALTH_BODY"}'
$previousProfile = $env:AWS_PROFILE
$previousRegion = $env:AWS_DEFAULT_REGION
try {
    foreach ($endpoint in @("healthz", "health")) {
        Assert-HealthFailure $endpoint '{}'
        Assert-HealthFailure $endpoint '<html>PRIVATE_HEALTH_BODY</html>'
        Assert-HealthFailure $endpoint '' 0
    }
    Assert-HealthFailure "healthz" $validLiveness 201
    Assert-HealthFailure "healthz" '{"service":"other-api","status":"ok"}'
    Assert-HealthFailure "healthz" '{"service":"academy-api","status":["ok"]}'
    Assert-HealthFailure "healthz" $validHealth
    Assert-HealthFailure "health" $validHealth 503
    Assert-HealthFailure "health" "[$validHealth]"
    Assert-HealthFailure "health" '{"service":"academy-api","status":"healthy","database":"disconnected"}'
    Assert-HealthFailure "health" '{"service":"academy-api","status":"unhealthy","database":"connected"}'
    Assert-HealthFailure "health" '{"service":"academy-api","status":"healthy","database":["connected"]}'
    Assert-CanaryResult "impact" "FAIL" "academy-api-UserImpact" 1
    Assert-CanaryResult "metric" "FAIL" "api-5xx" 1
    Assert-CanaryResult "composite" "FAIL" "api-errors" 1
    Assert-CanaryResult "missing" "FAIL" "academy-api-UserImpact" 1
    Assert-CanaryResult "insufficient" "WARN" "INSUFFICIENT_DATA" 0
    Assert-CanaryResult "insufficient" "WARN" "INSUFFICIENT_DATA" 2 "PostDeploy"
    foreach ($case in @("denied", "empty", "partial", "missing-composites", "truncated", "malformed", "duplicate")) {
        Assert-CanaryResult $case "FAIL" "CloudWatch" 1
    }
    Assert-CanaryResult "normal" "PASS" "academy-api-UserImpact" 0
} finally {
    $env:AWS_PROFILE = $previousProfile
    $env:AWS_DEFAULT_REGION = $previousRegion
}
Write-Output "PASS: production canary checks HTTP health, response privacy, CloudWatch alarms and exit codes"
