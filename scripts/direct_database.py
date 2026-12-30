"""AIDA의 host 기반 PostgreSQL, SQL Server, MySQL 읽기 전용 접근, 그리고 같은 경로로 부르는 BigQuery(``bigquery_source``).

연결 parameter는 IPC 경계에서 검증한다. 비밀번호는 런타임 연결을 열 때만 쓰고
결과나 오류에 돌려주지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence
import datetime
import os
import re
import ssl
import time
import weakref

from analysis_contracts import SourceField
from user_time import user_now
from analysis_models import (
    AnalysisCoverage,
    AnalysisError,
    AnalysisOperation,
    AnalysisPlan,
    AnalysisResult,
    AnalysisSource,
    SourceConnectionError,
    UnsupportedAnalysisError,
)
from odbc_executor import (
    OdbcSqlCompiler,
    _close_quietly,
    _result_count_statement,
    _rows_from_records,
    materialize_rdb_stage,
)


class DirectDatabaseProvider(str, Enum):
    POSTGRESQL = "POSTGRESQL"
    SQLSERVER = "SQLSERVER"
    MYSQL = "MYSQL"
    MARIADB = "MARIADB"
    # 클라우드 warehouse. 연결 설정·인증·실행은 bigquery_source가 맡고, 여기서는 RDB와 같은 입구를 준다.
    BIGQUERY = "BIGQUERY"


_PROVIDER_DIALECT = {
    DirectDatabaseProvider.POSTGRESQL: "postgresql",
    DirectDatabaseProvider.SQLSERVER: "sqlserver",
    DirectDatabaseProvider.MYSQL: "mysql",
    DirectDatabaseProvider.MARIADB: "mariadb",
    DirectDatabaseProvider.BIGQUERY: "bigquery",
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MAX_CA_CERTIFICATE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class DirectDatabaseConfig:
    provider: DirectDatabaseProvider
    host: str
    port: int
    database: str
    username: str
    ssl_mode: str
    # 서버 인증서에 서명한 CA의 선택적 PEM 파일(예: 회사 CA).
    # 비밀이 아니라 경로다. SQL Server는 대신 Windows 인증서 저장소를 쓴다.
    ca_certificate_path: str | None = None


def validate_direct_database_config(provider: Any, value: Any) -> Any:
    """비밀을 받지 않고, 저장해도 안전한 연결 parameter를 검증한다. BigQuery는 ``bigquery_source.BigQueryConfig``."""

    try:
        normalized_provider = DirectDatabaseProvider(str(provider).strip().upper())
    except ValueError as error:
        raise AnalysisError("Direct database provider must be PostgreSQL, SQL Server, MySQL, MariaDB, or BigQuery.") from error
    if normalized_provider == DirectDatabaseProvider.BIGQUERY:
        from bigquery_source import validate_bigquery_config

        return validate_bigquery_config(normalized_provider, value)
    if not isinstance(value, Mapping):
        raise AnalysisError("Direct database connection settings must be an object.")
    required = {"host", "port", "database", "username", "sslMode"}
    if not required <= set(value) <= required | {"caCertificatePath"}:
        raise AnalysisError("Direct database settings contain missing or unsupported fields.")
    host = _required_text(value, "host", 255)
    database = _required_text(value, "database", 255)
    username = _required_text(value, "username", 255)
    port = value.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise AnalysisError("Direct database port must be an integer from 1 to 65535.")
    ssl_mode = value.get("sslMode")
    allowed_ssl_modes = {
        DirectDatabaseProvider.POSTGRESQL: {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"},
        DirectDatabaseProvider.MYSQL: {"disabled", "required", "verify_ca", "verify_identity"},
        DirectDatabaseProvider.MARIADB: {"disabled", "required", "verify_ca", "verify_identity"},
        # "trust_server_certificate"는 연결을 암호화하지만 인증서 검증을 건너뛴다
        # (자체 서명한 개발·내부 서버). 명시적으로 골라야 한다.
        DirectDatabaseProvider.SQLSERVER: {"required", "trust_server_certificate"},
    }
    if not isinstance(ssl_mode, str) or ssl_mode not in allowed_ssl_modes[normalized_provider]:
        raise AnalysisError("Direct database TLS mode is invalid for this provider.")
    if any(";" in part or "=" in part for part in (host, database, username)):
        raise AnalysisError("Direct database settings contain unsupported connection-string characters.")
    ca_certificate_path = value.get("caCertificatePath")
    if ca_certificate_path is not None:
        if normalized_provider == DirectDatabaseProvider.SQLSERVER:
            raise AnalysisError("SQL Server verifies certificates through the Windows certificate store; a CA certificate file is not supported.")
        ca_certificate_path = _validated_ca_certificate(ca_certificate_path)
    return DirectDatabaseConfig(normalized_provider, host, port, database, username, ssl_mode, ca_certificate_path)


def _validated_ca_certificate(value: Any) -> str:
    """절대 경로로 주어진, 존재하는 작은 PEM 인증서 파일만 받는다."""

    if not isinstance(value, str) or not value or len(value) > 1024 or _CONTROL.search(value) or not os.path.isabs(value):
        raise AnalysisError("The CA certificate file must be an absolute file path.")
    try:
        if not os.path.isfile(value) or os.path.getsize(value) > _MAX_CA_CERTIFICATE_BYTES:
            raise AnalysisError("The CA certificate file was not found or is larger than 1 MB.")
        with open(value, "rb") as handle:
            is_pem = b"-----BEGIN CERTIFICATE-----" in handle.read(_MAX_CA_CERTIFICATE_BYTES)
    except OSError as error:
        raise AnalysisError("The CA certificate file could not be read.") from error
    if not is_pem:
        raise AnalysisError("The CA certificate file must be a PEM certificate (.crt or .pem).")
    return value


def direct_config_payload(config: Any) -> Mapping[str, Any]:
    """저장과 런타임 payload에 쓸 비밀 아닌 필드만 돌려준다."""

    if config.provider == DirectDatabaseProvider.BIGQUERY:
        from bigquery_source import config_payload

        return config_payload(config)
    payload: dict[str, Any] = {
        "host": config.host,
        "port": config.port,
        "database": config.database,
        "username": config.username,
        "sslMode": config.ssl_mode,
    }
    if config.ca_certificate_path is not None:
        payload["caCertificatePath"] = config.ca_certificate_path
    return payload


# 이 프로세스가 연 연결. 마감을 넘겨 멈춘 실행이 statement timeout을 기다리지 않고
# 서버에 실행 중인 문장을 멈춰 달라고 요청할 수 있게 한다(sidecar._stop_overrun).
_OPEN_CONNECTIONS: "weakref.WeakSet[Any]" = weakref.WeakSet()
CANCEL_TIMEOUT_SECONDS = 3.0


def cancel_open_queries() -> int:
    """이 프로세스가 연 모든 연결의 문장을 멈춰 달라고 서버에 요청하고, 요청한 수를 돌려준다.
    PostgreSQL(psycopg)에는 이를 위한 cancel 요청이 있다. PyMySQL과 pyodbc에는 없으므로 문장은
    실행 시간 한도(질의마다 설정하는 MAX_EXECUTION_TIME / max_statement_time)나 연결이 끊길 때 끝난다."""
    asked = 0
    for connection in list(_OPEN_CONNECTIONS):
        if getattr(connection, "closed", False):
            continue
        try:
            if hasattr(connection, "cancel_safe"):
                connection.cancel_safe(timeout=CANCEL_TIMEOUT_SECONDS)
            elif hasattr(connection, "cancel"):
                connection.cancel()
            else:
                continue
            asked += 1
        except Exception:  # noqa: BLE001 - best effort while the process is being stopped
            pass
    return asked


# SQL Server에서 계정이 데이터나 schema를 바꿀 수 있게 하는 데이터베이스 수준 권한.
_SQLSERVER_WRITE_RIGHTS = ("INSERT", "UPDATE", "DELETE", "ALTER", "CONTROL", "CREATE TABLE", "CREATE VIEW", "CREATE PROCEDURE",
                           "CREATE FUNCTION", "CREATE SCHEMA", "EXECUTE")
_SQLSERVER_WRITE_ROLES = ("db_owner", "db_datawriter", "db_ddladmin")
# 문장당 확인하는 테이블 수(VALUES 목록에 대한 HAS_PERMS_BY_NAME).
_PERMISSION_BATCH = 100


def sqlserver_write_access(config: "DirectDatabaseConfig", password: str, tables: Sequence[str]) -> bool:
    """SQL Server 계정이 데이터나 schema를 바꿀 수 있으면 True: 쓰기 가능한 서버·데이터베이스 역할,
    _SQLSERVER_WRITE_RIGHTS의 데이터베이스 수준 권한, 또는 ``tables`` 중 하나에 대한 INSERT/UPDATE/DELETE.
    SQL Server 세션은 연결에서 읽기 전용으로 만들 수 없으므로(read-only intent는 라우팅만 한다), 모델이 쓴 질의는
    쓸 수 없는 계정에서만 그곳에서 돈다(sql_runner.engine_for). 모든 확인은 읽기만 하고 아무것도 바꾸지 않는다.
    서버가 NULL로 답한 확인(0과 달리 알 수 없음)은 AnalysisError를 낸다. 그 계정을 쓸 수 없는 계정으로
    보지 않는다."""
    connection = open_direct_database(config, password)
    try:
        cursor = connection.cursor()
        checks = ["IS_SRVROLEMEMBER('sysadmin')", *(f"IS_MEMBER('{role}')" for role in _SQLSERVER_WRITE_ROLES),
                  *(f"HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', '{right}')" for right in _SQLSERVER_WRITE_RIGHTS)]
        cursor.execute("SELECT " + ", ".join(checks))
        answers = tuple(cursor.fetchone() or ())
        if any(value == 1 for value in answers):
            return True
        if len(answers) != len(checks) or any(value is None for value in answers):
            raise AnalysisError("The SQL Server account's rights could not be checked.")
        names = list(dict.fromkeys(tables))
        for start in range(0, len(names), _PERMISSION_BATCH):
            batch = names[start:start + _PERMISSION_BATCH]
            values = ", ".join("(?)" for _ in batch)
            cursor.execute(
                "SELECT COUNT(CASE WHEN can_insert = 1 OR can_update = 1 OR can_delete = 1 THEN 1 END), "
                "COUNT(CASE WHEN can_insert IS NULL OR can_update IS NULL OR can_delete IS NULL THEN 1 END) FROM ("
                "SELECT HAS_PERMS_BY_NAME(name, 'OBJECT', 'INSERT') AS can_insert, HAS_PERMS_BY_NAME(name, 'OBJECT', 'UPDATE') AS can_update, "
                "HAS_PERMS_BY_NAME(name, 'OBJECT', 'DELETE') AS can_delete FROM (VALUES " + values + ") AS checked(name)) AS rights",
                tuple(batch),
            )
            writable, unknown = (tuple(cursor.fetchone() or ()) + (None, None))[:2]
            if writable is None or unknown is None:
                raise AnalysisError("The SQL Server account's rights could not be checked.")
            if int(writable) > 0:
                return True
            if int(unknown) > 0:
                raise AnalysisError("The SQL Server account's rights on a table could not be checked.")
        return False
    except AnalysisError:
        raise
    except Exception as error:
        raise AnalysisError(_connection_failure_message(config.provider, error)) from error
    finally:
        try:
            connection.rollback()
        except Exception:  # noqa: BLE001
            pass
        _close_quietly(connection)


def _remember(connection: Any) -> Any:
    try:
        _OPEN_CONNECTIONS.add(connection)
    except TypeError:  # 약한 참조를 걸 수 없는 드라이버 객체는 그냥 추적하지 않는다
        pass
    return connection


_UTC_OFFSET = re.compile(r"^[+-](0\d|1[0-4]):[0-5]\d$")


def session_utc_offset() -> str:
    """지금 사용자의 UTC offset("+09:00"): 시스템 값이며, planner가 "now"를 읽는 것과 같은 시계다."""
    offset = user_now().utcoffset() or datetime.timedelta(0)
    minutes = int(offset.total_seconds() // 60)
    return f"{'-' if minutes < 0 else '+'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def etc_time_zone(offset: str) -> str | None:
    """정시 offset("+09:00")의 IANA 이름: "UTC" 또는 "Etc/GMT-9"(UTC+9, POSIX 부호는 반대). 정시가 아니면 그런 이름이 없어 None."""
    hours, minutes = int(offset[1:3]), int(offset[4:6])
    if minutes:
        return None
    if not hours:
        return "UTC"
    return f"Etc/GMT{'-' if offset[0] == '+' else '+'}{hours}"


def _postgresql_time_zone(offset: str) -> str:
    """정시 offset은 Etc 시간대로 바꾸고(`etc_time_zone`), 드라이버가 이를 다시 Python 시간대로 바꾼다.
    그 밖의 offset은 서버도 같은 방식으로 읽는 POSIX 시간대("<+05:30>-05:30")로 바꾼다."""
    named = etc_time_zone(offset)
    if named is None:
        return f"<{offset}>{'-' if offset[0] == '+' else '+'}{offset[1:]}"
    return named


def open_direct_database(config: DirectDatabaseConfig, password: str) -> Any:
    """사용자 시간대의 읽기 전용 세션(PostgreSQL, MySQL, MariaDB): AIDA나 모델이 돌리는 모든 질의는
    "now"와 모든 기간이 주어지는 사용자 현지 시각으로 비교하고, 날짜로 자르고, 시간대 있는 시간
    (timestamptz, MySQL TIMESTAMP)을 돌려준다. 모델은 그런 시간을 손으로 옮기지 않으므로 어떤 질의도
    두 번 옮기지 않는다. SQL Server에는 세션 시간대가 없다(datetimeoffset은 자기 offset을 유지한다).
    BigQuery는 질의마다 사용자 시간대와 dry run 검사를 거는 연결(``bigquery_source.connect``)이다. ``password``는 서비스 계정
    키이고, 이 PC의 gcloud 로그인을 쓰면 비어 있다."""
    if config.provider == DirectDatabaseProvider.BIGQUERY:
        from bigquery_source import connect

        return _remember(connect(config, password or None))
    if not isinstance(password, str) or not password or len(password) > 4096:
        raise AnalysisError("Direct database password must contain 1 to 4096 characters.")
    offset = session_utc_offset()
    if not _UTC_OFFSET.match(offset):
        raise AnalysisError("The time zone offset is not valid.")
    try:
        if config.provider == DirectDatabaseProvider.POSTGRESQL:
            import psycopg

            # CA 파일이 있으면 libpq가 인증서 체인을 검증한다(verify-ca/verify-full. 그냥
            # "require"도 root 인증서가 주어지면 검증한다).
            ca = {"sslrootcert": config.ca_certificate_path} if config.ca_certificate_path else {}
            connection = psycopg.connect(
                host=config.host,
                port=config.port,
                dbname=config.database,
                user=config.username,
                password=password,
                sslmode=config.ssl_mode,
                connect_timeout=10,
                options=f"-c default_transaction_read_only=on -c TimeZone={_postgresql_time_zone(offset)}",
                **ca,
            )
        elif config.provider in {DirectDatabaseProvider.MYSQL, DirectDatabaseProvider.MARIADB}:
            import pymysql

            tls = _mysql_tls_options(config.ssl_mode, config.ca_certificate_path)
            options = dict(
                host=config.host,
                port=config.port,
                database=config.database,
                user=config.username,
                password=password,
                connect_timeout=10,
                read_timeout=60,
                write_timeout=10,
                autocommit=False,
                **tls,
            )
            try:
                connection = pymysql.connect(**options)
            except AttributeError:
                # PyMySQL 2.2.8은 caching_sha2_password의 RSA 전체 인증 마지막 packet을
                # 버린다(TLS 없이, 서버가 계정을 캐시하기 전에만 쓰임). 서버는 이미
                # 로그인을 받아들였으므로, 재시도는
                # 캐시된 빠른 경로를 탄다.
                if config.ssl_mode != "disabled":
                    raise
                connection = pymysql.connect(**options)
            cursor = connection.cursor()
            try:
                cursor.execute("SET SESSION TRANSACTION READ ONLY")
                # 위에서 검사한 literal(_UTC_OFFSET).
                cursor.execute(f"SET SESSION time_zone = '{offset}'")
            finally:
                _close_quietly(cursor)
        else:
            import pyodbc

            driver = _sqlserver_odbc_driver(pyodbc.drivers())

            connection_string = ";".join(
                (
                    f"DRIVER={_connection_string_value(driver)}",
                    f"Server={_connection_string_value(_sqlserver_endpoint(config.host, config.port))}",
                    f"Database={_connection_string_value(config.database)}",
                    f"UID={_connection_string_value(config.username)}",
                    f"PWD={_connection_string_value(password)}",
                    "Encrypt=yes",
                    f"TrustServerCertificate={'yes' if config.ssl_mode == 'trust_server_certificate' else 'no'}",
                    "ApplicationIntent=ReadOnly",
                    "Connection Timeout=10",
                )
            )
            connection = pyodbc.connect(connection_string, timeout=10, autocommit=False)
        return _remember(connection)
    except AnalysisError:
        raise
    except ImportError as error:
        raise UnsupportedAnalysisError(
            f"The packaged sidecar does not include the {config.provider.value} database driver."
        ) from error
    except Exception as error:
        # 드라이버 예외 텍스트에 host, 계정, 비밀번호가 들어 있을 수 있다.
        message = _connection_failure_message(config.provider, error)
        if config.ssl_mode == "disabled" and "authentication" in message:
            # MySQL/MariaDB는 TLS 전용 계정의 암호화 안 된 로그인에 그냥 "access denied"로 답하므로,
            # 사용자가 고른 TLS 모드를 가능한 원인으로 가리킨다.
            message += " If the server requires encrypted connections, choose a TLS mode other than disabled."
        raise SourceConnectionError(message) from error


def test_direct_database_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    config, password = _connection_payload(payload)
    connection = open_direct_database(config, password)
    try:
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT 1")
            row = cursor.fetchone()
            if row is None or row[0] != 1:
                raise AnalysisError("The database connection check returned an unexpected result.")
        finally:
            _close_quietly(cursor)
    finally:
        _close_quietly(connection)
    return {"provider": config.provider.value, "connected": True}


def discover_direct_database_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    config, password = _connection_payload(payload)
    if config.provider == DirectDatabaseProvider.BIGQUERY:
        from bigquery_source import discover_tables

        return {"provider": config.provider.value, "tables": discover_tables(config, password or None)}
    connection = open_direct_database(config, password)
    try:
        tables = _discover_tables(connection, config)
    except AnalysisError:
        raise
    except Exception as error:
        raise AnalysisError(_connection_failure_message(config.provider, error, discovery=True)) from error
    finally:
        _close_quietly(connection)
    return {"provider": config.provider.value, "tables": tables}


def direct_database_preview_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    config, password = _connection_payload(payload)
    source_id = payload.get("sourceId")
    page = payload.get("page")
    table = payload.get("table")
    if not isinstance(source_id, str) or not source_id or len(source_id) > 128:
        raise AnalysisError("The database preview source reference is invalid.")
    if not isinstance(page, int) or isinstance(page, bool) or not 0 <= page <= 1_000_000:
        raise AnalysisError("The database preview page is outside the supported range.")
    if not isinstance(table, Mapping):
        raise AnalysisError("The database preview table metadata is invalid.")
    schema = _required_text(table, "schema", 255)
    table_name = _required_text(table, "table", 255)
    raw_fields = table.get("fields")
    if not isinstance(raw_fields, Sequence) or isinstance(raw_fields, (str, bytes)) or not raw_fields or len(raw_fields) > 2048:
        raise AnalysisError("The database preview column metadata is invalid.")
    fields: list[Mapping[str, str]] = []
    names: set[str] = set()
    for field in raw_fields:
        if not isinstance(field, Mapping):
            raise AnalysisError("The database preview column metadata is invalid.")
        name = _required_text(field, "name", 255)
        data_type = _required_text(field, "dataType", 128)
        if name in names:
            raise AnalysisError("The database preview contains duplicate column names.")
        names.add(name)
        fields.append({"name": name, "dataType": data_type})

    quote = _quote_identifier(config.provider)
    selected_columns = ", ".join(quote(field["name"]) for field in fields)
    qualified_table = f"{quote(schema)}.{quote(table_name)}"
    limit = 101
    offset = page * 100
    if config.provider == DirectDatabaseProvider.BIGQUERY:
        statement = f"SELECT {selected_columns} FROM {qualified_table} LIMIT ? OFFSET ?"
        parameters = (limit, offset)
    elif config.provider == DirectDatabaseProvider.SQLSERVER:
        statement = (
            f"SELECT {selected_columns} FROM {qualified_table} "
            "ORDER BY (SELECT NULL) OFFSET ? ROWS FETCH NEXT ? ROWS ONLY"
        )
        parameters = (offset, limit)
    else:
        statement = f"SELECT {selected_columns} FROM {qualified_table} LIMIT %s OFFSET %s"
        parameters = (limit, offset)

    connection = open_direct_database(config, password)
    try:
        cursor = connection.cursor()
        try:
            cursor.execute(statement, parameters)
            records = cursor.fetchmany(limit)
        finally:
            _close_quietly(cursor)
    except (AnalysisError, MemoryError, OSError):
        raise
    except Exception as error:
        raise AnalysisError(_connection_failure_message(config.provider, error, discovery=True)) from error
    finally:
        _close_quietly(connection)

    has_more = len(records) > 100
    visible = records[:100]
    rows = []
    for record in visible:
        if len(record) != len(fields):
            raise AnalysisError("The database preview returned an unexpected row shape.")
        rows.append([_preview_value_text(value) for value in record])
    return {
        "sourceId": source_id,
        "presentation": "TABLE",
        "page": page,
        "pageSize": 100,
        "columns": fields,
        "rows": rows,
        "rowEstimate": None,
        "truncated": has_more,
        "note": "Read-only database preview; the total row count was not computed.",
    }


def _discover_tables(connection: Any, config: DirectDatabaseConfig) -> list[Mapping[str, Any]]:
    cursor = connection.cursor()
    try:
        if config.provider == DirectDatabaseProvider.POSTGRESQL:
            cursor.execute(
                "SELECT table_catalog, table_schema, table_name FROM information_schema.tables "
                "WHERE table_type = %s AND table_schema NOT IN (%s, %s) ORDER BY table_schema, table_name",
                ("BASE TABLE", "pg_catalog", "information_schema"),
            )
        elif config.provider in {DirectDatabaseProvider.MYSQL, DirectDatabaseProvider.MARIADB}:
            cursor.execute(
                "SELECT table_schema, table_schema, table_name FROM information_schema.tables "
                "WHERE table_type = %s AND table_schema = %s ORDER BY table_name",
                ("BASE TABLE", config.database),
            )
        else:
            cursor.execute(
                "SELECT TABLE_CATALOG, TABLE_SCHEMA, TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_SCHEMA, TABLE_NAME"
            )
        table_rows = cursor.fetchall()
    finally:
        _close_quietly(cursor)

    results: list[Mapping[str, Any]] = []
    for catalog, schema, table in table_rows:
        if not all(isinstance(value, str) and value for value in (schema, table)):
            continue
        fields = _discover_fields(connection, config, str(schema), str(table))
        if not fields:
            continue
        names = {field["name"] for field in fields}
        primary_key = [column for column in _discover_primary_key(connection, config, str(schema), str(table)) if column in names]
        foreign_keys = [key for key in _discover_foreign_keys(connection, config, str(schema), str(table)) if set(key["columns"]) <= names]
        results.append(
            {
                "catalog": str(catalog or ""),
                "schema": str(schema),
                "table": str(table),
                "fields": fields,
                **({"primaryKey": primary_key} if primary_key else {}),
                **({"foreignKeys": foreign_keys} if foreign_keys else {}),
            }
        )
    return results


def _discover_primary_key(connection: Any, config: DirectDatabaseConfig, schema: str, table: str) -> list[str]:
    """테이블의 primary key 컬럼, 키 순서대로. 카탈로그에 없거나 읽을 수 없으면 비어 있어서
    발견이 이것 때문에 실패하지 않는다. 각 DBMS에 읽기 전용 계정이 키를 볼 수 있는 곳을 묻는다
    (information_schema.table_constraints는 PostgreSQL과 MariaDB에서 SELECT만 가진 계정에게 키를 숨긴다)."""
    if config.provider == DirectDatabaseProvider.POSTGRESQL:
        statement = (
            "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
            "WHERE i.indisprimary AND i.indrelid = (quote_ident(%s) || '.' || quote_ident(%s))::regclass "
            "ORDER BY array_position(i.indkey::int2[], a.attnum)"
        )
    elif config.provider in {DirectDatabaseProvider.MYSQL, DirectDatabaseProvider.MARIADB}:
        statement = (
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s AND column_key = 'PRI' ORDER BY ordinal_position"
        )
    else:
        statement = (
            "SELECT kcu.COLUMN_NAME FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
            "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu ON tc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME "
            "AND tc.TABLE_SCHEMA = kcu.TABLE_SCHEMA AND tc.TABLE_NAME = kcu.TABLE_NAME "
            "WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY' AND tc.TABLE_SCHEMA = ? AND tc.TABLE_NAME = ? "
            "ORDER BY kcu.ORDINAL_POSITION"
        )
    cursor = connection.cursor()
    try:
        cursor.execute(statement, (schema, table))
        return [str(row[0]) for row in cursor.fetchall() if row and isinstance(row[0], str)]
    except Exception:  # noqa: BLE001 - a key the catalog does not show is simply unknown
        return []
    finally:
        _close_quietly(cursor)


def _discover_foreign_keys(connection: Any, config: DirectDatabaseConfig, schema: str, table: str) -> list[Mapping[str, Any]]:
    """데이터베이스가 테이블에 선언한 관계: ``[{columns, referencedTable, referencedColumns}]``.
    foreign key마다 컬럼 순서대로 항목 하나이며, ``referencedTable``은 ``schema.table``(질의가 쓰는 이름)이다.
    카탈로그에서만 읽고(행 없음), 선언이 없거나 계정이 볼 수 없으면 비어 있어서
    발견이 이것 때문에 실패하지 않는다."""
    if config.provider == DirectDatabaseProvider.POSTGRESQL:
        # pg_constraint는 information_schema의 constraint view와 달리 어떤 계정이든 읽을 수 있다.
        statement = (
            "SELECT con.conname, a.attname, rn.nspname, rc.relname, ra.attname FROM pg_constraint con "
            "CROSS JOIN LATERAL unnest(con.conkey, con.confkey) WITH ORDINALITY AS k(col, refcol, ord) "
            "JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.col "
            "JOIN pg_class rc ON rc.oid = con.confrelid JOIN pg_namespace rn ON rn.oid = rc.relnamespace "
            "JOIN pg_attribute ra ON ra.attrelid = con.confrelid AND ra.attnum = k.refcol "
            "WHERE con.contype = 'f' AND con.conrelid = (quote_ident(%s) || '.' || quote_ident(%s))::regclass "
            "ORDER BY con.conname, k.ord"
        )
    elif config.provider in {DirectDatabaseProvider.MYSQL, DirectDatabaseProvider.MARIADB}:
        statement = (
            "SELECT constraint_name, column_name, referenced_table_schema, referenced_table_name, referenced_column_name "
            "FROM information_schema.key_column_usage WHERE table_schema = %s AND table_name = %s "
            "AND referenced_table_name IS NOT NULL ORDER BY constraint_name, ordinal_position"
        )
    else:
        statement = (
            "SELECT fk.name, pc.name, rs.name, rt.name, rc.name FROM sys.foreign_key_columns fkc "
            "JOIN sys.foreign_keys fk ON fk.object_id = fkc.constraint_object_id "
            "JOIN sys.columns pc ON pc.object_id = fkc.parent_object_id AND pc.column_id = fkc.parent_column_id "
            "JOIN sys.tables rt ON rt.object_id = fkc.referenced_object_id JOIN sys.schemas rs ON rs.schema_id = rt.schema_id "
            "JOIN sys.columns rc ON rc.object_id = fkc.referenced_object_id AND rc.column_id = fkc.referenced_column_id "
            "WHERE fkc.parent_object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?)) ORDER BY fk.name, fkc.constraint_column_id"
        )
    cursor = connection.cursor()
    try:
        cursor.execute(statement, (schema, table))
        rows = cursor.fetchall()
    except Exception:  # noqa: BLE001 - a relationship the catalog does not show is simply unknown
        return []
    finally:
        _close_quietly(cursor)
    keys: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not row or len(row) < 5 or not all(isinstance(value, str) and value for value in row[:5]):
            continue
        name, column, referenced_schema, referenced_table, referenced_column = (str(value) for value in row[:5])
        key = keys.setdefault(name, {"columns": [], "referencedTable": f"{referenced_schema}.{referenced_table}", "referencedColumns": []})
        key["columns"].append(column)
        key["referencedColumns"].append(referenced_column)
    return list(keys.values())


def _discover_fields(connection: Any, config: DirectDatabaseConfig, schema: str, table: str) -> list[Mapping[str, str]]:
    cursor = connection.cursor()
    try:
        if config.provider == DirectDatabaseProvider.SQLSERVER:
            cursor.execute(
                "SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? ORDER BY ORDINAL_POSITION",
                (schema, table),
            )
        elif config.provider == DirectDatabaseProvider.POSTGRESQL:
            cursor.execute(
                "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                (schema, table),
            )
        else:
            cursor.execute(
                "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                (schema, table),
            )
        return [
            {"name": str(name), "dataType": _safe_data_type(str(data_type))}
            for name, data_type in cursor.fetchall()
            if isinstance(name, str) and isinstance(data_type, str)
        ]
    finally:
        _close_quietly(cursor)


def execute_direct_database(
    engine: Any,
    plan: AnalysisPlan,
    source: AnalysisSource,
    executor: Any,
    page: int,
    include_row_count: bool,
) -> AnalysisResult:
    if source.database_config is None or source.database_password is None:
        raise AnalysisError("The direct database connection is no longer available.")
    config = validate_direct_database_config(source.dialect, source.database_config)
    marker = _parameter_marker(config.provider)
    compiler = OdbcSqlCompiler(plan, source, parameter_marker=marker)
    statement, parameters = compiler.compile()
    count_statement = _result_count_statement(statement)
    engine.guard.validate_compiled_sql(statement)
    engine.guard.validate_compiled_sql(compiler.source_count_sql)
    engine.guard.validate_compiled_sql(count_statement)

    started = time.monotonic()
    connection = open_direct_database(config, source.database_password)
    try:
        source_count = _direct_scalar(connection, compiler.source_count_sql, ()) if include_row_count else 0
        row_count = _direct_scalar(connection, count_statement, parameters) if include_row_count else 0
        fetch_limit = plan.result_limit if include_row_count else plan.result_limit + 1
        bounded_statement, pagination_parameters = compiler.dialect.bounded_statement(
            statement,
            row_limit=fetch_limit,
            page=page,
            page_size=plan.result_limit,
            order_by=compiler.result_order_by,
        )
        if bounded_statement is None:
            raise UnsupportedAnalysisError("Direct database paging is unavailable for this provider.")
        engine.guard.validate_compiled_sql(bounded_statement)
        cursor = connection.cursor()
        try:
            cursor.execute(bounded_statement, tuple([*parameters, *pagination_parameters]))
            columns = tuple(column[0] for column in cursor.description or ())
            records = tuple(cursor.fetchmany(fetch_limit))
        finally:
            _close_quietly(cursor)
    except (AnalysisError, MemoryError, OSError):
        raise
    except Exception as error:
        raise AnalysisError(_connection_failure_message(config.provider, error)) from error
    finally:
        _close_quietly(connection)
    visible = records[: plan.result_limit]
    return AnalysisResult(
        source_ids=plan.source_ids,
        executor=executor.name,
        columns=columns,
        rows=_rows_from_records(columns, visible),
        row_limit=plan.result_limit,
        truncated=(page + 1) * plan.result_limit < row_count if include_row_count else len(records) > plan.result_limit,
        scanned_rows=source_count,
        scan_limited=False,
        applied_operations=tuple(operation.operation for operation in plan.operations),
        coverage=AnalysisCoverage.FULL,
        execution_detail={
            "engine": "direct-database",
            "provider": config.provider.value,
            "dialect": compiler.dialect.key,
            "statement": statement,
            "page": page,
            "row_count_computed": include_row_count,
            "read_only": True,
            "pagination": compiler.dialect.pagination,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
        },
        row_count=row_count if include_row_count else 0,
    )


def materialize_direct_database_stage(connection: Any, engine: Any, plan: AnalysisPlan, source: AnalysisSource, index: int, directory: str):
    """여러 소스 join을 위해 direct RDB 소스 축약을 통째로 단계에 올린다."""

    if source.database_config is None or source.database_password is None:
        raise AnalysisError("The direct database connection is no longer available.")
    config = validate_direct_database_config(source.dialect, source.database_config)
    password = source.database_password
    marker = _parameter_marker(config.provider)
    return materialize_rdb_stage(
        connection,
        engine,
        plan,
        source,
        index,
        directory,
        compiler=OdbcSqlCompiler(plan, source, parameter_marker=marker),
        open_remote=lambda: open_direct_database(config, password),
        failure_message=lambda error: _connection_failure_message(config.provider, error),
    )


def _parameter_marker(provider: DirectDatabaseProvider) -> str:
    return "?" if provider in {DirectDatabaseProvider.SQLSERVER, DirectDatabaseProvider.BIGQUERY} else "%s"


def _connection_payload(payload: Mapping[str, Any]) -> tuple[Any, str]:
    provider = payload.get("provider")
    config = validate_direct_database_config(provider, payload.get("connection"))
    password = payload.get("password")
    if config.provider == DirectDatabaseProvider.BIGQUERY:
        # 서비스 계정 키, 또는 이 PC의 gcloud 로그인이면 빈 값(bigquery_source가 종류와 맞는지 본다).
        if password is None:
            return config, ""
        if not isinstance(password, str) or len(password) > 65536:
            raise AnalysisError("The Google Cloud key is invalid.")
        return config, password
    if not isinstance(password, str) or not password or len(password) > 4096:
        raise AnalysisError("Direct database password must contain 1 to 4096 characters.")
    return config, password


def _direct_scalar(connection: Any, statement: str, parameters: Sequence[Any]) -> int:
    cursor = connection.cursor()
    try:
        cursor.execute(statement, tuple(parameters))
        row = cursor.fetchone()
        if row is None:
            raise AnalysisError("The database returned no count result.")
        return int(row[0])
    finally:
        _close_quietly(cursor)


def _required_text(value: Mapping[str, Any], name: str, max_length: int) -> str:
    item = value.get(name)
    if not isinstance(item, str) or not item or item != item.strip() or len(item) > max_length or _CONTROL.search(item):
        raise AnalysisError(f"Direct database {name} must be a non-empty value without control characters.")
    return item


def _mysql_tls_options(ssl_mode: str, ca_certificate_path: str | None = None) -> Mapping[str, Any]:
    """표준 의미를 가진 MySQL/MariaDB 모드.

    disabled: TLS 없음(그렇지 않으면 PyMySQL이 기회가 되면 올린다).
    required: 암호화, 인증서 검증 안 함(자체 서명 서버).
    verify_ca: 체인 검증. verify_identity: 체인과 host 이름 검증.
    CA 파일이 주어지면 그것만 신뢰하는 root다.
    """
    if ssl_mode == "disabled":
        return {"ssl_disabled": True}
    if ssl_mode == "required":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return {"ssl": context}
    context = ssl.create_default_context(cafile=ca_certificate_path) if ca_certificate_path else ssl.create_default_context()
    context.check_hostname = ssl_mode == "verify_identity"
    context.verify_mode = ssl.CERT_REQUIRED
    return {"ssl": context}


def _quote_identifier(provider: DirectDatabaseProvider):
    def quote(identifier: str) -> str:
        if provider in {DirectDatabaseProvider.MYSQL, DirectDatabaseProvider.MARIADB}:
            return "`" + identifier.replace("`", "``") + "`"
        if provider == DirectDatabaseProvider.BIGQUERY:
            from bigquery_source import quote_identifier

            return quote_identifier(identifier)
        if provider == DirectDatabaseProvider.SQLSERVER:
            return "[" + identifier.replace("]", "]]") + "]"
        return '"' + identifier.replace('"', '""') + '"'

    return quote


def _preview_value_text(value: Any) -> str:
    if value is None:
        return ""
    formatter = getattr(value, "isoformat", None)
    if callable(formatter):
        try:
            return formatter()
        except Exception:
            pass
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def _sqlserver_endpoint(host: str, port: int) -> str:
    return f"tcp:{host},{port}"


def _sqlserver_odbc_driver(installed_drivers: Sequence[str]) -> str:
    for candidate in ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server"):
        if candidate in installed_drivers:
            return candidate
    raise UnsupportedAnalysisError(
        "Install Microsoft ODBC Driver 18 or 17 for SQL Server to connect directly."
    )


def _connection_string_value(value: str) -> str:
    return "{" + value.replace("}", "}}") + "}"


def _safe_data_type(value: str) -> str:
    return value[:128]


# 연결이 맺어진 뒤 끊겼을 때(서버 재시작, 관리자 종료, VPN 끊김) 엔진이 돌려주는 코드. SQLSTATE class 08(연결 예외)은 모두 같다.
# PostgreSQL SQLSTATE, MySQL·MariaDB 클라이언트 오류 번호, SQL Server 오류 번호(596: 세션이 종료됨).
_CONNECTION_LOST_CODES = {
    DirectDatabaseProvider.POSTGRESQL: frozenset({"57P01", "57P02", "57P03"}),
    DirectDatabaseProvider.MYSQL: frozenset({"2006", "2013"}),
    DirectDatabaseProvider.MARIADB: frozenset({"2006", "2013"}),
    DirectDatabaseProvider.SQLSERVER: frozenset({"596"}),
}
# ODBC 드라이버는 DBMS의 오류 번호를 진단 문장마다 그 끝에 적는다("... exceeded (3024) (SQLExecDirectW)", "...; ... kill state. (596)").
_ODBC_NATIVE_CODE = re.compile(r"\((\d+)\)(?: \(SQL\w+\))?(?=;|$)")
# 코드 없이 문장만 오는 경우(psycopg가 소켓이 끊긴 것을 알릴 때 등)의 드라이버 텍스트와, 서버 쪽 접근 규칙에 대한 드라이버 텍스트.
_CONNECTION_LOST_TEXTS = (
    "server closed the connection unexpectedly",
    "terminating connection",
    "consuming input failed",
    "ssl syscall error",
    "connection already closed",
    "lost connection to mysql server",
    "mysql server has gone away",
    "communication link failure",
    "connection may have been terminated by the server",
    "session is in the kill state",
)
_ACCESS_RULE_TEXTS = (
    "pg_hba.conf",
    "is not allowed to connect to this mysql server",
    "is not allowed to connect to this mariadb server",
    "insecure transport are prohibited",
)


def driver_error_codes(error: BaseException) -> frozenset[str]:
    """드라이버 오류가 가진 SQLSTATE와 DBMS 오류 번호. 문장의 언어와 상관없고, 문장에 든 값은 읽지 않는다."""
    args = getattr(error, "args", ())
    codes = {str(code) for code in (getattr(error, "sqlstate", None), *args[:1]) if code is not None}
    if type(error).__module__ == "pyodbc":
        codes.update(_ODBC_NATIVE_CODE.findall(" ".join(str(item) for item in args[1:])))
    return frozenset(codes)


def _connection_lost(provider: DirectDatabaseProvider, error: BaseException) -> bool:
    codes = driver_error_codes(error)
    if codes & _CONNECTION_LOST_CODES.get(provider, frozenset()) or any(re.fullmatch(r"08\w{3}", code) for code in codes):
        return True
    details = " ".join(str(item) for item in getattr(error, "args", ())).lower()
    return any(token in details for token in _CONNECTION_LOST_TEXTS)


def lost_connection_error(provider: DirectDatabaseProvider, error: Exception) -> SourceConnectionError | None:
    """질의 실행 중의 드라이버 오류가 끊긴 연결이면 그 연결 오류(드라이버 문장은 옮기지 않는다), 아니면 None."""
    return SourceConnectionError(_connection_failure_message(provider, error)) if _connection_lost(provider, error) else None


def _connection_failure_message(
    provider: DirectDatabaseProvider,
    error: BaseException,
    *,
    discovery: bool = False,
) -> str:
    if provider == DirectDatabaseProvider.BIGQUERY:
        # BigQuery의 설명(없는 컬럼, 문법 등)에는 자격 증명이나 연결 정보가 없다.
        return f"BigQuery could not complete this read-only operation: {str(error)[:300]}"
    details = " ".join(str(item) for item in getattr(error, "args", ())).lower()
    # 먼저 확인한다: 이 텍스트들은 SSL이나 거부된 대체 주소를 언급하기도 한다.
    if _connection_lost(provider, error):
        return f"{provider.value} closed the connection during the operation. Check the network or VPN and try again; no partial result was saved."
    if any(token in details for token in _ACCESS_RULE_TEXTS):
        return f"{provider.value} did not allow this connection (client address or encryption requirement). Ask the database administrator to allow it."
    if any(token in details for token in ("certificate", "tls", "ssl", "handshake")):
        return f"{provider.value} could not establish a trusted TLS connection. Check the server certificate and TLS mode."
    if any(token in details for token in ("password", "authentication", "login failed", "access denied", "28000")):
        return f"{provider.value} rejected the supplied read-only authentication. Check the account and database permissions."
    if any(token in details for token in ("timeout", "refused", "unreachable", "name or service", "could not connect")):
        return f"{provider.value} could not reach the configured database host. Check the server, network, VPN, DNS, and firewall."
    if discovery:
        return f"{provider.value} could not discover the selected database schema. Check database metadata permissions and provider support."
    return f"{provider.value} could not complete this read-only database operation. Check the connection and supported analysis capabilities."
