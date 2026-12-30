//! 앱을 켤 때 저장 파일을 연다. 열지 못해도 앱을 끝내지 않고 복구 화면이 쓸 상태와 명령을 준다.
//!
//! `AppDatabase`는 저장 파일을 연 뒤에만 앱에 등록된다. 복구 중에는 프로젝트를 다루는 명령이 모두 오류로 끝난다.
use std::{
    path::PathBuf,
    sync::{Mutex, MutexGuard},
};

use tauri::{AppHandle, Manager, State};

use crate::{
    commands,
    workspace_store::{saved_copies, AppDatabase},
    StartupProblem, StartupState, StartupStatus,
};

pub(crate) struct Startup(Mutex<Opening>);

struct Opening {
    folder: Result<PathBuf, String>,
    problem: Option<StartupProblem>,
}

impl Startup {
    pub(crate) fn new(folder: Result<PathBuf, String>) -> Self {
        Self(Mutex::new(Opening { folder, problem: None }))
    }

    fn lock(&self) -> Result<MutexGuard<'_, Opening>, String> {
        self.0.lock().map_err(|_| "AIDA could not start. Close it and open it again.".to_string())
    }

    /// 저장 파일을 열고, 열리면 등록한 뒤 백그라운드 작업을 시작한다.
    pub(crate) fn open(&self, app: &AppHandle) -> Result<StartupState, String> {
        let mut opening = self.lock()?;
        opening.open(app);
        Ok(opening.state())
    }
}

impl Opening {
    fn open(&mut self, app: &AppHandle) {
        let Ok(folder) = &self.folder else {
            self.problem = Some(StartupProblem::FolderUnavailable);
            return;
        };
        match saved_copies::open_workspace(folder, &saved_copies::current_build()) {
            Ok(database) => self.opened(app, database, folder.clone()),
            Err(problem) => self.problem = Some(problem),
        }
    }

    fn opened(&mut self, app: &AppHandle, database: AppDatabase, folder: PathBuf) {
        app.manage(database);
        self.problem = None;
        saved_copies::keep_daily_copies(folder);
        // 열린 프로젝트에서 아직 초안이 없는 소스(이전에, 또는 AIDA가 닫혀 있는 동안 연결됨).
        commands::start_metadata_drafts(app);
    }

    fn state(&self) -> StartupState {
        match (self.problem, &self.folder) {
            (None, _) => StartupState { status: StartupStatus::Ready, reason: None, copies: Vec::new() },
            (Some(reason), folder) => StartupState {
                status: StartupStatus::Recovery,
                reason: Some(reason),
                copies: folder.as_deref().map(saved_copies::list_copies).unwrap_or_default(),
            },
        }
    }

    /// 저장 파일을 바꿀 수 있는 것은 복구 중일 때뿐이다(열린 파일을 옮기지 않는다).
    fn recovering_folder(&self) -> Result<PathBuf, String> {
        if self.problem.is_none() {
            return Err("Your saved projects are already open.".to_string());
        }
        self.folder.clone()
    }
}

#[tauri::command(async)]
pub(crate) fn startup_state(startup: State<'_, Startup>) -> Result<StartupState, String> {
    Ok(startup.lock()?.state())
}

/// 다시 연다(다른 프로그램이 파일을 쓰고 있던 경우 등).
#[tauri::command(async)]
pub(crate) fn retry_startup(app: AppHandle, startup: State<'_, Startup>) -> Result<StartupState, String> {
    let mut opening = startup.lock()?;
    // 데이터 폴더를 정하지 못한 채 떴으면 여기서 다시 정하지 않는다: 중복 실행 보호 없이 열게 된다. AIDA를 다시 켜야 한다.
    if opening.problem.is_some() {
        opening.open(&app);
    }
    Ok(opening.state())
}

/// 고른 사본으로 연다. 열지 못한 파일은 지우지 않고 따로 둔다. 사본을 열지 못하면 아무것도 바뀌지 않고 복구 화면에 남는다.
#[tauri::command(async)]
pub(crate) fn restore_saved_copy(app: AppHandle, startup: State<'_, Startup>, copy_id: String) -> Result<StartupState, String> {
    let mut opening = startup.lock()?;
    let folder = opening.recovering_folder()?;
    let database = saved_copies::restore_copy(&folder, &copy_id, &saved_copies::current_build())?;
    opening.opened(&app, database, folder);
    Ok(opening.state())
}

/// 저장된 것 없이 새로 시작한다. 열지 못한 파일은 지우지 않고 따로 둔다.
#[tauri::command(async)]
pub(crate) fn start_empty(app: AppHandle, startup: State<'_, Startup>) -> Result<StartupState, String> {
    let mut opening = startup.lock()?;
    saved_copies::start_empty(&opening.recovering_folder()?)?;
    opening.open(&app);
    Ok(opening.state())
}
