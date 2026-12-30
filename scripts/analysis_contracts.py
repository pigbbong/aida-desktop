"""데스크톱 앱이 제공하는 메타데이터의 읽기 전용 Python 계약.

데스크톱은 분석 요청이 Python sidecar에 닿기 전에 이 형태로 직렬화한다.
계약은 소스 구조와 사용자가 확인한 의미 정보만 담는다.
소스 경로, credential, 소스 행은 없고 DataSource에 쓰지 않는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import PureWindowsPath
from typing import Any, Mapping, Sequence


class SemanticType(str, Enum):
    """사용자가 AIDA에서 고른, 형식과 무관한 의미."""

    IDENTIFIER = "IDENTIFIER"
    CATEGORY = "CATEGORY"
    STATUS_CODE = "STATUS_CODE"
    MONETARY_VALUE = "MONETARY_VALUE"
    QUANTITY = "QUANTITY"
    PERCENTAGE = "PERCENTAGE"
    DURATION = "DURATION"
    EVENT_TIME = "EVENT_TIME"
    DATE = "DATE"
    ENTITY_NAME = "ENTITY_NAME"
    EMAIL = "EMAIL"
    PHONE_NUMBER = "PHONE_NUMBER"
    IP_ADDRESS = "IP_ADDRESS"
    URL = "URL"
    FREE_TEXT = "FREE_TEXT"
    CUSTOM = "CUSTOM"


@dataclass(frozen=True)
class SourceField:
    name: str
    data_type: str
    # 타입만으로 알 수 없을 때 값이 어떻게 적혀 있는지("YYYYMMDD"), 연결 시 관찰한 것.
    stored_as: str = ""


@dataclass(frozen=True)
class ColumnValueMeaning:
    value: str
    meaning: str


@dataclass(frozen=True)
class ColumnReference:
    """사용자가 지정한 참조: 이 필드의 값은 다른 소스(문서 컬렉션) ``source_id``의 ``field`` 값을 가리킨다
    (tests/fixtures/contracts/column-reference.json). AIDA가 추론하지 않는다."""

    source_id: str
    field: str


@dataclass(frozen=True)
class ColumnMetadata:
    field_name: str
    semantic_type: SemanticType | None
    unit: str
    description: str
    value_meanings: tuple[ColumnValueMeaning, ...]
    binding_role: str | None
    origin: str
    structure_fingerprint: str
    is_stale: bool
    # 데이터를 아는 사람이 적은, 집계할 때 이 컬럼을 다루는 방법("paid만 매출로 집계").
    rule: str = ""
    # 관찰보다 우선하는 사용자 선택: "" 자동, "AS_IS" 있는 그대로, 또는 형식 이름.
    stored_as: str = ""
    # 타입이 말해 주지 않을 때 시간 컬럼 값의 저장 방식: "UTC", "LOCAL"(사용자 시간대) 또는 고정
    # offset(예: "+09:00"). 아무도 알려 주지 않았으면 ""(time_zone_choice()).
    time_zone: str = ""
    # 사용자가 지정한 참조(문서 컬렉션 사이). 없으면 None.
    reference: ColumnReference | None = None


@dataclass(frozen=True)
class CodeMap:
    """프로젝트의 작은 테이블에서 한 텍스트 컬럼의 각 값이 다른 컬럼의 값 하나를 가리키는 대응
    (code_mappings.source_code -> standard_code: "D" -> "DELIVERED"). 데이터를 연결할 때 한 번 읽는다."""

    from_field: str
    to_field: str
    values: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ForeignKeyMetadata:
    """질의 가능한 소스가 알려 주는, 메타데이터 전용 관계."""

    columns: tuple[str, ...]
    referenced_table: str
    referenced_columns: tuple[str, ...]


@dataclass(frozen=True)
class RelationalMetadata:
    """계획에 쓸 수 있는 provider 중립 관계 정보."""

    catalog: str
    schema: str
    table: str
    primary_key: tuple[str, ...]
    foreign_keys: tuple[ForeignKeyMetadata, ...]


@dataclass(frozen=True)
class AnalysisSourceMetadata:
    source_id: str
    source_kind: str
    provider: str
    format: str
    modality: str
    capabilities: tuple[str, ...]
    fields: tuple[SourceField, ...]
    column_metadata: tuple[ColumnMetadata, ...]
    # 이 필드들은 의도적으로 메타데이터 전용이다. planner에게 경로, credential,
    # provider 연결, 소스 행 없이 freshness와 관계 맥락을
    # 준다.
    freshness: str = "UNKNOWN"
    relational_metadata: RelationalMetadata | None = None
    relationships: tuple[Mapping[str, Any], ...] = ()
    # 로컬 파일 소스의 파일 이름(경로는 아님). planner가 파일을 구분할 수 있게 한다.
    display_name: str | None = None
    # 소스 전체에 대한 자유 메모(지표 정의, 뺄 행, 어느 테이블이 기준인지)와
    # 저장할 때 AIDA가 그것에서 이해한 것(note_definitions.py). 그 전에는 없다.
    source_note: str = ""
    note_definitions: Mapping[str, Any] | None = None
    # 데이터를 연결할 때 작성한 AI 개요. 사용자 메모가 없을 때만 쓴다.
    draft_overview: str = ""
    # 데이터를 연결할 때 한 번 관찰한, 값 종류가 적은 텍스트 필드의 저장값({field: (value, ...)}).
    observed_values: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # 이 소스가 작은 코드표일 때 가진 코드 대응(metadata_draft.code_maps). 연결 시 읽는다.
    code_maps: tuple[CodeMap, ...] = ()
    # 연결·새로고침 때 관찰한 시간 필드의 데이터 범위((field, earliest, latest), metadata_draft). 표 선택에 쓴다.
    observed_time_ranges: tuple[tuple[str, str, str], ...] = ()
    # 문서형 컬렉션의 경로별 구조(표본에서 읽은 있는 비율·배열·섞인 타입, mongo_structure). 다른 소스는 None.
    document_structure: Any = None


def analysis_source_metadata_from_payload(payload: Mapping[str, Any]) -> AnalysisSourceMetadata:
    """Rust `AnalysisSourceMetadata` JSON payload를 Python에서 쓰도록 검증한다."""
    schema = _mapping(payload, "schema")
    observed = _observed_columns(payload.get("observedColumns"))
    fields = tuple(_field_from_payload(item, observed) for item in _mappings(schema, "fields"))
    column_metadata = tuple(_column_metadata_from_payload(item) for item in _mappings(payload, "columnMetadata"))
    return AnalysisSourceMetadata(
        source_id=_string(payload, "sourceId"),
        source_kind=_string(payload, "sourceKind"),
        provider=_string(payload, "provider"),
        format=_string(payload, "format"),
        modality=_string(payload, "modality"),
        capabilities=tuple(_strings(payload, "capabilities")),
        fields=fields,
        column_metadata=column_metadata,
        freshness=_optional_string(payload, "freshness", "UNKNOWN"),
        relational_metadata=_relational_metadata_from_payload(payload.get("relationalMetadata")),
        display_name=_file_name(payload.get("displayName")),
        source_note=_optional_string(payload, "sourceNote", "")[:4000],
        note_definitions=payload.get("noteDefinitions") if isinstance(payload.get("noteDefinitions"), Mapping) else None,
        draft_overview=_optional_string(payload, "draftOverview", "")[:600],
        observed_values=_observed_values(payload.get("observedValues")),
        code_maps=code_maps_from_payload(payload.get("codeMaps")),
        observed_time_ranges=_observed_time_ranges(payload.get("observedTimeRanges")),
        document_structure=_document_structure(schema.get("documentStructure")),
    )


def _document_structure(value: Any) -> Any:
    """저장된 문서 구조(선택). 모양이 틀리면 없는 것으로 본다(필드 목록만으로도 분석한다)."""
    if value is None:
        return None
    from mongo_structure import structure_from_payload

    return structure_from_payload(value)


def _file_name(value: Any) -> str | None:
    """파일 이름만 남긴다. 폴더 부분은 버려서 어떤 경로도 planner에 닿지 않게 한다."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("displayName must be a string or null.")
    name = PureWindowsPath(value.strip()).name.strip()
    if not name or len(name) > 255 or any(ord(character) < 32 for character in name):
        return None
    return name


def _column_metadata_from_payload(payload: Mapping[str, Any]) -> ColumnMetadata:
    semantic_type_value = payload.get("semanticType")
    if semantic_type_value is not None and not isinstance(semantic_type_value, str):
        raise ValueError("semanticType must be a string or null.")
    binding_role = payload.get("bindingRole")
    if binding_role is not None and not isinstance(binding_role, str):
        raise ValueError("bindingRole must be a string or null.")
    is_stale = payload.get("isStale")
    if not isinstance(is_stale, bool):
        raise ValueError("isStale must be a boolean.")
    return ColumnMetadata(
        field_name=_string(payload, "fieldName"),
        semantic_type=SemanticType(semantic_type_value) if semantic_type_value else None,
        unit=_string(payload, "unit"),
        description=_string(payload, "description"),
        value_meanings=tuple(
            ColumnValueMeaning(value=_string(item, "value"), meaning=_string(item, "meaning"))
            for item in _mappings(payload, "valueMeanings")
        ),
        binding_role=binding_role,
        origin=_string(payload, "origin"),
        structure_fingerprint=_string(payload, "structureFingerprint"),
        is_stale=is_stale,
        stored_as=payload.get("storedAs") if isinstance(payload.get("storedAs"), str) else "",
        rule=_optional_string(payload, "rule", "")[:2000],
        time_zone=time_zone_choice(payload.get("timeZone")),
        reference=column_reference(payload.get("reference")),
    )


def column_reference(value: Any) -> ColumnReference | None:
    """저장된 참조 ``{sourceId, field}``. 형식이 맞지 않으면 없는 것으로 읽는다(저장할 때 데스크톱이 검사한다)."""
    if not isinstance(value, Mapping):
        return None
    source_id, field = value.get("sourceId"), value.get("field")
    if not isinstance(source_id, str) or not isinstance(field, str) or not source_id.strip() or not field.strip():
        return None
    return ColumnReference(source_id=source_id.strip()[:256], field=field.strip()[:256])


_OFFSET = re.compile(r"^[+-](0\d|1[0-4]):[0-5]\d$")
MAX_CODE_MAPS = 20
MAX_CODE_MAP_VALUES = 200


def time_zone_choice(value: Any) -> str:
    """planner가 읽는 컬럼의 저장 시간대: "UTC", "LOCAL" 또는 offset "+HH:MM". 그 밖에는 ""
    (tests/fixtures/contracts/column-time-zone.json)."""
    if not isinstance(value, str):
        return ""
    text = value.strip().upper()
    if text in {"UTC", "LOCAL"}:
        return text
    return text if _OFFSET.match(text) else ""


def code_maps_from_payload(value: Any) -> tuple[CodeMap, ...]:
    """데스크톱에서 온 ``[{from, to, values: {code: value}}]``를 제한해서 받는다. 형식이 잘못된 것은 뺀다."""
    if not isinstance(value, list):
        return ()
    maps = []
    for item in value[:MAX_CODE_MAPS]:
        if not isinstance(item, Mapping) or not isinstance(item.get("from"), str) or not isinstance(item.get("to"), str):
            continue
        pairs = item.get("values")
        if not isinstance(pairs, Mapping):
            continue
        values = tuple((str(code)[:120], str(target)[:120]) for code, target in list(pairs.items())[:MAX_CODE_MAP_VALUES]
                       if isinstance(code, str) and isinstance(target, str))
        if values:
            maps.append(CodeMap(item["from"][:200], item["to"][:200], values))
    return tuple(maps)


def _relational_metadata_from_payload(value: Any) -> RelationalMetadata | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("relationalMetadata must be an object or null.")
    foreign_keys_value = value.get("foreignKeys", [])
    if not isinstance(foreign_keys_value, Sequence) or isinstance(foreign_keys_value, (str, bytes)):
        raise ValueError("relationalMetadata.foreignKeys must be an array.")
    foreign_keys: list[ForeignKeyMetadata] = []
    for foreign_key in foreign_keys_value:
        if not isinstance(foreign_key, Mapping):
            raise ValueError("relationalMetadata.foreignKeys must contain objects.")
        foreign_keys.append(
            ForeignKeyMetadata(
                columns=tuple(_strings(foreign_key, "columns")),
                referenced_table=_string(foreign_key, "referencedTable"),
                referenced_columns=tuple(_strings(foreign_key, "referencedColumns")),
            )
        )
    return RelationalMetadata(
        catalog=_string(value, "catalog"),
        schema=_string(value, "schema"),
        table=_string(value, "table"),
        primary_key=tuple(_strings(value, "primaryKey")),
        foreign_keys=tuple(foreign_keys),
    )


def _mapping(payload: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = payload.get(key)
    if not isinstance(value, Mapping):
        raise ValueError(f"{key} must be an object.")
    return value


def _mappings(payload: Mapping[str, Any], key: str) -> tuple[Mapping[str, Any], ...]:
    value = payload.get(key)
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError(f"{key} must be an array.")
    if not all(isinstance(item, Mapping) for item in value):
        raise ValueError(f"{key} must contain only objects.")
    return tuple(value)


def _strings(payload: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = payload.get(key)
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError(f"{key} must be an array.")
    if not all(isinstance(item, str) for item in value):
        raise ValueError(f"{key} must contain only strings.")
    return tuple(value)


def _string(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string.")
    return value


def _optional_string(payload: Mapping[str, Any], key: str, default: str) -> str:
    value = payload.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string.")
    return value


def _field_from_payload(item: Mapping[str, Any], observed: Mapping[str, Mapping[str, str]]) -> SourceField:
    """관찰 결과를 붙인 schema 필드. 관찰한 타입은 소스가 선언하지 않은 타입만 채운다."""
    name, declared = _string(item, "name"), _string(item, "dataType")
    reading = observed.get(name, {})
    undeclared = declared.upper() in {"", "UNKNOWN"}
    return SourceField(name=name, data_type=reading.get("type", declared) if undeclared else declared, stored_as=reading.get("storedAs", ""))


def _observed_columns(value: Any) -> Mapping[str, Mapping[str, str]]:
    """데스크톱에서 온 ``{field: {"type"?, "storedAs"?}}``. 형식이 잘못된 것은 빼고 추측하지 않는다."""
    if not isinstance(value, Mapping):
        return {}
    return {str(name): {key: text[:60] for key, text in reading.items() if key in {"type", "storedAs"} and isinstance(text, str) and text}
            for name, reading in value.items() if isinstance(name, str) and isinstance(reading, Mapping)}


def _observed_time_ranges(value: Any) -> tuple[tuple[str, str, str], ...]:
    """데스크톱에서 온 ``{field: [earliest, latest]}``. 두 글자 경계값이 아닌 것은 빼고 추측하지 않는다."""
    if not isinstance(value, Mapping):
        return ()
    return tuple((name, bounds[0][:40], bounds[1][:40]) for name, bounds in value.items()
                 if isinstance(name, str) and isinstance(bounds, list) and len(bounds) == 2 and all(isinstance(item, str) and item for item in bounds))


def _observed_values(value: Any) -> Mapping[str, tuple[str, ...]]:
    """데스크톱에서 온 ``{field: [stored value, ...]}``. 형식이 잘못된 것은 빼고 추측하지 않는다."""
    if not isinstance(value, Mapping):
        return {}
    return {str(name): tuple(str(item)[:120] for item in items[:100] if isinstance(item, (str, int, float)))
            for name, items in value.items() if isinstance(name, str) and isinstance(items, list)}
