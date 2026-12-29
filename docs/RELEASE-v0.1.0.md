# Orchard Calendar · Orchard 果园日历 0.1.0

[English guide](../README.md) · [中文使用说明](../README.zh-CN.md)

The Windows x64 release retains the data format and functionality of Alpha 13.4. Its new icon appears in the app and installer. Back up the profile before replacing an earlier build. The ZIP contains the same application files as the per-user installer. Keep the runtime directory with the executable.

Windows x64 版本沿用 Alpha 13.4 的数据格式和功能。新图标用于应用和安装器。升级前请先关闭已有实例并备份用户目录。安装版与便携版使用同一份程序文件和用户数据目录，不建议同时运行。

| File | Purpose / 用途 |
| --- | --- |
| `Orchard-0.1.0-windows-amd64-setup.exe` | Per-user installer / 当前用户安装器 |
| `Orchard-0.1.0-windows-x64.zip` | Extract before launching / 完整解压后运行 |
| `Orchard-0.1.0-source.zip` | Build inputs and tests / 源码与测试 |
| `Orchard-0.1.0-SHA256SUMS.txt` | SHA-256 checksums / 文件校验值 |

## Offline verification · 离线验证

Use PowerShell 7.4 or later on Windows 11 x64 after the README build steps. For the installer use Inno Setup 7 with Simplified Chinese language support. The test installer registers and unregisters a per-user application. Use a disposable profile without an existing installation. Run only trusted builds.

完成 README 构建步骤后，在 Windows 11 x64 和 PowerShell 7.4 或更新版本中运行。安装器需要含简体中文语言文件的 Inno Setup 7。安装测试会注册并卸载当前用户应用，请使用没有旧安装的测试环境，只运行可信构建。

```powershell
$name = 'Orchard-0.1.0-windows-x64'
$out = "$PWD\.tools\qa\verify-$([guid]::NewGuid())"
$app = "$out\$name"
uv run --no-project --python 3.12 python scripts/check_zip.py "dist\$name.zip" "$out"
.\scripts\check_window.ps1 -Executable "$app\Orchard.exe"
.\scripts\check_release_restart.ps1 -Runtime "$app\icloud" -UsePackagedCode
& "$app\icloud\python.exe" -B -X utf8 scripts/check_packaged_reminders.py
ISCC.exe "/DAppDir=$app" scripts\orchard.iss
$setup = 'dist\Orchard-0.1.0-windows-amd64-setup.exe'
uv run --no-project --python 3.12 python scripts/check_icons.py "$app\Orchard.ico" "$app\Orchard.exe" $setup
.\scripts\check_installer.ps1 -Installer $setup -Portable $app
```

Offline fixtures exercise the UI, mock network failures and verify session recovery. They cannot validate service availability, live account access, iPhone alerts or paid model behavior. The binaries are unsigned. Review [third-party terms](../THIRD-PARTY.md) before distribution.

自动化使用模拟服务覆盖交互、网络故障和会话恢复。真实账户、iPhone 响铃及付费模型需另行实测。程序未签名。分发前请审阅[第三方条款](../THIRD-PARTY.md)。
