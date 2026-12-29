# Orchard provider

The desktop app starts Python workers on demand and exchanges structured requests over standard input and output. Use Orchard's account panel. Never put passwords or verification codes on a command line.

Calendar uses CalDAV with an app-specific password. Reminders uses the unofficial PyiCloud integration and may require interactive verification. The two services recover independently. A cached view is read-only pending live verification.

For a local build, run `uv sync --locked --project providers/icloud` at the repository root with Python 3.12. Run `uv run --project providers/icloud --locked pytest providers/icloud/tests` for offline tests. Use the packaged interpreter for distribution. See THIRD-PARTY.md for runtime licensing.

请在 Orchard 的「iCloud 账户」中登录。日历使用 App 专用密码，提醒事项通过非官方 PyiCloud 接口独立验证。不要分享密码、验证码、数据库或会话文件。断网时缓存仅供查看。
