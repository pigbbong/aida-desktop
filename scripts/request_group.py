"""한 메시지의 여러 질문 중 하나를 계산하는 요청의 묶음 정보(``requestGroup``, 2026-12-02).

메시지를 처음 읽은 sidecar 실행이 따로 계산할 질문이 둘 이상이라고 보면 계산하지 않고 질문 목록(``requestSplit``)을 돌려준다.
데스크톱은 질문마다 이 묶음 정보를 실어 분석을 따로 실행하고, sidecar는 그것을 결과의 ``planning.requestGroup``에 남긴다
(화면이 원래 메시지 아래 질문 순서대로 묶어 보인다). 계약 fixture: ``tests/fixtures/contracts/analysis-request-group.json``.

- ``id``: 묶음 id(데스크톱이 정한다). ``text``: 사용자가 쓴 원래 메시지. ``index``: 이 질문의 번호(0부터). ``total``: 계산하는 질문 수.
- ``dependsOn``: 이 질문이 결과를 필요로 하는 앞 질문 번호. 있으면 데스크톱이 그 질문들의 답을 이전 대화로 싣고, sidecar는 그것에 기대어 읽는다.
- ``skipped``: 상한을 넘어 계산하지 않은 질문 문장(묶음의 모든 질문에 같다).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from follow_up import MAX_QUESTIONS, MAX_TEXT

MAX_GROUP_ID = 64
MAX_GROUP_TEXT = 4_000


@dataclass(frozen=True)
class RequestGroup:
    """검증한 묶음 정보. ``record()``가 결과에 남길 형식이다."""

    id: str
    text: str
    index: int
    total: int
    depends_on: tuple[int, ...] = ()
    skipped: tuple[str, ...] = ()

    def record(self) -> dict[str, Any]:
        record: dict[str, Any] = {"id": self.id, "text": self.text, "index": self.index, "total": self.total, "dependsOn": list(self.depends_on)}
        if self.skipped:
            record["skipped"] = list(self.skipped)
        return record


def request_group_from_payload(value: Any) -> RequestGroup | None:
    """요청의 ``requestGroup``. 없으면 None, 형식이 틀리면 ValueError(데스크톱이 만든 값이므로 조용히 버리지 않는다)."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("requestGroup must be an object.")
    group_id, text, index, total = value.get("id"), value.get("text"), value.get("index"), value.get("total")
    if not isinstance(group_id, str) or not group_id.strip() or len(group_id) > MAX_GROUP_ID:
        raise ValueError("requestGroup.id must be a short non-empty string.")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_GROUP_TEXT:
        raise ValueError("requestGroup.text must contain 1 to 4,000 characters.")
    if not _count(total) or not 2 <= total <= MAX_QUESTIONS:
        raise ValueError(f"requestGroup.total must be between 2 and {MAX_QUESTIONS}.")
    if not _count(index) or not 0 <= index < total:
        raise ValueError("requestGroup.index must be a question of the group.")
    depends = value.get("dependsOn", [])
    if not isinstance(depends, list) or not all(_count(number) and 0 <= number < index for number in depends):
        raise ValueError("requestGroup.dependsOn must list earlier questions of the group.")
    skipped = value.get("skipped", [])
    if not isinstance(skipped, list) or not all(isinstance(item, str) and item.strip() and len(item) <= MAX_TEXT * 2 for item in skipped):
        raise ValueError("requestGroup.skipped must list question texts.")
    return RequestGroup(id=group_id, text=text.strip(), index=index, total=total, depends_on=tuple(sorted(set(depends))), skipped=tuple(skipped))


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
