param(
    [Parameter(Mandatory)][ValidateSet('Upload','Connect')][string]$Action,
    [Parameter(Mandatory)][string]$Dist,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{40}$')][string]$SourceSha,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{64}$')][string]$DistSha256,
    [Parameter(Mandatory)][string]$WranglerDirectory,
    [Parameter(Mandatory)][string]$ReceiptDirectory
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '../../cloudflare-domain-common.ps1')
$access = Get-CloudflareAccess
$Domain = 'xn--oj4bo6fugp3an0c.com'
$zone = Get-ExactCloudflareZone
if (!$zone -or $zone.status -ne 'active' -or (Get-AsciiHost $zone.name) -cne $Domain -or $zone.account.id -ne $access.Account) {
    throw 'Exact active review zone required.'
}
$reviewHost = "dev.$Domain"
$project = 'academy-jsw-review'
$preview = "$project.pages.dev"
$branch = 'jsw-review'
$apiPath = "accounts/$($access.Account)/pages/projects"
$ownerReceipt = Join-Path $ReceiptDirectory 'pages-project.json'
$distPath=(Resolve-Path -LiteralPath $Dist).Path
$receiptPath=Join-Path $ReceiptDirectory "pages-$SourceSha.json"
if ((Get-Content -Raw -LiteralPath (Join-Path $distPath 'version.json') | ConvertFrom-Json).version -cne $SourceSha) { throw 'Wrong UI revision.' }
$hash = & node -e "const fs=require('fs'),p=require('path'),h=require('crypto'),r=process.argv[1],out=h.createHash('sha256');for(const n of fs.readdirSync(r,{recursive:true}).filter(n=>fs.statSync(p.join(r,n)).isFile()).sort())out.update(n.replaceAll(p.sep,'/')+'\0'+h.createHash('sha256').update(fs.readFileSync(p.join(r,n))).digest('hex')+'\n'); console.log(out.digest('hex'))" $distPath
if ($LASTEXITCODE -or $hash -cne $DistSha256) { throw 'Static asset fingerprint mismatch.' }
$wrangler=Join-Path $WranglerDirectory 'bin/wrangler.js'
if ((Get-Content (Join-Path $WranglerDirectory 'package.json') -Raw | ConvertFrom-Json).version -cne '4.93.1') { throw 'Wrong Wrangler version.' }
$lockScript=Join-Path $PSScriptRoot '../deployment_lock.py'
$owner='jsw-review-pages-'+[Guid]::NewGuid().ToString('n').Substring(0,10)
function Gate([string]$op) {
    & python -B $lockScript $op --owner $owner --ttl-seconds 900
    if ($LASTEXITCODE) { throw 'Deployment lock failed.' }
}
Gate 'acquire'
try {
    $current=@()
    for ($pageNumber=1; ;$pageNumber++) {
        $list=Invoke-Cloudflare ("${apiPath}?per_page=10&page=$pageNumber")
        $current+=@($list.result | Where-Object {$_.name -ceq $project})
        if ($list.result.Count -lt 10 -or $pageNumber -ge $list.result_info.total_pages) {break}
    }
    if (!$current.Count) {
        if ($Action -ne 'Upload') { throw 'Upload and verify first.' }
        Gate 'assert-owned'
        $created=(Invoke-Cloudflare $apiPath Post @{name=$project;production_branch=$branch}).result
        if ($created.name -cne $project -or $created.subdomain -cne $preview) { throw 'Unexpected Pages project.' }
        @{id=$created.id;name=$project;subdomain=$preview} | ConvertTo-Json | Set-Content -Encoding utf8 -LiteralPath $ownerReceipt
    }
    $current=(Invoke-Cloudflare "$apiPath/$project").result
    if (!(Test-Path -LiteralPath $ownerReceipt)) { throw 'No project ownership receipt.' }
    $saved=Get-Content -Raw $ownerReceipt | ConvertFrom-Json
    if ($current.id -cne $saved.id -or $current.name -cne $project -or $current.subdomain -cne $preview -or
        $current.production_branch -cne $branch -or $current.source) { throw 'Unexpected existing project configuration.' }
    if (@($current.domains | Where-Object { (Get-AsciiHost $_) -notin @($reviewHost,$preview) }).Count) { throw 'Project has another domain.' }
    if ($Action -eq 'Upload') {
        Gate 'assert-owned'
        $psi=[Diagnostics.ProcessStartInfo]::new()
        $psi.FileName=(Get-Command node).Source
        $psi.UseShellExecute=$false
        $psi.WorkingDirectory=$ReceiptDirectory
        foreach ($arg in @($wrangler,'pages','deploy',$distPath,'--project-name',$project,'--branch',$branch,
                           '--commit-hash',$SourceSha,'--commit-message',"Verified review UI $SourceSha",'--commit-dirty=false','--no-bundle')) {
            $psi.ArgumentList.Add($arg)
        }
        $psi.Environment['CLOUDFLARE_API_KEY']=$access.Headers['X-Auth-Key']
        $psi.Environment['CLOUDFLARE_EMAIL']=$access.Headers['X-Auth-Email']
        $psi.Environment['CLOUDFLARE_ACCOUNT_ID']=$access.Account
        $psi.Environment['WRANGLER_SEND_METRICS']='false'
        $process=[Diagnostics.Process]::Start($psi)
        $process.WaitForExit()
        if ($process.ExitCode) { throw 'Verified Pages upload failed.' }
        $deployed=(Invoke-Cloudflare "$apiPath/$project").result.canonical_deployment
        if ($deployed.deployment_trigger.metadata.commit_hash -cne $SourceSha -or $deployed.latest_stage.status -ne 'success') { throw 'Pages revision readback failed.' }
        @{deployment=$deployed.id;source=$SourceSha;fingerprint=$DistSha256} | ConvertTo-Json | Set-Content -LiteralPath $receiptPath -Encoding utf8
        Write-Output "Verified dedicated Pages revision $SourceSha."
        return
    }
    $receipt=Get-Content -LiteralPath $receiptPath -Raw | ConvertFrom-Json
    if ($current.canonical_deployment.id -cne $receipt.deployment -or $receipt.fingerprint -cne $DistSha256) { throw 'Pages deployment changed.' }
    $routeSet=(Invoke-Cloudflare "zones/$($zone.id)/workers/routes").result
    $needed=@{'/api/*'='academy-jsw-review-api';'/review-media/*'='academy-jsw-review-api';'/media/*'='academy-jsw-review-media'}
    foreach ($suffix in $needed.Keys) {
        if (@($routeSet | Where-Object {$_.pattern -ceq ($reviewHost+$suffix) -and $_.script -ceq $needed[$suffix]}).Count -ne 1) { throw 'Review Worker routes not ready.' }
    }
    $dns=@((Invoke-Cloudflare "zones/$($zone.id)/dns_records?name=$reviewHost").result)
    if ($dns.Count -gt 1 -or ($dns.Count -and ($dns[0].type -ne 'CNAME' -or $dns[0].content -cne $preview -or !$dns[0].proxied))) { throw 'Different DNS target already exists.' }
    $domains=@((Invoke-Cloudflare "$apiPath/$project/domains").result | Where-Object {(Get-AsciiHost $_.name) -ceq $reviewHost})
    Gate 'assert-owned'
    if (!$domains.Count) { $null=Invoke-Cloudflare "$apiPath/$project/domains" Post @{name=$reviewHost} }
    $dns=@((Invoke-Cloudflare "zones/$($zone.id)/dns_records?name=$reviewHost").result)
    if (!$dns.Count) { $null=Invoke-Cloudflare "zones/$($zone.id)/dns_records" Post @{type='CNAME';name=$reviewHost;content=$preview;proxied=$true;ttl=1} }
    $dns=@((Invoke-Cloudflare "zones/$($zone.id)/dns_records?name=$reviewHost").result)
    if ($dns.Count -ne 1 -or $dns[0].type -ne 'CNAME' -or $dns[0].content -cne $preview -or !$dns[0].proxied) {throw 'Dev CNAME readback failed.'}
    Write-Output 'Verified dedicated dev DNS target; verify TLS and authenticated flows.'
} finally { Gate 'release' }
