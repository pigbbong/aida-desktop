"""같은 질문의 이전 답의 계산 방식 다시 쓰기.

같은 프로젝트에서 같은 질문(앞뒤 공백만 뺀 글자 그대로)을 다시 하면, 계획에 영향을 준 정보가 그대로일 때 이전 답을 모델 호출 없이
다시 쓴다: 같은 질문이 물을 때마다 다르게 읽히지 않게 한다(2026-12-13 사용자 결정, 이전에는 저장한 답만). 사용자가 저장한 답이 먼저이고,
없으면 그 질문에 가장 최근에 답한 저장하지 않은 답이다(사용자가 정정한 답은 데스크톱이 싣지 않는다). 어느 답이 맞는지는 AIDA가
짐작하지 않는다: 다시 쓰는 것은 일관성을 위한 것이고, 틀린 읽기는 사용자가 정정으로 고친다. 다시 쓴 답도 새 답과 같은 검사(``SqlPlanningModel._sql_plan``)와
실행·결과 검사를 거친다. 상대 기간은 이번 요청 시각으로 다시 계산되고, 답 문장·수치·경고는 새 실행 결과로 만든다.

- 계획 키(``plan_key``): 질문 글자, 소스 범위·엔진·구조·관계·의미 정보(AI 초안 포함), 계획 모델, 시간대,
  지시문·응답 형식, 이 정책의 버전. 데이터 관찰값(연결 시 본 저장값)과 요청 시각은 넣지 않는다.
- 다시 쓸 기록(``replay_record``): 정상으로 끝난 답만 남긴다(수정 실패·경고 유지·결과 경고가 없음).
- 후보 선택(``chosen_candidate``): Rust가 저장한 답(최근에 저장한 것부터)과 저장하지 않은 가장 최근 답 하나를 보내면,
  키가 같은 저장한 답을 먼저, 없으면 키가 같은 저장하지 않은 답을 고른다.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from typing import Any, Mapping, Sequence

# 키 규칙·기록 형식이 바뀌면 올린다. 예전 키의 답은 후보가 되지 않을 뿐이다.
REUSE_POLICY_VERSION = 1
# 다시 쓰는 답에서 옮기지 않는 필드: 계획 전에 멈추는 답(되묻기, "왜?", 데이터 없음)의 것.
_STOPPING_FIELDS = frozenset({"askBack", "whyQuestion", "compareSuggestions", "cannotAnswerReason"})
# 계획에 영향을 주지 않는 메타데이터: 연결할 때 관찰한 데이터 값(행이 늘면 바뀐다).
_OBSERVED_FIELDS = ("observed_values",)
# 키 규칙이 생긴 뒤에 계약에 더한 선택 칸(소스, 컬럼). 비어 있으면 그 칸이 없던 때와 뜻이 같으므로 키에서 뺀다:
# 칸을 더해도 이미 저장한 답의 키가 바뀌지 않는다. 값이 있으면(문서 구조, 지정한 참조) 계획 근거로 키에 든다.
_ADDED_SOURCE_FIELDS = ("document_structure",)
_ADDED_COLUMN_FIELDS = ("reference",)
MAX_ANSWER_CHARACTERS = 40_000


def question_text(request_text: str) -> str:
    """같은 질문의 기준 글자: 앞뒤 공백만 뺀다. 대소문자·안쪽 공백·문장부호는 질문 안의 값일 수 있어 그대로 둔다.
    Rust 후보 조회(analysis_runs.request_text, 저장 전에 trim)와 같은 규칙이다."""
    return request_text.strip()


def plan_key(request_text: str, *, engine: str, tables: Mapping[str, str], sources: Mapping[str, Any],
             model: Sequence[str], utc_offset: str, instructions: Sequence[Any]) -> str:
    """계획 키: 아래가 모두 같아야 이전 답을 다시 쓴다. 작성자(사용자/AI 초안)가 아니라 계획에 영향을 줬는지가 기준이다."""
    document = {
        "policy": REUSE_POLICY_VERSION,
        "question": question_text(request_text),
        "engine": engine,
        "tables": sorted(tables.items()),
        "sources": [_source_identity(source_id, sources[source_id]) for source_id in sorted(sources)],
        "model": list(model),
        "utcOffset": utc_offset,
        "instructions": hashlib.sha256(json.dumps(list(instructions), ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest(),
    }
    text = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return "v%d-%s" % (REUSE_POLICY_VERSION, hashlib.sha256(text.encode("utf-8")).hexdigest()[:32])


def _source_identity(source_id: str, source: Any) -> Mapping[str, Any]:
    """소스 하나의 계획 근거: 메타데이터 전체(구조, 타입, 값 형식, 관계, 메모, 정의, AI 개요, 컬럼 의미, 코드표)에서
    관찰한 데이터 값만 뺀 것과 실행 종류. 실행 세부(경로, 연결)는 넣지 않는다."""
    metadata = dataclasses.asdict(source.metadata)
    for name in _OBSERVED_FIELDS:
        metadata.pop(name, None)
    for name in _ADDED_SOURCE_FIELDS:
        if metadata.get(name) is None:
            metadata.pop(name, None)
    for column in metadata.get("column_metadata") or ():
        for name in _ADDED_COLUMN_FIELDS:
            if column.get(name) is None:
                column.pop(name, None)
    kind = getattr(source, "execution_kind", None)
    return {"sourceId": source_id, "metadata": metadata, "execution": getattr(kind, "value", kind)}


def replay_record(answer: Mapping[str, Any], *, tables: Sequence[str], single: bool, reading: str, chart: bool,
                  question: str | None = None, route: Mapping[str, Any] | None = None, rules: str = "") -> Mapping[str, Any] | None:
    """다시 쓸 수 있게 남기는 답: 모델이 쓴 답(멈추는 필드는 빼고)과 그 답을 받기까지 고른 테이블·읽은 방식·차트 판단.
    너무 큰 답은 남기지 않는다."""
    kept = {key: value for key, value in answer.items() if key not in _STOPPING_FIELDS}
    if not isinstance(kept.get("sql"), str):
        return None
    record = {"answer": kept, "tables": list(tables), "single": bool(single), "reading": reading, "chart": bool(chart)}
    # 같은 질문의 대시보드 요청(route_from): 다시 쓸 때도 그 질문의 판단이다.
    if route and route.get("dashboard") is True:
        record["dashboard"] = True
        if isinstance(route.get("dashboardName"), str):
            record["dashboardName"] = route["dashboardName"]
    if question:
        # 답이 계산된 질문: 다시 쓸 때 "이번 계산 변경"의 근거 문구를 이 글에서 찾는다.
        record["question"] = question
    if rules:
        # 그 답이 받은 정정 규칙 전체의 표시(rules_mark). 저장하지 않은 답을 다시 쓸지 정할 때만 본다(chosen_candidate).
        record["rules"] = rules
    if len(json.dumps(record, ensure_ascii=False, default=str)) > MAX_ANSWER_CHARACTERS:
        return None
    return record


def rules_mark(texts: Sequence[str]) -> str:
    """모델에 보내는 정정 규칙 문장들의 표시. 어긋나면 앞의 것이 이기므로 순서도 든다. 규칙이 없으면 빈 글이다."""
    return hashlib.sha256(json.dumps(list(texts), ensure_ascii=False).encode("utf-8")).hexdigest()[:16] if texts else ""


def chosen_candidate(candidates: Any, key: str, rules: str = "") -> Mapping[str, Any] | None:
    """요청에 실린 이전 답(``reusablePlans``) 중 다시 쓸 하나: 키가 같고 기록이 온전한 답. 사용자가 저장한 답이 먼저이고
    (목록은 최근에 저장한 것부터), 없으면 저장하지 않은 답이다(같은 질문의 가장 최근 답). 저장하지 않은 답은 그때 받은 정정 규칙이
    지금(``rules``)과 같을 때만 쓴다: 다른 말로 적힌 규칙이 이 질문에 맞을 수 있다. 저장한 답은 사용자가 고른 계산이라, 용어가 맞는
    규칙(키에 든다)이 바뀌지 않았으면 그대로 쓴다."""
    usable = [candidate for candidate in (candidates if isinstance(candidates, list) else ())
              if isinstance(candidate, Mapping) and isinstance(candidate.get("reuse"), Mapping)
              and candidate["reuse"].get("planKey") == key and _usable_record(candidate["reuse"].get("replay"))]
    saved = [candidate for candidate in usable if candidate.get("confirmed") is True]
    current = [candidate for candidate in usable if (candidate["reuse"]["replay"].get("rules") or "") == rules]
    return (saved or current or [None])[0]


def _usable_record(record: Any) -> bool:
    if not isinstance(record, Mapping) or not isinstance(record.get("answer"), Mapping) or not isinstance(record["answer"].get("sql"), str):
        return False
    tables = record.get("tables")
    if not isinstance(tables, list) or not all(isinstance(table, str) for table in tables):
        return False
    return record.get("single") is True or bool(tables)


def reused_from(candidate: Mapping[str, Any]) -> Mapping[str, Any]:
    """계산 근거에 남길 이전 답: 실행 id, 질문한 시각, 사용자가 저장했는지(저장은 정확성 인증이 아니라 사용자의 표시다)."""
    return {"runId": str(candidate.get("runId") or ""), "askedAt": str(candidate.get("askedAt") or ""), "confirmed": candidate.get("confirmed") is True}
