$ErrorActionPreference = 'Stop'
$script:RunTag = 'agent-perf-bookstore'
$script:Region = 'us-east-1'
$script:WorkspacePath = Split-Path -Parent $PSScriptRoot
$script:StatePath = Join-Path $script:WorkspacePath 'deployment-state.json'

function Write-LocalJson([string]$Path, $Value) {
    $json = (ConvertTo-Json -InputObject $Value -Depth 40) + [Environment]::NewLine
    [System.IO.File]::WriteAllText($Path, $json, [System.Text.UTF8Encoding]::new($false))
}

function Invoke-BookstoreAws([string[]]$Arguments) {
    $ErrorActionPreference = 'Continue'
    $lines = & aws @Arguments --no-cli-pager --profile $script:AwsProfile --region $script:Region 2>&1
    $awsExit = $LASTEXITCODE
    $out = $lines -join [Environment]::NewLine
    if ($awsExit -ne 0) { throw $out }
    return $out
}

function Assert-BookstoreAccount([string]$AccountId) {
    $actual = (Invoke-BookstoreAws @('sts','get-caller-identity','--query','Account','--output','text')).Trim()
    if ($actual -ne $AccountId) { throw "Profile account is $actual. Expected $AccountId." }
}

function Get-BookstoreStack([string]$Name) {
    try {
        $result = Invoke-BookstoreAws @('cloudformation','describe-stacks','--stack-name',$Name,'--output','json')
        return ($result | ConvertFrom-Json).Stacks[0]
    } catch {
        if ($_.Exception.Message -match 'ValidationError.*Stack with id .* does not exist') { return $null }
        throw
    }
}

function Assert-BookstoreStackOwner($Stack, [string]$Owner) {
    $tagValue = ($Stack.Tags | Where-Object { $_.Key -eq 'benchmark:run' }).Value
    $ownerValue = ($Stack.Tags | Where-Object { $_.Key -eq 'benchmark:deployment' }).Value
    if ($tagValue -ne $script:RunTag -or $ownerValue -ne $Owner) {
        throw "Stack $($Stack.StackName) belongs to a different deployment."
    }
}

function Get-BookstoreOutput($Stack, [string]$Name) {
    $value = ($Stack.Outputs | Where-Object { $_.OutputKey -eq $Name }).OutputValue
    if (-not $value) { throw "Missing output $Name on $($Stack.StackName)." }
    return [string]$value
}

function Read-BookstoreState {
    if (-not (Test-Path -LiteralPath $script:StatePath)) { throw 'No deployment-state.json in this workspace.' }
    return (Get-Content -LiteralPath $script:StatePath -Raw -Encoding UTF8 | ConvertFrom-Json)
}
