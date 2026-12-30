"""버전 있는 제한된 근거와 provenance 계약.

Evidence는 이미 실행된 제한된 결과에 대한 저장된 설명이다.
런타임 소스 locator, 연결 문자열, credential, 원본 소스 접근 handle은 담지 않는다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any, Mapping, Sequence

from analysis_models import AnalysisError, MAX_RESULT_ROWS


EVIDENCE_BUNDLE_VERSION = "1"
MAX_EVIDENCE_BUNDLE_BYTES = 1_000_000
MAX_EVIDENCE_SCOPES = 64
MAX_EVIDENCE_EXECUTIONS = 4
MAX_EVIDENCE_ARTIFACTS = 4
MAX_EVIDENCE_ITEMS = 4_000
# 소스 범위가 나열하고 결과 artifact가 유지하는 컬럼 수: 넓은 테이블만큼(실제 테이블은 64를 넘는다).
# bundle 바이트 한도가 여전히 기록 전체를 제한한다.
MAX_EVIDENCE_COLUMNS = 2_048
MAX_EVIDENCE_VALUE_LENGTH = 4_096
# provenance로 남기는 질의 텍스트: 질의 guard가 받는 길이만큼(sql_guard), 자르지 않는다.
MAX_EVIDENCE_STATEMENT_LENGTH = 20_000
_STATEMENT_KEYS = frozenset({"statement", "rowsSql"})
_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SENSITIVE_KEY_PARTS = (
    "path",
    "location",
    "credential",
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "connection_string",
)
_CONNECTION_URI_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_WINDOWS_PATH_PATTERN = re.compile(r"(?:^|[\s:(=])[A-Za-z]:[\\/]")
_UNC_PATH_PATTERN = re.compile(r"(?:^|[\s:(=])(?:\\\\|//)[^\\/\s]+[\\/]")
_CREDENTIAL_QUERY_PATTERN = re.compile(
    r"(?:password|passwd|secret|token|api[_-]?key|credential|authorization)\s*[:=]",
    re.IGNORECASE,
)
_RUNTIME_CREDENTIAL_PATTERN = re.compile(
    r"(?:password|passwd|secret|token|api[_-]?key|credential|authorization)"
    r"\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)
_URI_USERINFO_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@")
_RUNTIME_URI_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s,;]+")
_RUNTIME_PATH_PATTERN = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\|//|(?<!\w)/|(?<!\w)\.\.?[\\/])[^\s,;]*"
)


class EvidenceValidationError(AnalysisError):
    """provenance가 형식이 잘못됐거나, 안전하지 않거나, 다른 실행의 것일 때 발생한다."""


def _require_id(value: str, label: str) -> None:
    if not isinstance(value, str) or not _ID_PATTERN.fullmatch(value):
        raise EvidenceValidationError(f"Evidence {label} must be a safe non-empty identifier.")


def _require_text(value: str, label: str, max_length: int = MAX_EVIDENCE_VALUE_LENGTH) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise EvidenceValidationError(f"Evidence {label} must be a bounded non-empty string.")


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def _validate_query_template(value: str) -> None:
    """논리적 템플릿은 허용하되 locator와 credential은 거부한다."""
    if (
        _CONNECTION_URI_PATTERN.search(value)
        or _WINDOWS_PATH_PATTERN.search(value)
        or _UNC_PATH_PATTERN.search(value)
        or _CREDENTIAL_QUERY_PATTERN.search(value)
        or _URI_USERINFO_PATTERN.search(value)
    ):
        raise EvidenceValidationError("Evidence query template must not contain a path, connection URI, or credential.")


def redact_runtime_text(value: str, *, max_length: int = MAX_EVIDENCE_VALUE_LENGTH) -> str:
    """제한된 라벨은 남기고 런타임 locator와 credential은 가린다."""
    if not isinstance(value, str):
        return ""

    def replace_uri(match: re.Match[str]) -> str:
        return "[redacted]" if _URI_USERINFO_PATTERN.search(match.group(0)) else "[source]"

    redacted = _RUNTIME_URI_PATTERN.sub(replace_uri, value)
    redacted = _RUNTIME_CREDENTIAL_PATTERN.sub("[redacted]", redacted)
    redacted = _CREDENTIAL_QUERY_PATTERN.sub("[redacted]", redacted)
    redacted = _RUNTIME_PATH_PATTERN.sub("[source]", redacted)
    return redacted[:max_length].rstrip()


# 결과 셀 하나의 목록이 근거로 유지하는 항목 수(질의가 만든 배열, JSON 목록).
MAX_EVIDENCE_CELL_ITEMS = 100


def bounded_cell(value: Any, depth: int = 0) -> Any:
    """근거가 유지하는 결과 셀: MAX_EVIDENCE_VALUE_LENGTH보다 긴 텍스트는 잘라 "…"로 끝내고(질의가
    여러 값을 한 셀로 합칠 수 있음), MAX_EVIDENCE_CELL_ITEMS보다 긴 목록은 앞 항목들과 "…"만 남긴다
    (수백 행에 대한 array_agg가 why 질문 전체를 실패시켰다, 2026-11-10). JSON 객체 안도 마찬가지라
    큰 셀 하나가 조사를 실패시키지 않는다. 사용자에게 보이는 결과는 바뀌지 않는다."""
    if isinstance(value, str) and len(value) > MAX_EVIDENCE_VALUE_LENGTH:
        return value[: MAX_EVIDENCE_VALUE_LENGTH - 1] + "…"
    if depth > 8:
        return value
    if isinstance(value, Mapping):
        return {key: bounded_cell(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        kept = [bounded_cell(item, depth + 1) for item in value[:MAX_EVIDENCE_CELL_ITEMS]]
        return kept + ["…"] if len(value) > MAX_EVIDENCE_CELL_ITEMS else kept
    return value


def _json_safe(value: Any, *, label: str = "value", depth: int = 0, max_length: int = MAX_EVIDENCE_VALUE_LENGTH) -> Any:
    if depth > 8:
        raise EvidenceValidationError(f"Evidence {label} is nested too deeply.")
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, float) and not math.isfinite(value):
            raise EvidenceValidationError(f"Evidence {label} must be finite.")
        if isinstance(value, str) and len(value) > max_length:
            raise EvidenceValidationError(f"Evidence {label} exceeds its value limit.")
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _is_sensitive_key(key_text):
                raise EvidenceValidationError(f"Evidence {label} contains a sensitive field.")
            limit = MAX_EVIDENCE_STATEMENT_LENGTH if key_text in _STATEMENT_KEYS else MAX_EVIDENCE_VALUE_LENGTH
            result[key_text] = _json_safe(item, label=f"{label}.{key_text}", depth=depth + 1, max_length=limit)
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) > MAX_RESULT_ROWS:
            raise EvidenceValidationError(f"Evidence {label} contains too many values.")
        return [_json_safe(item, label=label, depth=depth + 1) for item in value]
    # Datetime/Decimal 같은 결정적 엔진 값은 sidecar JSON protocol과 맞게
    # 제한된 텍스트로 나타낸다.
    text = str(value)
    if len(text) > MAX_EVIDENCE_VALUE_LENGTH:
        raise EvidenceValidationError(f"Evidence {label} exceeds its value limit.")
    return text


@dataclass(frozen=True)
class SourceScope:
    """조사에서 등록된 DataSource 하나의 메타데이터 전용 범위."""

    id: str
    investigation_id: str
    source_id: str
    modality: str
    source_kind: str
    fields: tuple[str, ...] = ()
    table: str | None = None
    filters: tuple[Mapping[str, Any], ...] = ()
    time_window: Mapping[str, Any] | None = None
    source_version: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.id, "source scope ID")
        _require_id(self.investigation_id, "investigation ID")
        _require_text(self.source_id, "source ID", 512)
        _require_text(self.modality, "modality", 128)
        _require_text(self.source_kind, "source kind", 128)
        if len(self.fields) > MAX_EVIDENCE_COLUMNS or any(not isinstance(item, str) or not item.strip() for item in self.fields):
            raise EvidenceValidationError("Evidence source scope fields are invalid or exceed their limit.")
        if self.table is not None:
            _require_text(self.table, "table", 512)
        if not all(isinstance(item, Mapping) for item in self.filters):
            raise EvidenceValidationError("Evidence source scope filters must be objects.")
        for item in self.filters:
            _json_safe(item, label="filter")
        if self.time_window is not None:
            if not isinstance(self.time_window, Mapping):
                raise EvidenceValidationError("Evidence source scope time_window must be an object.")
            _json_safe(self.time_window, label="time_window")
        if self.source_version is not None:
            _require_text(self.source_version, "source version", 128)


@dataclass(frozen=True)
class ExecutionRecord:
    """결과 artifact 하나에 연결된 안전한 실행 메타데이터."""

    id: str
    investigation_id: str
    step_id: str
    source_scope_ids: tuple[str, ...]
    result_artifact_id: str
    executor: str
    operations: tuple[str, ...]
    query_template: str | None = None
    parameters: Mapping[str, Any] = field(default_factory=dict)
    elapsed_ms: float | None = None

    def __post_init__(self) -> None:
        _require_id(self.id, "execution ID")
        _require_id(self.investigation_id, "investigation ID")
        _require_id(self.step_id, "step ID")
        _require_id(self.result_artifact_id, "result artifact ID")
        if not self.source_scope_ids or any(not isinstance(item, str) or not _ID_PATTERN.fullmatch(item) for item in self.source_scope_ids):
            raise EvidenceValidationError("Evidence execution must reference a source scope.")
        _require_text(self.executor, "executor", 128)
        if not self.operations or any(not isinstance(item, str) or not item.strip() for item in self.operations):
            raise EvidenceValidationError("Evidence execution operations are invalid.")
        if self.query_template is not None:
            _require_text(self.query_template, "query template", 512)
            _validate_query_template(self.query_template)
        if not isinstance(self.parameters, Mapping):
            raise EvidenceValidationError("Evidence execution parameters must be an object.")
        _json_safe(self.parameters, label="execution parameters")
        if self.elapsed_ms is not None and (not isinstance(self.elapsed_ms, (int, float)) or isinstance(self.elapsed_ms, bool) or not math.isfinite(float(self.elapsed_ms)) or self.elapsed_ms < 0):
            raise EvidenceValidationError("Evidence execution elapsed_ms is invalid.")


@dataclass(frozen=True)
class ResultArtifact:
    """실행과 근거가 참조하는 제한된 결과 snapshot."""

    id: str
    investigation_id: str
    step_id: str
    source_scope_ids: tuple[str, ...]
    columns: tuple[str, ...]
    rows: tuple[Mapping[str, Any], ...]
    row_count: int
    row_limit: int
    truncated: bool
    coverage: str

    def __post_init__(self) -> None:
        _require_id(self.id, "result artifact ID")
        _require_id(self.investigation_id, "investigation ID")
        _require_id(self.step_id, "step ID")
        if not self.source_scope_ids:
            raise EvidenceValidationError("Evidence result artifact must reference a source scope.")
        if len(self.columns) > MAX_EVIDENCE_COLUMNS or len(set(self.columns)) != len(self.columns) or any(not isinstance(item, str) or not item.strip() for item in self.columns):
            raise EvidenceValidationError("Evidence result artifact columns are invalid or exceed their limit.")
        if len(self.rows) > self.row_limit or len(self.rows) > MAX_RESULT_ROWS:
            raise EvidenceValidationError("Evidence result artifact exceeds its bounded row limit.")
        if not 1 <= self.row_limit <= MAX_RESULT_ROWS:
            raise EvidenceValidationError("Evidence result artifact row limit is invalid.")
        if not isinstance(self.row_count, int) or isinstance(self.row_count, bool) or self.row_count < 0:
            raise EvidenceValidationError("Evidence result artifact row count is invalid.")
        if not isinstance(self.truncated, bool):
            raise EvidenceValidationError("Evidence result artifact truncated must be boolean.")
        _require_text(self.coverage, "coverage", 64)
        for row in self.rows:
            if not isinstance(row, Mapping):
                raise EvidenceValidationError("Evidence result artifact rows must be objects.")
            safe = _json_safe(row, label="result row")
            if any(column not in safe for column in self.columns):
                raise EvidenceValidationError("Evidence result artifact row does not match its columns.")


@dataclass(frozen=True)
class Evidence:
    """근거가 되는 제한된 값 또는 행 수 관찰 하나."""

    id: str
    investigation_id: str
    step_id: str
    source_scope_id: str
    execution_id: str
    result_artifact_id: str
    row_index: int | None
    column: str | None
    value: Any
    metric_name: str | None = None
    metric_value: Any = None
    unit: str | None = None
    group_key: Any = None
    coverage: str = "FULL"
    truncated: bool = False

    def __post_init__(self) -> None:
        _require_id(self.id, "evidence ID")
        _require_id(self.investigation_id, "investigation ID")
        _require_id(self.step_id, "step ID")
        _require_id(self.source_scope_id, "source scope ID")
        _require_id(self.execution_id, "execution ID")
        _require_id(self.result_artifact_id, "result artifact ID")
        if self.row_index is not None and (not isinstance(self.row_index, int) or isinstance(self.row_index, bool) or self.row_index < 0):
            raise EvidenceValidationError("Evidence row index is invalid.")
        if self.column is not None:
            _require_text(self.column, "column", 512)
        _json_safe(self.value, label="evidence value")
        if self.metric_name is not None:
            _require_text(self.metric_name, "metric name", 512)
        _json_safe(self.metric_value, label="metric value")
        if self.unit is not None:
            _require_text(self.unit, "unit", 128)
        _json_safe(self.group_key, label="group key")
        _require_text(self.coverage, "coverage", 64)
        if not isinstance(self.truncated, bool):
            raise EvidenceValidationError("Evidence truncated must be boolean.")


@dataclass(frozen=True)
class EvidenceBundle:
    """조사 실행 하나의 버전 있는 제한된 provenance graph."""

    version: str
    investigation_id: str
    source_scopes: tuple[SourceScope, ...]
    executions: tuple[ExecutionRecord, ...]
    result_artifacts: tuple[ResultArtifact, ...]
    evidence: tuple[Evidence, ...]

    def __post_init__(self) -> None:
        if self.version != EVIDENCE_BUNDLE_VERSION:
            raise EvidenceValidationError("Evidence bundle version is not supported.")
        _require_id(self.investigation_id, "investigation ID")
        if len(self.source_scopes) > MAX_EVIDENCE_SCOPES:
            raise EvidenceValidationError("Evidence bundle contains too many source scopes.")
        if len(self.executions) > MAX_EVIDENCE_EXECUTIONS:
            raise EvidenceValidationError("Evidence bundle contains too many executions.")
        if len(self.result_artifacts) > MAX_EVIDENCE_ARTIFACTS:
            raise EvidenceValidationError("Evidence bundle contains too many result artifacts.")
        if len(self.evidence) > MAX_EVIDENCE_ITEMS:
            raise EvidenceValidationError("Evidence bundle contains too many evidence items.")
        for items, label in (
            (self.source_scopes, "source scope"),
            (self.executions, "execution"),
            (self.result_artifacts, "result artifact"),
            (self.evidence, "evidence"),
        ):
            for item in items:
                if not hasattr(item, "id"):
                    raise EvidenceValidationError(f"Evidence bundle contains a malformed {label}.")
        scopes = _unique_by_id(self.source_scopes, "source scope")
        executions = _unique_by_id(self.executions, "execution")
        artifacts = _unique_by_id(self.result_artifacts, "result artifact")
        _unique_by_id(self.evidence, "evidence")
        for scope in self.source_scopes:
            if not isinstance(scope, SourceScope):
                raise EvidenceValidationError("Evidence bundle contains a malformed source scope.")
            _same_run(scope.investigation_id, self.investigation_id, "source scope")
        for artifact in self.result_artifacts:
            if not isinstance(artifact, ResultArtifact):
                raise EvidenceValidationError("Evidence bundle contains a malformed result artifact.")
            _same_run(artifact.investigation_id, self.investigation_id, "result artifact")
            for scope_id in artifact.source_scope_ids:
                if scope_id not in scopes:
                    raise EvidenceValidationError("Evidence result artifact references an unknown source scope.")
        for execution in self.executions:
            if not isinstance(execution, ExecutionRecord):
                raise EvidenceValidationError("Evidence bundle contains a malformed execution.")
            _same_run(execution.investigation_id, self.investigation_id, "execution")
            execution_artifact = artifacts.get(execution.result_artifact_id)
            if execution_artifact is None:
                raise EvidenceValidationError("Evidence execution references an unknown result artifact.")
            if execution.step_id != execution_artifact.step_id:
                raise EvidenceValidationError("Evidence execution step and result artifact do not match.")
            if any(scope_id not in scopes for scope_id in execution.source_scope_ids):
                raise EvidenceValidationError("Evidence execution references an unknown source scope.")
        for item in self.evidence:
            if not isinstance(item, Evidence):
                raise EvidenceValidationError("Evidence bundle contains a malformed evidence item.")
            _same_run(item.investigation_id, self.investigation_id, "evidence")
            artifact = artifacts.get(item.result_artifact_id)
            if artifact is None or artifact.step_id != item.step_id:
                raise EvidenceValidationError("Evidence references an invalid result artifact or step.")
            if item.source_scope_id not in artifact.source_scope_ids or item.source_scope_id not in scopes:
                raise EvidenceValidationError("Evidence references an invalid source scope.")
            execution = executions.get(item.execution_id)
            if execution is None:
                raise EvidenceValidationError("Evidence references an unknown execution.")
            if (
                execution.step_id != item.step_id
                or execution.result_artifact_id != item.result_artifact_id
                or item.source_scope_id not in execution.source_scope_ids
            ):
                raise EvidenceValidationError("Evidence execution and source scope references do not match.")
            if item.row_index is not None:
                if item.row_index >= len(artifact.rows) or item.column is None or item.column not in artifact.columns:
                    raise EvidenceValidationError("Evidence row/column reference is invalid.")
                if _json_safe(artifact.rows[item.row_index].get(item.column), label="artifact value") != _json_safe(item.value, label="evidence value"):
                    raise EvidenceValidationError("Evidence value does not match its result artifact.")
        # 이름대로 한도는 UTF-8 바이트다(한국어는 글자당 최대 세 바이트).
        if len(json.dumps(self.to_payload(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_EVIDENCE_BUNDLE_BYTES:
            raise EvidenceValidationError("Evidence bundle exceeds its serialized size limit.")

    def to_payload(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "investigationId": self.investigation_id,
            "sourceScopes": [source_scope_payload(item) for item in self.source_scopes],
            "executions": [execution_payload(item) for item in self.executions],
            "resultArtifacts": [result_artifact_payload(item) for item in self.result_artifacts],
            "evidence": [evidence_payload(item) for item in self.evidence],
        }


def evidence_bundle_from_payload(payload: Mapping[str, Any]) -> EvidenceBundle:
    """저장된 camelCase provenance 문서를 parse하고 완전히 검증한다."""
    if not isinstance(payload, Mapping):
        raise EvidenceValidationError("Evidence bundle payload must be an object.")

    def required_array(name: str) -> tuple[Mapping[str, Any], ...]:
        value = payload.get(name)
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)) or not all(isinstance(item, Mapping) for item in value):
            raise EvidenceValidationError(f"Evidence bundle {name} must be an array of objects.")
        return tuple(value)

    def required_text(name: str) -> str:
        value = payload.get(name)
        if not isinstance(value, str):
            raise EvidenceValidationError(f"Evidence bundle {name} must be a string.")
        return value

    def tuple_strings(item: Mapping[str, Any], name: str) -> tuple[str, ...]:
        value = item.get(name)
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)) or not all(isinstance(entry, str) for entry in value):
            raise EvidenceValidationError(f"Evidence {name} must be an array of strings.")
        return tuple(value)

    def optional_mapping(item: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
        value = item.get(name)
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise EvidenceValidationError(f"Evidence {name} must be an object.")
        return value

    scopes: list[SourceScope] = []
    for item in required_array("sourceScopes"):
        filters = item.get("filters", [])
        if not isinstance(filters, Sequence) or isinstance(filters, (str, bytes, bytearray)) or not all(isinstance(entry, Mapping) for entry in filters):
            raise EvidenceValidationError("Evidence filters must be an array of objects.")
        scopes.append(
            SourceScope(
                id=required_item_text(item, "id"),
                investigation_id=required_item_text(item, "investigationId"),
                source_id=required_item_text(item, "sourceId"),
                modality=required_item_text(item, "modality"),
                source_kind=required_item_text(item, "sourceKind"),
                fields=tuple_strings(item, "fields"),
                table=item.get("table"),
                filters=tuple(filters),
                time_window=optional_mapping(item, "timeWindow"),
                source_version=item.get("sourceVersion"),
            )
        )
    artifacts: list[ResultArtifact] = []
    for item in required_array("resultArtifacts"):
        rows = item.get("rows")
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)) or not all(isinstance(row, Mapping) for row in rows):
            raise EvidenceValidationError("Evidence result artifact rows must be an array of objects.")
        artifacts.append(
            ResultArtifact(
                id=required_item_text(item, "id"),
                investigation_id=required_item_text(item, "investigationId"),
                step_id=required_item_text(item, "stepId"),
                source_scope_ids=tuple_strings(item, "sourceScopeIds"),
                columns=tuple_strings(item, "columns"),
                rows=tuple(rows),
                row_count=required_item_int(item, "rowCount"),
                row_limit=required_item_int(item, "rowLimit"),
                truncated=required_item_bool(item, "truncated"),
                coverage=required_item_text(item, "coverage"),
            )
        )
    executions: list[ExecutionRecord] = []
    for item in required_array("executions"):
        executions.append(
            ExecutionRecord(
                id=required_item_text(item, "id"),
                investigation_id=required_item_text(item, "investigationId"),
                step_id=required_item_text(item, "stepId"),
                source_scope_ids=tuple_strings(item, "sourceScopeIds"),
                result_artifact_id=required_item_text(item, "resultArtifactId"),
                executor=required_item_text(item, "executor"),
                operations=tuple_strings(item, "operations"),
                query_template=item.get("queryTemplate"),
                parameters=item.get("parameters", {}),
                elapsed_ms=item.get("elapsedMs"),
            )
        )
    evidence: list[Evidence] = []
    for item in required_array("evidence"):
        evidence.append(
            Evidence(
                id=required_item_text(item, "id"),
                investigation_id=required_item_text(item, "investigationId"),
                step_id=required_item_text(item, "stepId"),
                source_scope_id=required_item_text(item, "sourceScopeId"),
                execution_id=required_item_text(item, "executionId"),
                result_artifact_id=required_item_text(item, "resultArtifactId"),
                row_index=item.get("rowIndex"),
                column=item.get("column"),
                value=item.get("value"),
                metric_name=item.get("metricName"),
                metric_value=item.get("metricValue"),
                unit=item.get("unit"),
                group_key=item.get("groupKey"),
                coverage=item.get("coverage", "FULL"),
                truncated=item.get("truncated", False),
            )
        )
    return EvidenceBundle(
        version=required_text("version"),
        investigation_id=required_text("investigationId"),
        source_scopes=tuple(scopes),
        executions=tuple(executions),
        result_artifacts=tuple(artifacts),
        evidence=tuple(evidence),
    )


def required_item_text(item: Mapping[str, Any], name: str) -> str:
    value = item.get(name)
    if not isinstance(value, str):
        raise EvidenceValidationError(f"Evidence {name} must be a string.")
    return value


def required_item_int(item: Mapping[str, Any], name: str) -> int:
    value = item.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise EvidenceValidationError(f"Evidence {name} must be an integer.")
    return value


def required_item_bool(item: Mapping[str, Any], name: str) -> bool:
    value = item.get(name)
    if not isinstance(value, bool):
        raise EvidenceValidationError(f"Evidence {name} must be a boolean.")
    return value


def _same_run(value: str, investigation_id: str, label: str) -> None:
    if value != investigation_id:
        raise EvidenceValidationError(f"Evidence {label} belongs to a different investigation.")


def _unique_by_id(items: Sequence[Any], label: str) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for item in items:
        item_id = getattr(item, "id", None)
        if not isinstance(item_id, str):
            raise EvidenceValidationError(f"Evidence bundle contains a malformed {label} ID.")
        if item_id in values:
            raise EvidenceValidationError(f"Evidence bundle contains duplicate {label} IDs.")
        values[item_id] = item
    return values


def source_scope_payload(scope: SourceScope) -> dict[str, Any]:
    return {
        "id": scope.id,
        "investigationId": scope.investigation_id,
        "sourceId": scope.source_id,
        "modality": scope.modality,
        "sourceKind": scope.source_kind,
        "fields": list(scope.fields),
        "table": scope.table,
        "filters": [_json_safe(item, label="filter") for item in scope.filters],
        "timeWindow": _json_safe(scope.time_window, label="time_window") if scope.time_window is not None else None,
        "sourceVersion": scope.source_version,
    }


def execution_payload(execution: ExecutionRecord) -> dict[str, Any]:
    return {
        "id": execution.id,
        "investigationId": execution.investigation_id,
        "stepId": execution.step_id,
        "sourceScopeIds": list(execution.source_scope_ids),
        "resultArtifactId": execution.result_artifact_id,
        "executor": execution.executor,
        "operations": list(execution.operations),
        "queryTemplate": execution.query_template,
        "parameters": _json_safe(execution.parameters, label="execution parameters"),
        "elapsedMs": execution.elapsed_ms,
    }


def result_artifact_payload(artifact: ResultArtifact) -> dict[str, Any]:
    return {
        "id": artifact.id,
        "investigationId": artifact.investigation_id,
        "stepId": artifact.step_id,
        "sourceScopeIds": list(artifact.source_scope_ids),
        "columns": list(artifact.columns),
        "rows": [_json_safe(row, label="result row") for row in artifact.rows],
        "rowCount": artifact.row_count,
        "rowLimit": artifact.row_limit,
        "truncated": artifact.truncated,
        "coverage": artifact.coverage,
    }


def evidence_payload(item: Evidence) -> dict[str, Any]:
    return {
        "id": item.id,
        "investigationId": item.investigation_id,
        "stepId": item.step_id,
        "sourceScopeId": item.source_scope_id,
        "executionId": item.execution_id,
        "resultArtifactId": item.result_artifact_id,
        "rowIndex": item.row_index,
        "column": item.column,
        "value": _json_safe(item.value, label="evidence value"),
        "metricName": item.metric_name,
        "metricValue": _json_safe(item.metric_value, label="metric value"),
        "unit": item.unit,
        "groupKey": _json_safe(item.group_key, label="group key"),
        "coverage": item.coverage,
        "truncated": item.truncated,
    }


__all__ = [
    "EVIDENCE_BUNDLE_VERSION",
    "MAX_EVIDENCE_BUNDLE_BYTES",
    "Evidence",
    "EvidenceBundle",
    "EvidenceValidationError",
    "ExecutionRecord",
    "ResultArtifact",
    "SourceScope",
    "evidence_bundle_from_payload",
    "evidence_payload",
    "execution_payload",
    "redact_runtime_text",
    "result_artifact_payload",
    "source_scope_payload",
]
