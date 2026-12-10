[CmdletBinding()]
param([string]$Plan, [string]$OriginalList)

function Read-CaseStorage([scriptblock]$ReadPage) {
    # GitHub Actions run 48111009694, attempt 1, started and finished in this UTC window.
    $started = [datetimeoffset]'2026-12-08T16:50:54Z'
    $finished = [datetimeoffset]'2026-12-08T18:22:15Z'
    $rows = [Collections.Generic.List[object]]::new()
    $pages = 0
    foreach ($tenant in 1662, 1663) {
        foreach ($prefix in "tenants/$tenant/", "excel/$tenant/", "tenant-logos/$tenant/",
                 "landing-public/reviews/$tenant/", "landing-public/resources/$tenant/",
                 "matchup-showcase-snapshots/tenant_$tenant/", "exports/$tenant/") {
            $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
            $cursor = ''
            do {
                $page = & $ReadPage $prefix $cursor
                # R2 omits result_info on a terminal page, including an empty prefix.
                $info = $page.result_info
                if ($page.result -isnot [array] -or
                    ($null -ne $info -and ($info.is_truncated -isnot [bool] -or
                        (-not $info.is_truncated -and $info.cursor)))) {
                    throw 'Incomplete R2 object listing.'
                }
                $pages++
                foreach ($item in $page.result) {
                    if ($tenant -ne 1662 -or $item.key -isnot [string] -or
                        -not $item.key.StartsWith($prefix, [StringComparison]::Ordinal)) {
                        throw 'Unexpected object in the reviewed tenant scopes.'
                    }
                    $stamp = $item.last_modified
                    if ($stamp -is [datetime] -and $stamp.Kind -ne [DateTimeKind]::Unspecified) {
                        $modified = [datetimeoffset]$stamp
                    } elseif ($stamp -is [datetimeoffset]) {
                        $modified = $stamp
                    } elseif ($stamp -is [string] -and $stamp -match '(Z|[+-]\d\d:\d\d)$') {
                        $modified = [datetimeoffset]::Parse($stamp, [Globalization.CultureInfo]::InvariantCulture)
                    } else {
                        throw 'Missing dated R2 object version.'
                    }
                    if ($modified -lt $started -or $modified -gt $finished) {
                        throw 'R2 object version outside the original run.'
                    }
                    if ($item.etag -isnot [string] -or $item.etag -notmatch '^(?:[0-9a-fA-F]{32})(?:-\d+)?$' -or
                        ($item.size -isnot [long] -and $item.size -isnot [int]) -or $item.size -lt 0) {
                        throw 'Invalid R2 object identity.'
                    }
                    $rows.Add(@($item.key, ('"' + $item.etag + '"'), $item.size))
                }
                if ($null -ne $info -and $info.is_truncated) {
                    $cursor = $info.cursor
                    if ($cursor -isnot [string] -or [string]::IsNullOrWhiteSpace($cursor) -or -not $seen.Add($cursor)) {
                        throw 'Incomplete R2 continuation.'
                    }
                }
            } while ($null -ne $info -and $info.is_truncated)
        }
    }
    return @{ rows = $rows.ToArray(); pages = $pages }
}

if ($MyInvocation.InvocationName -eq '.') { return }
$ErrorActionPreference = 'Stop'
if (-not $Plan -or -not $OriginalList) { throw 'Supply the original plan and object inventory paths.' }
$planPath = (Resolve-Path -LiteralPath $Plan).Path
$originalPath = (Resolve-Path -LiteralPath $OriginalList).Path
$repo = (Resolve-Path -LiteralPath "$PSScriptRoot/../../..").Path
. "$repo/scripts/cloudflare-domain-common.ps1"
$access = Get-CloudflareAccess
$listing = Read-CaseStorage {
    param($prefix, $cursor)
    $path = "accounts/$($access.Account)/r2/buckets/academy-development-artifacts/objects?per_page=100&prefix=$([uri]::EscapeDataString($prefix))"
    if ($cursor) { $path += "&cursor=$([uri]::EscapeDataString($cursor))" }
    try { Invoke-Cloudflare $path } catch { throw 'Cloudflare development object listing failed.' }
}
Push-Location -LiteralPath $repo
try {
    $OutputEncoding = [Text.UTF8Encoding]::new($false)
    $result = (ConvertTo-Json -InputObject $listing.rows -Depth 4 -Compress) |
        python -B -m infra.operations.development_1662.storage_comparison --plan $planPath --original-list $originalPath --observed-list -
    if ($LASTEXITCODE -ne 0) { throw 'Current R2 objects differ from the reviewed plan.' }
    $comparison = $result | ConvertFrom-Json
    [pscustomobject]@{
        original = $comparison.original
        present = $comparison.present_in_supplied_list
        missing = $comparison.missing_from_supplied_list
        cross_objects = 0
        outside_run_window = 0
        pages = $listing.pages
    } | ConvertTo-Json -Compress
} finally {
    Pop-Location
}
