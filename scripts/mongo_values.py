"""MongoDB 문서를 결과 표로: 하위 문서를 컬럼으로 펴고 BSON 값을 결과 값으로 바꾼다."""

from __future__ import annotations

import datetime
import decimal
import json
from typing import Any, Mapping, Sequence


def rows_from_documents(documents: Sequence[Mapping[str, Any]]) -> tuple[list[str], list[list[Any]]]:
    """결과 문서를 표로 편다: 처음 나온 순서의 키가 컬럼이고, 하위 문서는 ``부모.자식`` 컬럼으로 편다(두 단계까지).
    배열과 더 깊은 문서는 JSON 글자로 둔다. 없는 키는 빈 값이다. 값 변환은 ``plain_value``."""
    columns: list[str] = []
    flattened: list[dict[str, Any]] = []
    for document in documents:
        row: dict[str, Any] = {}
        for key, value in document.items():
            if isinstance(value, Mapping) and value and len(value) <= 16:
                for child, inner in value.items():
                    row[f"{key}.{child}"] = inner
            else:
                row[str(key)] = value
        for key in row:
            if key not in columns:
                columns.append(key)
        flattened.append(row)
    # 그룹 키(``_id``)를 하위 문서로 둔 결과는 ``_id.region`` 대신 ``region``으로 보인다(다른 컬럼과 겹치지 않을 때).
    renamed = {column: column[4:] for column in columns
               if column.startswith("_id.") and column[4:] not in columns}
    columns = [renamed.get(column, column) for column in columns]
    # ``{_id: null}``로 묶은 전체 합계의 빈 그룹 키는 컬럼이 아니다.
    if "_id" in columns and len(columns) > 1 and all(row.get("_id") is None for row in flattened):
        columns.remove("_id")
    records = [[plain_value(row.get(original)) for original in [_original(column, renamed) for column in columns]] for row in flattened]
    return columns, records


def plain_value(value: Any) -> Any:
    """BSON 값을 결과 값으로: ObjectId는 글자, Decimal128은 정확한 소수, 날짜(UTC)는 시간대가 있는 시각(사용자 현지 시각으로
    바꾸는 일은 ``analysis_engine.engine_value``가 한다), 바이너리·정규식은 글자, 배열·문서는 JSON 글자."""
    try:
        from bson import Decimal128, ObjectId, Regex, Timestamp
        from bson.binary import Binary
    except ImportError:  # pragma: no cover
        Decimal128 = ObjectId = Regex = Timestamp = Binary = ()  # type: ignore[assignment]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime.datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=datetime.timezone.utc)
    if Decimal128 and isinstance(value, Decimal128):
        return value.to_decimal()
    if isinstance(value, decimal.Decimal):
        return value
    if ObjectId and isinstance(value, ObjectId):
        return str(value)
    if Timestamp and isinstance(value, Timestamp):
        return value.as_datetime()
    if Binary and isinstance(value, (Binary, bytes)):
        return f"<binary {len(value)} bytes>"
    if Regex and isinstance(value, Regex):
        return f"/{value.pattern}/{value.flags}"
    if isinstance(value, (list, tuple, Mapping)):
        return json.dumps(_jsonable(value), ensure_ascii=False, default=str)[:4096]
    return str(value)


def _original(column: str, renamed: Mapping[str, str]) -> str:
    for original, shown in renamed.items():
        if shown == column:
            return original
    return column


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _jsonable(inner) for key, inner in list(value.items())[:200]}
    if isinstance(value, (list, tuple)):
        return [_jsonable(inner) for inner in list(value)[:200]]
    converted = plain_value(value)
    if isinstance(converted, datetime.datetime):
        return converted.isoformat()
    if isinstance(converted, decimal.Decimal):
        return str(converted)
    return converted
