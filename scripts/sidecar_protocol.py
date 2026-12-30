"""sidecar JSON 줄 protocol의 검증과 직렬화."""

from __future__ import annotations

import datetime
from typing import Any, Mapping, Sequence

from analysis_contracts import AnalysisSourceMetadata, analysis_source_metadata_from_payload
from analysis_engine import (
    AnalysisEngine,
    AnalysisError,
    AnalysisOperation,
    AnalysisOperationType,
    AnalysisPlan,
    AnalysisResult,
    AnalysisSource,
    ExecutionKind,
)
from analysis_limits import MAX_REQUEST_SOURCES
from evidence_models import EvidenceBundle, evidence_bundle_from_payload
from visualization_agent import ChartSpec


def analysis_sources_from_payload(payload: Mapping[str, Any]) -> dict[str, AnalysisSource]:
    source_items = required_mappings(payload, "sources")
    if not source_items:
        raise AnalysisError("Analysis request needs at least one registered DataSource.")
    if len(source_items) > MAX_REQUEST_SOURCES:
        raise AnalysisError(f"Analysis request may include at most {MAX_REQUEST_SOURCES} DataSources.")
    sources: dict[str, AnalysisSource] = {}
    for item in source_items:
        metadata_payload = required_mapping(item, "metadata")
        execution_payload = required_mapping(item, "execution")
        metadata = analysis_source_metadata_from_payload(metadata_payload)
        if metadata.source_id in sources:
            raise AnalysisError("Analysis request contains duplicate DataSource IDs.")
        sources[metadata.source_id] = analysis_source_from_payload(metadata, execution_payload)
    from relationships import enrich_sources
    return enrich_sources(payload, sources)


def analysis_plan_from_payload(payload: Mapping[str, Any]) -> AnalysisPlan:
    source_ids = required_strings(payload, "sourceIds")
    operations_payload = required_mappings(payload, "operations")
    result_limit = payload.get("resultLimit")
    if not isinstance(result_limit, int) or isinstance(result_limit, bool):
        raise AnalysisError("Analysis resultLimit must be an integer.")
    operations: list[AnalysisOperation] = []
    for operation_payload in operations_payload:
        operation_name = required_string(operation_payload, "operation")
        parameters = required_mapping(operation_payload, "parameters")
        try:
            operation_kind = AnalysisOperationType(operation_name)
        except ValueError as error:
            raise AnalysisError("Analysis plan contains an unsupported operation.") from error
        operations.append(AnalysisOperation(operation_kind, parameters))
    stages = payload.get("sourceOperations", {})
    if not isinstance(stages, Mapping):
        raise AnalysisError("sourceOperations must be an object.")
    parsed = {key: analysis_plan_from_payload({"sourceIds": [key], "operations": value, "resultLimit": result_limit}).operations for key, value in stages.items()}
    return AnalysisPlan(source_ids=tuple(source_ids), operations=tuple(operations), result_limit=result_limit, source_operations=parsed)


def analysis_source_from_payload(
    metadata: AnalysisSourceMetadata,
    execution: Mapping[str, Any],
) -> AnalysisSource:
    kind_text = required_string(execution, "kind")
    try:
        kind = ExecutionKind(kind_text)
    except ValueError as error:
        raise AnalysisError("Analysis execution kind is not supported.") from error
    if kind == ExecutionKind.REMOTE:
        raise AnalysisError("This remote DataSource has no registered analysis executor yet.")
    location = optional_string(execution, "location")
    table = optional_string(execution, "table")
    format_hint = optional_string(execution, "formatHint")
    text_encoding = optional_string(execution, "textEncoding")
    dsn = optional_string(execution, "dsn")
    dialect = optional_string(execution, "dialect")
    database_config = None
    database_password = None
    if text_encoding is not None and text_encoding not in {"UTF_8", "CP949", "EUC_KR", "UTF_16_LE", "UTF_16_BE"}:
        raise AnalysisError("Analysis execution received an unsupported text encoding.")
    if kind == ExecutionKind.ODBC:
        if location is not None:
            raise AnalysisError("ODBC analysis accepts a configured DSN reference, not a source location or connection string.")
        # planner나 실행기 코드가 값을 보기 전, 역직렬화 시점에 검증한다.
        # helper는 DSN 이름만 받고, 유일한 연결 표현은 나중에
        # ODBC 경계 안에서 만든다.
        from odbc_executor import validate_dsn_reference

        dsn = validate_dsn_reference(dsn)
    elif kind == ExecutionKind.DIRECT_DATABASE:
        from direct_database import direct_config_payload, validate_direct_database_config

        provider = required_string(execution, "provider")
        database_config = direct_config_payload(
            validate_direct_database_config(provider, required_mapping(execution, "connection"))
        )
        if provider.strip().upper() == "BIGQUERY":
            # 서비스 계정 키, 또는 이 PC의 gcloud 로그인이면 빈 값(bigquery_source가 인증 방식과 맞는지 본다).
            database_password = optional_string(execution, "password") or ""
            if len(database_password) > 65536:
                raise AnalysisError("The Google Cloud key is too large.")
        else:
            database_password = required_string(execution, "password")
            if len(database_password) > 4096:
                raise AnalysisError("Direct database password must contain at most 4096 characters.")
    elif kind == ExecutionKind.DOCUMENT_DATABASE:
        from mongo_connection import PROVIDER, config_payload, validate_mongo_config

        if required_string(execution, "provider").strip().upper() != PROVIDER:
            raise AnalysisError("Document database analysis supports MongoDB only.")
        database_config = config_payload(validate_mongo_config(required_mapping(execution, "connection")))
        database_password = optional_string(execution, "password") or ""
        if len(database_password) > 4096:
            raise AnalysisError("MongoDB password must contain at most 4096 characters.")
        table = required_string(execution, "collection")
        dialect = PROVIDER
    return AnalysisSource(
        metadata=metadata,
        execution_kind=kind,
        location=location,
        table=table,
        format_hint=format_hint,
        text_encoding=text_encoding,
        dsn=dsn,
        dialect=provider if kind == ExecutionKind.DIRECT_DATABASE else dialect,
        database_config=database_config,
        database_password=database_password,
    )


def plan_payload(plan: AnalysisPlan) -> Mapping[str, Any]:
    return {
        "sourceOperations": {key: [{"operation": op.operation.value, "parameters": json_value(op.parameters)} for op in value] for key, value in plan.source_operations.items()},
        "sourceIds": list(plan.source_ids),
        "operations": [
            {"operation": operation.operation.value, "parameters": json_value(operation.parameters)}
            for operation in plan.operations
        ],
        "resultLimit": plan.result_limit,
    }


def result_payload(result: AnalysisResult) -> dict[str, Any]:
    return {
        "sourceIds": list(result.source_ids),
        "executor": result.executor,
        "columns": list(result.columns),
        "rows": [_bounded_row(row) for row in result.rows],
        "rowLimit": result.row_limit,
        "rowCount": result.row_count,
        "truncated": result.truncated,
        "scannedRows": result.scanned_rows,
        "scanLimited": result.scan_limited,
        "appliedOperations": [operation.value for operation in result.applied_operations],
        "coverage": result.coverage.value,
        "executionDetail": json_value(result.execution_detail),
    }


def evidence_bundle_payload(bundle: EvidenceBundle) -> Mapping[str, Any]:
    """IPC용으로 검증된 버전 있는 provenance bundle을 직렬화한다."""
    if not isinstance(bundle, EvidenceBundle):
        raise AnalysisError("Provenance payload needs an EvidenceBundle.")
    return bundle.to_payload()


def chart_spec_payload(chart_spec: ChartSpec) -> Mapping[str, Any]:
    """ChartSpec wire 형태. ECharts renderer를 위해 더한 필드는 설정됐을 때만 나온다."""
    payload: dict[str, Any] = {
        "kind": chart_spec.kind,
        "title": chart_spec.title,
        "columns": list(chart_spec.columns),
        "rows": [_bounded_row(row) for row in chart_spec.rows],
        "xField": chart_spec.x_field,
        "yFields": list(chart_spec.y_fields),
        "reason": chart_spec.reason,
    }
    encoding = {
        key: value
        for key, value in (("series", chart_spec.series_field), ("size", chart_spec.size_field), ("hierarchy", list(chart_spec.hierarchy)),
                           ("lines", list(chart_spec.line_fields)))
        if value
    }
    if encoding:
        payload["encoding"] = encoding
    if chart_spec.options:
        payload["options"] = dict(chart_spec.options)
    if chart_spec.field_labels:
        payload["fieldLabels"] = dict(chart_spec.field_labels)
    if chart_spec.units:
        payload["units"] = dict(chart_spec.units)
    if chart_spec.truncated:
        payload["truncated"] = True
    if chart_spec.unavailable_reason is not None:
        payload["unavailableReason"] = chart_spec.unavailable_reason
    if chart_spec.unsupported_looks:
        payload["unsupportedLooks"] = list(chart_spec.unsupported_looks)
    # 빈 의미 목록도 보낸다: 필드가 없으면 화면은 의미를 기록하기 전의 결과로 보고 값 모양으로 추측한다.
    if chart_spec.field_meanings is not None:
        payload["fieldMeanings"] = {column: dict(meaning) for column, meaning in chart_spec.field_meanings.items()}
    if chart_spec.comparison is not None:
        payload["comparison"] = {"value": chart_spec.comparison["value"], "periods": [dict(item) for item in chart_spec.comparison["periods"]]}
    return payload


def _bounded_row(row: Mapping[str, Any]) -> Any:
    """sidecar를 떠나는 결과나 차트 행: 모든 실행기의 긴 텍스트 셀을 자른다(MAX_RESULT_CELL_CHARACTERS)."""
    from analysis_engine import bounded_text
    from analysis_limits import MAX_RESULT_CELL_CHARACTERS

    return {key: bounded_text(value, MAX_RESULT_CELL_CHARACTERS) for key, value in json_value(row).items()}


def json_value(value: Any) -> Any:
    """런타임 경로를 드러내지 않고 결정적 엔진 값을 JSON으로 바꾼다."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [json_value(item) for item in value]
    return str(value)


def requested_at_from_payload(payload: Mapping[str, Any]) -> datetime.datetime | None:
    """요청의 선택 필드 ``requestedAt``(UTC offset이 붙은 ISO 시각)을 시간대 있는 시각으로. 없으면 None이다.
    데스크톱은 보내지 않으며(sidecar가 요청을 받을 때 한 번 읽는다), 테스트와 재현이 기준 시각을 정할 때 쓴다."""
    value = payload.get("requestedAt")
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 40:
        raise AnalysisError("requestedAt must be an ISO date and time with its UTC offset.")
    try:
        moment = datetime.datetime.fromisoformat(value)
    except ValueError as error:
        raise AnalysisError("requestedAt must be an ISO date and time with its UTC offset.") from error
    if moment.tzinfo is None:
        raise AnalysisError("requestedAt must carry its UTC offset.")
    return moment


def required_string(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise AnalysisError(f"Analysis {key} must be a non-empty string.")
    return value


def optional_string(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise AnalysisError(f"Analysis {key} must be a string.")
    return value


def required_mapping(payload: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = payload.get(key)
    if not isinstance(value, Mapping):
        raise AnalysisError(f"Analysis {key} must be an object.")
    return value


def required_mappings(payload: Mapping[str, Any], key: str) -> tuple[Mapping[str, Any], ...]:
    value = payload.get(key)
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not all(isinstance(item, Mapping) for item in value):
        raise AnalysisError(f"Analysis {key} must be an array of objects.")
    return tuple(value)


def required_strings(payload: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = payload.get(key)
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value or not all(isinstance(item, str) and item for item in value):
        raise AnalysisError(f"Analysis {key} must be a non-empty array of strings.")
    return tuple(value)
