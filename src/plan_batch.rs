//! A confirmation covers only the exact checked drafts and their stable destinations.
//! Reuse the single-write pipelines, with at most one outstanding mutation.
use super::{Choice, Controller, Orchard, Planner, message, proposal, schedule};
use crate::{Draft, cloud, sync};
use orchard::local::{Action, Item};
use std::{collections::VecDeque, rc::Rc};

enum Write {
    Local(Item),
    Remote(bool, cloud::Change),
}

#[derive(Default)]
pub(super) struct Queue {
    pending: VecDeque<(usize, String)>,
    active: bool,
    unknown: bool,
    current: Option<usize>,
    report: Vec<String>,
    total: usize,
    succeeded: usize,
}

impl Planner {
    pub(crate) fn running(&self) -> bool {
        self.batch.borrow().active
    }
}

fn overlaps(a: &Draft, b: &Draft) -> bool {
    if a.date.is_empty() || a.date != b.date {
        return false;
    }
    if a.reminder && a.start.is_empty() || b.reminder && b.start.is_empty() {
        return false;
    }
    if a.reminder && b.reminder {
        return a.start == b.start;
    }
    let contains =
        |d: &Draft, t: &str| d.start.is_empty() || d.start.as_str() <= t && t < d.finish.as_str();
    if a.reminder {
        contains(b, &a.start)
    } else if b.reminder {
        contains(a, &b.start)
    } else {
        a.start.is_empty() || b.start.is_empty() || a.start < b.finish && b.start < a.finish
    }
}

impl Controller {
    pub(super) fn update_choice(&self, w: &Orchard) -> Result<(), String> {
        let i = self.planner.selected.get().ok_or("请重新选择建议。")?;
        let draft = w.get_draft();
        let cal = self.calendar.borrow();
        proposal::review(&draft, &cal)?;
        let source = if w.get_cloud_form() {
            let session = self.session.borrow();
            session.prepare_proposal(&cal, draft.clone())?;
            Some(
                session
                    .proposal_source(draft.reminder as usize, &cal, draft.list)
                    .ok_or("请重新核对目标清单权限。")?,
            )
        } else {
            cal.item(draft.clone())
                .ok_or("无效本机清单或重复设置。")?
                .check()
                .map_err(|e| e.to_string())?;
            None
        };
        drop(cal);
        self.planner.choices.borrow_mut()[i] = Choice {
            draft,
            source,
            fallback: false,
            checked: true,
            outcome: None,
            blocked: false,
        };
        self.cancel_planner(w);
        self.show_suggestions(w);
        message(w, "已更新并勾选建议，尚未写入。", false);
        Ok(())
    }

    fn prepare_choice(&self, choice: &Choice) -> Result<(Write, String), String> {
        let (d, remote, where_to) = self.destination_for(choice);
        if choice.blocked || !choice.checked {
            return Err("选择已变更。".into());
        }
        if choice.source.is_some() && !remote {
            return Err("原来源不可写，请先刷新或修改保存位置。".into());
        }
        let cal = self.calendar.borrow();
        proposal::review(&d, &cal)?;
        let kind = if d.reminder { "提醒事项" } else { "日程" };
        let duplicate = cal.items.iter().any(|row| {
            if row.reminder != d.reminder
                || row.title != d.title.trim()
                || row.date != d.date.as_str()
                || row.time != d.start.as_str()
            {
                return false;
            }
            match &choice.source {
                Some(id) => {
                    row.id <= 0
                        && row.source_index > 0
                        && cal.sources[d.reminder as usize]
                            .get(row.source_index as usize - 1)
                            .is_some_and(|s| s.id == *id)
                }
                None => row.id > 0 && row.list == crate::calendar::LISTS[d.list as usize],
            }
        });
        if duplicate {
            return Err("目标中已存在同标题、同时间的记录，请核对。".into());
        }
        if remote {
            let (change, text) = self.session.borrow().prepare_proposal(&cal, d)?;
            Ok((
                Write::Remote(choice.draft.reminder, change),
                format!("iCloud · {kind} · {text}"),
            ))
        } else {
            let item = cal
                .item(d.clone())
                .ok_or("无法保存到本机，请检查分类或重复设置。")?;
            item.check().map_err(|e| e.to_string())?;
            let priority = if d.reminder {
                format!(
                    " · 优先级 {} · {}",
                    crate::calendar::priority_label(d.priority),
                    if d.done { "已完成" } else { "未完成" }
                )
            } else {
                String::new()
            };
            let text = format!(
                "{where_to} · {kind}{priority}\n{}\n{} \n{}",
                item.title,
                schedule(&d),
                item.notes
            );
            Ok((Write::Local(item), text))
        }
    }

    pub(super) fn preview_batch(&self, w: &Orchard) {
        let choices = self.planner.choices.borrow();
        let mut queue = Queue::default();
        let mut parts = Vec::new();
        for (i, c) in choices
            .iter()
            .enumerate()
            .filter(|(_, c)| c.checked && !c.blocked)
        {
            let d = &c.draft;
            let (_, text) = match self.prepare_choice(c) {
                Ok(v) => v,
                Err(e) => {
                    message(w, &format!("第 {} 条 · {e}", i + 1), true);
                    return;
                }
            };
            let mut review =
                proposal::review(d, &self.calendar.borrow()).unwrap_or_else(String::from);
            for (j, b) in choices.iter().enumerate() {
                if i == j || !b.checked || b.blocked {
                    continue;
                }
                let t = &b.draft;
                if c.source == b.source
                    && (c.source.is_some() || d.list == t.list)
                    && d.reminder == t.reminder
                    && d.date == t.date
                    && d.start == t.start
                    && d.title.trim() == t.title.trim()
                {
                    message(
                        w,
                        "已选建议中有重复的标题、时间与目标，请取消重复项。",
                        true,
                    );
                    return;
                }
                if overlaps(d, t) {
                    review.push_str(&format!(" · 与建议 {} 时间重叠", j + 1));
                }
            }
            parts.push(format!("建议 {}　{text}\n{review}", i + 1));
            queue.pending.push_back((i, text));
        }
        if parts.is_empty() {
            return;
        }
        queue.total = parts.len();
        self.planner.batch.replace(queue);
        w.set_preview_text(parts.join("\n\n──────────────\n\n").into());
        w.set_error("".into());
        w.set_dialog(15);
    }

    pub(super) fn start_batch(self: &Rc<Self>, w: &Orchard) {
        if self.planner.running()
            || w.get_syncing()
            || w.get_busy()
            || self.process.borrow().is_some()
        {
            return;
        }
        if self.planner.batch.borrow().pending.is_empty() {
            return;
        }
        self.planner.batch.borrow_mut().active = true;
        w.set_dialog(0);
        w.set_preview_text("".into());
        w.set_writing(true);
        w.set_syncing(true);
        self.next_step(w);
    }

    pub(crate) fn resume_batch(self: &Rc<Self>, w: &Orchard) {
        if self.planner.running()
            && self.planner.batch.borrow().current.is_none()
            && w.get_dialog() == 0
            && !w.get_busy()
        {
            self.next_step(w);
        }
    }

    fn next_step(self: &Rc<Self>, w: &Orchard) {
        // Preparing the next choice borrows the foreground editor's row and
        // source mappings. Let it finish first, then revalidate the approval.
        if (w.get_dialog() != 0 || w.get_busy()) && !self.planner.batch.borrow().pending.is_empty()
        {
            w.set_cloud_note("关闭面板后继续".into());
            return;
        }
        let next = self.planner.batch.borrow_mut().pending.pop_front();
        let Some((index, approved)) = next else {
            let queue = self.planner.batch.take();
            let summary = format!(
                "共 {} 条 · 成功 {} 条 · 其余 {} 条请核对",
                queue.total,
                queue.succeeded,
                queue.total - queue.succeeded
            );
            let failed = queue.total != queue.succeeded;
            w.set_syncing(false);
            w.set_writing(false);
            w.set_ai_report(format!("{summary}\n\n{}", queue.report.join("\n\n")).into());
            w.set_ai_return(16);
            if failed {
                let issue = if queue.unknown {
                    "结果未知"
                } else if queue.succeeded > 0 {
                    "部分失败"
                } else {
                    "写入失败"
                };
                w.set_cloud_note(issue.into());
                w.set_batch_notice(format!("{issue} · {summary}。请查看「规划结果」。").into());
            } else {
                w.set_cloud_note(format!("{} 条已回读核验", queue.total).into());
            }
            message(w, &summary, queue.succeeded != queue.total);
            self.show_suggestions(w);
            self.schedule_navigation();
            return;
        };
        self.planner.batch.borrow_mut().current = Some(index);
        let prepared = self.prepare_choice(&self.planner.choices.borrow()[index]);
        let write = match prepared {
            Ok((op, text)) if text == approved => op,
            Ok(_) => {
                self.finish_step(w, Err("目标或内容已变化，未写入，请重新预览。".into()));
                return;
            }
            Err(e) => {
                self.finish_step(w, Err(e));
                return;
            }
        };
        match write {
            Write::Local(item) => self.local(w, Action::CreateOnce(item)),
            Write::Remote(kind, change) => self.sync(w, sync::Job::Write(kind, Box::new(change))),
        }
        if !w.get_busy() && self.process.borrow().is_none() {
            self.finish_step(w, Err("写入未启动，请核对连接。".into()));
            return;
        }
        let queue = self.planner.batch.borrow();
        w.set_cloud_note(
            format!(
                "写入核验 {} / {}",
                queue.total - queue.pending.len(),
                queue.total
            )
            .into(),
        );
    }

    pub(crate) fn finish_step(self: &Rc<Self>, w: &Orchard, result: Result<(), String>) {
        let mut queue = self.planner.batch.borrow_mut();
        let Some(index) = queue.current.take() else {
            return;
        };
        {
            let mut choices = self.planner.choices.borrow_mut();
            let c = &mut choices[index];
            let note = match result {
                Ok(()) => {
                    queue.succeeded += 1;
                    c.blocked = true;
                    "成功 · 已回读核验".to_string()
                }
                Err(e) if e == cloud::UNKNOWN => {
                    queue.unknown = true;
                    c.blocked = true;
                    format!("结果未知 · {e}")
                }
                Err(e) => format!("未写入 · {e}"),
            };
            c.checked = !c.blocked;
            queue
                .report
                .push(format!("建议 {}　{}\n{}", index + 1, c.draft.title, note));
            c.outcome = Some(note);
        }
        drop(queue);
        self.next_step(w);
    }

    pub(crate) fn after_planner_refresh(&self, w: &Orchard, failed: bool) {
        self.show_suggestions(w);
        message(
            w,
            if failed {
                "刷新未完成，请核对账户状态。"
            } else {
                "已刷新，重新预览后仅写入勾选的未完成项。"
            },
            failed,
        );
    }
}
