# Operator-side only. Never give the production web/worker role bucket-admin credentials.
. (Join-Path $PSScriptRoot '../../cloudflare-domain-common.ps1')
. (Join-Path $PSScriptRoot 'runtime-env-lock.ps1')

function Get-TenantReadPlan($Policy, [string[]]$Origins) {
    if ($Policy.rules -isnot [array] -or !$Policy.rules.Count) {
        throw 'Missing bucket CORS policy. Review the bucket before provisioning.'
    }
    $before = ConvertTo-Json -InputObject $Policy -Depth 32 -Compress
    $copy = $before | ConvertFrom-Json
    $expose = @('Accept-Ranges', 'Content-Length', 'Content-Range', 'Content-Type', 'Content-Encoding')
    $missing = @()
    foreach ($origin in $Origins) {
        $covered = @()
        foreach ($rule in $copy.rules) {
            if ($rule.allowed.origins -isnot [array] -or $rule.allowed.methods -isnot [array] -or
                @($rule.allowed.origins -match '\*').Count) {
                throw 'Unexpected or wildcard CORS rule. No automatic change.'
            }
            if ($origin -cnotin $rule.allowed.origins) { continue }
            foreach ($method in 'GET', 'HEAD') {
                if ($method -cnotin $rule.allowed.methods -or $method -in $covered) { continue }
                # An earlier matching rule may shadow a new rule. Never widen or reorder it.
                if (('Range' -notin $rule.allowed.headers -and '*' -notin $rule.allowed.headers) -or
                    @($expose | Where-Object { $_ -notin $rule.exposeHeaders }).Count) {
                    throw "Existing $method CORS rule for $origin needs review."
                }
                $covered += $method
            }
        }
        if ($covered.Count -lt 2) { $missing += $origin }
    }
    if ($missing.Count) {
        $grant = [pscustomobject]@{
            allowed = [pscustomobject]@{ origins = $missing; methods = @('GET', 'HEAD'); headers = @('Range') }
            exposeHeaders = $expose
        }
        # Share only a rule with this exact read-only shape. Leave broader grants untouched.
        $same = $copy.rules | Where-Object {
            ($_.allowed.methods -join ',') -ceq 'GET,HEAD' -and
            ($_.allowed.headers -join ',') -ceq 'Range' -and
            ($_.exposeHeaders -join ',') -ceq ($expose -join ',') -and
            !$_.maxAgeSeconds -and !$_.id
        } | Select-Object -First 1
        if ($same) {
            $same.allowed.origins += $missing
        } else {
            $copy.rules += $grant
        }
    }
    $after = ConvertTo-Json -InputObject $copy -Depth 32 -Compress
    return @{ Before = $before; After = $after; Policy = $copy; Changed = [bool]$missing.Count }
}

function Assert-TenantReadPreflight($Account, $Bucket, $Origins) {
    # OPTIONS only, no object, presign, customer data or Cloudflare management headers.
    $url = "https://$Account.r2.cloudflarestorage.com/$Bucket/diagnostics/not-created-$([guid]::NewGuid())"
    foreach ($origin in $Origins) {
        foreach ($method in 'GET', 'HEAD') {
            $headers = @{
                Origin = $origin
                'Access-Control-Request-Method' = $method
                'Access-Control-Request-Headers' = 'range'
            }
            $response = Invoke-WebRequest -Uri $url -Method Options -Headers $headers -MaximumRedirection 0 -TimeoutSec 12
            $h = $response.Headers
            if ($response.StatusCode -notin 200,204 -or ($h['Access-Control-Allow-Origin'] -join ',') -cne $origin -or
                $method -cnotin (($h['Access-Control-Allow-Methods'] -join ',') -split ',\s*') -or
                'range' -notin (($h['Access-Control-Allow-Headers'] -join ',') -split ',\s*')) {
                throw "R2 preflight failed for $Bucket $origin $method."
            }
        }
    }
}

function Sync-TenantReadBuckets([string]$Domain, [switch]$CheckOnly, [switch]$Final) {
    $access = Get-CloudflareAccess
    $pages = "accounts/$($access.Account)/pages/projects/academy-frontend"
    if ((Invoke-Cloudflare $pages).result.subdomain -cne 'academy-frontend-26b.pages.dev') {
        throw 'Unexpected Pages project.'
    }
    # Shared hosts can be bound before their DNS is published. During G5 only
    # accept pending bindings inside our verified parent zone, never on handoff.
    $pending = $false
    foreach ($name in $Domain, "www.$Domain") {
        $binding = (Invoke-Cloudflare "$pages/domains/$name").result
        if (!$Final -and $Domain -cmatch '^[a-z0-9-]+\.hakwonplus\.com$' -and
            $binding.name -ceq $name -and $binding.status -ceq 'pending') {
            $pending = $true
            continue
        }
        if ($binding.name -cne $name -or $binding.status -cne 'active') {
            throw "No active Academy Pages binding for $name."
        }
    }
    if ($pending) {
        $zones = @(Get-CloudflareList "zones?name=hakwonplus.com&account.id=$($access.Account)")
        if ($zones.Count -ne 1 -or $zones[0].name -cne 'hakwonplus.com' -or
            $zones[0].account.id -cne $access.Account -or $zones[0].status -cne 'active') {
            throw 'Pending binding without verified parent zone.'
        }
        Write-Warning 'Shared domain pending. Verify activation and HTTPS at G6 before handoff.'
    }
    $origins = @("https://$Domain", "https://www.$Domain")
    $plans = foreach ($bucket in 'academy-admin', 'academy-storage', 'academy-ai') {
        $path = "accounts/$($access.Account)/r2/buckets/$bucket/cors"
        $plan = Get-TenantReadPlan (Invoke-Cloudflare $path).result $origins
        if ($CheckOnly -and $plan.Changed) { throw "Missing read CORS on $bucket for $Domain." }
        @{ Bucket = $bucket; Path = $path; Plan = $plan }
    }
    foreach ($item in $plans) {
        $path = $item.Path
        $plan = $item.Plan
        if ($plan.Changed) {
            Assert-AcademyRuntimeEnvMutationLock
            $current = (Invoke-Cloudflare $path).result
            if ((ConvertTo-Json -InputObject $current -Depth 32 -Compress) -cne $plan.Before) {
                throw "Concurrent CORS change on $($item.Bucket)."
            }
            $null = Invoke-Cloudflare $path Put $plan.Policy
            $actual = (Invoke-Cloudflare $path).result
            if ((ConvertTo-Json -InputObject $actual -Depth 32 -Compress) -cne $plan.After) {
                throw "CORS readback mismatch on $($item.Bucket)."
            }
        }
    }
    foreach ($item in $plans) {
        Assert-TenantReadPreflight $access.Account $item.Bucket $origins
    }
    Write-Host "TENANT_R2_READ_PASS domain=$Domain buckets=3 origins=2"
}

function Assert-TenantReadRuntime([string]$Domain, [string]$Code, [string]$TenantId) {
    # Inputs are strictly validated before interpolation. Use a second read-only SSM
    # invocation after commit so replay also checks old, possibly inactive tenants.
    $proof = @"
from django.conf import settings
from django.db import connection, transaction
from apps.core.models import TenantDomain
with transaction.atomic():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')
    hosts = ('$Domain', 'www.$Domain')
    for host in hosts:
        origin = 'https://' + host
        if not (host in settings.ALLOWED_HOSTS and origin in settings.CORS_ALLOWED_ORIGINS and origin in settings.CSRF_TRUSTED_ORIGINS):
            raise ValueError('Missing production host or origin')
        if not TenantDomain.objects.filter(tenant_id=$TenantId, tenant__code='$Code', tenant__is_active=True, host=host, is_active=True, is_primary=(host == hosts[0])).exists():
            raise ValueError('Active tenant domain mismatch')
    for name in ('admin', 'storage', 'ai'):
        if getattr(settings, 'R2_' + name.upper() + '_BUCKET') != 'academy-' + name:
            raise ValueError('Production bucket mismatch')
"@
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($proof))
    $commandText = 'shell -c "exec(__import__(''base64'').b64decode(''{0}''))"' -f $encoded
    & (Join-Path $PSScriptRoot '../run-api-management-remote.ps1') -Command $commandText
    if ($LASTEXITCODE -ne 0) { throw 'Failed to verify tenant and runtime before CORS change.' }
}

function Assert-TenantReadSource {
    & (Join-Path $PSScriptRoot '../assert-production-source-freshness.ps1')
}

function Complete-TenantReadAccess([string]$Operation, [string]$OutputText) {
    if ($Operation -ceq 'audit_tenant_onboarding') {
        $hosts = [regex]::Matches($OutputText, '(?m)^\[PASS\] runtime\.allowed_hosts: required=([a-z0-9.-]+),www\.\1\r?$')
        if ($hosts.Count -ne 1 -or $OutputText -cnotmatch '(?m)^TENANT_ONBOARDING_AUDIT_PASS\r?$') {
            throw 'Expected one successful tenant audit with exact hosts.'
        }
        $domain = Get-CloudflareApex $hosts[0].Groups[1].Value
        $final = $OutputText -cmatch '(?m)^\[PASS\] owner\.handoff_complete:'
        Sync-TenantReadBuckets $domain -CheckOnly -Final:$final
        return
    }
    if ($Operation -cne 'provision_tenant') { throw 'Unrecognized onboarding action.' }
    $records = [regex]::Matches($OutputText, '(?m)^(APPLIED|DRY RUN): tenant=([a-z0-9-]+) id=([1-9][0-9]*) primary=([a-z0-9.-]+) owner=')
    if ($records.Count -ne 1) { throw 'Expected one authoritative provisioning result.' }
    $record = $records[0].Groups
    if ($record[1].Value -ceq 'DRY RUN') { return }
    $domain = Get-CloudflareApex $record[4].Value
    # A failure here happens after the DB commit. Retry the idempotent command.
    try {
        Assert-TenantReadSource
        Enter-AcademyRuntimeEnvMutationLock -OwnerPrefix tenant-r2
        try {
            Assert-TenantReadRuntime $domain $record[2].Value $record[3].Value
            Sync-TenantReadBuckets $domain
        } finally {
            Exit-AcademyRuntimeEnvMutationLock
        }
    } catch {
        throw "Tenant DB applied. R2 verification incomplete for $domain. Recheck and rerun provision_tenant. $($_.Exception.Message)"
    }
}
