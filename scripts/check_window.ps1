# PowerShell 7. Only exercise the trusted build launched with an isolated profile.
param([Parameter(Mandatory)][string]$Executable)
$ErrorActionPreference = 'Stop'
$binary = (Resolve-Path -LiteralPath $Executable).Path
$directory = Split-Path -Parent $binary
$workspace = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$storage = (New-Item -ItemType Directory -Path (Join-Path $workspace ".tools/qa/window-$([guid]::NewGuid())")).FullName
if (-not ('OrchardWindowProbe' -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class OrchardWindowProbe {
    [DllImport("dwmapi.dll")]
    public static extern int DwmGetWindowAttribute(IntPtr window, uint key, out int value, uint size);
    [DllImport("shell32.dll", CharSet=CharSet.Unicode)]
    public static extern uint ExtractIconExW(string filename, int index, IntPtr large, IntPtr small, uint count);
}
"@
}
$count = [OrchardWindowProbe]::ExtractIconExW($binary,-1,[IntPtr]::Zero,[IntPtr]::Zero,0)
if ($count -eq 0 -or $count -eq [uint32]::MaxValue) { throw "No icon in executable" }
Write-Output "Executable icon groups: $count"
$proc = Start-Process -FilePath $binary -WorkingDirectory $directory -WindowStyle Hidden -PassThru -Environment @{
    LOCALAPPDATA=$storage
    Path="$env:SystemRoot\system32;$env:SystemRoot"
}
try {
    $database = Join-Path $storage 'Orchard/orchard.sqlite3'
    for ($i=0; $i -lt 45; $i++) {
        Start-Sleep -Milliseconds 350
        $proc.Refresh()
        if ($proc.HasExited -or ($proc.MainWindowHandle -ne 0 -and (Test-Path -LiteralPath $database))) { break }
    }
    if ($proc.HasExited -or !$proc.Responding -or $proc.MainWindowHandle -eq 0 -or !(Test-Path -LiteralPath $database)) {
        throw 'Window did not respond or create isolated local database'
    }
    Write-Output 'Responsive window and isolated database verified'
    if ([Environment]::OSVersion.Version.Build -ge 22000) {
        $preference = 0
        for ($i=0; $i -lt 20; $i++) {
            $proc.Refresh()
            $hr = [OrchardWindowProbe]::DwmGetWindowAttribute($proc.MainWindowHandle,33,[ref]$preference,4)
            if ($hr -eq 0 -and $preference -eq 2) { break }
            Start-Sleep -Milliseconds 100
        }
        if ($hr -ne 0 -or $preference -ne 2) { throw "Corner preference check failed: HRESULT=$hr preference=$preference" }
        Write-Output 'Windows DWM confirms DWMWCP_ROUND'
    } else {
        Write-Output 'Window corner preference unavailable on this Windows version'
    }
} finally {
    if (!$proc.HasExited) {
        $null = $proc.CloseMainWindow()
        if (!$proc.WaitForExit(7000)) {
            $proc.Kill()
            throw 'Test window did not close'
        }
    }
}
if ($proc.ExitCode -ne 0) { throw "Non-zero exit code: $($proc.ExitCode)" }
Write-Output 'Clean exit'
