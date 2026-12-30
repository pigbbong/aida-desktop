use parquet::{
    file::reader::{FileReader, SerializedFileReader},
    record::Field as ParquetField,
    schema::types::Type as ParquetType,
};
use serde_json::Value;
use std::{
    fs,
    io::{BufRead, BufReader},
    path::Path,
};

use super::{
    decode_text, event_log, local_file_io_error, split_delimited, DataPreview,
    DataPreviewPresentation, DataSource, EventQuery, EventQueryResult, SourceField,
    SourceReference, TextEncoding, MAX_JSON_PREVIEW_BYTES, MAX_PREVIEW_ROWS,
    MAX_UTF16_PREVIEW_BYTES,
};

pub fn preview_source_page(source: &DataSource, page: u64) -> Result<DataPreview, String> {
    let SourceReference::LocalFile { path, .. } = &source.source_reference else {
        return Err("Preview is not available for a remote Data Source reference yet.".to_string());
    };
    let path = Path::new(path);
    match source.format.as_str() {
        "CSV" | "TSV" => preview_delimited(
            source,
            path,
            if source.format == "TSV" { '\t' } else { ',' },
            page,
        ),
        "JSON" => preview_json(source, path, page),
        "JSONL" => preview_json_lines(source, path, page),
        "ACCESS_LOG" => event_log::preview_access_log(source, path),
        "PARQUET" => preview_parquet(source, path, page),
        _ => Err("Preview is not available for this Data Source format.".to_string()),
    }
}

pub fn search_local_event_source(
    source: &DataSource,
    query: &EventQuery,
) -> Result<EventQueryResult, String> {
    if source.modality != "EVENT_LOG" {
        return Err(
            "Bounded event search is available only for Event Log Data Sources.".to_string(),
        );
    }
    let SourceReference::LocalFile { path, .. } = &source.source_reference else {
        return Err("This Event Log is not backed by a local file.".to_string());
    };
    event_log::search_local(source, Path::new(path), query)
}

fn preview_parquet(source: &DataSource, path: &Path, page: u64) -> Result<DataPreview, String> {
    let reader = parquet_reader(path)?;
    let (columns, row_estimate) = parquet_metadata(&reader)?;
    let start_row = page.checked_mul(MAX_PREVIEW_ROWS as u64).ok_or_else(|| {
        "The requested Parquet preview page is outside the supported range.".to_string()
    })?;
    let start_index = usize::try_from(start_row).map_err(|_| {
        "The requested Parquet preview page is outside the supported range.".to_string()
    })?;
    let rows = if start_row >= row_estimate {
        Vec::new()
    } else {
        reader
            .get_row_iter(None)
            .map_err(|_| "The local Parquet file could not be decoded for preview.".to_string())?
            .skip(start_index)
            .take(MAX_PREVIEW_ROWS)
            .map(|row| {
                let row = row.map_err(|_| {
                    "The local Parquet file contains an unreadable row.".to_string()
                })?;
                Ok(row
                    .get_column_iter()
                    .map(|(_, value)| parquet_value_text(value))
                    .collect())
            })
            .collect::<Result<Vec<Vec<String>>, String>>()?
    };

    Ok(DataPreview {
        source_id: source.id.clone(),
        presentation: DataPreviewPresentation::Table,
        page,
        page_size: MAX_PREVIEW_ROWS as u64,
        columns,
        truncated: row_estimate > start_row.saturating_add(rows.len() as u64),
        rows,
        row_estimate: Some(row_estimate),
        note: None,
    })
}

pub(super) fn parquet_reader(path: &Path) -> Result<SerializedFileReader<fs::File>, String> {
    let file = fs::File::open(path).map_err(|error| local_file_io_error(error, "opened"))?;
    SerializedFileReader::new(file).map_err(|_| {
        "The local Parquet file is malformed or uses unsupported features.".to_string()
    })
}

pub(super) fn parquet_metadata(
    reader: &SerializedFileReader<fs::File>,
) -> Result<(Vec<SourceField>, u64), String> {
    let metadata = reader.metadata().file_metadata();
    let row_estimate = u64::try_from(metadata.num_rows())
        .map_err(|_| "The local Parquet file contains an invalid row count.".to_string())?;
    let fields = metadata
        .schema()
        .get_fields()
        .iter()
        .map(|field| SourceField {
            name: field.name().to_string(),
            data_type: parquet_field_data_type(field),
        })
        .collect();
    Ok((fields, row_estimate))
}

fn parquet_field_data_type(field: &ParquetType) -> String {
    match field {
        ParquetType::PrimitiveType { .. } => field
            .get_basic_info()
            .logical_type_ref()
            .map(|logical_type| format!("{logical_type:?}").to_ascii_uppercase())
            .unwrap_or_else(|| format!("{:?}", field.get_physical_type())),
        ParquetType::GroupType { .. } => "STRUCT".to_string(),
    }
}

fn parquet_value_text(value: &ParquetField) -> String {
    match value {
        ParquetField::Null => String::new(),
        ParquetField::Str(value) => value.clone(),
        _ => value.to_string(),
    }
}

fn preview_delimited(
    source: &DataSource,
    path: &Path,
    delimiter: char,
    page: u64,
) -> Result<DataPreview, String> {
    if matches!(
        source
            .text_import
            .as_ref()
            .map(|settings| &settings.resolved_encoding),
        Some(TextEncoding::Utf16Le | TextEncoding::Utf16Be)
    ) {
        return preview_utf16_delimited(source, path, delimiter, page);
    }
    let file =
        fs::File::open(path).map_err(|error| local_file_io_error(error, "opened for preview"))?;
    let mut reader = BufReader::new(file);
    let encoding = source
        .text_import
        .as_ref()
        .map(|settings| &settings.resolved_encoding)
        .ok_or_else(|| {
            "This delimited Data Source has no resolved text encoding. Refresh its metadata."
                .to_string()
        })?;
    let mut bytes = Vec::new();
    let header = read_delimited_line(&mut reader, &mut bytes, encoding)?
        .ok_or_else(|| "The local file has no header row.".to_string())?;
    let expected_columns = split_delimited(header.trim_start_matches('\u{feff}'), delimiter)
        .ok_or_else(|| "The local file has an invalid header row.".to_string())?
        .len();
    let mut rows = Vec::new();
    let mut row_count = 0_u64;
    let start_row = page.saturating_mul(MAX_PREVIEW_ROWS as u64);
    while let Some(line) = read_delimited_line(&mut reader, &mut bytes, encoding)? {
        if line.trim().is_empty() {
            continue;
        }
        let values = split_delimited(&line, delimiter)
            .filter(|values| values.len() == expected_columns)
            .ok_or_else(|| "The local file contains an inconsistent delimited row.".to_string())?;
        if row_count >= start_row && rows.len() < MAX_PREVIEW_ROWS {
            rows.push(values);
        }
        row_count += 1;
    }
    Ok(DataPreview {
        source_id: source.id.clone(),
        presentation: if source.modality == "EVENT_LOG" {
            DataPreviewPresentation::EventStream
        } else {
            DataPreviewPresentation::Table
        },
        page,
        page_size: MAX_PREVIEW_ROWS as u64,
        columns: source.schema.fields.clone(),
        truncated: row_count > start_row.saturating_add(rows.len() as u64),
        rows,
        row_estimate: Some(row_count),
        note: None,
    })
}

/// UTF-16 줄바꿈 바이트는 `read_until(b'\n')`으로 안전하게 읽을 수 없다.
/// 이 전용 경로는 메모리를 제한한다. 미리 보기가 너무 크면 분석 실행기는 여전히
/// 원본 파일을 DuckDB로 흘려 읽을 수 있다.
fn preview_utf16_delimited(
    source: &DataSource,
    path: &Path,
    delimiter: char,
    page: u64,
) -> Result<DataPreview, String> {
    let metadata =
        fs::metadata(path).map_err(|error| local_file_io_error(error, "inspected for preview"))?;
    if metadata.len() > MAX_UTF16_PREVIEW_BYTES {
        return Err(
            "UTF-16 preview is limited to files up to 8 MB; run an analysis for larger datasets."
                .to_string(),
        );
    }
    let bytes = fs::read(path).map_err(|error| local_file_io_error(error, "read for preview"))?;
    let encoding = &source
        .text_import
        .as_ref()
        .expect("UTF-16 preview requires text import settings")
        .resolved_encoding;
    let text = decode_text(&bytes, encoding)?;
    let mut lines = text.lines().map(str::trim).filter(|line| !line.is_empty());
    let header = lines
        .next()
        .ok_or_else(|| "The local file has no header row.".to_string())?;
    let expected_columns = split_delimited(header.trim_start_matches('\u{feff}'), delimiter)
        .ok_or_else(|| "The local file has an invalid header row.".to_string())?
        .len();
    let start_row = page.saturating_mul(MAX_PREVIEW_ROWS as u64);
    let mut rows = Vec::new();
    let mut row_count = 0_u64;
    for line in lines {
        let values = split_delimited(line, delimiter)
            .filter(|values| values.len() == expected_columns)
            .ok_or_else(|| "The local file contains an inconsistent delimited row.".to_string())?;
        if row_count >= start_row && rows.len() < MAX_PREVIEW_ROWS {
            rows.push(values);
        }
        row_count += 1;
    }
    Ok(DataPreview {
        source_id: source.id.clone(),
        presentation: DataPreviewPresentation::Table,
        page,
        page_size: MAX_PREVIEW_ROWS as u64,
        columns: source.schema.fields.clone(),
        truncated: row_count > start_row.saturating_add(rows.len() as u64),
        rows,
        row_estimate: Some(row_count),
        note: None,
    })
}

fn read_delimited_line(
    reader: &mut BufReader<fs::File>,
    bytes: &mut Vec<u8>,
    encoding: &TextEncoding,
) -> Result<Option<String>, String> {
    bytes.clear();
    let read = reader
        .read_until(b'\n', bytes)
        .map_err(|error| local_file_io_error(error, "read for preview"))?;
    if read == 0 {
        return Ok(None);
    }
    decode_text(bytes, encoding).map(|text| Some(text.into_owned()))
}

fn preview_json(source: &DataSource, path: &Path, page: u64) -> Result<DataPreview, String> {
    let metadata = fs::metadata(path)
        .map_err(|_| "The local JSON file could not be inspected.".to_string())?;
    if metadata.len() > MAX_JSON_PREVIEW_BYTES {
        return Err("JSON preview is limited to the first 8 MB; use JSON Lines for larger record collections.".to_string());
    }
    let text = fs::read_to_string(path)
        .map_err(|_| "The local JSON file could not be read for preview.".to_string())?;
    let value: Value = serde_json::from_str(text.trim_start_matches('\u{feff}'))
        .map_err(|_| "The local JSON file is malformed.".to_string())?;
    let records = match value {
        Value::Array(records) => records,
        Value::Object(record) => vec![Value::Object(record)],
        _ => return Err("JSON preview requires an object or array document.".to_string()),
    };
    let row_estimate = records.len() as u64;
    let presentation = json_preview_presentation(&records);
    let start_row = page.saturating_mul(MAX_PREVIEW_ROWS as u64) as usize;
    let rows = records
        .iter()
        .skip(start_row)
        .take(MAX_PREVIEW_ROWS)
        .map(|record| json_row(record, &source.schema.fields))
        .collect::<Result<Vec<_>, _>>()?;
    Ok(DataPreview {
        source_id: source.id.clone(),
        presentation,
        page,
        page_size: MAX_PREVIEW_ROWS as u64,
        columns: source.schema.fields.clone(),
        truncated: row_estimate
            > page
                .saturating_mul(MAX_PREVIEW_ROWS as u64)
                .saturating_add(rows.len() as u64),
        rows,
        row_estimate: Some(row_estimate),
        note: None,
    })
}

fn preview_json_lines(source: &DataSource, path: &Path, page: u64) -> Result<DataPreview, String> {
    if source.modality == "EVENT_LOG" {
        return event_log::preview(source, path);
    }

    let file =
        fs::File::open(path).map_err(|error| local_file_io_error(error, "opened for preview"))?;
    let mut rows = Vec::new();
    let mut row_count = 0_u64;
    let mut has_nested_values = false;
    let start_row = page.saturating_mul(MAX_PREVIEW_ROWS as u64);
    for line in BufReader::new(file).lines() {
        let line = line
            .map_err(|_| "The local JSON Lines file could not be read for preview.".to_string())?;
        if line.trim().is_empty() {
            continue;
        }
        let value: Value = serde_json::from_str(line.trim())
            .map_err(|_| "The local JSON Lines file contains a malformed record.".to_string())?;
        has_nested_values |= json_record_has_nested_values(&value);
        if row_count >= start_row && rows.len() < MAX_PREVIEW_ROWS {
            rows.push(json_row(&value, &source.schema.fields)?);
        }
        row_count += 1;
    }
    Ok(DataPreview {
        source_id: source.id.clone(),
        presentation: if has_nested_values {
            DataPreviewPresentation::Records
        } else {
            DataPreviewPresentation::Table
        },
        page,
        page_size: MAX_PREVIEW_ROWS as u64,
        columns: source.schema.fields.clone(),
        truncated: row_count > start_row.saturating_add(rows.len() as u64),
        rows,
        row_estimate: Some(row_count),
        note: None,
    })
}

fn json_preview_presentation(records: &[Value]) -> DataPreviewPresentation {
    if records.iter().any(json_record_has_nested_values) {
        DataPreviewPresentation::Records
    } else {
        DataPreviewPresentation::Table
    }
}

fn json_record_has_nested_values(value: &Value) -> bool {
    value.as_object().is_some_and(|record| {
        record
            .values()
            .any(|value| value.is_array() || value.is_object())
    })
}

pub(super) fn json_row(value: &Value, fields: &[SourceField]) -> Result<Vec<String>, String> {
    if !value.is_object() {
        return Err("JSON record preview requires object records.".to_string());
    }
    Ok(fields
        .iter()
        .map(|field| {
            json_path_value(value, &field.name)
                .map(json_value_text)
                .unwrap_or_default()
        })
        .collect())
}

/// JSON SourceSchema에 저장된 점 경로를 푼다. 이 경로는 기존 문서만
/// 설명하며 그 형태나 값을 바꾸지 않는다.
fn json_path_value<'a>(value: &'a Value, path: &str) -> Option<&'a Value> {
    let object = value.as_object()?;
    if let Some(value) = object.get(path) {
        return Some(value);
    }
    path.split('.')
        .try_fold(value, |current, segment| current.as_object()?.get(segment))
}

fn json_value_text(value: &Value) -> String {
    match value {
        Value::String(value) => value.clone(),
        Value::Null => String::new(),
        _ => value.to_string(),
    }
}
