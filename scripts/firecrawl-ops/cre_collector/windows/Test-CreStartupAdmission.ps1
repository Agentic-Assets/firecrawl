<# Offline tests of the actual startup function; no real Docker, telemetry, WSL or API. #>
[CmdletBinding()]
param([string]$ProofDirectory)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$text = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'Invoke-CreGuardedTier.ps1'))
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseInput($text, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'Launcher must parse.' }
$node = @($ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq 'Wait-CreStartupAdmission'}, $true))
if ($node.Count -ne 1) { throw 'Expected actual startup admission function.' }
# Replace only its monotonic clock with a deterministic clock advanced by the
# fake API, telemetry and audit below. All admission decisions are shipped code.
$functionText = $node[0].Extent.Text.Replace('[Diagnostics.Stopwatch]::StartNew()', '$script:clock')
. ([scriptblock]::Create($functionText))
$script:checks = 0
function Assert-True($value, [string]$message) { if (-not $value) { throw $message }; $script:checks++ }
function Advance([double]$seconds) {
    $script:clock.Elapsed.TotalSeconds += $seconds
    $script:clock.Elapsed.TotalMilliseconds = $script:clock.Elapsed.TotalSeconds * 1000
}
function Wait-CreLocalApi {
    param([double]$BudgetSeconds)
    $script:budgets += $BudgetSeconds
    $step = $script:api[[Math]::Min($script:apiIndex, $script:api.Count - 1)]
    $script:apiIndex++
    Advance $step.Seconds
    return [ordered]@{ready=$step.Ready; receivedHttpResponse=$step.Ready; attempts=1; scope='synthetic'}
}
function Request-CreDockerDesktopStart { throw 'Docker must not start without a whole second of budget.' }
function Get-CreAdmission {
    $step = $script:samples[[Math]::Min($script:sampleIndex, $script:samples.Count - 1)]
    $script:sampleIndex++
    Advance $step.Seconds
    if ($step.ContainsKey('Error')) { throw $step.Error }
    return [ordered]@{admitted=($step.Reason -ceq 'admitted'); admissionReason=$step.Reason; observedAt=[DateTime]::UtcNow.ToString('o'); scope='synthetic'}
}
function Write-CreAudit {
    param($Path, $Record)
    if ($script:writeFails) { throw 'Synthetic audit publication failure.' }
    Advance $script:auditSeconds
}
function Reset-Case {
    $script:clock = [pscustomobject]@{Elapsed=[pscustomobject]@{TotalSeconds=0.0;TotalMilliseconds=0.0}}
    $script:clock | Add-Member ScriptMethod Stop {}
    $script:api = @(@{Ready=$true;Seconds=0.1})
    $script:samples = @(@{Reason='admitted';Seconds=2})
    $script:apiIndex=0; $script:sampleIndex=0; $script:budgets=@(); $script:writeFails=$false; $script:auditSeconds=0
    $script:record=[ordered]@{status='admission_pending';dispatch='not_attempted'}
}
Reset-Case
Assert-True (Wait-CreStartupAdmission $record 'unused') 'Ready API and healthy memory must admit.'
Assert-True ($sampleIndex -eq 1 -and $apiIndex -eq 1 -and $record.admitted) 'Admission requires one fresh memory observation after readiness.'
Assert-True ($record.startupAdmission.initialAdmission.admissionReason -ceq 'admitted') 'Audit must retain the admission observation.'
Assert-True (([DateTimeOffset]::Parse($record.startupAdmission.deadlineAt) - [DateTimeOffset]::Parse($record.startupAdmission.startedAt)).TotalSeconds -eq 90) 'Audit must expose the same finite startup deadline.'
Reset-Case
$script:api=@(@{Ready=$true;Seconds=70})
Assert-True (Wait-CreStartupAdmission $record 'unused') 'API recovering within shared budget may admit after fresh memory.'
Assert-True ($clock.Elapsed.TotalSeconds -lt 90 -and $sampleIndex -eq 1) 'API delay consumes shared budget.'
Reset-Case
$script:auditSeconds=89.8
$script:api=@(@{Ready=$false;Seconds=0.2})
Assert-True (-not (Wait-CreStartupAdmission $record 'unused' -RecoverDocker)) 'An unavailable API cannot admit with a fractional startup budget.'
Assert-True ($apiIndex -eq 1 -and $sampleIndex -eq 0 -and $budgets[0] -ge 0.1 -and $budgets[0] -lt 0.201) 'The short probe must use the fractional time left.'
Reset-Case
$script:api=@(@{Ready=$false;Seconds=90})
Assert-True (-not (Wait-CreStartupAdmission $record 'unused')) 'Persistent unavailable API must refuse.'
Assert-True ($sampleIndex -eq 0) 'No telemetry after failed readiness.'
Reset-Case
$script:auditSeconds=89.95
Assert-True (-not (Wait-CreStartupAdmission $record 'unused' -RecoverDocker)) 'A remaining budget below the probe minimum must refuse.'
Assert-True ($apiIndex -eq 0 -and $sampleIndex -eq 0) 'No network or telemetry work starts below the probe minimum.'
Reset-Case
$script:api=@(@{Ready=$true;Seconds=84})
$script:samples=@(@{Reason='admitted';Seconds=7})
Assert-True (-not (Wait-CreStartupAdmission $record 'unused')) 'A safe sample cannot admit after deadline.'
Assert-True ($record.status -ceq 'startup_admission_deadline_no_dispatch') 'Expired final sample retains no-dispatch reason.'
Reset-Case
$script:samples=@(@{Reason='memory_pressure';Seconds=2})
Assert-True (-not (Wait-CreStartupAdmission $record 'unused')) 'Low RAM remains an immediate refusal.'
Assert-True ($sampleIndex -eq 1 -and $apiIndex -eq 1 -and $record.status -ceq 'admission_refused') 'Low RAM never enters retry loop.'
foreach ($failure in @('invalid memory status','missing memory')) {
    Reset-Case
    $script:samples=@(@{Error=$failure;Seconds=2})
    $refused=$false
    try { [void](Wait-CreStartupAdmission $record 'unused') } catch { $refused=$true }
    Assert-True ($refused -and $sampleIndex -eq 1 -and $apiIndex -eq 1) ('Telemetry error must not retry: '+$failure)
}
Reset-Case
$script:writeFails=$true
$refused=$false
try { [void](Wait-CreStartupAdmission $record 'unused') } catch { $refused=$true }
Assert-True ($refused -and $apiIndex -eq 0 -and $sampleIndex -eq 0) 'Audit failure stops before readiness and dispatch.'
Write-Output ("Startup admission: PASS ({0} assertions; no Docker, telemetry, WSL, API or DB calls)" -f $script:checks)
