# API: ALB + ASG (Step D). EIP 제거. Private subnet + sg-app, ALB health /healthz.
# AWS/Cloudflare credentials are supplied by the caller through the intended profile or process environment; this script does not load backend/.env.
$ErrorActionPreference = "Stop"

# EC2 부팅 시 Docker 설치 → ECR Pull → Django 컨테이너 8000 포트 실행. API_IMAGE_URI 등은 런타임 치환.
function Get-ApiLaunchTemplateUserData {
    param(
        [string]$ApiImageUri,
        [string]$Region,
        [string]$SsmApiEnvParam,
        [string]$DeploymentId = "",
        [ValidateSet(
            "apps.api.config.settings.prod",
            "apps.api.config.settings.development"
        )]
        [string]$ExpectedSettingsModule = "apps.api.config.settings.prod",
        [string]$LogGroup = ""
    )
    if (-not $ApiImageUri -or -not $Region) { return "" }
    if ($LogGroup -and $LogGroup -notmatch '^/academy/[a-z0-9/-]+$') {
        throw "API CloudWatch log group is outside the approved /academy/* namespace: $LogGroup"
    }
    $ecrHost = $ApiImageUri.Split("/")[0]
    $deployComment = if ($DeploymentId) { "# DEPLOYMENT_ID=$DeploymentId" } else { "# DEPLOYMENT_ID=" }
    $script = @"
#!/bin/bash
set -e
$deployComment
export AWS_REGION="$Region"
LOG=/var/log/academy-api-userdata.log
touch "`$LOG"
log() { echo "`$(date -Iseconds) `$*" >> "`$LOG"; }
# 0) 네트워크/IMDSv2 준비 대기 (ECR 연결 타임아웃·로그 추적성 보장)
IMDS_TOKEN=""
INSTANCE_ID=""
for i in 1 2 3 4 5 6 7 8 9 10; do
  IMDS_TOKEN="`$(curl -sf --connect-timeout 2 -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 21600" http://169.254.169.254/latest/api/token || true)"
  if [ -n "`$IMDS_TOKEN" ]; then
    INSTANCE_ID="`$(curl -sf --connect-timeout 2 -H "X-aws-ec2-metadata-token: `$IMDS_TOKEN" http://169.254.169.254/latest/meta-data/instance-id || true)"
    if [ -n "`$INSTANCE_ID" ]; then break; fi
  fi
  sleep 3
done
# 1) Docker 설치 및 기동 (Amazon Linux 2 / AL2023)
# IMDS can be ready before DNS for Amazon Linux package repositories.
manager=yum
if command -v dnf &>/dev/null; then manager=dnf; fi
for attempt in 1 2 3 4 5; do
  if "`$manager" install -y docker; then break; fi
  if [ "`$attempt" -eq 5 ]; then
    log "Docker package installation failed after 5 attempts"
    exit 1
  fi
  log "Docker package installation attempt `$attempt failed, retrying"
  sleep "`$((attempt * 5))"
done
systemctl start docker
systemctl enable docker
# 2) ECR 로그인 및 digest-pinned 이미지 Pull (재시도로 일시적 타임아웃 완화).
ecr_ok=false
for attempt in 1 2 3 4 5; do
  if aws ecr get-login-password --region $Region 2>>"`$LOG" | docker login --username AWS --password-stdin $ecrHost 2>>"`$LOG"; then
    if docker pull $ApiImageUri 2>>"`$LOG"; then ecr_ok=true; break; fi
  fi
  log "ECR attempt `$attempt failed, retrying in 15s"
  sleep 15
done
if [ "`$ecr_ok" != "true" ]; then
  log "ECR login/pull failed after retries. Image: $ApiImageUri"
  exit 1
fi
# 3) API env (SSM) -> validated env file. API must never boot with worker
# settings or without its explicitly selected API settings module.
if [ -z "$SsmApiEnvParam" ]; then
  log "API SSM env parameter is required"
  exit 1
fi
mkdir -p /opt
umask 077
env_ok=false
for attempt in 1 2 3 4 5; do
  ENV_JSON="`$(aws ssm get-parameter --name "$SsmApiEnvParam" --with-decryption --query Parameter.Value --output text --region $Region 2>>"`$LOG")" || true
  if [ -n "`$ENV_JSON" ] && printf '%s' "`$ENV_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); expected='$ExpectedSettingsModule'; actual=str(d.get('DJANGO_SETTINGS_MODULE','')).strip(); assert actual == expected, f'DJANGO_SETTINGS_MODULE must be {expected!r} (actual={actual!r})'; [print(k+'='+str(v)) for k,v in d.items()]" > /opt/api.env.next 2>>"`$LOG"; then
    if [ -s /opt/api.env.next ]; then
      mv /opt/api.env.next /opt/api.env
      env_ok=true
      break
    fi
  fi
  rm -f /opt/api.env.next
  log "API env attempt `$attempt failed, retrying in 10s"
  sleep 10
done
if [ "`$env_ok" != "true" ]; then
  log "API env fetch/validation failed after retries: $SsmApiEnvParam"
  exit 1
fi
API_ENV_FILE="--env-file /opt/api.env"
# 4) 기존 academy-api 컨테이너 정리 후 고정 digest 이미지로 실행
docker stop academy-api 2>/dev/null || true
docker rm academy-api 2>/dev/null || true
LOG_DRIVER_ARGS=()
if [ -n "$LogGroup" ]; then
  if [ -z "`$INSTANCE_ID" ]; then
    log "IMDSv2 instance id unavailable; refusing untraceable CloudWatch API logging"
    exit 1
  fi
  LOG_DRIVER_ARGS=(--log-driver awslogs --log-opt awslogs-region=$Region --log-opt awslogs-group=$LogGroup --log-opt awslogs-stream=academy-api/`$INSTANCE_ID)
fi
if ! docker run -d --restart unless-stopped --name academy-api -p 8000:8000 `$API_ENV_FILE `${LOG_DRIVER_ARGS[@]} $ApiImageUri 2>>"`$LOG"; then
  log "docker run failed. Image: $ApiImageUri"
  exit 1
fi
"@
    return $script.Trim()
}

function Resolve-ApiLaunchTemplateDeploymentId {
    param([string]$ApiImageUri)
    if (-not $ApiImageUri) { return "ssot" }
    if ($ApiImageUri -match '@(sha256:[0-9a-f]{64})$') { return $matches[1] }
    if ($ApiImageUri -match ':([^/:]+)$') { return $matches[1] }
    return "ssot"
}

# ECR academy-api: legacy policy에서만 latest 허용. Production SSOT는 최신 sha-*를
# digest로 해석하여 Launch Template userdata에 고정한다.
function Get-LatestApiImageUri {
    $repo = $script:EcrApiRepo
    if (-not $repo) { return $null }
    if ($script:EcrUseLatestTag) {
        if ($script:EcrImmutableTagRequired) { throw "SSOT conflict: immutableTagRequired cannot be combined with useLatestTag." }
        return "$($script:AccountId).dkr.ecr.$($script:Region).amazonaws.com/${repo}:latest"
    }
    return Get-ImmutableEcrImageUri -RepoName $repo
}

function Get-APIASGInstanceIds {
    $r = Invoke-AwsJson @("autoscaling", "describe-auto-scaling-groups", "--auto-scaling-group-names", $script:ApiASGName, "--region", $script:Region, "--output", "json")
    if (-not $r -or -not $r.AutoScalingGroups -or $r.AutoScalingGroups.Count -eq 0) { return @() }
    $instances = $r.AutoScalingGroups[0].Instances |
        Where-Object { $_.LifecycleState -eq "InService" -and $_.HealthStatus -eq "Healthy" } |
        ForEach-Object { $_.InstanceId }
    return @($instances)
}

# SSM에 갱신된 /academy/api/env를 기동 중인 API 인스턴스에 적용 후 컨테이너 재시작 (배포 후 Sync 반영용).
function Invoke-RefreshApiEnvOnInstances {
    if ($script:PlanMode) { return }
    $ids = @(Get-APIASGInstanceIds)
    if (-not $ids -or $ids.Count -eq 0) {
        Write-Host "No API ASG instances to refresh env." -ForegroundColor Gray
        return
    }
    $ssmParam = $script:SsmApiEnv
    $region = $script:Region
    $inlinePath = Join-Path (Join-Path $PSScriptRoot "..") "inline\refresh-api-env.sh"
    if (-not (Test-Path -LiteralPath $inlinePath)) {
        Write-Warn "Inline script not found: $inlinePath; run refresh-api-env.ps1 manually."
        return
    }
    $scriptContent = [System.IO.File]::ReadAllText($inlinePath) -replace "`r`n", "`n" -replace "`r", "`n"
    $scriptContent = $scriptContent -replace 'SSM_PARAM="\$\{1:-/academy/api/env\}"', "SSM_PARAM=`"$ssmParam`"" -replace 'REGION="\$\{2:-ap-northeast-2\}"', "REGION=`"$region`""
    $scriptB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($scriptContent))
    $script = "echo $scriptB64 | base64 -d | bash"
    $params = @{ commands = @($script) }
    $paramsJson = $params | ConvertTo-Json -Compress
    Write-Host "Refreshing API env on $($ids.Count) instance(s) from SSM $ssmParam..." -ForegroundColor Cyan
    $failures = [System.Collections.ArrayList]::new()
    foreach ($instId in $ids) {
        try {
            $sendOut = Invoke-AwsJson @("ssm", "send-command", "--instance-ids", $instId, "--document-name", "AWS-RunShellScript", "--parameters", $paramsJson, "--region", $region, "--output", "json") 2>$null
            $cmdId = $sendOut.Command.CommandId
            if (-not $cmdId) {
                [void]$failures.Add("${instId}: send-command returned no command id")
                continue
            }
            $wait = 0
            $terminal = $false
            while ($wait -lt 360) {
                Start-Sleep -Seconds 3
                $wait += 3
                $inv = Invoke-AwsJson @("ssm", "get-command-invocation", "--command-id", $cmdId, "--instance-id", $instId, "--region", $region, "--output", "json") 2>$null
                if ($inv.Status -eq "Success") {
                    $terminal = $true
                    if ([string]$inv.StandardOutputContent -notmatch "API_ENV_REFRESH_PASS") {
                        [void]$failures.Add("${instId}: refresh returned no PASS marker")
                    } else {
                        Write-Host "  $instId : env refreshed and both health endpoints passed" -ForegroundColor Green
                    }
                    break
                }
                if ($inv.Status -in @("Failed", "Cancelled", "TimedOut", "Cancelling")) {
                    $terminal = $true
                    $detail = ([string]$inv.StandardErrorContent).Trim()
                    [void]$failures.Add("${instId}: $($inv.Status) $detail")
                    break
                }
            }
            if (-not $terminal) {
                [void]$failures.Add("${instId}: refresh timed out after 360s")
            }
        } catch {
            [void]$failures.Add("${instId}: $($_.Exception.Message)")
        }
    }
    if ($failures.Count -gt 0) {
        throw "API env refresh failed closed: $($failures -join '; ')"
    }
    if ($script:ApiBaseUrl) {
        Wait-ApiHealth200 -ApiBaseUrl $script:ApiBaseUrl -TimeoutSec 120
    }
}

# ci-build.latest.md의 현재 표 형식(| repo | tags | imageDigest |)을 파싱한다.
# :latest는 호환 alias일 뿐 증거가 아니므로 parser 계약에 포함하지 않는다.
function Get-CiBuildImageDigests {
    param([string]$Path)

    $digests = @{}
    $gitSha = $null
    if (-not $Path -or -not (Test-Path $Path)) {
        return [PSCustomObject]@{ GitSha = $gitSha; Digests = $digests }
    }

    $content = Get-Content -Path $Path -Raw -ErrorAction SilentlyContinue
    if ($content -match '\*\*gitSha:\*\*\s*([0-9a-fA-F]{7,40})') {
        $gitSha = $matches[1]
    } elseif ($content -match 'gitSha:\s*([0-9a-fA-F]{7,40})') {
        $gitSha = $matches[1]
    }

    foreach ($line in ($content -split "`r?`n")) {
        if ($line -match '^\|\s*(academy-[^|\s]+)\s*\|\s*([^|]*)\|\s*(sha256:[a-fA-F0-9]{64})\s*\|') {
            $digests[$matches[1]] = $matches[3]
        }
    }

    return [PSCustomObject]@{ GitSha = $gitSha; Digests = $digests }
}

function Get-SuccessfulReleaseImageDigests {
    param([string]$Path)
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "Successful release manifest not found: $Path"
    }

    try {
        $manifestBytes = [System.IO.File]::ReadAllBytes($Path)
        $manifestHash = [Convert]::ToHexString(
            [System.Security.Cryptography.SHA256]::HashData($manifestBytes)
        )
        $utf8 = [System.Text.UTF8Encoding]::new($false, $true)
        $manifestContent = $utf8.GetString($manifestBytes).TrimStart([char]0xFEFF)
        $manifest = $manifestContent | ConvertFrom-Json -ErrorAction Stop
    } catch {
        throw "Successful release manifest cannot be read: $Path ($($_.Exception.Message))"
    }

    $expectedImages = @(
        "academy-base",
        "academy-api",
        "academy-video-worker",
        "academy-messaging-worker",
        "academy-ai-worker-cpu",
        "academy-tools-worker"
    )
    $imageProperties = if ($null -ne $manifest.images) {
        @($manifest.images.PSObject.Properties)
    } else {
        @()
    }
    $actualImages = @($imageProperties | ForEach-Object { $_.Name })
    $unexpectedImages = @($actualImages | Where-Object { $_ -notin $expectedImages })
    $missingImages = @($expectedImages | Where-Object { $_ -notin $actualImages })
    $schemaVersionValid = $manifest.schemaVersion -is [long] -and $manifest.schemaVersion -eq 1
    $completeValid = $manifest.complete -is [bool] -and $manifest.complete -eq $true
    $statusValid = $manifest.status -is [string] -and $manifest.status -ceq "successful"
    $gitShaValid = $manifest.gitSha -is [string] -and $manifest.gitSha -match '^[0-9a-fA-F]{40}$'
    if (
        -not $schemaVersionValid -or
        -not $completeValid -or
        -not $statusValid -or
        -not $gitShaValid -or
        $imageProperties.Count -ne $expectedImages.Count -or
        $unexpectedImages.Count -gt 0 -or
        $missingImages.Count -gt 0
    ) {
        throw "Release manifest is not complete/successful with the required six images: $Path"
    }
    $digests = @{}
    foreach ($property in $imageProperties) {
        $digest = [string]$property.Value.digest
        if ($digest -notmatch '^sha256:[0-9a-f]{64}$') { throw "Invalid release digest: $($property.Name)=$digest" }
        $digests[$property.Name] = $digest
    }
    return [PSCustomObject]@{
        GitSha = [string]$manifest.gitSha
        Digests = $digests
        ManifestHash = $manifestHash
    }
}

function Format-RuntimeImageMarkdownCell {
    param($Value)
    if ($null -eq $Value) { return "-" }
    $text = [string]$Value
    if ([string]::IsNullOrWhiteSpace($text)) { return "-" }
    return (($text.Trim() -replace '\r?\n', ' ') -replace '\|', '\|')
}

# 배포 후 API 인스턴스에서 실제 실행 중인 이미지 digest 수집 → runtime-images.latest.md 기록.
# successful release manifest의 academy-api digest와 인스턴스별 RepoDigests를 비교한다.
function Invoke-CollectRuntimeImagesReport {
    param([switch]$PassThru)

    $ids = @(Get-APIASGInstanceIds)
    $containerName = if ($script:ApiContainerName) { $script:ApiContainerName } else { "academy-api" }
    $shellContainerName = $containerName -replace "'", "'\''"
    $cmdTemplate = @'
set -u
CONTAINER_NAME='__CONTAINER_NAME__'
if ! command -v docker >/dev/null 2>&1; then
  echo "error=docker_not_found"
  exit 0
fi
if ! docker inspect "$CONTAINER_NAME" >/dev/null 2>&1; then
  echo "container_state=MISSING"
  echo "error=container_not_found"
  exit 0
fi
CONTAINER_ID="$(docker inspect "$CONTAINER_NAME" --format '{{.Id}}' 2>/dev/null || true)"
CONTAINER_IMAGE_ID="$(docker inspect "$CONTAINER_NAME" --format '{{.Image}}' 2>/dev/null || true)"
CONFIG_IMAGE="$(docker inspect "$CONTAINER_NAME" --format '{{.Config.Image}}' 2>/dev/null || true)"
CONTAINER_STATE="$(docker inspect "$CONTAINER_NAME" --format '{{.State.Status}}' 2>/dev/null || true)"
echo "container_id=$CONTAINER_ID"
echo "container_image_id=$CONTAINER_IMAGE_ID"
echo "config_image=$CONFIG_IMAGE"
echo "container_state=$CONTAINER_STATE"
if [ -n "$CONTAINER_IMAGE_ID" ]; then
  IMAGE_ID="$(docker image inspect "$CONTAINER_IMAGE_ID" --format '{{.Id}}' 2>/dev/null || true)"
  REPO_DIGESTS="$(docker image inspect "$CONTAINER_IMAGE_ID" --format '{{json .RepoDigests}}' 2>/dev/null || true)"
  REPO_TAGS="$(docker image inspect "$CONTAINER_IMAGE_ID" --format '{{json .RepoTags}}' 2>/dev/null || true)"
  echo "image_id=$IMAGE_ID"
  echo "repo_digests=$REPO_DIGESTS"
  echo "repo_tags=$REPO_TAGS"
fi
'@
    $cmd = $cmdTemplate.Replace("__CONTAINER_NAME__", $shellContainerName) -replace "`r`n", "`n"
    $params = @{ commands = @($cmd) }
    $paramsJson = $params | ConvertTo-Json -Compress

    $rows = [System.Collections.ArrayList]::new()
    $generated = Get-Date -Format "o"
    foreach ($instId in $ids) {
        $row = [PSCustomObject]@{
            InstanceId = $instId
            Container = $containerName
            ContainerState = "UNKNOWN"
            ContainerId = ""
            ContainerImageId = ""
            ConfigImage = ""
            ImageId = ""
            RepoDigests = "[]"
            RepoTags = "[]"
            CiMatch = "UNKNOWN"
            Error = ""
        }
        try {
            $sendOut = Invoke-AwsJson @("ssm", "send-command", "--instance-ids", $instId, "--document-name", "AWS-RunShellScript", "--parameters", $paramsJson, "--region", $script:Region, "--output", "json") 2>$null
            $cmdId = $sendOut.Command.CommandId
            if (-not $cmdId) {
                $row.Error = "ssm_send_command_no_id"
                [void]$rows.Add($row)
                continue
            }

            $wait = 0
            while ($wait -lt 40) {
                Start-Sleep -Seconds 2
                $wait += 2
                try {
                    $inv = Invoke-AwsJson @("ssm", "get-command-invocation", "--command-id", $cmdId, "--instance-id", $instId, "--region", $script:Region, "--output", "json") 2>$null
                } catch {
                    continue
                }
                if ($inv.Status -eq "Success") {
                    $out = $inv.StandardOutputContent
                    if ($out) {
                        foreach ($line in ($out -split "`r?`n")) {
                            if ($line -match '^\s*([^=]+)=(.*)$') {
                                $key = $matches[1].Trim()
                                $value = $matches[2].Trim()
                                switch ($key) {
                                    "container_id" { $row.ContainerId = $value }
                                    "container_image_id" { $row.ContainerImageId = $value }
                                    "config_image" { $row.ConfigImage = $value }
                                    "container_state" { $row.ContainerState = $value }
                                    "image_id" { $row.ImageId = $value }
                                    "repo_digests" { $row.RepoDigests = if ($value) { $value } else { "[]" } }
                                    "repo_tags" { $row.RepoTags = if ($value) { $value } else { "[]" } }
                                    "error" { $row.Error = $value }
                                }
                            }
                        }
                    }
                    break
                }
                if ($inv.Status -eq "Failed" -or $inv.Status -eq "Cancelled" -or $inv.Status -eq "TimedOut") {
                    $row.Error = "ssm_status_$($inv.Status)"
                    if ($inv.StandardErrorContent) { $row.Error = "$($row.Error): $($inv.StandardErrorContent.Trim())" }
                    break
                }
            }
            if ($row.ContainerState -eq "UNKNOWN" -and -not $row.Error) { $row.Error = "ssm_get_command_timeout" }
        } catch {
            $row.Error = $_.Exception.Message
        }
        [void]$rows.Add($row)
    }

    $repoRoot = if (Get-Command Get-RepoRoot -ErrorAction SilentlyContinue) {
        Get-RepoRoot
    } else {
        (Resolve-Path (Join-Path $PSScriptRoot "..\..\..")).Path
    }
    $ciPath = Join-Path $repoRoot "docs\reports\release-manifest.latest.json"
    $ciReport = Get-SuccessfulReleaseImageDigests -Path $ciPath
    $manifestHash = $ciReport.ManifestHash
    $ciDigest = $ciReport.Digests["academy-api"]

    foreach ($row in $rows) {
        if (-not $ciDigest) {
            $row.CiMatch = "NOT_CHECKED"
        } elseif ($row.RepoDigests -and $row.RepoDigests -ne "[]" -and $row.RepoDigests -match [regex]::Escape($ciDigest)) {
            $row.CiMatch = "PASS"
        } elseif ($row.RepoDigests -and $row.RepoDigests -ne "[]") {
            $row.CiMatch = "MISMATCH"
        } else {
            $row.CiMatch = "UNKNOWN"
        }
    }

    $overallStatus = "UNKNOWN"
    if ($rows.Count -eq 0) {
        $overallStatus = "UNKNOWN"
    } elseif (@($rows | Where-Object { $_.CiMatch -eq "MISMATCH" }).Count -gt 0) {
        $overallStatus = "MISMATCH"
    } elseif (@($rows | Where-Object { $_.CiMatch -eq "UNKNOWN" -or $_.CiMatch -eq "NOT_CHECKED" }).Count -gt 0) {
        $overallStatus = "UNKNOWN"
    } else {
        $overallStatus = "PASS"
    }

    $sb = [System.Text.StringBuilder]::new()
    [void]$sb.AppendLine("# V1 Runtime Images — API 인스턴스 실제 실행 이미지")
    [void]$sb.AppendLine("")
    [void]$sb.AppendLine("**Generated:** $generated")
    [void]$sb.AppendLine("**SSOT:** docs/ssot/params.yaml")
    [void]$sb.AppendLine("**Container:** $containerName")
    [void]$sb.AppendLine("")
    [void]$sb.AppendLine("### Successful Release vs Runtime")
    if ($overallStatus -eq "PASS") {
        [void]$sb.AppendLine("**PASS** — 모든 API 인스턴스가 release-manifest.latest.json의 academy-api digest와 일치합니다.")
    } elseif ($overallStatus -eq "MISMATCH") {
        [void]$sb.AppendLine("**MISMATCH** — 하나 이상의 API 인스턴스 런타임 RepoDigests가 성공 release digest와 다릅니다.")
    } else {
        [void]$sb.AppendLine("**UNKNOWN** — 성공 release digest 또는 런타임 RepoDigests를 완전히 확인하지 못했습니다.")
    }
    [void]$sb.AppendLine("- Successful release digest (academy-api): $(if ($ciDigest) { $ciDigest } else { 'not found' })")
    [void]$sb.AppendLine("- Release manifest SHA256: $manifestHash")
    [void]$sb.AppendLine("- Instance count: $($rows.Count)")
    [void]$sb.AppendLine("")
    [void]$sb.AppendLine("| InstanceId | Container | State | ConfigImage | ImageId | RepoDigests | CI Match | Error |")
    [void]$sb.AppendLine("|------------|-----------|-------|-------------|---------|-------------|----------|-------|")
    foreach ($row in $rows) {
        [void]$sb.AppendLine("| $(Format-RuntimeImageMarkdownCell $row.InstanceId) | $(Format-RuntimeImageMarkdownCell $row.Container) | $(Format-RuntimeImageMarkdownCell $row.ContainerState) | $(Format-RuntimeImageMarkdownCell $row.ConfigImage) | $(Format-RuntimeImageMarkdownCell $row.ImageId) | $(Format-RuntimeImageMarkdownCell $row.RepoDigests) | $(Format-RuntimeImageMarkdownCell $row.CiMatch) | $(Format-RuntimeImageMarkdownCell $row.Error) |")
    }
    Save-RuntimeImagesReport -MarkdownContent $sb.ToString()

    if ($PassThru) {
        return [PSCustomObject]@{
            Status = $overallStatus
            CiDigest = $ciDigest
            ManifestHash = $manifestHash
            Rows = $rows
        }
    }
}

function Test-APIHealth200 {
    param([string]$BaseUrl)
    $url = if ($BaseUrl) { $BaseUrl.TrimEnd('/') } else { $script:ApiBaseUrl }
    if (-not $url) { return $false }
    try {
        $r = Invoke-WebRequest -Uri "$url/$($script:ApiHealthPath.TrimStart('/'))" -UseBasicParsing -TimeoutSec 10
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

# Ensure API Launch Template: drift on AMI, SG, UserData, InstanceProfile → new version.
function Ensure-API-LaunchTemplate {
    if ($script:PlanMode) { return @{ LtId = $null; Updated = $false } }
    $ltName = $script:ApiLaunchTemplateName
    $currentSg = ($script:ApiSecurityGroupId -split '#')[0].Trim()
    if (-not $currentSg -and $script:SecurityGroupApp) { $currentSg = ($script:SecurityGroupApp -split '#')[0].Trim() }
    if (-not $currentSg) { throw "API SG required (SecurityGroupApp or api.securityGroupId)" }
    $r = Invoke-AwsJson @("ec2", "describe-launch-templates", "--launch-template-names", $ltName, "--region", $script:Region, "--output", "json")
    $currentAmi = $script:ApiAmiId
    $currentType = $script:ApiInstanceType
    $currentProfile = $script:ApiInstanceProfile
    $userDataRaw = $script:ApiUserData
    if (-not $userDataRaw -or $userDataRaw.Trim() -eq "") {
        $apiUri = Get-LatestApiImageUri
        if ($apiUri) {
            $deploymentId = Resolve-ApiLaunchTemplateDeploymentId -ApiImageUri $apiUri
            if ($script:ApiEnvVersion -and [int]$script:ApiEnvVersion -gt 0) {
                $deploymentId = "$deploymentId-env-v$([int]$script:ApiEnvVersion)"
            }
            $userDataRaw = Get-ApiLaunchTemplateUserData -ApiImageUri $apiUri -Region $script:Region -SsmApiEnvParam $script:SsmApiEnv -DeploymentId $deploymentId -LogGroup $script:ApiLogGroup
        } else {
            Write-Warn "No API image in ECR ($($script:EcrApiRepo)); Launch Template UserData left empty. Push academy-api image and re-run deploy."
        }
    }
    $currentUserData = if ($userDataRaw) { [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($userDataRaw)) } else { "" }

    $tagSpec = "TagSpecifications=[{ResourceType=instance,Tags=[{Key=$($script:ApiInstanceTagKey),Value=$($script:ApiInstanceTagValue)}]}]"
    $baseData = "ImageId=$currentAmi,InstanceType=$currentType,SecurityGroupIds=$currentSg,IamInstanceProfile={Name=$currentProfile},$tagSpec"
    if ($currentUserData) { $baseData += ",UserData=$currentUserData" }

    if (-not $r -or -not $r.LaunchTemplates -or $r.LaunchTemplates.Count -eq 0) {
        $create = Invoke-AwsJson @("ec2", "create-launch-template", "--launch-template-name", $ltName, "--version-description", "SSOT v1", "--launch-template-data", $baseData, "--region", $script:Region, "--output", "json")
        if (-not $create -or -not $create.LaunchTemplate) { throw "create-launch-template failed for $ltName" }
        Write-Ok "LaunchTemplate $ltName created"
        $script:ChangesMade = $true
        return @{ LtId = $create.LaunchTemplate.LaunchTemplateId; Updated = $true }
    }

    $ltId = $r.LaunchTemplates[0].LaunchTemplateId
    $verR = Invoke-AwsJson @("ec2", "describe-launch-template-versions", "--launch-template-id", $ltId, "--versions", '$Default', "--region", $script:Region, "--output", "json")
    if (-not $verR -or -not $verR.LaunchTemplateVersions -or $verR.LaunchTemplateVersions.Count -eq 0) { return @{ LtId = $ltId; Updated = $false } }
    $data = $verR.LaunchTemplateVersions[0].LaunchTemplateData
    $actualAmi = if ($data.PSObject.Properties['ImageId']) { $data.ImageId } else { $null }
    $actualType = if ($data.PSObject.Properties['InstanceType']) { $data.InstanceType } else { $null }
    $actualSg = $null
    if ($data.PSObject.Properties['SecurityGroupIds'] -and $data.SecurityGroupIds -and $data.SecurityGroupIds.Count -gt 0) { $actualSg = $data.SecurityGroupIds[0] }
    elseif ($data.PSObject.Properties['SecurityGroupIds']) { $actualSg = $data.SecurityGroupIds }
    $actualProfile = $null
    if ($data.PSObject.Properties['IamInstanceProfile'] -and $data.IamInstanceProfile) { $actualProfile = $data.IamInstanceProfile.Name }
    $actualUserData = if ($data.PSObject.Properties['UserData']) { $data.UserData } else { "" }

    $drift = ($actualAmi -ne $currentAmi) -or ($actualType -ne $currentType) -or ($actualSg -ne $currentSg) -or ($actualProfile -ne $currentProfile) -or ($actualUserData -ne $currentUserData)
    if (-not $drift) { return @{ LtId = $ltId; Updated = $false } }

    $raw = Invoke-Aws @("ec2", "create-launch-template-version", "--launch-template-id", $ltId, "--version-description", "SSOT v1 drift", "--launch-template-data", $baseData, "--region", $script:Region, "--output", "json") -ErrorMessage "create-launch-template-version failed"
    $newVer = ($raw | Out-String).Trim() | ConvertFrom-Json
    if (-not $newVer -or -not $newVer.LaunchTemplateVersion) { throw "create-launch-template-version returned no version" }
    $newVersion = $newVer.LaunchTemplateVersion.VersionNumber
    Invoke-Aws @("ec2", "modify-launch-template", "--launch-template-id", $ltId, "--default-version", $newVersion.ToString(), "--region", $script:Region) -ErrorMessage "modify-launch-template set default failed" | Out-Null
    Write-Ok "LaunchTemplate $ltName new default version $newVersion (drift)"
    $script:ChangesMade = $true
    return @{ LtId = $ltId; Updated = $true }
}

function Ensure-APIScaling {
    if ($script:PlanMode) { return }
    if (-not $script:ApiASGName) { return }
    $targetCpu = if ($script:ApiScalingTargetCpuPercent -gt 0) { $script:ApiScalingTargetCpuPercent } else { 55 }
    if ($targetCpu -le 0) {
        Write-Warn "API target tracking skipped: api.scalingPolicyTargetCpuPercent <= 0"
        return
    }

    $policyName = "$($script:ApiASGName)-cpu-target-tracking"
    $config = @{
        PredefinedMetricSpecification = @{
            PredefinedMetricType = "ASGAverageCPUUtilization"
        }
        TargetValue    = [double]$targetCpu
        DisableScaleIn = $false
    } | ConvertTo-Json -Depth 5 -Compress
    $configRef = Convert-JsonArgToFileRef $config
    $put = Invoke-AwsJson @("autoscaling", "put-scaling-policy",
        "--auto-scaling-group-name", $script:ApiASGName,
        "--policy-name", $policyName,
        "--policy-type", "TargetTrackingScaling",
        "--target-tracking-configuration", $configRef,
        "--region", $script:Region,
        "--output", "json")
    if (-not $put -or -not $put.PolicyARN) {
        throw "API target tracking policy ensure failed: $policyName"
    }
    Write-Ok "API target tracking ensured (ASGAverageCPUUtilization target=${targetCpu}%, min=$($script:ApiASGMinSize), max=$($script:ApiASGMaxSize))"
}

# Ensure API ASG: create if missing; capacity drift → update; LT updated → instance-refresh.
function Ensure-API-ASG {
    Write-Step "Ensure API ASG $($script:ApiASGName)"
    if ($script:PlanMode) { Write-Ok "Ensure-API-ASG skipped (Plan)"; return }

    $ltResult = Ensure-API-LaunchTemplate
    # natEnabled=false: use public subnets for internet (no NAT); else private first
    $subnets = if (-not $script:NatEnabled) { @($script:PublicSubnets | Where-Object { $_ }) } else { @($script:PrivateSubnets | Where-Object { $_ }) }
    if (-not $subnets -or $subnets.Count -eq 0) { $subnets = @(($script:PrivateSubnets + $script:PublicSubnets) | Where-Object { $_ }) }
    $vpcZone = ($subnets -join ",")
    if (-not $vpcZone) { throw "PublicSubnets or PrivateSubnets empty" }

    $asgList = Invoke-AwsJson @("autoscaling", "describe-auto-scaling-groups", "--region", $script:Region, "--output", "json")
    $asgArr = if ($asgList -and $asgList.PSObject.Properties['AutoScalingGroups']) { @($asgList.AutoScalingGroups) } else { @() }
    $asg = $asgArr | Where-Object { $_.AutoScalingGroupName -eq $script:ApiASGName } | Select-Object -First 1

    if (-not $asg) {
        $ltSpec = "LaunchTemplateId=$($ltResult.LtId),Version=`$Latest"
        $createArgs = @("autoscaling", "create-auto-scaling-group", "--auto-scaling-group-name", $script:ApiASGName, "--launch-template", $ltSpec, "--min-size", $script:ApiASGMinSize.ToString(), "--max-size", $script:ApiASGMaxSize.ToString(), "--desired-capacity", $script:ApiASGDesiredCapacity.ToString(), "--vpc-zone-identifier", $vpcZone, "--health-check-type", "ELB", "--health-check-grace-period", $script:ApiHealthCheckGracePeriodSeconds.ToString(), "--region", $script:Region)
        if ($script:ApiTargetGroupArn) { $createArgs += "--target-group-arns"; $createArgs += $script:ApiTargetGroupArn }
        Invoke-Aws $createArgs -ErrorMessage "create-auto-scaling-group API ASG failed" | Out-Null
        Write-Ok "ASG $($script:ApiASGName) created"
        $script:ChangesMade = $true
        return
    }

    $currentDesired = [int]$asg.DesiredCapacity
    $clampedDesired = [Math]::Max($script:ApiASGMinSize, [Math]::Min($script:ApiASGMaxSize, $currentDesired))
    $capacityDrift = ($asg.MinSize -ne $script:ApiASGMinSize) -or ($asg.MaxSize -ne $script:ApiASGMaxSize) -or ($currentDesired -ne $clampedDesired)
    $healthConfigDrift = ($asg.HealthCheckType -ne "ELB") -or ([int]$asg.HealthCheckGracePeriod -ne $script:ApiHealthCheckGracePeriodSeconds)
    $currentZones = ($asg.VpcZoneIdentifier -split "," | ForEach-Object { $_.Trim() }) -join ","
    $wantedZones = $vpcZone
    $subnetDrift = ($currentZones -ne $wantedZones)
    if ($subnetDrift) {
        Invoke-Aws @("autoscaling", "update-auto-scaling-group", "--auto-scaling-group-name", $script:ApiASGName, "--vpc-zone-identifier", $wantedZones, "--region", $script:Region) -ErrorMessage "update-asg vpc-zone-identifier" | Out-Null
        Write-Ok "ASG $($script:ApiASGName) vpc-zone-identifier updated (public subnets for natEnabled=false)"
        $script:ChangesMade = $true
        $minHealthy = if ($script:ApiInstanceRefreshMinHealthyPercentage -gt 0) { $script:ApiInstanceRefreshMinHealthyPercentage } else { 100 }
        $warmup = if ($script:ApiInstanceRefreshInstanceWarmup -gt 0) { $script:ApiInstanceRefreshInstanceWarmup } else { 300 }
        $prefs = Convert-JsonArgToFileRef (@{MinHealthyPercentage=$minHealthy;InstanceWarmup=$warmup} | ConvertTo-Json -Compress)
        Invoke-Aws @("autoscaling", "start-instance-refresh", "--auto-scaling-group-name", $script:ApiASGName, "--preferences", $prefs, "--region", $script:Region) -ErrorMessage "start-instance-refresh (subnet drift)" | Out-Null
        Write-Ok "ASG instance-refresh started (new instances in public subnets)"
    }
    if ($capacityDrift) {
        Invoke-Aws @("autoscaling", "update-auto-scaling-group", "--auto-scaling-group-name", $script:ApiASGName, "--min-size", $script:ApiASGMinSize.ToString(), "--max-size", $script:ApiASGMaxSize.ToString(), "--desired-capacity", $clampedDesired.ToString(), "--region", $script:Region) -ErrorMessage "update-auto-scaling-group API ASG failed" | Out-Null
        Write-Ok "ASG $($script:ApiASGName) capacity updated min=$($script:ApiASGMinSize) max=$($script:ApiASGMaxSize) desired(clamp)=$clampedDesired"
        $script:ChangesMade = $true
    }
    if ($healthConfigDrift) {
        Invoke-Aws @("autoscaling", "update-auto-scaling-group", "--auto-scaling-group-name", $script:ApiASGName, "--health-check-type", "ELB", "--health-check-grace-period", $script:ApiHealthCheckGracePeriodSeconds.ToString(), "--region", $script:Region) -ErrorMessage "update-auto-scaling-group API ASG health check config failed" | Out-Null
        Write-Ok "ASG $($script:ApiASGName) health check config updated (type=ELB, grace=$($script:ApiHealthCheckGracePeriodSeconds)s)"
        $script:ChangesMade = $true
    }
    if ($ltResult.Updated -and -not $subnetDrift) {
        $refreshes = Invoke-AwsJson @("autoscaling", "describe-instance-refreshes", "--auto-scaling-group-name", $script:ApiASGName, "--region", $script:Region, "--output", "json") 2>$null
        $inProgress = $refreshes.InstanceRefreshes | Where-Object { $_.Status -eq "InProgress" -or $_.Status -eq "Pending" } | Select-Object -First 1
        if ($inProgress) {
            Write-Host "  Instance Refresh already in progress (started $($inProgress.StartTime)); waiting for completion (max 600s)..." -ForegroundColor Yellow
            $wait = 0
            while ($wait -lt 600) {
                Start-Sleep -Seconds 30
                $wait += 30
                $r2 = Invoke-AwsJson @("autoscaling", "describe-instance-refreshes", "--auto-scaling-group-name", $script:ApiASGName, "--instance-refresh-ids", $inProgress.InstanceRefreshId, "--region", $script:Region, "--output", "json") 2>$null
                $status = $r2.InstanceRefreshes | Select-Object -First 1 | ForEach-Object { $_.Status }
                if ($status -ne "InProgress" -and $status -ne "Pending") { Write-Ok "Instance Refresh $status"; break }
                Write-Host "  Instance Refresh status=$status (${wait}s)" -ForegroundColor Gray
            }
            $script:ChangesMade = $true
        } else {
            $minHealthy = if ($script:ApiInstanceRefreshMinHealthyPercentage -gt 0) { $script:ApiInstanceRefreshMinHealthyPercentage } else { 100 }
            $warmup = if ($script:ApiInstanceRefreshInstanceWarmup -gt 0) { $script:ApiInstanceRefreshInstanceWarmup } else { 300 }
            $prefs = Convert-JsonArgToFileRef (@{MinHealthyPercentage=$minHealthy;InstanceWarmup=$warmup} | ConvertTo-Json -Compress)
            Invoke-Aws @("autoscaling", "start-instance-refresh", "--auto-scaling-group-name", $script:ApiASGName, "--preferences", $prefs, "--region", $script:Region) -ErrorMessage "start-instance-refresh API ASG failed" | Out-Null
            Write-Ok "ASG $($script:ApiASGName) instance-refresh started (MinHealthyPercentage=$minHealthy, InstanceWarmup=${warmup}s)"
            $script:ChangesMade = $true
        }
    }
    if (-not $capacityDrift -and -not $healthConfigDrift -and -not $ltResult.Updated) {
        Write-Ok "ASG $($script:ApiASGName) idempotent"
    }
    if ($script:ApiTargetGroupArn) {
        $attached = Invoke-AwsJson @("autoscaling", "describe-load-balancer-target-groups", "--auto-scaling-group-name", $script:ApiASGName, "--region", $script:Region, "--output", "json")
        $hasTg = $attached.LoadBalancerTargetGroups | Where-Object { $_.TargetGroupARN -eq $script:ApiTargetGroupArn } | Select-Object -First 1
        if (-not $hasTg) {
            Invoke-Aws @("autoscaling", "attach-load-balancer-target-groups", "--auto-scaling-group-name", $script:ApiASGName, "--target-group-arns", $script:ApiTargetGroupArn, "--region", $script:Region) -ErrorMessage "attach target group to API ASG" | Out-Null
            Write-Ok "API ASG attached to Target Group"
            $script:ChangesMade = $true
        }
    }
    Ensure-APIScaling
}

# Wait for ASG instance then health on ApiBaseUrl (ALB DNS). No EIP.
function Ensure-API-Instance {
    Write-Step "Ensure API Instance (ALB health)"
    if ($script:PlanMode) { Write-Ok "Ensure-API-Instance skipped (Plan)"; return }

    $maxWait = if ($script:SkipApiSSMWait) { 30 } else { 300 }
    $elapsed = 0
    $instanceId = $null
    while ($elapsed -lt $maxWait) {
        $ids = @(Get-APIASGInstanceIds)
        if ($ids -and $ids.Count -gt 0) { $instanceId = [string]$ids[0]; break }
        Write-Host "  Waiting for API ASG instance..." -ForegroundColor Gray
        Start-Sleep -Seconds 15
        $elapsed += 15
    }
    if (-not $instanceId) {
        if ($script:SkipApiSSMWait) {
            Write-Warn "No API ASG instance after ${maxWait}s (-SkipApiSSMWait). Deploy continues; check ASG/ALB manually."
            return
        }
        throw "No API ASG instance after ${maxWait}s"
    }

    if ($script:SkipApiSSMWait) {
        Write-Warn "Skip API SSM wait (-SkipApiSSMWait). Instance $instanceId may not be in SSM yet."
    } else {
        try {
            Wait-SSMOnline -InstanceId $instanceId -Reg $script:Region -TimeoutSec 600
        } catch {
            Write-Warn "SSM wait failed: $_. Instance may not have SSM agent or IAM policy. Continuing to API health check."
        }
    }
    if ($script:ApiBaseUrl) {
        if ($script:SkipApiSSMWait) {
            Write-Warn "Skip API health wait (-SkipApiSSMWait). Check $($script:ApiBaseUrl)/$($script:ApiHealthPath) manually."
        } else {
            try {
                $healthUrl = Resolve-EvidenceApiHealthUrl `
                    -PublicApiBaseUrl $script:FrontDomainApi `
                    -FallbackApiBaseUrl $script:ApiBaseUrl
                Wait-ApiHealth200 `
                    -ApiBaseUrl $script:ApiBaseUrl `
                    -ApiHealthUrl $healthUrl `
                    -TimeoutSec 300
            } catch {
                throw "API health 200 timeout after production mutation: $($_.Exception.Message)"
            }
        }
    } else {
        Write-Ok "API instance $instanceId ready (ApiBaseUrl not set)"
    }
}

function Confirm-APIHealth {
    Write-Step "API health"
    if ($script:PlanMode) { Write-Ok "API check skipped (Plan)"; return }
    $url = $script:ApiBaseUrl
    if (-not $url) { Write-Warn "ApiBaseUrl not set"; return }
    try {
        $path = $script:ApiHealthPath.TrimStart('/')
        $r = Invoke-WebRequest -Uri "$($url.TrimEnd('/'))/$path" -UseBasicParsing -TimeoutSec 10
        if ($r.StatusCode -eq 200) { Write-Ok "GET $url/$path -> 200" } else { throw "status=$($r.StatusCode)" }
    } catch {
        Write-Fail "API health check failed: $_"
        throw "API health check failed: $_"
    }
}

function Ensure-API {
    Ensure-API-ASG
    Ensure-API-Instance
    if (-not $script:PlanMode -and $script:ApiContainerName) {
        try {
            Invoke-CollectRuntimeImagesReport
        } catch {
            Write-Warn "Runtime images report skipped: $_"
        }
    }
}
