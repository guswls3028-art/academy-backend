param(
    [Parameter(Mandatory)][string]$ApiBundle,
    [Parameter(Mandatory)][string]$MediaBundle,
    [Parameter(Mandatory)][string]$ApiSha256,
    [Parameter(Mandatory)][string]$MediaSha256,
    [switch]$AttachRoutes
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '../../cloudflare-domain-common.ps1')
$access = Get-CloudflareAccess
$zoneName = 'xn--oj4bo6fugp3an0c.com'
$reviewHost = "dev.$zoneName"
$Domain = $zoneName
$zone = Get-ExactCloudflareZone
if (!$zone -or (Get-AsciiHost $zone.name) -cne $zoneName -or $zone.status -ne 'active') { throw 'Active review zone required.' }
$account = $access.Account
if ($zone.account.id -ne $account) { throw 'Unexpected review zone account.' }
$lockScript = Join-Path $PSScriptRoot '../deployment_lock.py'
$owner = 'jsw-review-edge-' + [Guid]::NewGuid().ToString('n').Substring(0,10)
function Invoke-GateLock([string]$Action) {
    & python -B $lockScript $Action --owner $owner --ttl-seconds 600
    if ($LASTEXITCODE) { throw "Review lock $Action failed." }
}
function Get-ReviewParameter([string]$Suffix) {
    $value = & aws ssm get-parameter --region ap-northeast-2 --name "/academy/jsw-review/$Suffix" --with-decryption --output json
    if ($LASTEXITCODE) { throw 'Review parameter read failed.' }
    $record = ($value | ConvertFrom-Json).Parameter
    if ($record.Type -ne 'SecureString') { throw 'Unexpected parameter type.' }
    $record.Value
}
function Publish-ReviewModule([string]$Name,[string]$Path,[string]$Digest,$Bindings,[string]$Date) {
    if ((Get-FileHash -LiteralPath $Path).Hash -ne $Digest) { throw "Unexpected bundle for $Name." }
    $client = [System.Net.Http.HttpClient]::new()
    $form = [System.Net.Http.MultipartFormDataContent]::new()
    try {
        foreach ($item in $access.Headers.GetEnumerator()) { $client.DefaultRequestHeaders.Add($item.Key,$item.Value) }
        $meta = @{main_module='worker.mjs';compatibility_date=$Date;bindings=$Bindings;tags=@('academy-jsw-review')}
        $json = [System.Net.Http.StringContent]::new(($meta | ConvertTo-Json -Depth 8 -Compress),[Text.Encoding]::UTF8,'application/json')
        $form.Add($json,'metadata')
        $file = [System.Net.Http.ByteArrayContent]::new([IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $Path).Path))
        $file.Headers.ContentType = [System.Net.Http.Headers.MediaTypeHeaderValue]::new('application/javascript+module')
        $form.Add($file,'worker.mjs','worker.mjs')
        $response = $client.PutAsync("https://api.cloudflare.com/client/v4/accounts/$account/workers/scripts/$Name",$form).GetAwaiter().GetResult()
        $body = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
        if (!$response.IsSuccessStatusCode -or !$body.success) {
            throw "Worker upload rejected for $Name ($([int]$response.StatusCode), error $($body.errors[0].code))."
        }
        $null = Invoke-Cloudflare "accounts/$account/workers/scripts/$Name/subdomain" 'Post' @{enabled=$false;previews_enabled=$false}
        $sub = (Invoke-Cloudflare "accounts/$account/workers/scripts/$Name/subdomain").result
        if ($sub.enabled -or $sub.previews_enabled) { throw 'Unexpected public Worker preview.' }
        Write-Output "Published $Name; public previews disabled."
    } finally { $form.Dispose(); $client.Dispose() }
}
$scripts = @(Get-CloudflareList "accounts/$account/workers/scripts")
$apiWorker = 'academy-jsw-review-api'
$mediaWorker = 'academy-jsw-review-media'
foreach ($existing in @($scripts | Where-Object {$_.id -in @($apiWorker,$mediaWorker)})) {
    if ('academy-jsw-review' -notin $existing.tags) { throw "Unowned existing Worker $($existing.id)." }
}
$routes = @{'/api/*'=$apiWorker;'/review-media/*'=$apiWorker;'/media/*'=$mediaWorker}
Invoke-GateLock 'acquire'
try {
    $originToken = Get-ReviewParameter 'origin'
    $r2Host = ([uri]((Get-ReviewParameter 'r2' | ConvertFrom-Json).R2_ENDPOINT)).Host
    $signing = (Get-ReviewParameter 'app' | ConvertFrom-Json).CDN_HLS_SIGNING_SECRET
    if ($originToken -cnotmatch '^[a-f0-9]{64}$' -or $r2Host -cnotmatch '^[a-f0-9]{32}\.r2\.cloudflarestorage\.com$' -or $signing.Length -lt 32) { throw 'Invalid review bindings.' }
    Invoke-GateLock 'assert-owned'
    Publish-ReviewModule $apiWorker $ApiBundle $ApiSha256 @(@{type='secret_text';name='JSW_ORIGIN_TOKEN';text=$originToken},@{type='plain_text';name='JSW_R2_HOST';text=$r2Host}) '2026-05-27'
    Publish-ReviewModule $mediaWorker $MediaBundle $MediaSha256 @(@{type='secret_text';name='CDN_HLS_SIGNING_SECRET';text=$signing},@{type='r2_bucket';name='R2_VIDEO';bucket_name='academy-development-jsw-review'}) '2024-09-23'
    if ($AttachRoutes) {
        foreach ($entry in $routes.GetEnumerator()) {
            $pattern = $reviewHost + $entry.Key
            $current = @((Invoke-Cloudflare "zones/$($zone.id)/workers/routes").result | Where-Object {$_.pattern -ceq $pattern})
            if ($current.Count -gt 1 -or ($current.Count -eq 1 -and $current[0].script -cne $entry.Value)) { throw "Owned route mismatch for $pattern." }
            if (!$current.Count) {
                Invoke-GateLock 'assert-owned'
                $null = Invoke-Cloudflare "zones/$($zone.id)/workers/routes" 'Post' @{pattern=$pattern;script=$entry.Value}
            }
            $after = @((Invoke-Cloudflare "zones/$($zone.id)/workers/routes").result | Where-Object {$_.pattern -ceq $pattern -and $_.script -ceq $entry.Value})
            if ($after.Count -ne 1) { throw "Review route readback failed for $pattern." }
        }
        Write-Output 'Verified three exact dev-only Worker routes.'
    }
} finally { Invoke-GateLock 'release' }
