//! A single account, two independent connections. Local records live in SQLite.
use super::{
    Controller, Draft, Orchard, ServiceState,
    calendar::{Calendar, Span, priority_label},
    cloud::{self, Change, Profile, Reference, Target},
};
#[path = "refresh.rs"]
mod refresh;
use chrono::{Datelike, Local, NaiveDate, NaiveTime};
pub(crate) use refresh::{Background, Trigger};
use slint::{ComponentHandle, ModelRc, SharedString, VecModel};
use std::{rc::Rc, time::Duration};
use tokio::{sync::mpsc, time::timeout};

pub(super) enum EntryAccess {
    Writable,
    ExistingOnly,
    ReadOnly(&'static str),
}

#[derive(Default)]
pub(super) struct Session {
    pub profile: Profile,
    feeds: [Feed; 2],
    reading: [bool; 2],
    reports: [String; 2],
    vault_time: String,
    cache_time: String,
}

#[derive(Default)]
struct Feed {
    targets: Vec<Target>,
    // Kept out of all create destinations, including AI proposals.
    existing_only: Vec<Target>,
    refs: Vec<Option<Reference>>,
    restrictions: Vec<String>,
    locked: bool,
    status: String,
    span: Option<Span>,
    auth_failed: bool,
    snapshot: Option<String>,
    last_success: Option<String>,
    problem: Option<&'static str>,
}

impl Feed {
    fn state(&self, configured: bool, reading: bool) -> ServiceState {
        let ok = configured && !self.locked && self.last_success.is_some();
        let label = if reading {
            "同步中…"
        } else if self.auth_failed {
            "需重新登录"
        } else if self.problem.is_some() {
            "同步失败"
        } else if !configured {
            "未配置"
        } else if self.snapshot.is_some() {
            "缓存只读"
        } else if ok {
            "已同步"
        } else {
            "待刷新"
        };
        // Never treat a disk read as a fresh response from iCloud.
        let stamp = if let Some(stamp) = &self.snapshot {
            format!("本地缓存 {stamp} · 只读")
        } else if let Some(stamp) = &self.last_success {
            format!("上次同步 {stamp}")
        } else if configured || self.problem.is_some() {
            "尚未成功同步".to_owned()
        } else {
            "可在更新登录凭据中连接".to_owned()
        };
        ServiceState {
            label: label.into(),
            stamp: stamp.into(),
            auth: self.auth_failed && !reading,
            ok: ok && !reading,
            failed: self.problem.is_some() && !reading,
            detail: match self.problem {
                Some(reason) => reason.into(),
                None => self.status.as_str().into(),
            },
        }
    }

    fn edit_target(&self, id: &str) -> Option<&Target> {
        self.targets
            .iter()
            .chain(&self.existing_only)
            .find(|t| t.id == id)
    }

    fn editable(&self, index: usize) -> Option<&Reference> {
        if self.locked {
            return None;
        }
        self.refs.get(index)?.as_ref().filter(|r| {
            !r.id.is_empty()
                && !r.version.is_empty()
                && !r.target.is_empty()
                && self.edit_target(&r.target).is_some()
        })
    }

    fn prepare(
        &self,
        cal: &Calendar,
        draft: Draft,
        op: &str,
    ) -> Result<(Change, String), &'static str> {
        let denied = "此项目只读，或需要先刷新。";
        let reminder = draft.reminder;
        if self.locked {
            return Err(denied);
        }
        if op == "create" && self.span.is_some_and(|s| !s.covers(cal.visible())) {
            return Err("请等当前月份刷新后再新建。");
        }
        let (dest, reference) = match cal.editing {
            Some(i) => {
                let (kind, n) = cal.cloud_index(i).ok_or(denied)?;
                if kind != reminder {
                    return Err(denied);
                }
                let r = self.editable(n).ok_or(denied)?;
                if self.existing_only.iter().any(|t| t.id == r.target)
                    && !matches!(
                        op,
                        "edit" | "complete" | "reopen" | "urgent_on" | "urgent_off"
                    )
                {
                    return Err("手动排序清单仅支持修改已有提醒。");
                }
                (self.edit_target(&r.target), Some(r))
            }
            None => (self.targets.get(draft.list as usize), None),
        };
        let dest = dest
            .filter(|t| !t.id.is_empty())
            .ok_or("请选择可写入的 iCloud 清单。")?;
        let target = &dest.name;
        let mut change = Change {
            op: op.into(),
            target: dest.id.clone(),
            id: String::new(),
            version: String::new(),
            title: String::new(),
            date: String::new(),
            time: String::new(),
            end: String::new(),
            notes: String::new(),
            priority: String::new(),
            frequency: String::new(),
            every: String::new(),
            rule_key: None,
        };
        let mut title = draft.title.trim().to_owned();

        if matches!(op, "create" | "edit") {
            change.date = draft.date.trim().into();
            change.time = draft.start.trim().into();
            if !reminder {
                change.end = draft.finish.trim().into();
            }
            if reminder {
                if !matches!(draft.priority, 0 | 1 | 5 | 9) {
                    return Err("请检查优先级。");
                }
                change.priority = draft.priority.to_string();
                let every = if draft.frequency == 0 {
                    1
                } else {
                    draft
                        .every
                        .parse::<i32>()
                        .ok()
                        .filter(|i| (1..=999).contains(i))
                        .ok_or("请填写 1 至 999 的重复间隔。")?
                };
                if !(0..=5).contains(&draft.frequency)
                    || (draft.frequency > 0 && (change.date.is_empty() || draft.done))
                {
                    return Err("重复提醒需要到期日期，且须为未完成状态。");
                }
                if draft.frequency == 5 && change.time.is_empty() {
                    return Err("按小时重复需要到期时间。");
                }
                change.frequency = draft.frequency.to_string();
                change.every = every.to_string();
                change.rule_key = Some(String::new());
            }
            change.notes = draft.notes.to_string();
            if change.notes.chars().count() > 4000
                || change
                    .notes
                    .chars()
                    .any(|c| c.is_control() && !matches!(c, '\n' | '\r' | '\t'))
            {
                return Err("备注限 4000 字，且不能含控制字符。");
            }
            validate_schedule(&change, reminder, cal)?;
        }
        let action = if op == "create" && cal.editing.is_none() {
            "新建"
        } else {
            let i = cal.editing.ok_or(denied)?;
            let r = reference.ok_or(denied)?;
            let item = cal.items.get(i).ok_or(denied)?;
            if item.reminder != reminder || &item.list != target {
                return Err(denied);
            }
            if reminder {
                if item.frequency == 6 || (item.frequency != 0 && op != "edit") {
                    return Err("重复提醒的完成和删除请在 Apple 设备上操作。");
                }
                if op == "edit" {
                    change.rule_key = Some(item.rule_key.to_string());
                }
            }
            change.id = r.id.clone();
            change.version = r.version.clone();
            if op != "edit" {
                title = item.title.clone();
            }
            match op {
                "edit" => {
                    if !reminder && item.time.is_empty() != change.time.is_empty() {
                        return Err("现有日程不能切换全天与定时类型。");
                    }
                    if item.title == title
                        && item.date == change.date
                        && item.time == change.time
                        && item.end == change.end
                        && item.notes == change.notes
                        && (!reminder
                            || (item.frequency == draft.frequency
                                && item.every.max(1).to_string() == change.every))
                        && (!reminder || item.priority == draft.priority)
                    {
                        return Err("请先修改内容。");
                    }
                    "修改"
                }
                "complete" if reminder && !item.done => "标为完成",
                "reopen" if reminder && item.done => "恢复为未完成",
                "urgent_on" if reminder && item.urgent != 1 => {
                    if item.done || item.date.is_empty() || item.time.is_empty() {
                        return Err("请先保存到期日期和时间，并确保提醒尚未完成。");
                    }
                    "开启紧急提醒"
                }
                "urgent_off" if reminder && item.urgent != 0 => "关闭紧急提醒",
                "delete" => "删除",
                _ => return Err(denied),
            }
        };
        if title.is_empty() || title.chars().count() > 200 || title.chars().any(char::is_control) {
            return Err("标题须为 1 至 200 字，且不含控制字符。");
        }
        let mut text = format!("{} · {}\n{}", target, action, title);
        if matches!(op, "create" | "edit") {
            let day = if change.date.is_empty() {
                "无日期"
            } else {
                &change.date
            };
            let time = if change.time.is_empty() {
                if reminder { "" } else { "全天" }
            } else {
                &change.time
            };
            text.push_str(&format!("\n{day}  {time}"));
            if !change.end.is_empty() {
                text.push_str(&format!(" – {}", change.end));
            }
            if reminder {
                text.push_str(&format!("\n优先级：{}", priority_label(draft.priority)));
                text.push_str(&format!(
                    "\n重复：{}",
                    repeat_label(draft.frequency, &change.every)
                ));
            }
            if !change.notes.is_empty() {
                text.push_str(&format!("\n备注：{}", change.notes));
            } else if op == "edit" {
                text.push_str("\n备注：无");
            }
        }
        if let Some(item) = cal.editing.and_then(|i| cal.items.get(i)) {
            if op == "edit" {
                text.push_str(&format!("\n\n修改前：{}", item.title));
            }
            text.push_str(&format!("\n{}  {}  {}", item.date, item.time, item.end));
            if reminder {
                text.push_str(&format!("\n优先级：{}", priority_label(item.priority)));
                text.push_str(&format!(
                    "\n重复：{}",
                    repeat_label(item.frequency, &item.every.max(1).to_string())
                ));
            }
            if !item.notes.is_empty() {
                text.push_str(&format!("\n备注：{}", item.notes));
            }
        }
        if op == "delete" {
            text.push_str("\n将从 iCloud 删除，其他设备也会受到影响。");
        } else if matches!(op, "urgent_on" | "urgent_off") {
            text.push_str("\n仅修改紧急开关。是否响铃取决于 Apple 设备设置。");
        } else if reminder
            && cal
                .editing
                .and_then(|i| cal.items.get(i))
                .is_some_and(|i| i.urgent != 0)
        {
            text.push_str("\n保留原有紧急设置。");
        }
        if matches!(op, "create" | "edit") {
            change.title = title;
        }
        Ok((change, text))
    }
}

fn repeat_label(frequency: i32, every: &str) -> String {
    match frequency {
        1..=5 => format!(
            "每 {every} {}",
            ["天", "周", "月", "年", "小时"][frequency as usize - 1]
        ),
        0 => "不重复".to_owned(),
        _ => "自定义".to_owned(),
    }
}

fn validate_schedule(c: &Change, reminder: bool, cal: &Calendar) -> Result<(), &'static str> {
    if !(reminder && c.date.is_empty() && c.time.is_empty()) {
        let visible = cal.visible();
        if !c.date.parse::<NaiveDate>().is_ok_and(|d| {
            d.to_string() == c.date
                && (1..=9999).contains(&d.year())
                && (c.op == "edit" || (d >= visible.first && d < visible.end))
        }) {
            return Err("日期格式为 YYYY-MM-DD，新建时请选择当前月历内的日期。");
        }
    }
    for t in [&c.time, &c.end] {
        if !t.is_empty()
            && !NaiveTime::parse_from_str(t, "%H:%M")
                .is_ok_and(|v| v.format("%H:%M").to_string() == *t)
        {
            return Err("请用 24 小时制填写时间，例如 09:30。");
        }
    }
    if !reminder && (c.time.is_empty() != c.end.is_empty() || !c.time.is_empty() && c.time >= c.end)
    {
        return Err("请填写同日的起止时间，或全部留空表示全天。");
    }
    Ok(())
}

pub(super) enum Job {
    Login { profile: Profile, secret: String },
    Write(bool, Box<Change>),
    Logout,
}

type ResultData = Result<cloud::Data, &'static str>;

struct Batch {
    profile: Profile,
    pipes: [Option<cloud::Pipe>; 2],
    results: [Option<(ResultData, chrono::DateTime<Local>)>; 2],
    reports: [String; 2],
    storage_error: bool,
}

impl Batch {
    async fn run(
        mut self,
        job: Job,
        range: (String, String),
        code: mpsc::Receiver<cloud::Answer>,
        prompt: impl Fn(&'static str, bool) + Send + Sync,
    ) -> Self {
        let mut secret = String::new();
        let mut new_password = String::new();
        let mut write = None;
        let mut explicit = false;
        match job {
            Job::Logout => {
                self.pipes = [None, None];
                self.profile = Profile::default();
                self.storage_error = cloud::persist(None).await.is_err();
                return self;
            }
            Job::Login {
                profile,
                secret: password,
            } => {
                explicit = true;
                if self.profile.account.is_empty() {
                    self.profile.account = profile.account;
                    self.profile.china = profile.china;
                }
                new_password = profile.password;
                secret = password;
                if !new_password.is_empty() {
                    self.pipes[0] = None;
                }
                if !secret.is_empty() {
                    self.pipes[1] = None;
                }
            }
            Job::Write(kind, change) => write = Some((kind, *change)),
        }
        if self.profile.account.is_empty() {
            return self;
        }
        let mut code = Some(code);
        let only = write.as_ref().map(|(kind, _)| *kind);
        // Serialize operations per account. Authenticate Reminders first so the
        // user can answer the challenge without waiting for calendar discovery.
        for reminder in [true, false] {
            if only.is_some_and(|kind| kind != reminder) {
                continue;
            }
            let logging_in = if reminder {
                !secret.is_empty()
            } else {
                !new_password.is_empty()
            };
            if explicit && !logging_in {
                continue;
            }
            let resume = reminder && self.pipes[1].is_none() && !logging_in;
            if resume && (!self.profile.reminder || write.is_some()) {
                if write.is_some() {
                    self.results[1] = Some((Err(cloud::ENDED), Local::now()));
                }
                continue;
            }
            let password = if reminder {
                std::mem::take(&mut secret)
            } else if logging_in {
                new_password.clone()
            } else {
                self.profile.password.clone()
            };
            if !reminder && password.is_empty() {
                continue;
            }
            let change = write.take().map(|(_, c)| c);
            let writing = change.is_some();
            let req = cloud::Request {
                kind: if reminder { "reminder" } else { "calendar" },
                account: self.profile.account.clone(),
                china: self.profile.china,
                password,
                start: range.0.clone(),
                end: range.1.clone(),
                persistent: true,
                workspace: true,
                cache: true,
                remember: true,
                resume,
                sync: true,
                timings: true,
                confirmed: writing,
                change,
            };
            let pipe = &mut self.pipes[reminder as usize];
            let rx = if reminder {
                code.take().unwrap_or_else(|| mpsc::channel(1).1)
            } else {
                mpsc::channel(1).1
            };
            let mut sample = cloud::Sample::default();
            let started = std::time::Instant::now();
            let result = timeout(
                Duration::from_secs(if logging_in { 200 } else { 100 }),
                cloud::exchange(pipe, req, &mut sample, rx, &prompt),
            )
            .await
            .unwrap_or(Err("连接超时，请刷新后再试。"));
            let received = Local::now();
            self.reports[reminder as usize] = sample.describe(
                if writing { "写入" } else { "登录" },
                started.elapsed(),
                &result,
            );
            if logging_in && reminder {
                self.reports[1].push_str(match &result {
                    Ok(data) if data.saved => "\n提醒事项登录 · 受信任会话已加密保存",
                    Ok(_) => "\n提醒事项登录 · 未保存会话，重启后可能需重新验证",
                    Err(_) => "\n提醒事项登录 · 未完成",
                });
            }
            if logging_in && let Ok(data) = &result {
                if reminder {
                    self.profile.reminder = true;
                    self.storage_error |= !data.saved;
                } else {
                    self.profile.password = std::mem::take(&mut new_password);
                    self.storage_error |= cloud::persist(Some(&self.profile)).await.is_err();
                }
            }
            let result = result.map_err(|e| {
                if writing
                    && !matches!(
                        e,
                        cloud::AUTH
                            | cloud::CONFLICT
                            | cloud::UNSUPPORTED_WRITE
                            | cloud::ENDED
                            | cloud::URGENT_IDENTITY
                            | cloud::URGENT_CONFIG
                    )
                {
                    cloud::UNKNOWN
                } else {
                    e
                }
            });
            self.results[reminder as usize] = Some((result, received));
        }
        if self.profile.password.is_empty() && !self.profile.reminder {
            self.profile = Profile::default();
        }
        self
    }
}

impl Session {
    pub fn invalidate(&mut self) {
        self.reading = [false; 2];
        for feed in &mut self.feeds {
            feed.locked = true;
            if !feed.status.is_empty() {
                feed.status = "需要刷新".into();
            }
        }
    }

    pub fn connected(&self) -> bool {
        !self.profile.account.is_empty()
    }

    pub fn entry_access(&self, kind: bool, n: usize) -> EntryAccess {
        let feed = &self.feeds[kind as usize];
        if feed.locked {
            return EntryAccess::ReadOnly(if feed.auth_failed {
                "授权失效，请在 iCloud 账户中重新验证。"
            } else if feed.snapshot.is_some() {
                "当前为本地缓存，联网同步成功后可编辑。"
            } else {
                "当前连接尚未核验，请先刷新。"
            });
        }
        if let Some(r) = feed.editable(n) {
            return if feed.existing_only.iter().any(|t| t.id == r.target) {
                EntryAccess::ExistingOnly
            } else {
                EntryAccess::Writable
            };
        }
        // Only predefined messages reach the UI, never upstream error text.
        EntryAccess::ReadOnly(match feed.restrictions.get(n).map(String::as_str) {
            Some("shared") => "共享清单暂不支持修改。",
            Some("permissions") => "未能核验清单身份、版本或权限，请刷新。",
            Some("identity") => "未能核验提醒所属的私人清单。",
            Some("version") => "缺少提醒版本，请刷新后重试。",
            Some("document") => "标题或备注无法安全读取，请在 Apple 设备上编辑。",
            Some("notes_limit") => "备注超过 4000 字，请在 Apple 设备上编辑。",
            Some("parent") => "此提醒包含子任务，请在 Apple 设备上编辑。",
            Some("subtask") => "子任务请在 Apple 设备上编辑。",
            Some("linked") => "含附件、标签或关联记录，请在 Apple 设备上编辑。",
            Some("urgent") => "旧版缓存，请刷新后编辑。",
            Some("recurrence") => "此重复规则请在 Apple 设备上编辑。",
            _ if kind => "未能核验提醒与可写清单的对应关系，请刷新。",
            _ => "请检查日历权限，或在 Apple 设备上编辑复杂日程。",
        })
    }

    #[cfg(test)]
    pub fn native_cache_hit(&self) -> bool {
        self.feeds.iter().all(|f| f.snapshot.is_some() && f.locked)
    }
    pub fn proposal_source(&self, kind: usize, cal: &Calendar, list: i32) -> Option<String> {
        let target = self.feeds[kind].targets.get(usize::try_from(list).ok()?)?;
        let source = cal.sources[kind]
            .iter()
            .find(|s| s.capability() == Some(target.id.as_str()))?;
        (self.source_target(kind, source) == Some(list)).then(|| source.id.clone())
    }
    pub fn prepare_proposal(
        &self,
        cal: &Calendar,
        d: Draft,
    ) -> Result<(Change, String), &'static str> {
        if cal.editing.is_some() {
            return Err("请关闭编辑器后再试。");
        }
        self.feeds[d.reminder as usize].prepare(cal, d, "create")
    }
    pub fn source_target(&self, kind: usize, source: &cloud::Source) -> Option<i32> {
        let feed = &self.feeds[kind];
        if feed.locked {
            return None;
        }
        let id = source.capability()?;
        feed.targets
            .iter()
            .position(|t| t.id == id)
            .map(|i| i as i32)
    }
    pub fn destination(&self, kind: usize, cal: &Calendar) -> Option<i32> {
        let feed = &self.feeds[kind];
        if feed.locked || feed.targets.is_empty() {
            return None;
        }
        let sources = &cal.sources[kind];
        if cal.source_id.is_empty() {
            return Some(
                sources
                    .iter()
                    .find(|s| s.default && s.writable)
                    .and_then(|s| {
                        feed.targets
                            .iter()
                            .position(|t| Some(t.id.as_str()) == s.capability())
                    })
                    .unwrap_or(0) as i32,
            );
        }
        let selected = sources
            .iter()
            .find(|s| s.id == cal.source_id)?
            .capability()?;
        feed.targets
            .iter()
            .position(|t| t.id == selected)
            .map(|index| index as i32)
    }

    pub fn render(&self, w: &Orchard) {
        let mut sections = Vec::new();
        for (name, report) in ["iCloud 日历", "iCloud 提醒事项"]
            .into_iter()
            .zip(&self.reports)
        {
            if !report.is_empty() {
                sections.push(format!("{name}    {report}"));
            }
        }
        if !sections.is_empty() {
            let local = [self.vault_time.as_str(), self.cache_time.as_str()]
                .into_iter()
                .filter(|v| !v.is_empty())
                .collect::<Vec<_>>()
                .join("    ");
            if !local.is_empty() {
                sections.push(local);
            }
        }
        w.set_sync_report(sections.join("\n\n").into());
        w.set_bound(self.connected());
        w.set_identity(self.profile.account.clone().into());
        w.set_region(self.profile.china);
        for (i, feed) in self.feeds.iter().enumerate() {
            let choices = feed
                .targets
                .iter()
                .filter(|_| !feed.locked)
                .map(|t| SharedString::from(t.name.as_str()))
                .collect::<Vec<_>>();
            let status = if feed.status.is_empty() {
                "未连接"
            } else {
                &feed.status
            };
            if i == 0 {
                w.set_calendar_state(
                    feed.state(!self.profile.password.is_empty(), self.reading[i]),
                );
                w.set_event_lists(ModelRc::new(VecModel::from(choices)));
                w.set_calendar_status(status.into());
            } else {
                w.set_reminder_state(feed.state(self.profile.reminder, self.reading[i]));
                w.set_task_lists(ModelRc::new(VecModel::from(choices)));
                w.set_reminder_status(status.into());
            }
        }
    }
}

impl Controller {
    pub(super) fn bind_cloud(self: &Rc<Self>, w: &Orchard) {
        let a = self.clone();
        w.on_connect(move |account, china, app_password, secret| {
            let Some(w) = a.ui.upgrade() else { return };
            if w.get_dialog() != 3 || w.get_busy() || w.get_syncing() {
                return;
            }
            let account = account.trim().to_owned();
            if account.is_empty() || (app_password.is_empty() && secret.is_empty()) {
                w.set_error("请填写 Apple 账户和至少一种密码。".into());
                return;
            }
            if a.session.borrow().connected()
                && (account != a.session.borrow().profile.account
                    || china != a.session.borrow().profile.china)
            {
                w.set_error("切换账户或地区前，请先退出当前账户。".into());
                return;
            }
            let profile = Profile {
                account,
                china,
                password: app_password.trim().into(),
                reminder: false,
            };
            a.sync(
                &w,
                Job::Login {
                    profile,
                    secret: secret.to_string(),
                },
            );
        });
        let a = self.clone();
        w.on_preview(move |op| {
            let Some(w) = a.ui.upgrade() else { return };
            if w.get_busy()
                || w.get_writing()
                || w.get_signing_in()
                || !matches!(w.get_dialog(), 1 | 6 | 7 | 11)
            {
                return;
            }
            let draft = w.get_draft();
            let kind = draft.reminder;
            let c = a.calendar.borrow();
            if w.get_dialog() == 11 && op != "edit" && draft != c.draft() {
                w.set_error("请先保存更改，或关闭详情放弃更改。".into());
                return;
            }
            let s = a.session.borrow();
            let feed = &s.feeds[kind as usize];
            match feed.prepare(&c, draft, op.as_str()) {
                Ok((change, text)) => {
                    a.plan.replace(Some((kind, change)));
                    w.set_preview_text(text.into());
                    w.set_error("".into());
                    w.set_dialog(8);
                }
                Err(msg) => w.set_error(msg.into()),
            }
        });
        let a = self.clone();
        w.on_submit(move || {
            if let Some(w) = a.ui.upgrade()
                && w.get_dialog() == 8
                && !w.get_busy()
                && !w.get_syncing()
                && let Some((kind, change)) = a.plan.take()
            {
                a.sync(&w, Job::Write(kind, Box::new(change)));
                if w.get_writing() && w.get_dialog() == 0 {
                    a.resume_sidebar(&w);
                }
            }
        });
        let a = self.clone();
        w.on_logout(move || {
            if let Some(w) = a.ui.upgrade()
                && w.get_dialog() == 9
                && !w.get_syncing()
                && !w.get_busy()
            {
                a.sync(&w, Job::Logout);
            }
        });
    }

    pub(super) fn sync(self: &Rc<Self>, w: &Orchard, job: Job) {
        if w.get_busy() || self.process.borrow().is_some() {
            return;
        }
        let span = match &job {
            Job::Write(kind, _) => {
                let session = self.session.borrow();
                let feed = &session.feeds[*kind as usize];
                let Some(span) = feed.span.filter(|_| !feed.locked) else {
                    w.set_error("连接状态已变化，请取消并刷新后再操作。".into());
                    return;
                };
                span
            }
            _ => self.calendar.borrow().window(),
        };
        let range = span.range();
        let logout = matches!(job, Job::Logout);
        let login = matches!(job, Job::Login { .. });
        let writing = matches!(job, Job::Write(..));
        let queued = writing && self.planner.running();
        let ai_single = writing && !queued && w.get_ai_editing();
        let approved = w.get_preview_text();
        // Release the submitting view now. The async continuation owns the
        // approved change, never the draft or selection opened afterwards.
        w.set_syncing(true);
        w.set_signing_in(login);
        w.set_writing(writing || logout);
        w.set_busy(logout);
        if !queued {
            w.set_cloud_note(
                if logout {
                    "正在退出…"
                } else if writing {
                    "写入核验中…"
                } else {
                    "登录中…"
                }
                .into(),
            );
            w.set_dialog(0);
            w.set_preview_text("".into());
            w.set_draft(Draft::default());
            w.set_ai_editing(false);
            self.calendar.borrow_mut().editing = None;
            w.set_error("".into());
            w.invoke_clear_credentials();
        }
        let id = self.generation.get() + 1;
        self.generation.set(id);
        let (tx, rx) = mpsc::channel(1);
        self.challenge.replace(Some(tx));
        let batch = Batch {
            profile: self.session.borrow().profile.clone(),
            pipes: std::array::from_fn(|i| self.pipes[i].take()),
            results: [None, None],
            reports: Default::default(),
            storage_error: false,
        };
        let ui = w.as_weak();
        let task = self
            .runtime
            .spawn(batch.run(job, range, rx, move |message, sms| {
                let _ = ui.upgrade_in_event_loop(move |w| {
                    w.invoke_prompt(id as i32, message.into(), sms)
                });
            }));
        self.process.replace(Some(task.abort_handle()));
        let a = self.clone();
        if slint::spawn_local(async move {
            let result = task.await;
            let Some(w) = a.ui.upgrade() else { return };
            if a.generation.get() != id {
                return;
            }
            a.process.take();
            a.challenge.take();
            if logout {
                w.set_busy(false);
            }
            if !queued {
                w.set_syncing(false);
                w.set_writing(false);
            }
            if login {
                w.set_signing_in(false);
                w.set_challenge_ready(false);
                if w.get_dialog() == 4 {
                    w.set_dialog(0);
                    w.set_error("".into());
                }
                w.invoke_clear_credentials();
            }
            let mut cal = a.calendar.borrow_mut();
            let mut session = a.session.borrow_mut();
            let Ok(batch) = result else {
                if ai_single {
                    a.planner_failed_background(&w, cloud::UNKNOWN);
                }
                for feed in &mut session.feeds {
                    feed.locked = true;
                }
                session.render(&w);
                if writing && a.planner.running() {
                    drop(session);
                    drop(cal);
                    a.finish_step(&w, Err(cloud::UNKNOWN.to_owned()));
                    return;
                }
                if writing {
                    w.set_failed_preview(approved.clone());
                    w.set_write_notice(cloud::UNKNOWN.into());
                    w.set_cloud_note("结果未知".into());
                } else {
                    w.set_cloud_problem("连接中断，请重新刷新。".into());
                    w.set_cloud_note("连接中断".into());
                }
                return;
            };
            for (slot, pipe) in a.pipes.iter().zip(batch.pipes) {
                slot.replace(pipe);
            }
            if logout {
                *session = Session::default();
                cal.items.retain(|i| i.id > 0);
                cal.sources = Default::default();
                cal.source_id.clear();
                cal.filter = 0;
                w.set_query("".into());
                w.set_cloud_note("".into());
            } else if login && !session.connected() {
                // An earlier failed, unbound login may have used another account.
                *session = Session::default();
            }
            session.profile = batch.profile;
            let mut errors = Vec::new();
            let mut refreshed = false;
            let mut write_error = cloud::UNKNOWN;
            let clock = Local::now().format("%H:%M").to_string();
            for (i, result) in batch.results.into_iter().enumerate() {
                let Some((result, received)) = result else {
                    continue;
                };
                session.reports[i] = batch.reports[i].clone();
                let feed = &mut session.feeds[i];
                match result {
                    Ok(data) => {
                        feed.apply(&mut cal, i, data, span, None, received);
                        refreshed = true;
                    }
                    Err(e) => {
                        write_error = e;
                        if matches!(e, cloud::URGENT_IDENTITY | cloud::URGENT_CONFIG) {
                            // The provider refused before dispatch. Normal edits remain available.
                            errors.push(format!("提醒事项 · {e}"));
                            continue;
                        }
                        feed.locked = true;
                        feed.problem = Some(e);
                        feed.auth_failed = e == cloud::AUTH;
                        feed.status = if feed.auth_failed {
                            "需要重新登录"
                        } else {
                            "刷新失败"
                        }
                        .into();
                        let service = if i == 0 { "日历" } else { "提醒事项" };
                        errors.push(format!("{service} · {e}"));
                    }
                }
            }
            if writing && !refreshed && errors.is_empty() {
                errors.push(cloud::UNKNOWN.into());
            }
            if batch.storage_error {
                errors.push(cloud::STORAGE.into());
            }
            if logout || batch.storage_error {
                w.set_storage_issue(batch.storage_error);
            }
            if !queued {
                if logout {
                    a.planner.reset(&w);
                    w.set_ai_return(0);
                    w.set_ai_report("".into());
                    w.set_write_notice("".into());
                    w.set_failed_preview("".into());
                    w.set_batch_notice("".into());
                }
                if !writing {
                    w.set_cloud_problem(errors.join("\n").into());
                } else if !errors.is_empty() {
                    w.set_failed_preview(approved);
                    w.set_write_notice(errors.join("\n").into());
                }
                let note = if !errors.is_empty() {
                    if writing && write_error == cloud::UNKNOWN {
                        "结果未知"
                    } else if refreshed {
                        "部分失败"
                    } else if writing {
                        "写入失败"
                    } else if logout {
                        "清除失败"
                    } else {
                        "登录失败"
                    }
                    .to_owned()
                } else if writing && refreshed {
                    format!("{clock} 已回读核验")
                } else if login && refreshed {
                    if session
                        .feeds
                        .iter()
                        .any(|f| f.locked || f.problem.is_some())
                    {
                        "部分待刷新".to_owned()
                    } else {
                        format!("{clock} 已同步")
                    }
                } else {
                    String::new()
                };
                w.set_cloud_note(note.into());
            }
            session.render(&w);
            cal.render(&w);
            drop(session);
            drop(cal);
            if logout || login {
                a.background.reset();
            }
            if writing && a.planner.running() {
                a.finish_step(
                    &w,
                    if refreshed {
                        Ok(())
                    } else {
                        Err(write_error.to_owned())
                    },
                );
                return;
            }
            if ai_single {
                if refreshed {
                    a.planner_saved_background(&w);
                } else {
                    a.planner_failed_background(&w, write_error);
                }
            }
            if refreshed {
                a.schedule_navigation();
            }
        })
        .is_err()
        {
            if let Some(task) = self.process.take() {
                task.abort();
            }
            self.challenge.take();
            w.set_signing_in(false);
            w.set_busy(false);
            w.set_syncing(false);
            w.set_writing(false);
            w.set_cloud_note("任务中断".into());
            if writing {
                w.set_write_notice(cloud::UNKNOWN.into());
            } else {
                w.set_cloud_problem("无法更新窗口，请重新打开核对。".into());
            }
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use orchard::local::Item;
    fn feed() -> Feed {
        Feed {
            targets: vec![Target {
                id: "scope".into(),
                name: "家庭".into(),
            }],
            refs: vec![Some(Reference {
                id: "id".into(),
                version: "version".into(),
                target: "scope".into(),
            })],
            ..Default::default()
        }
    }

    #[test]
    fn service_status_preserves_success_time_without_reporting_cached_reads_as_synced() {
        let mut f = Feed::default();
        assert_eq!(f.state(false, false).label, "未配置");
        f.last_success = Some("01-02 11:31".into());
        f.status = "增量 · 2 条".into();
        let state = f.state(true, false);
        assert!(state.ok && !state.failed && state.detail.contains("增量"));
        assert!(!f.state(true, true).ok);
        f.locked = true;
        f.problem = Some(cloud::ENDED);
        f.auth_failed = true;
        let ended = f.state(true, false);
        assert!(ended.auth && ended.failed && !ended.ok);
        assert_eq!(ended.stamp, state.stamp);
        assert_eq!(ended.detail, cloud::ENDED);
        let cached = Feed {
            snapshot: Some("01-02 11:00".into()),
            locked: true,
            ..Default::default()
        }
        .state(true, false);
        assert!(!cached.ok && cached.stamp.contains("本地缓存"));
    }

    #[test]
    fn preview_validates_date_time_title_and_scope() {
        let mut c = Calendar::new();
        c.selected = NaiveDate::from_ymd_opt(2026, 12, 24).unwrap();
        c.anchor = c.selected;
        let mut d = Draft {
            title: "测试".into(),
            ..Default::default()
        };
        let s = feed();
        assert!(s.prepare(&c, d.clone(), "create").is_err());
        d.reminder = true;
        assert!(
            s.prepare(&c, d.clone(), "create")
                .unwrap()
                .1
                .contains("无日期")
        );
        d.reminder = false;
        d.date = "2026-12-24".into();
        assert!(
            s.prepare(&c, d.clone(), "create")
                .unwrap()
                .1
                .contains("全天")
        );
        d.start = "10:30".into();
        d.finish = "09:00".into();
        assert!(s.prepare(&c, d.clone(), "create").is_err());
        d.finish = "11:00".into();
        let (change, text) = s.prepare(&c, d.clone(), "create").unwrap();
        assert_eq!(change.target, "scope");
        assert!(text.contains("10:30") && text.contains("11:00"));
        d.title = "a\nb".into();
        assert!(s.prepare(&c, d.clone(), "create").is_err());
        d.title = "other".into();
        d.date = "2027-12-24".into();
        assert!(s.prepare(&c, d, "create").is_err());
    }

    #[test]
    fn preview_distinguishes_moved_event_from_duplicate_or_lossy_edit() {
        let mut cal = Calendar::new();
        cal.anchor = "2026-12-25".parse().unwrap();
        cal.items.push(Item {
            title: "会议".into(),
            date: "2026-12-25".into(),
            notes: "保留".into(),
            list: "家庭".into(),
            ..Default::default()
        });
        cal.editing = Some(0);
        let s = feed();
        let mut d = cal.draft();
        assert!(s.prepare(&cal, d.clone(), "edit").is_err());
        d.date = "2027-04-01".into();
        d.notes = "".into();
        let (change, preview) = s.prepare(&cal, d.clone(), "edit").unwrap();
        assert_eq!(change.version, "version");
        assert!(
            preview.contains("2027-04-01")
                && preview.contains("保留")
                && preview.contains("备注：无")
        );
        d.start = "09:30".into();
        d.finish = "10:00".into();
        assert!(s.prepare(&cal, d, "edit").is_err());
    }

    #[test]
    fn recurring_reminder_preview_requires_valid_schedule_and_current_rule() {
        let mut cal = Calendar::new();
        cal.anchor = "2026-12-25".parse().unwrap();
        cal.items.push(Item {
            title: "喝水".into(),
            list: "家庭".into(),
            reminder: true,
            date: "2026-12-25".into(),
            frequency: 1,
            every: 2,
            rule_key: "rule-tag".into(),
            ..Default::default()
        });
        cal.editing = Some(0);
        let s = feed();
        let mut d = cal.draft();
        for op in ["complete", "delete", "edit"] {
            assert!(s.prepare(&cal, d.clone(), op).is_err());
        }
        d.notes = "多行\n备注".into();
        let (change, preview) = s.prepare(&cal, d.clone(), "edit").unwrap();
        assert_eq!(change.rule_key.as_deref(), Some("rule-tag"));
        assert!(preview.contains("每 2 天") && preview.contains("备注"));
        d.frequency = 5;
        assert!(s.prepare(&cal, d.clone(), "edit").is_err());
        d.start = "11:30".into();
        assert!(s.prepare(&cal, d.clone(), "edit").is_ok());
        for invalid in ["", "-1", "0", "1000", "一"] {
            d.every = invalid.into();
            assert!(s.prepare(&cal, d.clone(), "edit").is_err());
        }
        d.every = "1".into();
        d.notes = "果".repeat(4001).into();
        assert!(s.prepare(&cal, d, "edit").is_err());
    }

    #[test]
    fn updates_require_matching_item_and_fresh_reference() {
        let mut c = Calendar::new();
        c.editing = Some(0);
        c.items.push(Item {
            title: "one".into(),
            reminder: true,
            list: "家庭".into(),
            ..Default::default()
        });
        let mut s = feed();
        let prepare = |s: &Feed, c: &Calendar, op: &str| {
            s.prepare(
                c,
                Draft {
                    reminder: true,
                    ..Default::default()
                },
                op,
            )
        };
        assert!(prepare(&s, &c, "create").is_err());
        assert!(prepare(&s, &c, "reopen").is_err());
        assert_eq!(prepare(&s, &c, "complete").unwrap().0.version, "version");
        assert!(prepare(&s, &c, "delete").unwrap().1.contains("其他设备"));
        c.items[0].list = "other".into();
        assert!(prepare(&s, &c, "delete").is_err());
        c.items[0].list = "家庭".into();
        s.locked = true;
        assert!(prepare(&s, &c, "complete").is_err());
        s.locked = false;
        s.refs.clear();
        assert!(prepare(&s, &c, "delete").is_err());
    }
}
