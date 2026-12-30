use super::{
    DataPreview, DataPreviewPresentation, DataSource, EventFieldBinding, EventQuery,
    EventQueryResult, SourceField, MAX_PREVIEW_ROWS,
};
use serde_json::Value;
use std::{
    collections::BTreeSet,
    fs,
    io::{Read, Seek, SeekFrom},
    path::Path,
};

const MAX_EVENT_PREVIEW_BYTES: u64 = 512 * 1024;
const MAX_EVENT_QUERY_BYTES: u64 = 2 * 1024 * 1024;
const MAX_EVENT_QUERY_ROWS: usize = 10_000;
const MAX_EVENT_QUERY_RESULTS: usize = 100;

const EVENT_ROLES: [&str; 8] = [
    "timestamp",
    "severity",
    "service",
    "message",
    "endpoint",
    "status",
    "latency",
    "trace_id",
];

#[derive(Clone, Debug)]
pub(super) struct EventFieldClassification {
    pub(super) fields: Vec<SourceField>,
    pub(super) bindings: Vec<EventFieldBinding>,
}

pub(super) fn capabilities() -> Vec<&'static str> {
    vec![
        "FILTER",
        "PROJECT",
        "SEARCH",
        "PATTERN_SEARCH",
        "TIME_FILTER",
        "AGGREGATE",
        "GROUP_BY",
        "TIMESERIES",
        "ANOMALY_ANALYSIS",
    ]
}

pub(super) fn classify_fields(fields: &[SourceField]) -> Option<EventFieldClassification> {
    let mut bindings = Vec::new();
    let mut used = BTreeSet::new();
    for role in EVENT_ROLES {
        let field = fields
            .iter()
            .find(|field| !used.contains(&field.name) && field_matches_role(&field.name, role));
        if let Some(field) = field {
            used.insert(field.name.clone());
            bindings.push(EventFieldBinding {
                role: role.to_string(),
                field_name: field.name.clone(),
            });
        }
    }

    let has_timestamp = bindings.iter().any(|binding| binding.role == "timestamp");
    let has_event_context = bindings.iter().any(|binding| {
        matches!(
            binding.role.as_str(),
            "severity" | "service" | "message" | "endpoint" | "status" | "trace_id"
        )
    });
    if !has_timestamp || !has_event_context {
        return None;
    }

    let fields = fields
        .iter()
        .cloned()
        .map(|mut field| {
            if let Some(binding) = bindings
                .iter()
                .find(|binding| binding.field_name == field.name)
            {
                field.data_type = match binding.role.as_str() {
                    "timestamp" => "DATETIME".to_string(),
                    "status" => "INTEGER".to_string(),
                    "latency" => "NUMBER".to_string(),
                    _ => field.data_type,
                };
            }
            field
        })
        .collect();
    Some(EventFieldClassification { fields, bindings })
}

pub(super) fn semantic_metadata(classification: &EventFieldClassification) -> Vec<String> {
    let mut metadata = vec!["STRUCTURE_DETECTED".to_string(), "EVENT_LOG".to_string()];
    metadata.extend(classification.bindings.iter().map(|binding| {
        format!(
            "EVENT_FIELD_{}:{}",
            binding.role.to_ascii_uppercase(),
            binding.field_name
        )
    }));
    metadata
}

pub(super) fn bindings_from_semantic_metadata(metadata: &[String]) -> Vec<EventFieldBinding> {
    metadata
        .iter()
        .filter_map(|entry| {
            let value = entry.strip_prefix("EVENT_FIELD_")?;
            let (role, field_name) = value.split_once(':')?;
            let role = role.to_ascii_lowercase();
            EVENT_ROLES
                .contains(&role.as_str())
                .then_some(EventFieldBinding {
                    role,
                    field_name: field_name.to_string(),
                })
        })
        .collect()
}

pub(super) fn validate_bindings(
    fields: &[SourceField],
    bindings: &[EventFieldBinding],
) -> Result<Vec<EventFieldBinding>, String> {
    if bindings.is_empty() || bindings.len() > EVENT_ROLES.len() {
        return Err("Choose one or more event fields to configure the parser profile.".to_string());
    }
    let mut roles = BTreeSet::new();
    let mut field_names = BTreeSet::new();
    let mut normalized = Vec::new();
    for binding in bindings {
        let role = binding.role.trim().to_ascii_lowercase();
        let field_name = binding.field_name.trim().to_string();
        if !EVENT_ROLES.contains(&role.as_str()) || field_name.is_empty() {
            return Err("An event field binding is invalid.".to_string());
        }
        if !roles.insert(role.clone()) || !field_names.insert(field_name.clone()) {
            return Err("Each event role and source field can be used only once.".to_string());
        }
        if !fields.iter().any(|field| field.name == field_name) {
            return Err("An event field binding refers to a missing source field.".to_string());
        }
        normalized.push(EventFieldBinding { role, field_name });
    }
    if !normalized.iter().any(|binding| binding.role == "timestamp") {
        return Err("An event parser profile requires a timestamp field.".to_string());
    }
    Ok(normalized)
}

pub(super) fn with_event_bindings(
    metadata: &[String],
    bindings: &[EventFieldBinding],
) -> Vec<String> {
    let mut result = metadata
        .iter()
        .filter(|entry| !entry.starts_with("EVENT_FIELD_"))
        .cloned()
        .collect::<Vec<_>>();
    if !result.iter().any(|entry| entry == "EVENT_LOG") {
        result.push("EVENT_LOG".to_string());
    }
    result.extend(bindings.iter().map(|binding| {
        format!(
            "EVENT_FIELD_{}:{}",
            binding.role.to_ascii_uppercase(),
            binding.field_name
        )
    }));
    result
}

pub(super) fn preview(source: &DataSource, path: &Path) -> Result<DataPreview, String> {
    let (_, lines, tail_start, ends_with_newline) =
        bounded_tail_lines(path, MAX_EVENT_PREVIEW_BYTES)?;
    let mut rows = Vec::new();
    let mut has_more = false;

    for (index, line) in lines.iter().enumerate().rev() {
        if tail_start > 0 && index == 0 {
            continue;
        }
        if line.trim().is_empty() {
            continue;
        }
        let value = match serde_json::from_str::<Value>(line.trim()) {
            Ok(value) => value,
            Err(_) if index == lines.len().saturating_sub(1) && !ends_with_newline => continue,
            Err(_) => continue,
        };
        if rows.len() == MAX_PREVIEW_ROWS {
            has_more = true;
            break;
        }
        if let Ok(row) = super::preview::json_row(&value, &source.schema.fields) {
            rows.push(row);
        }
    }

    if rows.is_empty() && tail_start == 0 {
        return Err(
            "The local JSON Lines file has no complete event records to preview yet.".to_string(),
        );
    }

    Ok(DataPreview {
        source_id: source.id.clone(),
        presentation: DataPreviewPresentation::EventStream,
        page: 0,
        page_size: MAX_PREVIEW_ROWS as u64,
        columns: source.schema.fields.clone(),
        rows,
        row_estimate: None,
        truncated: tail_start > 0 || has_more,
        note: Some(format!(
            "Newest complete events first. The preview reads at most {} KB from the end of the local file; malformed records are skipped.",
            MAX_EVENT_PREVIEW_BYTES / 1024
        )),
    })
}

pub(super) struct AccessLogEvidence {
    pub(super) record_count: usize,
}

pub(super) fn access_log_fields() -> Vec<SourceField> {
    [
        ("timestamp", "DATETIME"),
        ("client_ip", "STRING"),
        ("method", "STRING"),
        ("path", "STRING"),
        ("protocol", "STRING"),
        ("status", "INTEGER"),
        ("bytes", "INTEGER"),
        ("referer", "STRING"),
        ("user_agent", "STRING"),
    ]
    .into_iter()
    .map(|(name, data_type)| SourceField {
        name: name.to_string(),
        data_type: data_type.to_string(),
    })
    .collect()
}

pub(super) fn access_log_evidence(text: &str) -> Option<AccessLogEvidence> {
    let records = text
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .take(24)
        .map(parse_access_log_line)
        .collect::<Option<Vec<_>>>()?;
    (records.len() >= 2).then_some(AccessLogEvidence {
        record_count: records.len(),
    })
}

pub(super) fn preview_access_log(source: &DataSource, path: &Path) -> Result<DataPreview, String> {
    let (_, lines, tail_start, ends_with_newline) =
        bounded_tail_lines(path, MAX_EVENT_PREVIEW_BYTES)?;
    let mut rows = Vec::new();
    let mut has_more = false;
    for (index, line) in lines.iter().enumerate().rev() {
        if tail_start > 0 && index == 0 {
            continue;
        }
        if line.trim().is_empty() {
            continue;
        }
        let Some(row) = parse_access_log_line(line.trim()) else {
            if index == lines.len().saturating_sub(1) && !ends_with_newline {
                continue;
            }
            continue;
        };
        if rows.len() == MAX_PREVIEW_ROWS {
            has_more = true;
            break;
        }
        rows.push(row);
    }
    if rows.is_empty() && tail_start == 0 {
        return Err(
            "The access-log file has no complete event records to preview yet.".to_string(),
        );
    }
    Ok(DataPreview {
        source_id: source.id.clone(),
        presentation: DataPreviewPresentation::EventStream,
        page: 0,
        page_size: MAX_PREVIEW_ROWS as u64,
        columns: source.schema.fields.clone(),
        rows,
        row_estimate: None,
        truncated: tail_start > 0 || has_more,
        note: Some(format!(
            "Newest complete Apache/Nginx access-log events first. The preview reads at most {} KB from the end of the local file; malformed records are skipped.",
            MAX_EVENT_PREVIEW_BYTES / 1024
        )),
    })
}

pub(super) fn search_local(
    source: &DataSource,
    path: &Path,
    query: &EventQuery,
) -> Result<EventQueryResult, String> {
    let query = validate_query(query)?;
    let (_, lines, tail_start, ends_with_newline) =
        bounded_tail_lines(path, MAX_EVENT_QUERY_BYTES)?;
    let timestamp_index = timestamp_index(source, query.timestamp_field.as_deref())?;
    let mut rows = Vec::new();
    let mut scanned_rows = 0_u64;
    let mut matched_rows = 0_u64;
    let mut malformed_rows = 0_u64;
    let mut reached_scan_limit = false;

    for (index, line) in lines.iter().enumerate().rev() {
        if tail_start > 0 && index == 0 {
            continue;
        }
        if line.trim().is_empty() {
            continue;
        }
        if scanned_rows as usize >= MAX_EVENT_QUERY_ROWS {
            reached_scan_limit = true;
            break;
        }
        let row = match source.format.as_str() {
            "JSONL" => serde_json::from_str::<Value>(line.trim())
                .ok()
                .and_then(|value| super::preview::json_row(&value, &source.schema.fields).ok()),
            "ACCESS_LOG" => parse_access_log_line(line.trim()),
            "CSV" | "TSV" => {
                super::split_delimited(line, if source.format == "TSV" { '\t' } else { ',' })
                    .filter(|row| row.len() == source.schema.fields.len())
            }
            _ => None,
        };
        let Some(row) = row else {
            if index == lines.len().saturating_sub(1) && !ends_with_newline {
                continue;
            }
            malformed_rows += 1;
            continue;
        };
        scanned_rows += 1;
        if !row_matches(&row, timestamp_index, &query) {
            continue;
        }
        matched_rows += 1;
        if rows.len() < query.limit {
            rows.push(row);
        }
    }

    let truncated = tail_start > 0 || reached_scan_limit || matched_rows > rows.len() as u64;
    let malformed_note = if malformed_rows > 0 {
        format!(" {malformed_rows} malformed record(s) were skipped.")
    } else {
        String::new()
    };
    Ok(EventQueryResult {
        source_id: source.id.clone(),
        columns: source.schema.fields.clone(),
        rows,
        scanned_rows,
        matched_rows,
        truncated,
        note: format!(
            "Newest complete events first. Search reads at most {} MB and {} records; results are limited to {}.{}",
            MAX_EVENT_QUERY_BYTES / (1024 * 1024),
            MAX_EVENT_QUERY_ROWS,
            query.limit,
            malformed_note,
        ),
    })
}

pub(super) fn validate_query(query: &EventQuery) -> Result<NormalizedEventQuery, String> {
    let search_text = query.search_text.trim().to_string();
    if search_text.len() > 256 {
        return Err("Event search text cannot exceed 256 characters.".to_string());
    }
    let timestamp_field = query
        .timestamp_field
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(str::to_string);
    let start_time = normalized_time(query.start_time.as_deref())?;
    let end_time = normalized_time(query.end_time.as_deref())?;
    if let (Some(start_time), Some(end_time)) = (&start_time, &end_time) {
        if start_time > end_time {
            return Err("The event start time must be before the end time.".to_string());
        }
    }
    let limit = usize::try_from(query.limit.unwrap_or(MAX_EVENT_QUERY_RESULTS as u64))
        .unwrap_or(MAX_EVENT_QUERY_RESULTS)
        .clamp(1, MAX_EVENT_QUERY_RESULTS);
    Ok(NormalizedEventQuery {
        search_text: search_text.to_ascii_lowercase(),
        timestamp_field,
        start_time,
        end_time,
        limit,
    })
}

#[derive(Clone, Debug)]
pub(crate) struct NormalizedEventQuery {
    pub(crate) search_text: String,
    pub(crate) timestamp_field: Option<String>,
    pub(crate) start_time: Option<String>,
    pub(crate) end_time: Option<String>,
    pub(crate) limit: usize,
}

fn normalized_time(value: Option<&str>) -> Result<Option<String>, String> {
    let Some(value) = value.map(str::trim).filter(|value| !value.is_empty()) else {
        return Ok(None);
    };
    if value.len() > 64 {
        return Err("Event timestamps cannot exceed 64 characters.".to_string());
    }
    normalize_timestamp(value)
        .ok_or_else(|| "Use an ISO-8601 event timestamp, such as 2026-08-24T10:00:00Z.".to_string())
        .map(Some)
}

fn timestamp_index(source: &DataSource, requested: Option<&str>) -> Result<Option<usize>, String> {
    let binding = requested.map(str::to_string).or_else(|| {
        bindings_from_semantic_metadata(&source.semantic_metadata)
            .into_iter()
            .find(|binding| binding.role == "timestamp")
            .map(|binding| binding.field_name)
    });
    let Some(field_name) = binding else {
        return Ok(None);
    };
    source
        .schema
        .fields
        .iter()
        .position(|field| field.name == field_name)
        .map(Some)
        .ok_or_else(|| "The selected timestamp field does not exist in this Event Log.".to_string())
}

fn row_matches(
    row: &[String],
    timestamp_index: Option<usize>,
    query: &NormalizedEventQuery,
) -> bool {
    if !query.search_text.is_empty()
        && !row
            .iter()
            .any(|value| value.to_ascii_lowercase().contains(&query.search_text))
    {
        return false;
    }
    if query.start_time.is_none() && query.end_time.is_none() {
        return true;
    }
    let Some(timestamp) = timestamp_index.and_then(|index| row.get(index)) else {
        return false;
    };
    let Some(timestamp) = normalize_timestamp(timestamp) else {
        return false;
    };
    query
        .start_time
        .as_deref()
        .is_none_or(|start| timestamp.as_str() >= start)
        && query
            .end_time
            .as_deref()
            .is_none_or(|end| timestamp.as_str() <= end)
}

fn bounded_tail_lines(
    path: &Path,
    maximum_bytes: u64,
) -> Result<(u64, Vec<String>, u64, bool), String> {
    let metadata =
        fs::metadata(path).map_err(|_| "The event-log file could not be inspected.".to_string())?;
    let bytes_to_read = metadata.len().min(maximum_bytes);
    let tail_start = metadata.len().saturating_sub(bytes_to_read);
    let mut file =
        fs::File::open(path).map_err(|_| "The event-log file could not be opened.".to_string())?;
    file.seek(SeekFrom::Start(tail_start))
        .map_err(|_| "The event-log file could not be read.".to_string())?;
    let mut bytes = Vec::with_capacity(bytes_to_read as usize);
    file.take(bytes_to_read)
        .read_to_end(&mut bytes)
        .map_err(|_| "The event-log file could not be read.".to_string())?;
    let text = String::from_utf8_lossy(&bytes);
    let ends_with_newline = text.ends_with('\n') || text.ends_with('\r');
    Ok((
        metadata.len(),
        text.lines().map(str::to_string).collect(),
        tail_start,
        ends_with_newline,
    ))
}

fn field_matches_role(field_name: &str, role: &str) -> bool {
    let normalized = field_name
        .chars()
        .filter(|value| value.is_ascii_alphanumeric())
        .collect::<String>()
        .to_ascii_lowercase();
    let aliases: &[&str] = match role {
        "timestamp" => &[
            "timestamp",
            "time",
            "ts",
            "datetime",
            "occurredat",
            "loggedwhen",
            "eventtime",
            "createdat",
        ],
        "severity" => &["severity", "level", "loglevel", "priority"],
        "service" => &[
            "service",
            "component",
            "application",
            "app",
            "logger",
            "source",
        ],
        "message" => &["message", "msg", "text", "event", "description", "detail"],
        "endpoint" => &["path", "endpoint", "url", "uri", "route", "requestpath"],
        "status" => &["status", "statuscode", "code", "httpstatus", "responsecode"],
        "latency" => &[
            "latency",
            "duration",
            "elapsed",
            "responsetime",
            "durationms",
            "latencyms",
        ],
        "trace_id" => &["traceid", "requestid", "correlationid", "spanid"],
        _ => &[],
    };
    aliases.iter().any(|alias| normalized == *alias)
}

fn normalize_timestamp(value: &str) -> Option<String> {
    let value = value.trim();
    if value.len() >= 10
        && value.as_bytes().get(4) == Some(&b'-')
        && value.as_bytes().get(7) == Some(&b'-')
        && value[..4].chars().all(|value| value.is_ascii_digit())
    {
        return Some(value.replace(' ', "T"));
    }
    let (date, time) = value.split_once(':')?;
    let mut date = date.split('/');
    let day = date.next()?.parse::<u8>().ok()?;
    let month = match date.next()?.to_ascii_lowercase().as_str() {
        "jan" => 1,
        "feb" => 2,
        "mar" => 3,
        "apr" => 4,
        "may" => 5,
        "jun" => 6,
        "jul" => 7,
        "aug" => 8,
        "sep" => 9,
        "oct" => 10,
        "nov" => 11,
        "dec" => 12,
        _ => return None,
    };
    let year = date.next()?.parse::<u16>().ok()?;
    let time = time.split_ascii_whitespace().next()?;
    Some(format!("{year:04}-{month:02}-{day:02}T{time}"))
}

fn parse_access_log_line(line: &str) -> Option<Vec<String>> {
    let client_ip = line.split_ascii_whitespace().next()?.to_string();
    let timestamp_start = line.find('[')?;
    let timestamp_end = line[timestamp_start + 1..].find(']')? + timestamp_start + 1;
    let timestamp = line[timestamp_start + 1..timestamp_end].to_string();
    let (request, remainder) = take_quoted(line[timestamp_end + 1..].trim_start())?;
    let mut status_and_bytes = remainder.split_ascii_whitespace();
    let status = status_and_bytes.next()?.to_string();
    let bytes = status_and_bytes.next()?.to_string();
    if !status.chars().all(|value| value.is_ascii_digit())
        || !(bytes == "-" || bytes.chars().all(|value| value.is_ascii_digit()))
    {
        return None;
    }
    let mut request_parts = request.split_ascii_whitespace();
    let method = request_parts.next()?.to_string();
    let path = request_parts.next()?.to_string();
    let protocol = request_parts.next().unwrap_or_default().to_string();
    if !method.chars().all(|value| value.is_ascii_uppercase()) || path.is_empty() {
        return None;
    }
    let after_bytes = remainder
        .trim_start()
        .splitn(3, char::is_whitespace)
        .nth(2)
        .unwrap_or("")
        .trim_start();
    let (referer, after_referer) = take_quoted(after_bytes).unwrap_or(("", ""));
    let (user_agent, _) = take_quoted(after_referer.trim_start()).unwrap_or(("", ""));
    Some(vec![
        timestamp,
        client_ip,
        method,
        path,
        protocol,
        status,
        bytes,
        referer.to_string(),
        user_agent.to_string(),
    ])
}

fn take_quoted(value: &str) -> Option<(&str, &str)> {
    let value = value.trim_start();
    let content = value.strip_prefix('"')?;
    let end = content.find('"')?;
    Some((&content[..end], &content[end + 1..]))
}
