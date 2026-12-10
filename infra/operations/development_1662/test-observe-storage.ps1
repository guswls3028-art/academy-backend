# Run directly with PowerShell. All listing responses come from the fixture below.
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'observe-storage.ps1')

$expectedPrefixes = foreach ($tenant in 1662, 1663) {
    "tenants/$tenant/"
    "excel/$tenant/"
    "tenant-logos/$tenant/"
    "landing-public/reviews/$tenant/"
    "landing-public/resources/$tenant/"
    "matchup-showcase-snapshots/tenant_$tenant/"
    "exports/$tenant/"
}

function New-FixtureObject($Key, $Timestamp) {
    [pscustomobject]@{
        key = $Key
        etag = 'abcdabcdabcdabcdabcdabcdabcdabcd'
        size = 12
        last_modified = $Timestamp
    }
}

function New-FixturePage([array]$Entries, [bool]$Truncated = $false, [string]$NextCursor = '') {
    [pscustomobject]@{
        success = $true
        result = $Entries
        result_info = [pscustomobject]@{ is_truncated = $Truncated; cursor = $NextCursor }
    }
}

function Invoke-Fixture($Scenario) {
    $requests = [System.Collections.Generic.List[string]]::new()
    $injected = @{ value = $false }
    $reader = {
        param([string]$Prefix, [string]$Cursor)
        $request = "$Prefix|$Cursor"
        if ($expectedPrefixes -cnotcontains $Prefix -or $requests.Contains($request)) {
            throw "Unexpected fixture request $request"
        }
        $requests.Add($request)
        if ($Scenario -eq 'cross' -and $Prefix -ceq 'exports/1663/') {
            $injected.value = $true
            return New-FixturePage @((New-FixtureObject "${Prefix}cross" '2026-12-08T17:00:00Z'))
        }
        if ($Prefix -cne 'tenants/1662/') {
            return New-FixturePage @()
        }
        switch ($Cursor) {
            '' {
                if ($Scenario -eq 'empty') { return New-FixturePage @() $true 'second' }
                $key = "${Prefix}first"
                $timestamp = '2026-12-08T16:50:54Z'
                if ($Scenario -eq 'late') {
                    # All three historical identity fields stay the same.
                    $timestamp = '2026-12-08T18:22:16Z'
                    $injected.value = $true
                }
                if ($Scenario -eq 'outside') {
                    $key = 'tenants/16620/first'
                    $injected.value = $true
                }
                return New-FixturePage @((New-FixtureObject $key $timestamp)) $true 'second'
            }
            'second' {
                if ($Scenario -eq 'missing-cursor') {
                    $injected.value = $true
                    return New-FixturePage @() $true
                }
                return New-FixturePage @() $true 'third'
            }
            'third' {
                if ($Scenario -eq 'empty') { return New-FixturePage @() }
                return New-FixturePage @((New-FixtureObject "${Prefix}last" '2026-12-08T18:22:15Z'))
            }
            default { throw "Unexpected fixture cursor $Cursor" }
        }
    }

    if ($Scenario -notin 'complete', 'empty') {
        try {
            $null = Read-CaseStorage $reader
        } catch {
            if (!$injected.value -or $_.Exception.Message -like 'Unexpected fixture*') { throw }
            return
        }
        throw "Read-CaseStorage accepted the invalid $Scenario fixture"
    }

    $result = Read-CaseStorage $reader
    if ($result.pages -ne 16 -or $requests.Count -ne 16) {
        throw 'Expected all 14 prefixes and two continuation requests'
    }
    if ($Scenario -eq 'empty') {
        if ($null -eq $result.rows -or $result.rows.Count -ne 0) { throw 'Expected an empty inventory' }
        return
    }
    if ($result.rows.Count -ne 2) { throw 'Expected two inventory rows' }
    $rows = @($result.rows | Sort-Object { $_[0] })
    foreach ($index in 0, 1) {
        $name = @('first', 'last')[$index]
        $row = $rows[$index]
        if ($row.Count -ne 3 -or $row[0] -cne "tenants/1662/$name" -or
            $row[1] -cne '"abcdabcdabcdabcdabcdabcdabcdabcd"' -or $row[2] -ne 12) {
            throw "Incorrect inventory row for $name"
        }
    }
}

foreach ($scenario in 'complete', 'empty', 'late', 'missing-cursor', 'outside', 'cross') {
    Invoke-Fixture $scenario
}
Write-Output 'All six offline storage observations passed.'
