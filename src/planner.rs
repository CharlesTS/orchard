#[path = "plan_batch.rs"]
mod batch;
use crate::{Controller, Draft, Orchard, Suggestion, calendar, cloud, proposal};
use serde::Deserialize;
use serde_json::json;
use std::{
    cell::{Cell, RefCell},
    rc::Rc,
};
use tokio::task::AbortHandle;

#[derive(Default)]
pub struct Planner {
    task: RefCell<Option<AbortHandle>>,
    generation: Cell<u64>,
    from_about: Cell<bool>,
    // Separate the provider shown on the planner from unsaved form edits.
    service: RefCell<(String, String)>,
    choices: RefCell<Vec<Choice>>,
    selected: Cell<Option<usize>>,
    batch: RefCell<batch::Queue>,
    clear_armed: Cell<bool>,
}

struct Choice {
    draft: Draft,
    source: Option<String>,
    fallback: bool,
    checked: bool,
    outcome: Option<String>,
    blocked: bool,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct Reply {
    status: String,
    error: String,
    configured: bool,
    endpoint: String,
    model: String,
    items: Vec<proposal::Proposal>,
    question: String,
}

fn message(w: &Orchard, text: &str, failed: bool) {
    w.set_ai_message(text.into());
    w.set_ai_failed(failed);
}

fn failure(w: &Orchard, op: &str, code: &str) {
    let reason = match code {
        "timeout" => {
            if op == "test" {
                "连接超时，请检查服务地址或稍后重试。"
            } else {
                "请求超时，请稍后重试。"
            }
        }
        "auth" => "鉴权失败，请核对密钥和模型权限。",
        "endpoint" => "请填写可信的 HTTPS 接口地址。",
        "key" => "请填写有效密钥，更换地址时需重新输入。",
        "changed" => "服务配置已在其他窗口更改，请重新打开 AI API 设置核对。",
        "config" => "请先核对接口地址、模型和密钥并保存。",
        "limit" => "服务限流或额度不足，请稍后重试。",
        "network" => "无法连接服务，请检查网络及证书。",
        "response" => "服务返回的数据不符合要求，请检查模型或调整需求。",
        "storage" => "无法读取或保存 Windows 加密配置。",
        _ => "请求失败，请检查服务地址、模型及服务状态。",
    };
    if op == "test" && code != "timeout" {
        message(w, &format!("连接失败 · {reason}"), true);
    } else {
        message(w, reason, true);
    }
}

impl Planner {
    fn stop(&self, w: &Orchard) {
        self.generation.set(self.generation.get() + 1);
        if let Some(job) = self.task.take() {
            job.abort();
        }
        w.set_ai_waiting(false);
        w.set_ai_key("".into());
        self.clear_armed.set(false);
    }
    pub(super) fn reset(&self, w: &Orchard) {
        self.stop(w);
        w.set_ai_editing(false);
        w.set_ai_review("".into());
        w.set_ai_prompt("".into());
        w.set_suggestions(Default::default());
        self.choices.borrow_mut().clear();
        self.batch.take();
        w.set_ai_count(0);
        self.selected.set(None);
        message(w, "", false);
    }
}

impl Controller {
    pub(super) fn bind_planner(self: &Rc<Self>, w: &Orchard) {
        let app = self.clone();
        w.on_ai_action(move |op| {
            if let Some(w) = app.ui.upgrade() {
                app.ai_action(&w, op.as_str());
            }
        });
        let app = self.clone();
        w.on_ai_toggle(move |index| {
            let Some(w) = app.ui.upgrade() else { return };
            if w.get_dialog() != 13 || w.get_ai_waiting() || w.get_busy() || w.get_syncing() {
                return;
            }
            if let Some(c) = app.planner.choices.borrow_mut().get_mut(index as usize)
                && !c.blocked
            {
                c.checked = !c.checked;
            }
            app.show_suggestions(&w);
        });
        let app = self.clone();
        w.on_ai_pick(move |index| {
            let Some(w) = app.ui.upgrade() else { return };
            if w.get_dialog() != 13 || w.get_ai_waiting() || w.get_busy() || w.get_syncing() {
                return;
            }
            let choices = app.planner.choices.borrow();
            let Some(choice) = choices.get(index as usize) else {
                return;
            };
            if choice.blocked {
                return;
            }
            let (d, remote, _) = app.destination_for(choice);
            let lost = choice.source.is_some() && !remote;
            app.planner.selected.set(Some(index as usize));
            app.calendar.borrow_mut().editing = None;
            w.set_active_row(-1);
            w.set_editing(false);
            w.set_repeating(false);
            w.set_mutable_entry(false);
            w.set_local_only(false);
            w.set_cloud_form(remote);
            w.set_draft(d);
            w.set_ai_editing(true);
            w.set_error(
                if lost {
                    "原来源不可写，请重新选择保存位置。"
                } else {
                    ""
                }
                .into(),
            );
            w.set_dialog(1);
        });
    }

    fn ai_action(self: &Rc<Self>, w: &Orchard, op: &str) {
        if w.get_syncing() && w.get_dialog() == 13 && op == "back" {
            self.cancel_planner(w);
            return;
        }
        if self.planner.running() || (w.get_syncing() && w.get_dialog() == 13) {
            return;
        }
        if op == "back" {
            self.cancel_planner(w);
            return;
        }
        if w.get_ai_waiting() || w.get_busy() {
            return;
        }
        if op != "clear" {
            self.planner.clear_armed.set(false);
        }
        let (kind, request, seconds, status) = match (w.get_dialog(), op) {
            (0, "open") if !w.get_syncing() && w.get_ai_return() != 0 => {
                let result = w.get_ai_return();
                w.set_ai_return(0);
                if result == 16 {
                    w.set_batch_notice("".into());
                    w.set_preview_text(w.get_ai_report());
                    w.set_ai_report("".into());
                }
                self.show_suggestions(w);
                w.set_error("".into());
                w.set_dialog(result);
                return;
            }
            (0, "open") if !w.get_syncing() => {
                self.planner.reset(w);
                w.set_ai_configured(false);
                w.set_ai_service("".into());
                w.set_error("".into());
                w.set_dialog(13);
                ("load", json!({"ai":"load"}), 15, "正在读取本机配置…")
            }
            (5 | 13, "settings") => {
                self.planner.from_about.set(w.get_dialog() == 5);
                w.set_ai_key("".into());
                w.set_dialog(12);
                ("load", json!({"ai":"load"}), 15, "正在读取本机配置…")
            }
            (12, "changed") => {
                message(w, "更改尚未保存。", false);
                return;
            }
            (12, "clear") => {
                if !self.planner.clear_armed.replace(true) {
                    message(
                        w,
                        "再次点击「清除配置」将删除本机保存的 AI 密钥和设置。",
                        true,
                    );
                    return;
                }
                ("clear", json!({"ai":"clear"}), 15, "正在清除配置…")
            }
            (12, "test" | "save") => {
                let request = json!({"ai":op,"model":w.get_ai_model().trim(),"endpoint":w.get_ai_endpoint().trim(),"key":w.get_ai_key().trim()});
                if op == "test" {
                    ("test", request, 20, "正在测试连接…")
                } else {
                    ("save", request, 15, "正在保存配置…")
                }
            }
            (13, "plan") if w.get_ai_configured() => {
                let input = w.get_ai_prompt();
                let prompt = input.trim();
                if prompt.is_empty() || prompt.chars().count() > 3000 {
                    message(w, "请输入 1 至 3000 个字符的规划需求。", true);
                    return;
                }
                let (endpoint, model) = self.planner.service.borrow().clone();
                self.planner.choices.borrow_mut().clear();
                w.set_suggestions(Default::default());
                (
                    "plan",
                    json!({"ai":"plan","prompt":prompt,"zone":proposal::zone(),"now":chrono::Local::now().to_rfc3339(),"endpoint":endpoint,"model":model}),
                    70,
                    "正在生成建议…",
                )
            }
            (16, "finish") => {
                self.planner.reset(w);
                w.set_preview_text("".into());
                w.set_dialog(0);
                return;
            }
            (13, "review") => {
                self.preview_batch(w);
                return;
            }
            (15, "confirm") => {
                self.start_batch(w);
                return;
            }
            (13, "refresh") => {
                self.refresh(w, crate::sync::Trigger::Manual);
                return;
            }
            (1, "apply") if w.get_ai_editing() => {
                if let Err(err) = self.update_choice(w) {
                    w.set_error(err.into());
                }
                return;
            }
            (1, "preview") if w.get_ai_editing() => {
                if let Err(msg) = self.preview_proposal(w) {
                    w.set_error(msg.into());
                }
                return;
            }
            _ => return,
        };
        w.set_ai_waiting(true);
        message(w, status, false);
        let job = self
            .runtime
            .spawn(cloud::ai_request::<Reply>(request, seconds));
        self.planner.task.replace(Some(job.abort_handle()));
        let generation = self.planner.generation.get();
        let app = self.clone();
        let dialog = w.get_dialog();
        if slint::spawn_local(async move {
            let reply = job.await;
            let Some(w) = app.ui.upgrade() else { return };
            if app.planner.generation.get() != generation || dialog != w.get_dialog() {
                return;
            }
            app.planner.task.take();
            w.set_ai_waiting(false);
            match reply {
                Ok(Ok(r)) if r.status == "ok" => app.ai_result(&w, kind, r),
                Ok(Ok(r)) => failure(&w, kind, &r.error),
                Ok(Err("timeout")) => failure(&w, kind, "timeout"),
                _ => failure(&w, kind, "failed"),
            }
        })
        .is_err()
        {
            self.planner.stop(w);
            failure(w, kind, "failed");
        }
    }
    fn ai_result(&self, w: &Orchard, op: &str, r: Reply) {
        match op {
            "test" => message(w, "连接成功 · 当前模型已响应。测试不会保存配置。", false),
            "plan" => {
                if !r.question.is_empty() {
                    message(w, &format!("请补充需求 · {}", r.question), false);
                    return;
                }
                if !(1..=6).contains(&r.items.len()) {
                    failure(w, op, "response");
                    return;
                }
                let mut choices = Vec::new();
                for mut item in r.items {
                    let keyword = std::mem::take(&mut item.category);
                    let draft = match proposal::draft(item) {
                        Ok(d) => d,
                        Err(e) => {
                            message(w, e, true);
                            return;
                        }
                    };
                    choices.push(self.suggest_choice(draft, &keyword));
                }
                self.planner.choices.replace(choices);
                self.show_suggestions(w);
                message(
                    w,
                    "勾选要写入的建议。点标题可编辑，未匹配的分类请先核对。",
                    false,
                );
            }
            _ => {
                self.planner.clear_armed.set(false);
                w.set_ai_key("".into());
                w.set_ai_configured(r.configured);
                let service = if r.configured {
                    format!("{} · {} · {}", r.endpoint, r.model, proposal::zone())
                } else {
                    "未配置 · 请先打开 AI API 设置".to_owned()
                };
                self.planner
                    .service
                    .replace((r.endpoint.clone(), r.model.clone()));
                w.set_ai_service(service.into());
                w.set_ai_endpoint(if r.configured {
                    r.endpoint.into()
                } else {
                    "https://api.deepseek.com".into()
                });
                w.set_ai_model(r.model.into());
                message(
                    w,
                    match op {
                        "save" => "已加密保存，仅当前 Windows 用户可用。",
                        "clear" => "已清除本机 AI 配置。",
                        _ => "",
                    },
                    false,
                );
            }
        }
    }

    fn suggest_choice(&self, mut draft: Draft, keyword: &str) -> Choice {
        let cal = self.calendar.borrow();
        let mut source = None;
        let mut fallback = true;
        match proposal::suggest(keyword, draft.reminder, &cal) {
            Some((true, i)) => {
                let kind = draft.reminder as usize;
                let s = &cal.sources[kind][i];
                if let Some(target) = self.session.borrow().source_target(kind, s) {
                    draft.list = target;
                    source = Some(s.id.clone());
                    fallback = false;
                }
            }
            Some((false, i)) => {
                draft.list = i as i32;
                fallback = false;
            }
            None => {}
        }
        Choice {
            draft,
            source,
            fallback,
            checked: !fallback,
            blocked: false,
            outcome: None,
        }
    }

    fn destination_for(&self, choice: &Choice) -> (Draft, bool, String) {
        let mut d = choice.draft.clone();
        if let Some(id) = &choice.source {
            let cal = self.calendar.borrow();
            let kind = d.reminder as usize;
            if let Some(s) = cal.sources[kind].iter().find(|s| s.id == *id)
                && let Some(target) = self.session.borrow().source_target(kind, s)
            {
                d.list = target;
                return (d, true, format!("iCloud · {}", s.name));
            }
            d.list = 0;
            return (d, false, "原来源不可写 · 请刷新或重新选择".into());
        }
        let name = if choice.fallback {
            "待核对 · 默认本机个人".into()
        } else {
            format!("本机 · {}", calendar::LISTS[d.list as usize])
        };
        (d, false, name)
    }

    fn show_suggestions(&self, w: &Orchard) {
        w.set_ai_count(
            self.planner
                .choices
                .borrow()
                .iter()
                .filter(|c| c.checked && !c.blocked)
                .count() as i32,
        );
        let rows = self
            .planner
            .choices
            .borrow()
            .iter()
            .map(|choice| {
                let (d, _, name) = self.destination_for(choice);
                let review =
                    proposal::review(&d, &self.calendar.borrow()).unwrap_or_else(String::from);
                Suggestion {
                    title: d.title.clone(),
                    reminder: d.reminder,
                    checked: choice.checked,
                    blocked: choice.blocked,
                    review: choice.outcome.clone().unwrap_or(review).into(),
                    detail: format!(
                        "{} · {} · {name}",
                        if d.reminder { "提醒" } else { "日程" },
                        schedule(&d)
                    )
                    .into(),
                }
            })
            .collect::<Vec<_>>();
        w.set_suggestions(slint::ModelRc::new(slint::VecModel::from(rows)));
    }

    fn preview_proposal(&self, w: &Orchard) -> Result<(), String> {
        let d = w.get_draft();
        let cal = self.calendar.borrow();
        let review = proposal::review(&d, &cal)?;
        w.set_ai_review(review.into());
        if w.get_cloud_form() {
            drop(cal);
            w.invoke_preview("create".into());
        } else {
            let item = cal.item(d.clone()).ok_or("请核对本机分类与重复设置。")?;
            item.check().map_err(|e| e.to_string())?;
            let kind = if d.reminder {
                format!(
                    "提醒事项 · 优先级 {} · {}",
                    calendar::priority_label(d.priority),
                    if d.done { "已完成" } else { "未完成" }
                )
            } else {
                "日程".into()
            };
            w.set_preview_text(
                format!(
                    "本机 · {}\n{}\n{}\n{}\n\n{}",
                    item.list,
                    kind,
                    schedule(&d),
                    item.title,
                    item.notes
                )
                .into(),
            );
            w.set_error("".into());
            w.set_dialog(14);
        }
        Ok(())
    }

    pub(super) fn cancel_planner(&self, w: &Orchard) -> bool {
        let p = &self.planner;
        match w.get_dialog() {
            15 | 16 => {
                p.batch.take();
                w.set_preview_text("".into());
                w.set_dialog(13);
                self.show_suggestions(w);
            }
            12 | 13 if w.get_ai_waiting() => {
                p.stop(w);
                message(w, "已停止等待。已发出的请求仍可能计费。", false);
            }
            12 => {
                p.stop(w);
                message(w, "", false);
                w.set_dialog(if p.from_about.get() { 5 } else { 13 });
            }
            13 if w.get_syncing() => {
                w.set_ai_return(13);
                w.set_dialog(0);
            }
            13 => {
                p.reset(w);
                w.set_dialog(0);
            }
            8 | 14 if w.get_ai_editing() => {
                if !w.get_busy() {
                    self.plan.take();
                    w.set_preview_text("".into());
                    w.set_error("".into());
                    w.set_dialog(1);
                }
            }
            1 if w.get_ai_editing() => {
                w.set_draft(Default::default());
                w.set_error("".into());
                w.set_ai_editing(false);
                p.selected.set(None);
                w.set_dialog(13);
            }
            _ => return false,
        }
        true
    }

    pub(super) fn planner_failed_background(&self, w: &Orchard, error: &str) {
        if let Some(i) = self.planner.selected.take() {
            let mut choices = self.planner.choices.borrow_mut();
            let c = &mut choices[i];
            c.blocked = error == crate::cloud::UNKNOWN;
            c.checked = !c.blocked;
            c.outcome = Some(error.to_owned());
        }
        message(w, error, true);
        w.set_ai_return(13);
    }

    pub(super) fn planner_saved_background(&self, w: &Orchard) {
        if let Some(i) = self.planner.selected.take() {
            self.planner.choices.borrow_mut().remove(i);
        }
        if self.planner.choices.borrow().is_empty() {
            self.planner.reset(w);
        } else {
            message(w, "已保存一条，可勾选其他建议一起写入。", false);
            w.set_ai_return(13);
        }
    }

    pub(super) fn planner_saved(&self, w: &Orchard) {
        let p = &self.planner;
        if let Some(i) = p.selected.take() {
            p.choices.borrow_mut().remove(i);
        }
        w.set_preview_text("".into());
        w.set_ai_editing(false);
        if p.choices.borrow().is_empty() {
            p.reset(w);
            w.set_dialog(0);
        } else {
            self.show_suggestions(w);
            message(w, "已保存一条，可勾选其他建议一起写入。", false);
            w.set_dialog(13);
        }
    }
}

fn schedule(d: &Draft) -> String {
    if d.date.is_empty() {
        "无日期".into()
    } else if d.start.is_empty() {
        format!(
            "{} {}",
            d.date,
            if d.reminder {
                "未指定时间"
            } else {
                "全天"
            }
        )
    } else if d.reminder {
        format!("{} {}", d.date, d.start)
    } else {
        format!("{} {} – {}", d.date, d.start, d.finish)
    }
}
