"""질의마다 요금이 붙는 데이터 소스의 실행 전 비용 추정(제공자마다 자기 방식).

카드 편집기는 클라우드 테이블을 고칠 때마다 계산하지 않고 "카드로 넣기" 때 한 번 계산한다. 넣기 전에는 여기서 그 계산의
예상 비용만 본다. 추정은 실행하지 않고 요금도 없다(BigQuery dry run). 추정기가 없는 엔진(파일·일반 데이터베이스)은
질의마다 요금이 붙지 않으므로 None이다.

추정 결과는 종류(``kind``)와 그 종류의 양(``amount``), 연결에 걸린 상한(``limit``, 없으면 None)이다. 다른 클라우드는
자기 종류를 더한다(예: 시간으로 청구하는 warehouse는 예상 실행 시간). 화면은 종류마다 단위를 붙여 보인다.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Callable, Mapping, Sequence, TypedDict

from analysis_models import AnalysisError, AnalysisSource

# 추정 한 번(질의 여러 개 합)의 시간 한도(초). dry run은 보통 1초 안에 끝난다.
ESTIMATE_TIMEOUT_SECONDS = 20


class CostKind(str, Enum):
    BYTES_READ = "BYTES_READ"  # 읽을 데이터 양(바이트). 읽은 양으로 청구하는 BigQuery on-demand


class CostEstimate(TypedDict):
    kind: str
    amount: int
    limit: int | None
    exceedsLimit: bool


def billed_per_query(engine: str | None) -> bool:
    """이 엔진의 질의마다 요금이 붙는지(실행 전 비용 추정기가 있는 엔진)."""
    return engine in _ESTIMATORS


def estimate(engine: str | None, sources: Mapping[str, AnalysisSource], statements: Sequence[str]) -> CostEstimate | None:
    """``statements``를 실행하면 드는 비용의 합. 질의마다 요금이 붙지 않는 엔진이면 None.
    ``exceedsLimit``은 어느 한 질의라도 연결의 상한을 넘어 실행이 거절될지다(상한은 질의마다 걸린다)."""
    estimator = _ESTIMATORS.get(engine or "")
    if estimator is None or not statements:
        return None
    from sql_guard import check_read_only
    from sql_runner import table_names

    names = table_names(sources).values()
    for statement in statements:
        check_read_only(statement, str(engine), names)
    return estimator(sources, statements)


def _bigquery_bytes(sources: Mapping[str, AnalysisSource], statements: Sequence[str]) -> CostEstimate:
    from bigquery_source import BigQueryQueryError
    from direct_database import open_direct_database, validate_direct_database_config

    first = next(iter(sources.values()))
    config = validate_direct_database_config(first.dialect, first.database_config)
    if first.database_password is None:
        raise AnalysisError("The direct database connection is no longer available.")
    connection = open_direct_database(config, first.database_password)
    connection.timeout = ESTIMATE_TIMEOUT_SECONDS
    try:
        counts = [connection.cursor().estimate(statement) for statement in statements]
    except BigQueryQueryError as error:
        # BigQuery가 질의를 거절했다(문법, 없는 컬럼 등): 그 설명의 첫 줄만 알린다(자격 증명 없음, 실행 경로와 같은 출처).
        raise AnalysisError(f"BigQuery could not check this query: {str(error).splitlines()[0] if str(error) else 'invalid query'}") from error
    finally:
        connection.close()
    limit = int(config.max_bytes_billed)
    return {"kind": CostKind.BYTES_READ.value, "amount": sum(counts), "limit": limit, "exceedsLimit": max(counts) > limit}


_ESTIMATORS: dict[str, Callable[[Mapping[str, AnalysisSource], Sequence[str]], CostEstimate]] = {
    "bigquery": _bigquery_bytes,
}

