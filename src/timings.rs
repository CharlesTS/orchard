//! Numeric allowlist only. Never format a provider message, account, or record.
use super::Data;
use serde::Deserialize;
use std::time::Duration;

#[derive(Default, Deserialize)]
#[serde(default)]
pub(super) struct Stages {
    provider: u64,
    init: u64,
    auth: u64,
    challenge: u64,
    discovery: u64,
    permissions: u64,
    full: u64,
    delta: u64,
    mapping: u64,
    write: u64,
    verify: u64,
    load: u64,
    save: u64,
    other: u64,
    http: u64,
    calls: u64,
    reused: bool,
    batched: u64,
    individual: u64,
    scanned: u64,
    patched: u64,
    unchanged: u64,
    parallel: u64,
    list_scan: u64,
    list_delta: u64,
    icloud_cn_calls: u64,
    icloud_cn_ms: u64,
    apple_cn_calls: u64,
    apple_cn_ms: u64,
    icloud_global_calls: u64,
    icloud_global_ms: u64,
    apple_global_calls: u64,
    apple_global_ms: u64,
    other_host_calls: u64,
    other_host_ms: u64,
    session_saved: u64,
    session_restored: u64,
    session_renewed: u64,
    session_rotated: u64,
    session_missing: u64,
    session_untrusted: u64,
    session_store_failed: u64,
    session_changed: u64,
    session_consent: u64,
    session_rejected: u64,
    session_cookie_only: u64,
    session_no_cookie: u64,
    session_probe: u64,
    session_exchange: u64,
    session_service: u64,
    session_lists: u64,
    session_forbidden: u64,
    session_no_flag: u64,
    session_challenge: u64,
    session_browser_rejected: u64,
    session_exchange_untrusted: u64,
    session_identity: u64,
    login: u64,
    writing: u64,
    no_checkpoint: u64,
    cache_error: u64,
    range_miss: u64,
    invalid_checkpoint: u64,
    expired: u64,
    no_revision: u64,
    scope_changed: u64,
    new_source: u64,
    token_rejected: u64,
    ctag_only: u64,
    new_resource: u64,
    incomplete: u64,
    list_changed: u64,
    linked: u64,
    readonly: u64,
    oversized: u64,
    batch_rejected: u64,
    reconcile: u64,
    delta_fallback: u64,
    no_baseline: u64,
    saved_without_cursor: u64,
}

#[derive(Default)]
pub struct Sample {
    pub(crate) cold: bool,
    pub(super) stages: Option<Box<Stages>>,
}
impl Sample {
    pub fn describe(
        &self,
        op: &str,
        elapsed: Duration,
        result: &Result<Data, &'static str>,
    ) -> String {
        let mode = match result {
            Ok(data) => data.mode.trim_end_matches(" · "),
            Err(_) => "未成功",
        };
        let total = elapsed.as_millis() as u64;
        let stamp = chrono::Local::now().format("%H:%M:%S").to_string();
        let worker = if self.cold {
            "新进程"
        } else {
            "复用进程"
        };
        let header = format!("{stamp}    {op} · {mode} · {worker}    总计 {total} ms");
        let Some(s) = &self.stages else {
            return format!("{header}\n未收到分阶段数据");
        };
        let overhead = total.saturating_sub(s.provider);
        let cached = if s.reused {
            "未变化，跳过写盘"
        } else if result.as_ref().is_ok_and(|d| !d.cached) {
            "未保存"
        } else {
            ""
        };
        let mut lines = vec![
            header,
            format!(
                "启动与通信 {overhead}    模块初始化 {}    认证与准备 {}    等待验证 {}",
                s.init, s.auth, s.challenge
            ),
            format!(
                "发现 {}    权限与版本 {}    全量读取 {}    增量检查 {}",
                s.discovery, s.permissions, s.full, s.delta
            ),
            format!(
                "数据整理 {}    写入 {}    核验 {}    其他 {}",
                s.mapping, s.write, s.verify, s.other
            ),
            format!(
                "游标与缓存读取 {}    缓存保存 {}    {cached}",
                s.load, s.save
            ),
            format!("其中 HTTP 调用 {} 次，累计 {} ms", s.calls, s.http),
        ];
        if s.batched > 0 || s.individual > 0 || s.scanned > 0 || s.patched > 0 || s.unchanged > 0 {
            lines.push(format!(
                "日历属性  批量 {} 个 · 单查 {} 个    明细  完整 {} · 增量 {} · 复用 {}",
                s.batched, s.individual, s.scanned, s.patched, s.unchanged
            ));
        }
        if s.parallel > 0 {
            lines.push(format!(
                "并发读取 {} ms（含并发明细和解析，最多 3 路）",
                s.parallel
            ));
        }
        if s.list_delta > 0 || s.list_scan > 0 {
            lines.push(format!(
                "私有清单发现  增量 {} 次 · 完整 {} 次",
                s.list_delta, s.list_scan
            ));
        }
        let steps = [
            (s.session_cookie_only, "缺少续期令牌"),
            (s.session_no_cookie, "无有效网页凭据"),
            (s.session_probe, "验证网页会话"),
            (s.session_forbidden, "验证返回 403"),
            (s.session_no_flag, "网页未返回信任标志"),
            (s.session_browser_rejected, "网页未确认受信任设备"),
            (s.session_exchange, "尝试换票"),
            (s.session_exchange_untrusted, "换票未获信任"),
            (s.session_challenge, "需要本人验证"),
            (s.session_identity, "续期账户未能匹配"),
            (s.session_service, "请求服务权限"),
            (s.session_lists, "访问清单"),
        ]
        .into_iter()
        .filter_map(|(n, label)| (n > 0).then_some(label))
        .collect::<Vec<_>>();
        if !steps.is_empty() {
            lines.push(format!("提醒事项检查项 · {}", steps.join(" · ")));
        }
        let states = [
            (s.session_saved, "已保存"),
            (s.session_restored, "已恢复"),
            (s.session_renewed, "已换票"),
            (s.session_rotated, "已更新"),
            (s.session_missing, "缺少恢复材料"),
            (s.session_untrusted, "未获信任"),
            (s.session_store_failed, "保存失败"),
            (s.session_changed, "其他窗口已更新"),
            (s.session_consent, "需要设备授权"),
            (s.session_rejected, "授权被拒绝"),
        ]
        .into_iter()
        .filter_map(|(n, label)| (n > 0).then_some(label))
        .collect::<Vec<_>>();
        if !states.is_empty() {
            lines.push(format!("提醒事项会话 · {}", states.join(" · ")));
        }
        let domains = [
            ("icloud.com.cn", s.icloud_cn_calls, s.icloud_cn_ms),
            ("apple.com.cn", s.apple_cn_calls, s.apple_cn_ms),
            ("icloud.com", s.icloud_global_calls, s.icloud_global_ms),
            ("apple.com", s.apple_global_calls, s.apple_global_ms),
            ("其他", s.other_host_calls, s.other_host_ms),
        ]
        .into_iter()
        .filter(|(_, calls, _)| *calls > 0)
        .map(|(host, calls, ms)| format!("{host} {calls} 次 / {ms} ms"))
        .collect::<Vec<_>>();
        if !domains.is_empty() {
            lines.push(domains.join("    "));
        }
        let reasons = [
            (s.login, "首次或显式登录"),
            (s.writing, "写入前后完整核对"),
            (s.no_checkpoint, "无匹配游标"),
            (s.cache_error, "游标缓存不可用"),
            (s.range_miss, "时间范围或时区不匹配"),
            (s.invalid_checkpoint, "游标数据不完整"),
            (s.expired, "定期对账或游标超期"),
            (s.no_revision, "缺少可用版本或游标"),
            (s.scope_changed, "范围、列表或权限变化"),
            (s.new_source, "新增日历"),
            (s.token_rejected, "服务端拒绝游标"),
            (s.ctag_only, "仅有集合版本或令牌缺失"),
            (s.new_resource, "新增或未知记录"),
            (s.incomplete, "变更集不完整或版本不一致"),
            (s.list_changed, "清单发生变化"),
            (s.linked, "关联或未知记录变化"),
            (s.readonly, "共享或只读清单独立读取"),
            (s.oversized, "快照过大"),
            (s.batch_rejected, "服务器不支持批量属性"),
            (s.reconcile, "变更未能安全合并"),
            (s.delta_fallback, "日历增量回退"),
            (s.no_baseline, "本次连接缺少可用基线"),
            (s.saved_without_cursor, "本次仅保存显示快照"),
        ]
        .into_iter()
        .filter_map(|(n, title)| (n > 0).then_some(title))
        .collect::<Vec<_>>();
        if !reasons.is_empty() {
            lines.push(format!("对账说明  {}", reasons.join(" · ")));
        }
        if s.challenge > 0 {
            lines.push(format!(
                "扣除等待验证后 {} ms",
                total.saturating_sub(s.challenge)
            ));
        }
        lines.join("\n")
    }
}
