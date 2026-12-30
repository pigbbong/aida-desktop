mod analysis_group;
#[cfg(target_os = "windows")]
mod chatgpt;
#[cfg(target_os = "windows")]
mod cloud;
mod commands;
mod contracts;

#[cfg(target_os = "windows")]
mod credentials;
mod dashboard_refresh;
pub mod data_source;
#[cfg(target_os = "windows")]
pub mod odbc;
pub mod queryable;
mod save_dialog;
mod sidecar;
#[cfg(target_os = "windows")]
mod single_instance;
mod startup;
pub(crate) mod workspace_store;

pub use contracts::*;
pub use workspace_store::{saved_copies, AppDatabase, DashboardTileRefreshTarget};

use data_source::RelationalMetadata;
use sidecar::{AnalysisCancellationRegistry, SidecarHealth};
use std::{env, fs, io::Read, path::Path};
use tauri::{AppHandle, Manager};

/// 이름 없이 만든 채팅의 제목. 첫 답이 저장되면 그 메시지로 제목을 바꾼다(`AppDatabase::untitled_chat`).
const DEFAULT_TAB_TITLE: &str = "New Chat";
const DEFAULT_THEME: &str = "dark";
const DEFAULT_LOCALE: &str = "en";

fn relational_capabilities() -> Vec<String> {
    vec![
        "FILTER".to_string(),
        "PROJECT".to_string(),
        "AGGREGATE".to_string(),
        "GROUP_BY".to_string(),
        "JOIN".to_string(),
        "TIME_FILTER".to_string(),
        "SQL_QUERY".to_string(),
    ]
}

fn relational_table_display_name(metadata: &RelationalMetadata) -> String {
    [&metadata.catalog, &metadata.schema, &metadata.table]
        .into_iter()
        .filter(|part| !part.is_empty())
        .cloned()
        .collect::<Vec<_>>()
        .join(".")
}

fn is_sqlite_database_file(path: &Path) -> bool {
    let has_sqlite_extension = path
        .extension()
        .and_then(|extension| extension.to_str())
        .map(|extension| {
            matches!(
                extension.to_ascii_lowercase().as_str(),
                "sqlite" | "sqlite3" | "db" | "db3"
            )
        })
        .unwrap_or(false);

    if has_sqlite_extension {
        return true;
    }

    let mut header = [0_u8; 16];
    fs::File::open(path)
        .and_then(|mut file| file.read_exact(&mut header))
        .is_ok()
        && header == *b"SQLite format 3\0"
}

#[tauri::command]
fn pick_local_data_source_file() -> Result<Option<String>, String> {
    #[cfg(target_os = "windows")]
    {
        return std::thread::spawn(|| {
            open_windows_file_dialog(
                "Supported data files",
                "*.csv;*.tsv;*.json;*.jsonl;*.ndjson;*.log;*.access;*.parquet;*.sqlite;*.sqlite3;*.db;*.db3",
                "Select a local data file or SQLite database",
            )
        })
        .join()
        .map_err(|_| "The Windows file picker closed unexpectedly.".to_string())?;
    }

    #[cfg(not(target_os = "windows"))]
    Err("The native file picker is currently available on Windows only.".to_string())
}

/// Google Cloud 서비스 계정 키 파일(JSON)을 사용자가 고르게 한다. 경로만 돌려주고 내용은 연결할 때 desktop이 읽는다.
#[tauri::command]
fn pick_cloud_key_file() -> Result<Option<String>, String> {
    #[cfg(target_os = "windows")]
    {
        return std::thread::spawn(|| {
            open_windows_file_dialog("Service account key", "*.json", "Select the service account key file")
        })
        .join()
        .map_err(|_| "The Windows file picker closed unexpectedly.".to_string())?;
    }

    #[cfg(not(target_os = "windows"))]
    Err("The native file picker is currently available on Windows only.".to_string())
}

/// 데이터베이스 관리자가 준 CA 인증서 파일을 사용자가 고르게 한다.
#[tauri::command]
fn pick_certificate_file() -> Result<Option<String>, String> {
    #[cfg(target_os = "windows")]
    {
        return std::thread::spawn(|| {
            open_windows_file_dialog("Certificate files", "*.crt;*.pem;*.cer", "Select the CA certificate file")
        })
        .join()
        .map_err(|_| "The Windows file picker closed unexpectedly.".to_string())?;
    }

    #[cfg(not(target_os = "windows"))]
    Err("The native file picker is currently available on Windows only.".to_string())
}

#[cfg(target_os = "windows")]
fn open_windows_file_dialog(
    supported_label: &str,
    supported_patterns: &str,
    title: &str,
) -> Result<Option<String>, String> {
    use windows::{
        core::{HRESULT, PCWSTR},
        Win32::{
            Foundation::ERROR_CANCELLED,
            System::Com::{
                CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize,
                CLSCTX_INPROC_SERVER, COINIT_APARTMENTTHREADED,
            },
            UI::Shell::{
                Common::COMDLG_FILTERSPEC, FileOpenDialog, IFileOpenDialog, FOS_FILEMUSTEXIST,
                FOS_FORCEFILESYSTEM, FOS_PATHMUSTEXIST, SIGDN_FILESYSPATH,
            },
        },
    };

    unsafe {
        CoInitializeEx(None, COINIT_APARTMENTTHREADED)
            .ok()
            .map_err(|error| format!("Unable to initialize the Windows file picker: {error}"))?;

        let result = (|| -> Result<Option<String>, String> {
            let dialog: IFileOpenDialog =
                CoCreateInstance(&FileOpenDialog, None, CLSCTX_INPROC_SERVER).map_err(|error| {
                    format!("Unable to create the Windows file picker: {error}")
                })?;

            let supported_label: Vec<u16> = format!("{supported_label}\0").encode_utf16().collect();
            let supported_patterns: Vec<u16> =
                format!("{supported_patterns}\0").encode_utf16().collect();
            let all_files_label: Vec<u16> = "All files\0".encode_utf16().collect();
            let all_files_patterns: Vec<u16> = "*.*\0".encode_utf16().collect();
            let title: Vec<u16> = format!("{title}\0").encode_utf16().collect();
            let filters = [
                COMDLG_FILTERSPEC {
                    pszName: PCWSTR(supported_label.as_ptr()),
                    pszSpec: PCWSTR(supported_patterns.as_ptr()),
                },
                COMDLG_FILTERSPEC {
                    pszName: PCWSTR(all_files_label.as_ptr()),
                    pszSpec: PCWSTR(all_files_patterns.as_ptr()),
                },
            ];
            dialog
                .SetFileTypes(&filters)
                .map_err(|error| format!("Unable to configure the Windows file picker: {error}"))?;
            dialog
                .SetFileTypeIndex(1)
                .map_err(|error| format!("Unable to configure the Windows file picker: {error}"))?;
            dialog
                .SetTitle(PCWSTR(title.as_ptr()))
                .map_err(|error| format!("Unable to configure the Windows file picker: {error}"))?;
            let options = dialog
                .GetOptions()
                .map_err(|error| format!("Unable to configure the Windows file picker: {error}"))?;
            dialog
                .SetOptions(options | FOS_FILEMUSTEXIST | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST)
                .map_err(|error| format!("Unable to configure the Windows file picker: {error}"))?;

            match dialog.Show(None) {
                Ok(()) => {}
                Err(error) if error.code() == HRESULT::from_win32(ERROR_CANCELLED.0) => {
                    return Ok(None);
                }
                Err(error) => {
                    return Err(format!("Unable to open the Windows file picker: {error}"));
                }
            }

            let selected_item = dialog
                .GetResult()
                .map_err(|error| format!("Unable to read the selected file: {error}"))?;
            let selected_path = selected_item
                .GetDisplayName(SIGDN_FILESYSPATH)
                .map_err(|error| format!("Unable to read the selected file path: {error}"))?;
            let selected_path_text = selected_path.to_string();
            CoTaskMemFree(Some(selected_path.0.cast()));

            selected_path_text
                .map(Some)
                .map_err(|_| "The Windows file picker returned an invalid path.".to_string())
        })();

        CoUninitialize();
        result
    }
}

/// 주 창이 사라지면 프로세스를 끝낸다. 보통 경로는 `exit(0)`이다. event loop가 더 이상
/// 그것을 처리할 수 없으면(예: 외부 도구가 tao의 내부 메시지 창을 먼저 닫음)
/// 짧은 유예 시간 뒤에 프로세스를 끝낸다.
fn exit_after_main_window(app: &AppHandle) {
    // 3초 한도가 창이 없어진 때부터 세어지도록 먼저 시작한다.
    std::thread::spawn(|| {
        std::thread::sleep(std::time::Duration::from_secs(3));
        std::process::exit(0);
    });
    sidecar::stop_all_sidecars();
    app.exit(0);
}

#[tauri::command]
async fn sidecar_health(app: AppHandle) -> Result<SidecarHealth, String> {
    sidecar::health(app).await
}

pub fn run() {
    // 한 번만 정한다: 데이터베이스와 단일 인스턴스 lock이 같은 폴더를 쓴다.
    let data_dir = workspace_store::resolve_app_data_dir(env::var_os("AIDA_APP_DATA_DIR"));
    #[cfg(target_os = "windows")]
    let instance_key = data_dir.as_deref().map(single_instance::instance_key).unwrap_or(0);
    // 같은 데이터 폴더로 두 번째 실행하면 대신 실행 중인 창으로 넘긴다.
    #[cfg(target_os = "windows")]
    let _instance = match data_dir.as_ref().map(|_| single_instance::acquire(instance_key)) {
        Ok(Ok(single_instance::Startup::First(guard))) => Some(guard),
        Ok(Ok(single_instance::Startup::AlreadyRunning)) => {
            if !single_instance::focus_running_instance(instance_key) {
                single_instance::report_unresponsive_instance();
            }
            return;
        }
        // lock이 없어도 AIDA는 시작한다. 중복 실행 보호만 잃는다.
        // 정할 수 없는 폴더는 아래 setup이 보고한다.
        Ok(Err(_)) | Err(_) => None,
    };

    tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .setup(move |app| {
            app.manage(AnalysisCancellationRegistry::default());
            app.manage(commands::MetadataDraftRunner::default());
            #[cfg(target_os = "windows")]
            app.manage(chatgpt::ChatgptSession::default());
            // 저장 파일을 열지 못해도 앱은 뜬다: 화면이 `startup_state`를 보고 복구 화면을 보인다.
            app.manage(startup::Startup::new(data_dir.clone()));
            app.state::<startup::Startup>().open(app.handle())?;
            #[cfg(target_os = "windows")]
            single_instance::mark_main_window(instance_key);
            Ok(())
        })
        .on_window_event(move |window, event| {
            // setup 중에는 창이 아직 없을 수 있으므로 첫 event에서 표시한다.
            #[cfg(target_os = "windows")]
            single_instance::mark_main_window(instance_key);
            if matches!(event, tauri::WindowEvent::Destroyed) && window.label() == "main" {
                exit_after_main_window(window.app_handle());
            }
        })
        .invoke_handler(tauri::generate_handler![
            startup::startup_state,
            startup::retry_startup,
            startup::restore_saved_copy,
            startup::start_empty,
            commands::bootstrap_state,
            commands::source_relationships,
            commands::create_workspace,
            commands::select_workspace,
            commands::rename_workspace,
            commands::delete_workspace,
            pick_local_data_source_file,
            pick_certificate_file,
            pick_cloud_key_file,
            commands::add_local_data_source,
            commands::add_remote_data_source,
            commands::configured_odbc_data_sources,
            commands::add_odbc_data_source,
            #[cfg(target_os = "windows")]
            commands::test_direct_database_connection,
            #[cfg(target_os = "windows")]
            commands::discover_direct_database_sources,
            #[cfg(target_os = "windows")]
            commands::add_direct_database_sources,
            #[cfg(target_os = "windows")]
            commands::test_nosql_connection,
            #[cfg(target_os = "windows")]
            commands::discover_nosql_collections,
            #[cfg(target_os = "windows")]
            commands::add_nosql_sources,
            #[cfg(target_os = "windows")]
            commands::detect_local_cloud_login,
            #[cfg(target_os = "windows")]
            commands::check_cloud_account,
            #[cfg(target_os = "windows")]
            commands::discover_cloud_sources,
            #[cfg(target_os = "windows")]
            commands::add_cloud_sources,
            #[cfg(target_os = "windows")]
            commands::save_cloud_account,
            #[cfg(target_os = "windows")]
            commands::replace_cloud_account_key,
            #[cfg(target_os = "windows")]
            commands::remove_cloud_account,
            commands::select_data_source,
            commands::metadata_cache_status,
            commands::refresh_source_metadata,
            commands::update_text_import_settings,
            commands::data_preview,
            commands::search_event_log,
            commands::update_column_metadata,
            commands::set_column_reference,
            commands::accept_metadata_drafts,
            commands::source_code_maps,
            commands::set_code_map_decision,
            commands::check_source_changes,
            commands::update_source_note,
            commands::set_note_definition_confirmed,
            commands::save_schema_profile,
            commands::apply_schema_profile,
            commands::schema_profile_compatibility,
            commands::apply_schema_profile_bindings,
            commands::update_global_metadata_settings,
            commands::global_metadata_profile_compatibility,
            commands::apply_global_metadata_profile,
            commands::save_global_metadata_profile,
            commands::save_log_parser_profile,
            commands::apply_log_parser_profile,
            commands::remove_data_source,
            commands::set_analysis_run_confirmed,
            commands::create_tab,
            commands::select_tab,
            commands::close_tab,
            commands::rename_tab,
            commands::reorder_tabs,
            commands::update_tab_state,
            commands::rename_project_dashboard,
            commands::delete_project_dashboard,
            commands::project_charts,
            commands::add_analysis_runs_to_dashboard,
            commands::remove_dashboard_tile,
            commands::arrange_dashboard_tiles,
            commands::rename_dashboard_tile,
            commands::update_dashboard_tile_chart_looks,
            commands::preview_dashboard_metric,
            commands::estimate_dashboard_metric,
            commands::add_dashboard_metric,
            commands::update_dashboard_tile_metric,
            commands::project_dashboard_snapshots,
            commands::project_dashboard_snapshot,
            commands::refresh_project_dashboard,
            commands::save_chart_image,
            commands::open_chart_image_folder,
            commands::run_analysis,
            commands::cancel_analysis,
            commands::analysis_result_page,
            commands::update_preferences,
            commands::chart_style_settings,
            commands::save_chart_style_settings,
            commands::update_analysis_run_chart_looks,
            commands::save_llm_api_key,
            commands::delete_llm_api_key,
            commands::select_llm_model,
            commands::select_llm_provider,
            commands::select_llm_auth_method,
            commands::verify_llm_connection,
            #[cfg(target_os = "windows")]
            commands::begin_chatgpt_sign_in,
            #[cfg(target_os = "windows")]
            commands::finish_chatgpt_sign_in,
            #[cfg(target_os = "windows")]
            commands::cancel_chatgpt_sign_in,
            #[cfg(target_os = "windows")]
            commands::sign_out_chatgpt,
            #[cfg(target_os = "windows")]
            commands::verify_chatgpt_connection,
            commands::select_chatgpt_model,
            #[cfg(target_os = "windows")]
            commands::open_chatgpt_usage,
            commands::update_sidebar_sections,
            commands::update_result_display,
            commands::update_user_time_zone,
            commands::update_metadata_ai_draft,
            sidecar_health
        ])
        .run(tauri::generate_context!())
        .expect("error while running AIDA desktop application");
}
