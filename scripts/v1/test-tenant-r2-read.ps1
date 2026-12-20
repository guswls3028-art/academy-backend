# Offline operator contract. No credentials, real domains, SSM, or object access.
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'core/tenant-r2-read.ps1')
function Assert-Check($ok, $message) { if (!$ok) { throw $message } }
function Assert-Fails($action, $pattern) {
    try { & $action } catch {
        if ($_.Exception.Message -like $pattern) { return }
        throw
    }
    throw "Expected failure $pattern"
}

$domain = 'school.example.test'
$origins = @("https://$domain", "https://www.$domain")
$existing = '{"rules":[{"allowed":{"origins":["https://other.test"],"methods":["GET","PUT","HEAD"],"headers":["*"]},"exposeHeaders":["ETag"],"maxAgeSeconds":3600}]}'
$fixture = @{ 'academy-admin' = $existing; 'academy-storage' = $existing; 'academy-ai' = $existing }
$state = @{ assertions = 0; writes = 0; probes = 0; status = 'active'; fail = ''; reads = 0 }
function Get-CloudflareAccess { return @{ Account = 'a' * 32; Headers = @{ fixture = 'offline' } } }
function Assert-TenantReadSource { $state.fresh = $true }
function Enter-AcademyRuntimeEnvMutationLock($OwnerPrefix) {
    Assert-Check ($state.fresh -and $OwnerPrefix -ceq 'tenant-r2') 'Missing freshness check'
    $state.locked = $true
}
function Exit-AcademyRuntimeEnvMutationLock { $state.locked = $false }
function Assert-TenantReadRuntime($Domain, $Code, $TenantId) {
    Assert-Check ($state.locked -and $Domain -ceq 'school.example.test' -and $Code -ceq 'school' -and $TenantId -ceq '2') 'Unexpected runtime identity'
    if ($state.fail -eq 'runtime') { throw 'Inactive tenant' }
    $state.verified = $true
}
function Assert-AcademyRuntimeEnvMutationLock {
    Assert-Check ($state.locked -and $state.verified) 'Write without lock or runtime proof'
    $state.assertions++
}
function Invoke-RestMethod($Uri, $Headers, $Method, $Body, $ContentType) {
    Assert-Check ($Headers.fixture -eq 'offline') 'Expected operator credentials on control plane only.'
    if ($Uri.Contains('/zones?name=hakwonplus.com&')) {
        return @{ success = $true; result = @(@{ name = 'hakwonplus.com'; status = $state.zone; account = @{ id = 'a' * 32 } }) }
    }
    if ($Uri.EndsWith('/pages/projects/academy-frontend')) {
        return @{ success = $true; result = @{ subdomain = 'academy-frontend-26b.pages.dev' } }
    }
    if ($Uri -match '/domains/([^/]+)$') {
        return @{ success = $true; result = @{ name = $Matches[1]; status = $state.status } }
    }
    Assert-Check ($Uri -match '/r2/buckets/(academy-(admin|storage|ai))/cors$') 'Unexpected endpoint'
    $bucket = $Matches[1]
    if ($Method -eq 'Put') {
        Assert-Check ($state.assertions -gt $state.writes) 'Lock not asserted'
        $state.writes++
        if ($bucket -ne $state.fail) { $fixture[$bucket] = $Body }
        return @{ success = $true }
    }
    $state.reads++
    if ($state.fail -eq 'race' -and $state.reads -eq 4) {
        return @{ success = $true; result = @{ rules = @() } }
    }
    if ($state.fail -eq 'fetch' -and $bucket -eq 'academy-ai') { return @{ success = $false } }
    return @{ success = $true; result = ($fixture[$bucket] | ConvertFrom-Json) }
}
function Invoke-WebRequest($Uri, $Method, $Headers, $TimeoutSec, $MaximumRedirection) {
    Assert-Check ($Method -eq 'Options' -and $MaximumRedirection -eq 0 -and $Headers.Count -eq 3) 'Unexpected object request'
    Assert-Check ($Headers.Origin -cin $origins -and $Headers['Access-Control-Request-Headers'] -eq 'range') 'Invalid origin/headers'
    $state.probes++
    $echo = if ($state.fail -eq 'preflight') { '*' } else { $Headers.Origin }
    return @{ StatusCode = 204; Headers = @{
        'Access-Control-Allow-Origin' = $echo
        'Access-Control-Allow-Methods' = 'GET, HEAD'
        'Access-Control-Allow-Headers' = 'range'
    } }
}
$audit = "[PASS] runtime.allowed_hosts: required=$domain,www.$domain" + [Environment]::NewLine + 'TENANT_ONBOARDING_AUDIT_PASS'
Complete-TenantReadAccess provision_tenant "DRY RUN: tenant=school id=2 primary=$domain owner=not requested"
Assert-Fails { Complete-TenantReadAccess provision_tenant 'truncated' } '*authoritative*'
Assert-Fails { Complete-TenantReadAccess audit_tenant_onboarding ($audit.Replace('www.', 'foreign.')) } '*exact hosts*'
Assert-Check ($state.reads -eq 0) 'Dry-run/invalid results must not access provider'
Assert-Fails { Complete-TenantReadAccess audit_tenant_onboarding $audit } '*Missing read CORS*'
$state.fail = 'runtime'
$applied = "APPLIED: tenant=school id=2 primary=$domain owner=not requested"
Assert-Fails { Complete-TenantReadAccess provision_tenant $applied } '*Inactive tenant*'
Assert-Check (!$state.locked) 'Lock retained on runtime failure'
$state.fail = ''
$state.status = 'pending'
Assert-Fails { Complete-TenantReadAccess provision_tenant $applied } '*active Academy Pages*'
$shared = $audit.Replace($domain, 'school.hakwonplus.com')
Assert-Fails { Complete-TenantReadAccess audit_tenant_onboarding $shared } '*parent zone*'
$state.zone = 'active'
Assert-Fails { Complete-TenantReadAccess audit_tenant_onboarding $shared } '*Missing read CORS*'
Assert-Fails { Complete-TenantReadAccess audit_tenant_onboarding ($shared + [Environment]::NewLine + '[PASS] owner.handoff_complete: yes') } '*active Academy Pages*'
$state.status = 'active'
$state.fail = 'fetch'
Assert-Fails { Complete-TenantReadAccess provision_tenant $applied } '*rejected*'
$state.fail = 'race'
$state.reads = 0
Assert-Fails { Complete-TenantReadAccess provision_tenant $applied } '*concurrent*'
Assert-Check ($state.writes -eq 0) 'Preconditions must fail before any writes'
$state.fail = 'academy-storage'
Assert-Fails { Complete-TenantReadAccess provision_tenant $applied } '*readback mismatch*'
Assert-Check (!$state.locked) 'Lock retained after failed readback'
Assert-Check ($state.writes -eq 2) 'Stop at first failed readback'
$state.fail = ''
Complete-TenantReadAccess provision_tenant $applied
Assert-Check ($state.writes -eq 4 -and $state.probes -eq 12) 'Resume only the two incomplete buckets'
foreach ($value in $fixture.Values) {
    $rules = ($value | ConvertFrom-Json).rules
    Assert-Check ($rules.Count -eq 2) 'Expected one extra rule'
    Assert-Check ((ConvertTo-Json $rules[0] -Depth 10 -Compress) -ceq (ConvertTo-Json ($existing | ConvertFrom-Json).rules[0] -Depth 10 -Compress)) 'Prior policy changed'
    $allowed = $rules[1].allowed
    Assert-Check (($allowed.origins -join ',') -ceq ($origins -join ',')) 'Origin mismatch'
    Assert-Check (($allowed.methods -join ',') -ceq 'GET,HEAD' -and ($allowed.headers -join ',') -ceq 'Range') 'Unexpected privilege'
}
Complete-TenantReadAccess provision_tenant $applied
Complete-TenantReadAccess audit_tenant_onboarding $audit
$state.fail = 'preflight'
Assert-Fails { Complete-TenantReadAccess audit_tenant_onboarding $audit } '*preflight failed*'
Assert-Check (!$state.locked -and $state.writes -eq 4) 'Replay and audit must not write'
$policy = $fixture['academy-admin'] | ConvertFrom-Json
$policy.rules[1].allowed.origins = @($origins[0])
$patch = Get-TenantReadPlan $policy $origins
Assert-Check ($patch.Changed -and $patch.Policy.rules.Count -eq 2 -and $patch.Policy.rules[1].allowed.origins.Count -eq 2) 'Missing www not repaired'
$split = $fixture['academy-admin'] | ConvertFrom-Json
$split.rules[1].allowed.methods = @('HEAD')
$extra = ($fixture['academy-admin'] | ConvertFrom-Json).rules[1]
$extra.allowed.methods = @('GET')
$split.rules += $extra
Assert-Check (!(Get-TenantReadPlan $split $origins).Changed) 'Split coverage should be idempotent'
$policy.rules[0].allowed.origins += $origins[1]
Assert-Fails { Get-TenantReadPlan $policy $origins } '*needs review*'
$policy.rules[0].allowed.origins = @('*')
Assert-Fails { Get-TenantReadPlan $policy $origins } '*wildcard*'
Write-Host 'TENANT_R2_READ_CONTRACT_PASS'
