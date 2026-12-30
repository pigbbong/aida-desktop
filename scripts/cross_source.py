"""결정적인 여러 소스 join을 위해 로컬 소스 단계를 통째로 만든다."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Mapping, Sequence

import duckdb

from analysis_contracts import SourceField
from analysis_limits import MAX_RESULT_ROWS
from analysis_models import (
    AnalysisCoverage,
    AnalysisError,
    AnalysisOperation,
    AnalysisOperationType,
    AnalysisPlan,
    AnalysisSource,
    ExecutionKind,
    UnsupportedAnalysisError,
)
from sql_compiler import _SqlCompiler, _quote_identifier
from direct_database import materialize_direct_database_stage
from odbc_executor import materialize_odbc_stage


# 이것은 전송 batch 크기이지 소스 행 수 한도가 아니다.
_SQLITE_TRANSFER_BATCH_ROWS = 1_000


def execute_cross_source(engine, plan, sources, page, include_row_count):
    """join 전에 모든 행을 단계에 올린다. 일부만 올린 단계에서 결과를 돌려주지 않는다."""
    if len(plan.source_ids) > 8:
        raise AnalysisError("Cross-source analysis supports at most eight participants.")
    if not any(op.operation == AnalysisOperationType.JOIN for op in plan.operations):
        raise AnalysisError("Multiple sources require an explicit join operation.")
    for source_id in plan.source_ids:
        source = sources[source_id]
        if source.execution_kind == ExecutionKind.REMOTE:
            operations = plan.source_operations.get(source_id) or (
                AnalysisOperation(AnalysisOperationType.PROJECT, {"fields": [field.name for field in source.metadata.fields]}),
            )
            remote_stage = AnalysisPlan((source_id,), tuple(operations), MAX_RESULT_ROWS)
            result = engine.execute(remote_stage, {source_id: source})
            if result.truncated or result.coverage != AnalysisCoverage.FULL or result.row_count != len(result.rows):
                raise AnalysisError(f"Source '{source_id}' does not provide an exact complete intermediate for joining.")
            raise UnsupportedAnalysisError("Cross-source remote plans require a dedicated remote join executor.")

    materialized: dict[str, AnalysisSource] = {}
    records: list[Mapping[str, Any]] = []
    try:
        with TemporaryDirectory(prefix="aida-intermediate-") as directory:
            connection = duckdb.connect(":memory:")
            try:
                connection.execute("SET temp_directory = ?", [directory])
                connection.execute("SET preserve_insertion_order = false")
                for index, source_id in enumerate(plan.source_ids):
                    source = sources[source_id]
                    operations = plan.source_operations.get(source_id) or (
                        AnalysisOperation(AnalysisOperationType.PROJECT, {"fields": [field.name for field in source.metadata.fields]}),
                    )
                    stage = AnalysisPlan((source_id,), tuple(operations), MAX_RESULT_ROWS)
                    engine.guard.validate(stage, {source_id: source}, engine.capabilities)
                    if source.execution_kind == ExecutionKind.QUERYABLE:
                        location, fields, row_count, scanned_rows, transfer_batches = _materialize_sqlite_stage(
                            connection, engine, stage, source, index, directory
                        )
                    elif source.execution_kind == ExecutionKind.ODBC:
                        location, fields, row_count, scanned_rows, transfer_batches = materialize_odbc_stage(
                            connection, engine, stage, source, index, directory
                        )
                    elif source.execution_kind == ExecutionKind.DIRECT_DATABASE:
                        location, fields, row_count, scanned_rows, transfer_batches = materialize_direct_database_stage(
                            connection, engine, stage, source, index, directory
                        )
                    else:
                        location, fields, row_count, scanned_rows, transfer_batches = _materialize_duckdb_stage(
                            connection, engine, stage, source, index, directory
                        )
                    metadata = replace(source.metadata, fields=fields, format="PARQUET")
                    materialized[source_id] = replace(
                        source,
                        metadata=metadata,
                        execution_kind=ExecutionKind.LOCAL_FILE,
                        location=location,
                        table=None,
                        format_hint="PARQUET",
                        dsn=None,
                        dialect=None,
                        remote_client=None,
                    )
                    records.append(
                        {
                            "source_id": source_id,
                            "executor": (
                                "sqlite-read-only"
                                if source.execution_kind == ExecutionKind.QUERYABLE
                                else "odbc-read-only"
                                if source.execution_kind == ExecutionKind.ODBC
                                else "direct-rdb-read-only"
                                if source.execution_kind == ExecutionKind.DIRECT_DATABASE
                                else "duckdb-local"
                            ),
                            "columns": [field.name for field in fields],
                            "row_count": row_count,
                            "scanned_rows": scanned_rows,
                            "truncated": False,
                            "coverage": AnalysisCoverage.FULL.value,
                            "transfer_batches": transfer_batches,
                            "operations": [
                                {"operation": op.operation.value, "parameters": dict(op.parameters)}
                                for op in operations
                            ],
                        }
                    )

                final_plan = replace(plan, source_operations={})
                engine.guard.validate(final_plan, materialized, engine.capabilities)
                result = engine._execute_duckdb(
                    final_plan,
                    materialized,
                    engine.executors.select(materialized[plan.primary_source_id], final_plan),
                    page,
                    include_row_count,
                )
            finally:
                connection.close()
        return replace(
            result,
            executor="cross-source",
            execution_detail={
                **result.execution_detail,
                "source_executions": records,
                "joins": [dict(op.parameters) for op in plan.operations if op.operation == AnalysisOperationType.JOIN],
            },
        )
    except MemoryError as error:
        raise AnalysisError("Cross-source analysis could not finish because available memory was exhausted.") from error
    except OSError as error:
        raise AnalysisError("Cross-source analysis could not finish because local or temporary storage failed.") from error
    except duckdb.Error as error:
        raise AnalysisError("Cross-source analysis could not complete. Check available memory or storage space and try again.") from error


def _materialize_duckdb_stage(connection, engine, plan, source, index, directory):
    compiler = _SqlCompiler(plan, {plan.primary_source_id: source}, dialect="duckdb")
    statement, parameters = compiler.compile()
    engine.guard.validate_compiled_sql(statement)
    engine.guard.validate_compiled_sql(compiler.source_count_sql)
    scanned_rows = _duckdb_count(connection, compiler.source_count_sql)
    path = str(Path(directory) / f"source-{index}-complete.parquet")
    connection.execute(f"COPY ({statement}) TO {_sql_literal(path)} (FORMAT PARQUET)", parameters)
    fields, row_count = _parquet_contract(connection, path)
    return path, fields, row_count, scanned_rows, 0


def _materialize_sqlite_stage(connection, engine, plan, source, index, directory):
    assert source.location is not None and source.table is not None
    compiler = _SqlCompiler(plan, {plan.primary_source_id: source}, dialect="sqlite")
    statement, parameters = compiler.compile()
    # 이 계획은 소스를 열기 전에 검증했다. 생성된 SQL도 다시 검사한다.
    engine.guard.validate_compiled_sql(statement)
    engine.guard.validate_compiled_sql(compiler.source_count_sql)
    uri = Path(source.location).resolve().as_uri() + "?mode=ro"
    try:
        sqlite_connection = sqlite3.connect(uri, uri=True)
    except (OSError, sqlite3.Error) as error:
        raise AnalysisError("SQLite could not open the read-only analysis source.") from error
    try:
        scanned_rows = int(sqlite_connection.execute(compiler.source_count_sql).fetchone()[0])
        cursor = sqlite_connection.execute(statement, parameters)
        column_names = tuple(column[0] for column in cursor.description)
        first_batch = cursor.fetchmany(_SQLITE_TRANSFER_BATCH_ROWS)
        stage_fields, dynamic_types = _sqlite_stage_fields(
            source.metadata.fields, plan.operations, column_names, first_batch
        )
        table_name = f"sqlite_stage_{index}"
        table_sql = ", ".join(
            f"{_quote_identifier(field.name)} {_duckdb_type(field.data_type)}" for field in stage_fields
        )
        connection.execute(f"CREATE TABLE {_quote_identifier(table_name)} ({table_sql})")
        insert_sql = (
            f"INSERT INTO {_quote_identifier(table_name)} VALUES "
            f"({', '.join('?' for _ in stage_fields)})"
        )
        row_count = 0
        transfer_batches = 0
        part_index = 0
        batch = first_batch
        while batch:
            _validate_dynamic_types(stage_fields, dynamic_types, batch)
            connection.executemany(insert_sql, batch)
            row_count += len(batch)
            transfer_batches += 1
            path = str(Path(directory) / f"source-{index}-part-{part_index:08d}.parquet")
            connection.execute(f"COPY {_quote_identifier(table_name)} TO {_sql_literal(path)} (FORMAT PARQUET)")
            connection.execute(f"DELETE FROM {_quote_identifier(table_name)}")
            part_index += 1
            batch = cursor.fetchmany(_SQLITE_TRANSFER_BATCH_ROWS)
        if transfer_batches == 0:
            path = str(Path(directory) / f"source-{index}-part-00000000.parquet")
            connection.execute(f"COPY {_quote_identifier(table_name)} TO {_sql_literal(path)} (FORMAT PARQUET)")
        connection.execute(f"DROP TABLE {_quote_identifier(table_name)}")
    except sqlite3.Error as error:
        raise AnalysisError("SQLite could not complete this read-only source stage. Check source availability and available resources.") from error
    finally:
        sqlite_connection.close()

    location = str(Path(directory) / f"source-{index}-part-*.parquet")
    parquet_fields, parquet_rows = _parquet_contract(connection, location)
    if parquet_rows != row_count:
        raise AnalysisError("Cross-source staging did not preserve every SQLite row; the join was not run.")
    if tuple(field.name for field in parquet_fields) != column_names:
        raise AnalysisError("Cross-source staging changed the SQLite output schema; the join was not run.")
    return location, parquet_fields, parquet_rows, scanned_rows, transfer_batches


def _sqlite_stage_fields(source_fields, operations, output_columns, first_batch):
    fields = {field.name: field for field in source_fields}
    for operation in operations:
        if operation.operation == AnalysisOperationType.PROJECT:
            fields = {name: fields[name] for name in operation.parameters["fields"]}
        elif operation.operation == AnalysisOperationType.AGGREGATE:
            aggregate = operation.parameters
            fields = {_aggregate_alias(aggregate): _aggregate_field(aggregate, fields)}
        elif operation.operation == AnalysisOperationType.GROUP_BY:
            available_fields = fields
            fields = {name: available_fields[name] for name in operation.parameters["fields"]}
            aggregate = operation.parameters.get("aggregate")
            if aggregate is None:
                fields["count"] = SourceField("count", "BIGINT")
            else:
                fields[_aggregate_alias(aggregate)] = _aggregate_field(aggregate, available_fields)
    # cursor 컬럼 이름이 기준이다. 컴파일러 검증이 이미 단계 연산이
    # 선언된 필드만 참조함을 보장했다.
    output = []
    dynamic_types = {}
    for index, name in enumerate(output_columns):
        data_type = fields[name].data_type
        normalized_type = data_type.strip().upper()
        infer_runtime_type = normalized_type in {"", "UNKNOWN", "ANY", "NULL", "NONE"} or normalized_type.startswith(("NUMERIC", "DECIMAL"))
        if infer_runtime_type:
            values = [row[index] for row in first_batch if row[index] is not None]
            data_type = _infer_sqlite_runtime_type(values) or "VARCHAR"
            dynamic_types[name] = data_type if values else None
        output.append(SourceField(name, data_type))
    return tuple(output), dynamic_types


def _aggregate_alias(aggregate):
    field_name = aggregate["field"]
    function = aggregate["function"].lower()
    return aggregate.get("as", f"{function}_{field_name}")


def _aggregate_field(aggregate, source_fields):
    function = aggregate["function"].lower()
    alias = _aggregate_alias(aggregate)
    if function in {"sum", "avg"}:
        data_type = "DOUBLE"
    elif function == "count":
        data_type = "BIGINT"
    else:
        data_type = source_fields[aggregate["field"]].data_type
    return SourceField(alias, data_type)


def _duckdb_type(data_type):
    """provider 중립 SQLite 타입을 안정적인 DuckDB 단계 컬럼 타입으로 바꾼다."""
    normalized = data_type.upper()
    if any(token in normalized for token in ("BOOL",)):
        return "BOOLEAN"
    if any(token in normalized for token in ("INT",)):
        return "BIGINT"
    if normalized.startswith(("NUMERIC", "DECIMAL")):
        raise AnalysisError("SQLite numeric staging requires runtime type inference to preserve precision.")
    if any(token in normalized for token in ("REAL", "FLOAT", "DOUBLE")):
        return "DOUBLE"
    if "TIMESTAMP" in normalized or "DATETIME" in normalized:
        return "TIMESTAMP"
    if normalized == "DATE":
        return "DATE"
    if normalized == "TIME":
        return "TIME"
    if any(token in normalized for token in ("BLOB", "BINARY", "BYTEA")):
        return "BLOB"
    return "VARCHAR"


def _sqlite_runtime_type(value):
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "BIGINT"
    if isinstance(value, float):
        return "DOUBLE"
    if isinstance(value, bytes):
        return "BLOB"
    return "VARCHAR"


def _infer_sqlite_runtime_type(values):
    if not values:
        return None
    runtime_types = {_sqlite_runtime_type(value) for value in values}
    if len(runtime_types) == 1:
        return next(iter(runtime_types))
    if runtime_types <= {"BIGINT", "DOUBLE"}:
        raise AnalysisError("SQLite numeric field mixes integer and real values; exact cross-source staging was refused.")
    raise AnalysisError("SQLite numeric field contains mixed runtime types; exact cross-source staging was refused.")


def _validate_dynamic_types(fields, dynamic_types, batch):
    for index, field in enumerate(fields):
        if field.name not in dynamic_types:
            continue
        expected_type = dynamic_types[field.name]
        for row in batch:
            value = row[index]
            if value is None:
                continue
            if expected_type is None or not _runtime_type_matches(expected_type, value):
                raise AnalysisError(
                    f"SQLite field '{field.name}' contains mixed or unresolved runtime types; exact cross-source staging was refused."
                )


def _runtime_type_matches(expected_type, value):
    if expected_type == "BIGINT":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "DOUBLE":
        return isinstance(value, float)
    if expected_type == "BOOLEAN":
        return isinstance(value, bool)
    if expected_type == "BLOB":
        return isinstance(value, bytes)
    return isinstance(value, str)


def _parquet_contract(connection, location):
    description = connection.execute("DESCRIBE SELECT * FROM read_parquet(?)", [location]).fetchall()
    fields = tuple(SourceField(row[0], row[1]) for row in description)
    row = connection.execute("SELECT COUNT(*) FROM read_parquet(?)", [location]).fetchone()
    return fields, int(row[0]) if row else 0


def _duckdb_count(connection, statement):
    row = connection.execute(statement).fetchone()
    return int(row[0]) if row else 0


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
