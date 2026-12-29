<img src="ui/orchard.png" width="84" alt="Orchard">

# Orchard 果园日历

[English](README.md) · **简体中文** · [GitHub 发布页](https://github.com/CharlesTS/orchard/releases) · [v0.1.0 版本说明](docs/RELEASE-v0.1.0.md)

![Windows 11 x64](https://img.shields.io/badge/Windows_11-x64-08795D) ![Desktop](https://img.shields.io/badge/Rust-Slint-075943)

在 Windows 上管理本机安排和 iPhone 上的 iCloud 日历与提醒事项。在月历里查看一天的安排，在右侧直接修改提醒，写入云端前可以逐项核对。当前界面为简体中文。

![月历与当天安排，使用模拟数据](docs/images/calendar.png)

## 快速开始

1. 关闭旧版，备份 `%LOCALAPPDATA%\Orchard`。使用 Windows 11 x64，确保已安装 [Microsoft Visual C++ x64 运行库](https://aka.ms/vc14/vc_redist.x64.exe)。尚未验证 Windows 10。
2. 选择 **amd64 安装程序** 安装到当前用户目录，或将 **windows-x64 便携 ZIP** 完整解压到新目录。用 `Get-FileHash .\<文件名> -Algorithm SHA256` 与发布页校验值比对。程序未签名，请保留 Windows 安全检查。
3. 保持目录完整，运行 `Orchard.exe`。选中日期，点「新建」，选择「本机」并保存。只使用本机功能无需登录、另装 Python 或接入 AI。

便携版和安装版共用当前 Windows 用户的数据目录。本机日程和提醒保存在未加密的 `orchard.sqlite3` 中。卸载保留个人数据，备份前请先关闭程序。

## 连接 iCloud

点击左下角「iCloud 账户」，按账号选择地区，国区请选择「中国大陆」。

| 服务 | 登录方式 | 首次测试 |
| --- | --- | --- |
| 日历 | CalDAV 使用 [App 专用密码](https://support.apple.com/zh-cn/102654) | 选择可写日历，新建测试日程，预览并确认后在手机上核对。 |
| 提醒事项 | 通过 PyiCloud 输入 Apple 账户密码，按需完成双重认证 | 修改一条测试提醒的到期时间、优先级、备注或支持的重复规则，确认预览后等待「已回读核验」。 |

月历可以连续滚动、搜索和按来源筛选。隐藏日历不影响同步。外观可以跟随系统，也可固定为浅色或深色。截图均使用模拟数据。

![提醒事项详情，使用模拟数据](docs/images/reminders.png)

- Orchard 与 Apple 无隶属关系。PyiCloud 使用非官方接口，服务可能变更，授权可能过期。后台刷新有延迟，重要安排请在 Apple 设备上核实。
- Windows DPAPI 保护 App 专用密码、受信任会话、云端快照内容和 AI 密钥。程序不持久保存 Apple 账户主密码或验证码。退出 iCloud 清理云端连接与缓存，本机安排和 AI 设置单独保留。
- 离线缓存只供查看。部分手动排序清单仅允许修改已有项目，共享或复杂记录可能只读。紧急开关需要符合条件的定时提醒及云端配置信息。Windows 端不会播放紧急闹铃。
- 每项服务最多 4096 个集合，单次读取最多 2000 条记录。若写入结果未知，请先刷新核实，避免重复创建。

## 可选的 AI 规划

在「设置 → AI API 设置」中输入 HTTPS 基址，例如 `https://api.deepseek.com`，或完整的 OpenAI 兼容 `/chat/completions` 地址，填写可用模型 ID 和自己的密钥。服务需支持非流式请求及 `max_tokens`。「连接测试」和生成建议都可能产生服务商费用。

在「AI 规划」中试试“明天上午十点安排一小时评审，九点提醒我准备材料”。生成建议会发送你输入的内容、本机时间和时区、固定指令及模型参数，不附带已有日程、分类目录或 iCloud 凭据。请勿输入敏感信息。在本地核对日期、目标和冲突，修改或取消勾选草稿后一次确认。冲突检查仅覆盖已加载的记录，重复安排只检查首次。重试前请逐项核对结果。

## 构建与测试

准备 Windows x64、Rust stable MSVC、带 Windows SDK 的 Visual Studio C++ 生成工具和 [uv](https://docs.astral.sh/uv/)，在项目根目录执行以下命令。

```powershell
uv sync --project providers/icloud --locked --python 3.12
cargo build --release --locked
cargo test --workspace --locked
uv run --project providers/icloud --locked pytest providers/icloud/tests
New-Item -ItemType Directory -Force .tools/qa
uv run --project providers/icloud --locked python scripts/ui_regression.py --repeat 1
uv run --no-project --python 3.12 python scripts/package.py
```

最后一步会在 `dist/` 生成含完整运行目录的 ZIP。安装器构建和离线验证见[发布指南](docs/RELEASE-v0.1.0.md)。

## 参与贡献

反馈问题请附版本、Windows 版本和虚构数据的复现步骤。修复问题时请补充离线回归测试。涉及隐私请先阅读[安全说明](SECURITY.md)。

## 许可

Copyright (c) 2026 CharlesTS。Orchard 自有代码采用 [MIT 许可证](LICENSE)。构建和分发 Orchard 时可以随附应用图标，具体范围见[品牌声明](NOTICE)。MIT 授权不包含图标的独立再利用或商标权利。

界面使用 [Slint](https://slint.dev/) 的免版税桌面许可 2.0。再分发时请保留 AboutSlint 署名和[第三方声明](THIRD-PARTY.md)。
