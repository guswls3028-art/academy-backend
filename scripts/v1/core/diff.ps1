# Drift: structure comparison. SSOT expected vs actual. Used by -Plan and deploy.
# AWS/Cloudflare credentials are supplied by the caller through the intended profile or process environment; this script does not load backend/.env.
# Existence = same Describe as Evidence; filter by resource name for correct detection.
$ErrorActionPreference = "Stop"

function Get-ExpectedApiImageUriForDrift {
    if (-not $script:EcrApiRepo -or -not $script:AccountId -or -not $script:Region) { return "" }

    if ($script:EcrImmutableTagRequired -and $script:EcrUseLatestTag) {
        throw "Invalid ECR policy: immutableTagRequired=true cannot use :latest for API drift comparison."
    }

    if ($script:EcrImmutableTagRequired) {
        $releaseImage = Get-ReleaseManifestImage -RepoName $script:EcrApiRepo
        $resolved = Invoke-AwsJson @("ecr", "describe-images", "--repository-name", $script:EcrApiRepo, "--image-ids", "imageDigest=$($releaseImage.Digest)", "--region", $script:Region, "--output", "json") 2>$null
        if (-not $resolved -or -not $resolved.imageDetails -or [string]@($resolved.imageDetails)[0].imageDigest -ne $releaseImage.Digest) { return "" }
        return "$($script:AccountId).dkr.ecr.$($script:Region).amazonaws.com/$($script:EcrApiRepo)@$($releaseImage.Digest)"
    }

    if ($script:EcrUseLatestTag) {
        return "$($script:AccountId).dkr.ecr.$($script:Region).amazonaws.com/$($script:EcrApiRepo):latest"
    }

    $list = Invoke-AwsJson @("ecr", "describe-images", "--repository-name", $script:EcrApiRepo, "--region", $script:Region, "--output", "json") 2>$null
    if (-not $list -or -not $list.imageDetails -or $list.imageDetails.Count -eq 0) { return "" }
    $nonLatest = @($list.imageDetails | Where-Object { $_.imageTags -and ($_.imageTags | Where-Object { $_ -ne "latest" }) } | ForEach-Object {
        $tag = ($_.imageTags | Where-Object { $_ -ne "latest" } | Select-Object -First 1)
        if ($tag) { [PSCustomObject]@{ Tag = $tag; Pushed = $_.imagePushedAt } }
    } | Where-Object { $_ })
    if ($nonLatest.Count -gt 0) {
        $latest = $nonLatest | Sort-Object { $_.Pushed } -Descending | Select-Object -First 1
        return "$($script:AccountId).dkr.ecr.$($script:Region).amazonaws.com/$($script:EcrApiRepo):$($latest.Tag)"
    }
    return ""
}

function ConvertFrom-LaunchTemplateUserData {
    param([string]$UserData)
    if (-not $UserData) { return "" }
    try {
        return [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($UserData))
    } catch {
        return ""
    }
}

function Test-GeneratedApiUserDataMatchesSSOT {
    param([string]$ActualUserData)
    $raw = ConvertFrom-LaunchTemplateUserData -UserData $ActualUserData
    if (-not $raw) { return $false }

    $expectedImage = Get-ExpectedApiImageUriForDrift
    if (-not $expectedImage) { return $false }

    return (
        $raw.Contains($expectedImage) -and
        $raw.Contains("export AWS_REGION=`"$($script:Region)`"") -and
        $raw.Contains("aws ssm get-parameter --name `"$($script:SsmApiEnv)`"") -and
        $raw.Contains("--name academy-api") -and
        $raw.Contains("-p 8000:8000")
    )
}

function Add-UnexpectedBatchResourceRows {
    param(
        [System.Collections.ArrayList]$Rows,
        [string]$ResourceType,
        [array]$ActualNames,
        [array]$ExpectedNames,
        [scriptblock]$ActualLabel
    )

    foreach ($name in @($ActualNames | Where-Object { $_ })) {
        if ($name -notlike "academy-*") { continue }
        if ($ExpectedNames -ccontains $name) { continue }

        $actual = & $ActualLabel $name
        [void]$Rows.Add([PSCustomObject]@{
            ResourceType = $ResourceType
            Name = $name
            Expected = "not in SSOT"
            Actual = $actual
            Action = "Review"
        })
    }
}

function ConvertTo-SortedCsv {
    param([array]$Items)
    return (@($Items | Where-Object { $_ } | Sort-Object) -join ",")
}

function Get-ExpectedBatchCESpec {
    param([string]$Name)
    if ($Name -eq $script:VideoCEName) {
        return [PSCustomObject]@{
            Type = $(if ($script:VideoUseSpot) { "SPOT" } else { "EC2" })
            Allocation = "BEST_FIT_PROGRESSIVE"
            Max = [int]$script:VideoCEMaxvCpus
            Types = ConvertTo-SortedCsv -Items $script:VideoCEInstanceTypes
        }
    }
    if ($Name -eq $script:OpsCEName) {
        return [PSCustomObject]@{
            Type = "EC2"
            Allocation = "BEST_FIT_PROGRESSIVE"
            Max = [int]$script:OpsCEMaxvCpus
            Types = ConvertTo-SortedCsv -Items @($script:OpsCEInstanceType)
        }
    }
    return $null
}

function Get-ActualBatchCESpec {
    param($ComputeEnvironment)
    $res = $ComputeEnvironment.computeResources
    return [PSCustomObject]@{
        Type = if ($res -and $res.PSObject.Properties["type"]) { "$($res.type)" } else { "" }
        Allocation = if ($res -and $res.PSObject.Properties["allocationStrategy"]) { "$($res.allocationStrategy)" } else { "" }
        Max = if ($res -and $res.maxvCpus) { [int]$res.maxvCpus } else { 0 }
        Types = if ($res -and $res.instanceTypes) { ConvertTo-SortedCsv -Items $res.instanceTypes } else { "" }
    }
}

function Format-BatchCESpec {
    param($Status, $State, $Spec)
    return "$Status/$State type=$($Spec.Type) allocation=$($Spec.Allocation) max=$($Spec.Max) types=$($Spec.Types)"
}

function Normalize-EventBridgeRuleState {
    param([string]$State)
    if ($State -eq "DISABLED") { return "DISABLED" }
    return "ENABLED"
}

function Get-ExpectedEventBridgeRuleSpec {
    param([string]$Name)
    $expected = @{
        $script:EventBridgeReconcileRule = @{ Schedule = $script:EventBridgeReconcileSchedule; State = (Normalize-EventBridgeRuleState $script:EventBridgeReconcileState) }
        $script:EventBridgeScanStuckRule = @{ Schedule = $script:EventBridgeScanStuckSchedule; State = (Normalize-EventBridgeRuleState $script:EventBridgeScanStuckState) }
        $script:EventBridgeEnqueueUploadedRule = @{ Schedule = $script:EventBridgeEnqueueUploadedSchedule; State = (Normalize-EventBridgeRuleState $script:EventBridgeEnqueueUploadedState) }
        $script:EventBridgeDetectStuckRule = @{ Schedule = $script:EventBridgeDetectStuckSchedule; State = (Normalize-EventBridgeRuleState $script:EventBridgeDetectStuckState) }
        $script:EventBridgeRecoverDeadRule = @{ Schedule = $script:EventBridgeRecoverDeadSchedule; State = (Normalize-EventBridgeRuleState $script:EventBridgeRecoverDeadState) }
        $script:EventBridgePurgeRawRule = @{ Schedule = $script:EventBridgePurgeRawSchedule; State = (Normalize-EventBridgeRuleState $script:EventBridgePurgeRawState) }
        $script:EventBridgeCleanupOrphanRule = @{ Schedule = $script:EventBridgeCleanupOrphanSchedule; State = (Normalize-EventBridgeRuleState $script:EventBridgeCleanupOrphanState) }
    }
    if (-not $expected.ContainsKey($Name)) { return $null }
    $spec = $expected[$Name]
    return [PSCustomObject]@{ Schedule = $spec.Schedule; State = $spec.State }
}

function Format-EventBridgeRuleSpec {
    param($Spec)
    return "schedule=$($Spec.Schedule) state=$($Spec.State)"
}

function Get-ExpectedApiSecurityGroupForDrift {
    if ($script:ApiSecurityGroupId) { return ($script:ApiSecurityGroupId -split '#')[0].Trim() }
    if ($script:SecurityGroupApp) { return ($script:SecurityGroupApp -split '#')[0].Trim() }
    if (-not $script:SgAppName) { return "" }

    $args = @("ec2", "describe-security-groups", "--filters", "Name=group-name,Values=$($script:SgAppName)")
    if ($script:VpcId) { $args += "Name=vpc-id,Values=$($script:VpcId)" }
    $args += @("--region", $script:Region, "--output", "json")
    try {
        $sg = Invoke-AwsJson $args
        if ($sg -and $sg.SecurityGroups -and $sg.SecurityGroups.Count -gt 0) {
            return $sg.SecurityGroups[0].GroupId
        }
    } catch { }
    return ""
}

function Test-CompleteBatchInventory {
    param($Response, [string]$Collection, [string]$NameField)
    # Invoke-AwsJson returns null on unsuccessful reads. Neither failure, a
    # partial page nor malformed entries can prove decommissioning.
    if (-not $Response -or $Response.nextToken -or $Response.$Collection -isnot [array]) { return $false }
    foreach ($entry in $Response.$Collection) {
        if ($entry.$NameField -isnot [string] -or [string]::IsNullOrWhiteSpace($entry.$NameField)) { return $false }
    }
    return $true
}

function Get-DevelopmentBatchDriftRow {
    param($Pair, [string]$ResourceType, [string]$Name, [object[]]$Resources)
    $actual = "missing"
    if ($Resources.Count -gt 1) {
        $actual = "duplicate ($($Resources.Count))"
    } elseif ($Resources.Count -eq 1) {
        $resource = $Resources[0]
        $actual = "$($resource.status)/$($resource.state)"
        if ($Pair.Section -eq "jswReviewVideoDevelopment") {
            $expectedTags = @{Project="academy"; Environment="development"; ManagedBy=$Pair.Spec["managedBy"]; Tenant=$Pair.Spec["tenant"]}
            foreach ($key in $expectedTags.Keys) {
                if ($resource.tags.PSObject.Properties.Name -cnotcontains $key -or $resource.tags.$key -cne $expectedTags[$key]) {
                    $actual += "; ownership tags differ"
                    break
                }
            }
            $prefix = "arn:aws:batch:$($script:Region):$($script:AccountId)"
            $ceArn = "${prefix}:compute-environment/$($Pair.ComputeEnvironmentName)"
            if ($ResourceType -eq "Batch CE") {
                if ($resource.computeEnvironmentArn -cne $ceArn -or $resource.type -cne "MANAGED" -or $resource.computeResources.type -cne "FARGATE") {
                    $actual += "; expected owned MANAGED FARGATE environment"
                }
            } elseif ($ResourceType -eq "Batch Queue") {
                if ($resource.jobQueueArn -cne "${prefix}:job-queue/$($Pair.QueueName)") {
                    $actual += "; queue ARN differs"
                }
                $bindings = @($resource.computeEnvironmentOrder)
                if ($bindings.Count -ne 1 -or $bindings[0].computeEnvironment -cne $ceArn -or $bindings[0].order -ne 1) {
                    $actual += "; compute environment binding differs"
                }
            }
        }
    }
    [PSCustomObject]@{
        ResourceType = $ResourceType; Name = $Name; Expected = "VALID/ENABLED (development owner)"
        Actual = $actual; Action = $(if ($actual -ceq "VALID/ENABLED") { "NoOp" } else { "Review" })
    }
}

function Get-StructuralDrift {
    $R = $script:Region
    $rows = [System.Collections.ArrayList]::new()
    # Observe the separately owned development codec runtime without enrolling
    # it in production convergence or inferring resources from a name prefix.
    $inventory = @(Get-DevelopmentBatchInventory)
    foreach ($pair in $inventory | Where-Object { -not $_.Declared }) {
        [void]$rows.Add([PSCustomObject]@{ ResourceType = "Development Batch configuration"; Name = $pair.Section; Expected = "explicit owned CE and queue"; Actual = "missing or invalid declaration"; Action = "Review" })
    }
    $development = @($inventory | Where-Object Declared)
    $expectedCEs = @($script:SSOT_CE) + @($development | ForEach-Object ComputeEnvironmentName)
    $expectedQueues = @($script:SSOT_Queue) + @($development | ForEach-Object QueueName)
    Write-Host "`n  [DRIFT-DEBUG] --- ExpectedName vs ActualNames from AWS ---" -ForegroundColor DarkGray

    # Batch CE: full list describe-compute-environments, then filter by computeEnvironmentName
    $ceResult = Invoke-AwsJson @("batch", "describe-compute-environments", "--region", $R, "--output", "json")
    $ceArr = if ($ceResult -and $ceResult.PSObject.Properties['computeEnvironments']) { @($ceResult.computeEnvironments) } else { @() }
    $allCeNames = @($ceArr | ForEach-Object { $_.computeEnvironmentName } | Where-Object { $_ })
    Write-Host "  [DRIFT-DEBUG] Batch CE ActualNames from AWS: ($($allCeNames -join ', '))" -ForegroundColor DarkGray
    foreach ($ceName in $script:SSOT_CE) {
        Write-Host "  [DRIFT-DEBUG] Batch CE ExpectedName: $ceName" -ForegroundColor DarkGray
        $matched = $ceArr | Where-Object { $_.computeEnvironmentName -eq $ceName }
        if (-not $matched -or @($matched).Count -eq 0) {
            [void]$rows.Add([PSCustomObject]@{ ResourceType = "Batch CE"; Name = $ceName; Expected = "exists"; Actual = "missing"; Action = "Create" })
            continue
        }
        $ce = @($matched)[0]
        $status = $ce.status
        $state = $ce.state
        if ($status -eq "INVALID") {
            [void]$rows.Add([PSCustomObject]@{ ResourceType = "Batch CE"; Name = $ceName; Expected = "VALID"; Actual = "INVALID"; Action = "Recreate" })
            continue
        }
        $expectedSpec = Get-ExpectedBatchCESpec -Name $ceName
        if ($expectedSpec) {
            $actualSpec = Get-ActualBatchCESpec -ComputeEnvironment $ce
            $specDrift = (
                $state -ne "ENABLED" -or
                $status -ne "VALID" -or
                $actualSpec.Type -ne $expectedSpec.Type -or
                $actualSpec.Allocation -ne $expectedSpec.Allocation -or
                $actualSpec.Max -ne $expectedSpec.Max -or
                $actualSpec.Types -ne $expectedSpec.Types
            )
            if ($specDrift) {
                [void]$rows.Add([PSCustomObject]@{
                    ResourceType = "Batch CE"
                    Name = $ceName
                    Expected = (Format-BatchCESpec -Status "VALID" -State "ENABLED" -Spec $expectedSpec)
                    Actual = (Format-BatchCESpec -Status $status -State $state -Spec $actualSpec)
                    Action = "Update"
                })
            } else {
                [void]$rows.Add([PSCustomObject]@{
                    ResourceType = "Batch CE"
                    Name = $ceName
                    Expected = (Format-BatchCESpec -Status "VALID" -State "ENABLED" -Spec $expectedSpec)
                    Actual = (Format-BatchCESpec -Status $status -State $state -Spec $actualSpec)
                    Action = "NoOp"
                })
            }
        } else {
            [void]$rows.Add([PSCustomObject]@{ ResourceType = "Batch CE"; Name = $ceName; Expected = "exists"; Actual = "exists"; Action = "NoOp" })
        }
    }
    Add-UnexpectedBatchResourceRows `
        -Rows $rows `
        -ResourceType "Batch CE" `
        -ActualNames $allCeNames `
        -ExpectedNames $expectedCEs `
        -ActualLabel {
            param($name)
            $ce = $ceArr | Where-Object { $_.computeEnvironmentName -ceq $name } | Select-Object -First 1
            if (-not $ce) { return "exists" }
            return "$($ce.status)/$($ce.state)"
        }

    # Batch Queue: full list describe-job-queues, then filter by jobQueueName
    $qResult = Invoke-AwsJson @("batch", "describe-job-queues", "--region", $R, "--output", "json")
    $qArr = if ($qResult -and $qResult.PSObject.Properties['jobQueues']) { @($qResult.jobQueues) } else { @() }
    $allQueueNames = @($qArr | ForEach-Object { $_.jobQueueName } | Where-Object { $_ })
    Write-Host "  [DRIFT-DEBUG] Batch Queue ActualNames from AWS: ($($allQueueNames -join ', '))" -ForegroundColor DarkGray
    $completeBatchRead = (Test-CompleteBatchInventory $ceResult "computeEnvironments" "computeEnvironmentName") -and
        (Test-CompleteBatchInventory $qResult "jobQueues" "jobQueueName")
    foreach ($pair in $development) {
        $ownedCE = @($ceArr | Where-Object { $_.computeEnvironmentName -ceq $pair.ComputeEnvironmentName })
        $ownedQueue = @($qArr | Where-Object { $_.jobQueueName -ceq $pair.QueueName })
        $ceRow = Get-DevelopmentBatchDriftRow $pair "Batch CE" $pair.ComputeEnvironmentName $ownedCE
        $queueRow = Get-DevelopmentBatchDriftRow $pair "Batch Queue" $pair.QueueName $ownedQueue
        if ($pair.Retiring) {
            # Preserve both rows for verify.ps1 and never repair or delete development resources.
            foreach ($row in @($ceRow, $queueRow)) {
                $row.Expected = "owned healthy pair or both absent"
                if (-not $completeBatchRead) {
                    $row.Actual += "; incomplete Batch inventory"
                    $row.Action = "Review"
                } elseif (-not $ownedCE.Count -and -not $ownedQueue.Count) {
                    $row.Actual = "both absent (verified)"
                    $row.Action = "NoOp"
                } elseif (-not $ownedCE.Count -or -not $ownedQueue.Count) {
                    $row.Actual += "; partial development pair"
                    $row.Action = "Review"
                }
            }
        }
        [void]$rows.Add($ceRow)
        [void]$rows.Add($queueRow)
    }
    foreach ($qName in $script:SSOT_Queue) {
        Write-Host "  [DRIFT-DEBUG] Batch Queue ExpectedName: $qName" -ForegroundColor DarkGray
        $matched = $qArr | Where-Object { $_.jobQueueName -eq $qName }
        if (-not $matched -or @($matched).Count -eq 0) {
            [void]$rows.Add([PSCustomObject]@{ ResourceType = "Batch Queue"; Name = $qName; Expected = "exists"; Actual = "missing"; Action = "Create" })
        } else {
            $q = @($matched)[0]
            $queueStatus = "$($q.status)"
            $queueState = "$($q.state)"
            $queueAction = if ($queueStatus -eq "VALID" -and $queueState -eq "ENABLED") { "NoOp" } else { "Update" }
            [void]$rows.Add([PSCustomObject]@{
                ResourceType = "Batch Queue"
                Name = $qName
                Expected = "VALID/ENABLED"
                Actual = "$queueStatus/$queueState"
                Action = $queueAction
            })
        }
    }
    Add-UnexpectedBatchResourceRows `
        -Rows $rows `
        -ResourceType "Batch Queue" `
        -ActualNames $allQueueNames `
        -ExpectedNames $expectedQueues `
        -ActualLabel {
            param($name)
            $queue = $qArr | Where-Object { $_.jobQueueName -ceq $name } | Select-Object -First 1
            if (-not $queue) { return "exists" }
            return "$($queue.status)/$($queue.state)"
        }

    # EventBridge: describe-rule; exception => missing, else exists
    foreach ($ruleName in $script:SSOT_EventBridgeRule) {
        Write-Host "  [DRIFT-DEBUG] EventBridge ExpectedName (describe-rule --name): $ruleName" -ForegroundColor DarkGray
        try {
            $rule = Invoke-AwsJson @("events", "describe-rule", "--name", $ruleName, "--region", $R, "--output", "json")
            $actualName = if ($rule -and $rule.PSObject.Properties['Name']) { $rule.Name } else { "(null or no Name)" }
            Write-Host "  [DRIFT-DEBUG] EventBridge ActualName from AWS: $actualName" -ForegroundColor DarkGray
            if (-not $rule) {
                [void]$rows.Add([PSCustomObject]@{ ResourceType = "EventBridge"; Name = $ruleName; Expected = "exists"; Actual = "missing"; Action = "Create" })
            } else {
                $expectedRule = Get-ExpectedEventBridgeRuleSpec -Name $ruleName
                if ($expectedRule) {
                    $actualRule = [PSCustomObject]@{ Schedule = "$($rule.ScheduleExpression)"; State = "$($rule.State)" }
                    $action = if ($actualRule.Schedule -ne $expectedRule.Schedule -or $actualRule.State -ne $expectedRule.State) { "Update" } else { "NoOp" }
                    [void]$rows.Add([PSCustomObject]@{
                        ResourceType = "EventBridge"
                        Name = $ruleName
                        Expected = (Format-EventBridgeRuleSpec -Spec $expectedRule)
                        Actual = (Format-EventBridgeRuleSpec -Spec $actualRule)
                        Action = $action
                    })
                } else {
                    [void]$rows.Add([PSCustomObject]@{ ResourceType = "EventBridge"; Name = $ruleName; Expected = "exists"; Actual = "exists"; Action = "NoOp" })
                }
            }
        } catch {
            Write-Host "  [DRIFT-DEBUG] EventBridge describe-rule threw: $($_.Exception.Message)" -ForegroundColor DarkGray
            [void]$rows.Add([PSCustomObject]@{ ResourceType = "EventBridge"; Name = $ruleName; Expected = "exists"; Actual = "missing"; Action = "Create" })
        }
    }

    # ASG: full list describe-auto-scaling-groups (no name filter), then filter by AutoScalingGroupName
    $asgResult = Invoke-AwsJson @("autoscaling", "describe-auto-scaling-groups", "--region", $R, "--output", "json")
    $asgArr = if ($asgResult -and $asgResult.PSObject.Properties['AutoScalingGroups']) { @($asgResult.AutoScalingGroups) } else { @() }
    $allAsgNames = @($asgArr | ForEach-Object { $_.AutoScalingGroupName } | Where-Object { $_ })
    Write-Host "  [DRIFT-DEBUG] ASG ActualNames from AWS: ($($allAsgNames -join ', '))" -ForegroundColor DarkGray
    $asgExpected = @{
        $script:ApiASGName = @{ Min = $script:ApiASGMinSize; Max = $script:ApiASGMaxSize; Desired = $script:ApiASGDesiredCapacity }
        $script:MessagingASGName = @{ Min = $script:MessagingMinSize; Max = $script:MessagingMaxSize; Desired = $script:MessagingDesiredCapacity }
        $script:AiASGName = @{ Min = $script:AiMinSize; Max = $script:AiMaxSize; Desired = $script:AiDesiredCapacity }
        $script:ToolsASGName = @{ Min = $script:ToolsMinSize; Max = $script:ToolsMaxSize; Desired = $script:ToolsDesiredCapacity }
    }
    foreach ($asgName in $script:SSOT_ASG) {
        Write-Host "  [DRIFT-DEBUG] ASG ExpectedName: $asgName" -ForegroundColor DarkGray
        $matched = $asgArr | Where-Object { $_.AutoScalingGroupName -eq $asgName }
        if (-not $matched -or @($matched).Count -eq 0) {
            [void]$rows.Add([PSCustomObject]@{ ResourceType = "ASG"; Name = $asgName; Expected = "exists"; Actual = "missing"; Action = "Create" })
        } else {
            $a = @($matched)[0]
            $exp = $asgExpected[$asgName]
            $desiredOutOfRange = ($a.DesiredCapacity -lt $exp.Min) -or ($a.DesiredCapacity -gt $exp.Max)
            $capDrift = ($a.MinSize -ne $exp.Min) -or ($a.MaxSize -ne $exp.Max) -or $desiredOutOfRange
            if ($capDrift) {
                [void]$rows.Add([PSCustomObject]@{ ResourceType = "ASG"; Name = $asgName; Expected = "Min=$($exp.Min) Max=$($exp.Max) Desired in range (baseline $($exp.Desired))"; Actual = "Min=$($a.MinSize) Max=$($a.MaxSize) Desired=$($a.DesiredCapacity)"; Action = "Update" })
            } else {
                [void]$rows.Add([PSCustomObject]@{ ResourceType = "ASG"; Name = $asgName; Expected = "exists"; Actual = "exists"; Action = "NoOp" })
            }
        }
    }

    # API Launch Template drift: AMI, SG, UserData, InstanceProfile
    $apiLtName = $script:ApiLaunchTemplateName
    $apiLtR = Invoke-AwsJson @("ec2", "describe-launch-templates", "--launch-template-names", $apiLtName, "--region", $R, "--output", "json")
    if (-not $apiLtR -or -not $apiLtR.LaunchTemplates -or $apiLtR.LaunchTemplates.Count -eq 0) {
        [void]$rows.Add([PSCustomObject]@{ ResourceType = "API LT"; Name = $apiLtName; Expected = "exists"; Actual = "missing"; Action = "Create" })
    } else {
        $apiLtId = $apiLtR.LaunchTemplates[0].LaunchTemplateId
        $apiLtDrift = $false
        $apiAsg = @($asgArr | Where-Object { $_.AutoScalingGroupName -eq $script:ApiASGName })[0]
        $apiLtReference = if ($apiAsg) { $apiAsg.LaunchTemplate } else { $null }
        $apiVersionSelector = if ($script:EcrImmutableTagRequired) { '$Latest' } elseif ($apiLtReference -and $apiLtReference.Version) { [string]$apiLtReference.Version } else { '$Default' }
        if (
            -not $apiLtReference -or
            [string]$apiLtReference.LaunchTemplateId -ne [string]$apiLtId -or
            ($script:EcrImmutableTagRequired -and [string]$apiLtReference.Version -ne '$Latest')
        ) {
            $apiLtDrift = $true
        }
        $apiVerR = Invoke-AwsJson @("ec2", "describe-launch-template-versions", "--launch-template-id", $apiLtId, "--versions", $apiVersionSelector, "--region", $R, "--output", "json")
        if ($apiVerR -and $apiVerR.LaunchTemplateVersions -and $apiVerR.LaunchTemplateVersions.Count -gt 0) {
            $d = $apiVerR.LaunchTemplateVersions[0].LaunchTemplateData
            $actualAmi = if ($d.PSObject.Properties['ImageId']) { $d.ImageId } else { $null }
            $actualSg = $null; if ($d.PSObject.Properties['SecurityGroupIds'] -and $d.SecurityGroupIds -and $d.SecurityGroupIds.Count -gt 0) { $actualSg = $d.SecurityGroupIds[0] }
            $actualProfile = $null; if ($d.PSObject.Properties['IamInstanceProfile'] -and $d.IamInstanceProfile) { $actualProfile = $d.IamInstanceProfile.Name }
            $expectedSg = Get-ExpectedApiSecurityGroupForDrift
            $actualUserData = if ($d.PSObject.Properties['UserData']) { $d.UserData } else { "" }
            $userDataDrift = $false
            if ($script:ApiUserData) {
                $expectedUserData = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($script:ApiUserData))
                $userDataDrift = $actualUserData -ne $expectedUserData
            } else {
                $userDataDrift = -not (Test-GeneratedApiUserDataMatchesSSOT -ActualUserData $actualUserData)
            }
            $apiLtDrift = $apiLtDrift -or ($actualAmi -ne $script:ApiAmiId) -or ($actualSg -ne $expectedSg) -or ($actualProfile -ne $script:ApiInstanceProfile) -or $userDataDrift
        } else {
            $apiLtDrift = $true
        }
        if ($apiLtDrift) {
            [void]$rows.Add([PSCustomObject]@{ ResourceType = "API LT"; Name = $apiLtName; Expected = "AMI/SG/Profile/UserData SSOT"; Actual = "drift"; Action = "NewVersion" })
        } else {
            [void]$rows.Add([PSCustomObject]@{ ResourceType = "API LT"; Name = $apiLtName; Expected = "exists"; Actual = "exists"; Action = "NoOp" })
        }
    }
    return $rows
}

function Show-DriftTable {
    param([System.Collections.ArrayList]$Rows)
    Write-Host "`n=== DRIFT ===" -ForegroundColor Cyan
    Write-Host "| ResourceType | Name | Expected | Actual | Action |"
    Write-Host "|--------------|------|----------|--------|--------|"
    if ($Rows -and $Rows.Count -gt 0) {
        foreach ($row in $Rows) {
            Write-Host "| $($row.ResourceType) | $($row.Name) | $($row.Expected) | $($row.Actual) | $($row.Action) |"
        }
    } else {
        Write-Host "| (none) | - | - | - | NoOp |" -ForegroundColor Green
    }
    Write-Host "=== END DRIFT ===`n"
}
