//! 저장 파일(`aida-workspace.sqlite3`)의 자동 사본과 복구.
//!
//! - 사본은 데이터 폴더의 `saved-copies/`에 둔다: 하루에 한 번(최근 7개), 그리고 다른 빌드의 AIDA가 처음 열기 직전
//!   (구조를 바꾸기 전, 최근 3개). 비밀번호·API key는 저장 파일에 없으므로 사본에도 없다.
//! - 저장 파일을 열기 전에 내용을 검사한다. 열 수 없으면 앱을 끝내지 않고 이유를 돌려주어, 사용자가 사본을 고르거나
//!   빈 상태로 시작하게 한다.
//! - 열지 못한 파일은 지우지 않고 `set-aside/`로 옮긴다. 사본을 고를 때 원래 사본도 그대로 남는다.
//!
//! 사본을 남기지 못한 것(디스크가 찬 경우 등)은 앱을 여는 것을 막지 않는다. 하루 사본은 다음 확인 때 다시 시도하지만, 구조를
//! 바꾸기 전 사본은 그때뿐이다: 바꾼 뒤에는 바꾸기 전 모습이 없다.
use std::{
    fs,
    hash::{Hash, Hasher},
    io::ErrorKind,
    path::{Path, PathBuf},
    time::{Duration, Instant, UNIX_EPOCH},
};

use rusqlite::{
    backup::{Backup, StepResult},
    params, Connection, ErrorCode, OpenFlags,
};

use crate::{SavedCopy, SavedCopyTrigger, StartupProblem};

use super::AppDatabase;

pub const DATABASE_FILE: &str = "aida-workspace.sqlite3";
pub const COPIES_FOLDER: &str = "saved-copies";
pub const SET_ASIDE_FOLDER: &str = "set-aside";
pub const MAX_DAILY_COPIES: usize = 7;
pub const MAX_UPDATE_COPIES: usize = 3;
/// SQLite가 저장 파일 옆에 두는 파일들. 본 파일과 함께 옮겨야 한다: 남은 journal이 새로 놓은 사본에 적용되면 사본이 손상된다.
const COMPANION_SUFFIXES: [&str; 3] = ["-journal", "-wal", "-shm"];
const LAST_BUILD_SETTING: &str = "last_opened_build";
const DAILY_CHECK_INTERVAL: Duration = Duration::from_secs(60 * 60);
/// 한 번에 옮기는 page 수와 그 사이의 쉼. 쉬는 동안 저장 파일의 잠금이 풀려, 사본을 뜨는 동안에도 화면에서 저장할 수 있다.
const COPY_PAGES: std::ffi::c_int = 1000;
const COPY_PAUSE: Duration = Duration::from_millis(5);
/// 사본을 포기하는 시간: 저장이 쉬지 않고 이어지거나(옮기는 사이 저장되면 처음부터 다시 옮긴다) 다른 프로그램이 파일을 계속 잡고 있을 때.
const COPY_TIME_LIMIT: Duration = Duration::from_secs(60);

/// 사본 파일 하나. 이름은 `20261221-024455-daily.sqlite3` 또는 `20261221-024455-update-1a2b3c4d.sqlite3`(UTC, 처음 여는 빌드).
struct CopyFile {
    stamp: String,
    trigger: SavedCopyTrigger,
    build: String,
    path: PathBuf,
}

/// 데이터 폴더의 저장 파일을 검사하고 연다. 다른 빌드가 처음 열면 구조를 바꾸기 전에 사본을 남긴다.
pub fn open_workspace(folder: &Path, build: &str) -> Result<AppDatabase, StartupProblem> {
    let path = folder.join(DATABASE_FILE);
    let has_content = match fs::metadata(&path) {
        Ok(file) => file.len() > 0,
        Err(error) if error.kind() == ErrorKind::NotFound => false,
        Err(_) => return Err(StartupProblem::Unavailable),
    };
    if !has_content {
        // 처음 쓰는 폴더는 새로 시작한다. 사본이 있는데 파일이 없으면 저장된 것이 사라진 것이다: 빈 화면으로 조용히 시작하지 않는다.
        if !list_copies(folder).is_empty() {
            return Err(StartupProblem::Missing);
        }
    } else {
        check_file(&path)?;
        let _ = copy_before_update(folder, build);
    }
    open_for_build(path, build).map_err(|_| if has_content { StartupProblem::UpdateFailed } else { StartupProblem::Unavailable })
}

/// 저장 파일을 열고(필요하면 구조를 바꾸고) 어느 빌드가 열었는지 적는다.
fn open_for_build(path: PathBuf, build: &str) -> Result<AppDatabase, String> {
    let database = AppDatabase::open_at(path)?;
    if let Ok(connection) = database.lock() {
        let _ = AppDatabase::set_setting(&connection, LAST_BUILD_SETTING, build);
    }
    Ok(database)
}

/// 지금 실행 파일을 가리키는 값(크기와 수정 시각). 버전 번호를 올리지 않은 빌드도 구분한다.
pub fn current_build() -> String {
    std::env::current_exe()
        .and_then(fs::metadata)
        .map(|file| {
            let modified = file.modified().ok().and_then(|time| time.duration_since(UNIX_EPOCH).ok()).map(|time| time.as_secs()).unwrap_or_default();
            format!("{}-{}-{modified}", env!("CARGO_PKG_VERSION"), file.len())
        })
        .unwrap_or_else(|_| env!("CARGO_PKG_VERSION").to_string())
}

/// 고를 수 있는 사본(최근 것부터). 읽을 수 없는 사본은 내놓지 않는다.
pub fn list_copies(folder: &Path) -> Vec<SavedCopy> {
    copy_files(folder)
        .into_iter()
        .filter_map(|file| {
            let connection = Connection::open_with_flags(&file.path, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
            let count = |table: &str| connection.query_row(&format!("SELECT COUNT(*) FROM {table}"), [], |row| row.get::<_, u32>(0));
            Some(SavedCopy {
                id: file.path.file_name()?.to_str()?.to_string(),
                taken_at: iso_time(&file.stamp),
                trigger: file.trigger,
                project_count: count("workspaces").ok()?,
                chat_count: count("analysis_tabs").ok()?,
                // 대시보드가 없던 빌드의 사본일 수 있다.
                dashboard_count: count("project_dashboards").unwrap_or(0),
            })
        })
        .collect()
}

/// 마지막 하루 사본이 하루 넘게 지났으면 사본을 남긴다. 남겼으면 true.
pub fn take_daily_copy(folder: &Path) -> Result<bool, String> {
    let now = stamp("now")?;
    let yesterday = stamp("-1 day")?;
    // 시계가 뒤로 바뀌어 앞날의 사본이 있으면 그 사본 때문에 멈추지 않는다.
    let recent = copy_files(folder)
        .iter()
        .any(|file| file.trigger == SavedCopyTrigger::Daily && file.stamp > yesterday && file.stamp <= now);
    if recent {
        return Ok(false);
    }
    take_copy(folder, SavedCopyTrigger::Daily, &format!("{now}-daily"))
}

/// 앱이 떠 있는 동안 하루 사본을 남긴다. 화면을 늦추지 않도록 따로 돈다.
pub(crate) fn keep_daily_copies(folder: PathBuf) {
    std::thread::spawn(move || loop {
        let _ = take_daily_copy(&folder);
        std::thread::sleep(DAILY_CHECK_INTERVAL);
    });
}

/// 고른 사본을 저장 파일 자리에 놓고 이 빌드로 연다. 지금 파일은 `set-aside/`로 옮기고, 사본은 그대로 둔다. 구조를 바꾸는 것까지
/// 어느 단계든 실패하면 놓은 것을 치우고 지금 파일을 원래 자리로 되돌린다. 저장 파일이 닫혀 있을 때만 부른다.
pub fn restore_copy(folder: &Path, copy_id: &str, build: &str) -> Result<AppDatabase, String> {
    let failure = |_| "The saved copy could not be opened.".to_string();
    // 화면이 준 이름은 경로로 쓰지 않는다: 사본 목록에 있는 것만 연다.
    let copy = copy_files(folder)
        .into_iter()
        .find(|file| file.path.file_name().and_then(|name| name.to_str()) == Some(copy_id))
        .ok_or_else(|| "The saved copy is no longer available.".to_string())?;
    let incoming = folder.join(format!("{DATABASE_FILE}.restoring"));
    fs::copy(&copy.path, &incoming).map_err(failure)?;
    if check_file(&incoming).is_err() {
        let _ = fs::remove_file(&incoming);
        return Err("The saved copy could not be opened.".to_string());
    }
    let moved = match move_aside(folder) {
        Ok(moved) => moved,
        Err(error) => {
            let _ = fs::remove_file(&incoming);
            return Err(error);
        }
    };
    let path = folder.join(DATABASE_FILE);
    if let Err(error) = fs::rename(&incoming, &path) {
        put_back(&moved);
        let _ = fs::remove_file(&incoming);
        return Err(failure(error));
    }
    open_for_build(path, build).map_err(|_| {
        for suffix in std::iter::once("").chain(COMPANION_SUFFIXES) {
            let _ = fs::remove_file(folder.join(format!("{DATABASE_FILE}{suffix}")));
        }
        put_back(&moved);
        "The saved copy could not be opened.".to_string()
    })
}

/// 지금 저장 파일을 `set-aside/`로 옮기고 빈 저장 파일을 만든다. 저장 파일이 닫혀 있을 때만 부른다.
pub fn start_empty(folder: &Path) -> Result<(), String> {
    let moved = move_aside(folder)?;
    let path = folder.join(DATABASE_FILE);
    AppDatabase::open_at(path.clone()).map(|_| ()).inspect_err(|_| {
        let _ = fs::remove_file(&path);
        put_back(&moved);
    })
}

/// 파일을 열고 내용을 검사한다. 비정상 종료 뒤 남은 journal은 이때 SQLite가 되돌린다.
fn check_file(path: &Path) -> Result<(), StartupProblem> {
    let problem = |error: rusqlite::Error| match error.sqlite_error_code() {
        Some(ErrorCode::DatabaseCorrupt | ErrorCode::NotADatabase) => StartupProblem::Damaged,
        _ => StartupProblem::Unavailable,
    };
    let connection = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_WRITE).map_err(problem)?;
    let answer: String = connection.query_row("PRAGMA quick_check(1)", [], |row| row.get(0)).map_err(problem)?;
    if answer == "ok" { Ok(()) } else { Err(StartupProblem::Damaged) }
}

fn copy_before_update(folder: &Path, build: &str) -> Result<bool, String> {
    let last: Option<String> = Connection::open_with_flags(folder.join(DATABASE_FILE), OpenFlags::SQLITE_OPEN_READ_WRITE)
        .and_then(|connection| connection.query_row("SELECT value FROM app_settings WHERE key = ?1", params![LAST_BUILD_SETTING], |row| row.get(0)))
        .ok();
    if last.as_deref() == Some(build) {
        return Ok(false);
    }
    // 이 빌드가 구조를 바꾸다 실패해 다시 열 때는 이미 남긴 사본이 바꾸기 전 모습이다. 새로 뜨면 그것을 밀어낸다.
    let key = build_key(build);
    if copy_files(folder).iter().any(|file| file.trigger == SavedCopyTrigger::BeforeUpdate && file.build == key) {
        return Ok(false);
    }
    take_copy(folder, SavedCopyTrigger::BeforeUpdate, &format!("{}-update-{key}", stamp("now")?))
}

/// 저장 파일의 사본을 만든다. 다 쓰고 검사한 뒤에만 사본 이름을 준다. 지킬 프로젝트가 없으면 만들지 않는다: 빈 파일의 사본이
/// 쌓여 예전 사본을 밀어내지 않게 한다.
fn take_copy(folder: &Path, trigger: SavedCopyTrigger, name: &str) -> Result<bool, String> {
    let failure = "The saved file could not be copied.".to_string();
    let connection = Connection::open_with_flags(folder.join(DATABASE_FILE), OpenFlags::SQLITE_OPEN_READ_WRITE).map_err(|_| failure.clone())?;
    let projects: i64 = connection.query_row("SELECT COUNT(*) FROM workspaces", [], |row| row.get(0)).map_err(|_| failure.clone())?;
    if projects == 0 {
        return Ok(false);
    }
    let copies = folder.join(COPIES_FOLDER);
    fs::create_dir_all(&copies).map_err(|_| failure.clone())?;
    let partial = copies.join("copying.partial");
    let made = copies.join(format!("{name}.sqlite3"));
    let _ = fs::remove_file(&partial);
    let written = (|| {
        copy_pages(&connection, &partial)?;
        fs::OpenOptions::new().write(true).open(&partial).and_then(|file| file.sync_all()).ok()?;
        check_file(&partial).ok()?;
        fs::rename(&partial, &made).ok()
    })();
    if written.is_none() {
        let _ = fs::remove_file(&partial);
        return Err(failure);
    }
    let most = match trigger {
        SavedCopyTrigger::Daily => MAX_DAILY_COPIES,
        SavedCopyTrigger::BeforeUpdate => MAX_UPDATE_COPIES,
    };
    // 방금 만든 사본은 지우지 않는다. 나머지는 오래된 것부터 지우되, 앞날로 적힌 사본(시계가 바뀐 PC)은 최근 것으로 치지 않고 먼저 지운다.
    let mut others: Vec<CopyFile> = copy_files(folder).into_iter().filter(|file| file.trigger == trigger && file.path != made).collect();
    others.sort_by_key(|file| file.stamp.as_str() > &name[..15]);
    for old in others.into_iter().skip(most - 1) {
        let _ = fs::remove_file(old.path);
    }
    Ok(true)
}

/// 열려 있는 저장 파일을 조금씩 옮겨 적는다. 그 사이 저장된 것이 있으면 SQLite가 처음부터 다시 옮겨 한 시점의 모습이 된다.
fn copy_pages(from: &Connection, to: &Path) -> Option<()> {
    let mut target = Connection::open(to).ok()?;
    let backup = Backup::new(from, &mut target).ok()?;
    let started = Instant::now();
    while backup.step(COPY_PAGES).ok()? != StepResult::Done {
        if started.elapsed() > COPY_TIME_LIMIT {
            return None;
        }
        std::thread::sleep(COPY_PAUSE);
    }
    Some(())
}

/// 사본 파일들(최근 것부터). 이름이 사본의 형식이 아닌 파일은 무시한다.
fn copy_files(folder: &Path) -> Vec<CopyFile> {
    let Ok(entries) = fs::read_dir(folder.join(COPIES_FOLDER)) else { return Vec::new() };
    let mut files: Vec<CopyFile> = entries
        .filter_map(|entry| {
            let path = entry.ok()?.path();
            let name = path.file_name()?.to_str()?.strip_suffix(".sqlite3")?.to_string();
            let (stamp, kind) = (name.get(..15)?, name.get(15..)?);
            let digits = |text: &str| !text.is_empty() && text.bytes().all(|byte| byte.is_ascii_digit());
            if !stamp.is_ascii() || !digits(&stamp[..8]) || &stamp[8..9] != "-" || !digits(&stamp[9..]) {
                return None;
            }
            let (trigger, build) = match kind {
                "-daily" => (SavedCopyTrigger::Daily, String::new()),
                other => (SavedCopyTrigger::BeforeUpdate, other.strip_prefix("-update-")?.to_string()),
            };
            Some(CopyFile { stamp: stamp.to_string(), trigger, build, path })
        })
        .collect();
    files.sort_by(|a, b| b.stamp.cmp(&a.stamp).then_with(|| b.path.cmp(&a.path)));
    files
}

/// 저장 파일과 그 옆의 파일들을 `set-aside/`로 옮긴다. 옮긴 (원래 자리, 새 자리)를 돌려준다. 하나라도 못 옮기면 모두 되돌린다.
fn move_aside(folder: &Path) -> Result<Vec<(PathBuf, PathBuf)>, String> {
    let failure = "The saved file could not be set aside. Another program may be using it.".to_string();
    let aside = folder.join(SET_ASIDE_FOLDER);
    fs::create_dir_all(&aside).map_err(|_| failure.clone())?;
    let base = format!("{}-{DATABASE_FILE}", stamp("now")?);
    let name = (1..)
        .map(|index| if index == 1 { base.clone() } else { format!("{index}-{base}") })
        .find(|name| !aside.join(name).exists())
        .expect("an unused name exists");
    let mut moved = Vec::new();
    for suffix in std::iter::once("").chain(COMPANION_SUFFIXES) {
        let (from, to) = (folder.join(format!("{DATABASE_FILE}{suffix}")), aside.join(format!("{name}{suffix}")));
        match fs::rename(&from, &to) {
            Ok(()) => moved.push((from, to)),
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            Err(_) => {
                put_back(&moved);
                return Err(failure);
            }
        }
    }
    Ok(moved)
}

fn put_back(moved: &[(PathBuf, PathBuf)]) {
    for (from, to) in moved.iter().rev() {
        let _ = fs::rename(to, from);
    }
}

fn build_key(build: &str) -> String {
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    build.hash(&mut hasher);
    format!("{:08x}", hasher.finish() as u32)
}

/// 지금(또는 `modifier`만큼 옮긴) UTC 시각의 사본 이름 앞부분.
fn stamp(modifier: &str) -> Result<String, String> {
    let time = if modifier == "now" { "+0 days" } else { modifier };
    Connection::open_in_memory()
        .and_then(|connection| connection.query_row("SELECT strftime('%Y%m%d-%H%M%S', 'now', ?1)", params![time], |row| row.get(0)))
        .map_err(|_| "The current time could not be read.".to_string())
}

/// `20261221-024455` → `2026-12-21T02:44:55Z`.
fn iso_time(stamp: &str) -> String {
    format!("{}-{}-{}T{}:{}:{}Z", &stamp[..4], &stamp[4..6], &stamp[6..8], &stamp[9..11], &stamp[11..13], &stamp[13..15])
}
