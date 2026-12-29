# PowerShell 7. Run only with a trusted, locally built installer and verified portable tree.
param([Parameter(Mandatory)][string]$Installer, [Parameter(Mandatory)][string]$Portable)
$ErrorActionPreference = 'Stop'
$setup = (Resolve-Path -LiteralPath $Installer).Path
$source = (Resolve-Path -LiteralPath $Portable).Path
$uninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{D22788C6-FF46-4A04-9230-F60F90216D78}_is1'
foreach ($hive in 'HKCU:', 'HKLM:') {
    if (Test-Path -LiteralPath "$hive\$uninstallKey") { throw 'An existing installation is registered' }
}
$workspace = Split-Path -Parent $PSScriptRoot
$qa = (New-Item -ItemType Directory -Path "$workspace\.tools\qa\install-$([guid]::NewGuid())").FullName
$dest = "$qa\App"
$uninstaller = "$dest\unins000.exe"
$flags = @('/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART')
$arguments = $flags + @('/NOICONS',"/DIR=""$dest""","/LOG=""$qa\install.log""")
try {
    $install = Start-Process -FilePath $setup -WindowStyle Hidden -Wait -PassThru -ArgumentList $arguments
    if ($install.ExitCode -ne 0 -or !(Test-Path -LiteralPath $uninstaller)) { throw "Setup failed. See $qa" }
    $files = Get-ChildItem -File -Recurse -LiteralPath $source
    foreach ($file in $files) {
        $relative = [IO.Path]::GetRelativePath($source,$file.FullName)
        $target = Join-Path $dest $relative
        if ((Get-FileHash -LiteralPath $file.FullName).Hash -ne (Get-FileHash -LiteralPath $target).Hash) {
            throw "Mismatch in $relative"
        }
    }
    Write-Output "Installed $($files.Count) verified files"
    & "$PSScriptRoot\check_window.ps1" -Executable "$dest\Orchard.exe"
} finally {
    if (Test-Path -LiteralPath $uninstaller -PathType Leaf) {
        $remove = Start-Process -FilePath $uninstaller -WindowStyle Hidden -Wait -PassThru -ArgumentList ($flags + "/LOG=""$qa\uninstall.log""")
        if ($remove.ExitCode -ne 0) { throw "Removal failed. See $qa" }
    }
}
if ((Test-Path -LiteralPath "$dest\Orchard.exe") -or (Test-Path -LiteralPath "HKCU:\$uninstallKey")) {
    throw "Residual app or registration. See $qa"
}
Write-Output "Uninstall verified. Test directory $qa"
