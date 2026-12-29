# Run a locally built release with an extracted trusted runtime, isolated profile and fake transport.
param([Parameter(Mandatory)][string]$Runtime, [switch]$UsePackagedCode)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$source = (Resolve-Path -LiteralPath $Runtime).Path
$work = (New-Item -ItemType Directory -Path (Join-Path $root ".tools/qa/restart-$([guid]::NewGuid())")).FullName
$profileDir = (New-Item -ItemType Directory -Path "$work/isolated").FullName
$null = New-Item -ItemType File -Path "$profileDir/.orchard-qa"
$binary = "$work/Orchard.exe"
$runtimeDir = "$work/icloud"
Copy-Item -LiteralPath $source -Destination $runtimeDir -Recurse
if (Test-Path -LiteralPath "$source/../vcruntime140.dll") {
    Copy-Item -LiteralPath "$source/../vcruntime140.dll" -Destination $work
}
if ($UsePackagedCode) {
    Copy-Item -LiteralPath "$source/../Orchard.exe" -Destination $binary
} else {
    Copy-Item -LiteralPath "$root/target/release/orchard.exe" -Destination $binary
    foreach ($module in (Get-ChildItem -LiteralPath $runtimeDir -Filter '*.py' -File)) {
        Copy-Item -LiteralPath "$root/providers/icloud/$($module.Name)" -Destination $module.FullName
    }
}
Rename-Item -LiteralPath "$runtimeDir/bridge.py" -NewName qa_bridge.py
Copy-Item -LiteralPath "$root/tests/restart_provider.py" -Destination "$runtimeDir/bridge.py"
$vars = @{LOCALAPPDATA=$profileDir; ORCHARD_RESTART_CASE='seed'; Path="$env:SystemRoot\system32;$env:SystemRoot"}
$seed = Start-Process -FilePath "$runtimeDir/python.exe" -ArgumentList '-B','bridge.py' -WorkingDirectory $runtimeDir -WindowStyle Hidden -Environment $vars -PassThru -Wait
if ($seed.ExitCode -ne 0) {throw 'Failed to seed synthetic DPAPI profile'}
Write-Output "QA directory $work"
foreach ($case in 'renew','restart','offline','recover','expired','locked','partial','challenge','refused','untrusted','after_rotation') {
    $vars.ORCHARD_RESTART_CASE=$case
    $done = "$profileDir/$case.json"
    $lock = $null
    if ($case -eq 'locked') {
        $lock = [IO.File]::Open("$profileDir/Orchard/icloud.lock",'OpenOrCreate','ReadWrite','None')
    }
    $proc = Start-Process -FilePath $binary -WorkingDirectory $work -WindowStyle Hidden -Environment $vars -PassThru
    try {
        if ($lock) { Start-Sleep -Milliseconds 1550; $lock.Dispose() }
        for ($i=0; $i -lt 600; $i++) {
            if ($proc.HasExited -or (Test-Path -LiteralPath $done)) { break }
            Start-Sleep -Milliseconds 100
        }
        if (!(Test-Path -LiteralPath $done)) {throw "No reply after startup: $case"}
        $reply = Get-Content -LiteralPath $done -Raw | ConvertFrom-Json
        Write-Output "$case $($reply[0]) $($reply[1] -join ',')"
        $expected = switch ($case) {'offline' {'network'} 'expired' {'auth'} 'challenge' {'auth'} 'refused' {'auth'} default {'ok'}}
        if ($reply[0] -ne $expected -or (Test-Path -LiteralPath "$profileDir/forbidden")) {throw "Unexpected auth behavior: $case"}
        $expectedCalls = if ($case -in @('renew','expired','partial','refused','untrusted')) {
            'validate,accountLogin'
        } else { 'validate' }
        if (($reply[1] -join ',') -ne $expectedCalls) {throw "Unexpected token exchange count: $case"}
        Start-Sleep -Milliseconds 300
        $proc.Refresh()
        if (!$proc.Responding -or !$proc.MainWindowHandle) {throw 'No responsive window'}
    } finally {
        if ($lock) {$lock.Dispose()}
        if (!$proc.HasExited) {
            $null = $proc.CloseMainWindow()
            if (!$proc.WaitForExit(7000)) { $proc.Kill(); throw 'Window did not close' }
        }
    }
    if ($proc.ExitCode -ne 0) {throw 'Non-zero exit'}
}
Write-Output 'PASS offline Windows release restarts'
