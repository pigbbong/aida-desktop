"""대시보드 새로 고침(``dashboard-refresh``, 2026-12-18): 카드 여러 장의 저장된 계획을 한 프로세스에서 차례로 다시 실행한다.

카드마다 계산은 결과 페이지(``analysis-page``)와 같은 경로(``run_analysis_page_payload``)이고 모델을 부르지 않는다.
예전에는 카드마다 sidecar를 새로 띄웠다. 원본 DB가 꺼져 있으면 카드마다 시작 시간과 연결 시간 한도(10초)를 다시 기다려,
카드 4장에 45초가 걸리고 모두 같은 이유로 실패했다. 여기서는 다음과 같이 한다.

- 프로세스를 한 번만 띄운다.
- 한 카드가 원본 DB에 연결하지 못하면(``SourceConnectionError``), 같은 연결을 쓰는 남은 카드는 실행하지 않고 같은 이유로 끝낸다.
- 카드 결과는 끝나는 대로 한 줄(JSON)씩 내보낸다. desktop이 전체 시간 한도로 프로세스를 끝내도 이미 끝난 카드의 결과는 남는다.

입력: ``{"cards": [{"id": 카드 id, "request": analysis-page 요청}], "unreachable": [{"sources": [...]}]?}``.
``unreachable``(선택)은 같은 새로 고침의 앞 프로세스에서 연결하지 못한 카드의 소스들이다. desktop이 카드 하나의 시간 한도로
프로세스를 멈추고 남은 카드를 새 프로세스로 넘길 때 함께 보낸다(비밀번호는 지운 채). 이 연결을 쓰는 카드는 다시 연결하지 않는다.
출력 줄: ``{"id", "page": analysis-page 응답}`` 또는 ``{"id", "error": {"code": "CONNECTION_FAILED" | "FAILED"}}``,
마지막 줄은 ``{"done": true}``. 오류 문장은 내보내지 않는다(드라이버 메시지에 연결 정보가 있을 수 있고, 화면은 분류만 쓴다).
"""

from __future__ import annotations

import json
from typing import Any, Callable, Mapping

from analysis_models import AnalysisError, SourceConnectionError

# 한 번에 다시 만드는 카드 수의 상한(desktop의 대시보드 카드 상한과 같다).
MAX_REFRESH_CARDS = 24


def connection_key(request: Mapping[str, Any]) -> str | None:
    """카드가 쓰는 원격 연결들의 식별(같으면 같은 DB들). 파일처럼 연결이 없는 소스뿐이면 None.

    ODBC는 DSN 이름, 직접 연결은 비밀번호를 뺀 접속 정보(제공자·호스트·포트·DB·계정)로 가른다. 소스는 테이블 하나씩이므로
    같은 DB의 테이블 여러 개를 쓰는 카드도 연결은 하나다: 테이블 수와 상관없이 서로 다른 연결의 집합으로 비교한다."""
    keys: set[str] = set()
    for source in request.get("sources") or ():
        execution = source.get("execution") if isinstance(source, Mapping) else None
        if not isinstance(execution, Mapping):
            continue
        kind = str(execution.get("kind") or "").upper()
        if kind == "ODBC":
            keys.add(json.dumps(["ODBC", execution.get("dsn")], sort_keys=True, ensure_ascii=False))
        elif kind == "DIRECT_DATABASE":
            keys.add(json.dumps(["DIRECT", execution.get("provider"), execution.get("connection")], sort_keys=True, ensure_ascii=False))
        elif kind == "DOCUMENT_DATABASE":
            keys.add(json.dumps(["DOCUMENT", execution.get("provider"), execution.get("connection")], sort_keys=True, ensure_ascii=False))
    if not keys:
        return None
    return json.dumps(sorted(keys), ensure_ascii=False)


def refresh_cards(
    payload: Mapping[str, Any],
    run_page: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    write: Callable[[Mapping[str, Any]], None],
) -> None:
    """카드를 순서대로 다시 계산하고 카드마다 한 줄을 쓴 뒤 ``{"done": true}``를 쓴다. 요청 모양이 틀리면 AnalysisError."""
    if not isinstance(payload, Mapping):
        raise AnalysisError("Dashboard refresh request must be an object.")
    cards = payload.get("cards")
    if not isinstance(cards, list) or not cards:
        raise AnalysisError("Dashboard refresh request needs at least one card.")
    if len(cards) > MAX_REFRESH_CARDS:
        raise AnalysisError(f"Dashboard refresh accepts at most {MAX_REFRESH_CARDS} cards.")
    checked: list[tuple[str, Mapping[str, Any]]] = []
    for card in cards:
        if not isinstance(card, Mapping) or not isinstance(card.get("id"), str) or not isinstance(card.get("request"), Mapping):
            raise AnalysisError("Each dashboard refresh card needs an id and a request.")
        checked.append((card["id"], card["request"]))
    known = payload.get("unreachable", [])
    if not isinstance(known, list) or not all(isinstance(entry, Mapping) for entry in known):
        raise AnalysisError("Dashboard refresh unreachable connections must be a list of objects.")
    # 앞 프로세스가 이미 연결하지 못한 연결(새로 고침 한 번 동안 유지).
    unreachable: set[str] = {key for key in (connection_key(entry) for entry in known) if key is not None}
    for card_id, request in checked:
        key = connection_key(request)
        if key is not None and key in unreachable:
            write({"id": card_id, "error": {"code": "CONNECTION_FAILED"}})
            continue
        try:
            write({"id": card_id, "page": run_page(request)})
        except SourceConnectionError:
            if key is not None:
                unreachable.add(key)
            write({"id": card_id, "error": {"code": "CONNECTION_FAILED"}})
        except Exception:  # noqa: BLE001 - 카드 하나의 어떤 실패도 그 카드에만 남긴다(원문은 내보내지 않는다).
            # 카드마다 프로세스를 따로 띄우던 때처럼, 한 카드의 예상 밖 예외(driver·엔진 오류 등)가 다음 카드를 멈추지 않게 한다.
            write({"id": card_id, "error": {"code": "FAILED"}})
    write({"done": True})
