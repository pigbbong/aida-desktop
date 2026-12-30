"""실행한 분석 단계로 제한된 provenance(출처 기록)를 만든다."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import uuid
from typing import Any, Mapping

from analysis_models import AnalysisError, AnalysisOperationType, AnalysisResult
from query_safety import aggregate_specs
from evidence_models import (
    EVIDENCE_BUNDLE_VERSION,
    MAX_EVIDENCE_ITEMS,
    MAX_EVIDENCE_STATEMENT_LENGTH,
    Evidence,
    EvidenceBundle,
    EvidenceValidationError,
    ExecutionRecord,
    ResultArtifact,
    SourceScope,
    _ID_PATTERN,
    _is_sensitive_key,
    _json_safe,
    bounded_cell,
)


@dataclass(frozen=True)
class ExecutedStep:
    """출처 기록의 단계 하나: 실행한 계획과 그 제한된 결과. 일반 분석 경로는 채택한 실행 하나를 단계로 넘긴다."""

    step_id: str
    plan: Any
    result: AnalysisResult


def build_evidence_bundle(
    steps: Sequence[Any],
    sources: Mapping[str, Any] | None = None,
    *,
    investigation_id: str | None = None,
) -> EvidenceBundle:
    """제한된 실행 단계(``ExecutedStep``)로 버전 있는 provenance graph를 만든다.

    메타데이터와 이미 제한된 ``AnalysisResult``만 읽는다.
    선택적 소스 매핑은 modality/schema/table 메타데이터에 쓰며
    런타임 객체로 직렬화하지 않는다.
    """
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes, bytearray)):
        raise EvidenceValidationError("Evidence builder steps must be an array.")
    if len(steps) > 4:
        raise EvidenceValidationError("Evidence builder accepts at most four investigation steps.")
    if investigation_id is None:
        investigation_id = f"inv-{uuid.uuid4().hex}"
    if not isinstance(investigation_id, str) or not _ID_PATTERN.fullmatch(investigation_id):
        raise EvidenceValidationError("Evidence investigation ID must be a safe identifier.")
    runtime_sources = sources or {}
    source_scopes: list[SourceScope] = []
    executions: list[ExecutionRecord] = []
    artifacts: list[ResultArtifact] = []
    evidence: list[Evidence] = []
    seen_steps: set[str] = set()

    for step_number, step in enumerate(steps, start=1):
        step_id = getattr(step, "step_id", None)
        plan = getattr(step, "plan", None)
        result = getattr(step, "result", None)
        if not isinstance(step_id, str) or not _ID_PATTERN.fullmatch(step_id):
            raise EvidenceValidationError("Evidence step ID is malformed.")
        if step_id in seen_steps:
            raise EvidenceValidationError("Evidence bundle contains duplicate step IDs.")
        seen_steps.add(step_id)
        if plan is None or not isinstance(result, AnalysisResult):
            raise EvidenceValidationError("Evidence builder needs a valid plan and AnalysisResult for every step.")
        if tuple(plan.source_ids) != tuple(result.source_ids):
            raise EvidenceValidationError("Evidence plan and result source scopes do not match.")
        if any(source_id not in runtime_sources for source_id in result.source_ids) and sources is not None:
            raise EvidenceValidationError("Evidence result references an unregistered DataSource.")

        column_owners = _result_column_owners(plan, result, runtime_sources)
        scope_ids: list[str] = []
        for source_number, source_id in enumerate(result.source_ids, start=1):
            source = runtime_sources.get(source_id)
            metadata = getattr(source, "metadata", None)
            fields = tuple(field.name for field in getattr(metadata, "fields", ()))
            if not fields:
                fields = tuple(result.columns)
            owned_columns = tuple(column for column in result.columns if source_id in column_owners[column])
            merged_fields = tuple(dict.fromkeys((*fields, *owned_columns)))
            relational = getattr(metadata, "relational_metadata", None)
            scope_id = f"{investigation_id}:scope:{step_number}:{source_number}"
            scope = SourceScope(
                id=scope_id,
                investigation_id=investigation_id,
                source_id=source_id,
                modality=getattr(metadata, "modality", "UNKNOWN"),
                source_kind=getattr(metadata, "source_kind", "UNKNOWN"),
                fields=merged_fields,
                table=getattr(relational, "table", None),
                filters=_scope_filters(plan) + tuple({"operation": op.operation.value, "parameters": _safe_parameters(op.parameters)} for op in plan.source_operations.get(source_id, ()) if op.operation.value == "filter"),
                # AnalysisSourceMetadata는 지금 freshness는 주지만 변하지 않는
                # 소스 버전은 주지 않으므로 freshness를 버전으로 잘못 표시하지 않는다.
                # 나중 adapter가 source_version을 줄 수 있다.
                source_version=getattr(metadata, "source_version", None),
            )
            source_scopes.append(scope)
            scope_ids.append(scope_id)

        artifact_id = f"{investigation_id}:artifact:{step_number}"
        execution_id = f"{investigation_id}:execution:{step_number}"
        columns = tuple(column for column in result.columns if not _is_sensitive_key(column))
        rows = tuple(
            {str(key): _json_safe(bounded_cell(value), label="result value") for key, value in row.items() if not _is_sensitive_key(str(key))}
            for row in result.rows
        )
        artifact = ResultArtifact(
            id=artifact_id,
            investigation_id=investigation_id,
            step_id=step_id,
            source_scope_ids=tuple(scope_ids),
            columns=columns,
            rows=rows,
            row_count=result.row_count,
            row_limit=result.row_limit,
            truncated=result.truncated,
            coverage=result.coverage.value if hasattr(result.coverage, "value") else str(result.coverage),
        )
        artifacts.append(artifact)
        execution = ExecutionRecord(
            id=execution_id,
            investigation_id=investigation_id,
            step_id=step_id,
            source_scope_ids=tuple(scope_ids),
            result_artifact_id=artifact_id,
            executor=result.executor,
            operations=tuple(operation.value if hasattr(operation, "value") else str(operation) for operation in result.applied_operations),
            query_template=f"read_only:{result.executor}:{','.join(item.value if hasattr(item, 'value') else str(item) for item in result.applied_operations)}",
            parameters={**_safe_plan_parameters(plan), **({"source_executions": _json_safe(result.execution_detail["source_executions"], label="source executions")} if "source_executions" in result.execution_detail else {})},
            elapsed_ms=_elapsed_ms(result),
        )
        executions.append(execution)
        for source_id, scope_id in zip(result.source_ids, scope_ids):
            _append_result_evidence(
                evidence, investigation_id, step_id, scope_id, execution_id, artifact,
                source=runtime_sources.get(source_id),
                owned_columns={column for column in result.columns if source_id in column_owners[column]},
                include_row_count=source_id == result.source_ids[0],
            )
        if len(evidence) > MAX_EVIDENCE_ITEMS:
            raise EvidenceValidationError("Evidence bundle contains too many evidence items.")

    return EvidenceBundle(
        version=EVIDENCE_BUNDLE_VERSION,
        investigation_id=investigation_id,
        source_scopes=tuple(source_scopes),
        executions=tuple(executions),
        result_artifacts=tuple(artifacts),
        evidence=tuple(evidence),
    )


def _scope_filters(plan: Any) -> tuple[Mapping[str, Any], ...]:
    filters: list[Mapping[str, Any]] = []
    for operation in getattr(plan, "operations", ()):
        operation_name = operation.operation.value if hasattr(operation.operation, "value") else str(operation.operation)
        if operation_name not in {"filter", "search", "pattern_search", "timeseries", "group_by", "aggregate"}:
            continue
        parameters = _safe_parameters(operation.parameters)
        filters.append({"operation": operation_name, "parameters": parameters})
    return tuple(filters)


def _safe_plan_parameters(plan: Any) -> Mapping[str, Any]:
    return {
        "resultLimit": plan.result_limit,
        "operations": [
            {
                "operation": operation.operation.value if hasattr(operation.operation, "value") else str(operation.operation),
                "parameters": _safe_parameters(_pipeline_statement(operation.parameters)
                                               if operation.operation == AnalysisOperationType.PIPELINE else operation.parameters),
            }
            for operation in plan.operations
        ],
    }


def _pipeline_statement(parameters: Mapping[str, Any]) -> Mapping[str, Any]:
    """MongoDB 집계 계획의 근거: 집계는 SQL 질의처럼 한 줄 글(``statement``)로 남긴다. 집계의 식은 근거 값의 깊이 상한보다
    깊게 중첩될 수 있고, 근거는 실행한 집계를 읽을 수 있게 남기면 된다. 다시 펼칠 원문(``pipelineTemplate``)과 이전 기간
    비교 집계(``comparison``)는 이 실행이 아니라서 넣지 않는다."""
    import json

    kept = {key: value for key, value in parameters.items() if key not in {"pipeline", "pipelineTemplate", "comparison"}}
    pipeline = parameters.get("pipeline")
    # 저장 집계는 확장 JSON 글자다(``mongo_runner.stored_pipeline``). 예전 계획은 객체 배열이다.
    text = pipeline if isinstance(pipeline, str) else json.dumps(pipeline, ensure_ascii=False, separators=(",", ":"), default=str)
    kept["statement"] = text if len(text) <= MAX_EVIDENCE_STATEMENT_LENGTH else text[:MAX_EVIDENCE_STATEMENT_LENGTH - 1] + "…"
    return kept


def _safe_parameters(parameters: Mapping[str, Any]) -> Mapping[str, Any]:
    if not isinstance(parameters, Mapping):
        raise EvidenceValidationError("Evidence operation parameters must be an object.")
    for key in parameters:
        if _is_sensitive_key(str(key)):
            raise EvidenceValidationError("Evidence operation parameters contain a sensitive locator.")
    return _json_safe(parameters, label="operation parameters")


def _elapsed_ms(result: AnalysisResult) -> float | None:
    value = result.execution_detail.get("elapsed_ms") if isinstance(result.execution_detail, Mapping) else None
    if isinstance(value, (int, float)) and value >= 0:
        return float(value)
    return None


def _result_column_owners(plan: Any, result: AnalysisResult, sources: Mapping[str, Any]) -> Mapping[str, set[str]]:
    """오른쪽 필드를 왼쪽에 귀속하지 않고 projection/join/aggregate 계보를 추적한다."""
    primary = plan.source_ids[0]
    owners = {field.name: {primary} for field in getattr(getattr(sources.get(primary), "metadata", None), "fields", ())}
    participants = {primary}
    for op in (*plan.source_operations.get(primary, ()), *plan.operations):
        kind, parameters = op.operation.value, op.parameters
        if kind == "join":
            right = parameters["right_source_id"]
            participants.add(right)
            # 단계에서 생성된 필드도 여전히 그 소스가 소유한다.
            for column in result.columns:
                if column.startswith(right + "."):
                    owners[column] = {right}
        elif kind in {"aggregate", "group_by", "compare", "timeseries"}:
            specs = aggregate_specs(AnalysisOperationType(kind), parameters)
            for aggregate in specs:
                field = aggregate["field"]
                alias = aggregate.get("as", f"{aggregate['function'].lower()}_{field}")
                field_owners = owners.get(field)
                if field_owners is None:
                    field_owners = next(({sid} for sid in participants if sid != primary and field.startswith(sid + ".")), {primary})
                owners[alias] = set(participants) if aggregate["function"].lower() == "count" else set(field_owners)
            if not specs:
                owners["count"] = set(participants)
        elif kind == "ratio":
            owners[parameters["as"]] = set(owners.get(parameters["numerator"], {primary})) | set(owners.get(parameters["denominator"], {primary}))
        elif kind == "distribution":
            owners["count"] = set(participants)
        elif kind == "correlation":
            owners["correlation"] = owners.get(parameters["left_field"], participants) | owners.get(parameters["right_field"], participants)
    return {column: owners.get(column, {primary}) for column in result.columns}


def _append_result_evidence(
    evidence: list[Evidence],
    investigation_id: str,
    step_id: str,
    source_scope_id: str,
    execution_id: str,
    artifact: ResultArtifact,
    *,
    source: Any,
    owned_columns: set[str],
    include_row_count: bool,
) -> None:
    metadata = getattr(source, "metadata", None)
    metadata_by_name = {item.field_name: item for item in getattr(metadata, "column_metadata", ())}
    selected_columns = tuple(column for column in _supporting_columns(artifact) if column in owned_columns)
    if artifact.rows and not selected_columns:
        return
    if not artifact.rows or not selected_columns:
        if not include_row_count:
            return
        evidence.append(
            Evidence(
                id=f"{investigation_id}:evidence:{len(evidence) + 1}",
                investigation_id=investigation_id,
                step_id=step_id,
                source_scope_id=source_scope_id,
                execution_id=execution_id,
                result_artifact_id=artifact.id,
                row_index=None,
                column=None,
                value=None,
                metric_name="row_count",
                metric_value=artifact.row_count,
                coverage=artifact.coverage,
                truncated=artifact.truncated,
            )
        )
        return
    for row_index, row in enumerate(artifact.rows):
        for column in selected_columns:
            value = row.get(column)
            source_id = getattr(metadata, "source_id", "")
            metadata_field = column[len(source_id) + 1:] if source_id and column.startswith(source_id + ".") else column
            semantic = metadata_by_name.get(metadata_field)
            unit = getattr(semantic, "unit", None) or None
            evidence.append(
                Evidence(
                    id=f"{investigation_id}:evidence:{len(evidence) + 1}",
                    investigation_id=investigation_id,
                    step_id=step_id,
                    source_scope_id=source_scope_id,
                    execution_id=execution_id,
                    result_artifact_id=artifact.id,
                    row_index=row_index,
                    column=column,
                    value=value,
                    metric_name=column,
                    metric_value=value,
                    unit=unit,
                    group_key=_group_key(row, column),
                    coverage=artifact.coverage,
                    truncated=artifact.truncated,
                )
            )


def _supporting_columns(artifact: ResultArtifact) -> tuple[str, ...]:
    numeric: list[str] = []
    categorical: list[str] = []
    for column in artifact.columns:
        values = [row.get(column) for row in artifact.rows]
        if any(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
            numeric.append(column)
        else:
            categorical.append(column)
    selected = numeric[:4]
    if categorical:
        selected.append(categorical[0])
    return tuple(dict.fromkeys(selected))


def _group_key(row: Mapping[str, Any], metric_column: str) -> Any:
    for key, value in row.items():
        if key != metric_column and not isinstance(value, (int, float, bool)):
            return value
    return None


__all__ = [
    "ExecutedStep",
    "build_evidence_bundle",
]
