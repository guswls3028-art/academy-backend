[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Queue,
    [Parameter(Mandatory)][string]$JobDefinition,
    [Parameter(Mandatory)][string]$WorkersEnvParameter,
    [Parameter(Mandatory)][string]$Bucket,
    [Parameter(Mandatory)][string]$ExpectedDatabase,
    [Parameter(Mandatory)][string]$ExpectedUser,
    [Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{40}$')][string]$ReleaseId,
    [Parameter(Mandatory)][long]$CandidateRun,
    [Parameter(Mandatory)][string]$ProductCheckout,
    [string]$Python = 'python'
)
$ErrorActionPreference = 'Stop'
$family = 'academy-v1-development-jsw-review-video'
if ($Queue -cne $family -or $JobDefinition -cnotmatch ('^arn:aws:batch:ap-northeast-2:809466760795:job-definition/' + $family + ':[1-9][0-9]*$') -or
    $WorkersEnvParameter -cne ("/academy/jsw-review/video-env-" + $ReleaseId + ":1") -or
    $Bucket -cne 'academy-development-jsw-review' -or $ExpectedDatabase -cne 'academy_api_development_jsw_review' -or
    $ExpectedUser -cne 'academy_api_development_jsw_review_app' -or (git -C $ProductCheckout rev-parse HEAD) -cne $ReleaseId) {
    throw 'This canary requires the sealed JSW development candidate and its dedicated resources.'
}
& $Python -B -u (Join-Path $PSScriptRoot 'jsw_review/video_jobs.py') canary --run $CandidateRun --product $ProductCheckout --definition $JobDefinition
exit $LASTEXITCODE
