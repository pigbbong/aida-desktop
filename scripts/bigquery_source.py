"""BigQuery 읽기 전용 접근(REST API 직접 호출, 공식 client 없이).

``direct_database``가 RDB와 같은 경로로 부를 수 있게 DB-API 꼴 연결(``connect``)을 준다. 그래서 모델이 쓴 SQL 실행,
대시보드 갱신, 카드 편집기, 메타데이터 초안이 다른 데이터베이스와 같은 코드로 BigQuery에서 돈다.

질의마다 지키는 것:
- 실행 전 dry run: SELECT가 아니면 실행하지 않는다(BigQuery에는 읽기 전용 세션이 없다. ``sql_guard`` 검사 다음 층).
  읽을 양이 연결의 조회량 상한(``maxBytesBilled``)을 넘으면 실행하지 않고 그 크기를 알린다.
- 실제 실행에도 ``maximumBytesBilled``와 작업 시간 한도(``jobTimeoutMs``)를 건다.
- 사용자 시간대(``time_zone`` 연결 속성): 다른 DBMS의 세션처럼 날짜 함수와 TIMESTAMP→DATE가 사용자 현지 시각으로 읽힌다.
- TIMESTAMP 값은 사용자 시간대의 시각으로 돌려준다(다른 DBMS 세션이 timestamptz를 돌려주는 것과 같다).
"""

from __future__ import annotations

import base64
import datetime
import decimal
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import quote

from analysis_models import AnalysisError, AnalysisTimeLimitError, SourceConnectionError, UnsupportedAnalysisError
from gcp_auth import (
    CloudCredentialKind,
    GoogleApiError,
    GoogleSession,
    access_message,
    account_email,
    bigquery_root,
    credential_kind,
    load_credentials,
)

# 연결 하나의 기본 조회량 상한(1GB)과 허용 범위(10MB~10TB). BigQuery는 질의마다 최소 10MB를 청구한다.
DEFAULT_MAX_BYTES_BILLED = 1024 ** 3
MIN_MAX_BYTES_BILLED = 10 * 1024 ** 2
MAX_MAX_BYTES_BILLED = 10 * 1024 ** 4
# 한 번 읽는 결과 행 수와 목록 상한.
PAGE_ROWS = 1000
MAX_PROJECTS = 500
MAX_DISCOVERED_TABLES = 2000
DISCOVERY_WORKERS = 8
DEFAULT_QUERY_TIMEOUT_SECONDS = 60.0
_TABLE_TYPES = {"TABLE", "VIEW", "MATERIALIZED_VIEW", "EXTERNAL", "SNAPSHOT"}
# 프로젝트 ID: 소문자로 시작하는 6~30자, 또는 도메인 범위 프로젝트(example.com:project).
_PROJECT_ID = re.compile(r"^(?:[a-z0-9.-]{1,63}:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$")


@dataclass(frozen=True)
class BigQueryConfig:
    """저장되는 연결 설정(비밀 없음). ``provider``는 ``direct_database.DirectDatabaseProvider.BIGQUERY``."""

    provider: Any
    project_id: str
    credential_kind: CloudCredentialKind
    max_bytes_billed: int = DEFAULT_MAX_BYTES_BILLED


def validate_bigquery_config(provider: Any, value: Any) -> BigQueryConfig:
    if not isinstance(value, Mapping):
        raise AnalysisError("BigQuery connection settings must be an object.")
    required = {"projectId", "credentialKind", "maxBytesBilled"}
    if set(value) != required:
        raise AnalysisError("BigQuery settings contain missing or unsupported fields.")
    project_id = value.get("projectId")
    if not isinstance(project_id, str) or not _PROJECT_ID.match(project_id):
        raise AnalysisError("The Google Cloud project ID is invalid.")
    limit = value.get("maxBytesBilled")
    if not isinstance(limit, int) or isinstance(limit, bool) or not MIN_MAX_BYTES_BILLED <= limit <= MAX_MAX_BYTES_BILLED:
        raise AnalysisError("The BigQuery query size limit must be between 10 MB and 10 TB.")
    return BigQueryConfig(provider, project_id, credential_kind(value.get("credentialKind")), limit)


def quote_identifier(name: str) -> str:
    """BigQuery 이름 따옴표(backtick). 안의 backslash와 backtick은 backslash로 escape한다."""
    return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def quote_text(value: str) -> str:
    """BigQuery 문자열 상수. 작은따옴표를 두 번 쓰는 표준 SQL 방식이 BigQuery에서는 문법 오류라 backslash로 escape한다."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r") + "'"


def config_payload(config: BigQueryConfig) -> Mapping[str, Any]:
    return {"projectId": config.project_id, "credentialKind": config.credential_kind.value, "maxBytesBilled": config.max_bytes_billed}


def session_for(kind: CloudCredentialKind, secret: str | None) -> GoogleSession:
    if kind == CloudCredentialKind.LOCAL_GCLOUD_LOGIN and secret:
        raise AnalysisError("This PC's gcloud login does not take a key.")
    return GoogleSession(load_credentials(kind, secret))


# ---- 연결 확인과 목록 ---------------------------------------------------------------------------


def account_check_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """로그인을 확인하고 그 계정이 BigQuery를 쓸 수 있는 프로젝트 목록을 돌려준다(연결 화면의 프로젝트 고르기)."""
    kind = credential_kind(payload.get("credentialKind"))
    session = session_for(kind, _optional_secret(payload))
    projects: list[Mapping[str, str]] = []
    token: str | None = None
    try:
        while len(projects) < MAX_PROJECTS:
            page = session.request("GET", f"{bigquery_root()}/bigquery/v2/projects",
                                   query={"maxResults": 200, "pageToken": token})
            for item in page.get("projects") or ():
                reference = item.get("projectReference") or {}
                project_id = reference.get("projectId")
                if isinstance(project_id, str) and project_id:
                    projects.append({"id": project_id, "name": str(item.get("friendlyName") or project_id)})
            token = page.get("nextPageToken")
            if not token:
                break
    except GoogleApiError as error:
        raise SourceConnectionError(access_message(error, "listing BigQuery projects")) from error
    return {
        "provider": "GOOGLE_CLOUD",
        "account": account_email(session),
        "projects": sorted(projects[:MAX_PROJECTS], key=lambda project: project["id"]),
    }


def discover_tables(config: BigQueryConfig, secret: str | None) -> list[Mapping[str, Any]]:
    """프로젝트의 dataset마다 테이블·view와 컬럼(``direct_database``의 발견 결과와 같은 꼴: schema는 dataset)."""
    session = session_for(config.credential_kind, secret)
    base = f"{bigquery_root()}/bigquery/v2/projects/{quote(config.project_id, safe='')}"
    try:
        datasets = [item["datasetReference"]["datasetId"] for item in _pages(session, f"{base}/datasets", "datasets")
                    if isinstance((item.get("datasetReference") or {}).get("datasetId"), str)]
        names: list[tuple[str, str]] = []
        for dataset in sorted(datasets):
            for item in _pages(session, f"{base}/datasets/{quote(dataset, safe='')}/tables", "tables"):
                table = (item.get("tableReference") or {}).get("tableId")
                if isinstance(table, str) and table and item.get("type", "TABLE") in _TABLE_TYPES:
                    names.append((dataset, table))
            if len(names) > MAX_DISCOVERED_TABLES:
                raise AnalysisError(f"This project has more than {MAX_DISCOVERED_TABLES} BigQuery tables; AIDA cannot list them all.")
        with ThreadPoolExecutor(max_workers=DISCOVERY_WORKERS) as pool:
            described = list(pool.map(lambda name: _table(session, base, *name), names))
    except GoogleApiError as error:
        raise SourceConnectionError(access_message(error, f"reading the tables of project {config.project_id}")) from error
    return [table for table in described if table["fields"]]


def _pages(session: GoogleSession, url: str, key: str) -> Iterator[Mapping[str, Any]]:
    token: str | None = None
    while True:
        page = session.request("GET", url, query={"maxResults": 1000, "pageToken": token})
        yield from (item for item in page.get(key) or () if isinstance(item, Mapping))
        token = page.get("nextPageToken")
        if not token:
            return


def _table(session: GoogleSession, base: str, dataset: str, table: str) -> Mapping[str, Any]:
    detail = session.request("GET", f"{base}/datasets/{quote(dataset, safe='')}/tables/{quote(table, safe='')}",
                             query={"view": "BASIC"})
    fields = [{"name": name, "dataType": data_type} for name, data_type in _schema_fields((detail.get("schema") or {}).get("fields"))]
    primary = ((detail.get("tableConstraints") or {}).get("primaryKey") or {}).get("columns") or []
    found: dict[str, Any] = {"catalog": "", "schema": dataset, "table": table, "fields": fields}
    if primary and all(isinstance(column, str) for column in primary):
        found["primaryKey"] = list(primary)
    return found


def _schema_fields(fields: Any) -> list[tuple[str, str]]:
    """최상위 컬럼과 그 타입 이름(``INT64``처럼 BigQuery 표준 이름, 반복은 ``ARRAY<…>``, 중첩은 ``STRUCT``)."""
    found: list[tuple[str, str]] = []
    for field in fields or ():
        if not isinstance(field, Mapping) or not isinstance(field.get("name"), str):
            continue
        data_type = _standard_type(str(field.get("type") or "STRING"))
        if field.get("mode") == "REPEATED":
            data_type = f"ARRAY<{data_type}>"
        found.append((field["name"], data_type))
    return found


_LEGACY_TYPES = {"INTEGER": "INT64", "FLOAT": "FLOAT64", "BOOLEAN": "BOOL", "RECORD": "STRUCT"}


def _standard_type(name: str) -> str:
    upper = name.upper()
    return _LEGACY_TYPES.get(upper, upper)


# ---- 질의 실행(DB-API 꼴) -------------------------------------------------------------------------


class BigQueryQueryError(Exception):
    """BigQuery가 질의를 거부했다(문법, 없는 컬럼 등). 메시지는 BigQuery의 설명이고 자격 증명은 없다.
    ``sql_runner._engine_message``가 이 이름과 첫 줄을 모델에게 보낸다."""


class BigQuerySizeLimitError(AnalysisError):
    """읽을 양이 연결의 조회량 상한을 넘어 실행하지 않았다(dry run에서 알았거나 BigQuery가 거절했다. 요금은 없다)."""


class BigQueryAccessError(SourceConnectionError):
    """계정에 이 질의를 읽을 권한이 없다(403). 테이블 전체일 수도, 질의에 든 컬럼 하나일 수도 있다(컬럼 단위 접근 제어).
    그래서 다른 컬럼으로 질의를 고치면 풀릴 수 있다."""

    correctable = True


def connect(config: BigQueryConfig, secret: str | None) -> "BigQueryConnection":
    return BigQueryConnection(config, session_for(config.credential_kind, secret))


class BigQueryConnection:
    """질의마다 BigQuery 작업 하나. ``timeout``(초)은 한 질의의 한도다(``sql_runner``가 정한다)."""

    def __init__(self, config: BigQueryConfig, session: GoogleSession) -> None:
        self.config = config
        self.session = session
        self.timeout = DEFAULT_QUERY_TIMEOUT_SECONDS
        self.closed = False
        self._running: Mapping[str, Any] | None = None

    def cursor(self) -> "BigQueryCursor":
        if self.closed:
            raise AnalysisError("The BigQuery connection is closed.")
        return BigQueryCursor(self)

    def rollback(self) -> None:
        """BigQuery에는 열린 transaction이 없다(질의는 SELECT만 실행한다)."""

    def close(self) -> None:
        self.closed = True

    def cancel(self) -> None:
        """실행 중인 작업을 멈춰 달라고 요청한다(읽기 전용 범위의 토큰은 거부될 수 있다: 그때는 작업 시간 한도로 끝난다)."""
        job = self._running
        if not job:
            return
        try:
            self.session.request("POST", f"{self._base()}/jobs/{quote(str(job.get('jobId')), safe='')}/cancel",
                                 query={"location": job.get("location")}, timeout=3)
        except Exception:  # noqa: BLE001 - best effort while stopping
            pass

    def _base(self) -> str:
        return f"{bigquery_root()}/bigquery/v2/projects/{quote(self.config.project_id, safe='')}"


class BigQueryCursor:
    def __init__(self, connection: BigQueryConnection) -> None:
        self.connection = connection
        self.description: tuple[tuple[Any, ...], ...] | None = None
        self._types: list[tuple[str, bool]] = []
        self._buffer: list[tuple[Any, ...]] = []
        self._next_page: str | None = None
        self._job: Mapping[str, Any] | None = None
        self._deadline = 0.0
        # 마지막 질의가 읽은 양(바이트). 외부 테이블은 dry run이 모르므로 실행 응답의 값도 본다.
        self.bytes_read = 0

    def execute(self, statement: str, parameters: Sequence[Any] | None = None) -> "BigQueryCursor":
        """dry run → 실행 → 완료 대기 → 결과 페이지가 모두 한 시간 예산(``connection.timeout``) 안에서 돈다."""
        connection = self.connection
        request = self._request(statement, parameters)
        planned = self._dry_run(request)
        limit = connection.config.max_bytes_billed
        if planned > limit:
            raise BigQuerySizeLimitError(
                f"This query would read {_size(planned)} in BigQuery, more than the {_size(limit)} limit set for this connection. "
                "Narrow the period or columns, or raise the limit in the connection settings."
            )
        remaining = self._remaining()
        answer = self._post({**request, "maximumBytesBilled": str(limit), "jobTimeoutMs": str(max(1, int(remaining * 1000))),
                             "timeoutMs": int(min(remaining, 10.0) * 1000), "maxResults": PAGE_ROWS}, remaining)
        self._job = answer.get("jobReference") or None
        connection._running = self._job
        self._remaining(running=not answer.get("jobComplete", True))
        while not answer.get("jobComplete", True):
            answer = self._results(page_token=None)
        connection._running = None
        self.bytes_read = max(planned, _byte_count(answer.get("totalBytesProcessed")) or 0)
        self._read(answer)
        return self

    def estimate(self, statement: str, parameters: Sequence[Any] | None = None) -> int:
        """실행하지 않고 읽을 바이트 수만 돌려준다(dry run은 요금이 없다). 실행 때와 같은 검사(SELECT만, 읽을 양을 알림)를 거친다.
        상한을 넘는지는 부르는 쪽이 ``connection.config.max_bytes_billed``와 비교해 알린다."""
        return self._dry_run(self._request(statement, parameters))

    def fetchone(self) -> tuple[Any, ...] | None:
        rows = self.fetchmany(1)
        return rows[0] if rows else None

    def fetchmany(self, size: int = 1) -> list[tuple[Any, ...]]:
        while len(self._buffer) < size and self._next_page:
            self._read(self._results(page_token=self._next_page))
        taken, self._buffer = self._buffer[:size], self._buffer[size:]
        return taken

    def fetchall(self) -> list[tuple[Any, ...]]:
        while self._next_page:
            self._read(self._results(page_token=self._next_page))
        taken, self._buffer = self._buffer, []
        return taken

    def close(self) -> None:
        self._buffer, self._next_page = [], None

    # 내부 -------------------------------------------------------------------------------------

    def _request(self, statement: str, parameters: Sequence[Any] | None) -> dict[str, Any]:
        """질의 요청 본문(사용자 시간대 포함). 시간 예산(``connection.timeout``)도 여기서 시작한다."""
        self._deadline = time.monotonic() + self._time_limit()
        request: dict[str, Any] = {
            "query": statement,
            "useLegacySql": False,
            "connectionProperties": [{"key": "time_zone", "value": _session_time_zone()}],
            "formatOptions": {"useInt64Timestamp": True},
        }
        if parameters:
            request["parameterMode"] = "POSITIONAL"
            request["queryParameters"] = [_parameter(value) for value in parameters]
        return request

    def _time_limit(self) -> float:
        """한 질의의 시간 한도(초)."""
        return max(1.0, float(self.connection.timeout or DEFAULT_QUERY_TIMEOUT_SECONDS))

    def _dry_run(self, request: Mapping[str, Any]) -> int:
        """dry run으로 SELECT 하나인지 확인하고 읽을 바이트 수를 돌려준다."""
        dry = self._post({**request, "dryRun": True}, self._remaining())
        self._remaining()  # 기한 뒤에 온 응답은 쓰지 않는다
        # dry run이 문장 종류·schema·읽을 양을 알려 주지 않으면 확인하지 못한 것이므로 실행하지 않는다.
        statement_type = dry.get("statementType")
        if not isinstance(statement_type, str) or statement_type.upper() != "SELECT" or not (dry.get("schema") or {}).get("fields"):
            raise AnalysisError("The query must be one read-only SELECT over the catalog's tables.")
        planned = _byte_count(dry.get("totalBytesProcessed"))
        if planned is None:
            raise AnalysisError("BigQuery did not say how much this query would read, so AIDA did not run it.")
        return planned

    def _remaining(self, running: bool = False) -> float:
        """남은 시간 예산(초). 다 썼으면 (실행 중인 작업은 멈춰 달라고 한 뒤) 예외를 낸다."""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            if running:
                self.connection.cancel()
            raise AnalysisTimeLimitError(self._time_limit())
        return remaining

    def _post(self, body: Mapping[str, Any], timeout: float) -> Mapping[str, Any]:
        try:
            return self.connection.session.request("POST", f"{self.connection._base()}/queries", body=body, timeout=timeout)
        except GoogleApiError as error:
            raise _query_error(error, self._time_limit()) from error
        except SourceConnectionError:
            self._remaining()  # 예산을 다 써서 끊긴 것이면 시간 한도 오류로 알린다
            raise

    def _results(self, page_token: str | None) -> Mapping[str, Any]:
        job = self._job or {}
        # 완료 대기든 다음 결과 페이지든 같은 예산에서 뺀다. 응답이 기한 뒤에 오면(마지막 페이지라도) 쓰지 않는다.
        waiting = page_token is None
        remaining = self._remaining(running=waiting)
        wait = min(remaining, 10.0)
        try:
            answer = self.connection.session.request(
                "GET", f"{self.connection._base()}/queries/{quote(str(job.get('jobId')), safe='')}",
                query={"location": job.get("location"), "pageToken": page_token, "maxResults": PAGE_ROWS,
                       "timeoutMs": int(wait * 1000), "formatOptions.useInt64Timestamp": "true"},
                timeout=remaining,
            )
        except GoogleApiError as error:
            raise _query_error(error, self._time_limit()) from error
        except SourceConnectionError:
            self._remaining(running=waiting)
            raise
        self._remaining(running=waiting and not answer.get("jobComplete", True))
        return answer

    def _read(self, answer: Mapping[str, Any]) -> None:
        if self.description is None:
            fields = (answer.get("schema") or {}).get("fields") or []
            self.description = tuple((str(field.get("name")), _standard_type(str(field.get("type"))), None, None, None, None, True)
                                     for field in fields)
            self._types = [(_standard_type(str(field.get("type"))), field.get("mode") == "REPEATED") for field in fields]
        for row in answer.get("rows") or ():
            cells = row.get("f") or []
            self._buffer.append(tuple(_value(cell.get("v") if isinstance(cell, Mapping) else None, *kind)
                                      for cell, kind in zip(cells, self._types)))
        self._next_page = answer.get("pageToken") or None


def _query_error(error: GoogleApiError, time_limit: float) -> Exception:
    if error.reason in {"timeout", "stopped"}:
        # 실행에 건 작업 시간 한도(jobTimeoutMs)로 BigQuery가 먼저 멈췄다.
        return AnalysisTimeLimitError(time_limit)
    if error.reason == "bytesBilledLimitExceeded":
        # 외부 테이블은 dry run이 크기를 모르고(0) 실행할 때 거절된다.
        return BigQuerySizeLimitError(f"BigQuery stopped the query: {error.message}")
    if error.status in {401, 403} and error.reason not in {"invalidQuery", "invalid"}:
        if error.reason in {"quotaExceeded", "rateLimitExceeded"}:
            return AnalysisError(f"BigQuery stopped the query: {error.message}")
        kind = BigQueryAccessError if error.status == 403 else SourceConnectionError
        return kind(access_message(error, "running a BigQuery query"))
    return BigQueryQueryError(error.message)


def _session_time_zone() -> str:
    """질의 세션의 시간대(`time_zone` 연결 속성). BigQuery는 IANA 이름만 받고 "+09:00" 같은 offset은 거부하므로
    사용자 offset을 같은 시각의 Etc 이름으로 보낸다. 정시가 아닌 offset은 그런 이름이 없다: 날짜를 UTC로 잘못
    자르지 않도록 실행하지 않는다."""
    from direct_database import etc_time_zone, session_utc_offset

    offset = session_utc_offset()
    named = etc_time_zone(offset)
    if named is None:
        raise UnsupportedAnalysisError(
            f"BigQuery reads dates in a named time zone, and the reference time zone {offset} is not a whole hour from UTC. "
            "Choose a whole-hour reference time zone in Settings to query BigQuery."
        )
    return named


def _byte_count(value: Any) -> int | None:
    """dry run이 알린 바이트 수(0 이상 정수, 숫자 글자 포함). 없거나 읽을 수 없으면 None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _size(count: int) -> str:
    for unit, size in (("TB", 1024 ** 4), ("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if count >= size:
            return f"{count / size:.1f} {unit}".replace(".0 ", " ")
    return f"{count} bytes"


def _parameter(value: Any) -> Mapping[str, Any]:
    """위치 parameter(``?``)의 타입과 값. AIDA의 질의가 쓰는 값만 받는다."""
    if value is None:
        kind, text = "STRING", None
    elif isinstance(value, bool):
        kind, text = "BOOL", "true" if value else "false"
    elif isinstance(value, int):
        kind, text = "INT64", str(value)
    elif isinstance(value, float):
        kind, text = "FLOAT64", repr(value)
    elif isinstance(value, decimal.Decimal):
        kind, text = "NUMERIC", str(value)
    elif isinstance(value, datetime.datetime):
        kind, text = ("TIMESTAMP", value.isoformat()) if value.tzinfo else ("DATETIME", value.isoformat())
    elif isinstance(value, datetime.date):
        kind, text = "DATE", value.isoformat()
    elif isinstance(value, str):
        kind, text = "STRING", value
    else:
        raise AnalysisError("A BigQuery query parameter has an unsupported type.")
    return {"parameterType": {"type": kind}, "parameterValue": {"value": text}}


def _value(raw: Any, data_type: str, repeated: bool) -> Any:
    """BigQuery JSON 결과 칸 하나를 Python 값으로. 반복·중첩 값은 JSON 글자로 돌려준다."""
    if raw is None:
        return None
    if repeated or data_type in {"STRUCT", "JSON", "GEOGRAPHY", "INTERVAL", "RANGE"}:
        return raw if isinstance(raw, str) else json.dumps(_plain(raw), ensure_ascii=False)
    if not isinstance(raw, str):
        return raw
    if data_type == "INT64":
        return int(raw)
    if data_type == "FLOAT64":
        return float(raw)
    if data_type in {"NUMERIC", "BIGNUMERIC"}:
        return decimal.Decimal(raw)
    if data_type == "BOOL":
        return raw.lower() == "true"
    if data_type == "TIMESTAMP":
        from user_time import local_time

        micros = int(raw) if raw.lstrip("-").isdigit() else int(decimal.Decimal(raw) * 1_000_000)
        moment = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(microseconds=micros)
        return local_time(moment)
    if data_type == "DATE":
        return datetime.date.fromisoformat(raw)
    if data_type == "DATETIME":
        return datetime.datetime.fromisoformat(raw.replace(" ", "T"))
    if data_type == "TIME":
        return datetime.time.fromisoformat(raw)
    if data_type == "BYTES":
        return base64.b64decode(raw)
    return raw


def _plain(raw: Any) -> Any:
    """반복·중첩 칸의 ``{"v": …}``·``{"f": […]}`` 꼴을 벗긴 값."""
    if isinstance(raw, Mapping):
        if "f" in raw:
            return [_plain(cell) for cell in raw.get("f") or ()]
        if "v" in raw:
            return _plain(raw["v"])
    if isinstance(raw, list):
        return [_plain(item) for item in raw]
    return raw


def _optional_secret(payload: Mapping[str, Any]) -> str | None:
    secret = payload.get("credential")
    if secret is None or secret == "":
        return None
    if not isinstance(secret, str):
        raise AnalysisError("The Google Cloud key must be text.")
    return secret
