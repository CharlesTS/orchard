//! Read Alpha 6's current-user DPAPI envelopes. Only the provider writes these files.
use super::{Profile, STORAGE, Snapshot, Snapshots, Span};
use rusqlite::{Connection, OpenFlags};
use serde::{Deserialize, de::DeserializeOwned};
use std::{
    fs::{self, File, OpenOptions},
    io::{ErrorKind, Read},
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    ptr::{null, null_mut},
    time::{Duration, Instant},
};
use windows_sys::Win32::{
    Foundation::LocalFree,
    Security::Cryptography::{CRYPT_INTEGER_BLOB, CRYPTPROTECT_UI_FORBIDDEN, CryptUnprotectData},
};

const MAX: usize = 4 * 1024 * 1024;

struct Plain(CRYPT_INTEGER_BLOB);
impl Drop for Plain {
    fn drop(&mut self) {
        let p = self.0.pbData;
        if !p.is_null() {
            // SAFETY: successful DPAPI output is uniquely held until LocalFree.
            unsafe {
                for i in 0..self.0.cbData as usize {
                    p.add(i).write_volatile(0);
                }
                LocalFree(p.cast());
            }
        }
    }
}
fn decode<T: DeserializeOwned>(mut bytes: Vec<u8>) -> Option<T> {
    if !(1..=MAX).contains(&bytes.len()) {
        return None;
    }
    let input = CRYPT_INTEGER_BLOB {
        cbData: bytes.len() as u32,
        pbData: bytes.as_mut_ptr(),
    };
    let mut blob = CRYPT_INTEGER_BLOB::default();
    // SAFETY: input lives throughout this synchronous call. DPAPI returns a
    // buffer of cbData bytes. DeserializeOwned prevents borrowing after Drop.
    unsafe {
        if CryptUnprotectData(
            &input,
            null_mut(),
            null(),
            null(),
            null(),
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut blob,
        ) == 0
        {
            return None;
        }
        let out = Plain(blob);
        if out.0.pbData.is_null() || !(1..=MAX).contains(&(out.0.cbData as usize)) {
            return None;
        }
        serde_json::from_slice(std::slice::from_raw_parts(
            out.0.pbData,
            out.0.cbData as usize,
        ))
        .ok()
    }
}

fn regular(path: &Path) -> bool {
    match fs::symlink_metadata(path) {
        Ok(m) => m.file_attributes() & 0x400 == 0, // FILE_ATTRIBUTE_REPARSE_POINT
        Err(e) => e.kind() == ErrorKind::NotFound,
    }
}
fn locked() -> Option<(PathBuf, File)> {
    let dir = PathBuf::from(std::env::var_os("LOCALAPPDATA")?).join("Orchard");
    if !dir.is_absolute() || !regular(&dir) {
        return None;
    }
    fs::create_dir_all(&dir).ok()?;
    let path = dir.join("icloud.lock");
    let start = Instant::now();
    loop {
        if !regular(&path) {
            return None;
        }
        // Python opens this same file with O_TEMPORARY. Deny sharing until
        // our handle closes, including concurrent vault replacement/logout.
        match OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .share_mode(0)
            .custom_flags(0x04000000)
            .open(&path)
        {
            // FILE_FLAG_DELETE_ON_CLOSE
            Ok(lock) => return Some((dir, lock)),
            Err(_) if start.elapsed() < Duration::from_secs(3) => {
                std::thread::sleep(Duration::from_millis(20))
            }
            Err(_) => return None,
        }
    }
}

#[derive(Deserialize)]
struct Vault {
    format: String,
    account: String,
    china: bool,
    password: String,
    session: std::collections::HashMap<String, serde::de::IgnoredAny>,
}
fn read(dir: &Path) -> Option<Profile> {
    let path = dir.join("icloud.dpapi");
    if !regular(&path) {
        return None;
    }
    let file = match File::open(path) {
        Ok(f) => f,
        Err(e) if e.kind() == ErrorKind::NotFound => return Some(Profile::default()),
        Err(_) => return None,
    };
    let mut bytes = Vec::new();
    file.take((MAX + 1) as u64).read_to_end(&mut bytes).ok()?;
    let v: Vault = decode(bytes)?;
    if v.format != "orchard.icloud.v1"
        || v.account.trim().is_empty()
        || v.account.chars().count() > 512
        || v.account.chars().any(char::is_control)
        || (!v.password.is_empty()
            && (v.password.len() != 19
                || !v.password.split('-').all(|part| {
                    part.len() == 4 && part.bytes().all(|b| b.is_ascii_alphanumeric())
                })))
    {
        return None;
    }
    Some(Profile {
        account: v.account,
        china: v.china,
        password: v.password,
        reminder: !v.session.is_empty(),
    })
}
pub(super) fn profile() -> Result<Profile, &'static str> {
    let (dir, _lock) = locked().ok_or(STORAGE)?;
    read(&dir).ok_or(STORAGE)
}

#[derive(Deserialize)]
struct Entry {
    account: String,
    china: bool,
    zone: String,
    kind: String,
    start: String,
    end: String,
    timestamp: i64,
    data: super::Reply,
}
pub(super) fn cached(account: String, china: bool, visible: Span) -> Option<Snapshots> {
    let zone = iana_time_zone::get_timezone().ok()?;
    let (dir, _lock) = locked()?;
    let p = read(&dir)?;
    if p.account.to_lowercase() != account || p.china != china || account.is_empty() {
        return None;
    }
    for suffix in ["", "-wal", "-shm", "-journal"] {
        let path = dir.join(format!("icloud-cache.sqlite3{suffix}"));
        if !regular(&path) || fs::metadata(path).is_ok_and(|m| m.len() > 48 * 1024 * 1024) {
            return None;
        }
    }
    let db = Connection::open_with_flags(
        dir.join("icloud-cache.sqlite3"),
        OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .ok()?;
    db.busy_timeout(Duration::from_millis(200)).ok()?;
    db.execute_batch("PRAGMA trusted_schema=OFF").ok()?;
    if db
        .query_row("PRAGMA user_version", [], |r| r.get::<_, i32>(0))
        .ok()?
        != 1
    {
        return None;
    }
    let mut q = db.prepare(
        "SELECT kind,payload FROM snapshots WHERE length(payload)<=4194304 ORDER BY id DESC LIMIT 8"
    ).ok()?;
    let mut rows = q.query([]).ok()?;
    let mut out = Snapshots {
        calendar: None,
        reminder: None,
    };
    let now = chrono::Utc::now().timestamp();
    let (first, end) = visible.range();
    while let Some(r) = rows.next().ok()? {
        let kind: String = r.get(0).ok()?;
        let slot = match kind.as_str() {
            "calendar" => &mut out.calendar,
            "reminder" => &mut out.reminder,
            _ => continue,
        };
        if slot.is_some() {
            continue;
        }
        let Some(e) = decode::<Entry>(r.get(1).ok()?) else {
            continue;
        };
        if e.kind != kind
            || e.account != account
            || e.china != china
            || e.zone != zone
            || !(0..14 * 86400).contains(&now.saturating_sub(e.timestamp))
            || e.start > first
            || e.end < end
        {
            continue;
        }
        *slot = Some(Snapshot {
            start: e.start,
            end: e.end,
            timestamp: e.timestamp,
            data: e.data,
        });
    }
    Some(out)
}
