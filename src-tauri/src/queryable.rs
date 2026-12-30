use crate::data_source::{
    normalized_event_query, DataPreview, DataPreviewPresentation, EventQuery, EventQueryResult,
    ForeignKeyMetadata, IndexMetadata, RelationalMetadata, SourceField,
};
use rusqlite::{params_from_iter, types::ValueRef, Connection, OpenFlags};
use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
};

const MAX_PREVIEW_ROWS: usize = 100;
const MAX_PREVIEW_CELL_CHARS: usize = 2_000;

#[derive(Clone, Debug)]
pub struct QueryableTable {
    pub name: String,
    pub fields: Vec<SourceField>,
    pub relational_metadata: RelationalMetadata,
}

pub trait QueryableDataSourceAdapter {
    fn adapter_type(&self) -> &str;
    fn discover_tables(&self) -> Result<Vec<QueryableTable>, String>;
    fn preview_table(
        &self,
        source_id: String,
        table: &QueryableTable,
        page: u64,
    ) -> Result<DataPreview, String>;
}

pub struct SqliteQueryableAdapter {
    database_path: PathBuf,
}

impl SqliteQueryableAdapter {
    pub fn open_read_only(path: &Path) -> Result<Self, String> {
        if !path.is_file() {
            return Err("Select a local SQLite database file.".to_string());
        }
        let adapter = Self {
            database_path: path.to_path_buf(),
        };
        let connection = adapter.connection()?;
        connection
            .query_row("PRAGMA schema_version", [], |_| Ok(()))
            .map_err(|_| "The selected file is not a readable SQLite database.".to_string())?;
        Ok(adapter)
    }

    fn connection(&self) -> Result<Connection, String> {
        Connection::open_with_flags(&self.database_path, OpenFlags::SQLITE_OPEN_READ_ONLY)
            .map_err(|_| "The SQLite database could not be opened read-only.".to_string())
    }

    pub fn search_event_table(
        &self,
        source_id: String,
        table: &QueryableTable,
        query: &EventQuery,
        timestamp_field: Option<&str>,
    ) -> Result<EventQueryResult, String> {
        let query = normalized_event_query(query)?;
        let connection = self.connection()?;
        connection
            .execute_batch("PRAGMA query_only = ON; PRAGMA busy_timeout = 1000;")
            .map_err(|_| "Unable to prepare the read-only Event Log query.".to_string())?;
        let fields = &table.fields;
        let requested_timestamp = query.timestamp_field.as_deref().or(timestamp_field);
        if (query.start_time.is_some() || query.end_time.is_some()) && requested_timestamp.is_none()
        {
            return Err(
                "This Event Log has no configured timestamp field for time filtering.".to_string(),
            );
        }
        let timestamp = requested_timestamp
            .map(|field_name| {
                fields
                    .iter()
                    .any(|field| field.name == field_name)
                    .then(|| quoted_identifier(field_name))
                    .ok_or_else(|| {
                        "The selected timestamp field does not exist in this Event Log.".to_string()
                    })
            })
            .transpose()?;

        let mut clauses = Vec::new();
        let mut parameters = Vec::<String>::new();
        if !query.search_text.is_empty() {
            let search_columns = fields
                .iter()
                .map(|field| {
                    format!(
                        "CAST({} AS TEXT) LIKE ? ESCAPE '\\'",
                        quoted_identifier(&field.name)
                    )
                })
                .collect::<Vec<_>>();
            if !search_columns.is_empty() {
                clauses.push(format!("({})", search_columns.join(" OR ")));
                let escaped = query
                    .search_text
                    .replace('\\', "\\\\")
                    .replace('%', "\\%")
                    .replace('_', "\\_");
                parameters.extend(std::iter::repeat(format!("%{escaped}%")).take(fields.len()));
            }
        }
        if let Some(start_time) = &query.start_time {
            clauses.push(format!(
                "{} >= ?",
                timestamp.as_ref().expect("timestamp validated")
            ));
            parameters.push(start_time.clone());
        }
        if let Some(end_time) = &query.end_time {
            clauses.push(format!(
                "{} <= ?",
                timestamp.as_ref().expect("timestamp validated")
            ));
            parameters.push(end_time.clone());
        }
        parameters.push((query.limit + 1).to_string());
        let where_clause = if clauses.is_empty() {
            String::new()
        } else {
            format!(" WHERE {}", clauses.join(" AND "))
        };
        let statement_sql = format!(
            "SELECT * FROM {}{} LIMIT ?",
            quoted_identifier(&table.name),
            where_clause
        );
        let mut statement = connection
            .prepare(&statement_sql)
            .map_err(|_| "Unable to prepare the bounded Event Log query.".to_string())?;
        let column_count = fields.len();
        let mut query_rows = statement
            .query(params_from_iter(parameters.iter()))
            .map_err(|_| "Unable to run the bounded Event Log query.".to_string())?;
        let mut rows = Vec::new();
        let mut extra_row = false;
        while let Some(row) = query_rows
            .next()
            .map_err(|_| "Unable to read a bounded Event Log query row.".to_string())?
        {
            let values = (0..column_count)
                .map(|index| {
                    row.get_ref(index)
                        .map(sqlite_value_text)
                        .map_err(|_| "Unable to read an Event Log query value.".to_string())
                })
                .collect::<Result<Vec<_>, _>>()?;
            if rows.len() == query.limit {
                extra_row = true;
                break;
            }
            rows.push(values);
        }
        Ok(EventQueryResult {
            source_id,
            columns: fields.clone(),
            scanned_rows: rows.len() as u64 + u64::from(extra_row),
            matched_rows: rows.len() as u64 + u64::from(extra_row),
            truncated: extra_row,
            rows,
            note: format!(
                "Read-only SQLite Event Log query. The result is limited to {} rows; no total-count scan is run.",
                query.limit
            ),
        })
    }
}

impl QueryableDataSourceAdapter for SqliteQueryableAdapter {
    fn adapter_type(&self) -> &str {
        "sqlite_queryable"
    }

    fn discover_tables(&self) -> Result<Vec<QueryableTable>, String> {
        let connection = self.connection()?;
        let mut statement = connection
            .prepare(
                "SELECT name FROM sqlite_master
                 WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                 ORDER BY name",
            )
            .map_err(|_| "Unable to inspect SQLite tables.".to_string())?;
        let table_names = statement
            .query_map([], |row| row.get::<_, String>(0))
            .map_err(|_| "Unable to inspect SQLite tables.".to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "Unable to inspect SQLite tables.".to_string())?;
        if table_names.is_empty() {
            return Err("The SQLite database has no user tables to add.".to_string());
        }

        table_names
            .iter()
            .map(|table_name| discover_table(&connection, table_name))
            .collect()
    }

    fn preview_table(
        &self,
        source_id: String,
        table: &QueryableTable,
        page: u64,
    ) -> Result<DataPreview, String> {
        let connection = self.connection()?;
        let table = quoted_identifier(&table.name);
        let row_estimate: i64 = connection
            .query_row(&format!("SELECT COUNT(*) FROM {table}"), [], |row| {
                row.get(0)
            })
            .map_err(|_| "Unable to count rows in the SQLite table.".to_string())?;
        let row_estimate = u64::try_from(row_estimate)
            .map_err(|_| "The SQLite table returned an invalid row count.".to_string())?;
        let start_row = page.checked_mul(MAX_PREVIEW_ROWS as u64).ok_or_else(|| {
            "The requested SQLite preview page is outside the supported range.".to_string()
        })?;
        let start_row_i64 = i64::try_from(start_row).map_err(|_| {
            "The requested SQLite preview page is outside the supported range.".to_string()
        })?;
        let mut statement = connection
            .prepare(&format!("SELECT * FROM {table} LIMIT ?1 OFFSET ?2"))
            .map_err(|_| "Unable to prepare the SQLite preview query.".to_string())?;
        let columns = statement
            .column_names()
            .iter()
            .map(|name| SourceField {
                name: (*name).to_string(),
                data_type: "UNKNOWN".to_string(),
            })
            .collect::<Vec<_>>();
        let column_count = columns.len();
        let mut rows = statement
            .query(rusqlite::params![MAX_PREVIEW_ROWS as i64, start_row_i64])
            .map_err(|_| "Unable to run the SQLite preview query.".to_string())?;
        let mut preview_rows = Vec::new();
        while let Some(row) = rows
            .next()
            .map_err(|_| "Unable to read a SQLite preview row.".to_string())?
        {
            let values = (0..column_count)
                .map(|index| {
                    row.get_ref(index)
                        .map(sqlite_value_text)
                        .map_err(|_| "Unable to read a SQLite preview value.".to_string())
                })
                .collect::<Result<Vec<_>, _>>()?;
            preview_rows.push(values);
        }

        Ok(DataPreview {
            source_id,
            presentation: DataPreviewPresentation::Table,
            page,
            page_size: MAX_PREVIEW_ROWS as u64,
            columns,
            truncated: row_estimate > start_row.saturating_add(preview_rows.len() as u64),
            rows: preview_rows,
            row_estimate: Some(row_estimate),
            note: Some("Read-only SQLite table preview. Values and rows are bounded.".to_string()),
        })
    }
}

fn discover_table(connection: &Connection, table_name: &str) -> Result<QueryableTable, String> {
    let table = quoted_identifier(table_name);
    let mut statement = connection
        .prepare(&format!("PRAGMA table_info({table})"))
        .map_err(|_| "Unable to inspect SQLite table columns.".to_string())?;
    let columns = statement
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, i64>(5)?,
            ))
        })
        .map_err(|_| "Unable to inspect SQLite table columns.".to_string())?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| "Unable to inspect SQLite table columns.".to_string())?;
    if columns.is_empty() {
        return Err(format!("SQLite table '{table_name}' has no columns."));
    }
    let fields = columns
        .iter()
        .map(|(name, data_type, _)| SourceField {
            name: name.clone(),
            data_type: if data_type.trim().is_empty() {
                "UNKNOWN".to_string()
            } else {
                data_type.to_ascii_uppercase()
            },
        })
        .collect();
    let mut primary_key = columns
        .iter()
        .filter(|(_, _, position)| *position > 0)
        .map(|(name, _, position)| (*position, name.clone()))
        .collect::<Vec<_>>();
    primary_key.sort_by_key(|(position, _)| *position);

    let mut foreign_key_statement = connection
        .prepare(&format!("PRAGMA foreign_key_list({table})"))
        .map_err(|_| "Unable to inspect SQLite table relationships.".to_string())?;
    let foreign_key_rows = foreign_key_statement
        .query_map([], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
                row.get::<_, Option<String>>(4)?.unwrap_or_default(),
            ))
        })
        .map_err(|_| "Unable to inspect SQLite table relationships.".to_string())?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| "Unable to inspect SQLite table relationships.".to_string())?;
    let mut foreign_keys = BTreeMap::<i64, (String, Vec<(i64, String, String)>)>::new();
    for (id, sequence, referenced_table, column, referenced_column) in foreign_key_rows {
        let entry = foreign_keys
            .entry(id)
            .or_insert_with(|| (referenced_table, Vec::new()));
        entry.1.push((sequence, column, referenced_column));
    }

    let mut index_statement = connection
        .prepare(
            "SELECT name, COALESCE(sql, '')
             FROM sqlite_master
             WHERE type = 'index' AND tbl_name = ?1
             ORDER BY name",
        )
        .map_err(|_| "Unable to inspect SQLite indexes.".to_string())?;
    let indexes = index_statement
        .query_map([table_name], |row| {
            Ok(IndexMetadata {
                name: row.get(0)?,
                definition: row.get::<_, String>(1)?,
            })
        })
        .map_err(|_| "Unable to inspect SQLite indexes.".to_string())?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| "Unable to inspect SQLite indexes.".to_string())?;

    Ok(QueryableTable {
        name: table_name.to_string(),
        fields,
        relational_metadata: RelationalMetadata {
            catalog: "main".to_string(),
            schema: "main".to_string(),
            table: table_name.to_string(),
            primary_key: primary_key.into_iter().map(|(_, name)| name).collect(),
            foreign_keys: foreign_keys
                .into_values()
                .map(|(referenced_table, mut columns)| {
                    columns.sort_by_key(|(sequence, _, _)| *sequence);
                    ForeignKeyMetadata {
                        columns: columns
                            .iter()
                            .map(|(_, column, _)| column.clone())
                            .collect(),
                        referenced_table,
                        referenced_columns: columns
                            .into_iter()
                            .map(|(_, _, referenced_column)| referenced_column)
                            .collect(),
                    }
                })
                .collect(),
            indexes,
        },
    })
}

fn quoted_identifier(identifier: &str) -> String {
    format!("\"{}\"", identifier.replace('"', "\"\""))
}

fn sqlite_value_text(value: ValueRef<'_>) -> String {
    match value {
        ValueRef::Null => String::new(),
        ValueRef::Integer(value) => value.to_string(),
        ValueRef::Real(value) => value.to_string(),
        ValueRef::Text(value) => bounded_text(String::from_utf8_lossy(value).into_owned()),
        ValueRef::Blob(value) => format!("<{} bytes binary>", value.len()),
    }
}

fn bounded_text(value: String) -> String {
    let mut characters = value.chars();
    let text = characters
        .by_ref()
        .take(MAX_PREVIEW_CELL_CHARS)
        .collect::<String>();
    if characters.next().is_some() {
        format!("{text}…")
    } else {
        text
    }
}
