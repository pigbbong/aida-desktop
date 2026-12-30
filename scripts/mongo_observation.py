"""MongoDB 컬렉션 하나의 연결 시 관찰(메타데이터 초안, ``metadata_draft._observe``): 값 종류가 적은 글자 필드의 저장값,
숫자 필드의 범위, 날짜 필드의 범위. 다른 소스의 ``data_profile.SourceProfile``과 같은 모양이다.

컬렉션 전체를 ``$facet`` 집계 하나로 읽는다(필드마다 하위 집계 하나, 시간 한도 안). 배열 안의 필드(``items.category``)는 그
배열을 펼쳐 원소마다 센다. 읽지 못하면 빈 관찰이며 초안은 그대로 진행한다. 값은 모델에게 보내기 전에 글자 수가 잘린다(metadata_draft).
"""

from __future__ import annotations

import datetime
from typing import Any, Mapping

from analysis_models import AnalysisError, AnalysisSource
from data_profile import SourceProfile
from mongo_runner import connection_of
from mongo_source import aggregate
from user_time import local_time

# 관찰 집계 하나의 시간 한도(초)와 필드 종류마다 보는 필드 수.
OBSERVATION_TIMEOUT_SECONDS = 20.0
MAX_TEXT_FIELDS = 40
MAX_RANGE_FIELDS = 30
_NUMBER_TYPES = {"int", "long", "double", "decimal"}


def observe_collection(source: AnalysisSource, max_listed: int) -> SourceProfile:
    """컬렉션 하나의 프로필. 연결하거나 읽을 수 없으면 비어 있다."""
    connection = connection_of({source.metadata.source_id: source})
    if connection is None:
        return SourceProfile()
    arrays = _arrays(source)
    kinds = {item.name: (item.data_type or "").lower() for item in source.metadata.fields}
    texts = [name for name, kind in kinds.items() if kind == "string"][:MAX_TEXT_FIELDS]
    numbers = [name for name, kind in kinds.items() if kind in _NUMBER_TYPES][:MAX_RANGE_FIELDS]
    dates = [name for name, kind in kinds.items() if kind == "date"][:MAX_RANGE_FIELDS]
    facets: dict[str, list[dict[str, Any]]] = {}
    names: dict[str, tuple[str, str]] = {}
    for index, path in enumerate(texts):
        key = f"t{index}"
        names[key] = ("text", path)
        facets[key] = [*_unwinds(path, arrays), {"$match": {path: {"$type": "string"}}},
                       {"$group": {"_id": f"${path}", "n": {"$sum": 1}}}, {"$sort": {"n": -1, "_id": 1}}, {"$limit": max_listed + 1}]
    for index, path in enumerate([*numbers, *dates]):
        key = f"r{index}"
        names[key] = ("date" if path in dates else "number", path)
        wanted = "date" if path in dates else ["int", "long", "double", "decimal"]
        facets[key] = [*_unwinds(path, arrays), {"$match": {path: {"$type": wanted}}},
                       {"$group": {"_id": None, "low": {"$min": f"${path}"}, "high": {"$max": f"${path}"}}}]
    if not facets:
        return SourceProfile()
    try:
        documents, _ = aggregate(*connection, str(source.table), [{"$facet": facets}], 1, OBSERVATION_TIMEOUT_SECONDS)
    except AnalysisError:
        return SourceProfile()
    found = documents[0] if documents else {}
    stored: list[tuple[str, tuple[tuple[str, int], ...]]] = []
    numeric: list[tuple[str, float | int, float | int]] = []
    times: list[tuple[str, str, str]] = []
    for key, (kind, path) in names.items():
        rows = found.get(key) or []
        if kind == "text":
            if 0 < len(rows) <= max_listed:
                stored.append((path, tuple((str(row["_id"]), int(row["n"])) for row in rows if row.get("_id") is not None)))
        elif rows and rows[0].get("low") is not None:
            low, high = rows[0]["low"], rows[0]["high"]
            if kind == "date" and isinstance(low, datetime.datetime) and isinstance(high, datetime.datetime):
                times.append((path, _local_text(low), _local_text(high)))
            elif kind == "number":
                try:
                    numeric.append((path, _number(low), _number(high)))
                except (TypeError, ValueError):
                    continue
    return SourceProfile(stored_values=tuple(stored), numeric_ranges=tuple(numeric), time_ranges=tuple(times))


def _arrays(source: AnalysisSource) -> dict[str, str]:
    """경로 → 그 경로를 담은 배열(표본 구조에서). 구조가 없으면 부모 필드의 타입이 배열인 경로."""
    structure = getattr(source.metadata, "document_structure", None)
    if structure is not None:
        return {item.path: item.within_array for item in structure.fields if item.within_array}
    kinds = {item.name: (item.data_type or "").lower() for item in source.metadata.fields}
    found: dict[str, str] = {}
    for name in kinds:
        parts = name.split(".")
        for size in range(len(parts) - 1, 0, -1):
            parent = ".".join(parts[:size])
            if kinds.get(parent, "").startswith("array"):
                found[name] = parent
                break
    return found


def _unwinds(path: str, arrays: Mapping[str, str]) -> list[dict[str, Any]]:
    """배열 안의 경로를 원소마다 읽도록 그 배열(바깥부터)을 펼치는 단계."""
    chain: list[str] = []
    current = arrays.get(path)
    while current and current not in chain and len(chain) < 4:
        chain.insert(0, current)
        current = arrays.get(current)
    return [{"$unwind": f"${array}"} for array in chain]


def _local_text(value: datetime.datetime) -> str:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=datetime.timezone.utc)
    return local_time(moment).replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")


def _number(value: Any) -> float | int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if hasattr(value, "to_decimal"):
        value = value.to_decimal()
    return float(value)
