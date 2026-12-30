"""문서 표본에서 컬렉션의 필드 구조를 추정한다(연결·추가할 때, 질문마다 하지 않는다).

MongoDB 문서는 정해진 모양이 없다: 같은 컬렉션에서도 필드가 빠지거나, 같은 필드에 타입이 섞이거나, 배열 안에 문서가 들어 있다.
그래서 표본 문서마다 모든 경로를 걸어 경로별로 다음을 센다.
- 타입 비율(문자열 97%, 숫자 3% 같은 섞임), 그 경로가 있는 문서의 비율(일부 문서에만 있는 필드)
- 배열인지, 배열이면 길이(최소·최대·평균), 배열 안의 필드면 가장 가까운 바깥 배열 경로(``withinArray``)

경로는 MongoDB 질의에 그대로 쓰는 점 표기다(``items.price``는 ``items`` 배열 원소의 ``price``). 표본에 없던 필드는 빠질 수 있다
(실제 서비스들도 표본으로 추정하며 같은 한계를 밝힌다). 값은 세는 데만 쓰고 저장하지 않는다.
"""

from __future__ import annotations

import datetime
import decimal
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

# 걸어 들어가는 깊이와 경로 수의 상한(컬렉션당). 넘는 부분은 세지 않고 ``truncated``로 알린다.
MAX_DEPTH = 6
MAX_PATHS = 400
# 이 비율 미만의 다른 타입은 주 타입을 바꾸지 않는다(드문 잘못 저장된 값). 넘으면 섞인 타입이다.
MIXED_SHARE = 0.02
NUMBER_TYPES = ("int", "long", "double", "decimal")


@dataclass
class _Stats:
    documents: int = 0
    types: dict[str, int] = field(default_factory=dict)
    lengths: list[int] = field(default_factory=list)
    within_array: str | None = None


@dataclass(frozen=True)
class DocumentField:
    """경로 하나의 구조. ``types``는 값 개수 기준 비율(큰 것부터), ``presence``는 경로가 있는 문서의 비율이다."""

    path: str
    data_type: str
    types: tuple[tuple[str, float], ...]
    presence: float
    array: bool
    within_array: str | None
    lengths: tuple[int, int, float] | None

    def payload(self) -> dict[str, Any]:
        document: dict[str, Any] = {"path": self.path, "types": [{"type": name, "share": share} for name, share in self.types],
                                    "presence": self.presence, "array": self.array}
        if self.within_array:
            document["withinArray"] = self.within_array
        if self.lengths is not None:
            document["lengths"] = {"min": self.lengths[0], "max": self.lengths[1], "average": self.lengths[2]}
        return document


@dataclass(frozen=True)
class DocumentStructure:
    sample_size: int
    fields: tuple[DocumentField, ...]
    truncated: bool

    def payload(self) -> dict[str, Any]:
        return {"sampleSize": self.sample_size, "fields": [item.payload() for item in self.fields], "truncated": self.truncated}


def infer_structure(documents: Sequence[Mapping[str, Any]]) -> DocumentStructure:
    """표본 문서들의 경로별 구조. 경로는 처음 나온 순서(문서 안의 필드 순서)를 따른다."""
    stats: dict[str, _Stats] = {}
    truncated = False
    for document in documents:
        seen: set[str] = set()
        truncated = _walk(document, "", None, 0, stats, seen) or truncated
        for path in seen:
            stats[path].documents += 1
    total = len(documents)
    fields = tuple(_field(path, item, total) for path, item in stats.items())
    return DocumentStructure(total, fields, truncated)


def bson_type(value: Any) -> str:
    """값의 BSON 타입 이름(MongoDB ``$type`` 이름과 같다)."""
    try:
        from bson import Decimal128, Int64, ObjectId, Regex, Timestamp
        from bson.binary import Binary
    except ImportError:  # pragma: no cover
        Decimal128 = Int64 = ObjectId = Regex = Timestamp = Binary = ()  # type: ignore[assignment]
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if Int64 and isinstance(value, Int64):
        return "long"
    if isinstance(value, int):
        return "int" if -2**31 <= value < 2**31 else "long"
    if isinstance(value, float):
        return "double"
    if (Decimal128 and isinstance(value, Decimal128)) or isinstance(value, decimal.Decimal):
        return "decimal"
    if isinstance(value, str):
        return "string"
    if isinstance(value, datetime.datetime):
        return "date"
    if ObjectId and isinstance(value, ObjectId):
        return "objectId"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    if Timestamp and isinstance(value, Timestamp):
        return "timestamp"
    if (Binary and isinstance(value, Binary)) or isinstance(value, bytes):
        return "binData"
    if Regex and isinstance(value, Regex):
        return "regex"
    return "other"


def _walk(value: Mapping[str, Any], prefix: str, within: str | None, depth: int, stats: dict[str, _Stats], seen: set[str]) -> bool:
    """문서 하나를 걷는다. 상한에 닿아 세지 못한 부분이 있으면 True."""
    cut = False
    for key, inner in value.items():
        name = str(key)
        if not name or name.startswith("$") or "." in name:
            # 점이나 $로 시작하는 필드 이름은 집계 경로로 가리킬 수 없다.
            continue
        path = f"{prefix}{name}"
        if path not in stats:
            if len(stats) >= MAX_PATHS:
                cut = True
                continue
            stats[path] = _Stats(within_array=within)
        seen.add(path)
        cut = _count(inner, path, within, depth, stats, seen) or cut
    return cut


def _count(value: Any, path: str, within: str | None, depth: int, stats: dict[str, _Stats], seen: set[str]) -> bool:
    entry = stats[path]
    kind = bson_type(value)
    entry.types[kind] = entry.types.get(kind, 0) + 1
    if kind == "object":
        return _walk(value, f"{path}.", within, depth + 1, stats, seen) if depth + 1 < MAX_DEPTH else True
    if kind == "array":
        entry.lengths.append(len(value))
        cut = False
        for element in value[:200]:
            element_kind = bson_type(element)
            key = f"[{element_kind}]"
            entry.types[key] = entry.types.get(key, 0) + 1
            if element_kind == "object" and depth + 1 < MAX_DEPTH:
                cut = _walk(element, f"{path}.", path, depth + 1, stats, seen) or cut
        return cut or len(value) > 200
    return False


def _field(path: str, item: _Stats, total: int) -> DocumentField:
    values = {name: count for name, count in item.types.items() if not name.startswith("[")}
    elements = {name[1:-1]: count for name, count in item.types.items() if name.startswith("[")}
    counted = sum(values.values()) or 1
    shares = tuple(sorted(((name, round(count / counted, 4)) for name, count in values.items()), key=lambda pair: (-pair[1], pair[0])))
    array = values.get("array", 0) > 0 and values.get("array", 0) >= counted / 2
    lengths = None
    if item.lengths:
        lengths = (min(item.lengths), max(item.lengths), round(sum(item.lengths) / len(item.lengths), 2))
    return DocumentField(path=path, data_type=_type_label(values, elements, array), types=shares,
                         presence=round(item.documents / total, 4) if total else 0.0, array=array,
                         within_array=item.within_array, lengths=lengths)


def _type_label(values: Mapping[str, int], elements: Mapping[str, int], array: bool) -> str:
    """경로의 대표 타입 글: 주 타입 하나(숫자 타입끼리는 넓은 쪽), 배열이면 ``array<원소 타입>``, 2%를 넘게 섞이면
    ``mixed(a,b)``. 빈 값(null)만 있으면 ``null``."""
    if array:
        inner = _type_label(elements, {}, False) if elements else "unknown"
        return f"array<{inner}>"
    present = {name: count for name, count in values.items() if name != "null"}
    if not present:
        return "null"
    total = sum(present.values())
    merged: dict[str, int] = {}
    for name, count in present.items():
        key = "number" if name in NUMBER_TYPES else name
        merged[key] = merged.get(key, 0) + count
    major = [name for name, count in sorted(merged.items(), key=lambda pair: -pair[1]) if count / total > MIXED_SHARE]
    if len(major) > 1:
        return "mixed(" + ",".join(_number_label(present) if name == "number" else name for name in major[:3]) + ")"
    only = major[0] if major else max(merged, key=merged.get)
    return _number_label(present) if only == "number" else only


def _number_label(present: Mapping[str, int]) -> str:
    """숫자 타입끼리 섞였으면 값을 잃지 않는 넓은 쪽(decimal > double > long > int)."""
    for name in ("decimal", "double", "long", "int"):
        if present.get(name):
            return name
    return "double"


def structure_from_payload(value: Any) -> DocumentStructure | None:
    """저장된 구조(``SourceSchema.documentStructure``, 위 ``payload`` 모양)를 검증해 되살린다. 없거나 모양이 틀리면 None
    (구조 없이도 분석은 필드 목록으로 된다). 경로 수는 MAX_PATHS까지만 읽는다."""
    if not isinstance(value, Mapping) or not isinstance(value.get("fields"), list):
        return None
    sample = value.get("sampleSize")
    fields: list[DocumentField] = []
    for item in value["fields"][:MAX_PATHS]:
        if not isinstance(item, Mapping) or not isinstance(item.get("path"), str) or not item["path"] or len(item["path"]) > 512:
            return None
        types = tuple((str(entry.get("type"))[:40], float(entry.get("share")))
                      for entry in item.get("types") or [] if isinstance(entry, Mapping) and isinstance(entry.get("share"), (int, float)))
        presence = item.get("presence")
        within = item.get("withinArray")
        lengths = item.get("lengths")
        fields.append(DocumentField(
            path=item["path"], data_type=types[0][0] if types else "null", types=types[:6],
            presence=float(presence) if isinstance(presence, (int, float)) and 0 <= presence <= 1 else 0.0,
            array=item.get("array") is True, within_array=within if isinstance(within, str) and within else None,
            lengths=(int(lengths.get("min", 0)), int(lengths.get("max", 0)), float(lengths.get("average", 0)))
            if isinstance(lengths, Mapping) and all(isinstance(lengths.get(key), (int, float)) for key in ("min", "max", "average")) else None))
    return DocumentStructure(int(sample) if isinstance(sample, int) and sample >= 0 else 0, tuple(fields), value.get("truncated") is True)


def planner_structure(structure: DocumentStructure) -> list[dict[str, Any]]:
    """모델에게 보내는 경로별 구조(값 없음): 경로, 있는 비율, 배열인지와 배열 길이, 어느 배열 안의 필드인지, 섞인 타입."""
    described: list[dict[str, Any]] = []
    for item in structure.fields:
        entry: dict[str, Any] = {"path": item.path, "presence": round(item.presence, 3)}
        if item.array:
            entry["array"] = True
            if item.lengths is not None:
                entry["length"] = {"min": item.lengths[0], "max": item.lengths[1], "average": round(item.lengths[2], 2)}
        if item.within_array:
            entry["withinArray"] = item.within_array
        if len(item.types) > 1:
            entry["types"] = [{"type": name, "share": round(share, 3)} for name, share in item.types]
        described.append(entry)
    return described
