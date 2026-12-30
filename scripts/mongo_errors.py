"""MongoDB 드라이버 오류의 분류: 연결 문제, 시간 초과, 서버가 거부한 집계.

오류는 연결 세부·비밀 없이 분류한 문장으로 바꾼다. 거부한 집계는 모델이 고칠 수 있게 허용한 진단만 남긴다."""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from analysis_models import AnalysisError, AnalysisTimeLimitError, SourceConnectionError

# 모델이 쓴 집계 하나의 서버 시간 한도(초). 다른 데이터베이스의 질의 한도(sql_runner.MODEL_SQL_TIMEOUT_SECONDS)와 같다.
QUERY_TIMEOUT_SECONDS = 60.0
# 다른 모양으로 다시 실행해도 같거나 다시 실행하면 안 되는 오류: 권한·인증, 시간 한도, 서버나 관리자가 실행을 끊은 것.
_NOT_REFUSALS = frozenset({13, 18, 50, 91, 262, 8000, 11600, 11601, 11602})


def refused(error: Exception) -> bool:
    """서버가 집계의 모양이나 값 때문에 거부했는지(그러면 쓴 그대로는 실행될 수 있다)."""
    from pymongo import errors

    return isinstance(error, errors.OperationFailure) and not isinstance(error, errors.ExecutionTimeout) and error.code not in _NOT_REFUSALS


def stalled(error: Exception, left: float) -> bool:
    """한도를 다 써서 보내지 않았거나(``mongo_source._documents``), 연결된 서버의 응답을 기다리다 한도를 다 썼는지. 드라이버는 이것을 끊긴 연결로 알리지만 사용자에게는 시간 초과다.
    서버를 찾지 못한 것은 연결 오류로 둔다. 소켓 시계가 조금 일찍 끝날 수 있어 0.1초를 봐준다."""
    from pymongo import errors

    return isinstance(error, TimeoutError) or (isinstance(error, errors.NetworkTimeout) and left <= 0.1)


def classified_error(error: Exception, sent: Sequence[Mapping[str, Any]] | None = None, timeout: float = QUERY_TIMEOUT_SECONDS) -> AnalysisError:
    """드라이버 오류를 분류한 AnalysisError로. 서버에 닿지 못했거나 인증이 실패한 것은 연결 오류다.
    서버가 집계를 거부한 것은 모델이 고칠 수 있게 ``OperationFailure: ...``로 알리되, 서버 문장을 옮기지 않고 허용한 진단만 남긴다
    (``_diagnosis``): 서버 문장은 변환에 실패한 원본 값이나 연결 정보를 담을 수 있고, 이 문장은 모델의 수정 요청과 수정 기록에 들어간다.
    ``sent``는 서버에 보낸 집계다: 진단에 옮기는 연산자·단계 이름은 그 안에 있는 것만이다(``$``로 시작하는 저장 값이 섞이지 않게)."""
    try:
        from pymongo import errors
    except ImportError:  # pragma: no cover
        return AnalysisError("MongoDB could not run the request.")
    if isinstance(error, errors.ServerSelectionTimeoutError) or isinstance(error, errors.AutoReconnect):
        return SourceConnectionError("AIDA could not reach the MongoDB server. Check the host and port, that the server is running, "
                                     "and that a VPN or firewall is not blocking it.")
    if isinstance(error, errors.ConfigurationError):
        return SourceConnectionError("The MongoDB address could not be resolved. Check the SRV address (cluster host name).")
    if isinstance(error, errors.OperationFailure):
        code = getattr(error, "code", None)
        if code in (18, 8000):
            return SourceConnectionError("MongoDB rejected the user name or password.")
        if code == 13 or "not authorized" in str(error).lower():
            return SourceConnectionError("The MongoDB account is not allowed to read this database.")
        if code in (50, 262) or isinstance(error, errors.ExecutionTimeout):
            return AnalysisTimeLimitError(timeout)
        details = getattr(error, "details", None) or {}
        return AnalysisError(f"OperationFailure: {_diagnosis(code, details.get('codeName'), str(details.get('errmsg') or error), sent)}")
    if isinstance(error, errors.PyMongoError):
        return AnalysisError(f"{type(error).__name__}: MongoDB could not run the aggregation.")
    return AnalysisError("MongoDB could not run the request.")


# 서버 문장에서 옮겨도 되는 낱말: 보낸 집계에 있는 연산자·단계 이름($로 시작하는 영문자)과 BSON 타입 이름. 필드 경로(``$items.price``)는
# 점에서 끊겨 앞부분만 남고, 따옴표 안의 값·숫자·그 밖의 낱말은 옮기지 않는다.
_OPERATOR = re.compile(r"(?<![\w$])\$[A-Za-z]{2,40}\b")
_BSON_TYPES = ("double", "string", "object", "array", "binData", "objectId", "bool", "date", "null", "regex", "int", "timestamp",
               "long", "decimal", "missing")
_TYPE_WORD = re.compile(r"\b(" + "|".join(_BSON_TYPES) + r")\b")


def _diagnosis(code: Any, code_name: Any, message: str, sent: Sequence[Mapping[str, Any]] | None = None) -> str:
    """서버가 거부한 집계의 진단: 오류 코드와 이름, 문장이 가리킨 연산자·단계(보낸 집계에 있는 것만)와 타입 이름. 서버 문장 자체는 옮기지 않는다."""
    parts = ["the server refused the aggregation"]
    if isinstance(code, int) and not isinstance(code, bool):
        name = code_name if isinstance(code_name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,60}", code_name) else None
        parts.append(f"code {code}" + (f" {name}" if name else ""))
    written = set(_OPERATOR.findall(json.dumps(list(sent or []), default=str)))
    operators = [operator for operator in dict.fromkeys(_OPERATOR.findall(message)) if operator in written][:6]
    if operators:
        parts.append("at " + ", ".join(operators))
    # 따옴표 안(값)을 지운 뒤에 타입 이름을 찾는다: 값 "date"가 타입 이름으로 읽히지 않게.
    unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", " ", message)
    types = list(dict.fromkeys(_TYPE_WORD.findall(unquoted)))[:4]
    if types:
        parts.append("types " + ", ".join(types))
    return "; ".join(parts) + "."
