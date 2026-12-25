param([switch]$AllowAws, [switch]$ConfirmDeletion)

. (Join-Path $PSScriptRoot 'aws-common.ps1')
if (-not ($AllowAws -and $ConfirmDeletion)) { throw 'Supply -AllowAws and -ConfirmDeletion after cleanup is authorized.' }
$state = Read-BookstoreState
$script:AwsProfile = $state.profile
Assert-BookstoreAccount $state.account_id
$main = Get-BookstoreStack $state.stack
$assets = Get-BookstoreStack $state.artifacts_stack
if ($main) { Assert-BookstoreStackOwner $main $state.owner }
if ($assets) { Assert-BookstoreStackOwner $assets $state.owner }

function Remove-BookstoreStack([string]$Name) {
    Invoke-BookstoreAws @('cloudformation','delete-stack','--stack-name',$Name) | Out-Null
    Invoke-BookstoreAws @('cloudformation','wait','stack-delete-complete','--stack-name',$Name) | Out-Null
}

if ($main) { Remove-BookstoreStack $main.StackId }
if ($assets) {
    $bucket = ($assets.Outputs | Where-Object { $_.OutputKey -eq 'BucketName' }).OutputValue
    if (-not $bucket) {
        $resources = Invoke-BookstoreAws @('cloudformation','list-stack-resources','--stack-name',$assets.StackId,'--output','json') |
            ConvertFrom-Json
        $bucket = ($resources.StackResourceSummaries | Where-Object {
            $_.LogicalResourceId -eq 'PackageBucket' -and $_.ResourceStatus -ne 'DELETE_COMPLETE'
        }).PhysicalResourceId
    }
    if ($bucket) {
        Invoke-BookstoreAws @('s3','rm',"s3://$bucket",'--recursive','--only-show-errors') | Out-Null
    }
    Remove-BookstoreStack $assets.StackId
}
if ((Get-BookstoreStack $state.stack) -or (Get-BookstoreStack $state.artifacts_stack)) {
    throw 'CloudFormation still reports a stack after cleanup.'
}
Write-Output 'Both bookstore stacks are absent.'
