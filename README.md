<img src="ui/orchard.png" width="84" alt="Orchard">

# Orchard Calendar

**English** · [简体中文](README.zh-CN.md) · [GitHub Releases](https://github.com/CharlesTS/orchard/releases) · [v0.1.0 release notes](docs/RELEASE-v0.1.0.md)

![Windows 11 x64](https://img.shields.io/badge/Windows_11-x64-08795D) ![Desktop](https://img.shields.io/badge/Rust-Slint-075943)

A Windows calendar for people who also use an iPhone. See local plans and iCloud calendars together, edit reminders in a side panel, and check changes before they reach iCloud. The current interface is in Simplified Chinese.

![Calendar with simulated calendars and events](docs/images/calendar.png)

## Get started

1. Close earlier versions and back up `%LOCALAPPDATA%\Orchard`. Use Windows 11 x64 with the [Microsoft Visual C++ x64 runtime](https://aka.ms/vc14/vc_redist.x64.exe). Windows 10 has not been tested.
2. Choose the **amd64 setup EXE** for a per-user installation or extract the **windows-x64 ZIP** into a new folder. Check `Get-FileHash .\<filename> -Algorithm SHA256` against the release checksums. The builds are unsigned. Keep Windows security checks enabled.
3. Launch `Orchard.exe` with the entire folder intact. Select a day, choose **新建** and save to **本机**. No account, separate Python installation or AI service is required for local use.

The portable build uses the same Windows profile as the installer. Local items are stored in plain SQLite (`orchard.sqlite3`). Uninstalling keeps your data. Close the app before backing up.

## Work with iCloud

Open **iCloud 账户** and choose the correct region, including **中国大陆** for mainland China accounts.

| Service | Sign-in | What to try |
| --- | --- | --- |
| Calendar | [App-specific password](https://support.apple.com/en-us/102654) via CalDAV | Pick a writable calendar, preview a new event, confirm, and check it on your phone. |
| Reminders | Apple Account password and verification when requested by PyiCloud | Edit a test reminder's due time, priority, notes or supported repeat rule. Confirm the preview and wait for **已回读核验**. |

Scroll through weeks, search, or hide individual sources without removing them from sync. Settings include system, light and dark appearance. The images use simulated data.

![Reminder details with simulated data](docs/images/reminders.png)

- PyiCloud uses unofficial interfaces. Orchard is independent of Apple. Access can change or expire. Automatic refresh is not real-time delivery. Verify important events on an Apple device.
- Windows DPAPI protects the app-specific password, trusted session, cloud snapshot contents and AI key. Orchard does not persist the Apple Account password or verification codes. Signing out clears cloud state separately from local plans and AI settings.
- Cached records are read-only until verified online. Some manually ordered lists support edits to existing items only. Shared or complex records may be read-only. Urgent switches require eligible timed reminders and available cloud metadata. Orchard does not sound urgent alarms on Windows.
- Limits are 4,096 collections per service and 2,000 records per read. If a write result is unknown, refresh and check it before trying again.

## Optional AI planning

In **Settings → AI API 设置**, enter an HTTPS base URL such as `https://api.deepseek.com` or a full OpenAI-compatible `/chat/completions` URL, a supported model ID and your own key. The provider must accept non-streaming requests and `max_tokens`. **连接测试** and generation may incur charges.

Try “明天上午十点安排一小时评审，九点提醒我准备材料” in **AI 规划**. Generation sends your input, local time and time zone, instructions and model parameters. Existing entries, source catalogs and iCloud credentials are not attached. Avoid sensitive input. Review dates, destination and conflicts locally, edit or deselect drafts, then confirm once. Conflict checks cover loaded records and the first occurrence of recurring plans. Check each result before retrying failures.

## Build and test

Use Windows x64, stable Rust MSVC, Visual Studio C++ Build Tools with the Windows SDK, and [uv](https://docs.astral.sh/uv/). Run from the project root.

```powershell
uv sync --project providers/icloud --locked --python 3.12
cargo build --release --locked
cargo test --workspace --locked
uv run --project providers/icloud --locked pytest providers/icloud/tests
New-Item -ItemType Directory -Force .tools/qa
uv run --project providers/icloud --locked python scripts/ui_regression.py --repeat 1
uv run --no-project --python 3.12 python scripts/package.py
```

The last step builds a complete working folder inside a ZIP in `dist/`. For installer builds and offline verification see the [release guide](docs/RELEASE-v0.1.0.md).

## Contribute

Report reproducible problems with the version, Windows build and fictional examples. Include an offline regression test with fixes. Read [Security](SECURITY.md) before reporting sensitive issues.

## Licensing

Copyright (c) 2026 CharlesTS. Orchard's own code is available under the [MIT License](LICENSE). You may include the app icon when building and distributing Orchard. The [brand notice](NOTICE) covers the icon separately. MIT grants no independent icon reuse or trademark rights.

Built with [Slint](https://slint.dev/) under its Royalty-free 2.0 desktop terms. Keep the AboutSlint attribution and [third-party notices](THIRD-PARTY.md) with redistributed builds.
