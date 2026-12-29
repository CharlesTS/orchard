//! Model output is an untrusted suggestion, never a source ID or a write command.
use crate::{
    Draft,
    calendar::{Calendar, LISTS},
};
use chrono::{Local, LocalResult, NaiveDate, NaiveTime, TimeZone};
use serde::Deserialize;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Proposal {
    pub title: String,
    pub reminder: bool,
    pub date: String,
    pub time: String,
    pub end: String,
    pub notes: String,
    pub priority: i32,
    pub category: String,
}

pub fn zone() -> String {
    #[cfg(windows)]
    if let Ok(name) = iana_time_zone::get_timezone() {
        return name;
    }
    format!("UTC{}", Local::now().offset())
}

fn check(d: &Draft) -> Result<Option<NaiveDate>, &'static str> {
    if d.title.trim().is_empty()
        || d.title.chars().count() > 200
        || d.title.chars().any(char::is_control)
    {
        return Err("请填写 1 至 200 字的单行标题。");
    }
    if d.notes.chars().count() > 4000
        || d.notes
            .chars()
            .any(|c| c.is_control() && !matches!(c, '\n' | '\r' | '\t'))
    {
        return Err("备注限 4000 字，且不能含控制字符。");
    }
    if !matches!(d.priority, 0 | 1 | 5 | 9) || (!d.reminder && d.priority != 0) {
        return Err("请检查提醒事项优先级。");
    }
    if d.reminder {
        if !d.finish.is_empty() {
            return Err("提醒事项没有结束时间。");
        }
        if d.date.is_empty() && d.start.is_empty() && d.frequency == 0 {
            return Ok(None);
        }
    } else if d.start.is_empty() != d.finish.is_empty()
        || (!d.start.is_empty() && d.start.as_str() >= d.finish.as_str())
    {
        return Err("请填写同日的起止时间，或留空表示全天。");
    }
    let day = d
        .date
        .parse::<NaiveDate>()
        .ok()
        .filter(|date| {
            d.date.len() == 10 && !d.date.starts_with("0000") && date.to_string() == d.date.as_str()
        })
        .ok_or("请填写有效日期，例如 2026-03-15。")?;
    for value in [&d.start, &d.finish].into_iter().filter(|v| !v.is_empty()) {
        let clock = NaiveTime::parse_from_str(value, "%H:%M")
            .ok()
            .filter(|t| t.format("%H:%M").to_string() == value.as_str())
            .ok_or("请使用 24 小时制，例如 09:30。")?;
        match Local.from_local_datetime(&day.and_time(clock)) {
            LocalResult::Single(_) => (),
            LocalResult::None => return Err("本机时区不存在该时间，请检查夏令时并修改。"),
            LocalResult::Ambiguous(_, _) => {
                return Err("夏令时切换使该时间有两种解释，请换一个时间。");
            }
        }
    }
    Ok(Some(day))
}

pub fn draft(item: Proposal) -> Result<Draft, &'static str> {
    let d = Draft {
        title: item.title.trim().into(),
        reminder: item.reminder,
        date: item.date.into(),
        start: item.time.into(),
        finish: item.end.into(),
        priority: item.priority,
        notes: item.notes.into(),
        every: "1".into(),
        ..Default::default()
    };
    check(&d)?;
    Ok(d)
}

/// Return a catalog index, never a write capability. An explicit filter takes
/// precedence over model text. Only unambiguous names can suggest a destination.
pub fn suggest(keyword: &str, reminder: bool, cal: &Calendar) -> Option<(bool, usize)> {
    if (1..=LISTS.len()).contains(&cal.filter) {
        return Some((false, cal.filter - 1));
    }
    let kind = reminder as usize;
    let sources = &cal.sources[kind];
    let writable = |index: usize| sources[index].capability().is_some_and(|id| !id.is_empty());
    if cal.filter == 4 + kind && !cal.source_id.is_empty() {
        let index = sources.iter().position(|s| s.id == cal.source_id)?;
        return writable(index).then_some((true, index));
    }
    let keyword = keyword.trim();
    if keyword.is_empty() {
        return None;
    }
    let local = LISTS
        .iter()
        .position(|name| name.eq_ignore_ascii_case(keyword));
    let mut hits = sources
        .iter()
        .enumerate()
        .filter(|(_, s)| s.name.eq_ignore_ascii_case(keyword));
    match (local, hits.next(), hits.next()) {
        (Some(i), None, None) => Some((false, i)),
        (None, Some((i, _)), None) if writable(i) => Some((true, i)),
        _ => None,
    }
}

// The provider projects multi-day events into daily segments. A missing
// segment end is treated conservatively as midnight. DTEND is exclusive.
fn contains(start: &str, end: &str, at: &str) -> bool {
    start <= at && (end.is_empty() || at < end)
}

pub fn review(d: &Draft, cal: &Calendar) -> Result<String, &'static str> {
    let Some(day) = check(d)? else {
        return Ok(format!("{} · 无日期提醒，未检查时间冲突", zone()));
    };
    let (start, end) = (d.start.as_str(), d.finish.as_str());
    let mut events = 0;
    let mut reminders = 0;
    for row in &cal.items {
        if row.done || row.date != d.date.as_str() {
            continue;
        }
        if row.reminder {
            if !row.time.is_empty()
                && (if d.reminder {
                    row.time == start
                } else {
                    contains(start, end, &row.time)
                })
            {
                reminders += 1;
            }
        } else if d.reminder {
            if !start.is_empty() && contains(&row.time, &row.end, start) {
                events += 1;
            }
        } else if (end.is_empty() || row.time.as_str() < end)
            && (row.end.is_empty() || start < row.end.as_str())
        {
            events += 1;
        }
    }
    let span = cal.visible();
    let mut text = zone();
    if events > 0 {
        text.push_str(&format!(" · 与 {events} 个日程冲突"));
    }
    if reminders > 0 {
        text.push_str(&format!(" · 同时段有 {reminders} 个提醒"));
    }
    if day < span.first || day >= span.end {
        text.push_str(" · 超出当前月历，云端冲突检查可能不完整");
    } else if d.reminder && start.is_empty() {
        text.push_str(" · 未指定时间，未检查时间冲突");
    } else if events + reminders == 0 {
        text.push_str(" · 已加载记录中未发现冲突");
    }
    if d.frequency > 0 {
        text.push_str(" · 仅检查首次");
    }
    Ok(text)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cloud::Source;
    use orchard::local::Item;

    fn sample() -> Proposal {
        Proposal {
            title: "整理资料".into(),
            reminder: false,
            date: "2026-12-27".into(),
            time: "10:00".into(),
            end: "11:00".into(),
            notes: String::new(),
            priority: 0,
            category: "工作".into(),
        }
    }

    #[test]
    fn model_times_titles_and_types_are_validated() {
        for bad in [
            Proposal {
                title: " ".into(),
                ..sample()
            },
            Proposal {
                date: "2026-02-29".into(),
                ..sample()
            },
            Proposal {
                time: "9:15".into(),
                ..sample()
            },
            Proposal {
                end: "09:00".into(),
                ..sample()
            },
            Proposal {
                priority: 1,
                ..sample()
            },
            Proposal {
                reminder: true,
                ..sample()
            },
            Proposal {
                notes: "x".repeat(4001),
                ..sample()
            },
        ] {
            assert!(draft(bad).is_err());
        }
        let mut p = sample();
        p.time.clear();
        p.end.clear();
        assert!(draft(p).is_ok());
        let mut r = sample();
        r.reminder = true;
        r.time.clear();
        r.end.clear();
        r.date.clear();
        assert!(draft(r).is_ok());
    }

    #[test]
    fn conflict_check_uses_all_sources_and_excludes_adjacent_events() {
        let mut cal = Calendar::new();
        let mut d = draft(sample()).unwrap();
        cal.anchor = d.date.parse().unwrap();
        cal.filter = 2;
        let row = Item {
            title: "private".into(),
            date: d.date.to_string(),
            time: "11:00".into(),
            end: "12:00".into(),
            ..Default::default()
        };
        cal.items.push(row.clone());
        assert!(review(&d, &cal).unwrap().contains("未发现冲突"));
        cal.items.push(Item {
            id: 1,
            time: "10:30".into(),
            reminder: true,
            end: String::new(),
            ..row.clone()
        });
        cal.items.push(Item {
            time: "10:30".into(),
            ..row
        });
        let report = review(&d, &cal).unwrap();
        assert!(report.contains("1 个日程冲突") && report.contains("1 个提醒"));
        assert!(!report.contains("private"));
        d.date = "2028-04-02".into();
        assert!(review(&d, &cal).unwrap().contains("不完整"));
        d.finish = "10:00".into();
        assert!(review(&d, &cal).is_err());
    }

    #[test]
    fn source_match_respects_permissions_ambiguity_and_selected_filter() {
        let mut cal = Calendar::new();
        assert_eq!(suggest("工作", false, &cal), Some((false, 1)));
        cal.sources[0].push(Source {
            name: "工作".into(),
            id: "first".into(),
            writable: true,
            ..Default::default()
        });
        assert_eq!(suggest("工作", false, &cal), None);
        cal.filter = 4;
        cal.source_id = "first".into();
        assert_eq!(suggest("生活", false, &cal), Some((true, 0)));
        cal.sources[0][0].writable = false;
        assert_eq!(suggest("工作", false, &cal), None);
    }
}
