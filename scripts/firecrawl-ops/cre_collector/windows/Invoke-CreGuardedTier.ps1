<#
.SYNOPSIS
Admit one foreground WSL CRE invocation using whole-Windows load evidence.
.DESCRIPTION
Creates no scheduled task. A series can start Docker Desktop if the local API
is unreachable and Desktop is stopped. -CheckOnly samples Windows without
starting WSL or writing files. Linux owns the durable fence,
deadline and process cleanup. Ending wsl.exe is not proof of Linux settlement.
Series mode performs additive database writes and requires a separate explicit
work budget and acknowledgement; it has no dry-run mode.
#>
[CmdletBinding()]
param(
    [ValidateSet('monitor', 'enrich', 'series')][string]$Tier = 'monitor',
    [ValidatePattern('^[a-z0-9][a-z0-9-]*$')][string]$Source,
    [ValidatePattern('^[a-z0-9][a-z0-9-]*(,[a-z0-9][a-z0-9-]*)*$')][string]$Sources,
    [switch]$Pipeline,
    [switch]$AdmitBaselineHoldAdditively,
    [switch]$AdmitDaumVerifiedSubset,
    [ValidateSet('tenure-only-v1','tenure-and-empty-title-v2')][string]$DaumSubsetPolicy,
    [ValidateRange(1, 4)][int]$SourceWorkers,
    [ValidateRange(1, 6)][int]$Concurrency = 1,
    [ValidateRange(0, 2147483647)][int]$PageCap = 0,
    [ValidateScript({ $value = 0; $_ -match '^\+?[0-9]+$' -and [int]::TryParse($_, [ref]$value) -and $value -gt 0 })][string]$AttemptsPerSource = '3',
    [ValidatePattern('^[a-z0-9][a-z0-9-]*(,[a-z0-9][a-z0-9-]*)*$')][string]$AdmitCurrentInventorySources,
    [ValidatePattern('^[0-9a-f]{40}$')][string]$ExpectedSha,
    [ValidateRange(1, 50)][int]$Batch = 50,
    [ValidateRange(30, 14400)][int]$DeadlineSeconds = 1800,
    [ValidateRange(30, 86400)][int]$WorkDeadlineSeconds,
    [switch]$AcknowledgeDatabaseWrites,
    [ValidateSet('daum-commercial','essex-realty','pyramid-brokerage','interra-realty','faris-lee','fortis-net-lease','unique-properties','kiser-group','pinnacle-rea','cawley-chicago','bradford-allen','hudson-peters','gibson-commercial','leibsohn','nai-hiffman','nai-martens','bull-realty','tri-commercial','berger-commercial','nai-bergman','nai-isaac','trinity-partners','metro-commercial','33-realty','nai-hallmark','nai-plotkin','greysteel','nai-talcor','nai-dominion','mcgraw-commercial')][string]$AdmitCurrentInventorySource,
    [ValidatePattern('^[A-Za-z0-9_.-]+$')][string]$Distro = 'Ubuntu-24.04',
    [ValidatePattern('^[a-z_][a-z0-9_-]*$')][string]$LinuxUser = 'cayman',
    [ValidatePattern('^/[^\r\n]+$')][string]$LinuxRepo = '/home/cayman/code/firecrawl',
    [ValidatePattern('^/[^\r\n]+$')][string]$LinuxEnvFile = '/home/cayman/.config/cre/equire.env',
    [string]$AlertWebhookFile,
    [ValidateSet('Failure', 'StartFinish')][string]$NotificationMode = 'Failure',
    [switch]$Apply,
    [switch]$CheckOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw 'Run this launcher on Windows.' }

# Preserve an explicitly selected V1. New DAUM subset runs use the shared V2 default.
if (-not $PSBoundParameters.ContainsKey('DaumSubsetPolicy')) {
    $DaumSubsetPolicy = if ($AdmitDaumVerifiedSubset) { 'tenure-and-empty-title-v2' } else { 'tenure-only-v1' }
}

# Pure selection validation runs before readiness, telemetry or notification work.
if ($PSBoundParameters.ContainsKey('AttemptsPerSource') -and ($Tier -ne 'series' -or $CheckOnly)) {
    throw '-AttemptsPerSource requires series execution and conflicts with -CheckOnly.'
}
if ($Sources -and ($Source -or -not $Pipeline -or $Tier -ne 'series')) {
    throw '-Sources requires pipeline series and conflicts with -Source.'
}
if ($PSBoundParameters.ContainsKey('Concurrency') -and $Tier -ne 'series') {
    throw '-Concurrency requires series.'
}
if ($PSBoundParameters.ContainsKey('PageCap') -and $Tier -ne 'series') { throw '-PageCap requires series.' }
if ($Pipeline -and $Tier -ne 'series') { throw '-Pipeline requires series.' }
if ($PSBoundParameters.ContainsKey('SourceWorkers') -and -not $Pipeline) {
    throw '-SourceWorkers requires -Pipeline.'
}
$resolvedSourceWorkers = 1
if ($Pipeline) {
    $resolvedSourceWorkers = 2
    if ($PSBoundParameters.ContainsKey('SourceWorkers')) { $resolvedSourceWorkers = $SourceWorkers }
}
$knownSourceKeys = @()
if ($Pipeline) {
$policyForSelection = Get-Content -LiteralPath (Join-Path $PSScriptRoot '../data/cre-source-policy.json') -Raw | ConvertFrom-Json
$knownSourceKeys = @($policyForSelection.PSObject.Properties.Name)
}
$selectedSourceKeys = @()
if ($Sources) {
    $selectedSourceKeys = @($Sources.Split(','))
    if (@($selectedSourceKeys | Sort-Object -Unique).Count -ne $selectedSourceKeys.Count) { throw 'Duplicate source keys.' }
    foreach ($key in $selectedSourceKeys) {
        if ($knownSourceKeys -cnotcontains $key) { throw 'Unknown source key.' }
    }
} elseif ($Source -ceq 'all' -and $Pipeline) { $selectedSourceKeys = $knownSourceKeys }
elseif ($Source) { $selectedSourceKeys = @($Source) }
if ($AdmitCurrentInventorySource -and $AdmitCurrentInventorySources) { throw 'Conflicting admission flags.' }
$selectedAdmissionKeys = @()
if ($AdmitCurrentInventorySources) {
    if (-not $Pipeline) { throw 'Multiple admissions require pipeline mode.' }
    $selectedAdmissionKeys = @($AdmitCurrentInventorySources.Split(','))
} elseif ($AdmitCurrentInventorySource) { $selectedAdmissionKeys = @($AdmitCurrentInventorySource) }
if (@($selectedAdmissionKeys | Sort-Object -Unique).Count -ne $selectedAdmissionKeys.Count) { throw 'Duplicate admission keys.' }
$admissibleKeys = $selectedAdmissionKeys
if ($AdmitCurrentInventorySources) {
$buildoutRows = Get-Content -LiteralPath (Join-Path $PSScriptRoot '../data/cre-buildout-sources.json') -Raw | ConvertFrom-Json
$admissibleKeys = @('interra-realty','essex-realty','pyramid-brokerage') + @($buildoutRows | ForEach-Object { $_[0] })
}
foreach ($key in $selectedAdmissionKeys) {
    if ($Tier -ne 'series' -or $admissibleKeys -cnotcontains $key -or $selectedSourceKeys -cnotcontains $key) {
        throw 'Admission requires an exact selected and supported source key.'
    }
}
if ($DaumSubsetPolicy -cne 'tenure-only-v1' -and -not $AdmitDaumVerifiedSubset) {
    throw '-DaumSubsetPolicy requires -AdmitDaumVerifiedSubset.'
}
if ($AdmitDaumVerifiedSubset -and ($Tier -ne 'series' -or $selectedSourceKeys -cnotcontains 'daum-commercial' -or
    (-not $Pipeline -and $Source -cne 'daum-commercial') -or $selectedAdmissionKeys -ccontains 'daum-commercial' -or $AdmitBaselineHoldAdditively)) {
    throw '-AdmitDaumVerifiedSubset requires selected DAUM series without complete DAUM or baseline-hold admission.'
}
if ($AdmitBaselineHoldAdditively -and ($Tier -ne 'series' -or $Source -cne 'savills' -or $Sources -or $Pipeline -or $selectedAdmissionKeys.Count -ne 0)) {
    throw '-AdmitBaselineHoldAdditively requires a Savills-only serial series without other admissions.'
}
$selectedSourceArgument = if ($Sources) { $Sources } else { $Source }

function Get-CreAvailablePhysicalMemory {
    $memory = New-Object CreWindowsAdmission.Native+MemoryStatus
    $memory.Length = [Runtime.InteropServices.Marshal]::SizeOf($memory)
    if (-not [CreWindowsAdmission.Native]::GlobalMemoryStatusEx([ref]$memory) -or
        $memory.TotalPhysical -eq 0 -or $memory.AvailablePhysical -gt $memory.TotalPhysical) {
        throw 'Whole-Windows memory telemetry is unavailable or invalid.'
    }
    return $memory.AvailablePhysical
}

function Get-CreAdmission {
    if (-not ('CreWindowsAdmission.Native' -as [type])) {
        Add-Type -TypeDefinition @'
    using System;
    using System.Runtime.InteropServices;
    namespace CreWindowsAdmission {
        public static class Native {
            [StructLayout(LayoutKind.Sequential)]
            public struct MemoryStatus {
                public uint Length; public uint Load;
                public ulong TotalPhysical; public ulong AvailablePhysical;
                public ulong TotalPageFile; public ulong AvailablePageFile;
                public ulong TotalVirtual; public ulong AvailableVirtual;
                public ulong AvailableExtendedVirtual;
            }
            [DllImport("kernel32.dll", SetLastError=true)]
            public static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);
        }
    }
'@
    }

    $availablePhysical = Get-CreAvailablePhysicalMemory
    $admitted = $availablePhysical -ge 8GB
    $reason = if (-not $admitted) { 'memory_pressure' } else { 'admitted' }
    return [ordered]@{
        observedAt = [DateTime]::UtcNow.ToString('o')
        scope = 'whole_windows_host_start_time_only'
        cpuTelemetry = 'not_sampled_at_admission'
        availablePhysicalGiB = [Math]::Round($availablePhysical / 1GB, 2)
        cpuPolicy = 'diagnostic_only'
        minAvailablePhysicalGiB = 8
        admitted = $admitted
        admissionReason = $reason
    }
}

function Wait-CreLocalApi {
    param(
        [ValidateRange(0.1,90)][double]$BudgetSeconds = 90,
        [ValidateRange(1,2000)][int]$RequestTimeoutMilliseconds = 2000,
        [ValidateRange(1,1000)][int]$RetryDelayMilliseconds = 1000,
        [uri]$Endpoint = 'http://127.0.0.1:3002/'
    )
    # Private test parameters permit disposable loopback fixtures. Production
    # calls this function without overrides; no proxy, redirects or credentials.
    if ($Endpoint.Scheme -cne 'http' -or $Endpoint.Host -cne '127.0.0.1' -or
        $Endpoint.UserInfo -or $Endpoint.AbsolutePath -cne '/' -or
        $Endpoint.Query -or $Endpoint.Fragment) { throw 'Local API probe endpoint is invalid.' }
    $clock = [Diagnostics.Stopwatch]::StartNew()
    Add-Type -AssemblyName System.Net.Http
    $handler = New-Object Net.Http.HttpClientHandler
    $handler.AllowAutoRedirect = $false
    $handler.UseProxy = $false
    $handler.UseDefaultCredentials = $false
    $handler.UseCookies = $false
    $client = New-Object Net.Http.HttpClient($handler)
    $client.Timeout = [Threading.Timeout]::InfiniteTimeSpan
    $attempts = 0
    $lastStatus = $null
    $receivedHttpResponse = $false
    $ready = $false
    try {
        while ($clock.Elapsed.TotalSeconds -lt $BudgetSeconds) {
            $remainingMs = ($BudgetSeconds - $clock.Elapsed.TotalSeconds) * 1000
            $timeoutMs = [int][Math]::Max(1, [Math]::Min($RequestTimeoutMilliseconds, $remainingMs))
            $cancel = New-Object Threading.CancellationTokenSource
            $request = New-Object Net.Http.HttpRequestMessage([Net.Http.HttpMethod]::Get, $Endpoint)
            $response = $null
            $attempts++
            try {
                $cancel.CancelAfter($timeoutMs)
                $response = $client.SendAsync($request, [Net.Http.HttpCompletionOption]::ResponseHeadersRead,
                    $cancel.Token).GetAwaiter().GetResult()
                $lastStatus = [int]$response.StatusCode
                $receivedHttpResponse = $true
                $ready = $lastStatus -eq 200 -and $clock.Elapsed.TotalSeconds -le $BudgetSeconds
            } catch {
                # A startup transport failure is retried within the same finite
                # budget. Never print exception text or inherit proxy auth.
                $lastStatus = $null
            } finally {
                if ($null -ne $response) { $response.Dispose() }
                $request.Dispose()
                $cancel.Dispose()
            }
            if ($ready) { break }
            $delayMs = [int][Math]::Min($RetryDelayMilliseconds,
                [Math]::Max(0, ($BudgetSeconds - $clock.Elapsed.TotalSeconds) * 1000))
            if ($delayMs -gt 0) { Start-Sleep -Milliseconds $delayMs }
        }
    } finally { $client.Dispose(); $handler.Dispose(); $clock.Stop() }
    return [ordered]@{ ready=$ready; observedAt=[DateTime]::UtcNow.ToString('o');
        attempts=$attempts; elapsedMilliseconds=[Math]::Round($clock.Elapsed.TotalMilliseconds);
        budgetSeconds=$BudgetSeconds; requestTimeoutMilliseconds=$RequestTimeoutMilliseconds;
        lastHttpStatus=$lastStatus; receivedHttpResponse=$receivedHttpResponse; scope='local_api_root_only' }
}

function Request-CreDockerDesktopStart {
    param([int]$TimeoutMilliseconds)
    # Leave a running or initializing Desktop alone, across all sessions.
    if (Get-Process -Name 'Docker Desktop','com.docker.backend' -ErrorAction SilentlyContinue) {
        return 'desktop_present'
    }
    $dockerCli = Join-Path $env:ProgramFiles 'Docker/Docker/resources/bin/docker.exe'
    if (-not [IO.File]::Exists($dockerCli)) { return 'cli_unavailable' }
    $cliTimeoutSeconds = [int][Math]::Floor($TimeoutMilliseconds / 1000)
    try {
        $process = Start-Process -FilePath $dockerCli -ArgumentList 'desktop','start','--detach','--timeout',"$cliTimeoutSeconds" -WindowStyle Hidden -PassThru
        try {
            if (-not $process.WaitForExit($TimeoutMilliseconds)) {
                # Only the owned CLI process is stopped. Desktop may already be starting.
                if (-not $process.HasExited) { $process.Kill() }
                return 'request_timed_out'
            }
            if ($process.ExitCode -ne 0) { return 'request_failed' }
            return 'requested'
        } finally { $process.Dispose() }
    } catch {
        return 'request_failed'
    }
}

function Wait-CreStartupAdmission {
    param([System.Collections.IDictionary]$Record, [string]$AuditPath, [switch]$RecoverDocker)
    # One startup budget, not a retry of the launcher or dispatched Linux work.
    $budgetSeconds = 90
    $startedAt = [DateTime]::UtcNow
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $startup = [ordered]@{ budgetSeconds=$budgetSeconds; attempts=0;
        startedAt=$startedAt.ToString('o'); deadlineAt=$startedAt.AddSeconds($budgetSeconds).ToString('o');
        elapsedMilliseconds=0; reason='readiness_pending'; initialAdmission=$null }
    $Record['startupAdmission'] = $startup
    try {
        $Record.status = 'startup_admission_pending'
        Write-CreAudit $AuditPath $Record
        $remaining = $budgetSeconds - $clock.Elapsed.TotalSeconds
        if ($RecoverDocker -and $remaining -ge 0.1) {
            $Record['localApiReadiness'] = Wait-CreLocalApi -BudgetSeconds ([Math]::Min(2.0, $remaining))
            $remaining = $budgetSeconds - $clock.Elapsed.TotalSeconds
            if (-not $Record.localApiReadiness.ready -and -not $Record.localApiReadiness.receivedHttpResponse -and
                $remaining -ge 1) {
                $startTimeoutMs = [int][Math]::Floor([Math]::Min(10000.0, $remaining * 1000))
                $startup['dockerStart'] = Request-CreDockerDesktopStart -TimeoutMilliseconds $startTimeoutMs
                Write-CreAudit $AuditPath $Record
            }
        }
        $remaining = $budgetSeconds - $clock.Elapsed.TotalSeconds
        if ($remaining -ge 0.1 -and (-not $Record.Contains('localApiReadiness') -or -not $Record.localApiReadiness.ready)) {
            $Record['localApiReadiness'] = Wait-CreLocalApi -BudgetSeconds $remaining
        }
        if (-not $Record.Contains('localApiReadiness') -or -not $Record.localApiReadiness.ready) {
            $Record.status = 'local_api_not_ready_no_dispatch'
            $startup.reason = 'api_not_ready'
            return $false
        }
        $startup.attempts++
        try { $admission = Get-CreAdmission }
        catch { $startup.reason = 'telemetry_invalid'; throw }
        $startup.initialAdmission = $admission
        foreach ($key in $admission.Keys) { $Record[$key] = $admission[$key] }
        if ($clock.Elapsed.TotalSeconds -ge $budgetSeconds) {
            $Record.status = 'startup_admission_deadline_no_dispatch'
            $startup.reason = 'startup_deadline'
            return $false
        }
        if ($admission.admitted) {
            $startup.reason = 'admitted'
            return $true
        }
        $Record.status = 'admission_refused'
        $startup.reason = $admission.admissionReason
        return $false
    } finally {
        $clock.Stop()
        $startup.elapsedMilliseconds = [Math]::Round($clock.Elapsed.TotalMilliseconds)
    }
}

function Write-CreAudit {
    param([string]$Path, [System.Collections.IDictionary]$Record)
    $temporary = $Path + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
    try {
        $bytes = (New-Object Text.UTF8Encoding($false, $true)).GetBytes(($Record | ConvertTo-Json -Depth 8) + "`n")
        if ($bytes.Length -gt 65536) { throw 'Windows audit exceeds its byte limit.' }
        $stream = [IO.File]::Open($temporary, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) }
        finally { $stream.Dispose() }
        if ([IO.File]::Exists($Path)) {
            # ReplaceFileW error 1175 leaves both names intact; a short retry
            # preserves atomic publication without retrying ambiguous outcomes.
            for ($attempt = 0; ; $attempt++) {
                try { [IO.File]::Replace($temporary, $Path, [NullString]::Value); break }
                catch {
                    $failure = $_.Exception
                    if ($failure -is [Management.Automation.MethodInvocationException]) {
                        $failure = $failure.InnerException
                    }
                    if ($attempt -ge 2 -or $failure -isnot [IO.IOException] -or
                        $failure.HResult -ne -2147023721) { throw }
                    Start-Sleep -Milliseconds 100
                }
            }
        } else { [IO.File]::Move($temporary, $Path) }
    } finally {
        if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }
}

function Get-CreBrokerageName {
    param([string]$Key)
    $names = @{
        'newmark'='Newmark'; 'interra-realty'='Interra Realty'; 'hanley'='Hanley Investment Group'; 'daum-commercial'='DAUM Commercial'
        'cbre'='CBRE'; 'cbre-dealflow'='CBRE Deal Flow'; 'jll'='JLL'; 'jll-investor'='JLL Investor Center'
        'cushman-wakefield'='Cushman & Wakefield'; 'nai-global'='NAI Global'; 'srs'='SRS'
        'svn'='SVN'; 'lee-associates'='Lee & Associates'; 'pinnacle-rea'='Pinnacle Real Estate Advisors'
        'colliers'='Colliers'; 'lyon-stahl'='Lyon-Stahl'; 'franklin-street'='Franklin Street'
        'mcgraw-commercial'='McGraw Commercial Properties'; 'avison-young'='Avison Young'
    }
    if ($Key -and $names.ContainsKey($Key)) { return $names[$Key] }
    if ($Key -match '^[a-z0-9][a-z0-9-]{0,79}$') {
        $genericName = [Globalization.CultureInfo]::InvariantCulture.TextInfo.ToTitleCase($Key.Replace('-', ' '))
        return $genericName -creplace '\bNai\b', 'NAI' -creplace '\bCbre\b', 'CBRE' -creplace '\bJll\b', 'JLL' -creplace '\bSrs\b', 'SRS'
    }
    return 'Commercial real estate'
}

function Test-CreMatthewsSubsetSummary {
    param($Summary)
    try {
        if ($Summary.measurement -cne 'existing_parents_fields_filled' -or
            $Summary.qualification -cne 'qualified_partial_subset' -or
            $Summary.partial -isnot [bool] -or -not $Summary.partial -or
            $Summary.whole_source_coverage -isnot [bool] -or $Summary.whole_source_coverage) { return $false }
        foreach ($field in @('emitted_count','held_count','source_held_count','candidate_count','verified_listings')) {
            if (-not ($Summary.$field -is [int] -or $Summary.$field -is [long]) -or $Summary.$field -lt 0) { return $false }
        }
        if ($Summary.candidate_count -le 0 -or $Summary.emitted_count -ne $Summary.verified_listings -or
            ($Summary.emitted_count + $Summary.held_count) -gt $Summary.candidate_count) { return $false }
        $property = $Summary.PSObject.Properties['receipt_warnings']
        if ($null -eq $property -or $property.Value -isnot [array] -or $property.Value.Count -gt 2) { return $false }
        $transactions = @()
        foreach ($item in $property.Value) {
            if (@('sale','lease') -cnotcontains $item.transaction -or $transactions -ccontains $item.transaction -or
                $item.reason -cne 'held_receipt_counts_unverified' -or
                $item.reported -isnot [array] -or $item.verified -isnot [array] -or
                $item.reported.Count -ne 3 -or $item.verified.Count -ne 3) { return $false }
            $transactions += $item.transaction
            foreach ($number in @($item.reported) + @($item.verified)) {
                if (-not ($number -is [int] -or $number -is [long]) -or $number -lt 0) { return $false }
            }
            if (($item.reported -join ',') -ceq ($item.verified -join ',') -or
                ($item.verified[0] + $item.verified[1] + $item.verified[2]) -le 0) { return $false }
        }
        return $true
    } catch { return $false }
}

function Get-CreMatthewsWarningLines {
    param($Summary)
    foreach ($item in @($Summary.receipt_warnings)) {
        $reported = @($item.reported) -join '/'
        $verified = @($item.verified) -join '/'
        "    *Receipt warning ($($item.transaction)):* reported $reported; verified $verified (redirect / detail / HTTP)."
    }
}

function Test-CreJllSubsetSummary {
    param($Summary)
    try {
        if ($Summary.measurement -cne 'generation_exact_verified_subset' -or
            $Summary.qualification -cne 'qualified_partial_subset' -or
            $Summary.partial -isnot [bool] -or -not $Summary.partial -or
            $Summary.whole_source_coverage -isnot [bool] -or $Summary.whole_source_coverage -or
            $Summary.whole_lease_coverage -cne 'unknown' -or
            $Summary.excluded_source_identities -cne 'unknown') { return $false }
        foreach ($field in @('emitted_count','held_count','verified_listings')) {
            if (-not ($Summary.$field -is [int] -or $Summary.$field -is [long]) -or
                $Summary.$field -lt 0 -or $Summary.$field -gt 500000) { return $false }
        }
        return $Summary.emitted_count -gt 0 -and $Summary.emitted_count -eq $Summary.verified_listings
    } catch { return $false }
}

function Test-CreBuildoutIdentitySource {
    param([string]$SourceKey)
    return @(
        '33-realty','berger-commercial','bradford-allen','bull-realty','cawley-chicago',
        'faris-lee','fortis-net-lease','gibson-commercial','greysteel','hudson-peters',
        'kiser-group','leibsohn','mcgraw-commercial','metro-commercial','nai-bergman','nai-dominion',
        'nai-hallmark','nai-hiffman','nai-isaac','nai-martens','nai-plotkin',
        'nai-talcor','pinnacle-rea','tri-commercial','trinity-partners','unique-properties'
    ) -ccontains $SourceKey
}

function Test-CreSourceSubsetSummary {
    param($Summary, [string]$SourceKey)
    try {
        if ($Summary.measurement -cne 'generation_exact_verified_subset' -or
            $Summary.qualification -cne 'qualified_partial_subset' -or
            $Summary.partial -isnot [bool] -or -not $Summary.partial -or
            $Summary.whole_source_coverage -isnot [bool] -or $Summary.whole_source_coverage) { return $false }
        $terminal = $Summary.PSObject.Properties['terminal_stop']
        if ($null -ne $terminal -and
            ($SourceKey -cne 'colliers' -or $terminal.Value -isnot [string] -or
             @('worker_failed','source_stopped') -cnotcontains $terminal.Value)) { return $false }
        foreach ($field in @('emitted_count','held_count','verified_listings')) {
            $limit = if ($field -ceq 'held_count') { [long]::MaxValue } else { 500000 }
            if (-not ($Summary.$field -is [int] -or $Summary.$field -is [long]) -or
                $Summary.$field -lt 0 -or $Summary.$field -gt $limit) { return $false }
        }
        if ($SourceKey -ceq 'cushman-wakefield' -and
            ($Summary.held_count -le 0 -or $Summary.emitted_count -le 0)) { return $false }
        if ($SourceKey -ceq 'colliers-main') {
            foreach ($field in @('unavailable_count','identity_conflict_count')) {
                if (-not ($Summary.$field -is [int] -or $Summary.$field -is [long]) -or
                    $Summary.$field -lt 0 -or $Summary.$field -gt 500000) { return $false }
            }
            $unconfirmed = $Summary.PSObject.Properties['unconfirmed_count']
            if ($null -ne $unconfirmed -and
                (-not ($unconfirmed.Value -is [int] -or $unconfirmed.Value -is [long]) -or
                 $unconfirmed.Value -le 16 -or $unconfirmed.Value -gt 500000 -or $Summary.unavailable_count -ne 0)) { return $false }
            $unconfirmedCount = if ($null -eq $unconfirmed) { 0 } else { $unconfirmed.Value }
            if ($Summary.held_count -le 0 -or $Summary.emitted_count -le 0 -or
                $Summary.held_count -ne ($Summary.unavailable_count + $Summary.identity_conflict_count + $unconfirmedCount)) { return $false }
        }
        if (@('interra-realty','essex-realty') -ccontains $SourceKey) {
            if (-not ($Summary.inventory_count -is [int] -or $Summary.inventory_count -is [long]) -or
                $Summary.inventory_count -gt 500000 -or $Summary.emitted_count -le 0 -or $Summary.held_count -le 0 -or
                $Summary.inventory_count -ne ($Summary.emitted_count + $Summary.held_count) -or
                $Summary.whole_lease_coverage -isnot [string] -or $Summary.whole_lease_coverage -cne 'proved' -or
                $null -ne $Summary.PSObject.Properties['retained_unknown_tenure_count']) { return $false }
            $breakdown = $Summary.transaction_breakdown
            if ($breakdown.measurement -isnot [string] -or $breakdown.measurement -cne 'current_staged_inventory_transaction_types') { return $false }
            foreach ($field in @('sale','lease','both')) {
                if (-not ($breakdown.$field -is [int] -or $breakdown.$field -is [long])) { return $false }
            }
            if ($breakdown.sale -ne $Summary.emitted_count -or $breakdown.lease -ne 0 -or $breakdown.both -ne 0) { return $false }
        }
        if (Test-CreBuildoutIdentitySource $SourceKey) {
            if ($Summary.measurement -isnot [string] -or $Summary.qualification -isnot [string] -or
                -not ($Summary.inventory_count -is [int] -or $Summary.inventory_count -is [long]) -or
                $Summary.inventory_count -gt 500000 -or $Summary.emitted_count -le 0 -or $Summary.held_count -le 0 -or
                $Summary.held_count -ge $Summary.inventory_count -or
                $Summary.inventory_count -ne ($Summary.emitted_count + $Summary.held_count)) { return $false }
            foreach ($field in @('whole_lease_coverage','retained_unknown_tenure_count','excluded_source_identities',
                                 'verified_inventory_only','buildout_pending','held_observations','identity_uncertainty')) {
                if ($null -ne $Summary.PSObject.Properties[$field]) { return $false }
            }
        }
        if ($SourceKey -ceq 'cbre-dealflow') {
            if (-not ($Summary.inventory_count -is [int] -or $Summary.inventory_count -is [long]) -or
                $Summary.inventory_count -gt 500000 -or $Summary.emitted_count -le 0 -or
                $Summary.inventory_count -ne ($Summary.emitted_count + $Summary.held_count)) { return $false }
            $breakdown = $Summary.transaction_breakdown
            if ($null -eq $breakdown -or $breakdown.measurement -cne 'current_staged_inventory_transaction_types') { return $false }
            foreach ($field in @('sale','lease','both')) {
                if (-not ($breakdown.$field -is [int] -or $breakdown.$field -is [long]) -or
                    $breakdown.$field -lt 0 -or $breakdown.$field -gt 500000) { return $false }
            }
            if ($breakdown.both -gt $breakdown.sale -or $breakdown.both -gt $breakdown.lease -or
                $breakdown.sale + $breakdown.lease - $breakdown.both -ne $Summary.emitted_count) { return $false }
        }
        if (@('avison-young','foundry-commercial') -ccontains $SourceKey) {
            $breakdown = $Summary.transaction_breakdown
            if ($Summary.held_count -le 0 -or $breakdown.measurement -cne 'database_readback_transaction_types' -or
                -not ($Summary.database_held_count -is [int] -or $Summary.database_held_count -is [long]) -or
                $Summary.database_held_count -lt 0 -or $Summary.database_held_count -gt 500000 -or
                ($Summary.emitted_count -eq 0 -and $Summary.database_held_count -eq 0)) { return $false }
            foreach ($field in @('sale','lease','both')) {
                if (-not ($breakdown.$field -is [int] -or $breakdown.$field -is [long]) -or
                    $breakdown.$field -lt 0 -or $breakdown.$field -gt $Summary.emitted_count) { return $false }
            }
            if ($breakdown.both -gt [Math]::Min($breakdown.sale,$breakdown.lease) -or
                $breakdown.sale + $breakdown.lease - $breakdown.both -ne $Summary.emitted_count) { return $false }
        }
        if ($SourceKey -ceq 'franklin-street') {
            foreach ($field in @('buildout_pending','held_observations')) {
                if (-not ($Summary.$field -is [int] -or $Summary.$field -is [long]) -or
                    $Summary.$field -lt 0) { return $false }
            }
            if ($Summary.identity_uncertainty.siteToBuildout -cne 'unresolved') { return $false }
        }
        return $Summary.emitted_count -eq $Summary.verified_listings
    } catch { return $false }
}

function Get-CrePyramidEvidenceFields {
    param($Summary)
    @('incomplete_count','transition_count','missing_field_counts') | Where-Object { $null -ne $Summary.PSObject.Properties[$_] }
}

function Test-CreDaumSubsetSummary {
    param($Summary, [string]$SourceKey)
    try {
        if ($Summary.measurement -isnot [string] -or $Summary.qualification -isnot [string] -or
            $Summary.whole_lease_coverage -isnot [string] -or $Summary.measurement -cne 'generation_exact_verified_subset' -or
            $Summary.qualification -cne 'qualified_partial_subset' -or
            $Summary.partial -isnot [bool] -or -not $Summary.partial -or
            $Summary.whole_source_coverage -isnot [bool] -or $Summary.whole_source_coverage) { return $false }
        foreach ($field in @('inventory_count','emitted_count','held_count','verified_listings')) {
            if (-not ($Summary.$field -is [int] -or $Summary.$field -is [long]) -or
                $Summary.$field -lt 0 -or $Summary.$field -gt 500000) { return $false }
        }
        $minimumEmitted = if ($SourceKey -ceq "pyramid-brokerage") { 1 } else { 100 }
        if (($SourceKey -ceq "pyramid-brokerage" -and $Summary.inventory_count -lt 100) -or
            $Summary.emitted_count -lt $minimumEmitted -or $Summary.emitted_count -ne $Summary.verified_listings -or
            $Summary.inventory_count -ne ($Summary.emitted_count + $Summary.held_count)) { return $false }
        $unknown = 0
        if ($null -ne $Summary.PSObject.Properties['retained_unknown_tenure_count']) {
            $unknown = $Summary.retained_unknown_tenure_count
            if ($SourceKey -cne 'daum-commercial' -or
                -not ($unknown -is [int] -or $unknown -is [long]) -or
                $unknown -lt 0 -or $unknown -gt $Summary.emitted_count) { return $false }
        }
        $presentPyramidFields = @(Get-CrePyramidEvidenceFields $Summary)
        $pyramidCoverageIncomplete = $false
        if ($presentPyramidFields.Count -gt 0) {
            if ($SourceKey -cne 'pyramid-brokerage' -or $presentPyramidFields.Count -ne 3) { return $false }
            foreach ($field in @('incomplete_count','transition_count')) {
                if (-not ($Summary.$field -is [int] -or $Summary.$field -is [long]) -or
                    $Summary.$field -lt 0 -or $Summary.$field -gt $Summary.emitted_count) { return $false }
            }
            if ($Summary.incomplete_count + $Summary.transition_count + $Summary.held_count -le 0) { return $false }
            $missing = $Summary.missing_field_counts
            $fieldNames = @('state','city','assetType')
            if ($missing -isnot [pscustomobject] -or @($missing.PSObject.Properties).Count -ne $fieldNames.Count) { return $false }
            $missingTotal = 0
            foreach ($field in $fieldNames) {
                if (@($missing.PSObject.Properties.Name) -cnotcontains $field -or
                    -not ($missing.$field -is [int] -or ($missing.$field -is [long])) -or
                    $missing.$field -lt 0 -or $missing.$field -gt $Summary.incomplete_count) { return $false }
                $missingTotal += $missing.$field
            }
            if ($missingTotal -lt $Summary.incomplete_count) { return $false }
            $pyramidCoverageIncomplete = $Summary.incomplete_count -gt 0 -or $Summary.transition_count -gt 0
        }
        $leaseCoverage = if ($Summary.held_count -gt 0 -or $unknown -gt 0 -or $pyramidCoverageIncomplete) { 'unknown' } else { 'proved' }
        if ($Summary.whole_lease_coverage -cne $leaseCoverage) { return $false }
        $breakdown = $Summary.transaction_breakdown
        if ($breakdown.measurement -isnot [string] -or $breakdown.measurement -cne 'current_staged_inventory_transaction_types') { return $false }
        foreach ($field in @('sale','lease','both')) {
            if (-not ($breakdown.$field -is [int] -or $breakdown.$field -is [long]) -or
                $breakdown.$field -lt 0 -or $breakdown.$field -gt 500000) { return $false }
        }
        return ($breakdown.both -le $breakdown.sale -and $breakdown.both -le $breakdown.lease -and
            ($breakdown.sale + $breakdown.lease - $breakdown.both + $unknown) -eq $Summary.emitted_count)
    } catch { return $false }
}

function Get-CreLocalSeriesSettlement {
    param([System.Collections.IDictionary]$Record, [string]$AttemptId)
    # This reports only owned local process settlement, never a database or
    # provider outcome. A run reference is a locator, not an attestation.
    if ($Tier -ne 'series' -or $Record.status -cne 'returned' -or
        $null -eq $Record.nativeExitCode -or -not $Record.Contains('capture') -or
        -not $Record.Contains('windowsAdmissionUnixMs')) { return $null }
    $capture = $Record.capture
    if ($capture.Failed -or -not $capture.Started -or $capture.NativeExitCode -ne $Record.nativeExitCode -or -not $capture.Stdout.Eof -or
        -not $capture.Stderr.Eof -or $capture.Stdout.Truncated -or $capture.Stderr.Truncated -or
        $capture.Stdout.RunReferenceConflict) { return $null }
    # Capture recognizes run references from stdout only. Stderr is drained but
    # is not parsed for run references.
    $directory = $capture.Stdout.ObservedRunDirectory
    if (-not $directory) { return $null }
    $collector = $LinuxRepo.TrimEnd('/') + '/scripts/firecrawl-ops/cre_collector'
    if ($directory -cnotmatch ('^' + [Regex]::Escape($collector + '/out/checkpoint-series/') + '[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z$')) { return $null }
    $wsl = (Get-Command wsl.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    $output = Join-Path $auditDir ($AttemptId + '.local-settlement.json')
    $errors = Join-Path $auditDir ($AttemptId + '.local-settlement.stderr.log')
    $readerArgs = @('-d', $Distro, '-u', $LinuxUser, '--exec', 'timeout', '--signal=TERM', '--kill-after=1s', '3s',
        'python3', "$collector/cre_local_settlement.py", '--series-directory', $directory,
        '--expected-sha', $ExpectedSha, '--windows-admission-unix-ms', [string]$Record.windowsAdmissionUnixMs,
        '--source-keys', ($selectedSourceKeys -join ','), '--windows-invocation-id', $Record.windowsInvocationId)
    if ($Pipeline) { $readerArgs += '--pipeline' }
    $observed = [CreWindowsCapture.Capture]::RunReadOnly($wsl, $readerArgs, $output, $errors, 5000)
    if ($observed.Failed -or $observed.NativeExitCode -ne 0 -or -not $observed.Stdout.Eof -or
        -not $observed.Stderr.Eof -or $observed.Stdout.Truncated -or $observed.Stderr.Truncated -or
        $observed.Stdout.ObservedBytes -gt 4096 -or $observed.Stderr.ObservedBytes -ne 0) { return $null }
    $proof = [IO.File]::ReadAllText($output) | ConvertFrom-Json
    if ($proof.schema_version -ne 1 -or $proof.scope -cne 'owned_local_processes_only' -or
        $proof.local_settlement -cne 'confirmed' -or $proof.collector_git_sha -cne $ExpectedSha -or
        $proof.windows_admission_unix_ms -ne $Record.windowsAdmissionUnixMs -or
        $proof.windows_invocation_id -cne $Record.windowsInvocationId -or
        $proof.series_id -cne ($directory.Split('/')[-1]) -or
        $proof.invocation_id -cnotmatch '^[0-9a-f]{32}$' -or
        $proof.pipeline -isnot [bool] -or $proof.pipeline -ne [bool]$Pipeline -or
        ($proof.source_keys -join ',') -cne ($selectedSourceKeys -join ',') -or
        @('complete','complete_with_source_failures','qualified_partial_subset','failed') -cnotcontains $proof.terminal_status) { return $null }
    return $proof
}
function Get-CreVerifiedSummary {
    param([System.Collections.IDictionary]$Record, [string]$AttemptId,
        [ValidateRange(50,12000)][int]$ReadDeadlineMilliseconds = 12000)
    $pipelineMode = [bool](Get-Variable -Name Pipeline -ValueOnly -ErrorAction SilentlyContinue)
    $subsetRequested = [bool](Get-Variable -Name AdmitDaumVerifiedSubset -ValueOnly -ErrorAction SilentlyContinue)
    $admissionVariable = Get-Variable -Name selectedAdmissionKeys -ErrorAction SilentlyContinue
    $pyramidAdmitted = $null -ne $admissionVariable -and $admissionVariable.Value -ccontains "pyramid-brokerage"
    $notificationSource = Get-Variable -Name selectedSourceArgument -ValueOnly -ErrorAction SilentlyContinue
    if (-not $notificationSource) { $notificationSource = $Source }

    # The stdout reference selects a location only. Linux verifies the private
    # terminal owner/child receipts, exact attempt identity and database readback.
    if ($Tier -ne 'series' -or $Record.status -ne 'returned' -or
        ($Record.nativeExitCode -ne 0 -and -not $pipelineMode) -or -not $Record.Contains('capture') -or
        -not $Record.Contains('windowsAdmissionUnixMs')) { return $null }
    $capture = $Record.capture
    if ($capture.Failed -or $capture.Stdout.RunReferenceConflict -or $capture.Stderr.RunReferenceConflict) { return $null }
    $directory = $capture.Stdout.ObservedRunDirectory
    if (-not $directory -or ($capture.Stderr.ObservedRunDirectory -and
        $capture.Stderr.ObservedRunDirectory -cne $directory)) { return $null }
    $collector = $LinuxRepo.TrimEnd('/') + '/scripts/firecrawl-ops/cre_collector'
    if ($directory -cnotmatch ('^' + [Regex]::Escape($collector + '/out/checkpoint-series/') + '[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z$')) { return $null }
    $wsl = (Get-Command wsl.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    $summaryOut = Join-Path $auditDir ($AttemptId + '.summary.json')
    $summaryError = Join-Path $auditDir ($AttemptId + '.summary.stderr.log')
    $summaryArgs = @('-d', $Distro, '-u', $LinuxUser, '--exec', 'timeout', '--signal=TERM', '--kill-after=2s', '10s',
        'python3', "$collector/cre_notification_summary.py", '--series-directory', $directory,
        '--expected-sha', $ExpectedSha,
        '--windows-admission-unix-ms', [string]$Record.windowsAdmissionUnixMs)
    if ($pipelineMode) { $summaryArgs += @('--pipeline-source-keys', ($selectedSourceKeys -join ',')) }
    else { $summaryArgs += @('--source', $notificationSource) }
    $summaryCapture = [CreWindowsCapture.Capture]::RunReadOnly($wsl, $summaryArgs, $summaryOut, $summaryError, $ReadDeadlineMilliseconds)
    $Record['notificationSummaryCapture'] = $summaryCapture
    if ($summaryCapture.Failed -or $summaryCapture.NativeExitCode -ne 0 -or
        $summaryCapture.Stdout.Truncated -or $summaryCapture.Stdout.ObservedBytes -gt $(if ($pipelineMode) { 32768 } else { 4096 }) -or
        $summaryCapture.Stderr.ObservedBytes -ne 0) { return $null }
    $summary = [IO.File]::ReadAllText($summaryOut) | ConvertFrom-Json
    if ($pipelineMode) {
        try {
            if ($summary.schema_version -ne 1 -or $summary.verified -isnot [bool] -or -not $summary.verified -or
                $summary.complete -isnot [bool] -or $summary.collector_git_sha -cne $ExpectedSha -or
                $summary.windows_admission_unix_ms -ne $Record.windowsAdmissionUnixMs -or
                $summary.series_id -cne ($directory.Split('/')[-1]) -or
                $summary.invocation_id -cnotmatch '^[0-9a-f]{32}$' -or
                $summary.run_id -cnotmatch '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z-[0-9a-f]{12}$' -or
                $summary.local_settlement -cne 'confirmed' -or
                ($summary.selected_source_keys -join ',') -cne ($selectedSourceKeys -join ',')) { return $null }
            $verifiedKeys = @()
            $subsetKeys = @()
            foreach ($entry in @($summary.per_source_summaries)) {
                $pyramidMarked = @(Get-CrePyramidEvidenceFields $entry).Count -gt 0
                if ($pyramidMarked -and $entry.source_key -cne 'pyramid-brokerage') { return $null }
                if ($null -ne $entry.PSObject.Properties['terminal_stop'] -and $entry.source_key -cne 'colliers') { return $null }
                if ($selectedSourceKeys -cnotcontains $entry.source_key -or
                    -not ($entry.verified_listings -is [int] -or $entry.verified_listings -is [long]) -or
                    $entry.verified_listings -lt 0 -or ($entry.source_key -cne 'matthews' -and $entry.verified_listings -gt 500000)) { return $null }
                if ($entry.source_key -cne 'colliers-main' -and
                    ($null -ne $entry.PSObject.Properties['unavailable_count'] -or
                     $null -ne $entry.PSObject.Properties['identity_conflict_count'] -or
                     $null -ne $entry.PSObject.Properties['unconfirmed_count'])) { return $null }
                $subsetMarked = $pyramidMarked -or $null -ne $entry.PSObject.Properties['unavailable_count'] -or
                    $null -ne $entry.PSObject.Properties['identity_conflict_count'] -or
                    $null -ne $entry.PSObject.Properties['unconfirmed_count'] -or
                    $null -ne $entry.PSObject.Properties['partial'] -or
                    $null -ne $entry.PSObject.Properties['held_count'] -or $null -ne $entry.PSObject.Properties['emitted_count'] -or
                    $null -ne $entry.PSObject.Properties['qualification'] -or
                    ($null -ne $entry.PSObject.Properties['measurement'] -and $entry.measurement -ceq 'generation_exact_verified_subset')
                $buildoutSubset = $subsetMarked -and (Test-CreBuildoutIdentitySource $entry.source_key)
                $sourceBoundSubset = $buildoutSubset -or @('colliers','colliers-main','lyon-stahl','franklin-street','nai-global','cushman-wakefield','cbre-dealflow','avison-young','foundry-commercial','essex-realty','matthews') -ccontains $entry.source_key
                $expectsSubset = ($subsetRequested -and $entry.source_key -ceq 'daum-commercial') -or
                    ($subsetMarked -and $entry.source_key -ceq 'pyramid-brokerage' -and $pyramidAdmitted) -or
                    ($subsetMarked -and $entry.source_key -ceq 'jll-investor') -or
                    ($subsetMarked -and $sourceBoundSubset)
                if ($subsetMarked -ne $expectsSubset) { return $null }
                if ($null -ne $entry.PSObject.Properties['terminal_stop'] -and -not $expectsSubset) { return $null }
                if ($expectsSubset) {
                    if ($entry.source_key -ceq 'matthews') {
                        if (-not (Test-CreMatthewsSubsetSummary $entry)) { return $null }
                    } elseif ($entry.source_key -ceq 'jll-investor') {
                        if (-not (Test-CreJllSubsetSummary $entry)) { return $null }
                    } elseif ($sourceBoundSubset) {
                        if (-not (Test-CreSourceSubsetSummary $entry $entry.source_key)) { return $null }
                    } elseif (-not (Test-CreDaumSubsetSummary $entry $entry.source_key)) { return $null }
                    $subsetKeys += $entry.source_key
                }
                $inventoryProperty = $entry.PSObject.Properties['verified_inventory_only']
                if ($null -ne $inventoryProperty -and
                    (-not ($inventoryProperty.Value -is [int] -or $inventoryProperty.Value -is [long]) -or
                     $inventoryProperty.Value -le 0)) { return $null }
                $breakdownProperty = $entry.PSObject.Properties['transaction_breakdown']
                if ($buildoutSubset -and $null -eq $breakdownProperty) { return $null }
                if ($null -ne $breakdownProperty) {
                    $breakdown = $breakdownProperty.Value
                    $breakdownMeasurement = if ((@('avison-young','foundry-commercial') -ccontains $entry.source_key) -and $expectsSubset) {
                        'database_readback_transaction_types'
                    } else { 'current_staged_inventory_transaction_types' }
                    try {
                        $validBreakdown = $null -ne $breakdown -and
                            $breakdown.measurement -is [string] -and
                            $breakdown.measurement -ceq $breakdownMeasurement -and
                            (($breakdown.sale -is [long]) -or ($breakdown.sale -is [int])) -and
                            (($breakdown.lease -is [long]) -or ($breakdown.lease -is [int])) -and
                            (($breakdown.both -is [long]) -or ($breakdown.both -is [int])) -and
                            $breakdown.sale -ge 0 -and $breakdown.lease -ge 0 -and $breakdown.both -ge 0 -and
                            $breakdown.both -le $breakdown.sale -and $breakdown.both -le $breakdown.lease -and
                            ($breakdown.sale + $breakdown.lease - $breakdown.both + $(if ($expectsSubset -and $null -ne $entry.PSObject.Properties['retained_unknown_tenure_count']) { $entry.retained_unknown_tenure_count } else { 0 })) -eq $entry.verified_listings
                    } catch { $validBreakdown = $false }
                    if (-not $validBreakdown) {
                        if ($buildoutSubset) { return $null }
                        $entry.transaction_breakdown = $null
                    }
                }
                $verifiedKeys += $entry.source_key
            }
            $declaredSubsetKeys = @()
            if ($null -ne $summary.PSObject.Properties['qualified_subset_source_keys']) {
                if ($summary.qualified_subset_source_keys -isnot [array]) { return $null }
                $declaredSubsetKeys = @($summary.qualified_subset_source_keys)
            }
            if ($subsetKeys.Count -gt 0 -and (-not ($summary.schema_version -is [int] -or $summary.schema_version -is [long]) -or
                -not ($summary.windows_admission_unix_ms -is [int] -or $summary.windows_admission_unix_ms -is [long]))) { return $null }
            if (($declaredSubsetKeys -join ',') -cne ($subsetKeys -join ',')) { return $null }
            if ($null -ne $summary.PSObject.Properties['unverifiable_source_keys']) {
                if ($summary.unverifiable_source_keys -isnot [array]) { return $null }
                $unverifiableKeys = @($summary.unverifiable_source_keys)
                if (@($unverifiableKeys | Sort-Object -Unique).Count -ne $unverifiableKeys.Count) { return $null }
                foreach ($key in $unverifiableKeys) {
                    if ((@('jll-investor','colliers','colliers-main','lyon-stahl','franklin-street','nai-global','cushman-wakefield','cbre-dealflow','avison-young','foundry-commercial','essex-realty','matthews') -cnotcontains $key -and
                         -not (Test-CreBuildoutIdentitySource $key)) -or
                        @($summary.failed_source_keys) -cnotcontains $key) { return $null }
                }
            }
            $partition = @($verifiedKeys) + @($summary.failed_source_keys) + @($summary.pending_source_keys)
            if (@($partition | Sort-Object -Unique).Count -ne $partition.Count -or
                (($partition | Sort-Object) -join ',') -cne (($selectedSourceKeys | Sort-Object) -join ',') -or
                $summary.complete -ne ($verifiedKeys.Count -eq $selectedSourceKeys.Count -and $subsetKeys.Count -eq 0)) { return $null }
        } catch { return $null }
        $Record['notificationSummary'] = $summary
        return $summary
    }
    foreach ($field in @('source','measurement','collector_git_sha','series_id','invocation_id','run_id','local_settlement')) {
        if ($summary.$field -isnot [string]) { return $null }
    }
    $pyramidMarked = @(Get-CrePyramidEvidenceFields $summary).Count -gt 0
    if ($pyramidMarked -and $notificationSource -cne 'pyramid-brokerage') { return $null }
    $subsetMarked = $pyramidMarked -or $null -ne $summary.PSObject.Properties['partial'] -or
        $null -ne $summary.PSObject.Properties['held_count'] -or $null -ne $summary.PSObject.Properties['emitted_count'] -or
        $null -ne $summary.PSObject.Properties['qualification'] -or $summary.measurement -ceq 'generation_exact_verified_subset'
    $pyramidSubset = $subsetMarked -and $notificationSource -ceq 'pyramid-brokerage' -and $pyramidAdmitted
    $jllSubset = $subsetMarked -and $notificationSource -ceq 'jll-investor'
    $matthewsSubset = $subsetMarked -and $notificationSource -ceq 'matthews'
    $interraAdmission = Get-Variable -Name AdmitCurrentInventorySource -ValueOnly -ErrorAction SilentlyContinue
    $interraSubset = $subsetMarked -and $notificationSource -ceq 'interra-realty' -and $interraAdmission -ceq 'interra-realty'
    $activePeerSubset = $subsetMarked -and (@('avison-young','foundry-commercial') -ccontains $notificationSource)
    $expectsSubset = $subsetRequested -or $pyramidSubset -or $jllSubset -or $interraSubset -or $activePeerSubset -or $matthewsSubset
    if ($subsetMarked -ne $expectsSubset) { return $null }
    if ($expectsSubset -and (($matthewsSubset -and -not (Test-CreMatthewsSubsetSummary $summary)) -or
        ($jllSubset -and -not (Test-CreJllSubsetSummary $summary)) -or
        (($interraSubset -or $activePeerSubset) -and -not (Test-CreSourceSubsetSummary $summary $notificationSource)) -or
        (-not $jllSubset -and -not $interraSubset -and -not $activePeerSubset -and -not $matthewsSubset -and -not (Test-CreDaumSubsetSummary $summary $notificationSource)) -or
        ($subsetRequested -and $notificationSource -cne 'daum-commercial'))) { return $null }
    $expectedMeasurement = if ($matthewsSubset) { 'existing_parents_fields_filled' } elseif ($expectsSubset) { 'generation_exact_verified_subset' } else { 'generation_exact_current_inventory' }
    if (-not ($summary.schema_version -is [int] -or $summary.schema_version -is [long]) -or
        $summary.schema_version -ne 1 -or $summary.verified -isnot [bool] -or -not $summary.verified -or
        $summary.source -cne $notificationSource -or $summary.measurement -cne $expectedMeasurement -or
        $summary.collector_git_sha -cne $ExpectedSha -or $summary.windows_admission_unix_ms -ne $Record.windowsAdmissionUnixMs -or
        $summary.series_id -cne ($directory.Split('/')[-1]) -or $summary.invocation_id -cnotmatch '^[0-9a-f]{32}$' -or
        $summary.run_id -cnotmatch '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z-[0-9a-f]{12}$' -or
        $summary.local_settlement -cne 'confirmed' -or $summary.quality_no_regression -isnot [bool] -or -not $summary.quality_no_regression -or
        -not ($summary.verified_listings -is [long] -or $summary.verified_listings -is [int]) -or
        $summary.verified_listings -lt 0 -or (-not $activePeerSubset -and -not $matthewsSubset -and $summary.verified_listings -eq 0) -or
        (-not $matthewsSubset -and $summary.verified_listings -gt 500000) -or
        ($summary.transaction_scope -join ',') -cne 'sale,lease') { return $null }
    if ((Get-Variable -Name AdmitBaselineHoldAdditively -ValueOnly -ErrorAction SilentlyContinue) -and ($summary.PSObject.Properties['whole_source_coverage'] -eq $null -or
        $summary.whole_source_coverage -isnot [bool] -or $summary.whole_source_coverage -or
        $summary.PSObject.Properties['baseline_hold_retained'] -eq $null -or $summary.baseline_hold_retained -isnot [bool])) { return $null }
    $inventoryProperty = $summary.PSObject.Properties['verified_inventory_only']
    if ($null -ne $inventoryProperty -and
        (-not ($inventoryProperty.Value -is [int] -or $inventoryProperty.Value -is [long]) -or
         $inventoryProperty.Value -le 0)) { return $null }
    $breakdownProperty = $summary.PSObject.Properties['transaction_breakdown']
    if ($null -ne $breakdownProperty) {
        $breakdown = $breakdownProperty.Value
        $breakdownMeasurement = if ($activePeerSubset) { 'database_readback_transaction_types' } else { 'current_staged_inventory_transaction_types' }
        try {
            $validBreakdown = $null -ne $breakdown -and
                $breakdown.measurement -is [string] -and
                $breakdown.measurement -ceq $breakdownMeasurement -and
                (($breakdown.sale -is [long]) -or ($breakdown.sale -is [int])) -and
                (($breakdown.lease -is [long]) -or ($breakdown.lease -is [int])) -and
                (($breakdown.both -is [long]) -or ($breakdown.both -is [int])) -and
                $breakdown.sale -ge 0 -and $breakdown.lease -ge 0 -and $breakdown.both -ge 0 -and
                $breakdown.both -le $breakdown.sale -and $breakdown.both -le $breakdown.lease -and
                ($breakdown.sale + $breakdown.lease - $breakdown.both + $(if ($expectsSubset -and $null -ne $summary.PSObject.Properties['retained_unknown_tenure_count']) { $summary.retained_unknown_tenure_count } else { 0 })) -eq $summary.verified_listings
        } catch { $validBreakdown = $false }
        if (-not $validBreakdown) { $summary.transaction_breakdown = $null }
    }
    $Record['notificationSummary'] = $summary
    return $summary
}

function Get-CreNotificationText {
    param([System.Collections.IDictionary]$Record, [string]$Phase, [int]$ExitCode, $Summary)
    $pipelineMode = [bool](Get-Variable -Name Pipeline -ValueOnly -ErrorAction SilentlyContinue)
    $notificationSource = Get-Variable -Name selectedSourceArgument -ValueOnly -ErrorAction SilentlyContinue
    if (-not $notificationSource) { $notificationSource = $Source }

    $name = (Get-CreBrokerageName $notificationSource).Replace('&', '&amp;').Replace('<', '&lt;').Replace('>', '&gt;')
    $bullet = [char]0x2022
    if ($Phase -eq 'Start') {
        $started = [char]::ConvertFromUtf32(0x1F680)
        return "`n$started *$name | Started*`n`n$bullet Preparation checks are running on the Windows desktop; collection has not started."
    }
    $duration = 'unavailable'
    try {
        $elapsed = [DateTimeOffset]::UtcNow - [DateTimeOffset]::Parse($Record.createdAt, [Globalization.CultureInfo]::InvariantCulture)
        if ($elapsed.TotalSeconds -ge 0 -and $elapsed.TotalHours -le 25) {
            $duration = if ($elapsed.TotalHours -ge 1) { '{0}h {1}m' -f [int][Math]::Floor($elapsed.TotalHours), $elapsed.Minutes }
                elseif ($elapsed.TotalMinutes -ge 1) { '{0}m {1}s' -f [int][Math]::Floor($elapsed.TotalMinutes), $elapsed.Seconds }
                else { '{0}s' -f [int][Math]::Floor($elapsed.TotalSeconds) }
        }
    } catch { }
    if ($pipelineMode -and $null -ne $Summary -and $null -ne $Summary.PSObject.Properties['per_source_summaries']) {
        $qualifiedSubsets = @($Summary.per_source_summaries | Where-Object { $null -ne $_.PSObject.Properties['partial'] -and $_.partial -eq $true })
        $subsetOnlyAttention = $qualifiedSubsets.Count -gt 0 -and $ExitCode -eq 0 -and @($Summary.failed_source_keys).Count -eq 0 -and @($Summary.pending_source_keys).Count -eq 0
        $title = if ($Summary.complete -and $ExitCode -eq 0) { 'Completed' } elseif ($subsetOnlyAttention) { 'Verified subset refreshed' } else { 'Needs attention' }
        $statusMark = if ($Summary.complete -and $ExitCode -eq 0) { [char]::ConvertFromUtf32(0x2705) }
            else { [char]::ConvertFromUtf32(0x26A0) + [char]0xFE0F }
        $lines = @('', "$statusMark *CRE pipeline | $title*", '', "$bullet *Duration:* $duration", '')
        $members = @($Summary.per_source_summaries)
        if ($qualifiedSubsets.Count -gt 0) {
            $lines += "$bullet *Complete brokerages:* $($members.Count - $qualifiedSubsets.Count) | *Qualified subsets:* $($qualifiedSubsets.Count)"
        }
        $unverifiableKeys = @()
        if ($null -ne $Summary.PSObject.Properties['unverifiable_source_keys']) { $unverifiableKeys = @($Summary.unverifiable_source_keys) }
        $failedCount = @($Summary.failed_source_keys).Count - $unverifiableKeys.Count
        $unverifiableCount = if ($unverifiableKeys.Count -gt 0) { " | *Unverifiable:* $($unverifiableKeys.Count)" } else { '' }
        $lines += "$bullet *Failed:* $failedCount$unverifiableCount | *Pending:* $(@($Summary.pending_source_keys).Count)"
        if ((-not $Summary.complete -or $ExitCode -ne 0) -and -not $subsetOnlyAttention) {
            $lines += "$bullet Partial result; the selected refresh did not finish successfully. Check the local CRE audit."
        }
        if (@($members | Where-Object {
            $property = $_.PSObject.Properties['transaction_breakdown']
            $null -ne $property -and $null -ne $property.Value
        }).Count -gt 0) {
            $lines += "$bullet Both counts overlap and are included in the For sale and For lease figures."
        }
        $lines += ''
        $displayed = @($members | Select-Object -First 20)
        if ($members.Count -gt 20) {
            $buildoutSubsets = @($qualifiedSubsets | Where-Object { Test-CreBuildoutIdentitySource $_.source_key })
            if ($buildoutSubsets.Count -gt 0) {
                $buildoutKeys = @($buildoutSubsets | ForEach-Object { $_.source_key })
                $otherMembers = @($members | Where-Object { $buildoutKeys -cnotcontains $_.source_key })
                $displayed = @(($buildoutSubsets + $otherMembers) | Select-Object -First 20)
            }
        }
        $firstMember = $true
        foreach ($entry in $displayed) {
            if (-not $firstMember) { $lines += '' }
            $firstMember = $false
            $broker = (Get-CreBrokerageName $entry.source_key).Replace('&', '&amp;').Replace('<', '&lt;').Replace('>', '&gt;')
            $count = ([long]$entry.verified_listings).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
            if ($null -ne $entry.PSObject.Properties['partial'] -and $entry.partial -eq $true) {
                $held = ([long]$entry.held_count).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                if ($entry.source_key -ceq 'matthews') {
                    $sourceHeld = ([long]$entry.source_held_count).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                    $lines += "$bullet *${broker}:* $count existing parents had missing fields filled; $held database identities and $sourceHeld source observations held. Whole brokerage incomplete."
                    $lines += '    Only 12 fields on active existing parents are filled. New IDs, pricing, new children and unsupported fields are not saved; private source evidence is not durable history.'
                    $lines += @(Get-CreMatthewsWarningLines $entry)
                    continue
                }
                if ($entry.source_key -ceq 'jll-investor') {
                    $lines += "$bullet *${broker}:* Verified subset refreshed; $count emitted; $held database identity conflicts held; source exclusions unknown. Whole brokerage incomplete."
                    continue
                }
                $buildoutSubset = Test-CreBuildoutIdentitySource $entry.source_key
                if ($buildoutSubset -or @('colliers','colliers-main','lyon-stahl','franklin-street','nai-global','cushman-wakefield','cbre-dealflow','avison-young','foundry-commercial','essex-realty','matthews') -ccontains $entry.source_key) {
                    if ($buildoutSubset -or $entry.source_key -ceq 'essex-realty') {
                        $lines += "$bullet *$broker* $count listings verified. $held held for identity conflicts. Brokerage coverage is incomplete."
                    } elseif ($entry.source_key -ceq 'foundry-commercial') {
                        $lines += "$bullet *$broker* $count active listings verified by database readback. $held observations held. Brokerage coverage is incomplete."
                    } elseif ($entry.source_key -ceq 'avison-young') {
                        $databaseHeld = ([long]$entry.database_held_count).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                        $lines += "$bullet *$broker* $count active listings verified by database readback. $held source observations held. $databaseHeld database identities held. Brokerage coverage is incomplete."
                    } elseif ($entry.source_key -ceq 'colliers-main') {
                        $reasons = @()
                        if ($entry.unavailable_count -gt 0) { $reasons += "$($entry.unavailable_count) confirmed unavailable (HTTP 404)" }
                        if ($entry.identity_conflict_count -gt 0) { $reasons += "$($entry.identity_conflict_count) held for conflicting property paths" }
                        $unconfirmed = $entry.PSObject.Properties['unconfirmed_count']
                        if ($null -ne $unconfirmed) { $reasons += "$($unconfirmed.Value) held pending confirmation of index omissions" }
                        $lines += "$bullet *${broker}:* $count listings verified. $($reasons -join ', '). Brokerage coverage is incomplete."
                    } else {
                        $lines += "$bullet *${broker}:* Verified subset refreshed; $count emitted; $held held; whole brokerage incomplete."
                    }
                    if ($entry.source_key -ceq 'colliers' -and $null -ne $entry.PSObject.Properties['terminal_stop']) {
                        if ($entry.terminal_stop -ceq 'worker_failed') { $lines += "    A later partial worker failed; earlier verified windows were retained." }
                        elseif ($entry.terminal_stop -ceq 'source_stopped') { $lines += "    Source detail collection stopped; earlier verified windows were retained." }
                    }
                    if ($entry.source_key -ceq 'franklin-street') {
                        $pendingBuildout = ([long]$entry.buildout_pending).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                        $heldObservations = ([long]$entry.held_observations).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                        $lines += "    *Buildout pending:* $pendingBuildout | *Source observations held:* $heldObservations; site and Buildout identities are unresolved and properties may overlap."
                    }
                    if ($entry.source_key -ceq 'nai-global') {
                        $lines += '    New posts with unknown status are excluded from active listing views; source posts can refer to the same property.'
                    }
                    $property = $entry.PSObject.Properties['transaction_breakdown']
                    if ($null -ne $property -and $null -ne $property.Value) {
                        $sale = ([long]$property.Value.sale).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                        $lease = ([long]$property.Value.lease).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                        $both = ([long]$property.Value.both).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                        $lines += "    *For sale:* $sale | *For lease:* $lease | *Both:* $both"
                    } else {
                        $lines += '    *For sale / lease / both:* unavailable'
                    }
                    continue
                }
                $sale = ([long]$entry.transaction_breakdown.sale).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $lease = ([long]$entry.transaction_breakdown.lease).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $both = ([long]$entry.transaction_breakdown.both).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $leaseScope = "whole lease coverage $($entry.whole_lease_coverage)"
                $unknownLine = if ($null -ne $entry.PSObject.Properties['retained_unknown_tenure_count']) { " | *Unknown tenure:* $($entry.retained_unknown_tenure_count)" } else { '' }
                $lines += "$bullet *${broker}:* Verified subset refreshed; $count emitted; $held held`n    *For sale:* $sale | *For lease:* $lease | *Both:* $both$unknownLine`n    $lease verified subset leases; $leaseScope; whole brokerage incomplete."
                continue
            }
            $scopeLabel = if ($null -ne $entry.PSObject.Properties['verified_inventory_only']) { 'property listings' } else { 'listings' }
            $breakdownProperty = $entry.PSObject.Properties['transaction_breakdown']
            if ($null -ne $breakdownProperty -and $null -ne $breakdownProperty.Value) {
                $sale = ([long]$breakdownProperty.Value.sale).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $lease = ([long]$breakdownProperty.Value.lease).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $both = ([long]$breakdownProperty.Value.both).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $lines += "$bullet *${broker}:* $count $scopeLabel verified by database readback`n    *For sale:* $sale | *For lease:* $lease | *Both:* $both"
            } else {
                $lines += "$bullet *${broker}:* $count $scopeLabel verified by database readback`n    *For sale / lease / both:* unavailable"
            }
            if ($null -ne $entry.PSObject.Properties['verified_inventory_only']) {
                $indexCount = ([long]$entry.verified_inventory_only).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $lines += "    *Additional inventory:* $indexCount records checked separately; property details not refreshed."
            }
        }
        if ($members.Count -gt 20) {
            $lines += ''
            $lines += "$bullet $($members.Count - 20) additional verified brokerages are listed in the local CRE audit."
        }
        $lines += ''
        foreach ($key in @($Summary.failed_source_keys | Select-Object -First 20)) {
            $broker = (Get-CreBrokerageName $key).Replace('&', '&amp;').Replace('<', '&lt;').Replace('>', '&gt;')
            if ($null -ne $Summary.PSObject.Properties['unverifiable_source_keys'] -and @($Summary.unverifiable_source_keys) -ccontains $key) {
                $lines += "$bullet *${broker}:* Readback could not be verified; counts unavailable. Check the local CRE audit."
            } else {
                $lines += "$bullet *${broker}:* Failed; verified counts unavailable."
            }
        }
        foreach ($key in @($Summary.pending_source_keys | Select-Object -First 20)) {
            $broker = (Get-CreBrokerageName $key).Replace('&', '&amp;').Replace('<', '&lt;').Replace('>', '&gt;')
            $lines += "$bullet *${broker}:* Pending; verified counts unavailable."
        }
        $text = $lines -join "`n"
        $payload = [ordered]@{ text = $text } | ConvertTo-Json -Compress
        if ([Text.Encoding]::UTF8.GetByteCount($payload) -le 4096) { return $text }
        $details = $text -split "`n"
        $more = "$bullet Additional source details are listed in the local CRE audit."
        for ($end = $details.Count - 2; $end -ge 0; $end--) {
            $text = ($details[0..$end] -join "`n") + "`n$more"
            $payload = [ordered]@{ text = $text } | ConvertTo-Json -Compress
            if ([Text.Encoding]::UTF8.GetByteCount($payload) -le 4096) { return $text }
        }
        return $more
    }
    if ($ExitCode -ne 0) {
        if ($Record.status -eq 'windows_terminal_audit_failed_linux_settlement_unverified') {
            $warning = [char]::ConvertFromUtf32(0x26A0) + [char]0xFE0F
            return "`n$warning *$name | Needs attention*`n`n$bullet *Duration:* $duration`n$bullet The run's audit could not be saved; completion is unverified. Check the local CRE audit."
        }
        $warning = [char]::ConvertFromUtf32(0x26A0) + [char]0xFE0F
        if ($Tier -eq 'monitor' -and $Source -eq 'svn' -and $Record.status -eq 'returned' -and $ExitCode -eq 20) {
            return "`n$warning *$name | Partially completed*`n`n$bullet *Duration:* $duration`n$bullet Some SVN observations were deferred. Check the local CRE audit."
        }
        if ($Tier -eq 'monitor' -and $Source -eq 'svn' -and $Record.status -eq 'returned' -and $ExitCode -eq 22) {
            return "`n$warning *$name | Already processed*`n`n$bullet *Duration:* $duration`n$bullet This artifact was already committed; no new writes were made. Check the original CRE audit."
        }
        if ($Tier -eq 'enrich' -and $Record.status -eq 'returned' -and $ExitCode -eq 20) {
            return "`n$warning *$name | Partially completed*`n`n$bullet *Duration:* $duration`n$bullet Some enrichment completed; other items remain for retry or were deferred. Check the local CRE audit."
        }
        if ($Tier -eq 'enrich' -and $Record.status -eq 'returned' -and $ExitCode -eq 21) {
            return "`n$warning *$name | No items completed*`n`n$bullet *Duration:* $duration`n$bullet Items remain for retry or were deferred. Check the local CRE audit."
        }
        return "`n$warning *$name | Needs attention*`n`n$bullet *Duration:* $duration`n$bullet The Windows run did not finish successfully. Check the local CRE audit; verified listing counts are unavailable."
    }
    if ($null -ne $Summary) {
        $count = ([long]$Summary.verified_listings).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
        $breakdownProperty = $Summary.PSObject.Properties['transaction_breakdown']
        $breakdown = if ($null -ne $breakdownProperty) { $breakdownProperty.Value } else { $null }
        if ($null -ne $breakdown) {
            $sale = ([long]$breakdown.sale).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
            $lease = ([long]$breakdown.lease).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
            $both = ([long]$breakdown.both).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
            $transactionLine = "$bullet *For sale:* $sale | *For lease:* $lease"
            if ([long]$breakdown.both -gt 0) { $transactionLine += "`n$bullet *Both:* $both (included in For sale and For lease)" }
        } else {
            $transactionLine = "$bullet *For sale:* unavailable | *For lease:* unavailable (breakdown not verified)"
        }
        if ($null -ne $Summary.PSObject.Properties['partial'] -and $Summary.partial -eq $true) {
            $held = ([long]$Summary.held_count).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
            if ($Summary.source -ceq 'interra-realty') {
                $inventory = ([long]$Summary.inventory_count).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $success = [char]::ConvertFromUtf32(0x2705)
                return "`n$success *$name | Verified subset refreshed*`n`n$bullet *Duration:* $duration`n$bullet *Inventory:* $inventory observed; $count verified; $held held for legacy URL identity conflicts.`n$transactionLine`n$bullet *Database readback:* passed; no quality regression.`n$bullet *Coverage:* whole brokerage incomplete."
            }
            if ($Summary.source -ceq 'foundry-commercial') {
                if ($Summary.verified_listings -eq 0) {
                    return "`n$warning *$name | No active listings qualified*`n`n$bullet *Duration:* $duration`n$bullet $held observations held.`n$transactionLine`n$bullet *Coverage:* whole brokerage incomplete."
                }
                $success = [char]::ConvertFromUtf32(0x2705)
                return "`n$success *$name | Verified subset refreshed*`n`n$bullet *Duration:* $duration`n$bullet $count active listings verified by database readback; $held observations held.`n$transactionLine`n$bullet *Coverage:* whole brokerage incomplete."
            }
            if ($Summary.source -ceq 'avison-young') {
                $databaseHeld = ([long]$Summary.database_held_count).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $headline = if ($Summary.verified_listings -eq 0) {
                    ([char]::ConvertFromUtf32(0x26A0) + [char]0xFE0F) + " *$name | Needs attention*"
                } else {
                    [char]::ConvertFromUtf32(0x2705) + " *$name | Verified subset refreshed*"
                }
                return "`n$headline`n`n$bullet *Duration:* $duration`n$bullet $count active listings verified by database readback. $held source observations held. $databaseHeld database identities held.`n$transactionLine`n$bullet *Coverage:* whole brokerage incomplete."
            }
            if ($Summary.source -ceq 'matthews') {
                $sourceHeld = ([long]$Summary.source_held_count).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
                $warningText = @(Get-CreMatthewsWarningLines $Summary) -join "`n"
                if ($warningText) { $warningText = "`n$warningText" }
                $success = [char]::ConvertFromUtf32(0x2705)
                return "`n$success *$name | Verified subset refreshed*`n`n$bullet *Duration:* $duration`n$bullet $count existing parents had missing fields filled; $held database identities and $sourceHeld source observations held.`n$bullet Only 12 fields on active existing parents are filled. New IDs, pricing, new children and unsupported fields are not saved; private source evidence is not durable history.`n$bullet *Database readback:* passed; no quality regression.`n$bullet *Coverage:* whole brokerage incomplete.$warningText"
            }
            if ($Summary.source -ceq 'jll-investor') {
                $success = [char]::ConvertFromUtf32(0x2705)
                return "`n$success *$name | Verified subset refreshed*`n`n$bullet *Duration:* $duration`n$bullet $count emitted; $held database identity conflicts held; source exclusions unknown.`n$transactionLine`n$bullet *Database readback:* passed; no quality regression.`n$bullet *Coverage:* whole brokerage incomplete."
            }
            $inventory = ([long]$Summary.inventory_count).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
            $leaseLine = "$lease verified subset leases; whole lease coverage $($Summary.whole_lease_coverage)"
            if ($null -ne $Summary.PSObject.Properties['retained_unknown_tenure_count']) {
                $transactionLine += "`n$bullet *Unknown tenure:* $($Summary.retained_unknown_tenure_count)"
            }
            $success = [char]::ConvertFromUtf32(0x2705)
            return "`n$success *$name | Verified subset refreshed*`n`n$bullet *Duration:* $duration`n$bullet *Inventory:* $inventory; $count emitted; $held held`n$transactionLine`n$bullet $leaseLine`n$bullet *Database readback:* passed; no quality regression.`n$bullet *Coverage:* whole brokerage incomplete."
        }
        $coverageLine = ''
        if ($null -ne $Summary.PSObject.Properties['baseline_hold_retained'] -and $Summary.baseline_hold_retained -eq $true) {
            $coverageLine = "`n$bullet *Coverage:* historical baseline hold retained; additive refresh only."
        }
        $inventoryLine = ''
        $countLabel = 'Listings verified'
        if ($null -ne $Summary.PSObject.Properties['verified_inventory_only']) {
            $countLabel = 'Property listings verified'
            $indexCount = ([long]$Summary.verified_inventory_only).ToString('N0', [Globalization.CultureInfo]::InvariantCulture)
            $inventoryLine = "`n$bullet *Additional inventory:* $indexCount records checked separately; property details not refreshed."
        }
        $success = [char]::ConvertFromUtf32(0x2705)
        return "`n$success *$name | Completed*`n`n$bullet *Duration:* $duration`n$bullet *${countLabel}:* $count unique properties`n$transactionLine`n$bullet *Database readback:* passed; no quality regression.$inventoryLine$coverageLine"
    }
    $warning = [char]::ConvertFromUtf32(0x26A0) + [char]0xFE0F
    return "`n$warning *$name | Could not be verified*`n`n$bullet *Duration:* $duration`n$bullet Verified listing total and sale/lease counts are unavailable. Check the local CRE audit for details."
}

$script:notificationAttempted = @{ Start = $false; Terminal = $false }
function Set-CreNotification {
    param([System.Collections.IDictionary]$Record, [string]$AttemptId, [int]$ExitCode,
        [ValidateSet('Start','Terminal')][string]$Phase = 'Terminal')
    $field = if ($Phase -eq 'Start') { 'notificationStart' } else { 'notification' }
    if ($Phase -eq 'Start' -and $NotificationMode -ne 'StartFinish') { return }
    if ($Phase -eq 'Terminal' -and $ExitCode -eq 0 -and $NotificationMode -eq 'Failure') {
        $Record[$field] = [ordered]@{ Status = 'not_attempted'; Reason = 'successful_invocation' }
        return
    }
    if ($script:notificationAttempted[$Phase]) { return }
    $script:notificationAttempted[$Phase] = $true
    if (-not $AlertWebhookFile) {
        $Record[$field] = [ordered]@{ Status = 'not_configured'; Reason = 'not_configured' }
        return
    }
    try {
        $notificationPath = Join-Path $PSScriptRoot 'CreWindowsNotification.cs'
        $notificationBytes = [IO.File]::ReadAllBytes($notificationPath)
        $hash = [Security.Cryptography.SHA256]::Create()
        try { $notificationSha = [BitConverter]::ToString($hash.ComputeHash($notificationBytes)).Replace('-', '').ToLowerInvariant() }
        finally { $hash.Dispose() }
        if ('CreWindowsNotification.Sender' -as [type]) {
            if (-not ('CreWindowsNotification.Identity' -as [type]) -or [CreWindowsNotification.Identity]::Sha256 -cne $notificationSha) { throw 'Cached notification helper identity differs.' }
        } else {
            $notificationSource = (New-Object Text.UTF8Encoding($false, $true)).GetString($notificationBytes)
            Add-Type -TypeDefinition ($notificationSource + "`nnamespace CreWindowsNotification { public static class Identity { public const string Sha256 = ""$notificationSha""; } }")
        }
        $curl = (Get-Command curl.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
        $summary = $null
        if ($Phase -eq 'Terminal' -and ($ExitCode -eq 0 -or $Pipeline)) {
            $Record['notificationSummaryStatus'] = 'unavailable'
            try { $summary = Get-CreVerifiedSummary $Record $AttemptId }
            catch { $Record['notificationSummaryUnavailable'] = $true }
            if ($null -ne $summary) { $Record['notificationSummaryStatus'] = 'verified' }
        }
        $text = Get-CreNotificationText $Record $Phase $ExitCode $summary
        $payload = [ordered]@{ text = $text } | ConvertTo-Json -Compress
        $repository = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../../..'))
        $Record[$field] = [CreWindowsNotification.Sender]::Send($AlertWebhookFile, $repository, $curl, $payload)
    } catch {
        $Record[$field] = [ordered]@{ Status = 'failed'; Reason = 'notification_unavailable'; NativeSettlement = 'unverified' }
    }
}

if ($CheckOnly) {
    try {
        $admission = Get-CreAdmission
        $admission | ConvertTo-Json
        if (-not $admission.admitted) { exit 75 }
        exit 0
    } catch { Write-Error 'Windows admission telemetry failed.' -ErrorAction Continue; exit 1 }
}

# This audit is informational, never Linux ownership or settlement authority.
$auditDir = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../out/windows-launcher'))
$basename = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ') + '-' + [Guid]::NewGuid().ToString('N')
$auditPath = Join-Path $auditDir ($basename + '.json')
$stdoutPath = Join-Path $auditDir ($basename + '.stdout.log')
$stderrPath = Join-Path $auditDir ($basename + '.stderr.log')
$record = [ordered]@{
    createdAt = [DateTime]::UtcNow.ToString('o')
    admitBaselineHoldAdditively = [bool]$AdmitBaselineHoldAdditively
    admitDaumVerifiedSubset = [bool]$AdmitDaumVerifiedSubset
    tier = $Tier; source = $selectedSourceArgument; pipeline = [bool]$Pipeline; sourceWorkers = $resolvedSourceWorkers; expectedSha = $ExpectedSha; apply = [bool]$Apply
    windowsInvocationId = [Guid]::NewGuid().ToString('N')
    status = 'admission_pending'; dispatch = 'not_attempted'
    nativeExitCode = $null; wrapperExitCode = $null; linuxSettlement = 'unverified'; linuxLocalProcessSettlement = 'unverified'
    notificationMode = $NotificationMode
    notificationStart = [ordered]@{ Status = 'not_attempted'; Reason = 'invocation_pending' }
    notification = [ordered]@{ Status = 'not_attempted'; Reason = 'invocation_pending' }
    stdoutPath = $stdoutPath; stderrPath = $stderrPath; byteLimitPerStream = 1048576
}
if ($DaumSubsetPolicy -cne 'tenure-only-v1') { $record['daumSubsetPolicy'] = $DaumSubsetPolicy }
if ($Tier -eq 'series') {
    $record['workDeadlineSeconds'] = $WorkDeadlineSeconds
    $record['acknowledgeDatabaseWrites'] = [bool]$AcknowledgeDatabaseWrites
}
try {
    New-Item -ItemType Directory -Path $auditDir -Force | Out-Null
    Write-CreAudit $auditPath $record
} catch {
    Write-Error 'Windows initial audit publication failed; no dispatch attempted.' -ErrorAction Continue
    $record.status = 'windows_initial_audit_failed_linux_settlement_unverified'
    $record.wrapperExitCode = 1
    Set-CreNotification $record $basename 1
    if ($AlertWebhookFile) { try { Write-CreAudit $auditPath $record } catch { } }
    exit 1
}
Write-Output "Windows audit: $auditPath"
Write-Output "Windows stdout: $stdoutPath"
Write-Output "Windows stderr: $stderrPath"
$result = 1
try {
    if (-not $selectedSourceArgument -or -not $ExpectedSha) { throw 'Required invocation identity missing.' }
    if ($Tier -eq 'series') {
        if (-not $PSBoundParameters.ContainsKey('WorkDeadlineSeconds') -or -not $AcknowledgeDatabaseWrites) {
            throw 'Series requires an explicit work budget and database-write acknowledgement.'
        }
        foreach ($incompatible in @('Apply', 'Batch', 'DeadlineSeconds')) {
            if ($PSBoundParameters.ContainsKey($incompatible)) { throw 'Incremental-only option supplied for series.' }
        }
    } elseif ($PSBoundParameters.ContainsKey('WorkDeadlineSeconds') -or $PSBoundParameters.ContainsKey('AcknowledgeDatabaseWrites')) {
        throw 'Series-only option supplied for incremental tier.'
    }
    if ($NotificationMode -eq 'StartFinish' -and -not $AlertWebhookFile) {
        throw 'Lifecycle notification requires a private webhook-file reference.'
    }
    if ($NotificationMode -eq 'StartFinish') {
        & (Join-Path $PSScriptRoot 'Test-CreNotificationConfig.ps1') -AlertWebhookFile $AlertWebhookFile -Quiet
        $record['notificationConfig'] = [ordered]@{ configured=($LASTEXITCODE -eq 0); networkCalled=$false }
        if (-not $record.notificationConfig.configured) {
            $record.status = 'notification_config_refused_no_dispatch'
            throw 'Private notification configuration is invalid.'
        }
    }
    Set-CreNotification $record $basename 0 -Phase Start
    if (-not (Wait-CreStartupAdmission $record $auditPath -RecoverDocker:($Tier -eq 'series'))) {
        # Preserve ordinary launch refusal exit 1; CheckOnly still uses 75.
    } else {
        $record.status = 'admitted'
        $admissionUnixMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
        $record['windowsAdmissionUnixMs'] = $admissionUnixMs
        $wsl = (Get-Command wsl.exe -CommandType Application -ErrorAction Stop |
            Select-Object -First 1).Source
        $helperPath = Join-Path $PSScriptRoot 'CreNativeCapture.cs'
        # Hash exactly the bytes decoded/compiled, and reject a stale cached type
        # when invoked from a reusable host. Prefer a fresh -NoProfile -File host.
        $helperBytes = [IO.File]::ReadAllBytes($helperPath)
        $hash = [Security.Cryptography.SHA256]::Create()
        try { $helperSha = [BitConverter]::ToString($hash.ComputeHash($helperBytes)).Replace('-', '').ToLowerInvariant() }
        finally { $hash.Dispose() }
        $helperSource = (New-Object Text.UTF8Encoding($false, $true)).GetString($helperBytes)
        if ('CreWindowsCapture.Capture' -as [type]) {
            if (-not ('CreWindowsCapture.Identity' -as [type]) -or [CreWindowsCapture.Identity]::Sha256 -cne $helperSha) {
                throw 'Cached capture helper identity differs.'
            }
        } else {
            Add-Type -TypeDefinition ($helperSource + "`nnamespace CreWindowsCapture { public static class Identity { public const string Sha256 = ""$helperSha""; } }")
        }
        $record['captureHelperSha256'] = $helperSha
        $hash = [Security.Cryptography.SHA256]::Create()
        try {
            $record['launcherFileSha256Observed'] = [BitConverter]::ToString($hash.ComputeHash([IO.File]::ReadAllBytes($PSCommandPath))).Replace('-', '').ToLowerInvariant()
        } finally { $hash.Dispose() }
        $collector = $LinuxRepo.TrimEnd('/') + '/scripts/firecrawl-ops/cre_collector'
        $arguments = @('-d', $Distro, '-u', $LinuxUser, '--exec', 'env',
            'FIRECRAWL_API_URL=http://127.0.0.1:3002', 'python3',
            "$collector/cre_guarded_tier.py", $Tier, '--source', $selectedSourceArgument,
            '--expected-sha', $ExpectedSha, '--batch', "$Batch",
            '--deadline-seconds', "$DeadlineSeconds", '--env-file', $LinuxEnvFile,
            '--windows-admission-unix-ms', "$admissionUnixMs")
        $runPrefix = "$collector/out/guarded-tiers/"
        if ($Tier -eq 'series') {
            $arguments = @('-d', $Distro, '-u', $LinuxUser, '--exec', 'env',
                'FIRECRAWL_API_URL=http://127.0.0.1:3002',
                "JLL_DETAIL_CONCURRENCY=$([Math]::Min($Concurrency, 2))", "JLL_INVESTOR_DETAIL_CONCURRENCY=$([Math]::Min($Concurrency, 2))",
                'CUSHMAN_DETAIL_CONCURRENCY=1', 'COLLIERS_MAIN_COVEO_ENABLE=1',
                'COLLIERS_MAIN_DETAIL_CONCURRENCY=1', 'COLLIERS_MAIN_DETAIL_START_INTERVAL_MS=3000',
                'COLLIERS_MAIN_CHALLENGE_COOLDOWN_MS=60000', 'NAI_ENUMERATION_CONCURRENCY=1',
                'python3', "$collector/cre_checkpoint_series.py",
                '--sources', $selectedSourceArgument, '--concurrency', [string]$Concurrency, '--nice', '15',
                '--page-cap', [string]$PageCap, '--attempts-per-source', [string][int]$AttemptsPerSource, '--max-resource-recoveries-per-source', '0',
                '--max-host-cpu-percent', '90', '--cpu-sustain-seconds', '30', '--cpu-sample-seconds', '2',
                '--memory-sustain-seconds', '20', '--memory-sample-seconds', '2',
                '--expected-sha', $ExpectedSha, '--windows-admission-unix-ms', "$admissionUnixMs", '--windows-invocation-id', $record.windowsInvocationId,
                '--work-deadline-seconds', "$WorkDeadlineSeconds", '--env-file', $LinuxEnvFile)
            if ($Pipeline) { $arguments += @('--pipeline', '--source-workers', "$resolvedSourceWorkers") }
            if ($AdmitBaselineHoldAdditively) { $arguments += '--admit-baseline-hold-additively' }
            if ($AdmitDaumVerifiedSubset) { $arguments += '--admit-daum-verified-subset' }
            if ($AdmitDaumVerifiedSubset) { $arguments += @('--daum-subset-policy', $DaumSubsetPolicy) }
            foreach ($key in $selectedAdmissionKeys) { $arguments += @('--admit-current-inventory-source', $key) }
            $runPrefix = "$collector/out/checkpoint-series/"
        } elseif ($Apply) { $arguments += '--apply' }
        # Pending is durably published before helper entry. An exception/crash
        # thereafter may have dispatched; it never proves no Linux work started.
        $record.dispatch = 'pending'
        Write-CreAudit $auditPath $record
        # No detach, kill or forced WSL exit. Linux owns its independent deadline.
        $capture = [CreWindowsCapture.Capture]::Run($wsl, $arguments, $stdoutPath, $stderrPath,
            $runPrefix)
        $record['capture'] = $capture
        if ($capture.StartAttempted) { $record.dispatch = 'attempted' }
        if ($null -ne $capture.NativeExitCode) {
            $record.dispatch = 'returned'
            $record.nativeExitCode = $capture.NativeExitCode
            $record['exitCode'] = $capture.NativeExitCode # Existing audit compatibility.
            $record['returnedAt'] = [DateTime]::UtcNow.ToString('o')
        }
        if ($capture.Failed) { $record.status = 'windows_capture_failed_linux_settlement_unverified' }
        else { $record.status = 'returned'; $result = [int]$capture.NativeExitCode }
    }
} catch {
    # Fixed diagnostics: never dump child argv, environment or exception text.
    if ($record.status -eq 'local_api_not_ready_no_dispatch') {
        Write-Error 'Local Firecrawl API was not ready within the startup budget; no Linux work was dispatched.' -ErrorAction Continue
    } elseif ($record.status -eq 'notification_config_refused_no_dispatch') {
        Write-Error 'Private Windows notification configuration is invalid; no Linux work was dispatched.' -ErrorAction Continue
    } else {
        $record.status = 'windows_launcher_failed_linux_settlement_unverified'
        Write-Error 'Windows admission or launcher failed; inspect the audit and Linux recovery state.' -ErrorAction Continue
    }
}
try {
    $localProof = Get-CreLocalSeriesSettlement $record $basename
    if ($null -ne $localProof) {
        $record.linuxLocalProcessSettlement = 'confirmed'
        $record['linuxLocalProcessSettlementEvidence'] = $localProof
    }
} catch { } # Observational readback must never change the operation result.
$record.wrapperExitCode = $result
if ($NotificationMode -eq 'Failure' -and ($result -eq 0 -or -not $AlertWebhookFile)) {
    Set-CreNotification $record $basename $result
}
try { Write-CreAudit $auditPath $record }
catch {
    Write-Error 'Windows terminal audit publication failed; prior receipt remains incomplete.' -ErrorAction Continue
    $result = 1
    $record.wrapperExitCode = $result
    $record.status = 'windows_terminal_audit_failed_linux_settlement_unverified'
}
if ($result -ne 0 -or $NotificationMode -eq 'StartFinish') {
    Set-CreNotification $record $basename $result
    # Notification publication is best effort and never changes the tier exit.
    if ($AlertWebhookFile) {
        try { Write-CreAudit $auditPath $record }
        catch { Write-Error 'Windows post-notification audit publication failed; the prior receipt may omit the notification outcome.' -ErrorAction Continue }
    }
}
exit $result
