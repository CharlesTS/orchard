use crate::{Cell, Chip, Draft, Orchard, Row, SourceRow, cloud::Source};
use chrono::{Datelike, Days, Local, Months, NaiveDate, TimeDelta};
use orchard::local::Item;
use slint::{Color, ModelRc, SharedString};

pub const LISTS: [&str; 3] = ["个人", "工作", "生活"];
const LOCAL_KEYS: [&str; 3] = ["personal", "work", "life"];
const DAYS: [&str; 7] = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];

pub fn today() -> NaiveDate {
    Local::now().date_naive()
}

fn first_week(date: NaiveDate) -> NaiveDate {
    let start = date - Days::new((date.day() - 1).into());
    start - Days::new(start.weekday().num_days_from_monday().into())
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct Span {
    pub first: NaiveDate,
    pub end: NaiveDate,
}

impl Span {
    pub fn covers(self, other: Self) -> bool {
        self.first <= other.first && self.end >= other.end
    }
    pub fn range(self) -> (String, String) {
        (self.first.to_string(), self.end.to_string())
    }
}

pub struct Calendar {
    pub items: Vec<Item>,
    pub selected: NaiveDate,
    pub tasks: bool,
    pub filter: usize,
    pub source_id: String,
    hidden: orchard::local::Visibility,
    pub sources: [Vec<Source>; 2],
    pub anchor: NaiveDate,
    top: Option<NaiveDate>,
    scroll_revision: i32,
    pub editing: Option<usize>,
}

pub fn priority_label(value: i32) -> &'static str {
    match value {
        0 => "无",
        1..=4 => "高",
        5 => "中",
        6..=9 => "低",
        _ => "未知",
    }
}
const GROUPS: [&str; 6] = ["逾期", "今天", "明天", "稍后", "无日期", "已完成"];
fn section(date: Option<NaiveDate>, done: bool, current: NaiveDate) -> usize {
    if done {
        return 5;
    }
    match date.map(|d| (d - current).num_days()) {
        Some(n) if n < 0 => 0,
        Some(0) => 1,
        Some(1) => 2,
        Some(_) => 3,
        None => 4,
    }
}

fn tint(index: usize) -> Color {
    match index {
        4 => Color::from_rgb_u8(20, 119, 196),
        5 => Color::from_rgb_u8(182, 57, 112),
        2 => Color::from_rgb_u8(131, 82, 174),
        3 => Color::from_rgb_u8(188, 91, 20),
        _ => Color::from_rgb_u8(8, 121, 93),
    }
}
fn source_color(source: &Source, group: usize) -> Color {
    source
        .color
        .strip_prefix('#')
        .filter(|s| s.len() == 6)
        .and_then(|s| u32::from_str_radix(s, 16).ok())
        .map_or_else(
            || tint(group),
            |rgb| Color::from_argb_encoded(0xff000000 | rgb),
        )
}

fn source_rows(
    sources: &[Source],
    group: usize,
    hidden: &std::collections::HashSet<String>,
) -> ModelRc<SourceRow> {
    ModelRc::new(slint::VecModel::from(
        sources
            .iter()
            .map(|s| SourceRow {
                id: s.id.as_str().into(),
                hidden: hidden.contains(&s.id),
                name: s.name.as_str().into(),
                tint: source_color(s, group),
                access: match (s.shared, s.writable, s.default) {
                    _ if s.existing_only().is_some() => "仅修改",
                    (true, false, _) => "共享只读",
                    (_, false, _) if s.restriction == "permissions" => "未核验",
                    (_, false, _) => "只读",
                    (true, true, _) => "共享",
                    (_, true, true) => "默认",
                    _ => "",
                }
                .into(),
            })
            .collect::<Vec<_>>(),
    ))
}

fn chip(entry: Option<&Row>) -> Chip {
    let Some(row) = entry else {
        return Chip::default();
    };
    Chip {
        label: row.title.clone(),
        reminder: row.reminder,
        done: row.done,
        tint: row.tint,
    }
}

// One extra row above and below the six-week viewport and its partial row.
fn grid(
    anchor: NaiveDate,
    selected: NaiveDate,
    current: NaiveDate,
    first: NaiveDate,
    days: &[Vec<Row>],
) -> ModelRc<Cell> {
    let cells = (0..days.len())
        .map(|i| {
            let d = first + Days::new(i as u64);
            let entries = &days[i];
            Cell {
                day: d.day().to_string().into(),
                boundary: if d.day() == 1 {
                    format!("{}月", d.month()).into()
                } else {
                    SharedString::default()
                },
                current: d.month() == anchor.month(),
                today: d == current,
                selected: d == selected,
                first: chip(entries.first()),
                second: chip(entries.get(1)),
                more: entries.len().saturating_sub(2) as i32,
            }
        })
        .collect::<Vec<_>>();
    ModelRc::new(slint::VecModel::from(cells))
}

impl Calendar {
    pub fn new() -> Self {
        Self {
            items: vec![],
            selected: today(),
            tasks: false,
            filter: 0,
            source_id: String::new(),
            hidden: Default::default(),
            sources: Default::default(),
            anchor: today(),
            top: None,
            scroll_revision: 0,
            editing: None,
        }
    }
    pub fn visible(&self) -> Span {
        let first = self.top.unwrap_or_else(|| first_week(self.anchor));
        Span {
            first,
            end: first + Days::new(if self.top.is_some() { 49 } else { 42 }),
        }
    }
    fn buffer(&self) -> Span {
        let first = self.visible().first - Days::new(7);
        Span {
            first,
            end: first + Days::new(63),
        }
    }
    pub fn date_at(&self, index: i32) -> Option<NaiveDate> {
        if !(0..63).contains(&index) {
            return None;
        }
        let d = self.buffer().first + Days::new(index as u64);
        (1..=9999).contains(&d.year()).then_some(d)
    }
    pub fn scroll(&mut self, weeks: i32) {
        let Some(top) = self
            .visible()
            .first
            .checked_add_signed(TimeDelta::weeks(i64::from(weeks.clamp(-20000, 20000))))
        else {
            return;
        };
        let center = top + Days::new(20);
        if !(1..=9999).contains(&center.year()) {
            return;
        }
        self.top = Some(top);
        self.anchor = center;
        if self.selected < top || self.selected >= top + Days::new(42) {
            self.selected = center;
        }
    }
    pub fn jump(&mut self, date: NaiveDate) {
        self.selected = date;
        self.anchor = date;
        self.top = None;
        self.scroll_revision = self.scroll_revision.wrapping_add(1);
    }
    pub fn window(&self) -> Span {
        let previous = first_week(self.anchor - Months::new(1));
        let next = first_week(self.anchor + Months::new(1));
        Span {
            first: previous,
            end: next + Days::new(42),
        }
    }
    pub fn navigate(&mut self, delta: i32) {
        let d = match delta {
            -1 => self.anchor - Months::new(1),
            1 => self.anchor + Months::new(1),
            _ => today(),
        };
        if (1..=9999).contains(&d.year()) {
            self.jump(d);
        }
    }
    // Local IDs are positive SQLite primary keys. Cloud items use zero.
    pub fn replace_local(&mut self, mut items: Vec<Item>) {
        items.extend(self.items.drain(..).filter(|i| i.id == 0));
        self.items = items;
    }

    pub fn has_source(&self, kind: usize, key: &str) -> bool {
        if kind == 2 {
            LOCAL_KEYS.contains(&key)
        } else {
            self.sources
                .get(kind)
                .is_some_and(|sources| sources.iter().any(|s| s.id == key))
        }
    }

    pub fn apply_visibility(&mut self, hidden: orchard::local::Visibility) {
        self.hidden = hidden;
        let filtered_out = match self.filter {
            1..=3 => self.hidden[2].contains(LOCAL_KEYS[self.filter - 1]),
            4..=5 => {
                !self.source_id.is_empty() && self.hidden[self.filter - 4].contains(&self.source_id)
            }
            _ => false,
        };
        if filtered_out {
            self.select_filter(0);
        }
    }

    // Presentation only. Keep the complete catalog, item indices and cloud
    // references available for refresh, conflict checks and creation.
    fn hidden_item(&self, item: &Item, group: usize) -> bool {
        match group {
            1..=3 => self.hidden[2].contains(LOCAL_KEYS[group - 1]),
            4..=5 => self
                .source_for(item)
                .is_some_and(|s| self.hidden[group - 4].contains(&s.id)),
            _ => false,
        }
    }

    pub fn select_filter(&mut self, group: usize) {
        self.filter = group;
        self.source_id.clear();
    }

    pub fn replace_catalog(&mut self, kind: usize, sources: Vec<Source>) {
        if self.filter == 4 + kind && !sources.iter().any(|s| s.id == self.source_id) {
            self.source_id.clear();
        }
        self.sources[kind] = sources;
    }

    fn source_for(&self, item: &Item) -> Option<&Source> {
        self.sources[item.reminder as usize].get(usize::from(item.source_index).checked_sub(1)?)
    }

    fn matches_source(&self, item: &Item) -> bool {
        self.source_id.is_empty()
            || self
                .source_for(item)
                .is_some_and(|s| s.id == self.source_id)
    }

    pub fn replace_cloud(&mut self, reminder: bool, items: Vec<Item>) {
        self.items.retain(|i| i.id > 0 || i.reminder != reminder);
        self.items.extend(items);
    }

    pub fn cloud_index(&self, i: usize) -> Option<(bool, usize)> {
        let item = self.items.get(i).filter(|i| i.id == 0)?;
        let n = self.items[..i]
            .iter()
            .filter(|r| r.id == 0 && r.reminder == item.reminder)
            .count();
        Some((item.reminder, n))
    }

    pub fn draft(&self) -> Draft {
        if let Some(item) = self.editing.and_then(|i| self.items.get(i)) {
            Draft {
                title: item.title.as_str().into(),
                date: item.date.as_str().into(),
                start: item.time.as_str().into(),
                finish: item.end.as_str().into(),
                notes: item.notes.as_str().into(),
                source: item.list.as_str().into(),
                priority: item.priority,
                frequency: item.frequency,
                every: item.every.max(1).to_string().into(),
                rule_summary: item.rule_summary.as_ref().into(),
                list: LISTS
                    .iter()
                    .position(|&n| n == item.list)
                    .unwrap_or_default() as i32,
                reminder: item.reminder,
                done: item.done,
            }
        } else {
            Draft {
                date: self.selected.to_string().into(),
                every: "1".into(),
                reminder: self.tasks,
                list: if self.filter <= 3 {
                    self.filter.saturating_sub(1) as i32
                } else {
                    0
                },
                ..Default::default()
            }
        }
    }
    pub fn item(&self, d: Draft) -> Option<Item> {
        if d.reminder && d.frequency != 0 {
            return None;
        }
        let original = match self.editing {
            Some(index) => self.items.get(index).filter(|i| i.id > 0)?.clone(),
            None => Item::default(),
        };
        Some(Item {
            title: d.title.trim().into(),
            date: d.date.trim().into(),
            time: d.start.trim().into(),
            end: if d.reminder {
                String::new()
            } else {
                d.finish.trim().into()
            },
            notes: d.notes.to_string(),
            priority: if d.reminder { d.priority } else { 0 },
            reminder: d.reminder,
            done: d.reminder && d.done,
            list: LISTS.get(d.list as usize)?.to_string(),
            ..original
        })
    }
    pub fn render(&self, w: &Orchard) {
        let visible = self.visible();
        w.set_scroll_revision(self.scroll_revision);
        let anchor = self.anchor;
        let current = today();
        let selected = self.selected;
        w.set_month(format!("{}年 {}月", anchor.year(), anchor.month()).into());
        w.set_day(format!("{}月{}日", selected.month(), selected.day()).into());
        w.set_weekday(DAYS[selected.weekday().num_days_from_monday() as usize].into());
        w.set_tasks(self.tasks);

        w.set_filter(self.filter as i32);
        w.set_source_id(self.source_id.as_str().into());
        w.set_calendars(source_rows(&self.sources[0], 4, &self.hidden[0]));
        w.set_reminder_lists(source_rows(&self.sources[1], 5, &self.hidden[1]));
        w.set_local_lists(ModelRc::new(slint::VecModel::from(
            LOCAL_KEYS
                .iter()
                .enumerate()
                .map(|(i, &key)| SourceRow {
                    id: key.into(),
                    name: LISTS[i].into(),
                    tint: tint(i + 1),
                    hidden: self.hidden[2].contains(key),
                    ..Default::default()
                })
                .collect::<Vec<_>>(),
        )));
        w.set_calendar_folded(self.hidden[0].contains(""));
        w.set_reminders_folded(self.hidden[1].contains(""));
        w.set_local_folded(self.hidden[2].contains(""));
        let query = w.get_query().trim().to_lowercase();
        let span = self.buffer();
        let mut days = vec![Vec::new(); (span.end - span.first).num_days() as usize];
        let mut rows = Vec::new();
        let mut pending = 0;
        let mut counts = [0; 6];
        let selected_string = selected.to_string();
        for (index, item) in self.items.iter().enumerate() {
            let group = if item.id == 0 {
                4 + item.reminder as usize
            } else {
                LISTS
                    .iter()
                    .position(|&s| item.list == s)
                    .map_or(0, |n| n + 1)
            };
            if self.hidden_item(item, group)
                || (self.filter != 0 && (group != self.filter || !self.matches_source(item)))
            {
                continue;
            }
            let date = item.date.parse::<NaiveDate>().ok();
            // Keep cloud counts and search results scoped to the visible weeks.
            let active = item.id > 0 || date.is_none_or(|d| d >= visible.first && d < visible.end);
            if active && item.reminder && !item.done {
                pending += 1;
            }
            if !query.is_empty()
                && !item.title.to_lowercase().contains(&query)
                && !item.notes.to_lowercase().contains(&query)
            {
                continue;
            }
            let slot = date
                .filter(|d| *d >= span.first && *d < span.end)
                .map(|d| (d - span.first).num_days() as usize);
            let bucket = section(date, item.done, current);
            let show = active
                && if self.tasks {
                    item.reminder
                        && match w.get_task_tab() {
                            1 => bucket == 1,
                            2 => bucket <= 3,
                            3 => item.done,
                            _ => !(item.done && w.get_hide_done()),
                        }
                } else {
                    item.date == selected_string || !query.is_empty()
                };
            if !show && slot.is_none() {
                continue;
            }
            let mut info = Vec::new();
            if item.done {
                info.push("已完成".into());
            }
            if item.priority > 0 {
                info.push(format!("{}优先级", priority_label(item.priority)));
            }
            if self.tasks || !query.is_empty() {
                info.push(if item.date.is_empty() {
                    "无日期".into()
                } else {
                    item.date.clone()
                });
            }
            if !item.time.is_empty() {
                info.push(if item.end.is_empty() {
                    item.time.clone()
                } else {
                    format!("{}–{}", item.time, item.end)
                });
            } else if !item.reminder {
                info.push("全天".into());
            }
            if item.id == 0 {
                info.push("iCloud".into());
            }
            info.push(item.list.clone());
            let row = Row {
                index: index as i32,
                cloud: item.id == 0,
                title: item.title.as_str().into(),
                reminder: item.reminder,
                done: item.done,
                tint: self
                    .source_for(item)
                    .map_or_else(|| tint(group), |s| source_color(s, group)),
                detail: info.join("  ·  ").into(),
                start: item.time.as_str().into(),
                finish: item.end.as_str().into(),
                source: item.list.as_str().into(),
                date: item.date.as_str().into(),
                priority: item.priority,
                group_count: 0,
                section: GROUPS[bucket].into(),
                due: if !self.tasks {
                    SharedString::default()
                } else if matches!(bucket, 1 | 2) {
                    item.time.as_str().into()
                } else {
                    format!("{} {}", item.date, item.time).trim().into()
                },
            };
            if let Some(i) = slot {
                days[i].push(row.clone());
            }
            if show {
                counts[bucket] += 1;
                rows.push(row);
            }
        }
        rows.sort_by(|a, b| {
            let key = |r: &Row| &self.items[r.index as usize];
            let (x, y) = (key(a), key(b));
            let rank = |r: &Item| {
                if self.tasks {
                    section(r.date.parse().ok(), r.done, current)
                } else {
                    0
                }
            };
            (rank(x), &x.date, &x.time, &x.title).cmp(&(rank(y), &y.date, &y.time, &y.title))
        });
        for entries in &mut days {
            entries.sort_by_key(|r| &self.items[r.index as usize].time);
        }
        if self.tasks {
            let mut offset = 0;
            for count in counts.into_iter().filter(|n| *n > 0) {
                rows[offset].group_count = count;
                offset += count as usize;
            }
        } else {
            let reminders = rows.iter().filter(|r| r.reminder).count();
            w.set_agenda_summary(
                format!("{} 个日程  ·  {} 个提醒", rows.len() - reminders, reminders).into(),
            );
            w.set_cells(grid(anchor, selected, current, span.first, &days));
        }
        w.set_pending(pending);
        w.set_rows(ModelRc::new(slint::VecModel::from(rows)));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use slint::Model;

    #[test]
    fn scrolling_across_leap_day_keeps_chips_and_clicks_aligned() {
        let mut calendar = Calendar::new();
        let leap_day = NaiveDate::from_ymd_opt(2024, 2, 29).unwrap();
        calendar.jump(leap_day);
        for step in [1, 1, 1, 1, -1, -1, -1, -1] {
            let before = calendar.visible().first;
            calendar.scroll(step);
            assert_eq!(
                (calendar.visible().first - before).num_days(),
                i64::from(step) * 7
            );
            let span = calendar.buffer();
            let mut days = vec![vec![]; 63];
            let i = (leap_day - span.first).num_days() as usize;
            days[i].push(Row {
                title: "闰日安排".into(),
                ..Default::default()
            });
            let cells = grid(calendar.anchor, leap_day, leap_day, span.first, &days);
            assert_eq!(cells.row_count(), 63);
            let cell = cells.row_data(i).unwrap();
            assert_eq!(cell.first.label, "闰日安排");
            assert!(cell.today && cell.selected);
            assert_eq!(calendar.date_at(i as i32), Some(leap_day));
            assert_eq!(cells.row_data(i + 1).unwrap().boundary, "3月");
        }
    }

    #[test]
    fn scrolling_keeps_visible_dates_within_protocol_budget() {
        let mut c = Calendar::new();
        c.jump("2023-12-01".parse().unwrap());
        for _ in 0..1500 {
            c.scroll(1);
            let s = c.window();
            assert!(s.covers(c.visible()));
            assert!((s.end - s.first).num_days() <= 110);
        }
    }

    #[test]
    fn visibility_distinguishes_same_names_and_keeps_indices_and_permissions() {
        let mut c = Calendar::new();
        let sources = ["owner-a", "owner-b"].map(|id| Source {
            id: id.into(),
            name: "项目".into(),
            writable: true,
            ..Default::default()
        });
        c.replace_catalog(0, sources.to_vec());
        c.replace_cloud(
            false,
            vec![
                Item {
                    source_index: 1,
                    ..Default::default()
                },
                Item {
                    source_index: 2,
                    ..Default::default()
                },
            ],
        );
        let mut hidden = orchard::local::Visibility::default();
        hidden[0].insert("owner-a".into());
        c.apply_visibility(hidden);
        assert!(c.hidden_item(&c.items[0], 4));
        assert!(!c.hidden_item(&c.items[1], 4));
        assert_eq!(c.cloud_index(1), Some((false, 1)));
        assert_eq!(c.sources[0][0].capability(), Some("owner-a"));
        // Unmapped items from older snapshots have no source to infer by name.
        assert!(!c.hidden_item(
            &Item {
                list: "项目".into(),
                ..Default::default()
            },
            4
        ));
    }

    #[test]
    fn monday_grid_covers_leap_day_and_six_weeks() {
        for (value, start, end) in [
            ("2024-02-29", "2024-01-29", "2024-03-04"),
            ("2026-03-01", "2026-02-23", "2026-04-06"),
            ("2021-02-01", "2021-02-01", "2021-03-01"),
        ] {
            let mut c = Calendar::new();
            c.jump(value.parse().unwrap());
            let view = c.visible();
            assert_eq!(view.first.to_string(), start);
            assert!(view.end >= end.parse().unwrap());
            assert_eq!((view.end - view.first).num_days(), 42);
        }
    }
    #[test]
    fn prefetch_covers_three_grids_within_provider_limit() {
        let mut cal = Calendar::new();
        for year in 2024..=2052 {
            for month in 1..=12 {
                cal.anchor = NaiveDate::from_ymd_opt(year, month, 28).unwrap();
                let span = cal.window();
                assert!((span.end - span.first).num_days() <= 110);
                assert!(span.covers(cal.visible()));
                cal.navigate(-1);
                assert!(span.covers(cal.visible()));
                cal.navigate(1);
                cal.navigate(1);
                assert!(span.covers(cal.visible()));
                cal.navigate(1);
                assert!(!span.covers(cal.visible()));
            }
        }
    }
    #[test]
    fn reminder_sections_follow_local_dates() {
        let d = NaiveDate::from_ymd_opt(2024, 2, 29).unwrap();
        assert_eq!(section(None, true, d), 5);
        assert_eq!(section(None, false, d), 4);
        for n in -1..=2 {
            assert_eq!(
                section(Some(d + TimeDelta::days(n)), false, d),
                (n + 1) as usize
            );
        }
    }
    #[test]
    fn month_end_and_snapshot_isolation() {
        let mut c = Calendar::new();
        c.selected = "2024-01-31".parse().unwrap();
        c.anchor = c.selected;
        c.navigate(1);
        assert_eq!(c.selected.to_string(), "2024-02-29");
        c.replace_cloud(false, vec![Item::default()]);
        c.replace_cloud(
            true,
            vec![Item {
                reminder: true,
                ..Default::default()
            }],
        );
        c.replace_local(vec![Item {
            id: 1,
            ..Default::default()
        }]);
        assert_eq!(c.cloud_index(0), None);
        assert_eq!(c.cloud_index(1), Some((false, 0)));
        assert_eq!(c.cloud_index(2), Some((true, 0)));
        c.editing = Some(1);
        c.navigate(1);
        assert_eq!(c.selected.to_string(), "2024-03-29");
        assert!(c.item(Draft::default()).is_none());
    }
}
