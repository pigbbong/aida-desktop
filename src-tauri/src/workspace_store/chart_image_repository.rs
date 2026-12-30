//! 차트 이미지 내보내기. 프론트엔드가 차트를 PNG로 렌더링하고, 데스크톱
//! 경계가 바이트를 검증한 뒤 분석이 돈 채팅의 차트 폴더(기본) 또는
//! 사용자가 고른 경로에 쓴다.
use crate::SavedChartImage;
use std::{
    fs::{self, OpenOptions},
    io::Write,
    path::{Path, PathBuf},
};

use rusqlite::OptionalExtension;

use super::{dashboard_repository::validated_component, AppDatabase};

const PNG_SIGNATURE: [u8; 8] = [0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A];
/// 내보내는 차트 이미지 하나의 상한.
pub const MAX_CHART_IMAGE_BYTES: usize = 16 * 1024 * 1024;
const MAX_FILE_STEM_CHARS: usize = 60;
const MAX_NAME_ATTEMPTS: u32 = 1000;

impl AppDatabase {
    /// `run_id`를 만든 채팅의 `projects/<project>/sessions/<chat>/charts`.
    /// 그래서 채팅을 바꿔도 저장이나 "폴더 열기"가 다른 곳으로 가지 않는다.
    pub fn chart_image_directory(&self, run_id: &str) -> Result<PathBuf, String> {
        let connection = self.lock()?;
        let (workspace_id, tab_id): (String, String) = connection
            .query_row("SELECT workspace_id, tab_id FROM analysis_runs WHERE id = ?1", [run_id], |row| {
                Ok((row.get(0)?, row.get(1)?))
            })
            .optional()
            .map_err(|_| "Unable to load the analysis result.".to_string())?
            .ok_or_else(|| "The analysis result is no longer available.".to_string())?;
        Ok(self
            .legacy_dashboard_root()
            .join(validated_component(&workspace_id)?)
            .join("sessions")
            .join(validated_component(&tab_id)?)
            .join("charts"))
    }

    /// 차트에 제안하는 기본 파일 이름. 예: `revenue-by-city-20261020-140227.png`.
    pub fn chart_image_file_name(&self, title: &str) -> Result<String, String> {
        let connection = self.lock()?;
        let stamp: String = connection
            .query_row("SELECT strftime('%Y%m%d-%H%M%S', 'now', 'localtime')", [], |row| row.get(0))
            .map_err(|_| "Unable to name the chart image.".to_string())?;
        Ok(format!("{}-{stamp}.png", file_stem(title)))
    }

    /// 기존 파일을 덮어쓰지 않고 분석 채팅의 차트 폴더에 저장한다.
    pub fn save_chart_image_to_session(&self, run_id: &str, png: &[u8], title: &str) -> Result<SavedChartImage, String> {
        validate_png(png)?;
        let directory = self.chart_image_directory(run_id)?;
        fs::create_dir_all(&directory).map_err(|_| "Unable to create the chart image folder.".to_string())?;
        let file_name = self.chart_image_file_name(title)?;
        let stem = file_name.trim_end_matches(".png").to_string();
        for attempt in 1..=MAX_NAME_ATTEMPTS {
            let candidate = if attempt == 1 { file_name.clone() } else { format!("{stem}-{attempt}.png") };
            let path = directory.join(&candidate);
            match OpenOptions::new().write(true).create_new(true).open(&path) {
                Ok(mut file) => {
                    if file.write_all(png).is_err() {
                        drop(file);
                        let _ = fs::remove_file(&path);
                        return Err("Unable to write the chart image.".to_string());
                    }
                    return Ok(saved(&path));
                }
                Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(_) => return Err("Unable to write the chart image.".to_string()),
            }
        }
        Err("Unable to find a free file name for the chart image.".to_string())
    }

    /// 사용자가 저장 대화상자에서 확인한 경로에 정확히 저장한다. 여기서
    /// 경로 이름을 바꾸지 않는다: 다른 이름은 사용자에게 묻지 않은 파일을
    /// 대체할 수 있으므로, PNG가 아닌 이름은 대신 거부한다.
    pub fn save_chart_image_to_path(&self, png: &[u8], path: &Path) -> Result<SavedChartImage, String> {
        validate_png(png)?;
        if !path.extension().is_some_and(|extension| extension.eq_ignore_ascii_case("png")) {
            return Err("Chart images can only be saved as .png files.".to_string());
        }
        fs::write(path, png).map_err(|_| "Unable to write the chart image to the chosen location.".to_string())?;
        Ok(saved(path))
    }
}

fn validate_png(png: &[u8]) -> Result<(), String> {
    if png.len() > MAX_CHART_IMAGE_BYTES {
        return Err("The chart image is too large to save.".to_string());
    }
    if png.len() <= PNG_SIGNATURE.len() || png[..PNG_SIGNATURE.len()] != PNG_SIGNATURE {
        return Err("The chart image is not a PNG image.".to_string());
    }
    Ok(())
}

fn saved(path: &Path) -> SavedChartImage {
    SavedChartImage {
        path: path.to_string_lossy().into_owned(),
        file_name: path.file_name().map(|name| name.to_string_lossy().into_owned()).unwrap_or_default(),
    }
}

/// 차트 제목에서 만든 Windows 안전 파일 stem: 모든 문자 체계의
/// 문자와 숫자, 단일 대시, 예약된 장치 이름 없음.
fn file_stem(title: &str) -> String {
    let mut stem = String::new();
    for character in title.trim().chars() {
        if character.is_alphanumeric() {
            stem.extend(character.to_lowercase());
        } else if !stem.ends_with('-') && !stem.is_empty() {
            stem.push('-');
        }
        if stem.chars().count() >= MAX_FILE_STEM_CHARS {
            break;
        }
    }
    let stem = stem.trim_matches('-').to_string();
    let reserved = matches!(
        stem.to_ascii_uppercase().as_str(),
        "CON" | "PRN" | "AUX" | "NUL" | "COM1" | "COM2" | "COM3" | "COM4" | "COM5" | "COM6" | "COM7" | "COM8" | "COM9"
            | "LPT1" | "LPT2" | "LPT3" | "LPT4" | "LPT5" | "LPT6" | "LPT7" | "LPT8" | "LPT9"
    );
    if stem.is_empty() || reserved { "chart".to_string() } else { stem }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn file_stem_keeps_words_of_any_script_and_drops_path_characters() {
        assert_eq!(file_stem("Revenue by city"), "revenue-by-city");
        assert_eq!(file_stem("도시별 매출 / 2026"), "도시별-매출-2026");
        assert_eq!(file_stem("..\\..\\report"), "report");
        assert_eq!(file_stem("CON"), "chart");
        assert_eq!(file_stem("  ***  "), "chart");
    }

    #[test]
    fn non_png_bytes_are_rejected() {
        assert!(validate_png(b"not an image").is_err());
        let mut png = PNG_SIGNATURE.to_vec();
        png.push(0);
        assert!(validate_png(&png).is_ok());
    }
}
