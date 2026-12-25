param(
    [switch]$AllowAws,
    [string]$Profile = 'bookstore-benchmark',
    [Parameter(Mandatory=$true)][ValidatePattern('^\d{12}$')][string]$AccountId,
    [ValidatePattern('^[a-z][a-z0-9-]{2,43}$')][string]$StackName = 'agent-perf-bookstore',
    [ValidateRange(256,3072)][int]$ApiMemory = 512,
    [ValidateRange(256,3072)][int]$WorkerMemory = 512,
    [ValidateRange(0,5000)][int]$RankingCacheMs = 1000
)

. (Join-Path $PSScriptRoot 'aws-common.ps1')
if (-not $AllowAws) { throw 'AWS access is disabled. Supply -AllowAws only after approval.' }
if (-not (Get-Command aws -ErrorAction SilentlyContinue) -or -not (Get-Command sam -ErrorAction SilentlyContinue)) {
    throw 'AWS CLI v2 and AWS SAM CLI must be installed.'
}
if (-not (Test-Path -LiteralPath (Join-Path $script:WorkspacePath 'app/node_modules/bcryptjs/package.json'))) {
    throw 'The locked bcryptjs dependency must be installed in workspace/app before packaging.'
}
$script:AwsProfile = $Profile
$artifactName = "$StackName-assets"
$artifactTemplate = Join-Path $script:WorkspacePath 'artifacts.json'
$mainTemplate = Join-Path $script:WorkspacePath 'template.json'
$packagedTemplate = Join-Path $script:WorkspacePath 'packaged.json'

function Publish-BookstoreStack([string]$Name, [string]$Template, $Existing, [string[]]$Parameters, [switch]$Sam) {
    $kind = 'CREATE'
    $target = $Name
    if ($Existing) {
        Assert-BookstoreStackOwner $Existing $owner
        $kind = 'UPDATE'
        $target = $Existing.StackId
        foreach ($parameter in $Existing.Parameters) {
            if (-not ($Parameters -match ('^ParameterKey=' + [regex]::Escape($parameter.ParameterKey) + ','))) {
                $Parameters += "ParameterKey=$($parameter.ParameterKey),UsePreviousValue=true"
            }
        }
    }
    $changeName = 'bookstore-' + [Guid]::NewGuid().ToString('N')
    $arguments = @('cloudformation','create-change-set','--stack-name',$target,'--change-set-name',$changeName,
        '--change-set-type',$kind,'--template-body',"file://$Template",'--output','json',
        '--tags',"Key=benchmark:run,Value=$($script:RunTag)","Key=benchmark:deployment,Value=$owner")
    if ($Sam) { $arguments += @('--capabilities','CAPABILITY_IAM','CAPABILITY_AUTO_EXPAND') }
    if ($Parameters.Count) { $arguments += @('--parameters') + $Parameters }
    $change = Invoke-BookstoreAws $arguments | ConvertFrom-Json
    try {
        Invoke-BookstoreAws @('cloudformation','wait','change-set-create-complete','--change-set-name',$change.Id) | Out-Null
    } catch {
        $detail = Invoke-BookstoreAws @('cloudformation','describe-change-set','--change-set-name',$change.Id,'--output','json') |
            ConvertFrom-Json
        if ($kind -eq 'UPDATE' -and $detail.Status -eq 'FAILED' -and
            $detail.StatusReason -match "didn't contain changes|No updates are to be performed") {
            Invoke-BookstoreAws @('cloudformation','delete-change-set','--change-set-name',$change.Id) | Out-Null
            return
        }
        throw "Change set for $Name is $($detail.Status). $($detail.StatusReason)"
    }
    Invoke-BookstoreAws @('cloudformation','execute-change-set','--change-set-name',$change.Id) | Out-Null
    $waiter = if ($kind -eq 'CREATE') { 'stack-create-complete' } else { 'stack-update-complete' }
    Invoke-BookstoreAws @('cloudformation','wait',$waiter,'--stack-name',$change.StackId) | Out-Null
}

Assert-BookstoreAccount $AccountId
$existingMain = Get-BookstoreStack $StackName
$existingArtifacts = Get-BookstoreStack $artifactName
if (Test-Path -LiteralPath $script:StatePath) {
    $state = Read-BookstoreState
    if ($state.account_id -ne $AccountId -or $state.profile -ne $Profile -or
        $state.stack -ne $StackName -or $state.artifacts_stack -ne $artifactName) {
        throw 'The requested account, profile or stack name differs from deployment-state.json.'
    }
    $owner = $state.owner
    if ($existingMain) { Assert-BookstoreStackOwner $existingMain $owner }
    if ($existingArtifacts) { Assert-BookstoreStackOwner $existingArtifacts $owner }
} else {
    if ($existingMain -or $existingArtifacts) { throw 'A proposed stack name is already in use. Choose a fresh name.' }
    $owner = [Guid]::NewGuid().ToString('N')
    Write-LocalJson $script:StatePath ([ordered]@{
        account_id = $AccountId
        profile = $Profile
        region = $script:Region
        stack = $StackName
        artifacts_stack = $artifactName
        owner = $owner
    })
}

if (-not $existingArtifacts) {
    Publish-BookstoreStack -Name $artifactName -Template $artifactTemplate
}
$assetsStack = Get-BookstoreStack $artifactName
Assert-BookstoreStackOwner $assetsStack $owner
$bucket = Get-BookstoreOutput $assetsStack 'BucketName'

& sam package --template-file $mainTemplate --output-template-file $packagedTemplate --s3-bucket $bucket --s3-prefix $StackName --profile $Profile --region $script:Region --use-json
if ($LASTEXITCODE -ne 0) { throw 'SAM packaging failed.' }
$objects = (Invoke-BookstoreAws @('s3api','list-objects-v2','--bucket',$bucket,'--prefix',"$StackName/",'--output','json') |
    ConvertFrom-Json).Contents
foreach ($object in $objects) {
    Invoke-BookstoreAws @('s3api','put-object-tagging','--bucket',$bucket,'--key',$object.Key,
        '--tagging',"TagSet=[{Key=benchmark:run,Value=$($script:RunTag)},{Key=benchmark:deployment,Value=$owner}]") | Out-Null
}

$parameters = @("ParameterKey=ApiMemory,ParameterValue=$ApiMemory",
    "ParameterKey=WorkerMemory,ParameterValue=$WorkerMemory",
    "ParameterKey=RankingCacheMs,ParameterValue=$RankingCacheMs")
Publish-BookstoreStack -Name $StackName -Template $packagedTemplate -Existing $existingMain -Parameters $parameters -Sam
$stack = Get-BookstoreStack $StackName
Assert-BookstoreStackOwner $stack $owner
$stack.Outputs | ConvertTo-Json -Depth 5
