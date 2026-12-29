//! Local-only records. Dates and wall times are floating values, never UTC instants.
//! Call `execute` on a blocking worker, not the window thread.

use chrono::{NaiveDate, NaiveTime};
use rusqlite::{Connection, TransactionBehavior, params};
use std::{fmt, fs, path::Path, time::Duration};

/// The editor's flat view of an event or reminder. Zero ID and version mean a new item.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Item {
    pub id: i64,
    pub version: i64,
    pub reminder: bool,
    pub title: String,
    pub date: String,
    pub time: String,
    pub end: String,
    pub notes: String,
    pub priority: i32,
    // iCloud projection only. Local reminders do not have linked rule records.
    /// One-based index in the collection catalog of this cloud snapshot.
    pub source_index: u16,
    /// Cloud only. 0 off, 1 on, 2 alarm metadata without the actual setting.
    pub urgent: u8,
    pub frequency: i32,
    pub every: i32,
    pub rule_key: Box<str>,
    pub rule_summary: Box<str>,
    pub done: bool,
    pub list: String,
}

#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct Preferences {
    pub interval: i32,
    pub reduced: bool,
    pub theme: i32,
}

// Each service already scopes stable IDs by account and region. The empty
// key is reserved for the group's fold state and is never an item ID.
pub type Visibility = [std::collections::HashSet<String>; 3];

pub enum Action {
    Preferences(Preferences),
    Visibility {
        group: usize,
        key: String,
        hidden: bool,
    },
    Load,
    Save(Item),
    /// Refuse a repeated AI creation inside the same immediate transaction.
    CreateOnce(Item),
    /// ID and last observed version, after user confirmation.
    Delete(i64, i64),
}

#[derive(Debug, PartialEq, Eq)]
pub enum Error {
    Invalid(&'static str),
    Conflict,
    Schema,
    Storage(Option<i32>),
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(message) => f.write_str(message),
            Self::Conflict => f.write_str("记录已更改或删除，请刷新后再试。"),
            Self::Schema => f.write_str("本地数据库版本不兼容，请检查应用版本。"),
            Self::Storage(Some(code)) => write!(f, "本地数据库读写失败（错误码 {code}）。"),
            Self::Storage(None) => f.write_str("本地存储不可用，请检查目录权限和磁盘空间。"),
        }
    }
}

impl std::error::Error for Error {}

impl From<rusqlite::Error> for Error {
    fn from(value: rusqlite::Error) -> Self {
        Self::Storage(value.sqlite_error().map(|e| e.extended_code.get()))
    }
}

enum Schedule<'a> {
    Event {
        date: &'a str,
        interval: Option<(&'a str, &'a str)>,
    },
    Reminder {
        due: Option<&'a str>,
        at: Option<&'a str>,
        done: bool,
    },
}

fn clock(value: &str) -> Result<Option<&str>, Error> {
    if value.is_empty() {
        return Ok(None);
    }
    if value.len() != 5
        || !value.bytes().all(|b| b.is_ascii_digit() || b == b':')
        || NaiveTime::parse_from_str(value, "%H:%M").is_err()
    {
        return Err(Error::Invalid("时间请使用 24 小时制，例如 09:30。"));
    }
    Ok(Some(value))
}

impl Item {
    pub fn check(&self) -> Result<(), Error> {
        self.validate().map(|_| ())
    }
    fn validate(&self) -> Result<Schedule<'_>, Error> {
        if self.id < 0 || self.version < 0 || (self.id == 0) != (self.version == 0) {
            return Err(Error::Conflict);
        }
        if self.title.is_empty()
            || self.title.chars().count() > 200
            || self.title.contains(['\n', '\r', '\0'])
        {
            return Err(Error::Invalid("请填写 1 至 200 字的单行标题。"));
        }
        if self.notes.chars().count() > 4000 || self.notes.contains('\0') {
            return Err(Error::Invalid("请检查备注内容，最多 4000 字。"));
        }
        if !matches!(self.list.as_str(), "个人" | "工作" | "生活") {
            return Err(Error::Invalid("请选择有效的本地清单。"));
        }
        if !matches!(self.priority, 0 | 1 | 5 | 9) || (!self.reminder && self.priority != 0) {
            return Err(Error::Invalid("请检查提醒事项优先级。"));
        }
        let date = self.date.as_str();
        if !date.is_empty()
            && (date.len() != 10
                || date.starts_with("0000")
                || !NaiveDate::parse_from_str(date, "%Y-%m-%d")
                    .is_ok_and(|d| d.to_string() == date))
        {
            return Err(Error::Invalid("请填写有效日期，例如 2026-03-15。"));
        }
        let start = clock(&self.time)?;
        if self.reminder {
            if !self.end.is_empty() {
                return Err(Error::Invalid("提醒事项没有结束时间。"));
            }
            if date.is_empty() && start.is_some() {
                return Err(Error::Invalid("设置提醒时间时请填写日期。"));
            }
            return Ok(Schedule::Reminder {
                due: (!date.is_empty()).then_some(date),
                at: start,
                done: self.done,
            });
        }
        if date.is_empty() {
            return Err(Error::Invalid("请填写日程日期。"));
        }
        if self.done {
            return Err(Error::Invalid("只有提醒事项可以标记为完成。"));
        }
        let interval = match (start, clock(&self.end)?) {
            (None, None) => None,
            (Some(a), Some(b)) if a < b => Some((a, b)),
            _ => {
                return Err(Error::Invalid(
                    "请填写同一天的起止时间，结束时间须晚于开始时间。",
                ));
            }
        };
        Ok(Schedule::Event { date, interval })
    }
}

// One ID sequence prevents stale edits targeting another entity after deletion.
// Only reminders have a completion state. An all-day event has no time fields.
const V1: &str = "
    CREATE TABLE items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
        title TEXT NOT NULL,
        list TEXT NOT NULL,
        notes TEXT NOT NULL,
        day TEXT,
        at_time TEXT,
        event_end TEXT,
        completed INTEGER,
        CHECK(day IS NOT NULL OR at_time IS NULL),
        CHECK(
            (completed IS NULL AND day IS NOT NULL AND (at_time IS NULL) = (event_end IS NULL))
            OR (completed IS NOT NULL AND completed IN (0,1) AND event_end IS NULL)
        )
    ) STRICT;
    PRAGMA user_version = 1;";

fn save(db: &Connection, mut item: Item) -> Result<(), Error> {
    item.title = item.title.trim().into();
    let (day, at, end, completed) = match item.validate()? {
        Schedule::Event { date, interval } => {
            let (start, end) = interval.unzip();
            (Some(date), start, end, None)
        }
        Schedule::Reminder { due, at, done } => (due, at, None, Some(done)),
    };
    if item.id == 0 {
        db.execute(
            "INSERT INTO items(title, list, notes, day, at_time, event_end, completed)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![item.title, item.list, item.notes, day, at, end, completed],
        )?;
    } else {
        let count = db.execute(
            "UPDATE items SET title=?1, list=?2, notes=?3, day=?4, at_time=?5,
                event_end=?6, completed=?7, version=version+1
             WHERE id=?8 AND version=?9 AND (completed IS NULL) = (?7 IS NULL)",
            params![
                item.title,
                item.list,
                item.notes,
                day,
                at,
                end,
                completed,
                item.id,
                item.version
            ],
        )?;
        if count != 1 {
            return Err(Error::Conflict);
        }
    }
    let id = if item.id == 0 {
        db.last_insert_rowid()
    } else {
        item.id
    };
    if item.reminder {
        db.execute(
            "INSERT INTO reminder_priority(item_id, priority) VALUES (?1, ?2)
            ON CONFLICT(item_id) DO UPDATE SET priority=excluded.priority",
            params![id, item.priority],
        )?;
    }
    Ok(())
}

fn list(db: &Connection) -> rusqlite::Result<Vec<Item>> {
    let mut query = db.prepare(
        "SELECT id, version, title, list, notes, day, at_time, event_end, completed, COALESCE(p.priority,0)
         FROM items LEFT JOIN reminder_priority p ON p.item_id=items.id ORDER BY day IS NULL, day, at_time, id",
    )?;
    query
        .query_map([], |row| {
            let completed: Option<bool> = row.get(8)?;
            Ok(Item {
                id: row.get(0)?,
                version: row.get(1)?,
                title: row.get(2)?,
                list: row.get(3)?,
                notes: row.get(4)?,
                priority: row.get(9)?,
                date: row.get::<_, Option<String>>(5)?.unwrap_or_default(),
                time: row.get::<_, Option<String>>(6)?.unwrap_or_default(),
                end: row.get::<_, Option<String>>(7)?.unwrap_or_default(),
                reminder: completed.is_some(),
                done: completed.unwrap_or(false),
                ..Item::default()
            })
        })?
        .collect()
}

pub trait LocalProvider {
    fn apply(&mut self, action: Action) -> Result<Vec<Item>, Error>;
}

impl LocalProvider for Connection {
    fn apply(&mut self, action: Action) -> Result<Vec<Item>, Error> {
        // Serialize first-run migration and compare-and-swap writes across windows.
        let tx = self.transaction_with_behavior(TransactionBehavior::Immediate)?;
        match tx.pragma_query_value(None, "user_version", |r| r.get::<_, i32>(0))? {
            0 => tx.execute_batch(V1)?,
            1 => (),
            _ => return Err(Error::Schema),
        }
        // Additive extensions let previous clients keep reading the same v1 items.
        tx.execute_batch("CREATE TABLE IF NOT EXISTS reminder_priority (
            item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
            priority INTEGER NOT NULL CHECK(priority IN (0,1,5,9))) STRICT;
            CREATE TABLE IF NOT EXISTS preferences (
            id INTEGER PRIMARY KEY CHECK(id = 1), interval INTEGER NOT NULL CHECK(interval BETWEEN 0 AND 3),
            reduced INTEGER NOT NULL CHECK(reduced IN (0,1))) STRICT;
            CREATE TABLE IF NOT EXISTS appearance (
            id INTEGER PRIMARY KEY CHECK(id=1), theme INTEGER NOT NULL CHECK(theme BETWEEN 0 AND 2)) STRICT;
            CREATE TABLE IF NOT EXISTS hidden_sources (
            kind INTEGER NOT NULL CHECK(kind BETWEEN 0 AND 2), source_key TEXT NOT NULL,
            PRIMARY KEY(kind,source_key)) STRICT;")?;
        let mut expected = None;
        match action {
            Action::Load => (),
            Action::Visibility { group, key, hidden } => {
                tx.execute(
                    if hidden {
                        "INSERT OR IGNORE INTO hidden_sources(kind,source_key) VALUES (?1,?2)"
                    } else {
                        "DELETE FROM hidden_sources WHERE kind=?1 AND source_key=?2"
                    },
                    params![u8::try_from(group).map_err(|_| Error::Schema)?, key],
                )?;
            }
            Action::Preferences(p) => {
                tx.execute("INSERT OR REPLACE INTO appearance VALUES(1,?1)", [p.theme])?;
                tx.execute(
                    "INSERT OR REPLACE INTO preferences VALUES(1,?1,?2)",
                    params![p.interval, p.reduced],
                )?;
            }
            Action::Save(item) => save(&tx, item)?,
            Action::CreateOnce(mut item) => {
                item.title = item.title.trim().to_owned();
                if item.id != 0 || tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM items WHERE title=?1 AND list=?2
                     AND COALESCE(day,'')=?3 AND COALESCE(at_time,'')=?4 AND (completed IS NOT NULL)=?5)",
                    params![item.title,item.list,item.date,item.time,item.reminder],|r| r.get::<_,bool>(0))? {
                    return Err(Error::Invalid("已存在相同标题、时间和分类的记录，未重复创建。"));
                }
                save(&tx, item.clone())?;
                item.id = tx.last_insert_rowid();
                item.version = 1;
                expected = Some(item);
            }
            Action::Delete(id, version) => {
                if tx.execute(
                    "DELETE FROM items WHERE id=?1 AND version=?2",
                    params![id, version],
                )? != 1
                {
                    return Err(Error::Conflict);
                }
            }
        }
        // A readback failure rolls the change back, so retrying cannot duplicate a committed insert.
        let items = list(&tx)?;
        if expected.is_some_and(|item| !items.contains(&item)) {
            return Err(Error::Conflict);
        }
        tx.commit()?;
        Ok(items)
    }
}

pub fn execute(path: &Path, action: Action) -> Result<Vec<Item>, Error> {
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir).map_err(|_| Error::Storage(None))?;
    }
    let mut db = Connection::open(path)?;
    db.busy_timeout(Duration::from_secs(3))?;
    db.apply(action)
}

pub fn visibility(path: &Path) -> Result<Visibility, Error> {
    let db = Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    read_visibility(&db)
}

fn read_visibility(db: &Connection) -> Result<Visibility, Error> {
    let mut result = Visibility::default();
    let mut statement = db.prepare("SELECT kind,source_key FROM hidden_sources")?;
    let mut rows = statement.query([])?;
    while let Some(row) = rows.next()? {
        let group = usize::from(row.get::<_, u8>(0)?);
        result
            .get_mut(group)
            .ok_or(Error::Schema)?
            .insert(row.get(1)?);
    }
    Ok(result)
}

pub fn preferences(path: &Path) -> Result<Preferences, Error> {
    use rusqlite::OptionalExtension;
    let db = Connection::open_with_flags(path, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    Ok(db
        .query_row(
            "SELECT interval,reduced,COALESCE((SELECT theme FROM appearance WHERE id=1),0) FROM preferences WHERE id=1",
            [],
            |r| {
                Ok(Preferences {
                    interval: r.get(0)?,
                    reduced: r.get(1)?,
                    theme: r.get(2)?,
                })
            },
        )
        .optional()?
        .unwrap_or_default())
}

#[cfg(test)]
mod tests {
    use super::*;
    use Action::*;

    fn event() -> Item {
        Item {
            title: "  讨论  ".into(),
            date: "2028-02-29".into(),
            time: "09:15".into(),
            end: "10:30".into(),
            notes: "Q&A\n'测试'".into(),
            list: "工作".into(),
            ..Item::default()
        }
    }

    fn reminder() -> Item {
        Item {
            reminder: true,
            title: "讨论".into(),
            list: "个人".into(),
            ..Item::default()
        }
    }

    #[test]
    fn local_file_reopens_and_preserves_order_and_types() -> Result<(), Box<dyn std::error::Error>>
    {
        let stamp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("orchard-test-{}-{stamp}", std::process::id()));
        let path = dir.join("local.sqlite");
        assert!(execute(&path, Load)?.is_empty());
        execute(&path, Save(reminder()))?;
        execute(&path, Save(event()))?;
        let rows = execute(
            &path,
            Save(Item {
                time: String::new(),
                end: String::new(),
                ..event()
            }),
        )?;
        assert_eq!(rows.len(), 3);
        assert_eq!(rows, execute(&path, Load)?);
        let mut other_window = Connection::open(&path)?;
        let stale_copy = other_window.apply(Load)?;
        execute(
            &path,
            Save(Item {
                title: "变更".into(),
                ..rows[1].clone()
            }),
        )?;
        assert_eq!(
            other_window.apply(Save(stale_copy[1].clone())),
            Err(Error::Conflict)
        );
        drop(other_window);
        assert_eq!(rows[0].date, "2028-02-29");
        assert!(rows[0].time.is_empty() && rows[0].end.is_empty());
        assert_eq!(rows[1].time, "09:15");
        assert_eq!(rows[1].end, "10:30");
        assert_eq!(rows[1].notes, event().notes);
        assert!(rows[2].reminder && rows[2].date.is_empty());
        assert!(rows.iter().all(|i| i.title == "讨论" && i.version == 1));
        fs::remove_file(path)?;
        fs::remove_dir(dir)?;
        Ok(())
    }

    #[test]
    fn batch_insert_checks_readback_and_rejects_replays() -> Result<(), Error> {
        let mut db = Connection::open_in_memory()?;
        for item in [event(), reminder()] {
            let before = db.apply(CreateOnce(item.clone()))?;
            assert!(matches!(db.apply(CreateOnce(item)), Err(Error::Invalid(_))));
            assert_eq!(db.apply(Load)?, before);
        }
        db.execute_batch(
            "CREATE TRIGGER change_title AFTER INSERT ON items BEGIN
            UPDATE items SET title='unexpected' WHERE id=NEW.id; END;",
        )?;
        let item = Item {
            title: "different".into(),
            ..event()
        };
        assert_eq!(db.apply(CreateOnce(item)), Err(Error::Conflict));
        assert_eq!(db.apply(Load)?.len(), 2);
        Ok(())
    }

    #[test]
    fn edit_complete_reopen_and_delete() -> Result<(), Error> {
        let mut db = Connection::open_in_memory()?;
        let rows = db.apply(Save(reminder()))?;
        let mut todo = rows[0].clone();
        todo.date = "2026-06-01".into();
        todo.time = "00:00".into();
        todo.list = "生活".into();
        todo.done = true;
        let rows = db.apply(Save(todo.clone()))?;
        todo.version += 1;
        assert_eq!(rows[0], todo);
        todo.done = false;
        let rows = db.apply(Save(todo.clone()))?;
        assert!(!rows[0].done);
        assert!(db.apply(Delete(todo.id, rows[0].version))?.is_empty());
        assert_eq!(
            db.apply(Delete(todo.id, rows[0].version)),
            Err(Error::Conflict)
        );
        Ok(())
    }

    #[test]
    fn optimistic_lock_rejects_stale_changes_kind_switch_and_id_reuse() -> Result<(), Error> {
        let mut db = Connection::open_in_memory()?;
        let first = db.apply(Save(event()))?[0].clone();
        let updated = db.apply(Save(Item {
            title: "最新".into(),
            ..first.clone()
        }))?;
        assert_eq!(db.apply(Save(first.clone())), Err(Error::Conflict));
        assert_eq!(
            db.apply(Delete(first.id, first.version)),
            Err(Error::Conflict)
        );
        let current = &updated[0];
        let switch = Item {
            id: current.id,
            version: current.version,
            ..reminder()
        };
        assert_eq!(db.apply(Save(switch)), Err(Error::Conflict));
        assert_eq!(db.apply(Load)?, updated);
        db.apply(Delete(current.id, current.version))?;
        assert_ne!(db.apply(Save(event()))?[0].id, first.id);
        assert_eq!(db.apply(Save(first)), Err(Error::Conflict));
        Ok(())
    }

    #[test]
    fn invalid_input_never_changes_storage() -> Result<(), Error> {
        let mut db = Connection::open_in_memory()?;
        for value in [
            Item {
                title: "  ".into(),
                ..event()
            },
            Item {
                title: "字".repeat(201),
                ..event()
            },
            Item {
                notes: "字".repeat(4001),
                ..event()
            },
            Item {
                list: "其他".into(),
                ..event()
            },
            Item {
                date: "2027-02-29".into(),
                ..event()
            },
            Item {
                date: "2026-5-6".into(),
                ..event()
            },
            Item {
                date: String::new(),
                ..event()
            },
            Item {
                time: " 9:15".into(),
                ..event()
            },
            Item {
                end: "24:00".into(),
                ..event()
            },
            Item {
                end: "09:15".into(),
                ..event()
            },
            Item {
                end: "00:01".into(),
                ..event()
            },
            Item {
                end: String::new(),
                ..event()
            },
            Item {
                done: true,
                ..event()
            },
            Item {
                time: "15:00".into(),
                ..reminder()
            },
            Item {
                end: "15:00".into(),
                ..reminder()
            },
        ] {
            assert!(matches!(db.apply(Save(value)), Err(Error::Invalid(_))));
        }
        assert!(db.apply(Load)?.is_empty());
        Ok(())
    }

    #[test]
    fn failed_readback_rolls_back_insert() -> Result<(), Error> {
        let mut db = Connection::open_in_memory()?;
        db.apply(Load)?;
        // Simulate an unreadable title inside the transaction.
        db.execute_batch(
            "CREATE TRIGGER bad_text AFTER INSERT ON items BEGIN
                UPDATE items SET title=CAST(X'80' AS TEXT) WHERE id=NEW.id;
             END;",
        )?;
        assert!(matches!(db.apply(Save(event())), Err(Error::Storage(_))));
        assert!(db.apply(Load)?.is_empty());
        Ok(())
    }

    #[test]
    fn visibility_is_scoped_and_preserves_items() -> Result<(), Error> {
        let mut db = Connection::open_in_memory().map_err(Error::from)?;
        let items = db.apply(Save(event()))?;
        let toggle = |group, key: &str, hidden| Action::Visibility {
            group,
            key: key.into(),
            hidden,
        };
        for g in 0..3 {
            assert_eq!(db.apply(toggle(g, "same-id", true))?, items);
        }
        db.apply(toggle(0, "", true))?;
        db.apply(toggle(0, "same-id", false))?;
        let hidden = read_visibility(&db)?;
        assert!(hidden[0].contains("") && !hidden[0].contains("same-id"));
        assert!(hidden[1].contains("same-id") && hidden[2].contains("same-id"));
        assert_eq!(db.apply(Load)?, items);
        Ok(())
    }

    #[test]
    fn priority_and_settings_preserve_existing_v1_records() -> Result<(), Box<dyn std::error::Error>>
    {
        let mut db = Connection::open_in_memory()?;
        db.execute_batch(V1)?;
        db.execute(
            "INSERT INTO items(title,list,notes,completed) VALUES('之前','个人','原备注',0)",
            [],
        )?;
        let mut task = db.apply(Load)?.remove(0);
        assert_eq!(task.priority, 0);
        task.priority = 5;
        let task = db.apply(Save(task))?.remove(0);
        assert_eq!(task.priority, 5);
        assert_eq!(task.notes, "原备注");
        let p = super::Preferences {
            interval: 2,
            reduced: true,
            theme: 2,
        };
        assert_eq!(db.apply(Action::Preferences(p))?, vec![task.clone()]);
        db.apply(Delete(task.id, task.version))?;
        assert_eq!(
            db.query_row("SELECT COUNT(*) FROM reminder_priority", [], |row| row
                .get::<_, i32>(0))?,
            0
        );
        Ok(())
    }

    #[test]
    fn newer_schema_is_not_downgraded() -> Result<(), Error> {
        let mut db = Connection::open_in_memory()?;
        db.pragma_update(None, "user_version", 2)?;
        assert_eq!(db.apply(Save(event())), Err(Error::Schema));
        assert_eq!(
            db.pragma_query_value(None, "user_version", |r| r.get::<_, i32>(0))?,
            2
        );
        Ok(())
    }
}
