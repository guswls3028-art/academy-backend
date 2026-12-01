[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$scriptUnderTest = Join-Path $PSScriptRoot "session-worktree.ps1"
$tempBase = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$fixtureRoot = Join-Path $tempBase ("academy-session-contract-" + [guid]::NewGuid().ToString("N"))

function Invoke-Git {
    param([string]$Root, [string[]]$Arguments)
    $output = @(& git -C $Root @Arguments 2>&1)
    if ($LASTEXITCODE -ne 0) {
        throw "git -C $Root $($Arguments -join ' ') failed: $($output -join [Environment]::NewLine)"
    }
    return $output
}

function Assert-True([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}

function Invoke-InterceptedClose {
    param([string]$Session, [hashtable]$State, [scriptblock]$BeforeGit, [string]$ExpectedDetachedHead = "", [hashtable]$RetirementParams = @{})

    $gitExecutable = (Get-Command git -CommandType Application | Select-Object -First 1).Source
    # Intercept only Git call boundaries; execute the unmodified production script
    # and every Git operation against real, disposable fixture repositories.
    function git {
        $arguments = @($args)
        & $BeforeGit $arguments $State $gitExecutable
        & $gitExecutable @arguments
        Set-Variable -Name LASTEXITCODE -Value $LASTEXITCODE -Scope 1
    }
    $extra = @{}
    if ($ExpectedDetachedHead) { $extra.ExpectedDetachedHead = $ExpectedDetachedHead }
    $action = if ($RetirementParams.Count) { "Retire" } else { "Close" }
    foreach ($key in $RetirementParams.Keys) { $extra[$key] = $RetirementParams[$key] }
    & $scriptUnderTest -Action $action -Session $Session -Repository backend -WorkspaceRoot $fixtureRoot @extra
}

try {
    [void](New-Item -ItemType Directory -Path $fixtureRoot)
    [void](New-Item -ItemType Directory -Path (Join-Path $fixtureRoot "remotes"))

    foreach ($name in @("backend", "frontend")) {
        $remote = Join-Path $fixtureRoot "remotes\$name.git"
        $seed = Join-Path $fixtureRoot "seed-$name"
        [void](& git init --bare $remote 2>&1)
        if ($LASTEXITCODE -ne 0) { throw "Failed to initialize bare fixture: $remote" }
        [void](New-Item -ItemType Directory -Path $seed)
        [void](Invoke-Git -Root $seed -Arguments @("init", "-b", "main"))
        [void](Invoke-Git -Root $seed -Arguments @("config", "user.name", "Academy Contract Test"))
        [void](Invoke-Git -Root $seed -Arguments @("config", "user.email", "academy-contract@example.invalid"))
        Set-Content -LiteralPath (Join-Path $seed "README.md") -Value $name -Encoding UTF8
        [void](Invoke-Git -Root $seed -Arguments @("add", "README.md"))
        [void](Invoke-Git -Root $seed -Arguments @("commit", "-m", "fixture initial"))
        [void](Invoke-Git -Root $seed -Arguments @("remote", "add", "origin", $remote))
        [void](Invoke-Git -Root $seed -Arguments @("push", "-u", "origin", "main"))
        [void](& git clone --branch main $remote (Join-Path $fixtureRoot $name) 2>&1)
        if ($LASTEXITCODE -ne 0) { throw "Failed to clone fixture repository: $name" }
        [void](Invoke-Git -Root (Join-Path $fixtureRoot $name) -Arguments @(
            "config", "user.name", "Academy Contract Test"
        ))
        [void](Invoke-Git -Root (Join-Path $fixtureRoot $name) -Arguments @(
            "config", "user.email", "academy-contract@example.invalid"
        ))
    }

    $freeBytes = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($fixtureRoot)).AvailableFreeSpace
    if ($freeBytes -lt 10GB) {
        $lowDiskRefused = $false
        try {
            & $scriptUnderTest `
                -Action Start `
                -Session low-disk-test `
                -Repository both `
                -WorkspaceRoot $fixtureRoot *> $null
        } catch {
            $lowDiskRefused = $_.Exception.Message.Contains("new local sessions require 10 GB")
        }
        Assert-True $lowDiskRefused "Start must refuse a new session below 10 GB."
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixtureRoot "_worktrees\sessions\low-disk-test"))) "Low-disk refusal must not create a worktree."
    }

    & $scriptUnderTest `
        -Action Start `
        -Session dry-run-test `
        -Repository both `
        -WorkspaceRoot $fixtureRoot `
        -AllowLowDisk `
        -WhatIf *> $null
    Assert-True (
        -not (Test-Path -LiteralPath (Join-Path $fixtureRoot "_worktrees\sessions\dry-run-test"))
    ) "Start -WhatIf must not create a session directory."

    $startOutput = @(& $scriptUnderTest `
        -Action Start `
        -Session contract-test `
        -Repository both `
        -WorkspaceRoot $fixtureRoot `
        -AllowLowDisk)
    Assert-True (@($startOutput -match "SESSION_WORKTREE_CREATED").Count -gt 0) "Start did not create paired worktrees."

    $backendWorktree = Join-Path $fixtureRoot "_worktrees\sessions\contract-test\backend"
    $frontendWorktree = Join-Path $fixtureRoot "_worktrees\sessions\contract-test\frontend"
    Assert-True (Test-Path -LiteralPath $backendWorktree) "Backend session worktree is missing."
    Assert-True (Test-Path -LiteralPath $frontendWorktree) "Frontend session worktree is missing."
    $inspectCounts = @{ Git = 0; MergeBase = 0 }
    $gitExecutable = (Get-Command git -CommandType Application | Select-Object -First 1).Source
    $inspectOutput = @(& {
        function git {
            $arguments = @($args)
            $inspectCounts.Git++
            if ("merge-base" -in $arguments) { $inspectCounts.MergeBase++ }
            & $gitExecutable @arguments
            Set-Variable -Name LASTEXITCODE -Value $LASTEXITCODE -Scope 1
        }
        & $scriptUnderTest -Action Inspect -Session contract-test `
            -Repository both -WorkspaceRoot $fixtureRoot -SkipFetch
    })
    Assert-True (
        @($inspectOutput -match "SESSION_WORKTREE_STATUS").Count -eq 2
    ) "Scoped Inspect must report only the requested paired worktrees."
    Assert-True (@($inspectOutput -match 'branch=codex/contract-test-\S+ dirty=0 behind=0 ahead=0 integration=ancestor$').Count -eq 2) "Inspect must report each clean named branch at the fetched main revision."
    Assert-True ($inspectCounts.MergeBase -eq 0) "Merged inspection must reuse the ahead count instead of repeating ancestry queries."
    Assert-True ($inspectCounts.Git -le 8) "Paired inspection at the fetched main revision must not regress its Git subprocess budget."

    Set-Content -LiteralPath (Join-Path $backendWorktree "dirty.txt") -Value "dirty" -Encoding UTF8
    $dirtyRefused = $false
    try {
        & $scriptUnderTest `
            -Action Close `
            -Session contract-test `
            -Repository both `
            -WorkspaceRoot $fixtureRoot *> $null
    } catch {
        $dirtyRefused = $_.Exception.Message.Contains("dirty")
        if (-not $dirtyRefused) { Write-Output "UNEXPECTED_DIRTY_CLOSE_ERROR=$($_.Exception.Message)" }
    }
    Assert-True $dirtyRefused "Close must refuse a dirty worktree."
    Assert-True (Test-Path -LiteralPath $frontendWorktree) "Close preflight must preserve every paired worktree."
    Remove-Item -LiteralPath (Join-Path $backendWorktree "dirty.txt")

    Set-Content -LiteralPath (Join-Path $backendWorktree "feature.txt") -Value "feature" -Encoding UTF8
    [void](Invoke-Git -Root $backendWorktree -Arguments @("add", "feature.txt"))
    [void](Invoke-Git -Root $backendWorktree -Arguments @("commit", "-m", "fixture feature"))
    $unmergedInspect = @(& $scriptUnderTest -Action Inspect -Session contract-test `
        -Repository backend -WorkspaceRoot $fixtureRoot -SkipFetch)
    Assert-True (@($unmergedInspect -match "ahead=1 integration=unmerged").Count -eq 1) "Divergent inspection must retain full integration checks."
    $unmergedRefused = $false
    try {
        & $scriptUnderTest `
            -Action Close `
            -Session contract-test `
            -Repository both `
            -WorkspaceRoot $fixtureRoot *> $null
    } catch {
        $unmergedRefused = $_.Exception.Message.Contains("not merged")
        if (-not $unmergedRefused) { Write-Output "UNEXPECTED_UNMERGED_CLOSE_ERROR=$($_.Exception.Message)" }
    }
    Assert-True $unmergedRefused "Close must preserve a clean unmerged branch."
    Assert-True (Test-Path -LiteralPath $frontendWorktree) "Unmerged close must not partially remove paired worktrees."

    $backendRoot = Join-Path $fixtureRoot "backend"
    $backendBranch = @(Invoke-Git -Root $backendWorktree -Arguments @(
        "symbolic-ref", "--short", "HEAD"
    ))[0]
    [void](Invoke-Git -Root $backendRoot -Arguments @("merge", "--ff-only", $backendBranch))
    [void](Invoke-Git -Root $backendRoot -Arguments @("push", "origin", "main"))

    $frontendExclude = Join-Path $fixtureRoot "frontend\.git\info\exclude"
    Add-Content -LiteralPath $frontendExclude -Value "node_modules/`n.env.local" -Encoding UTF8
    $generatedDir = Join-Path $frontendWorktree "node_modules"
    [void](New-Item -ItemType Directory -Path $generatedDir)
    Set-Content -LiteralPath (Join-Path $generatedDir "package.txt") -Value "rebuildable" -Encoding UTF8
    $privateFile = Join-Path $frontendWorktree ".env.local"
    Set-Content -LiteralPath $privateFile -Value "preserve" -Encoding UTF8
    $ignoredRefused = $false
    try {
        & $scriptUnderTest `
            -Action Close `
            -Session contract-test `
            -Repository both `
            -WorkspaceRoot $fixtureRoot *> $null
    } catch {
        $ignoredRefused = $_.Exception.Message.Contains("ignored local data")
    }
    Assert-True $ignoredRefused "Close must refuse ignored local data."
    Assert-True (Test-Path -LiteralPath $backendWorktree) "Ignored-data preflight must preserve paired worktrees."
    Assert-True (Test-Path -LiteralPath $privateFile) "Close must preserve ignored local data."
    Remove-Item -LiteralPath $privateFile
    $sessionArtifacts = Join-Path $fixtureRoot "_artifacts\sessions\contract-test"
    $scratchRoot = Join-Path $sessionArtifacts "scratch"
    Assert-True (Test-Path -LiteralPath $scratchRoot) "Start must provision disposable session scratch."
    $scratchMarker = Join-Path $scratchRoot ".academy-scratch.json"
    $savedMarker = Get-Content -LiteralPath $scratchMarker -Raw
    Remove-Item -LiteralPath $scratchMarker
    $unmanagedRefused = $false
    try {
        & $scriptUnderTest -Action Close -Session contract-test -Repository both -WorkspaceRoot $fixtureRoot *> $null
    } catch { $unmanagedRefused = $_.Exception.Message.Contains("ownership marker") }
    Assert-True $unmanagedRefused "Unmarked scratch must never be adopted for deletion."
    Assert-True (Test-Path -LiteralPath $backendWorktree) "Unmarked scratch preflight must preserve source worktrees."
    Set-Content -LiteralPath $scratchMarker -Value $savedMarker -Encoding utf8
    Set-Content -LiteralPath (Join-Path $scratchRoot "build-cache.txt") -Value "regenerable"
    Set-Content -LiteralPath (Join-Path $sessionArtifacts "verification.json") -Value '{"passed":true}'
    $sharedPackage = Join-Path $fixtureRoot "shared-package"
    [void](New-Item -ItemType Directory -Path $sharedPackage)
    Set-Content -LiteralPath (Join-Path $sharedPackage "keep.txt") -Value "shared package"
    if ($IsWindows) {
        [void](New-Item -ItemType Junction -Path (Join-Path $generatedDir "linked-package") -Target $sharedPackage)
        [void](New-Item -ItemType Junction -Path (Join-Path $scratchRoot "linked-cache") -Target $sharedPackage)
    }

    $backendExclude = Join-Path $fixtureRoot "backend\.git\info\exclude"
    # Pytest and Ruff ignore their contents through an internal .gitignore,
    # without requiring an entry in the repository's own ignore configuration.
    foreach ($cacheName in @(".pytest_cache", ".ruff_cache")) {
        $selfIgnoredCache = Join-Path $backendWorktree $cacheName
        [void](New-Item -ItemType Directory -Path $selfIgnoredCache)
        Set-Content -LiteralPath (Join-Path $selfIgnoredCache ".gitignore") -Value "*" -Encoding UTF8
        Set-Content -LiteralPath (Join-Path $selfIgnoredCache "cache.txt") -Value "rebuildable" -Encoding UTF8
    }
    $backendCache = Join-Path $backendWorktree ".ruff_cache"

    & $scriptUnderTest -Action Close -Session contract-test -Repository both `
        -WorkspaceRoot $fixtureRoot -WhatIf *> $null
    Assert-True (Test-Path -LiteralPath $backendWorktree) "Close -WhatIf removed the backend worktree."
    Assert-True (Test-Path -LiteralPath $frontendWorktree) "Close -WhatIf removed the frontend worktree."
    Assert-True (Test-Path -LiteralPath (Join-Path $backendCache "cache.txt")) "Close -WhatIf removed ignored caches."
    Assert-True (Test-Path -LiteralPath (Join-Path $backendWorktree ".pytest_cache\cache.txt")) "Close -WhatIf removed self-ignored pytest data."
    Assert-True (Test-Path -LiteralPath $generatedDir) "Close -WhatIf removed frontend dependencies."
    Assert-True (Test-Path -LiteralPath $scratchRoot) "Close -WhatIf removed disposable scratch."
    Assert-True (
        @((Invoke-Git -Root $backendRoot -Arguments @("branch", "--list", $backendBranch))).Count -eq 1
    ) "Close -WhatIf removed the session branch."

    $closeOutput = @(& $scriptUnderTest `
        -Action Close `
        -Session contract-test `
        -Repository both `
        -WorkspaceRoot $fixtureRoot)
    Assert-True (@($closeOutput -match "SESSION_WORKTREE_CLOSED").Count -gt 0) "Close did not remove merged worktrees."
    Assert-True (-not (Test-Path -LiteralPath $backendWorktree)) "Backend worktree remains after close."
    Assert-True (-not (Test-Path -LiteralPath $frontendWorktree)) "Frontend worktree remains after close."
    Assert-True (-not (Test-Path -LiteralPath $scratchRoot)) "Closed session scratch must be removed."
    Assert-True (Test-Path -LiteralPath (Join-Path $sessionArtifacts "verification.json")) "Durable evidence must be preserved."
    Assert-True ((Get-Content -LiteralPath (Join-Path $sharedPackage "keep.txt")) -eq "shared package") "Dependency and scratch junction targets must be preserved."
    Write-Output "SESSION_WORKTREE_CASE_PASS frontend-cache-and-owned-scratch"
    if ($IsWindows) {
        & $scriptUnderTest -Action Start -Session broken-cache-root -Repository frontend `
            -WorkspaceRoot $fixtureRoot -AllowLowDisk *> $null
        $brokenCacheWorktree = Join-Path $fixtureRoot "_worktrees\sessions\broken-cache-root\frontend"
        $sharedRootCache = Join-Path $fixtureRoot "shared-root-cache"
        $missingPackage = Join-Path $fixtureRoot "missing-package"
        [void](New-Item -ItemType Directory -Path $sharedRootCache, $missingPackage)
        Set-Content -LiteralPath (Join-Path $sharedRootCache "keep.txt") -Value "shared root cache" -Encoding UTF8
        [void](New-Item -ItemType Junction -Path (Join-Path $sharedRootCache "broken-package") -Target $missingPackage)
        Remove-Item -LiteralPath $missingPackage
        [void](New-Item -ItemType Junction -Path (Join-Path $brokenCacheWorktree "node_modules") -Target $sharedRootCache)

        & $scriptUnderTest -Action Close -Session broken-cache-root -Repository frontend `
            -WorkspaceRoot $fixtureRoot -WhatIf *> $null
        Assert-True (Test-Path -LiteralPath $brokenCacheWorktree) "WhatIf removed a worktree with a shared root cache."
        Assert-True (Test-Path -LiteralPath (Join-Path $brokenCacheWorktree "node_modules")) "WhatIf unlinked the shared root cache."

        $brokenClose = @(& $scriptUnderTest -Action Close -Session broken-cache-root `
            -Repository frontend -WorkspaceRoot $fixtureRoot)
        Assert-True (@($brokenClose -match "SESSION_WORKTREE_CLOSED").Count -eq 1) "Broken ignored package links must not strand a merged session."
        Assert-True (-not (Test-Path -LiteralPath $brokenCacheWorktree)) "Merged worktree with a shared root cache remains."
        Assert-True ((Get-Content -LiteralPath (Join-Path $sharedRootCache "keep.txt")) -eq "shared root cache") "Closing a root junction must preserve shared package data."
        $preservedBrokenLink = Get-Item -LiteralPath (Join-Path $sharedRootCache "broken-package") -Force
        Assert-True (($preservedBrokenLink.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) "Closing a root junction must not alter its shared target's links."
        Write-Output "SESSION_WORKTREE_CASE_PASS broken-ignored-root-junction"
    }
    if ($IsWindows) {
        $linkedRoot = Join-Path $fixtureRoot "_artifacts\sessions\linked-scratch-test"
        [void](New-Item -ItemType Directory -Path $linkedRoot -Force)
        [void](New-Item -ItemType Junction -Path (Join-Path $linkedRoot "scratch") -Target $sharedPackage)
        $linkedRefused = $false
        try {
            & $scriptUnderTest -Action Start -Session linked-scratch-test -Repository backend -WorkspaceRoot $fixtureRoot -AllowLowDisk *> $null
        } catch { $linkedRefused = $_.Exception.Message.Contains("contains a link") }
        Assert-True $linkedRefused "Start must reject a linked scratch root before creating a worktree."
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $fixtureRoot "_worktrees\sessions\linked-scratch-test"))) "Linked scratch refusal left a worktree."
        Assert-True (Test-Path -LiteralPath (Join-Path $sharedPackage "keep.txt")) "Linked scratch refusal changed its target."
        Remove-Item -LiteralPath (Join-Path $linkedRoot "scratch") -Force
    }


    [void](& $scriptUnderTest `
        -Action Start `
        -Session stale-main-test `
        -Repository backend `
        -WorkspaceRoot $fixtureRoot `
        -AllowLowDisk)
    $staleMainWorktree = Join-Path $fixtureRoot "_worktrees\sessions\stale-main-test\backend"
    Set-Content -LiteralPath (Join-Path $staleMainWorktree "remote-only.txt") -Value "remote" -Encoding UTF8
    [void](Invoke-Git -Root $staleMainWorktree -Arguments @("add", "remote-only.txt"))
    [void](Invoke-Git -Root $staleMainWorktree -Arguments @("commit", "-m", "fixture remote-only advance"))
    [void](Invoke-Git -Root $staleMainWorktree -Arguments @("push", "origin", "HEAD:main"))
    $canonicalBeforeClose = @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "HEAD"))[0]
    $sessionBeforeClose = @(Invoke-Git -Root $staleMainWorktree -Arguments @("rev-parse", "HEAD"))[0]
    Assert-True (
        $canonicalBeforeClose -ne $sessionBeforeClose
    ) "Stale-main close fixture must leave canonical HEAD behind the merged session."
    $staleCloseOutput = @(& $scriptUnderTest `
        -Action Close `
        -Session stale-main-test `
        -Repository backend `
        -WorkspaceRoot $fixtureRoot)
    Assert-True (
        @($staleCloseOutput -match "integration=ancestor").Count -gt 0
    ) "Close failed when origin/main contained the branch but canonical main was stale."
    Assert-True (-not (Test-Path -LiteralPath $staleMainWorktree)) "Stale-main worktree remains after close."
    Assert-True (
        @((Invoke-Git -Root $backendRoot -Arguments @("branch", "--list", "codex/stale-main-test-backend-*"))).Count -eq 0
    ) "Stale-main local branch remains after close."
    [void](Invoke-Git -Root $backendRoot -Arguments @("merge", "--ff-only", "origin/main"))

    [void](& $scriptUnderTest `
        -Action Start `
        -Session patch-test `
        -Repository backend `
        -WorkspaceRoot $fixtureRoot `
        -AllowLowDisk)
    $patchWorktree = Join-Path $fixtureRoot "_worktrees\sessions\patch-test\backend"
    Set-Content -LiteralPath (Join-Path $patchWorktree "equivalent.txt") -Value "same patch" -Encoding UTF8
    [void](Invoke-Git -Root $patchWorktree -Arguments @("add", "equivalent.txt"))
    [void](Invoke-Git -Root $patchWorktree -Arguments @("commit", "-m", "fixture session patch"))
    Set-Content -LiteralPath (Join-Path $backendRoot "equivalent.txt") -Value "same patch" -Encoding UTF8
    [void](Invoke-Git -Root $backendRoot -Arguments @("add", "equivalent.txt"))
    [void](Invoke-Git -Root $backendRoot -Arguments @("commit", "-m", "fixture main equivalent"))
    [void](Invoke-Git -Root $backendRoot -Arguments @("push", "origin", "main"))
    $patchMainSha = @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "HEAD"))[0]
    $patchState = @{
        Root = $backendRoot
        MainSha = $patchMainSha
        PreviousMainSha = @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "HEAD^"))[0]
        Shifted = $false
    }
    $patchCloseOutput = @(Invoke-InterceptedClose -Session patch-test -State $patchState -BeforeGit {
        param($Arguments, $State, $GitExecutable)
        if ($Arguments[2] -eq "merge-base" -and -not $State.Shifted) {
            & $GitExecutable -C $State.Root update-ref refs/remotes/origin/main $State.PreviousMainSha $State.MainSha
            if ($LASTEXITCODE -ne 0) { throw "Fixture could not move origin/main after its snapshot." }
            $State.Shifted = $true
        }
    })
    Assert-True $patchState.Shifted "The immutable-main fixture did not move origin/main during integration."
    Assert-True (
        @($patchCloseOutput -match "integration=patch-equivalent").Count -gt 0
    ) "Close did not recognize a fully patch-equivalent branch."
    Assert-True (
        @($patchCloseOutput -match "main=$patchMainSha").Count -eq 1
    ) "Close did not retain its checked main SHA."
    Assert-True (-not (Test-Path -LiteralPath $patchWorktree)) "Patch-equivalent worktree remains after close."
    Write-Output "SESSION_WORKTREE_CASE_PASS immutable-main-patch-equivalence"

    [void](& $scriptUnderTest -Action Start -Session squash-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -AllowLowDisk)
    $squashWorktree = Join-Path $fixtureRoot "_worktrees\sessions\squash-test\backend"
    $squashBranch = @(Invoke-Git -Root $squashWorktree -Arguments @("branch", "--show-current"))[0]
    foreach ($part in @("first", "second")) {
        Set-Content -LiteralPath (Join-Path $squashWorktree "squash-$part.txt") -Value $part -Encoding UTF8
        [void](Invoke-Git -Root $squashWorktree -Arguments @("add", "squash-$part.txt"))
        [void](Invoke-Git -Root $squashWorktree -Arguments @("commit", "-m", "fixture squash $part"))
    }
    $squashHead = @(Invoke-Git -Root $squashWorktree -Arguments @("rev-parse", "HEAD"))[0]
    [void](Invoke-Git -Root $squashWorktree -Arguments @("push", "origin", $squashBranch))
    [void](Invoke-Git -Root $backendRoot -Arguments @("merge", "--squash", $squashBranch))
    [void](Invoke-Git -Root $backendRoot -Arguments @("commit", "-m", "fixture aggregate squash"))
    [void](Invoke-Git -Root $backendRoot -Arguments @("push", "origin", "main"))
    $squashMain = @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "HEAD"))[0]
    $squashCherry = @(Invoke-Git -Root $squashWorktree -Arguments @("cherry", $squashMain, $squashHead))
    Assert-True (@($squashCherry -match '^\+ ').Count -eq 2) "The fixture must retain both per-commit squash mismatches."
    $squashTrees = @(Invoke-Git -Root $squashWorktree -Arguments @("rev-parse", "$squashHead^{tree}", "$squashMain^{tree}"))
    Assert-True ($squashTrees[0] -ceq $squashTrees[1]) "The aggregate squash must preserve the complete tracked tree."
    [void](& $scriptUnderTest -Action Close -Session squash-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -WhatIf)
    Assert-True (Test-Path -LiteralPath $squashWorktree) "Tree-equivalent WhatIf must preserve the worktree."
    $squashState = @{
        Root = $backendRoot
        MainSha = $squashMain
        PreviousMainSha = @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "HEAD^"))[0]
        Shifted = $false
    }
    $squashCloseOutput = @(Invoke-InterceptedClose -Session squash-test -State $squashState -BeforeGit {
        param($Arguments, $State, $GitExecutable)
        if ($Arguments[2] -eq "cherry" -and -not $State.Shifted) {
            & $GitExecutable -C $State.Root update-ref refs/remotes/origin/main $State.PreviousMainSha $State.MainSha
            if ($LASTEXITCODE -ne 0) { throw "Fixture could not move main before aggregate tree comparison." }
            $State.Shifted = $true
        }
    })
    Assert-True $squashState.Shifted "Tree equivalence must be checked after the fixture moves the mutable main ref."
    Assert-True (@($squashCloseOutput -match 'integration=tree-equivalent').Count -eq 1) "Close must recognize an identical aggregate squash tree."
    Assert-True (@($squashCloseOutput -match "main=$squashMain").Count -eq 1) "Tree comparison must use the checked immutable main."
    Assert-True (-not (Test-Path -LiteralPath $squashWorktree)) "Tree-equivalent worktree remains after close."
    Assert-True (@(Invoke-Git -Root $backendRoot -Arguments @("branch", "--list", $squashBranch)).Count -eq 0) "Tree-equivalent local branch remains."
    $preservedSquashHead = @(Invoke-Git -Root (Join-Path $fixtureRoot "remotes\backend.git") `
        -Arguments @("rev-parse", "refs/heads/$squashBranch"))[0]
    Assert-True ($preservedSquashHead -eq $squashHead) "Close must preserve the published original commits."
    Write-Output "SESSION_WORKTREE_CASE_PASS aggregate-squash-tree-equivalence"

    # Historical squash proof remains valid after unrelated main changes, while
    # a PR label, an unpublished commit or extra local work is never sufficient.
    [void](& $scriptUnderTest -Action Start -Session historical-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -AllowLowDisk)
    $historicalPath = Join-Path $fixtureRoot "_worktrees\sessions\historical-test\backend"
    $historicalBranch = @(Invoke-Git -Root $historicalPath -Arguments @("branch", "--show-current"))[0]
    foreach ($part in @("one", "two")) {
        [IO.File]::WriteAllBytes((Join-Path $historicalPath "historical-$part.bin"), [byte[]](0, 1, 255, $part.Length))
        [void](Invoke-Git -Root $historicalPath -Arguments @("add", "historical-$part.bin"))
        [void](Invoke-Git -Root $historicalPath -Arguments @("commit", "-m", "fixture historical $part"))
    }
    $historicalHead = @(Invoke-Git -Root $historicalPath -Arguments @("rev-parse", "HEAD"))[0]
    Set-Content -LiteralPath (Join-Path $backendRoot "unrelated-before.txt") -Value "unrelated"
    [void](Invoke-Git -Root $backendRoot -Arguments @("add", "unrelated-before.txt"))
    [void](Invoke-Git -Root $backendRoot -Arguments @("commit", "-m", "fixture unrelated before squash"))
    $unrelatedCommit = @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "HEAD"))[0]
    [void](Invoke-Git -Root $backendRoot -Arguments @("merge", "--squash", $historicalBranch))
    [void](Invoke-Git -Root $backendRoot -Arguments @("commit", "-m", "fixture historical squash"))
    $historicalMerge = @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "HEAD"))[0]
    Set-Content -LiteralPath (Join-Path $backendRoot "unrelated-after.txt") -Value "later"
    [void](Invoke-Git -Root $backendRoot -Arguments @("add", "unrelated-after.txt"))
    [void](Invoke-Git -Root $backendRoot -Arguments @("commit", "-m", "fixture later main"))
    [void](Invoke-Git -Root $backendRoot -Arguments @("push", "origin", "main"))
    foreach ($wrongCommit in @($historicalHead, $unrelatedCommit)) {
        $refused = $false
        try {
            & $scriptUnderTest -Action Close -Session historical-test -Repository backend -WorkspaceRoot $fixtureRoot `
                -ExpectedBranch $historicalBranch -ExpectedIntegrationCommit $wrongCommit *> $null
        } catch { $refused = $true }
        Assert-True $refused "Unpublished or unrelated integration commits must not permit closure."
        Assert-True (Test-Path -LiteralPath $historicalPath) "Rejected proof removed the worktree."
    }
    Set-Content -LiteralPath (Join-Path $historicalPath "unique.txt") -Value "preserve extra work"
    [void](Invoke-Git -Root $historicalPath -Arguments @("add", "unique.txt"))
    [void](Invoke-Git -Root $historicalPath -Arguments @("commit", "-m", "fixture extra unmerged work"))
    $refused = $false
    try {
        & $scriptUnderTest -Action Close -Session historical-test -Repository backend -WorkspaceRoot $fixtureRoot `
            -ExpectedBranch $historicalBranch -ExpectedIntegrationCommit $historicalMerge *> $null
    } catch { $refused = $_.Exception.Message.Contains("not merged") }
    Assert-True $refused "A merged PR must not hide later unique commits."
    Assert-True (Test-Path -LiteralPath (Join-Path $historicalPath "unique.txt")) "Unmerged file was removed."
    # Only this disposable fixture discards the deliberate negative-test commit.
    [void](Invoke-Git -Root $historicalPath -Arguments @("reset", "--hard", $historicalHead))
    [void](& $scriptUnderTest -Action Close -Session historical-test -Repository backend -WorkspaceRoot $fixtureRoot `
        -ExpectedBranch $historicalBranch -ExpectedIntegrationCommit $historicalMerge -WhatIf)
    Assert-True (Test-Path -LiteralPath $historicalPath) "Historical WhatIf must preserve the worktree."
    $historicalOutput = @(& $scriptUnderTest -Action Close -Session historical-test -Repository backend -WorkspaceRoot $fixtureRoot `
        -ExpectedBranch $historicalBranch -ExpectedIntegrationCommit $historicalMerge)
    Assert-True (@($historicalOutput -match 'integration=historical-squash-equivalent').Count -eq 1) "Historical aggregate proof failed."
    Assert-True (-not (Test-Path -LiteralPath $historicalPath)) "Proven historical squash worktree remains."

    [void](& $scriptUnderTest -Action Start -Session historical-noop-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -AllowLowDisk)
    $noopPath = Join-Path $fixtureRoot "_worktrees\sessions\historical-noop-test\backend"
    $noopBranch = @(Invoke-Git -Root $noopPath -Arguments @("branch", "--show-current"))[0]
    [void](Invoke-Git -Root $noopPath -Arguments @("reset", "--hard", $historicalHead))
    $noopMain = @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "HEAD"))[0]
    [IO.File]::WriteAllBytes((Join-Path $noopPath "historical-one.bin"), [byte[]](0, 42, 255))
    [void](Invoke-Git -Root $noopPath -Arguments @("add", "historical-one.bin"))
    [void](Invoke-Git -Root $noopPath -Arguments @("commit", "-m", "fixture conflicting binary change"))
    $conflictRefused = $false
    try {
        & $scriptUnderTest -Action Close -Session historical-noop-test -Repository backend -WorkspaceRoot $fixtureRoot `
            -ExpectedBranch $noopBranch -ExpectedIntegrationCommit $noopMain *> $null
    } catch { $conflictRefused = $_.Exception.Message.Contains("not merged") }
    Assert-True $conflictRefused "Conflicting merge-tree output must not count as integrated work."
    Assert-True (Test-Path -LiteralPath $noopPath) "Conflict rejection removed the worktree."
    [void](Invoke-Git -Root $noopPath -Arguments @("reset", "--hard", $historicalHead))
    [void](Invoke-Git -Root $backendRoot -Arguments @("config", "merge.fixture.driver", "true"))
    $driverRefused = $false
    try {
        & $scriptUnderTest -Action Close -Session historical-noop-test -Repository backend -WorkspaceRoot $fixtureRoot `
            -ExpectedBranch $noopBranch -ExpectedIntegrationCommit $noopMain *> $null
    } catch { $driverRefused = $_.Exception.Message.Contains("not merged") }
    Assert-True $driverRefused "Custom merge drivers must not supply cleanup evidence."
    [void](Invoke-Git -Root $backendRoot -Arguments @("config", "--unset", "merge.fixture.driver"))
    [void](& $scriptUnderTest -Action Close -Session historical-noop-test -Repository backend -WorkspaceRoot $fixtureRoot `
        -ExpectedBranch $noopBranch -ExpectedIntegrationCommit $noopMain -WhatIf)
    Assert-True (Test-Path -LiteralPath $noopPath) "Merge-no-op WhatIf removed the worktree."
    $noopOutput = @(& $scriptUnderTest -Action Close -Session historical-noop-test -Repository backend -WorkspaceRoot $fixtureRoot `
        -ExpectedBranch $noopBranch -ExpectedIntegrationCommit $noopMain)
    Assert-True (@($noopOutput -match 'integration=integrated-merge-noop').Count -eq 1) "Already integrated aggregate work was not recognized."
    Assert-True (-not (Test-Path -LiteralPath $noopPath)) "Proven merge-no-op worktree remains."

    [void](& $scriptUnderTest -Action Start -Session historical-tree-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -AllowLowDisk)
    $historicalTreePath = Join-Path $fixtureRoot "_worktrees\sessions\historical-tree-test\backend"
    [void](Invoke-Git -Root $historicalTreePath -Arguments @("checkout", "--detach", $squashHead))
    $historicalTreeOutput = @(& $scriptUnderTest -Action Close -Session historical-tree-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -ExpectedDetachedHead $squashHead -ExpectedIntegrationCommit $squashMain)
    Assert-True (@($historicalTreeOutput -match 'integration=historical-tree-equivalent').Count -eq 1) "Historical exact tree proof failed."
    Assert-True (-not (Test-Path -LiteralPath $historicalTreePath)) "Historical detached tree remains."
    Write-Output "SESSION_WORKTREE_CASE_PASS historical-squash-and-tree-equivalence"

    [void](& $scriptUnderTest -Action Start -Session detached-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -AllowLowDisk)
    $detachedPath = Join-Path $fixtureRoot "_worktrees\sessions\detached-test\backend"
    $detachedHead = @(Invoke-Git -Root $detachedPath -Arguments @("rev-parse", "HEAD"))[0]
    $detachedBranch = @(Invoke-Git -Root $detachedPath -Arguments @("branch", "--show-current"))[0]
    $namedRefused = $false
    try {
        & $scriptUnderTest -Action Close -Session detached-test -Repository backend `
            -WorkspaceRoot $fixtureRoot -ExpectedDetachedHead $detachedHead *> $null
    } catch { $namedRefused = $true }
    Assert-True $namedRefused "An exact detached identity must not authorize a named branch."
    [void](Invoke-Git -Root $detachedPath -Arguments @("checkout", "--detach"))
    foreach ($expected in @("", ("0" * 40))) {
        $refused = $false
        try {
            $extra = @{}
            if ($expected) { $extra.ExpectedDetachedHead = $expected }
            & $scriptUnderTest -Action Close -Session detached-test -Repository backend `
                -WorkspaceRoot $fixtureRoot @extra *> $null
        } catch { $refused = $true }
        Assert-True $refused "Detached cleanup requires the exact reviewed HEAD."
        Assert-True (Test-Path -LiteralPath $detachedPath) "A detached identity mismatch removed data."
    }
    Set-Content -LiteralPath (Join-Path $detachedPath "detached-unique.txt") -Value "keep" -Encoding UTF8
    $detachedInspect = @(& $scriptUnderTest -Action Inspect -Session detached-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -SkipFetch)
    Assert-True (@($detachedInspect -match 'branch=\(detached\) dirty=1 behind=0 ahead=0 integration=ancestor$').Count -eq 1) "Inspect must report a detached HEAD and count its untracked file."
    foreach ($committed in @($false, $true)) {
        if ($committed) {
            [void](Invoke-Git -Root $detachedPath -Arguments @("add", "detached-unique.txt"))
            [void](Invoke-Git -Root $detachedPath -Arguments @("commit", "-m", "unique detached fixture"))
        }
        $reviewedHead = @(Invoke-Git -Root $detachedPath -Arguments @("rev-parse", "HEAD"))[0]
        $refused = $false
        try {
            & $scriptUnderTest -Action Close -Session detached-test -Repository backend `
                -WorkspaceRoot $fixtureRoot -ExpectedDetachedHead $reviewedHead *> $null
        } catch { $refused = $true }
        Assert-True $refused "An exact detached identity must still preserve dirty or unmerged work."
        Assert-True (Test-Path -LiteralPath (Join-Path $detachedPath "detached-unique.txt")) "Detached cleanup lost unique data."
    }
    [void](Invoke-Git -Root $detachedPath -Arguments @("checkout", "--detach", $detachedHead))
    [void](& $scriptUnderTest -Action Close -Session detached-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -ExpectedDetachedHead $detachedHead -WhatIf)
    Assert-True (Test-Path -LiteralPath $detachedPath) "Detached WhatIf removed the worktree."
    [void](& $scriptUnderTest -Action Close -Session detached-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -ExpectedDetachedHead $detachedHead)
    Assert-True (-not (Test-Path -LiteralPath $detachedPath)) "Reviewed merged detached worktree remains."
    $preservedBranch = @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "refs/heads/$detachedBranch"))[0]
    Assert-True ($preservedBranch -eq $detachedHead) "Detached cleanup changed an unrelated named branch."
    Write-Output "SESSION_WORKTREE_CASE_PASS explicit-detached-head-cleanup"

    [void](& $scriptUnderTest -Action Start -Session detached-race-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -AllowLowDisk)
    $detachedRacePath = Join-Path $fixtureRoot "_worktrees\sessions\detached-race-test\backend"
    [void](Invoke-Git -Root $detachedRacePath -Arguments @("checkout", "--detach"))
    $detachedRaceHead = @(Invoke-Git -Root $detachedRacePath -Arguments @("rev-parse", "HEAD"))[0]
    $detachedRace = @{ Path = $detachedRacePath; Injected = $false }
    $refused = $false
    try {
        Invoke-InterceptedClose -Session detached-race-test -State $detachedRace `
            -ExpectedDetachedHead $detachedRaceHead -BeforeGit {
            param($Arguments, $State, $GitExecutable)
            if ($Arguments[2] -eq "switch" -and -not $State.Injected) {
                Set-Content -LiteralPath (Join-Path $State.Path "late-detached.txt") -Value "preserve"
                & $GitExecutable -C $State.Path add late-detached.txt
                & $GitExecutable -C $State.Path commit -m "late detached commit"
                if ($LASTEXITCODE -ne 0) { throw "Could not inject the detached race." }
                $State.Injected = $true
            }
        } *> $null
    } catch { $refused = $_.Exception.Message.Contains("branch or HEAD changed") }
    Assert-True $detachedRace.Injected "The detached race did not reach branch preservation."
    Assert-True $refused "Detached cleanup must stop when the tip advances before preservation."
    $recoveryBranch = @(Invoke-Git -Root $detachedRacePath -Arguments @("branch", "--show-current"))[0]
    Assert-True ($recoveryBranch -like 'wip/detached-close/*') "Late detached work must have a durable recovery branch."
    Assert-True (Test-Path -LiteralPath (Join-Path $detachedRacePath "late-detached.txt")) "Late detached content was lost."
    Write-Output "SESSION_WORKTREE_CASE_PASS detached-head-race-preserved"

    [void](& $scriptUnderTest -Action Start -Session reused-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -AllowLowDisk)
    $reusedWorktree = Join-Path $fixtureRoot "_worktrees\sessions\reused-test\backend"
    $reusedBranch = "codex/later-owned-task"
    [void](Invoke-Git -Root $reusedWorktree -Arguments @("branch", "-m", $reusedBranch))
    foreach ($expected in @("", "codex/wrong-task")) {
        $refused = $false
        try {
            & $scriptUnderTest -Action Close -Session reused-test -Repository backend `
                -WorkspaceRoot $fixtureRoot -ExpectedBranch $expected *> $null
        } catch { $refused = $true }
        Assert-True $refused "A reused branch requires its exact explicit identity."
        Assert-True (Test-Path -LiteralPath $reusedWorktree) "Branch mismatch removed the worktree."
    }
    Set-Content -LiteralPath (Join-Path $reusedWorktree "unique.txt") -Value "owned" -Encoding UTF8
    foreach ($committed in @($false, $true)) {
        if ($committed) {
            [void](Invoke-Git -Root $reusedWorktree -Arguments @("add", "unique.txt"))
            [void](Invoke-Git -Root $reusedWorktree -Arguments @("commit", "-m", "owned unique change"))
        }
        $refused = $false
        try {
            & $scriptUnderTest -Action Close -Session reused-test -Repository backend `
                -WorkspaceRoot $fixtureRoot -ExpectedBranch $reusedBranch *> $null
        } catch { $refused = $true }
        Assert-True $refused "Exact branch must still reject dirty or unmerged work."
        Assert-True (Test-Path -LiteralPath $reusedWorktree) "Unique work was removed."
    }
    [void](Invoke-Git -Root $reusedWorktree -Arguments @("push", "origin", "HEAD:main"))
    [void](& $scriptUnderTest -Action Close -Session reused-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -ExpectedBranch $reusedBranch)
    Assert-True (-not (Test-Path -LiteralPath $reusedWorktree)) "Merged reused worktree remains."

    [void](Invoke-Git -Root $backendRoot -Arguments @("merge", "--ff-only", "origin/main"))
    Set-Content -LiteralPath (Join-Path $backendRoot "merge.txt") -Value "base" -Encoding UTF8
    [void](Invoke-Git -Root $backendRoot -Arguments @("add", "merge.txt"))
    [void](Invoke-Git -Root $backendRoot -Arguments @("commit", "-m", "fixture merge base"))
    [void](Invoke-Git -Root $backendRoot -Arguments @("push", "origin", "main"))
    [void](& $scriptUnderTest -Action Start -Session merge-resolution-test -Repository backend `
        -WorkspaceRoot $fixtureRoot -AllowLowDisk)
    $mergeWorktree = Join-Path $fixtureRoot "_worktrees\sessions\merge-resolution-test\backend"
    $mergeBranch = @(Invoke-Git -Root $mergeWorktree -Arguments @("symbolic-ref", "--short", "HEAD"))[0]
    $mergeBase = @(Invoke-Git -Root $mergeWorktree -Arguments @("rev-parse", "HEAD"))[0]
    Set-Content -LiteralPath (Join-Path $mergeWorktree "merge.txt") -Value "left" -Encoding UTF8
    [void](Invoke-Git -Root $mergeWorktree -Arguments @("add", "merge.txt"))
    [void](Invoke-Git -Root $mergeWorktree -Arguments @("commit", "-m", "fixture left patch"))
    $leftSha = @(Invoke-Git -Root $mergeWorktree -Arguments @("rev-parse", "HEAD"))[0]
    [void](Invoke-Git -Root $mergeWorktree -Arguments @("checkout", "-b", "codex/fixture-merge-side", $mergeBase))
    Set-Content -LiteralPath (Join-Path $mergeWorktree "merge.txt") -Value "right" -Encoding UTF8
    [void](Invoke-Git -Root $mergeWorktree -Arguments @("add", "merge.txt"))
    [void](Invoke-Git -Root $mergeWorktree -Arguments @("commit", "-m", "fixture right patch"))
    $rightSha = @(Invoke-Git -Root $mergeWorktree -Arguments @("rev-parse", "HEAD"))[0]
    [void](Invoke-Git -Root $mergeWorktree -Arguments @("checkout", $mergeBranch))
    & git -C $mergeWorktree merge --no-ff --no-commit codex/fixture-merge-side *> $null
    Assert-True ($LASTEXITCODE -eq 1) "The merge-resolution fixture must create a real conflict."
    Set-Content -LiteralPath (Join-Path $mergeWorktree "merge.txt") -Value "unique merge resolution" -Encoding UTF8
    [void](Invoke-Git -Root $mergeWorktree -Arguments @("add", "merge.txt"))
    [void](Invoke-Git -Root $mergeWorktree -Arguments @("commit", "-m", "fixture unique merge resolution"))
    $mergeSha = @(Invoke-Git -Root $mergeWorktree -Arguments @("rev-parse", "HEAD"))[0]
    # Put both ordinary patches on main without integrating the merge resolution.
    [void](Invoke-Git -Root $backendRoot -Arguments @("cherry-pick", "-x", $leftSha))
    [void](Invoke-Git -Root $backendRoot -Arguments @("revert", "--no-edit", "HEAD"))
    [void](Invoke-Git -Root $backendRoot -Arguments @("cherry-pick", "-x", $rightSha))
    [void](Invoke-Git -Root $backendRoot -Arguments @("push", "origin", "main"))
    $mergeCherry = @(Invoke-Git -Root $mergeWorktree -Arguments @("cherry", "origin/main", "HEAD"))
    Assert-True (
        $mergeCherry.Count -gt 0 -and @($mergeCherry -like "+ *").Count -eq 0
    ) "The fixture must fool a check based only on git cherry."
    $mergeRefused = $false
    try {
        & $scriptUnderTest -Action Close -Session merge-resolution-test -Repository backend `
            -WorkspaceRoot $fixtureRoot *> $null
    } catch {
        if (-not $_.Exception.Message.Contains("not merged")) { throw }
        $mergeRefused = $true
    }
    Assert-True $mergeRefused "Close must preserve an exclusive merge despite equivalent ordinary patches."
    Assert-True (Test-Path -LiteralPath $mergeWorktree) "Close removed the unique merge worktree."
    Assert-True (
        @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "refs/heads/$mergeBranch"))[0] -eq $mergeSha
    ) "Close removed or changed the unique merge branch."
    Assert-True (
        (Get-Content -LiteralPath (Join-Path $mergeWorktree "merge.txt") -Raw).Trim() -eq "unique merge resolution"
    ) "Close lost the unique merge resolution."
    Write-Output "SESSION_WORKTREE_CASE_PASS exclusive-merge-resolution"

    Add-Content -LiteralPath $backendExclude -Value ".env.boundary" -Encoding UTF8
    foreach ($boundary in @("registration", "branch", "head", "dirty", "ignored", "late-head")) {
        $boundarySession = "boundary-$boundary"
        [void](& $scriptUnderTest -Action Start -Session $boundarySession -Repository backend `
            -WorkspaceRoot $fixtureRoot -AllowLowDisk)
        $boundaryPath = Join-Path $fixtureRoot "_worktrees\sessions\$boundarySession\backend"
        $boundaryBranch = @(Invoke-Git -Root $boundaryPath -Arguments @("symbolic-ref", "--short", "HEAD"))[0]
        $checkedSha = @(Invoke-Git -Root $boundaryPath -Arguments @("rev-parse", "HEAD"))[0]
        $advancedSha = $checkedSha
        if ($boundary -in @("head", "late-head")) {
            Set-Content -LiteralPath (Join-Path $boundaryPath "boundary.txt") -Value "preserve unique commit" -Encoding UTF8
            [void](Invoke-Git -Root $boundaryPath -Arguments @("add", "boundary.txt"))
            [void](Invoke-Git -Root $boundaryPath -Arguments @("commit", "-m", "fixture concurrent advance"))
            $advancedSha = @(Invoke-Git -Root $boundaryPath -Arguments @("rev-parse", "HEAD"))[0]
            [void](Invoke-Git -Root $boundaryPath -Arguments @("reset", "--hard", $checkedSha))
        }
        $boundaryState = @{
            Kind = $boundary; Root = $backendRoot; Path = $boundaryPath
            SurvivorPath = $boundaryPath; SurvivorBranch = $boundaryBranch
            Ref = "refs/heads/$boundaryBranch"; CheckedSha = $checkedSha; AdvancedSha = $advancedSha
            Lists = 0; Injected = $false
        }
        $boundaryRefused = $false
        try {
            Invoke-InterceptedClose -Session $boundarySession -State $boundaryState -BeforeGit {
                param($Arguments, $State, $GitExecutable)
                $listing = $Arguments[2] -eq "worktree" -and $Arguments[3] -eq "list"
                if ($listing) { $State.Lists++ }
                $beforeRecheck = $State.Kind -ne "late-head" -and $listing -and $State.Lists -eq 2
                $beforeDelete = $State.Kind -eq "late-head" -and $Arguments[2] -eq "update-ref" -and $Arguments -contains "-d"
                if ($State.Injected -or -not ($beforeRecheck -or $beforeDelete)) { return }
                $State.Injected = $true
                switch ($State.Kind) {
                    "registration" {
                        $State.SurvivorPath = "$($State.Path)-moved"
                        & $GitExecutable -C $State.Root worktree move $State.Path $State.SurvivorPath
                    }
                    "branch" {
                        $State.SurvivorBranch = "codex/fixture-renamed-boundary"
                        & $GitExecutable -C $State.Path branch -m $State.SurvivorBranch
                    }
                    "head" { & $GitExecutable -C $State.Path reset --hard $State.AdvancedSha }
                    "dirty" {
                        Set-Content -LiteralPath (Join-Path $State.Path "README.md") -Value "preserve tracked edit" -Encoding UTF8
                    }
                    "ignored" {
                        Set-Content -LiteralPath (Join-Path $State.Path ".env.boundary") -Value "preserve ignored data" -Encoding UTF8
                    }
                    "late-head" {
                        & $GitExecutable -C $State.Root update-ref $State.Ref $State.AdvancedSha $State.CheckedSha
                    }
                }
                if ($LASTEXITCODE -ne 0) { throw "Fixture boundary mutation failed: $($State.Kind)" }
            } *> $null
        } catch {
            $expectedError = if ($boundary -eq "late-head") { "update-ref" } else { "after close preflight" }
            if (-not $_.Exception.Message.Contains($expectedError)) { throw }
            $boundaryRefused = $true
        }
        Assert-True $boundaryState.Injected "The $boundary fixture never reached its interception boundary."
        Assert-True $boundaryRefused "Close did not refuse the $boundary change."
        Assert-True (
            @(Invoke-Git -Root $backendRoot -Arguments @("rev-parse", "refs/heads/$($boundaryState.SurvivorBranch)"))[0] -eq $advancedSha
        ) "Close lost or changed the branch at the $boundary boundary."
        if ($boundary -eq "late-head") {
            Assert-True (-not (Test-Path -LiteralPath $boundaryPath)) "The late advance must happen after worktree removal."
        } else {
            Assert-True (Test-Path -LiteralPath $boundaryState.SurvivorPath) "Close removed the changed $boundary worktree."
        }
        if ($boundary -in @("head", "late-head")) {
            Assert-True (
                @(Invoke-Git -Root $backendRoot -Arguments @("show", "${advancedSha}:boundary.txt"))[0] -eq "preserve unique commit"
            ) "Close lost the advanced commit's content."
        } elseif ($boundary -eq "dirty") {
            Assert-True (
                (Get-Content -LiteralPath (Join-Path $boundaryPath "README.md") -Raw).Trim() -eq "preserve tracked edit"
            ) "Close lost the tracked edit."
        } elseif ($boundary -eq "ignored") {
            Assert-True (Test-Path -LiteralPath (Join-Path $boundaryPath ".env.boundary")) "Close lost new ignored data."
        }
        Write-Output "SESSION_WORKTREE_CASE_PASS $boundary-boundary"
    }

    # Reviewed retirement is separate from merge proof. The source branch and a
    # verified recovery bundle survive even when a proposal is superseded.
    [void](& $scriptUnderTest -Action Start -Session retire-test -Repository backend -WorkspaceRoot $fixtureRoot)
    $retirePath = Join-Path $fixtureRoot "_worktrees\sessions\retire-test\backend"
    $retireBranch = @(Invoke-Git -Root $retirePath -Arguments @("branch", "--show-current"))[0]
    $retireMain = @(Invoke-Git -Root $retirePath -Arguments @("rev-parse", "origin/main"))[0]
    Set-Content -LiteralPath (Join-Path $retirePath "retired.txt") -Value "recover this superseded proposal"
    [void](Invoke-Git -Root $retirePath -Arguments @("add", "retired.txt"))
    [void](Invoke-Git -Root $retirePath -Arguments @("commit", "-m", "fixture obsolete proposal"))
    $retireHead = @(Invoke-Git -Root $retirePath -Arguments @("rev-parse", "HEAD"))[0]
    $recoveryRef = "refs/heads/wip/retire-test"
    [void](Invoke-Git -Root $retirePath -Arguments @("update-ref", $recoveryRef, $retireHead))
    $retireArtifact = Join-Path $fixtureRoot "_artifacts\sessions\retire-test"
    $bundlePath = Join-Path $retireArtifact "recovery.bundle"
    $recordPath = Join-Path $retireArtifact "review.json"
    [void](Invoke-Git -Root $retirePath -Arguments @("bundle", "create", $bundlePath, "$retireMain..$recoveryRef"))
    $review = @{
        version=1; repository="backend"; session="retire-test"; head=$retireHead; base=$retireMain
        reviewed_main=$retireMain; decision="superseded"; pending_work=$false; hold=$false
        reason="Fixture proposal replaced by the reviewed current README contract."
        recovery_ref=$recoveryRef; bundle_path=$bundlePath
        bundle_sha256=(Get-FileHash -LiteralPath $bundlePath).Hash
        files=@(@{path="retired.txt"; disposition="obsolete"; reason="Current contract replaces this proposal."
            evidence=@(@{path="README.md"; reason="Published replacement contract inspected."})})
    }
    $validReview = $review | ConvertTo-Json -Depth 8
    $retireArgs = @{Action="Retire";Session="retire-test";Repository="backend";WorkspaceRoot=$fixtureRoot;ExpectedBranch=$retireBranch;RetirementRecord=$recordPath;SkipFetch=$true}
    foreach ($invalid in @("pending", "hold", "head", "main", "paths", "evidence", "recovery", "bundle-hash", "review-hash", "dirty")) {
        $review = $validReview | ConvertFrom-Json -AsHashtable
        switch ($invalid) {
            "pending" { $review.pending_work=$true }
            "hold" { $review.hold=$true }
            "head" { $review.head=$retireMain }
            "main" { $review.reviewed_main=$retireHead }
            "paths" { $review.files=@() }
            "evidence" { $review.files[0].evidence[0].path="not-published.txt" }
            "recovery" { $review.recovery_ref="refs/heads/main" }
            "bundle-hash" { $review.bundle_sha256='0'*64 }
            "dirty" { Add-Content -LiteralPath (Join-Path $retirePath "retired.txt") -Value "preserve new work" }
        }
        $review | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $recordPath
        $retireArgs.ExpectedReviewHash=(Get-FileHash -LiteralPath $recordPath).Hash
        if ($invalid -eq "review-hash") { Add-Content -LiteralPath $recordPath -Value ' ' }
        $refused=$false
        try { & $scriptUnderTest @retireArgs *> $null } catch { $refused=$true }
        Assert-True $refused "Retire accepted invalid $invalid evidence."
        Assert-True (Test-Path -LiteralPath $retirePath) "Retire removed invalid $invalid worktree."
        if ($invalid -eq "dirty") { [void](Invoke-Git -Root $retirePath -Arguments @("restore", "--", "retired.txt")) }
    }
    foreach ($scratchCase in @("record", "bundle")) {
        $review = $validReview | ConvertFrom-Json -AsHashtable
        $scratchEvidence = Join-Path $retireArtifact "scratch\$scratchCase"
        if ($scratchCase -eq "record") {
            Set-Content -LiteralPath $scratchEvidence -Value $validReview
            $retireArgs.RetirementRecord=$scratchEvidence
        } else {
            Copy-Item -LiteralPath $bundlePath -Destination $scratchEvidence
            $review.bundle_path=$scratchEvidence
            $review | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $recordPath
        }
        $retireArgs.ExpectedReviewHash=(Get-FileHash -LiteralPath $retireArgs.RetirementRecord).Hash
        $refused=$false
        try { & $scriptUnderTest @retireArgs *> $null } catch { $refused=$_.Exception.Message -like '*outside disposable session scratch*' }
        Assert-True $refused "Retire accepted disposable $scratchCase evidence."
        Assert-True (Test-Path -LiteralPath $retirePath) "Retire removed worktree with disposable evidence."
        $retireArgs.RetirementRecord=$recordPath
    }
    # Valid JSON/hash and bundle headers must not hide a damaged object pack.
    $originalBundle=[IO.File]::ReadAllBytes($bundlePath)
    $damagedBundle=[byte[]]$originalBundle.Clone()
    $damagedBundle[$damagedBundle.Length-1]=$damagedBundle[$damagedBundle.Length-1] -bxor 1
    [IO.File]::WriteAllBytes($bundlePath,$damagedBundle)
    $review=$validReview|ConvertFrom-Json -AsHashtable
    $review.bundle_sha256=(Get-FileHash -LiteralPath $bundlePath).Hash
    $review|ConvertTo-Json -Depth 8|Set-Content -LiteralPath $recordPath
    $retireArgs.ExpectedReviewHash=(Get-FileHash -LiteralPath $recordPath).Hash
    $corruptRefused=$false
    try { & $scriptUnderTest @retireArgs *> $null } catch { $corruptRefused=$_.Exception.Message.Contains("unbundle") }
    Assert-True $corruptRefused "Retire must reject damaged recovery pack data."
    [IO.File]::WriteAllBytes($bundlePath,$originalBundle)
    Set-Content -LiteralPath $recordPath -Value $validReview
    $retireArgs.ExpectedReviewHash=(Get-FileHash -LiteralPath $recordPath).Hash
    [void](& $scriptUnderTest @retireArgs -WhatIf)
    Assert-True (Test-Path -LiteralPath $retirePath) "Retirement WhatIf removed the checkout."

    $raceState=@{Count=0;Root=$backendRoot;Ref=$recoveryRef;Head=$retireHead;Main=$retireMain;Injected=$false}
    $raceRefused=$false
    try {
        Invoke-InterceptedClose -Session retire-test -State $raceState -RetirementParams @{
            ExpectedBranch=$retireBranch; RetirementRecord=$recordPath; ExpectedReviewHash=$retireArgs.ExpectedReviewHash; SkipFetch=$true
        } -BeforeGit {
            param($Arguments,$State,$GitExecutable)
            if ("rev-parse" -in $Arguments -and "$($State.Ref)^{commit}" -in $Arguments) {
                $State.Count++
                if($State.Count -eq 2) {
                    & $GitExecutable -C $State.Root update-ref $State.Ref $State.Main $State.Head
                    if($LASTEXITCODE -ne 0){throw "Fixture recovery race failed"}
                    $State.Injected=$true
                }
            }
        } *> $null
    } catch { $raceRefused=$_.Exception.Message.Contains("recovery ref changed") }
    Assert-True ($raceState.Injected -and $raceRefused) "Retire did not reject recovery-ref race."
    Assert-True (Test-Path -LiteralPath $retirePath) "Recovery race removed checkout."
    [void](Invoke-Git -Root $backendRoot -Arguments @("update-ref", $recoveryRef, $retireHead, $retireMain))
    [void](Invoke-Git -Root $retirePath -Arguments @("switch", "--detach", $retireHead))
    [void]$retireArgs.Remove("ExpectedBranch")
    $retireArgs.ExpectedDetachedHead=$retireHead
    $retiredOutput=@(& $scriptUnderTest @retireArgs)
    Assert-True (@($retiredOutput -match '^SESSION_WORKTREE_RETIRED ').Count -eq 1) "Retirement receipt missing."
    Assert-True (-not (Test-Path -LiteralPath $retirePath)) "Retired checkout remains."
    $detachedRecovery=@(Invoke-Git -Root $backendRoot -Arguments @("for-each-ref", "--format=%(objectname)", "refs/heads/wip/detached-close/retire-test-backend-*"))
    Assert-True ($detachedRecovery.Count -eq 1 -and $detachedRecovery[0] -ceq $retireHead) "Detached retirement did not retain a race-safe attached branch."
    foreach($ref in @("refs/heads/$retireBranch",$recoveryRef)) {
        Assert-True (@(Invoke-Git -Root $backendRoot -Arguments @("rev-parse",$ref))[0] -ceq $retireHead) "Retirement lost $ref."
    }
    [void](Invoke-Git -Root $backendRoot -Arguments @("bundle", "verify", $bundlePath))
    Assert-True ((Get-FileHash -LiteralPath $bundlePath).Hash -ceq ($validReview|ConvertFrom-Json).bundle_sha256) "Retirement changed recovery bundle."
    Assert-True (@(Invoke-Git -Root $backendRoot -Arguments @("show", "${retireHead}:retired.txt"))[0] -eq "recover this superseded proposal") "Retirement lost recoverable content."
    Write-Output "SESSION_WORKTREE_CASE_PASS reviewed-retirement-preservation-and-boundaries"

    $frontendRoot = Join-Path $fixtureRoot "frontend"
    Set-Content -LiteralPath (Join-Path $frontendRoot "dirty-sync.txt") -Value "dirty" -Encoding UTF8
    $dirtySyncRefused = $false
    try {
        & $scriptUnderTest `
            -Action Sync `
            -Repository both `
            -WorkspaceRoot $fixtureRoot *> $null
    } catch {
        $dirtySyncRefused = $_.Exception.Message.Contains("must be clean")
    }
    Assert-True $dirtySyncRefused "Sync must refuse a dirty canonical repository."
    Remove-Item -LiteralPath (Join-Path $frontendRoot "dirty-sync.txt")

    $frontendSeed = Join-Path $fixtureRoot "seed-frontend"
    Set-Content -LiteralPath (Join-Path $frontendSeed "remote.txt") -Value "remote" -Encoding UTF8
    [void](Invoke-Git -Root $frontendSeed -Arguments @("add", "remote.txt"))
    [void](Invoke-Git -Root $frontendSeed -Arguments @("commit", "-m", "fixture remote advance"))
    [void](Invoke-Git -Root $frontendSeed -Arguments @("push", "origin", "main"))

    $syncOutput = @(& $scriptUnderTest `
        -Action Sync `
        -Repository both `
        -WorkspaceRoot $fixtureRoot)
    Assert-True (@($syncOutput -match "SESSION_CANONICAL_SYNCED").Count -gt 0) "Sync did not update canonical repositories."
    $localSha = @(Invoke-Git -Root $frontendRoot -Arguments @("rev-parse", "HEAD"))[0]
    $remoteSha = @(Invoke-Git -Root $frontendRoot -Arguments @("rev-parse", "origin/main"))[0]
    Assert-True ($localSha -eq $remoteSha) "Canonical frontend is not exact origin/main after sync."

    $inspectOutput = @(& $scriptUnderTest `
        -Action Inspect `
        -Repository both `
        -WorkspaceRoot $fixtureRoot `
        -SkipFetch)
    Assert-True (@($inspectOutput -match "SESSION_WORKTREE_SUMMARY").Count -gt 0) "Inspect summary is missing."
    Write-Output "SESSION_WORKTREE_CONTRACT_PASS"
} finally {
    $resolvedFixture = [IO.Path]::GetFullPath($fixtureRoot)
    if (
        $resolvedFixture.StartsWith($tempBase, [StringComparison]::OrdinalIgnoreCase) -and
        (Split-Path -Leaf $resolvedFixture) -like "academy-session-contract-*" -and
        (Test-Path -LiteralPath $resolvedFixture)
    ) {
        Remove-Item -LiteralPath $resolvedFixture -Recurse -Force
    }
}
