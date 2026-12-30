"""MongoDB 연결 확인과 컬렉션 발견(데스크톱 명령 ``nosql-test``, ``nosql-discover``).

쓰는 명령은 ``ping``, ``buildInfo``, ``connectionStatus``, ``listCollections``, ``listIndexes``, ``count``(대략의 문서 수)와 표본을 읽는
``aggregate``(``$sample``)뿐이다. MongoDB에는 읽기 전용 세션이 없으므로 연결 확인이 계정의 쓰기 권한을 알려 주고, 화면은 읽기 전용 계정을 권한다.
표본의 값은 구조 계산에만 쓰고 돌려주지 않는다."""

from __future__ import annotations

import re
from typing import Any, Mapping

from analysis_models import AnalysisError
from mongo_connection import PROVIDER, MongoConfig, connection_from_payload, open_client
from mongo_errors import classified_error

# 지원하는 서버 버전의 하한: 시간대를 받는 날짜 자르기(``$dateTrunc``)가 5.0부터 있다.
MIN_SERVER_VERSION = (5, 0)
# 구조 표본을 읽는 시간 한도(컬렉션당, 초)와 표본 크기.
SAMPLE_TIMEOUT_SECONDS = 20.0
SAMPLE_SIZE = 1_000
# 한 번에 발견할 컬렉션 수의 상한(이름 목록)과, 구조를 읽을 컬렉션 수의 상한(요청 하나).
MAX_COLLECTIONS = 500
MAX_DESCRIBED_COLLECTIONS = 100
# 데이터를 바꾸는 권한(연결 확인이 계정에 있는지 본다).
_WRITE_ACTIONS = frozenset({
    "insert", "update", "remove", "createCollection", "dropCollection", "createIndex", "dropIndex", "dropDatabase",
    "renameCollectionSameDB", "convertToCapped", "collMod", "bypassDocumentValidation", "emptycapped", "compact",
})


def test_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """연결 확인(``nosql-test``): 서버에 닿고, 지원 버전인지, 계정이 데이터를 바꿀 수 있는지."""
    config, password = connection_from_payload(payload)
    client = open_client(config, password)
    try:
        database = client[config.database]
        _command(database, "ping")
        version = _server_version(database)
        names = _collection_names(database)
        return {"provider": PROVIDER, "serverVersion": version, "writeAccess": _write_access(client, config),
                "collectionCount": len(names)}
    finally:
        client.close()


def discover_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """컬렉션 발견(``nosql-discover``). ``collections``가 없으면 이름·종류·대략의 문서 수만(고르는 화면),
    있으면 그 컬렉션마다 문서 표본으로 필드 구조와 인덱스를 읽는다(추가할 때). 값은 돌려주지 않는다."""
    from mongo_structure import infer_structure

    config, password = connection_from_payload(payload)
    wanted = payload.get("collections")
    if wanted is not None:
        if not isinstance(wanted, list) or not all(isinstance(name, str) and name.strip() for name in wanted):
            raise AnalysisError("collections must be a list of collection names.")
        if len(wanted) > MAX_DESCRIBED_COLLECTIONS:
            raise AnalysisError(f"Add at most {MAX_DESCRIBED_COLLECTIONS} collections at a time.")
    client = open_client(config, password)
    try:
        database = client[config.database]
        _server_version(database)
        listed = _collections(database)
        if wanted is None:
            return {"provider": PROVIDER, "database": config.database,
                    "collections": [{"name": name, "kind": kind, "documentEstimate": _estimate(database, name, kind)}
                                    for name, kind in listed]}
        kinds = dict(listed)
        described = []
        for name in dict.fromkeys(item.strip() for item in wanted):
            if name not in kinds:
                raise AnalysisError(f"The collection '{name[:120]}' is not in the database {config.database}.")
            documents = _sample(database, name)
            structure = infer_structure(documents)
            described.append({
                "name": name, "kind": kinds[name], "documentEstimate": _estimate(database, name, kinds[name]),
                "fields": [{"name": field.path, "dataType": field.data_type} for field in structure.fields],
                "documentStructure": structure.payload(),
                "indexes": _indexes(database, name, kinds[name]),
            })
        return {"provider": PROVIDER, "database": config.database, "collections": described}
    finally:
        client.close()


def _command(database: Any, name: str, **arguments: Any) -> Any:
    try:
        return database.command(name, **arguments)
    except Exception as error:  # noqa: BLE001
        raise classified_error(error) from None


def _server_version(database: Any) -> str:
    info = _command(database, "buildInfo")
    version = str(info.get("version") or "")
    numbers = tuple(int(part) for part in re.findall(r"\d+", version)[:2])
    if len(numbers) == 2 and numbers < MIN_SERVER_VERSION:
        raise AnalysisError(f"MongoDB {version} is older than {MIN_SERVER_VERSION[0]}.{MIN_SERVER_VERSION[1]}, the oldest version AIDA supports.")
    return version


def _collections(database: Any) -> list[tuple[str, str]]:
    """``(이름, 종류)``: COLLECTION, VIEW, TIMESERIES. 시스템 컬렉션은 뺀다. 이름순."""
    try:
        listed = list(database.list_collections(authorizedCollections=True, nameOnly=False))
    except Exception as error:  # noqa: BLE001
        raise classified_error(error) from None
    kinds = {"collection": "COLLECTION", "view": "VIEW", "timeseries": "TIMESERIES"}
    found = sorted((str(item.get("name")), kinds.get(str(item.get("type") or "collection"), "COLLECTION")) for item in listed
                   if isinstance(item.get("name"), str) and not str(item["name"]).startswith("system."))
    if len(found) > MAX_COLLECTIONS:
        raise AnalysisError(f"The database has more than {MAX_COLLECTIONS} collections; AIDA lists up to {MAX_COLLECTIONS}.")
    return found


def _collection_names(database: Any) -> list[str]:
    return [name for name, _ in _collections(database)]


def _estimate(database: Any, name: str, kind: str) -> int | None:
    """대략의 문서 수(컬렉션 메타데이터, 문서를 세지 않는다). 보기(view)는 알 수 없어 None."""
    if kind == "VIEW":
        return None
    try:
        return int(database[name].estimated_document_count(maxTimeMS=5000))
    except Exception:  # noqa: BLE001 - 수는 참고용이다
        return None


def _sample(database: Any, name: str) -> list[Mapping[str, Any]]:
    """구조를 읽을 문서 표본(``$sample``). 값은 구조 계산에만 쓰고 저장하거나 모델에 보내지 않는다."""
    try:
        cursor = database[name].aggregate([{"$sample": {"size": SAMPLE_SIZE}}], maxTimeMS=int(SAMPLE_TIMEOUT_SECONDS * 1000),
                                          allowDiskUse=True, comment="AIDA structure sample")
        return list(cursor)
    except Exception as error:  # noqa: BLE001
        raise classified_error(error) from None


def _indexes(database: Any, name: str, kind: str) -> list[list[str]]:
    """인덱스마다 키 경로 목록(``_id`` 하나짜리는 뺀다). 모델이 거르는 필드를 고를 때 참고한다."""
    if kind == "VIEW":
        return []
    try:
        found = []
        for index in database[name].list_indexes():
            keys = [str(key) for key in dict(index.get("key") or {})]
            if keys and keys != ["_id"]:
                found.append(keys[:8])
        return found[:20]
    except Exception:  # noqa: BLE001 - 인덱스는 참고용이다
        return []


def _write_access(client: Any, config: MongoConfig) -> bool:
    """계정이 이 데이터베이스(또는 모든 데이터베이스)의 데이터를 바꿀 수 있는지. 알 수 없으면 True로 본다(경고 쪽으로)."""
    try:
        status = client[config.auth_source or config.database].command("connectionStatus", showPrivileges=True)
    except Exception:  # noqa: BLE001
        return True
    info = status.get("authInfo") or {}
    if not info.get("authenticatedUsers"):
        # 인증 없이 연결한 서버(접근 제어 없음)는 누구나 쓸 수 있다.
        return True
    for privilege in info.get("authenticatedUserPrivileges") or []:
        resource = privilege.get("resource") or {}
        actions = set(privilege.get("actions") or [])
        covers = bool(resource.get("anyResource")) or resource.get("db") in ("", config.database)
        # 시스템 컬렉션(system.*)에만 걸린 권한은 사용자 데이터를 바꾸지 못한다.
        user_data = not str(resource.get("collection") or "").startswith("system.")
        if covers and user_data and actions & _WRITE_ACTIONS:
            return True
    return False
