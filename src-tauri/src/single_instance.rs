//! 애플리케이션 데이터 폴더당 AIDA 프로세스 하나.
//!
//! 같은 폴더의 두 프로세스는 애플리케이션 SQLite와 WebView2 데이터 폴더를
//! 공유하게 된다. 그래서 두 번째 실행은 실행 중인 창을 앞으로 가져오고
//! 끝난다. lock 키는 앱 식별자가 아니라 데이터 폴더이므로, 격리 profile 실행
//! (`AIDA_APP_DATA_DIR`)은 사용자 자신의 AIDA를 막지도, 그쪽으로
//! 넘어가지도 않는다.

use std::{path::Path, sync::atomic::{AtomicBool, Ordering}};
use windows::{
    core::{w, HSTRING, PCWSTR},
    Win32::{
        Foundation::{CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, HANDLE, HWND, LPARAM},
        System::Threading::{CreateMutexW, GetCurrentProcessId},
        UI::WindowsAndMessaging::{
            EnumWindows, GetClassNameW, GetPropW, GetWindowThreadProcessId, IsIconic, MessageBoxW, SetForegroundWindow,
            SetPropW, ShowWindow, MB_ICONWARNING, MB_OK, SW_RESTORE,
        },
    },
};

const MAIN_WINDOW_CLASS: &str = "Tauri Window";
const INSTANCE_PROPERTY: PCWSTR = w!("AIDA.InstanceKey");
static MAIN_WINDOW_MARKED: AtomicBool = AtomicBool::new(false);

/// 프로세스 수명 내내 유지한다. drop하면(또는 프로세스가 끝나면) 폴더가 풀린다.
pub(crate) struct InstanceGuard(HANDLE);

impl Drop for InstanceGuard {
    fn drop(&mut self) {
        unsafe {
            let _ = CloseHandle(self.0);
        }
    }
}

pub(crate) enum Startup {
    First(InstanceGuard),
    AlreadyRunning,
}

/// `resolve_app_data_dir`가 이미 정한 데이터 폴더(절대·정규 경로)에 대한 안정적이고
/// 0이 아닌 키. 여기서는 대소문자만 접는다.
pub(crate) fn instance_key(data_dir: &Path) -> u64 {
    let folder = data_dir.to_string_lossy().to_lowercase();
    // FNV-1a. 없는 창 속성은 0으로 읽히므로 `| 1`로 0이 아니게 유지한다.
    folder.bytes().fold(0xcbf2_9ce4_8422_2325_u64, |hash, byte| (hash ^ u64::from(byte)).wrapping_mul(0x0100_0000_01b3)) | 1
}

pub(crate) fn acquire(key: u64) -> Result<Startup, String> {
    let name = HSTRING::from(format!("Local\\com.aida.workspace.instance.{key:016x}"));
    let handle = unsafe { CreateMutexW(None, true, &name) }
        .map_err(|_| "Unable to create the AIDA instance lock.".to_string())?;
    if unsafe { GetLastError() } == ERROR_ALREADY_EXISTS {
        unsafe {
            let _ = CloseHandle(handle);
        }
        return Ok(Startup::AlreadyRunning);
    }
    Ok(Startup::First(InstanceGuard(handle)))
}

/// 나중 실행이 찾을 수 있도록 이 프로세스의 주 창에 키를 표시한다.
pub(crate) fn mark_main_window(key: u64) {
    if MAIN_WINDOW_MARKED.load(Ordering::Relaxed) {
        return;
    }
    if let Some(hwnd) = find_main_window(|hwnd| window_process(hwnd) == unsafe { GetCurrentProcessId() }) {
        if unsafe { SetPropW(hwnd, INSTANCE_PROPERTY, Some(HANDLE(key as usize as *mut _))) }.is_ok() {
            MAIN_WINDOW_MARKED.store(true, Ordering::Relaxed);
        }
    }
}

/// `key`를 가진 인스턴스의 창을 복원하고 포커스를 준다. 그 인스턴스에 주 창이 없으면
/// (예: 아직 시작 중이거나 응답하지 않음) false를 돌려준다.
pub(crate) fn focus_running_instance(key: u64) -> bool {
    let Some(hwnd) = find_main_window(|hwnd| unsafe { GetPropW(hwnd, INSTANCE_PROPERTY) }.0 as usize as u64 == key) else {
        return false;
    };
    unsafe {
        if IsIconic(hwnd).as_bool() {
            let _ = ShowWindow(hwnd, SW_RESTORE);
        }
        // 실행은 사용자가 시작했으므로 이 프로세스가 전경을 넘길 수 있다.
        let _ = SetForegroundWindow(hwnd);
    }
    true
}

pub(crate) fn report_unresponsive_instance() {
    unsafe {
        MessageBoxW(
            None,
            w!("AIDA is already running with this data folder but its window is not available. Wait a moment and try again, or end the AIDA process in Task Manager."),
            w!("AIDA"),
            MB_OK | MB_ICONWARNING,
        );
    }
}

fn window_process(hwnd: HWND) -> u32 {
    let mut process_id = 0;
    unsafe { GetWindowThreadProcessId(hwnd, Some(&mut process_id)) };
    process_id
}

fn find_main_window(mut accept: impl FnMut(HWND) -> bool) -> Option<HWND> {
    struct Search<'a> {
        accept: &'a mut dyn FnMut(HWND) -> bool,
        found: Option<HWND>,
    }
    unsafe extern "system" fn visit(hwnd: HWND, state: LPARAM) -> windows::core::BOOL {
        let search = &mut *(state.0 as *mut Search);
        let mut class = [0u16; 64];
        let length = GetClassNameW(hwnd, &mut class) as usize;
        if String::from_utf16_lossy(&class[..length]) == MAIN_WINDOW_CLASS && (search.accept)(hwnd) {
            search.found = Some(hwnd);
            return false.into();
        }
        true.into()
    }
    let mut search = Search { accept: &mut accept, found: None };
    unsafe {
        let _ = EnumWindows(Some(visit), LPARAM(&mut search as *mut Search as isize));
    }
    search.found
}

#[cfg(test)]
mod tests {
    use super::{acquire, instance_key, Startup};
    use crate::workspace_store::{resolve_app_data_dir, APP_IDENTIFIER};
    use std::{fs, path::Path};

    fn key_of(spelling: &Path) -> u64 {
        instance_key(&resolve_app_data_dir(Some(spelling.as_os_str().to_owned())).unwrap())
    }

    /// LIFE-02: 키는 경로를 쓴 방식이 아니라 실제 폴더를 따른다.
    #[test]
    fn spellings_of_one_folder_share_a_key_and_other_folders_do_not() {
        let root = std::env::temp_dir().join(format!("aida-instance-key-{}", uuid::Uuid::new_v4()));
        let profile = root.join("Profile");
        fs::create_dir_all(&profile).unwrap();
        let base = key_of(&profile);
        assert_eq!(base, key_of(&root.join(".").join("Profile")), "a `.` segment is the same folder");
        assert_eq!(base, key_of(&root.join("other").join("..").join("Profile")), "a `..` segment is the same folder");
        assert_eq!(base, key_of(Path::new(&profile.to_string_lossy().to_uppercase())), "letter case is the same folder");
        assert_ne!(base, key_of(&root.join("Other")), "a different folder has its own key");
        assert_eq!(base & 1, 1, "keys are never zero");
        let _ = fs::remove_dir_all(root);
    }

    /// LIFE-02: override 없음과 기본 폴더에 대한 명시적 경로는 같은 폴더와 같은 키로 풀린다.
    #[test]
    fn the_default_folder_has_one_key_with_or_without_the_override() {
        let default_folder = resolve_app_data_dir(None).unwrap();
        assert!(default_folder.ends_with(APP_IDENTIFIER));
        let spelled = default_folder.to_string_lossy().to_uppercase() + "\\.";
        assert_eq!(
            instance_key(&default_folder),
            instance_key(&resolve_app_data_dir(Some(spelled.into())).unwrap())
        );
    }

    /// 기본 폴더 이름은 Tauri 식별자로 유지해야 한다. 아니면 기존 데이터가 남겨진다.
    #[test]
    fn the_identifier_matches_tauri_config() {
        let config: serde_json::Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        assert_eq!(config["identifier"], APP_IDENTIFIER);
    }

    #[test]
    fn a_second_holder_of_the_same_folder_is_refused_until_the_first_ends() {
        let key = instance_key(Path::new(&format!("aida-single-instance-test-{}", uuid::Uuid::new_v4())));
        let first = match acquire(key).unwrap() {
            Startup::First(guard) => guard,
            Startup::AlreadyRunning => panic!("a fresh key must be free"),
        };
        assert!(matches!(acquire(key).unwrap(), Startup::AlreadyRunning));
        let other_folder = instance_key(Path::new(&format!("aida-single-instance-other-{}", uuid::Uuid::new_v4())));
        assert!(matches!(acquire(other_folder).unwrap(), Startup::First(_)), "another folder is independent");
        drop(first);
        assert!(matches!(acquire(key).unwrap(), Startup::First(_)), "the folder is free again once the first holder ends");
    }
}
