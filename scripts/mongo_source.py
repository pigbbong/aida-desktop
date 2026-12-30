"""MongoDB 집계의 읽기 전용 실행(``pymongo``).

NoSQL 프로젝트의 데이터 경계다. 다른 데이터베이스 경로(``direct_database``)와 섞지 않고 따로 둔다. 연결은 ``mongo_connection``, 연결 확인과
컬렉션 발견은 ``mongo_discovery``, 오류 분류는 ``mongo_errors``, 결과를 표로 펴는 일은 ``mongo_values``에 있다.

지키는 것:
- 분석의 데이터 읽기는 ``aggregate``뿐이다. 집계 문법은 실행 직전에 ``mongo_guard``가 읽기 단계만인지 다시 검사한다.
- 모든 질의에 서버 시간 한도(``maxTimeMS``)를 건다. 결과 행은 호출한 쪽이 정한 수까지만 읽는다.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Mapping, Sequence

from analysis_models import AnalysisError, AnalysisTimeLimitError
from mongo_connection import MongoConfig, open_client
from mongo_errors import QUERY_TIMEOUT_SECONDS, classified_error, refused, stalled

# 상대 컬렉션이 이보다 작으면 인덱스가 없어도 ``$lookup``이 느리지 않아 그대로 실행한다(문서 수).
JOIN_SCAN_DOCUMENTS = 1_000
# 앞 문서가 이만큼까지면 ``$lookup``이 컬렉션을 통째로 묶는 것보다 가볍다(2만 건 안팎의 컬렉션에서 잰 값: 20건쯤에서 같아진다).
JOIN_FEW_DOCUMENTS = 20
# 조인 방법을 고르려고 인덱스·문서 수를 읽는 시간 한도(초, 한 번에).
JOIN_CHECK_SECONDS = 5.0


def aggregate(config: MongoConfig, password: str, collection: str, pipeline: Sequence[Mapping[str, Any]], limit: int,
              timeout: float = QUERY_TIMEOUT_SECONDS, collections: Sequence[str] = (), skip: int = 0) -> tuple[list[dict[str, Any]], bool]:
    """집계 하나를 실행하고 문서를 ``limit``개까지 읽는다. 더 있었으면 두 번째 값이 True다. ``skip``개는 서버가 건너뛴다(뒤 페이지).
    MongoDB에는 읽기 전용 세션이 없으므로 서버에 보내기 직전에 읽기 단계만 쓰는지 다시 검사한다(``mongo_guard``; 다른 컬렉션은
    ``collections``에 든 것만 읽는다). ``limit + 1``개를 넘겨 받지 않도록 집계 끝에 ``$limit``을 붙인다(서버가 그 뒤를 만들지 않는다)."""
    if isinstance(skip, bool) or not isinstance(skip, int) or skip < 0:
        raise AnalysisError("The number of documents to skip must be zero or more.")
    return _read(config, password, collection, pipeline, [{"$skip": skip}] if skip else [], limit, timeout, collections)


def _read(config: MongoConfig, password: str, collection: str, pipeline: Sequence[Mapping[str, Any]], tail: Sequence[Mapping[str, Any]],
          limit: int, timeout: float, collections: Sequence[str]) -> tuple[list[dict[str, Any]], bool]:
    """검사한 집계 뒤에 AIDA가 정한 꼬리 단계(``$skip``·``$count``, 그리고 ``$limit``)를 붙여 실행한다.
    단계 수 상한은 모델·카드가 쓴 집계에만 적용한다: 꼬리는 코드의 고정 단계라 상한에 닿은 집계의 뒤 페이지·행 수 세기도 실행된다.
    인덱스 없이 큰 컬렉션을 붙이는 조인은 결과가 같은 한 번 읽기로 바꿔 먼저 실행하고(``mongo_joins``), 서버가 그것을 받지 않으면
    남은 시간 안에서 쓴 그대로 실행한다. 조인 확인부터 되돌아간 실행까지 한도 하나(``timeout``)를 나눠 쓰고, 다 쓰면 서버에 더 묻지 않는다.
    시간 초과는 되풀이하지 않는다."""
    from mongo_guard import check_pipeline
    from mongo_joins import single_pass_joins

    check_pipeline(pipeline, {collection, *collections})
    sent = [*pipeline, *tail, {"$limit": limit + 1}]
    deadline = time.monotonic() + timeout

    def remaining() -> float:
        return deadline - time.monotonic()

    client = open_client(config, password)
    try:
        database = client[config.database]
        faster = single_pass_joins(collection, pipeline, _join_scans(database, remaining), _few_documents(database, remaining))
        if faster is not None:
            try:
                return _documents(database[collection], [*faster, *tail, {"$limit": limit + 1}], limit, remaining())
            except Exception as error:  # noqa: BLE001 - 바꾼 집계만의 거부(배열 키, 문서 크기 한도)면 쓴 그대로 실행한다
                if not refused(error):
                    raise
        return _documents(database[collection], sent, limit, remaining())
    except AnalysisError:
        raise
    except Exception as error:  # noqa: BLE001 - 드라이버 오류는 분류해 알린다
        raise (AnalysisTimeLimitError(timeout) if stalled(error, remaining()) else classified_error(error, sent, timeout)) from None
    finally:
        client.close()


def _documents(collection: Any, sent: Sequence[Mapping[str, Any]], limit: int, timeout: float) -> tuple[list[dict[str, Any]], bool]:
    """집계를 실행해 문서를 ``limit``개까지 읽는다. 더 있었으면 두 번째 값이 True다. 남은 시간이 없으면 보내지 않는다.
    ``timeout``은 첫 요청부터 마지막 묶음을 받을 때까지의 한도다: 서버 실행뿐 아니라 응답을 기다리는 시간과 뒤 묶음 요청도 나눠 쓴다."""
    import pymongo

    if timeout <= 0:
        raise TimeoutError
    documents = []
    with pymongo.timeout(timeout):
        cursor = collection.aggregate(sent, maxTimeMS=max(1, int(timeout * 1000)), allowDiskUse=True,
                                      comment="AIDA read-only analysis", batchSize=min(limit + 1, 1000))
        for document in cursor:
            documents.append(document)
            if len(documents) > limit:
                break
        cursor.close()
    return documents[:limit], len(documents) > limit


def _join_scans(database: Any, remaining: Callable[[], float]) -> Callable[[str, str], bool]:
    """``(컬렉션, 필드)``로 붙일 때 문서마다 상대 컬렉션을 훑어야 하는지 답하는 함수: 그 필드로 시작하는 인덱스가 없고 문서가 많을 때다.
    알 수 없으면(보기, 권한 없음) False라 쓴 그대로 실행한다. 컬렉션마다 한 번만 읽는다."""
    import pymongo

    known: dict[str, tuple[set[str], int] | None] = {}

    def scans(name: str, field: str) -> bool:
        if remaining() <= 0:
            return False
        if name not in known:
            try:
                with pymongo.timeout(min(JOIN_CHECK_SECONDS, remaining())):
                    # 일부 문서만 담은 인덱스는 조인이 쓸 수 없다.
                    leading = {str(next(iter(index["key"]))) for index in database[name].list_indexes() if not index.get("partialFilterExpression")}
                    known[name] = (leading, database[name].estimated_document_count()) if leading else None
            except Exception:  # noqa: BLE001 - 알 수 없으면 바꾸지 않는다
                known[name] = None
        found = known[name]
        return found is not None and field not in found[0] and found[1] > JOIN_SCAN_DOCUMENTS

    return scans


def _few_documents(database: Any, remaining: Callable[[], float]) -> Callable[[str, Sequence[Mapping[str, Any]]], bool]:
    """``(컬렉션, 앞 단계들)``을 지난 문서가 ``JOIN_FEW_DOCUMENTS``건 이하인지. 그보다 하나 더 읽으면 멈추고 문서는 가져오지 않는다.
    한도 안에 세지 못하면 많다고 본다(앞 단계 자체의 오류는 본 실행이 알린다)."""
    import pymongo

    def few(name: str, before: Sequence[Mapping[str, Any]]) -> bool:
        seconds = min(JOIN_CHECK_SECONDS, remaining())
        if seconds <= 0:
            return False
        try:
            with pymongo.timeout(seconds):
                found = list(database[name].aggregate([*before, {"$limit": JOIN_FEW_DOCUMENTS + 1}, {"$count": "n"}],
                                                      maxTimeMS=max(1, int(seconds * 1000)), allowDiskUse=True, comment="AIDA join check"))
        except Exception:  # noqa: BLE001
            return False
        return not found or found[0]["n"] <= JOIN_FEW_DOCUMENTS

    return few


def count(config: MongoConfig, password: str, collection: str, pipeline: Sequence[Mapping[str, Any]],
          timeout: float = QUERY_TIMEOUT_SECONDS, collections: Sequence[str] = ()) -> int:
    """결과 전체의 문서 수(셀 수 없으면 0)."""
    try:
        documents, _ = _read(config, password, collection, pipeline, [{"$count": "n"}], 1, timeout, collections)
    except AnalysisError:
        return 0
    value = documents[0].get("n") if documents else 0
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0
