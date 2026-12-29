//! One long-lived pipe per service for the connected account. No credential arguments, logs or network listener.
use orchard::local::Item;
use serde::{Deserialize, Serialize};
use std::{path::PathBuf, process::Stdio, time::Duration};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::Command,
    sync::mpsc,
    time::timeout,
};

#[path = "timings.rs"]
mod timings;
pub use timings::Sample;

const UNAVAILABLE: &str = "无法启动 iCloud 组件，请检查解压目录是否完整。";
const PROTOCOL: &str = "iCloud 组件异常退出或响应格式错误。";
const MAX_REPLY: u64 = 4 * 1024 * 1024;
pub const AUTH: &str = "认证失败。请检查账户、密码类型或验证码。";
pub const ACCESS: &str = "访问被拒，已保留会话。请检查 iCloud 网页访问权限后刷新。";
pub const UNSUPPORTED_WRITE: &str = "当前对象或操作不支持安全写入，请在 iPhone 上核对。";
pub const ENDED: &str = "提醒事项进程已结束，请先刷新恢复连接。";
pub const URGENT_IDENTITY: &str =
    "未取得紧急提醒标识。请先在 iPhone 的个人清单中开启一条定时紧急提醒，刷新后重试。";
pub const URGENT_CONFIG: &str = "暂未能读取这条提醒的紧急设置。此次未写入，请刷新后重试。";
pub const UNKNOWN: &str = "写入结果未知，请先手动刷新并核对 iPhone，勿重复提交。";
pub const CONFLICT: &str = "远端已更改或目标不匹配，请先刷新再操作。";

#[derive(Serialize, Clone)]
pub struct Change {
    pub op: String,
    pub target: String,
    pub id: String,
    pub version: String,
    pub title: String,
    pub date: String,
    pub time: String,
    pub end: String,
    pub notes: String,
    pub priority: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub frequency: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub every: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub rule_key: Option<String>,
}

#[derive(Deserialize, Clone)]
pub struct Reference {
    pub id: String,
    pub version: String,
    pub target: String,
}

#[derive(Deserialize, Clone)]
pub struct Target {
    pub id: String,
    pub name: String,
}

/// Stable collection identity is independent of the current write capability.
#[derive(Clone, Deserialize, Default)]
pub struct Source {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub color: String,
    #[serde(default)]
    pub writable: bool,
    #[serde(default)]
    pub shared: bool,
    #[serde(default)]
    pub default: bool,
    #[serde(default)]
    pub target: Option<String>,
    #[serde(default)]
    pub restriction: String,
    #[serde(default)]
    pub(crate) edit_target: Option<String>,
}

impl Source {
    pub fn existing_only(&self) -> Option<&str> {
        self.edit_target.as_deref().filter(|key| {
            !key.is_empty() && self.restriction == "order" && !self.shared && !self.writable
        })
    }

    pub fn capability(&self) -> Option<&str> {
        self.writable
            .then(|| self.target.as_deref().unwrap_or(&self.id))
    }
}

pub struct Data {
    pub sources: Vec<Source>,
    pub session_warning: bool,
    pub items: Vec<Item>,
    pub refs: Vec<Option<Reference>>,
    pub restrictions: Vec<String>,
    pub targets: Vec<Target>,
    pub saved: bool,
    pub cached: bool,
    pub mode: &'static str,
}

#[derive(Serialize)]
pub struct Request {
    pub kind: &'static str,
    pub account: String,
    pub password: String,
    pub china: bool,
    pub start: String,
    pub end: String,
    pub sync: bool,
    pub timings: bool,
    pub confirmed: bool,
    pub change: Option<Change>,
    pub persistent: bool,
    pub workspace: bool,
    pub cache: bool,
    pub remember: bool,
    pub resume: bool,
}

#[derive(Deserialize)]
struct Record {
    title: String,
    date: String,
    time: String,
    end: String,
    list: String,
    #[serde(default)]
    source_id: String,
    done: bool,
    #[serde(default)]
    notes: String,
    #[serde(default)]
    priority: i32,
    #[serde(default)]
    urgent: u8,
    #[serde(default)]
    frequency: i32,
    #[serde(default)]
    every: i32,
    #[serde(default)]
    rule_key: String,
    #[serde(default)]
    rule_summary: String,
    #[serde(rename = "ref")]
    reference: Option<Reference>,
    #[serde(default)]
    restriction: String,
}
#[derive(Deserialize)]
#[serde(tag = "status")]
enum Reply {
    #[serde(rename = "2fa")]
    Challenge {
        #[serde(default)]
        method: String,
        #[serde(default)]
        can_sms: bool,
    },
    #[serde(rename = "ok")]
    Items {
        items: Vec<Record>,
        #[serde(rename = "target")]
        _target: String,
        #[serde(default)]
        targets: Vec<Target>,
        #[serde(default)]
        sources: Vec<Source>,
        #[serde(default)]
        session_warning: bool,
        #[serde(default)]
        saved: bool,
        #[serde(default)]
        verified: bool,
        #[serde(default)]
        cache_saved: bool,
        #[serde(default)]
        sync_mode: String,
        timings: Option<Box<timings::Stages>>,
    },
    #[serde(rename = "error")]
    Error {
        error: String,
        timings: Option<Box<timings::Stages>>,
    },
}

impl Reply {
    fn into_items(self, reminder: bool, writing: bool) -> Result<Data, &'static str> {
        match self {
            Self::Items {
                items,
                targets,
                sources,
                session_warning,
                saved,
                verified,
                cache_saved,
                sync_mode,
                ..
            } if items.len() <= 2000 && (!writing || verified) => {
                // Index zero is reserved for old snapshots with no catalog.
                // Never infer membership or permissions from a display name.
                let mut indices = std::collections::HashMap::new();
                for (i, source) in sources.iter().enumerate() {
                    if source.id.is_empty() || indices.insert(source.id.as_str(), i + 1).is_some() {
                        return Err(PROTOCOL);
                    }
                }
                let mut restrictions = Vec::with_capacity(items.len());
                let (items, refs) = items
                    .into_iter()
                    .map(|r| {
                        let index = indices.get(r.source_id.as_str()).copied().unwrap_or(0);
                        let reference = r.reference.filter(|reference| {
                            if !reminder {
                                return true;
                            }
                            r.restriction.is_empty() && index > 0 && {
                                let source = &sources[index - 1];
                                !source.shared
                                    && source.name == r.list
                                    && source.existing_only().or_else(|| source.capability())
                                        == Some(reference.target.as_str())
                            }
                        });
                        restrictions.push(r.restriction);
                        (
                            Item {
                                title: r.title,
                                date: r.date,
                                time: r.time,
                                end: r.end,
                                list: r.list,
                                source_index: index as u16,
                                done: r.done,
                                notes: r.notes,
                                priority: r.priority,
                                urgent: r.urgent.min(2),
                                frequency: r.frequency,
                                every: r.every,
                                rule_key: r.rule_key.into(),
                                rule_summary: r.rule_summary.into(),
                                reminder,
                                ..Default::default()
                            },
                            reference,
                        )
                    })
                    .unzip();
                Ok(Data {
                    sources,
                    session_warning,
                    items,
                    refs,
                    restrictions,
                    targets,
                    saved,
                    cached: cache_saved,
                    mode: match sync_mode.as_str() {
                        "full" => "全量 · ",
                        "delta" => "增量 · ",
                        "unchanged" => "无变化 · ",
                        _ => "",
                    },
                })
            }
            Self::Error { error, .. } => Err(match error.as_str() {
                "conflict" => CONFLICT,
                "unknown" => UNKNOWN,
                "urgent_identity" if writing && reminder => URGENT_IDENTITY,
                "urgent_config" if writing && reminder => URGENT_CONFIG,
                "unsupported" if writing => UNSUPPORTED_WRITE,
                "auth" => AUTH,
                "vault" => STORAGE,
                "consent" => "请先在受信任的 Apple 设备上允许 iCloud 网页访问，再刷新。",
                "delivery" => "无法请求验证码。请稍后再试，或到 iCloud 网页检查账户验证方式。",
                _ if writing => UNKNOWN,
                "access" if reminder => ACCESS,
                "network" => "网络或 iCloud 服务不可用，请检查连接后重试。",
                "limit" => "请求受限或返回过多，请稍后再试。",
                "unsupported" => "此账户、地区或服务暂不支持，请使用 iCloud 网页。",
                _ => "未能读取 iCloud 数据，请在官方网页核实账户状态。",
            }),
            _ if writing => Err(UNKNOWN),
            _ => Err(PROTOCOL),
        }
    }
}

#[cfg(test)]
fn paths() -> Result<(PathBuf, PathBuf), &'static str> {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    Ok((
        root.join("providers/icloud/.venv/Scripts/python.exe"),
        root.join("tests/ui_provider.py"),
    ))
}

#[cfg(not(test))]
fn paths() -> Result<(PathBuf, PathBuf), &'static str> {
    let exe = std::env::current_exe().map_err(|_| UNAVAILABLE)?;
    let base = exe.parent().ok_or(UNAVAILABLE)?;
    let dir = base.join("icloud");
    if dir.join("python.exe").is_file() {
        return Ok((dir.join("python.exe"), dir.join("bridge.py")));
    }
    // Only a Cargo build inside target/{release,debug} may use a development venv.
    if let Some(project) = base
        .parent()
        .filter(|p| p.ends_with("target"))
        .and_then(|p| p.parent())
    {
        let provider = project.join("providers/icloud");
        return Ok((
            provider.join(".venv/Scripts/python.exe"),
            provider.join("bridge.py"),
        ));
    }
    Err(UNAVAILABLE)
}

async fn send(
    stdin: &mut tokio::process::ChildStdin,
    data: impl Serialize,
) -> Result<(), &'static str> {
    let mut bytes = serde_json::to_vec(&data).map_err(|_| PROTOCOL)?;
    bytes.push(b'\n');
    if bytes.len() > 16384 {
        return Err("输入内容过长。");
    }
    stdin.write_all(&bytes).await.map_err(|_| PROTOCOL)
}

pub struct Pipe {
    child: tokio::process::Child,
    input: tokio::process::ChildStdin,
    output: BufReader<tokio::process::ChildStdout>,
}

impl Pipe {
    fn start() -> Result<Self, &'static str> {
        let (python, bridge) = paths()?;
        let mut command = Command::new(python);
        #[cfg(windows)]
        command.creation_flags(0x08000000); // CREATE_NO_WINDOW
        let mut child = command
            .args(["-E", "-s", "-B", "-X", "utf8"])
            .arg(bridge)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .map_err(|_| UNAVAILABLE)?;
        let input = child.stdin.take().ok_or(PROTOCOL)?;
        let output = BufReader::new(child.stdout.take().ok_or(PROTOCOL)?);
        Ok(Self {
            child,
            input,
            output,
        })
    }
}

#[derive(Deserialize, Default, Clone)]
pub struct Profile {
    pub account: String,
    pub china: bool,
    pub password: String, // CalDAV app-specific password only
    pub reminder: bool,
}

#[derive(Deserialize)]
#[serde(tag = "status", rename_all = "lowercase")]
enum Stored {
    #[cfg(not(windows))]
    Vault(Profile),
    Saved,
}

pub const STORAGE: &str = "无法读取或更新 Windows 加密凭据。请检查权限，稍后在主窗口刷新重试。";

async fn exchange_once<T: serde::de::DeserializeOwned>(
    request: serde_json::Value,
    limit: u64,
) -> Result<T, &'static str> {
    let mut p = Pipe::start()?;
    send(&mut p.input, request).await?;
    drop(p.input);
    let mut bytes = Vec::new();
    p.output
        .take(limit + 1)
        .read_to_end(&mut bytes)
        .await
        .map_err(|_| PROTOCOL)?;
    if bytes.len() as u64 > limit || !p.child.wait().await.map_err(|_| PROTOCOL)?.success() {
        return Err(PROTOCOL);
    }
    serde_json::from_slice(&bytes).map_err(|_| PROTOCOL)
}

pub(crate) async fn ai_request<T: serde::de::DeserializeOwned>(
    request: serde_json::Value,
    seconds: u64,
) -> Result<T, &'static str> {
    timeout(Duration::from_secs(seconds), exchange_once(request, 262144))
        .await
        .unwrap_or(Err("timeout"))
}

async fn read_once<T: serde::de::DeserializeOwned>(
    request: serde_json::Value,
    limit: u64,
) -> Result<T, &'static str> {
    timeout(Duration::from_secs(20), exchange_once(request, limit))
        .await
        .unwrap_or(Err(STORAGE))
        .map_err(|_| STORAGE)
}

async fn vault(request: serde_json::Value) -> Result<Stored, &'static str> {
    read_once(request, 16384).await
}

#[derive(Deserialize)]
struct Snapshot {
    start: String,
    end: String,
    timestamp: i64,
    data: Reply,
}

#[derive(Deserialize)]
struct Snapshots {
    calendar: Option<Snapshot>,
    reminder: Option<Snapshot>,
}

use crate::calendar::Span;
#[cfg(windows)]
#[path = "windows_cache.rs"]
mod windows_cache;
pub async fn cached(profile: &Profile, visible: Span) -> [Option<(Span, i64, Data)>; 2] {
    #[cfg(windows)]
    let rows = {
        let account = profile.account.to_lowercase();
        let china = profile.china;
        tokio::task::spawn_blocking(move || windows_cache::cached(account, china, visible))
            .await
            .ok()
            .flatten()
    };
    #[cfg(not(windows))]
    let rows = {
        let (start, end) = visible.range();
        let request = serde_json::json!({"cache":"load","account":profile.account,"china":profile.china,"start":start,"end":end});
        read_once::<Snapshots>(request, 9 * 1024 * 1024).await.ok()
    };
    let Some(rows) = rows else {
        return [None, None];
    };
    let decode = |row: Snapshot, reminder| {
        let span = Span {
            first: row.start.parse().ok()?,
            end: row.end.parse().ok()?,
        };
        if !span.covers(visible) {
            return None;
        }
        Some((
            span,
            row.timestamp,
            row.data.into_items(reminder, false).ok()?,
        ))
    };
    [
        rows.calendar.and_then(|r| decode(r, false)),
        rows.reminder.and_then(|r| decode(r, true)),
    ]
}

pub async fn restore() -> Result<Profile, &'static str> {
    #[cfg(windows)]
    {
        // Another process may be finishing an atomic DPAPI update at startup.
        // Retry the local read only. Never repeat a login or network mutation.
        let read = || tokio::task::spawn_blocking(windows_cache::profile);
        match read().await.map_err(|_| STORAGE)? {
            Ok(profile) => Ok(profile),
            Err(_) => {
                tokio::time::sleep(Duration::from_millis(250)).await;
                read().await.map_err(|_| STORAGE)?
            }
        }
    }
    #[cfg(not(windows))]
    if let Stored::Vault(p) = vault(serde_json::json!({"vault":"load"})).await? {
        Ok(p)
    } else {
        Err(STORAGE)
    }
}

pub async fn persist(p: Option<&Profile>) -> Result<(), &'static str> {
    let request = match p {
        None => serde_json::json!({"vault":"clear"}),
        Some(p) => {
            serde_json::json!({"vault":"save","account":p.account,"china":p.china,"password":p.password})
        }
    };
    if matches!(vault(request).await?, Stored::Saved) {
        Ok(())
    } else {
        Err(STORAGE)
    }
}

pub enum Answer {
    Code(String),
    Sms,
}

fn delivery(method: &str) -> &'static str {
    match method {
        "sms" => "已请求短信，请查看受信任电话号码收到的验证码。",
        "trusted_device" => "已请求设备通知。请核对登录请求，在受信任设备上点“允许”。",
        _ => "未能确认验证码已发送。若未收到本次验证码，请取消并稍后再试。",
    }
}

pub async fn exchange(
    pipe: &mut Option<Pipe>,
    mut request: Request,
    sample: &mut Sample,
    mut code: mpsc::Receiver<Answer>,
    challenge: impl Fn(&'static str, bool) + Send,
) -> Result<Data, &'static str> {
    let reminder = request.kind == "reminder";
    let writing = request.change.is_some();
    let login = reminder && !request.password.is_empty();
    // A worker can exit between reads (sleep, revoked session, process loss).
    // Reopen only before dispatch. Never retry an operation after sending it.
    if let Some(p) = pipe.as_mut()
        && !matches!(p.child.try_wait(), Ok(None))
    {
        *pipe = None;
        if reminder && !login && !writing {
            request.resume = true;
        }
    }
    let resume = request.resume;
    sample.cold = pipe.is_none() || login;
    let mut channel = match pipe.take() {
        Some(p) if !login => p,
        None if login || resume || !reminder => Pipe::start()?,
        _ => return Err(ENDED),
    };
    send(&mut channel.input, request).await?;
    let mut allow_prompt = login;
    let mut switched = false;
    loop {
        let mut bytes = vec![];
        (&mut channel.output)
            .take(MAX_REPLY + 1)
            .read_until(b'\n', &mut bytes)
            .await
            .map_err(|_| PROTOCOL)?;
        if bytes.last() != Some(&b'\n') || bytes.len() as u64 > MAX_REPLY {
            return Err(PROTOCOL);
        }
        let mut reply: Reply = serde_json::from_slice(&bytes).map_err(|_| PROTOCOL)?;
        if let Reply::Items { timings, .. } | Reply::Error { timings, .. } = &mut reply {
            sample.stages = timings.take();
        }
        if let Reply::Challenge { method, can_sms } = reply {
            if !allow_prompt || (switched && method != "sms") {
                return Err(PROTOCOL);
            }
            let sms = can_sms && !switched && method != "sms";
            challenge(delivery(&method), sms);
            let value = timeout(Duration::from_secs(90), code.recv())
                .await
                .map_err(|_| "验证码输入超时，请重新登录。")?
                .ok_or(PROTOCOL)?;
            let response = match value {
                Answer::Code(value) => {
                    allow_prompt = false;
                    serde_json::json!({"code":value})
                }
                Answer::Sms if sms => {
                    switched = true;
                    serde_json::json!({"request_sms":true})
                }
                _ => return Err(PROTOCOL),
            };
            send(&mut channel.input, response).await?;
        } else {
            let result = reply.into_items(reminder, writing);
            if result.is_ok()
                || (reminder
                    && !login
                    && !resume
                    && !matches!(result, Err(AUTH | ACCESS | PROTOCOL)))
            {
                *pipe = Some(channel);
            }
            return result;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn untrusted_errors_are_never_displayed() {
        let reply: Reply = serde_json::from_str(r#"{"status":"error","error":"secret"}"#).unwrap();
        assert!(
            !reply
                .into_items(true, false)
                .err()
                .unwrap()
                .contains("secret")
        );
        assert!(serde_json::from_str::<Reply>(r#"{"status":"ok"}"#).is_err());
    }
    #[test]
    fn remote_rows_have_no_local_identity() {
        let reply:Reply=serde_json::from_str(r#"{"status":"ok","target":"","items":[{"title":"test","date":"","time":"","end":"","list":"a","done":true}]}"#).unwrap();
        let item = reply.into_items(true, false).unwrap().items.remove(0);
        assert!(item.done && item.reminder && item.date.is_empty());
        assert_eq!(item.id, 0);
    }
    #[test]
    fn writes_require_explicit_readback_and_never_trust_old_replies() {
        let reply: Reply =
            serde_json::from_str(r#"{"status":"ok","target":"abc","items":[]}"#).unwrap();
        assert_eq!(reply.into_items(false, true).err(), Some(UNKNOWN));
        let reply: Reply =
            serde_json::from_str(r#"{"status":"error","error":"conflict"}"#).unwrap();
        assert_eq!(reply.into_items(false, true).err(), Some(CONFLICT));
    }
}
