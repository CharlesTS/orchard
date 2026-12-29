//! Background reads. One batch at a time, two independent service pipes.
//! Slint owns all visible state. Tokio only sees the requested date range.
use super::*;
use std::{cell::Cell, time::Instant};
use tokio::task::JoinSet;

const MINUTES: [u64; 4] = [5, 10, 15, 30];

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Trigger {
    Restore,
    Manual,
    Navigate,
    Auto,
}

#[derive(Default)]
pub(crate) struct Background {
    timer: slint::Timer,
    auto: Cell<Option<Instant>>,
    navigation: Cell<Option<Instant>>,
    failures: Cell<u32>,
    cadence: Cell<usize>,
}

impl Background {
    #[cfg(test)]
    pub(crate) fn expire_interval(&self) {
        self.auto.set(Some(Instant::now()));
    }
    #[cfg(test)]
    pub(crate) fn navigation_idle(&self) -> bool {
        self.navigation.get().is_none()
    }
    pub(crate) fn reset(&self) {
        self.navigation.set(None);
        self.after_read(false);
    }
    pub(crate) fn set_cadence(&self, index: i32) {
        if let Some(&minutes) = MINUTES.get(index as usize) {
            self.cadence.set(index as usize);
            self.auto.set(Some(
                Instant::now() + Duration::from_secs(minutes * 60) * (1 << self.failures.get()),
            ));
        }
    }
    fn after_read(&self, failed: bool) {
        let n = if failed {
            (self.failures.get() + 1).min(3)
        } else {
            0
        };
        self.failures.set(n);
        self.auto.set(Some(
            Instant::now() + Duration::from_secs(MINUTES[self.cadence.get()] * 60) * (1 << n),
        ));
    }
    fn debounce(&self) {
        self.navigation
            .set(Some(Instant::now() + Duration::from_millis(320)));
    }
}

impl Feed {
    fn manual_only(&self) -> bool {
        self.auth_failed || self.problem == Some(cloud::ACCESS)
    }

    fn covers(&self, visible: Span) -> bool {
        self.span.is_some_and(|s| s.covers(visible))
    }
    pub(super) fn apply(
        &mut self,
        cal: &mut Calendar,
        i: usize,
        data: cloud::Data,
        span: Span,
        elapsed: Option<Duration>,
        received: chrono::DateTime<Local>,
    ) {
        let timing = elapsed
            .map(|t| format!(" · {:.1} 秒", t.as_secs_f32()))
            .unwrap_or_default();
        let warning = if data.session_warning {
            " · 会话更新未保存，请刷新"
        } else if data.cached {
            ""
        } else {
            " · 缓存未保存"
        };
        let existing_only: Vec<Target> = data
            .sources
            .iter()
            .filter_map(|source| {
                Some(Target {
                    id: source.existing_only()?.to_owned(),
                    name: source.name.clone(),
                })
            })
            .collect();
        let limited = if existing_only.is_empty() {
            String::new()
        } else {
            format!(" · {} 个仅可修改", existing_only.len())
        };
        *self = Feed {
            status: format!(
                "{}{} 条 · {} 个可写{limited}{timing}{warning}",
                data.mode,
                data.items.len(),
                data.targets.len()
            ),
            targets: data.targets,
            existing_only,
            refs: data.refs,
            restrictions: data.restrictions,
            span: Some(span),
            last_success: Some(received.format("%m-%d %H:%M").to_string()),
            ..Default::default()
        };
        cal.replace_catalog(i, data.sources);
        cal.replace_cloud(i == 1, data.items);
    }
}

enum Update {
    Profile(Profile, Duration),
    Cache(Duration, usize),
    Snapshot(usize, Span, i64, cloud::Data),
    Remote(
        usize,
        ResultData,
        Duration,
        Option<Box<cloud::Pipe>>,
        String,
    ),
}

fn enabled(p: &Profile) -> [bool; 2] {
    [!p.password.is_empty(), p.reminder]
}

async fn read_service(
    trigger: Trigger,
    i: usize,
    p: Profile,
    span: Span,
    mut pipe: Option<cloud::Pipe>,
) -> Update {
    let reminder = i == 1;
    let (start, end) = span.range();
    let request = cloud::Request {
        kind: if reminder { "reminder" } else { "calendar" },
        account: p.account,
        china: p.china,
        password: if reminder { String::new() } else { p.password },
        start,
        end,
        persistent: true,
        workspace: true,
        cache: true,
        remember: false,
        resume: reminder && pipe.is_none(),
        sync: true,
        timings: true,
        confirmed: false,
        change: None,
    };
    let mut sample = cloud::Sample::default();
    let started = Instant::now();
    let result = timeout(
        Duration::from_secs(100),
        cloud::exchange(
            &mut pipe,
            request,
            &mut sample,
            mpsc::channel(1).1,
            |_, _| {},
        ),
    )
    .await
    .unwrap_or(Err("连接超时，请稍后刷新。"));
    let elapsed = started.elapsed();
    let op = match trigger {
        Trigger::Auto => "自动",
        Trigger::Manual => "手动",
        Trigger::Navigate => "浏览",
        Trigger::Restore => "启动",
    };
    let mut report = sample.describe(op, elapsed, &result);
    if reminder {
        let state = match &result {
            Ok(data) if data.session_warning => "会话更新未能持久化",
            Ok(_) => "已验证",
            Err(e) if *e == cloud::AUTH => "验证未通过，需重新授权",
            Err(e) if *e == cloud::STORAGE => "无法读取加密存储",
            Err(_) => "读取未完成，保留原会话",
        };
        report.push_str(&format!(
            "\n提醒事项{} · {state}",
            if sample.cold {
                "会话恢复"
            } else {
                "会话复用"
            }
        ));
    }
    Update::Remote(i, result, elapsed, pipe.map(Box::new), report)
}

struct ReadBatch {
    profile: Profile,
    pipes: [Option<cloud::Pipe>; 2],
    span: Span,
    visible: Span,
    skip: [bool; 2],
    trigger: Trigger,
}

impl ReadBatch {
    async fn run(mut self, tx: mpsc::UnboundedSender<Update>) -> Result<(), &'static str> {
        if self.trigger == Trigger::Restore {
            let started = Instant::now();
            self.profile = cloud::restore().await?;
            let _ = tx.send(Update::Profile(self.profile.clone(), started.elapsed()));
        }
        let services = enabled(&self.profile);
        let mut jobs = JoinSet::new();
        for (i, active) in services.into_iter().enumerate() {
            if active && !self.skip[i] {
                let pipe = self.pipes[i].take();
                jobs.spawn(read_service(
                    self.trigger,
                    i,
                    self.profile.clone(),
                    self.span,
                    pipe,
                ));
            }
        }
        // A slow disk must never delay starting network I/O.
        if matches!(self.trigger, Trigger::Restore | Trigger::Navigate) {
            let started = Instant::now();
            let entries = cloud::cached(&self.profile, self.visible).await;
            let _ = tx.send(Update::Cache(
                started.elapsed(),
                entries.iter().flatten().count(),
            ));
            for (i, entry) in entries.into_iter().enumerate() {
                if services[i]
                    && !self.skip[i]
                    && let Some((span, time, data)) = entry
                {
                    let _ = tx.send(Update::Snapshot(i, span, time, data));
                }
            }
        }
        while let Some(job) = jobs.join_next().await {
            let _ = tx.send(job.map_err(|_| "后台读取中断，请刷新。")?);
        }
        Ok(())
    }
}

impl Controller {
    pub(crate) fn start_refresh_loop(self: &Rc<Self>) {
        let weak = Rc::downgrade(self);
        self.background.timer.start(
            slint::TimerMode::Repeated,
            Duration::from_millis(160),
            move || {
                let Some(app) = weak.upgrade() else { return };
                let Some(w) = app.ui.upgrade() else { return };
                app.resume_batch(&w);
                if w.get_busy()
                    || w.get_dialog() != 0
                    || w.get_syncing()
                    || !app.session.borrow().connected()
                {
                    return;
                }
                let due = |at: Option<Instant>| at.is_some_and(|d| Instant::now() >= d);
                if due(app.background.navigation.get()) {
                    app.refresh(&w, Trigger::Navigate);
                } else if due(app.background.auto.get()) {
                    app.refresh(&w, Trigger::Auto);
                }
            },
        );
    }
    pub(crate) fn schedule_navigation(&self) {
        let session = self.session.borrow();
        let visible = self.calendar.borrow().visible();
        let services = enabled(&session.profile);
        if session
            .feeds
            .iter()
            .enumerate()
            .any(|(i, f)| services[i] && !f.manual_only() && !f.covers(visible))
        {
            self.background.debounce();
        } else {
            self.background.navigation.set(None);
        }
    }
    pub(crate) fn refresh(self: &Rc<Self>, w: &Orchard, trigger: Trigger) {
        let account_refresh = trigger == Trigger::Manual && matches!(w.get_dialog(), 3 | 13);
        if w.get_busy()
            || w.get_syncing()
            || self.process.borrow().is_some()
            || (w.get_dialog() != 0 && !account_refresh)
        {
            return;
        }
        self.background.navigation.set(None);
        let mut session = self.session.borrow_mut();
        let cal = self.calendar.borrow();
        let visible = cal.visible();
        let span = cal.window();
        let services = enabled(&session.profile);
        let skip = std::array::from_fn(|i| {
            let f = &session.feeds[i];
            trigger != Trigger::Restore
                && (!services[i]
                    || (trigger != Trigger::Manual && f.manual_only())
                    || (trigger == Trigger::Navigate && f.covers(visible) && !f.locked))
        });
        if skip == [true, true] {
            self.background.after_read(false);
            return;
        }
        let batch = ReadBatch {
            profile: session.profile.clone(),
            pipes: std::array::from_fn(|i| if skip[i] { None } else { self.pipes[i].take() }),
            span,
            visible,
            skip,
            trigger,
        };
        let id = self.generation.get() + 1;
        self.generation.set(id);
        w.set_syncing(true);
        w.set_cloud_note(
            if trigger == Trigger::Restore {
                "恢复会话…"
            } else {
                "同步中…"
            }
            .into(),
        );
        session.reading = skip.map(|skipped| !skipped);
        session.render(w);
        drop(session);
        let (tx, mut rx) = mpsc::unbounded_channel();
        let task = self.runtime.spawn(batch.run(tx));
        self.process.replace(Some(task.abort_handle()));
        let app = self.clone();
        if slint::spawn_local(async move {
            let mut failed = false;
            let mut deferred = false;
            let mut outdated = false;
            while let Some(update) = rx.recv().await {
                let Some(w) = app.ui.upgrade() else { return };
                if app.generation.get() != id {
                    return;
                }
                let mut session = app.session.borrow_mut();
                let mut cal = app.calendar.borrow_mut();
                // Dialogs hold row indices and target choices. Do not reorder either
                // under a draft. Re-read after the user finishes editing.
                let editing = matches!(w.get_dialog(), 1 | 2 | 6 | 7 | 8 | 11 | 14 | 18);
                match update {
                    Update::Cache(elapsed, hits) => {
                        session.cache_time = format!(
                            "最近本地快照 {} ms · 命中 {} 项服务",
                            elapsed.as_millis(),
                            hits
                        );
                    }
                    Update::Profile(profile, elapsed) => {
                        session.vault_time = format!(
                            "启动凭据读取 {} ms · 日历专用密码{} · 提醒事项会话{}",
                            elapsed.as_millis(),
                            if profile.password.is_empty() {
                                "未保存"
                            } else {
                                "已读取"
                            },
                            if profile.reminder {
                                "已读取"
                            } else {
                                "未保存"
                            }
                        );
                        w.set_storage_issue(false);
                        session.reading = enabled(&profile);
                        session.profile = profile;
                    }
                    Update::Snapshot(i, range, time, data) => {
                        let f = &mut session.feeds[i];
                        if editing || !range.covers(cal.visible()) || f.covers(cal.visible()) {
                            continue;
                        }
                        let stamp = chrono::DateTime::from_timestamp(time, 0)
                            .map(|d| d.with_timezone(&Local).format("%m-%d %H:%M").to_string())
                            .unwrap_or_default();
                        *f = Feed {
                            locked: true,
                            snapshot: Some(stamp.clone()),
                            span: Some(range),
                            status: format!("缓存 · {stamp} · 只读"),
                            ..Default::default()
                        };
                        cal.replace_catalog(i, data.sources);
                        cal.replace_cloud(i == 1, data.items);
                        w.set_cloud_note("缓存 · 同步中…".into());
                    }
                    Update::Remote(i, result, elapsed, pipe, report) => {
                        session.reading[i] = false;
                        session.reports[i] = report;
                        app.pipes[i].replace(pipe.map(|p| *p));
                        let f = &mut session.feeds[i];
                        match result {
                            Ok(_) if editing => {
                                deferred = true;
                                if i == 1 && f.span != Some(span) {
                                    f.locked = true;
                                }
                                continue;
                            }
                            Ok(data) => {
                                if !span.covers(cal.visible()) {
                                    // A late response must not evict the currently visible rows.
                                    // The reminders pipe is now bound to a different range.
                                    if i == 1 {
                                        f.locked = true;
                                    }
                                    outdated = true;
                                    continue;
                                }
                                f.apply(&mut cal, i, data, span, Some(elapsed), Local::now());
                            }
                            Err(e) => {
                                failed = true;
                                f.locked = true;
                                f.problem = Some(e);
                                f.auth_failed = e == cloud::AUTH;
                                let info = if f.auth_failed { "请重新登录" } else { e };
                                f.status = match &f.snapshot {
                                    Some(stamp) => format!("缓存 {stamp} · 只读 · {info}"),
                                    None if f.span.is_some() => format!("上次数据 · {info}"),
                                    None => info.to_string(),
                                };
                            }
                        }
                    }
                }
                if !editing {
                    session.render(&w);
                    cal.render(&w);
                }
            }
            let result = task.await;
            let Some(w) = app.ui.upgrade() else { return };
            if app.generation.get() != id {
                return;
            }
            app.process.take();
            w.set_syncing(false);
            let mut session = app.session.borrow_mut();
            if !matches!(result, Ok(Ok(()))) {
                failed = true;
                session.invalidate();
                if trigger == Trigger::Restore && !session.connected() {
                    w.set_storage_issue(true);
                    w.set_cloud_problem(cloud::STORAGE.into());
                }
            }
            app.background.after_read(failed);
            if deferred && !failed {
                app.background
                    .auto
                    .set(Some(Instant::now() + Duration::from_millis(500)));
            }
            let issues = session
                .feeds
                .iter()
                .enumerate()
                .filter_map(|(i, f)| {
                    let name = if i == 0 { "日历" } else { "提醒事项" };
                    f.problem.map(|e| format!("{name} · {e}"))
                })
                .collect::<Vec<_>>();
            if !issues.is_empty() {
                w.set_cloud_problem(issues.join("\n").into());
            } else if failed && !w.get_storage_issue() {
                w.set_cloud_problem("同步中断，已保留原数据，请刷新重试。".into());
            } else if !failed && !deferred && !outdated && !w.get_storage_issue() {
                w.set_cloud_problem("".into());
            }
            let note = if session.feeds.iter().any(|f| f.auth_failed) {
                "请检查账户".to_owned()
            } else if session.feeds.iter().any(|f| f.snapshot.is_some()) {
                "缓存 · 刷新失败".to_owned()
            } else if failed || !issues.is_empty() {
                "刷新失败 · 见账户".to_owned()
            } else if deferred {
                "编辑后刷新".to_owned()
            } else if outdated {
                "等待刷新".to_owned()
            } else {
                format!("{} 已同步", Local::now().format("%H:%M"))
            };
            w.set_cloud_note(note.into());
            if !matches!(w.get_dialog(), 1 | 2 | 6 | 7 | 8 | 11 | 14 | 18) {
                session.render(&w);
            }
            drop(session);
            if w.get_dialog() == 13 || w.get_ai_return() == 13 {
                app.after_planner_refresh(&w, failed);
            }
            if outdated {
                app.background.debounce();
            }
        })
        .is_err()
        {
            if let Some(task) = self.process.take() {
                task.abort();
            }
            let mut session = self.session.borrow_mut();
            session.reading = [false; 2];
            session.render(w);
            w.set_syncing(false);
            w.set_cloud_note("刷新失败".into());
            w.set_cloud_problem("无法启动后台刷新。".into());
        }
    }
}
