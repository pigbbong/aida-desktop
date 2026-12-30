//! 차트 이미지 내보내기를 위한 Windows 기본 "다른 이름으로 저장" 대화상자.
use std::path::{Path, PathBuf};

/// PNG를 어디에 저장할지 사용자에게 묻는다. `default_directory`에서
/// `default_file_name`으로 시작하며, 사용자가 취소하면 `None`을 돌려준다.
#[cfg(target_os = "windows")]
pub(crate) fn pick_png_save_path(
    default_directory: &Path,
    default_file_name: &str,
    title: &str,
) -> Result<Option<PathBuf>, String> {
    use windows::{
        core::{HRESULT, PCWSTR},
        Win32::{
            Foundation::ERROR_CANCELLED,
            System::Com::{
                CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_INPROC_SERVER,
                COINIT_APARTMENTTHREADED,
            },
            UI::Shell::{
                Common::COMDLG_FILTERSPEC, FileSaveDialog, IFileSaveDialog, IShellItem,
                SHCreateItemFromParsingName, FOS_FORCEFILESYSTEM, FOS_OVERWRITEPROMPT, FOS_PATHMUSTEXIST,
                FOS_STRICTFILETYPES, SIGDN_FILESYSPATH,
            },
        },
    };

    let wide = |value: &str| -> Vec<u16> { format!("{value}\0").encode_utf16().collect() };
    unsafe {
        CoInitializeEx(None, COINIT_APARTMENTTHREADED)
            .ok()
            .map_err(|error| format!("Unable to initialize the Windows save dialog: {error}"))?;
        let result = (|| -> Result<Option<PathBuf>, String> {
            let configure = |error: windows::core::Error| format!("Unable to configure the Windows save dialog: {error}");
            let dialog: IFileSaveDialog = CoCreateInstance(&FileSaveDialog, None, CLSCTX_INPROC_SERVER)
                .map_err(|error| format!("Unable to create the Windows save dialog: {error}"))?;
            let png_label = wide("PNG image");
            let png_pattern = wide("*.png");
            dialog
                .SetFileTypes(&[COMDLG_FILTERSPEC { pszName: PCWSTR(png_label.as_ptr()), pszSpec: PCWSTR(png_pattern.as_ptr()) }])
                .map_err(configure)?;
            let extension = wide("png");
            dialog.SetDefaultExtension(PCWSTR(extension.as_ptr())).map_err(configure)?;
            let title = wide(title);
            dialog.SetTitle(PCWSTR(title.as_ptr())).map_err(configure)?;
            let file_name = wide(default_file_name);
            dialog.SetFileName(PCWSTR(file_name.as_ptr())).map_err(configure)?;
            let folder = wide(&default_directory.to_string_lossy());
            if let Ok(item) = SHCreateItemFromParsingName::<_, _, IShellItem>(PCWSTR(folder.as_ptr()), None) {
                let _ = dialog.SetFolder(&item);
            }
            // 엄격한 파일 형식 때문에 대화상자 자체가 .png 이름으로 정하므로,
            // 덮어쓰기 확인은 실제로 쓸 파일에 대한 것이다.
            let options = dialog.GetOptions().map_err(configure)?;
            dialog
                .SetOptions(options | FOS_OVERWRITEPROMPT | FOS_STRICTFILETYPES | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST)
                .map_err(configure)?;
            match dialog.Show(None) {
                Ok(()) => {}
                Err(error) if error.code() == HRESULT::from_win32(ERROR_CANCELLED.0) => return Ok(None),
                Err(error) => return Err(format!("Unable to open the Windows save dialog: {error}")),
            }
            let item = dialog.GetResult().map_err(|error| format!("Unable to read the chosen file: {error}"))?;
            let path = item
                .GetDisplayName(SIGDN_FILESYSPATH)
                .map_err(|error| format!("Unable to read the chosen file path: {error}"))?;
            let text = path.to_string();
            CoTaskMemFree(Some(path.0.cast()));
            text.map(|text| Some(PathBuf::from(text)))
                .map_err(|_| "The Windows save dialog returned an invalid path.".to_string())
        })();
        CoUninitialize();
        result
    }
}

#[cfg(not(target_os = "windows"))]
pub(crate) fn pick_png_save_path(
    _default_directory: &Path,
    _default_file_name: &str,
    _title: &str,
) -> Result<Option<PathBuf>, String> {
    Err("The native save dialog is currently available on Windows only.".to_string())
}
