use crate::{
    data_source::{
        DataPreview, DataPreviewPresentation, ForeignKeyMetadata, IndexMetadata,
        RelationalMetadata, SourceField,
    },
    queryable::{QueryableDataSourceAdapter, QueryableTable},
};
use odbc_api::{
    buffers::{ColumnarBuffer, WCharColumn},
    environment, escape_attribute_value, Connection, ConnectionOptions, Cursor, ResultSetMetadata,
};
use serde::Serialize;
use std::collections::BTreeMap;
use std::fmt::Display;

const LOGIN_TIMEOUT_SECONDS: u32 = 10;
const QUERY_TIMEOUT_SECONDS: usize = 10;
const MAX_PREVIEW_ROWS: usize = 100;
const MAX_PREVIEW_CELL_CODE_UNITS: usize = 4 * 1024;
const MAX_PREVIEW_CELL_CHARS: usize = 2_000;
const MAX_INDEXES_PER_TABLE: usize = 500;

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfiguredOdbcDataSource {
    pub dsn: String,
    pub driver: String,
}

pub fn configured_data_sources() -> Result<Vec<ConfiguredOdbcDataSource>, String> {
    let environment = environment()
        .map_err(|_| "Windows ODBC could not be initialised on this computer.".to_string())?;
    let mut sources = environment
        .data_sources()
        .map_err(|_| "Unable to list configured Windows ODBC data sources.".to_string())?
        .into_iter()
        .map(|source| ConfiguredOdbcDataSource {
            dsn: source.server_name,
            driver: source.driver,
        })
        .collect::<Vec<_>>();
    sources.sort_by(|left, right| left.dsn.to_lowercase().cmp(&right.dsn.to_lowercase()));
    Ok(sources)
}

pub struct OdbcQueryableAdapter {
    dsn: String,
    database_management_system: String,
    /// 문장마다 거는 질의 시간 한도. 드라이버가 받지 않으면 None이다(MySQL ODBC 드라이버는 MariaDB 서버에서 이 설정에
    /// 실패한다). 그때 MariaDB는 연결마다 서버 세션 한도(`max_statement_time`)를 건다(`connection`).
    query_timeout: Option<usize>,
}

impl OdbcQueryableAdapter {
    pub fn open_read_only(dsn: &str) -> Result<Self, String> {
        let dsn = validate_dsn(dsn)?;
        let connection = connect(&dsn)?;
        // 질의 시간 한도를 거는 확인. 드라이버가 문장 시간 한도를 받지 않으면(SQLSetStmtAttr 실패) 한도 없이 다시 확인하고,
        // 이 연결의 질의는 시간 한도를 문장에 걸지 않는다.
        let query_timeout = if connection.execute("SELECT 1", (), Some(QUERY_TIMEOUT_SECONDS)).is_ok() {
            Some(QUERY_TIMEOUT_SECONDS)
        } else {
            connection.execute("SELECT 1", (), None).map_err(|_| {
                "The configured ODBC data source could not complete a read-only connection check.".to_string()
            })?;
            None
        };
        let mut database_management_system = connection
            .database_management_system_name()
            .unwrap_or_else(|_| "unknown ODBC database".to_string());
        let lowered = database_management_system.to_ascii_lowercase();
        if lowered.contains("mysql") && !lowered.contains("mariadb") {
            // MySQL 드라이버로 붙은 MariaDB도 이름이 "MySQL"이다. 서버 버전 글이 MariaDB를 말하면 그 이름을 붙인다
            // (사용자가 고른 DBMS와 대조할 때와 dialect를 정할 때 같은 이름을 쓴다).
            let version = connection
                .execute("SELECT VERSION()", (), query_timeout)
                .ok()
                .flatten()
                .and_then(|cursor| collect_wide_text_rows(cursor, 1).ok())
                .and_then(|rows| rows.into_iter().next())
                .and_then(|row| row.into_iter().next())
                .unwrap_or_default();
            if version.to_ascii_lowercase().contains("mariadb") {
                database_management_system = format!("MariaDB ({database_management_system} driver)");
            }
        }
        Ok(Self {
            dsn,
            database_management_system,
            query_timeout,
        })
    }

    fn connection(&self) -> Result<Connection<'static>, String> {
        let connection = connect(&self.dsn)?;
        if self.query_timeout.is_none() && self.database_management_system.to_ascii_lowercase().contains("mariadb") {
            // 문장 시간 한도를 걸 수 없는 드라이버: MariaDB 서버 세션 한도(초)로 대신 건다.
            let _ = connection.execute(&format!("SET SESSION max_statement_time = {QUERY_TIMEOUT_SECONDS}"), (), None);
        }
        Ok(connection)
    }

    pub fn database_management_system(&self) -> &str {
        &self.database_management_system
    }
}

impl QueryableDataSourceAdapter for OdbcQueryableAdapter {
    fn adapter_type(&self) -> &str {
        "odbc_queryable"
    }

    fn discover_tables(&self) -> Result<Vec<QueryableTable>, String> {
        let connection = self.connection()?;
        let table_rows = connection
            .tables("", "", "", "TABLE")
            .map_err(|_| {
                "Unable to inspect tables through the configured ODBC data source.".to_string()
            })?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| {
                "Unable to read table metadata from the configured ODBC data source.".to_string()
            })?;
        let mut table_references = table_rows
            .into_iter()
            .filter_map(|row| {
                let table = text_value(row.table.as_str().ok()?)?;
                if table.is_empty() {
                    return None;
                }
                Some((
                    text_value(row.catalog.as_str().ok()?).unwrap_or_default(),
                    text_value(row.schema.as_str().ok()?).unwrap_or_default(),
                    table,
                ))
            })
            .collect::<Vec<_>>();
        table_references.sort();
        table_references.dedup();
        if table_references.is_empty() {
            return Err("The configured ODBC data source has no visible user tables.".to_string());
        }

        table_references
            .iter()
            .map(|(catalog, schema, table)| {
                discover_table(
                    &connection,
                    catalog,
                    schema,
                    table,
                    &self.database_management_system,
                )
            })
            .collect()
    }

    fn preview_table(
        &self,
        source_id: String,
        table: &QueryableTable,
        page: u64,
    ) -> Result<DataPreview, String> {
        if page != 0 {
            return Err("ODBC previews currently show the first bounded page only.".to_string());
        }
        let connection = self.connection()?;
        let qualified_table =
            qualified_table_name(&table.relational_metadata, &self.database_management_system)?;
        let query = preview_query(&qualified_table, &self.database_management_system);
        let mut cursor = connection
            .execute(&query, (), self.query_timeout)
            .map_err(|_| "Unable to run the bounded read-only ODBC preview query.".to_string())?
            .ok_or_else(|| "The ODBC preview query did not return a result set.".to_string())?;
        let column_names = cursor
            .column_names()
            .map_err(|_| "Unable to read ODBC preview column names.".to_string())?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "Unable to read ODBC preview column names.".to_string())?;
        let mut rows = collect_wide_text_rows(cursor, MAX_PREVIEW_ROWS + 1)?;
        let truncated = rows.len() > MAX_PREVIEW_ROWS;
        rows.truncate(MAX_PREVIEW_ROWS);
        let columns = if table.fields.is_empty() {
            column_names
                .into_iter()
                .map(|name| SourceField {
                    name,
                    data_type: "UNKNOWN".to_string(),
                })
                .collect()
        } else {
            table.fields.clone()
        };

        Ok(DataPreview {
            source_id,
            presentation: DataPreviewPresentation::Table,
            page,
            page_size: MAX_PREVIEW_ROWS as u64,
            columns,
            rows,
            row_estimate: None,
            truncated,
            note: Some(format!(
                "Read-only ODBC preview. The query timeout, rows, and cell text are bounded."
            )),
        })
    }
}

fn connect(dsn: &str) -> Result<Connection<'static>, String> {
    let environment = environment()
        .map_err(|_| "Windows ODBC could not be initialised on this computer.".to_string())?;
    let connection_string = format!("DSN={};", escape_attribute_value(dsn));
    environment
        .connect_with_connection_string(
            &connection_string,
            ConnectionOptions {
                login_timeout_sec: Some(LOGIN_TIMEOUT_SECONDS),
                ..ConnectionOptions::default()
            },
        )
        .map_err(odbc_connection_error)
}

/// ODBC 진단에는 연결 문자열이 들어 있을 수 있으므로, 드라이버 텍스트를 그대로 넘기지 않고
/// 작은 고정 분류만 사용자에게 보여 준다.
fn odbc_connection_error(error: impl Display) -> String {
    let detail = error.to_string().to_ascii_lowercase();
    if detail.contains("im002")
        || detail.contains("im003")
        || detail.contains("data source name not found")
        || detail.contains("driver could not be loaded")
    {
        "The configured Windows ODBC DSN or its x64 driver is unavailable. Confirm the DSN name and driver installation outside AIDA.".to_string()
    } else if detail.contains("28000")
        || detail.contains("login failed")
        || detail.contains("authentication")
        || detail.contains("access denied")
    {
        "The Windows ODBC DSN reached the database, but its read-only authentication was rejected. Update the driver-managed credentials or database permissions outside AIDA.".to_string()
    } else if detail.contains("certificate") || detail.contains("tls") || detail.contains("ssl") {
        "The Windows ODBC DSN could not establish the database TLS connection. Confirm the server certificate and driver TLS settings outside AIDA.".to_string()
    } else if detail.contains("08001")
        || detail.contains("08s01")
        || detail.contains("network")
        || detail.contains("connection refused")
        || detail.contains("timeout")
        || detail.contains("server is not found")
    {
        "The Windows ODBC DSN could not reach its database server. Confirm network, VPN, DNS, firewall, and server availability outside AIDA.".to_string()
    } else {
        "Unable to connect using this Windows ODBC DSN. Confirm its x64 driver, network access, and read-only authentication are configured outside AIDA.".to_string()
    }
}

fn discover_table(
    connection: &Connection<'_>,
    catalog: &str,
    schema: &str,
    table_name: &str,
    database_management_system: &str,
) -> Result<QueryableTable, String> {
    let mut columns = connection
        .columns(catalog, schema, table_name, "")
        .map_err(|_| format!("Unable to inspect columns for ODBC table '{}'.", table_name))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| {
            format!(
                "Unable to read column metadata for ODBC table '{}'.",
                table_name
            )
        })?
        .into_iter()
        .filter_map(|column| {
            let name = text_value(column.column_name.as_str().ok()?)?;
            if name.is_empty() {
                return None;
            }
            let data_type = text_value(column.type_name.as_str().ok()?)
                .filter(|data_type| !data_type.is_empty())
                .unwrap_or_else(|| "UNKNOWN".to_string());
            Some((column.ordinal_position, SourceField { name, data_type }))
        })
        .collect::<Vec<_>>();
    columns.sort_by_key(|(position, _)| *position);
    let fields = columns
        .into_iter()
        .map(|(_, field)| field)
        .collect::<Vec<_>>();
    if fields.is_empty() {
        return Err(format!("ODBC table '{table_name}' has no visible columns."));
    }

    let primary_key = connection
        .primary_keys(optional_name(catalog), optional_name(schema), table_name)
        .ok()
        .and_then(|rows| rows.collect::<Result<Vec<_>, _>>().ok())
        .unwrap_or_default()
        .into_iter()
        .filter_map(|row| Some((row.key_seq, text_value(row.column.as_str().ok()?)?)))
        .filter(|(_, column)| !column.is_empty())
        .collect::<Vec<_>>();
    let mut primary_key = primary_key;
    primary_key.sort_by_key(|(sequence, _)| *sequence);

    let foreign_keys = discover_foreign_keys(connection, catalog, schema, table_name);
    let indexes = discover_indexes(connection, schema, table_name, database_management_system);
    Ok(QueryableTable {
        name: table_name.to_string(),
        fields,
        relational_metadata: RelationalMetadata {
            catalog: catalog.to_string(),
            schema: schema.to_string(),
            table: table_name.to_string(),
            primary_key: primary_key.into_iter().map(|(_, column)| column).collect(),
            foreign_keys,
            indexes,
        },
    })
}

fn discover_indexes(
    connection: &Connection<'_>,
    schema: &str,
    table_name: &str,
    database_management_system: &str,
) -> Vec<IndexMetadata> {
    if !database_management_system
        .to_ascii_lowercase()
        .contains("postgresql")
    {
        return Vec::new();
    }
    let query = format!(
        "SELECT indexname, indexdef FROM pg_catalog.pg_indexes \
         WHERE schemaname = {} AND tablename = {} ORDER BY indexname",
        sql_string_literal(schema),
        sql_string_literal(table_name),
    );
    let Ok(Some(cursor)) = connection.execute(&query, (), Some(QUERY_TIMEOUT_SECONDS)) else {
        return Vec::new();
    };
    collect_wide_text_rows(cursor, MAX_INDEXES_PER_TABLE)
        .unwrap_or_default()
        .into_iter()
        .filter_map(|row| {
            let name = row.first()?.trim();
            (!name.is_empty()).then(|| IndexMetadata {
                name: name.to_string(),
                definition: row.get(1).cloned().unwrap_or_default(),
            })
        })
        .collect()
}

fn sql_string_literal(value: &str) -> String {
    format!("'{}'", value.replace('\'', "''"))
}

fn collect_wide_text_rows(
    mut cursor: impl Cursor,
    max_rows: usize,
) -> Result<Vec<Vec<String>>, String> {
    let column_count = usize::try_from(
        cursor
            .num_result_cols()
            .map_err(|_| "Unable to inspect ODBC result columns.".to_string())?,
    )
    .map_err(|_| "The ODBC result returned an invalid column count.".to_string())?;
    let buffers = ColumnarBuffer::new(
        (1..=column_count)
            .map(|column_number| {
                (
                    column_number as u16,
                    WCharColumn::new(max_rows, MAX_PREVIEW_CELL_CODE_UNITS),
                )
            })
            .collect(),
    );
    let mut row_set_cursor = cursor
        .bind_buffer(buffers)
        .map_err(|_| "Unable to bind the ODBC preview result.".to_string())?;
    let Some(batch) = row_set_cursor
        .fetch()
        .map_err(|_| "Unable to fetch the ODBC preview result.".to_string())?
    else {
        return Ok(Vec::new());
    };
    (0..batch.num_rows())
        .map(|row_index| {
            (0..batch.num_cols())
                .map(|column_index| wide_text_value(batch.column(column_index).get(row_index)))
                .collect()
        })
        .collect()
}

fn wide_text_value(value: Option<&[u16]>) -> Result<String, String> {
    value
        .map(String::from_utf16)
        .transpose()
        .map(|value| bounded_text(value.unwrap_or_default()))
        .map_err(|_| "The ODBC preview contains invalid UTF-16 text.".to_string())
}

fn discover_foreign_keys(
    connection: &Connection<'_>,
    catalog: &str,
    schema: &str,
    table_name: &str,
) -> Vec<ForeignKeyMetadata> {
    let rows = connection
        .foreign_keys("", "", "", catalog, schema, table_name)
        .ok()
        .and_then(|rows| rows.collect::<Result<Vec<_>, _>>().ok())
        .unwrap_or_default();
    let mut groups = BTreeMap::<String, (String, Vec<(i16, String, String)>)>::new();
    for row in rows {
        let Some(referenced_table) = row.pk_table.as_str().ok().and_then(text_value) else {
            continue;
        };
        let Some(column) = row.fk_column.as_str().ok().and_then(text_value) else {
            continue;
        };
        let Some(referenced_column) = row.pk_column.as_str().ok().and_then(text_value) else {
            continue;
        };
        let referenced_schema = row
            .pk_schema
            .as_str()
            .ok()
            .and_then(text_value)
            .unwrap_or_default();
        let referenced_catalog = row
            .pk_catalog
            .as_str()
            .ok()
            .and_then(text_value)
            .unwrap_or_default();
        let display_table =
            display_table_name(&referenced_catalog, &referenced_schema, &referenced_table);
        let foreign_key_name = row
            .fk_name
            .as_str()
            .ok()
            .and_then(text_value)
            .filter(|name| !name.is_empty())
            .unwrap_or_else(|| display_table.clone());
        let group_key = format!("{foreign_key_name}\u{0}{display_table}");
        let entry = groups
            .entry(group_key)
            .or_insert_with(|| (display_table, Vec::new()));
        entry.1.push((row.key_seq, column, referenced_column));
    }

    groups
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
        .collect()
}

fn validate_dsn(dsn: &str) -> Result<String, String> {
    let dsn = dsn.trim();
    if dsn.is_empty() || dsn.len() > 255 || dsn.contains(['=', ';', '\0']) || dsn.contains("://") {
        return Err("Enter the name of a configured Windows ODBC DSN, not a connection string or credentials.".to_string());
    }
    Ok(dsn.to_string())
}

fn text_value(value: Option<&str>) -> Option<String> {
    value.map(str::to_string)
}

fn optional_name(value: &str) -> Option<&str> {
    (!value.is_empty()).then_some(value)
}

fn display_table_name(catalog: &str, schema: &str, table: &str) -> String {
    [catalog, schema, table]
        .into_iter()
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join(".")
}

fn qualified_table_name(
    metadata: &RelationalMetadata,
    database_management_system: &str,
) -> Result<String, String> {
    let quote = identifier_quote(database_management_system);
    let parts = [&metadata.catalog, &metadata.schema, &metadata.table]
        .into_iter()
        .filter(|part| !part.is_empty())
        .map(|part| quote_identifier(part, quote))
        .collect::<Vec<_>>();
    if parts.is_empty() {
        return Err("The ODBC Data Source has no table identifier for preview.".to_string());
    }
    Ok(parts.join("."))
}

fn identifier_quote(database_management_system: &str) -> char {
    let name = database_management_system.to_ascii_lowercase();
    if name.contains("microsoft sql server") {
        '['
    } else if name.contains("mysql") || name.contains("mariadb") {
        '`'
    } else {
        '"'
    }
}

fn quote_identifier(identifier: &str, quote: char) -> String {
    let close_quote = if quote == '[' { ']' } else { quote };
    let escaped = identifier.replace(close_quote, &format!("{close_quote}{close_quote}"));
    format!("{quote}{escaped}{close_quote}")
}

fn preview_query(qualified_table: &str, database_management_system: &str) -> String {
    let limit = MAX_PREVIEW_ROWS + 1;
    let name = database_management_system.to_ascii_lowercase();
    if name.contains("microsoft sql server") {
        format!("SELECT TOP {limit} * FROM {qualified_table}")
    } else if name.contains("mysql")
        || name.contains("mariadb")
        || name.contains("postgresql")
        || name.contains("sqlite")
    {
        format!("SELECT * FROM {qualified_table} LIMIT {limit}")
    } else {
        format!("SELECT * FROM {qualified_table} FETCH FIRST {limit} ROWS ONLY")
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

#[cfg(test)]
mod tests {
    use super::odbc_connection_error;

    #[test]
    fn connection_errors_are_categorized_without_echoing_driver_diagnostics() {
        let dsn = odbc_connection_error("[IM002] DSN=finance;PWD=not-for-display");
        assert!(dsn.contains("DSN"));
        assert!(!dsn.contains("PWD"));

        let authentication = odbc_connection_error("[28000] Login failed");
        assert!(authentication.contains("authentication"));

        let tls = odbc_connection_error("certificate verify failed");
        assert!(tls.contains("TLS"));

        let network = odbc_connection_error("[08001] connection refused");
        assert!(network.contains("network"));
    }
}
