#![windows_subsystem = "windows"]

mod calendar;
mod cloud;
mod editor;
mod frost;
mod planner;
mod proposal;
mod sync;
use calendar::Calendar;
use orchard::local::{self, Action};
use slint::ComponentHandle;
use std::{
    cell::{Cell as Flag, RefCell},
    path::PathBuf,
    rc::Rc,
};
use tokio::{runtime::Handle, sync::mpsc, task::AbortHandle};
slint::include_modules!();

// A deferred navigation must never hold a row index across a write.
enum Sidebar {
    Close,
    Page(bool),
    Filter(usize),
    Source(bool, String),
    Visibility(usize, String, bool),
}

struct Controller {
    pending_sidebar: RefCell<Option<Sidebar>>,
    ui: slint::Weak<Orchard>,
    runtime: Handle,
    calendar: RefCell<Calendar>,
    generation: Flag<u64>,
    challenge: RefCell<Option<mpsc::Sender<cloud::Answer>>>,
    pipes: [RefCell<Option<cloud::Pipe>>; 2],
    process: RefCell<Option<AbortHandle>>,
    session: RefCell<sync::Session>,
    startup: Flag<bool>,
    background: sync::Background,
    plan: RefCell<Option<(bool, cloud::Change)>>,
    planner: planner::Planner,
}

fn database() -> Result<PathBuf, local::Error> {
    let parent = std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .ok_or(local::Error::Storage(None))?;
    Ok(parent.join("Orchard").join("orchard.sqlite3"))
}

impl Controller {
    fn local(self: &Rc<Self>, w: &Orchard, action: Action) {
        if w.get_busy() || (!w.get_syncing() && self.process.borrow().is_some()) {
            return;
        }
        let batch_local = matches!(action, Action::CreateOnce(_));
        let load = matches!(action, Action::Load);
        let visibility = matches!(action, Action::Visibility { .. }) || self.startup.get();
        let preferences = matches!(action, Action::Preferences(_)) || self.startup.get();
        let saved = match &action {
            Action::Save(i) if matches!(w.get_dialog(), 1 | 11 | 14) => Some(i.clone()),
            _ => None,
        };
        w.set_busy(true);
        w.set_error("".into());
        let job = self.runtime.spawn_blocking(move || {
            let path = database()?;
            Ok((
                local::execute(&path, action)?,
                preferences.then(|| local::preferences(&path)).transpose()?,
                visibility.then(|| local::visibility(&path)).transpose()?,
                path.with_file_name("icloud.dpapi")
                    .try_exists()
                    .unwrap_or(true),
            ))
        });
        let app = self.clone();
        if slint::spawn_local(async move {
            let result = job.await.unwrap_or(Err(local::Error::Storage(None)));
            let Some(w) = app.ui.upgrade() else { return };
            w.set_busy(false);
            let mut cal = app.calendar.borrow_mut();
            let startup = app.startup.replace(false);
            let mut next = None;
            if batch_local {
                let outcome = result
                    .map(|(items, _, _, _)| {
                        cal.replace_local(items);
                        cal.render(&w);
                    })
                    .map_err(|e| e.to_string());
                drop(cal);
                app.finish_step(&w, outcome);
                return;
            }
            let detail_save = w.get_dialog() == 11 && saved.is_some();
            let plan_saved = result.is_ok() && w.get_ai_editing() && saved.is_some();
            match result {
                Ok((items, settings, hidden, stored)) => {
                    if let Some(hidden) = hidden {
                        cal.apply_visibility(hidden);
                    }
                    if let Some(p) = settings {
                        app.background.set_cadence(p.interval);
                        w.set_interval(p.interval);
                        w.set_reduce_motion(p.reduced);
                        w.set_theme_mode(p.theme);
                    }
                    cal.replace_local(items);
                    if stored && (startup || (load && !app.session.borrow().connected())) {
                        next = Some(sync::Trigger::Restore);
                    } else if load {
                        next = Some(sync::Trigger::Manual);
                    }
                    if let Some(item) = saved {
                        w.set_task_tab(0);
                        if let Ok(d) = item.date.parse() {
                            cal.selected = d;
                            if d < cal.visible().first || d >= cal.visible().end {
                                cal.jump(d);
                                next = Some(sync::Trigger::Manual);
                            }
                        }
                        if item.date.is_empty() || !item.reminder {
                            cal.tasks = item.reminder;
                        }
                        if cal.filter != 0 {
                            cal.source_id.clear();
                            cal.filter = calendar::LISTS
                                .iter()
                                .position(|n| *n == item.list)
                                .map_or(0, |i| i + 1);
                        }
                        w.set_query("".into());
                        if item.done {
                            w.set_hide_done(false);
                        }
                    }
                    cal.editing = None;
                    w.set_dialog(0);
                    w.set_draft(Draft::default());
                }
                Err(error) => {
                    w.set_error(error.to_string().into());
                    if matches!(w.get_dialog(), 2 | 14) {
                        w.set_dialog(1);
                    }
                }
            }
            cal.render(&w);
            drop(cal);
            if detail_save {
                if w.get_dialog() == 0 {
                    app.resume_sidebar(&w);
                } else {
                    app.pending_sidebar.take();
                }
            }
            if plan_saved {
                app.planner_saved(&w);
            }
            if let Some(job) = next {
                app.refresh(&w, job);
            }
        })
        .is_err()
        {
            w.set_busy(false);
            w.set_error("窗口无法接收结果，请重新打开核对。".into());
        }
    }
    fn sidebar(self: &Rc<Self>, action: Sidebar) {
        let Some(w) = self.ui.upgrade() else { return };
        if w.get_busy() || !matches!(w.get_dialog(), 0 | 11) {
            return;
        }
        if w.get_dialog() == 11
            && (!w.get_cloud_form() || w.get_mutable_entry())
            && w.get_draft() != self.calendar.borrow().draft()
        {
            self.pending_sidebar.replace(Some(action));
            w.invoke_frost();
            w.set_dialog(18);
            return;
        }
        self.navigate_sidebar(&w, action);
    }

    fn resume_sidebar(self: &Rc<Self>, w: &Orchard) {
        if let Some(action) = self.pending_sidebar.take() {
            self.navigate_sidebar(w, action);
        }
    }

    fn navigate_sidebar(self: &Rc<Self>, w: &Orchard, action: Sidebar) {
        self.calendar.borrow_mut().editing = None;
        w.set_active_row(-1);
        w.set_editing(false);
        w.set_dialog(0);
        w.set_draft(Draft::default());
        w.set_entry_note("".into());
        w.set_mutable_entry(false);
        w.set_existing_only(false);
        w.set_error("".into());
        match action {
            Sidebar::Close => (),
            Sidebar::Page(tasks) => self.update(|c, w| {
                c.tasks = tasks;
                if tasks && c.filter == 4 {
                    c.select_filter(0);
                }
                w.set_query("".into());
            }),
            Sidebar::Filter(index) => self.update(|c, w| {
                c.select_filter(index);
                if index >= 4 {
                    c.tasks = index == 5;
                    w.set_query("".into());
                }
            }),
            Sidebar::Source(reminder, id) => self.update(|c, w| {
                if c.has_source(reminder as usize, &id) {
                    c.filter = 4 + reminder as usize;
                    c.source_id = id;
                    c.tasks = reminder;
                    w.set_query("".into());
                }
            }),
            Sidebar::Visibility(group, key, hidden) => {
                if key.is_empty() || self.calendar.borrow().has_source(group, &key) {
                    self.local(w, Action::Visibility { group, key, hidden });
                }
            }
        }
    }

    fn cancel(&self, w: &Orchard) {
        if w.get_busy() || self.cancel_planner(w) {
            return;
        }
        if matches!(w.get_dialog(), 8 | 18) && self.pending_sidebar.take().is_some() {
            self.plan.take();
            w.set_preview_text("".into());
            w.set_dialog(11);
            return;
        }
        // Only the verification sheet owns this login. Closing another editor
        // must never kill a worker, lose a pending 2FA prompt or reset a write.
        if w.get_dialog() == 4 && w.get_signing_in() && w.get_challenge_ready() {
            self.generation.set(self.generation.get() + 1);
            if let Some(task) = self.process.take() {
                task.abort();
            }
            self.challenge.take();
            w.set_signing_in(false);
            w.set_challenge_ready(false);
            w.set_syncing(false);
            let mut session = self.session.borrow_mut();
            session.invalidate();
            w.set_cloud_note("已取消登录".into());
            if session.connected() {
                w.set_cloud_problem("已保留原会话，请刷新后继续。".into());
            }
        }
        self.plan.take();
        w.set_preview_text("".into());
        self.calendar.borrow_mut().editing = None;
        self.session.borrow().render(w);
        w.set_busy(false);
        w.set_error("".into());
        w.set_dialog(0);
        w.set_draft(Draft::default());
        w.invoke_clear_credentials();
    }
    fn bind(self: &Rc<Self>, w: &Orchard) {
        // Keep only a weak reference to the window in each registered callback.
        let bind = |f: fn(&Rc<Self>, &Orchard)| {
            let app = self.clone();
            move || {
                if let Some(w) = app.ui.upgrade() {
                    f(&app, &w);
                }
            }
        };
        let weak = w.as_weak();
        w.window().on_close_requested(move || {
            if let Some(w) = weak.upgrade().filter(|w| w.get_writing()) {
                w.set_close_deferred(true);
                slint::CloseRequestResponse::KeepWindowShown
            } else {
                slint::CloseRequestResponse::HideWindow
            }
        });
        w.set_version(env!("CARGO_PKG_VERSION").into());
        w.on_duration_label(editor::duration_label);
        w.on_save_choices(editor::save_choices);
        w.on_save_preferences(bind(|a, w| {
            if w.get_dialog() == 5 {
                a.local(
                    w,
                    Action::Preferences(local::Preferences {
                        interval: w.get_interval(),
                        reduced: w.get_reduce_motion(),
                        theme: w.get_theme_mode(),
                    }),
                );
            }
        }));
        w.on_open_folder(bind(|a, w| {
            if w.get_dialog() != 5 {
                return;
            }
            let job = a.runtime.spawn_blocking(|| {
                let path = database().ok()?;
                let folder = path.parent()?;
                let explorer = PathBuf::from(std::env::var_os("SystemRoot")?).join("explorer.exe");
                std::process::Command::new(explorer)
                    .arg(folder)
                    .spawn()
                    .ok()
                    .map(drop)
            });
            let weak = w.as_weak();
            let _ = slint::spawn_local(async move {
                if job.await.ok().flatten().is_none()
                    && let Some(w) = weak.upgrade()
                {
                    w.set_error("无法打开本机数据目录。".into());
                }
            });
        }));
        w.on_cancel(bind(|a, w| a.cancel(w)));
        w.on_refresh(bind(|a, w| {
            if w.get_dialog() == 3 && !w.get_busy() && !w.get_syncing() {
                w.set_error("".into());
                a.refresh(w, sync::Trigger::Manual);
                return;
            }
            if w.get_syncing() || w.get_busy() || w.get_dialog() != 0 {
                return;
            }
            a.local(w, Action::Load);
        }));
        w.on_search(bind(|a, w| a.calendar.borrow().render(w)));
        w.on_save(bind(|a, w| {
            if !matches!(w.get_dialog(), 1 | 11 | 14)
                || w.get_cloud_form()
                || w.get_ai_editing() != (w.get_dialog() == 14)
            {
                return;
            }
            let item = a.calendar.borrow().item(w.get_draft());
            if let Some(i) = item {
                a.local(w, Action::Save(i));
            }
        }));
        w.on_remove(bind(|a, w| {
            if w.get_dialog() != 2 {
                return;
            }
            let action = {
                let c = a.calendar.borrow();
                c.editing
                    .and_then(|i| c.items.get(i))
                    .filter(|item| item.id > 0)
                    .map(|item| Action::Delete(item.id, item.version))
            };
            if let Some(action) = action {
                a.local(w, action);
            }
        }));
        let app = self.clone();
        w.on_navigate(move |step| {
            let Some(w) = app.ui.upgrade() else {
                return;
            };
            if w.get_busy() || w.get_dialog() != 0 {
                return;
            }
            let old = app.calendar.borrow().visible();
            app.update(|c, _| c.navigate(step));
            if old != app.calendar.borrow().visible() {
                app.schedule_navigation();
            }
        });
        let app = self.clone();
        w.on_scroll_weeks(move |weeks| {
            app.update(|c, _| c.scroll(weeks));
            app.schedule_navigation();
        });
        let app = self.clone();
        w.on_select_day(move |i| {
            app.update(|c, w| {
                if let Some(d) = c.date_at(i) {
                    c.selected = d;
                    w.set_query("".into());
                }
            })
        });
        let app = self.clone();
        w.on_switch_page(move |tasks| app.sidebar(Sidebar::Page(tasks)));
        let app = self.clone();
        w.on_choose_list(move |index| {
            if (0..=5).contains(&index) {
                app.sidebar(Sidebar::Filter(index as usize));
            }
        });
        let app = self.clone();
        w.on_visibility(move |group, key, hidden| {
            if (0..=2).contains(&group) {
                app.sidebar(Sidebar::Visibility(group as usize, key.to_string(), hidden));
            }
        });
        let app = self.clone();
        w.on_choose_source(move |reminder, id| {
            app.sidebar(Sidebar::Source(reminder, id.to_string()))
        });
        w.on_close_detail(bind(|a, _| a.sidebar(Sidebar::Close)));
        let app = self.clone();
        w.on_leave_detail(move |save| {
            let Some(w) = app.ui.upgrade() else { return };
            if w.get_dialog() != 18 || w.get_busy() || app.pending_sidebar.borrow().is_none() {
                return;
            }
            if !save {
                app.resume_sidebar(&w);
                return;
            }
            w.set_dialog(11);
            if w.get_cloud_form() {
                w.invoke_preview("edit".into());
            } else {
                w.invoke_save();
            }
            // Invalid draft or an unavailable service. Keep the editor open.
            if w.get_dialog() == 11 && !w.get_busy() {
                app.pending_sidebar.take();
            }
        });
        let app = self.clone();
        w.on_open_entry(move |i| {
            let Some(w) = app.ui.upgrade() else {
                return;
            };
            if w.get_busy() || !matches!(w.get_dialog(), 0 | 11) {
                return;
            }
            if i < 0 || !w.get_tasks() {
                w.invoke_frost();
            }
            let mut c = app.calendar.borrow_mut();
            if w.get_dialog() == 11 && w.get_draft() != c.draft() {
                w.set_error("请先保存更改，或关闭详情放弃更改。".into());
                return;
            }
            if i >= c.items.len() as i32 {
                return;
            }
            c.editing = usize::try_from(i).ok();
            w.set_error("".into());
            w.set_editing(c.editing.is_some());
            let index = c.cloud_index(i as usize);
            let remote = index.is_some();
            // A remote mutation may replace both the target list and the row
            // index. Keep new drafts local and remote details read-only throughout.
            let local_only = w.get_signing_in() || w.get_writing();
            w.set_local_only(local_only);
            use sync::EntryAccess;
            let access = index.map(|(kind, n)| {
                if local_only {
                    EntryAccess::ReadOnly("正在登录或写入，请完成后重新打开。")
                } else {
                    app.session.borrow().entry_access(kind, n)
                }
            });
            w.set_mutable_entry(matches!(
                access,
                Some(EntryAccess::Writable | EntryAccess::ExistingOnly)
            ));
            w.set_existing_only(matches!(access, Some(EntryAccess::ExistingOnly)));
            w.set_urgent_state(c.items.get(i as usize).map_or(0, |r| i32::from(r.urgent)));
            w.set_entry_note(match access {
                Some(EntryAccess::ExistingOnly) => {
                    "手动排序清单仅可修改已有提醒，新增和删除请用 Apple 设备。".into()
                }
                Some(EntryAccess::ReadOnly(reason)) => format!("只读 · {reason}").into(),
                _ => "".into(),
            });
            let mut d = c.draft();
            let cloud = !local_only && i < 0 && (c.filter == 4 || c.filter == 5);
            if cloud {
                d.reminder = c.filter == 5;
                let Some(target) = app.session.borrow().destination(d.reminder as usize, &c) else {
                    let message = if d.reminder
                        && c.sources[1]
                            .iter()
                            .any(|s| s.id == c.source_id && s.existing_only().is_some())
                    {
                        "此清单使用手动排序，仅可修改已有提醒。请在其他清单中新建。"
                    } else {
                        "当前来源只读或未连接，请选择可写的日历或清单。"
                    };
                    w.set_error(message.into());
                    return;
                };
                d.list = target;
            }
            w.set_repeating(remote && d.frequency != 0);
            w.set_cloud_form(cloud || remote);
            w.set_draft(d);
            w.set_active_row(i);
            w.set_dialog(if c.tasks && i >= 0 {
                11
            } else if remote {
                6
            } else {
                1
            });
        });
        let app = self.clone();
        w.on_toggle(move |i| {
            let Some(w) = app.ui.upgrade() else {
                return;
            };
            if w.get_dialog() != 0 {
                return;
            }
            let item = app.calendar.borrow().items.get(i as usize).cloned();
            if let Some(row) = item.as_ref().filter(|r| r.reminder && r.id == 0) {
                w.invoke_open_entry(i);
                if w.get_mutable_entry() && !w.get_repeating() {
                    w.set_dialog(7);
                    w.invoke_preview(if row.done { "reopen" } else { "complete" }.into());
                }
                return;
            }
            if let Some(mut item) = item.filter(|i| i.reminder && i.id > 0) {
                item.done = !item.done;
                app.local(&w, Action::Save(item));
            }
        });
        self.bind_cloud(w);
        let app = self.clone();
        w.on_prompt(move |id, message, sms| {
            if let Some(w) = app.ui.upgrade()
                && app.generation.get() as i32 == id
                && w.get_signing_in()
            {
                w.set_delivery(message);
                w.set_can_sms(sms);
                w.set_challenge_ready(true);
                w.set_cloud_note("等待双重认证".into());
            }
        });
        let app = self.clone();
        w.on_request_sms(move || {
            if let Some(w) = app.ui.upgrade()
                && w.get_dialog() == 4
                && !w.get_busy()
                && w.get_can_sms()
                && let Some(tx) = app.challenge.borrow().as_ref()
                && tx.try_send(cloud::Answer::Sms).is_ok()
            {
                w.set_error("".into());
                w.set_can_sms(false);
                w.set_challenge_ready(false);
                w.set_cloud_note("请求短信中…".into());
                w.set_dialog(0);
            }
        });
        let app = self.clone();
        w.on_verify(move |code| {
            let Some(w) = app.ui.upgrade() else {
                return;
            };
            if w.get_dialog() != 4 || w.get_busy() {
                return;
            }
            if code.len() != 6 || !code.bytes().all(|b| b.is_ascii_digit()) {
                w.set_error("请输入六位数字。".into());
                return;
            }
            if let Some(tx) = app.challenge.take() {
                w.set_error("".into());
                w.set_challenge_ready(false);
                w.set_cloud_note("登录验证中…".into());
                w.set_dialog(0);
                let _ = tx.try_send(cloud::Answer::Code(code.to_string()));
            }
        });
    }

    fn update(&self, f: impl FnOnce(&mut Calendar, &Orchard)) {
        let Some(w) = self.ui.upgrade() else {
            return;
        };
        if w.get_dialog() != 0 || w.get_busy() {
            return;
        }
        let mut c = self.calendar.borrow_mut();
        f(&mut c, &w);
        c.render(&w);
    }
}

#[cfg(test)]
mod ui_tests;

fn start(w: &Orchard, runtime: &Handle) -> Rc<Controller> {
    let app = Rc::new(Controller {
        ui: w.as_weak(),
        runtime: runtime.clone(),
        calendar: RefCell::new(Calendar::new()),
        generation: Flag::new(0),
        challenge: RefCell::default(),
        pipes: Default::default(),
        process: RefCell::default(),
        session: RefCell::default(),
        startup: Flag::new(true),
        background: sync::Background::default(),
        plan: RefCell::default(),
        pending_sidebar: RefCell::default(),
        planner: Default::default(),
    });
    frost::bind(w, runtime);
    app.bind(w);
    app.bind_planner(w);
    app.start_refresh_loop();
    app.session.borrow().render(w);
    app.calendar.borrow().render(w);
    app.local(w, Action::Load);
    app
}

#[cfg(windows)]
fn round_window(w: &Orchard) {
    use raw_window_handle::{HasWindowHandle, RawWindowHandle};
    use windows_sys::Win32::Graphics::Dwm::{
        DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND, DwmSetWindowAttribute,
    };
    let native = w.window().window_handle();
    let Ok(handle) = native.window_handle() else {
        return;
    };
    let RawWindowHandle::Win32(win) = handle.as_raw() else {
        return;
    };
    let preference = DWMWCP_ROUND;
    // SAFETY: Slint lends the HWND on its UI thread for this synchronous call.
    // DWM reads exactly a DWM_WINDOW_CORNER_PREFERENCE. Older systems ignore
    // this optional attribute and retain the regular rectangular window.
    unsafe {
        DwmSetWindowAttribute(
            win.hwnd.get() as *mut _,
            DWMWA_WINDOW_CORNER_PREFERENCE as u32,
            std::ptr::from_ref(&preference).cast(),
            std::mem::size_of_val(&preference) as u32,
        );
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?;
    let w = Orchard::new()?;
    let app = start(&w, runtime.handle());
    #[cfg(windows)]
    {
        // The winit backend creates the native window when the event loop starts.
        let weak = w.as_weak();
        slint::Timer::single_shot(std::time::Duration::from_millis(50), move || {
            if let Some(w) = weak.upgrade() {
                round_window(&w);
            }
        });
    }
    w.run()?;
    if let Some(task) = app.process.take() {
        task.abort();
    }
    Ok(())
}
