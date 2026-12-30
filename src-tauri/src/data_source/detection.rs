use serde_json::Value;
use std::{
    fs,
    io::{Error, ErrorKind, Read, Seek, SeekFrom},
    path::Path,
};

use super::text_import::{
    auto_encoding_candidates, decode_text, delimited_probe_text, reject_non_delimited_encoding,
    split_delimited,
};
use super::{
    event_log, DataSource, DataSourceUpdateMode, DetectedSource, DetectionEvidence, SourceDetector,
    SourceField, SourceReference, SourceSchema, TextEncoding,
    TextImportSettings, MAX_JSON_PREVIEW_BYTES, MAX_TEXT_PROBE_BYTES,
};

pub fn provider_for_remote_uri(uri: &str) -> Result<&'static str, String> {
    let _ = uri;
    Err("Remote DataSources are not available in this version.".to_string())
}

/// UI에서 켜기 전에 원격 커넥터가 쓰는 provider 중립 계약을 만든다.
pub fn remote_object_data_source(
    id: String,
    workspace_id: String,
    display_name: String,
    uri: String,
    credential_reference_id: Option<String>,
    update_mode: DataSourceUpdateMode,
) -> Result<DataSource, String> {
    let _ = (id, workspace_id, display_name, uri, credential_reference_id, update_mode);
    Err("Remote DataSources are not available in this version.".to_string())
}

pub struct LocalFileDetector;

impl SourceDetector for LocalFileDetector {
    fn detect(&self, path: &Path) -> Result<DetectedSource, String> {
        self.detect_with_text_encoding(path, TextEncoding::Auto)
    }
}

impl LocalFileDetector {
    fn detect_with_text_encoding(
        &self,
        path: &Path,
        requested_encoding: TextEncoding,
    ) -> Result<DetectedSource, String> {
        let metadata =
            fs::metadata(path).map_err(|error| local_file_io_error(error, "inspected"))?;
        if !metadata.is_file() {
            return Err("A local file is required; directories are not supported yet.".to_string());
        }
        if metadata.len() == 0 {
            return Err("The selected local file is empty and cannot be detected.".to_string());
        }

        if has_parquet_magic(path, metadata.len())? {
            reject_non_delimited_encoding(&requested_encoding)?;
            return detected_parquet(path);
        }

        let bytes = read_probe(path)?;
        if let Some(source) = detected_json(path, &bytes)? {
            reject_non_delimited_encoding(&requested_encoding)?;
            return Ok(source);
        }
        if let Some(source) = detected_delimited(path, &bytes, requested_encoding.clone())? {
            return Ok(source);
        }
        if let Some(source) = detected_access_log(path, &bytes) {
            reject_non_delimited_encoding(&requested_encoding)?;
            return Ok(source);
        }

        let extension_hint = path
            .extension()
            .and_then(|value| value.to_str())
            .map(|value| value.to_ascii_lowercase())
            .filter(|value| {
                matches!(
                    value.as_str(),
                    "csv" | "tsv" | "json" | "jsonl" | "ndjson" | "log" | "access" | "parquet"
                )
            });
        let hint = extension_hint
            .map(|value| {
                format!(" The .{value} extension could not be verified by a content probe.")
            })
            .unwrap_or_default();
        Err(format!(
            "Unsupported local file format. Supported formats are CSV, TSV, JSON, JSON Lines, Apache/Nginx access logs, and Parquet.{hint}"
        ))
    }
}

pub fn detect_local_file(path: &Path) -> Result<DetectedSource, String> {
    LocalFileDetector.detect(path)
}

/// 명시적인 사용자 가져오기 설정으로 로컬 소스를 감지한다. 구분자가 있는
/// 로컬 텍스트 형식만 이 설정을 쓰며, 이진 형식은 텍스트 가져오기 설정을
/// 갖지 않는다.
pub fn detect_local_file_with_text_encoding(
    path: &Path,
    requested_encoding: TextEncoding,
) -> Result<DetectedSource, String> {
    LocalFileDetector.detect_with_text_encoding(path, requested_encoding)
}

pub(super) fn local_file_io_error(error: Error, action: &str) -> String {
    let is_windows_sharing_error = matches!(error.raw_os_error(), Some(32 | 33));
    if is_windows_sharing_error || error.kind() == ErrorKind::PermissionDenied {
        return format!(
            "The local file cannot be {action} because it is being used by another application or access is denied. Close the application that has this file open, then try again."
        );
    }
    format!("The local file could not be {action}: {error}")
}

fn read_probe(path: &Path) -> Result<Vec<u8>, String> {
    let file = fs::File::open(path).map_err(|error| local_file_io_error(error, "opened"))?;
    let mut bytes = Vec::with_capacity(MAX_TEXT_PROBE_BYTES);
    file.take(MAX_TEXT_PROBE_BYTES as u64)
        .read_to_end(&mut bytes)
        .map_err(|error| local_file_io_error(error, "inspected"))?;
    Ok(bytes)
}

fn has_parquet_magic(path: &Path, file_len: u64) -> Result<bool, String> {
    if file_len < 8 {
        return Ok(false);
    }
    let mut file = fs::File::open(path).map_err(|error| local_file_io_error(error, "opened"))?;
    let mut first = [0_u8; 4];
    file.read_exact(&mut first)
        .map_err(|error| local_file_io_error(error, "inspected"))?;
    if first != *b"PAR1" {
        return Ok(false);
    }
    file.seek(SeekFrom::End(-4))
        .map_err(|error| local_file_io_error(error, "inspected"))?;
    let mut last = [0_u8; 4];
    file.read_exact(&mut last)
        .map_err(|error| local_file_io_error(error, "inspected"))?;
    Ok(last == *b"PAR1")
}

fn detected_parquet(path: &Path) -> Result<DetectedSource, String> {
    let reader = super::preview::parquet_reader(path)?;
    let (schema_fields, row_count) = super::preview::parquet_metadata(&reader)?;
    Ok(detected_source(
        path,
        "PARQUET",
        "TABULAR",
        SourceSchema {
            document_structure: None,
            structure_kind: "PARQUET".to_string(),
            fields: schema_fields,
        },
        vec![
            "FILTER",
            "PROJECT",
            "AGGREGATE",
            "GROUP_BY",
            "JOIN",
            "TIME_FILTER",
        ],
        "parquet_metadata",
        "parquet_reader",
        &format!("Verified Parquet file metadata and schema; file reports {row_count} rows."),
    ))
}

fn detected_json(path: &Path, bytes: &[u8]) -> Result<Option<DetectedSource>, String> {
    let Some(text) = utf8_probe_text(bytes) else {
        return Ok(None);
    };
    let text = text.trim_start_matches('\u{feff}');
    let ends_with_newline = text.ends_with('\n');
    let text = text.trim();
    if text.is_empty() {
        return Ok(None);
    }
    if !matches!(text.as_bytes().first(), Some(b'{' | b'[')) {
        return Ok(None);
    }
    if let Ok(value) = serde_json::from_str::<Value>(text) {
        return detected_json_document(path, value).map(Some);
    }

    if path
        .extension()
        .and_then(|extension| extension.to_str())
        .is_some_and(|extension| extension.eq_ignore_ascii_case("json"))
    {
        if let Some(value) = read_json_document(path)? {
            return detected_json_document(path, value).map(Some);
        }
    }

    let lines = text
        .lines()
        .filter(|line| !line.trim().is_empty())
        .take(24)
        .collect::<Vec<_>>();
    let mut values = Vec::new();
    for (index, line) in lines.iter().enumerate() {
        let Ok(value) = serde_json::from_str::<Value>(line.trim()) else {
            if index + 1 == lines.len() && !ends_with_newline {
                break;
            }
            return Err(
                "The local JSON Lines file contains a malformed record; each record must be a valid JSON object."
                    .to_string(),
            );
        };
        if !value.is_object() {
            return Err("JSON Lines records must be JSON objects.".to_string());
        }
        values.push(value);
    }
    if values.is_empty() {
        return Ok(None);
    }
    let fields = fields_from_json_records(&values);
    let classification = event_log::classify_fields(&fields);
    let (modality, capabilities, adapter_type, detail, fields, semantic_metadata) = if let Some(
        classification,
    ) =
        classification
    {
        (
                "EVENT_LOG",
                event_log::capabilities(),
                "structured_event_log",
                "Parsed JSON Lines records and structurally identified event fields from a bounded content probe.".to_string(),
                classification.fields.clone(),
                event_log::semantic_metadata(&classification),
            )
    } else {
        (
                "SEMI_STRUCTURED",
                vec!["FILTER", "PROJECT", "SEARCH", "PATTERN_SEARCH"],
                "structured_metadata",
                "Parsed JSON Lines records from a bounded content probe without assigning event meanings. Add column descriptions or apply a Schema Profile to describe this source.".to_string(),
                fields,
                vec!["STRUCTURE_DETECTED".to_string()],
            )
    };
    let mut source = detected_source(
        path,
        "JSONL",
        modality,
        SourceSchema {
            document_structure: None,
            structure_kind: "JSON_LINES".to_string(),
            fields,
        },
        capabilities,
        adapter_type,
        "parser_probe",
        &detail,
    );
    source.semantic_metadata = semantic_metadata;
    Ok(Some(source))
}

fn read_json_document(path: &Path) -> Result<Option<Value>, String> {
    let metadata = fs::metadata(path)
        .map_err(|_| "The local JSON file could not be inspected.".to_string())?;
    if metadata.len() > MAX_JSON_PREVIEW_BYTES {
        return Ok(None);
    }
    let text = fs::read_to_string(path)
        .map_err(|_| "The local JSON file could not be read.".to_string())?;
    Ok(serde_json::from_str(text.trim_start_matches('\u{feff}')).ok())
}

fn detected_json_document(path: &Path, value: Value) -> Result<DetectedSource, String> {
    let fields = match &value {
        Value::Object(_) => fields_from_json_records(std::slice::from_ref(&value)),
        Value::Array(records) => {
            if records.iter().any(|record| !record.is_object()) {
                return Err(
                    "JSON arrays must contain object records; scalar or mixed arrays are not tabular previews."
                        .to_string(),
                );
            }
            fields_from_json_records(records)
        }
        _ => {
            return Err(
                "JSON preview requires an object or an array of object records.".to_string(),
            )
        }
    };
    let classification = event_log::classify_fields(&fields);
    let (modality, capabilities, adapter_type, fields, detail, semantic_metadata) =
        if let Some(classification) = classification {
            (
                "EVENT_LOG",
                event_log::capabilities(),
                "structured_event_log",
                classification.fields.clone(),
                "Parsed JSON event records and structurally identified event fields.",
                event_log::semantic_metadata(&classification),
            )
        } else {
            (
                "SEMI_STRUCTURED",
                vec!["FILTER", "PROJECT", "SEARCH", "PATTERN_SEARCH"],
                "structured_metadata",
                fields,
                "Parsed JSON document structure without flattening nested values.",
                vec!["STRUCTURE_DETECTED".to_string()],
            )
        };
    let mut source = detected_source(
        path,
        "JSON",
        modality,
        SourceSchema {
            document_structure: None,
            structure_kind: "JSON".to_string(),
            fields,
        },
        capabilities,
        adapter_type,
        "parser_probe",
        detail,
    );
    source.semantic_metadata = semantic_metadata;
    Ok(source)
}

fn fields_from_json_records(records: &[Value]) -> Vec<SourceField> {
    let mut fields = std::collections::BTreeMap::new();
    for record in records {
        collect_json_paths(record, None, &mut fields);
    }
    fields
        .into_iter()
        .map(|(name, data_type)| SourceField { name, data_type })
        .collect()
}

/// `order.payment.amount` 같은 안정적인 객체 경로를 물리 schema에
/// 더한다. 배열은 index 형태가 소스 수준 필드 연결에 쓸 만큼 안정적이지 않으므로
/// 단일 `ARRAY` 필드로 남긴다.
fn collect_json_paths(
    value: &Value,
    path: Option<&str>,
    fields: &mut std::collections::BTreeMap<String, String>,
) {
    if let Some(path) = path {
        let data_type = json_value_data_type(value).to_string();
        fields
            .entry(path.to_string())
            .and_modify(|existing| *existing = merged_json_type(existing, &data_type))
            .or_insert(data_type);
    }
    if let Value::Object(object) = value {
        for (key, child) in object {
            let child_path = path
                .map(|parent| format!("{parent}.{key}"))
                .unwrap_or_else(|| key.clone());
            collect_json_paths(child, Some(&child_path), fields);
        }
    }
}

/// 여러 타입으로 보인 필드의 타입 하나: null은 다른 타입을 가리지 않고, 한 번이라도
/// 배열이나 객체를 담은 필드는 그 중첩 타입을 유지해서 문서를 평평한 기록으로
/// 오인하지 않는다. 다른 충돌은 `UNKNOWN`이다.
fn merged_json_type(existing: &str, incoming: &str) -> String {
    let nested = |data_type: &str| matches!(data_type, "ARRAY" | "OBJECT");
    if existing == incoming || incoming == "NULL" || (nested(existing) && !nested(incoming)) {
        existing.to_string()
    } else if existing == "NULL" || nested(incoming) {
        incoming.to_string()
    } else {
        "UNKNOWN".to_string()
    }
}

fn json_value_data_type(value: &Value) -> &'static str {
    match value {
        Value::Null => "NULL",
        Value::Bool(_) => "BOOLEAN",
        Value::Number(_) => "NUMBER",
        Value::String(_) => "STRING",
        Value::Array(_) => "ARRAY",
        Value::Object(_) => "OBJECT",
    }
}

fn detected_delimited(
    path: &Path,
    bytes: &[u8],
    requested_encoding: TextEncoding,
) -> Result<Option<DetectedSource>, String> {
    if requested_encoding == TextEncoding::Auto {
        // 감지는 일부러 제한된 구조 probe다. 뒤쪽의 잘못된
        // 바이트가 유효한 header/표본 profile을 지우면 안 된다. 미리 보기와
        // 실행은 여전히 실제 소스를 엄격하게 decode한다.
        for encoding in auto_encoding_candidates(bytes) {
            if let Some(text) = delimited_probe_text(bytes, &encoding) {
                let settings = TextImportSettings {
                    requested_encoding: TextEncoding::Auto,
                    resolved_encoding: encoding,
                };
                if let Some(source) = detected_delimited_text(path, &text, settings) {
                    return Ok(Some(source));
                }
            }
        }
        return Ok(None);
    }

    let settings = TextImportSettings::requested(requested_encoding, bytes)?;
    let text = decode_text(bytes, &settings.resolved_encoding)?;
    Ok(detected_delimited_text(path, text.as_ref(), settings))
}

fn detected_delimited_text(
    path: &Path,
    text: &str,
    text_import: TextImportSettings,
) -> Option<DetectedSource> {
    let text = text.trim_start_matches('\u{feff}');
    let lines = text
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .take(8)
        .collect::<Vec<_>>();
    let header = lines.first()?;
    let delimiter = [',', '\t', ';']
        .into_iter()
        .max_by_key(|delimiter| header.matches(*delimiter).count())?;
    let fields = split_delimited(header, delimiter)?;
    if fields.len() < 2 {
        return None;
    }
    if lines
        .iter()
        .skip(1)
        .any(|line| split_delimited(line, delimiter).is_none_or(|row| row.len() != fields.len()))
    {
        return None;
    }
    let format = if delimiter == '\t' { "TSV" } else { "CSV" };
    let fields = fields
        .into_iter()
        .map(|name| SourceField {
            name,
            data_type: "UNKNOWN".to_string(),
        })
        .collect::<Vec<_>>();
    let classification = event_log::classify_fields(&fields);
    let (modality, capabilities, adapter_type, detail, fields, semantic_metadata) = if let Some(
        classification,
    ) =
        classification
    {
        (
                "EVENT_LOG",
                event_log::capabilities(),
                "delimited_event_log",
                "Verified a consistent delimited event-log structure and structurally identified event fields.".to_string(),
                classification.fields.clone(),
                event_log::semantic_metadata(&classification),
            )
    } else {
        (
                "TABULAR",
                vec![
                    "FILTER",
                    "PROJECT",
                    "AGGREGATE",
                    "GROUP_BY",
                    "JOIN",
                    "TIME_FILTER",
                ],
                "delimited_metadata",
                "Verified a consistent delimited header and row structure without assigning field meanings. Add column descriptions or apply a Schema Profile to describe this source.".to_string(),
                fields,
                vec!["STRUCTURE_DETECTED".to_string()],
            )
    };
    let mut source = detected_source(
        path,
        format,
        modality,
        SourceSchema {
            document_structure: None,
            structure_kind: "DELIMITED".to_string(),
            fields,
        },
        capabilities,
        adapter_type,
        "parser_probe",
        &detail,
    );
    source.semantic_metadata = semantic_metadata;
    source.text_import = Some(text_import);
    Some(source)
}

fn detected_access_log(path: &Path, bytes: &[u8]) -> Option<DetectedSource> {
    let text = utf8_probe_text(bytes)?;
    let evidence = event_log::access_log_evidence(text)?;
    let fields = event_log::access_log_fields();
    let classification = event_log::classify_fields(&fields)?;
    let mut source = detected_source(
        path,
        "ACCESS_LOG",
        "EVENT_LOG",
        SourceSchema {
            document_structure: None,
            structure_kind: "ACCESS_LOG".to_string(),
            fields: classification.fields.clone(),
        },
        event_log::capabilities(),
        "access_log",
        "parser_probe",
        &format!(
            "Parsed {} Apache/Nginx common or combined access-log records from a bounded content probe.",
            evidence.record_count
        ),
    );
    source.semantic_metadata = event_log::semantic_metadata(&classification);
    Some(source)
}

fn utf8_probe_text(bytes: &[u8]) -> Option<&str> {
    match std::str::from_utf8(bytes) {
        Ok(text) => Some(text),
        Err(error) if error.valid_up_to() > 0 => {
            std::str::from_utf8(&bytes[..error.valid_up_to()]).ok()
        }
        Err(_) => None,
    }
}

fn detected_source(
    path: &Path,
    format: &str,
    modality: &str,
    schema: SourceSchema,
    capabilities: Vec<&str>,
    adapter_type: &str,
    method: &str,
    detail: &str,
) -> DetectedSource {
    let semantic_metadata = vec!["STRUCTURE_DETECTED".to_string()];
    DetectedSource {
        display_name: path
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or("Local file")
            .to_string(),
        source_kind: "LOCAL_FILE".to_string(),
        provider: "LOCAL_FILESYSTEM".to_string(),
        format: format.to_string(),
        modality: modality.to_string(),
        schema,
        semantic_metadata,
        capabilities: capabilities.into_iter().map(str::to_string).collect(),
        source_reference: SourceReference::LocalFile {
            path: path.to_string_lossy().to_string(),
            folder_scope_id: None,
            folder_root_name: None,
            folder_relative_path: None,
        },
        adapter_type: adapter_type.to_string(),
        detection: DetectionEvidence {
            method: method.to_string(),
            detail: detail.to_string(),
        },
        text_import: None,
    }
}
