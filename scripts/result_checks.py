"""결과 검사의 지적 항목과 결과 상태.

지적 하나는 ``{"code", "finding", ...화면용 값}``이다. ``finding``은 모델에게 보내는 문장(영어)이고, 나머지는
화면과 답 문장이 쓰는 값이다. 지적은 둘로 나뉜다:
- 다시 쓰기(``REWRITE_CODES``): 질의의 실수. 자동 수정이 남았으면 모델이 고치고, 고치지 못하면 "수정 실패".
- 경고: 맥락에 따라 맞을 수 있는 신호. 질의를 다시 쓰지 않고 결과와 함께 알린다.
  그중 데이터에서 확인한 근거가 있는 것(``ask``: 조건 값이 데이터에 없음, 조건에 맞는 행이 없음, 반복 키 join 위의 건수)은
  자동 수정이 남았으면 모델에게 한 번 알린다. 실수인지는 모델이 판단한다: 고치거나, 맞으면 같은 질의를 돌려준다(경고는 그대로 남는다).
결과 상태: NOT_NEEDED(다시 쓰기 지적 없음), CORRECTED(다시 쓴 결과가 검사를 통과), KEPT(모델이 유지해도 되는
지적만 있었고 같은 질의를 돌려줌), CORRECTION_FAILED(다시 쓰기 지적이 남음: 정상 답으로 보이지 않는다).
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from analysis_models import AnalysisError, AnalysisResult
from sql_guard import self_divisions

# 다시 쓰기 지적. 그 밖의 코드는 경고다.
REWRITE_CODES = frozenset({
    "UNUSED_METRIC", "UNUSED_CONDITION", "SELF_DIVISION", "RATE_RANGE", "VALUE_ROWS", "ROW_LIMIT", "REPEATED_KEY_SUM", "PERIOD_COLUMN",
    # MongoDB: ``$unwind`` 뒤에 문서 단위 값을 합하거나 평균했다(mongo_result_checks).
    "UNWOUND_SUM",
})
# 그중 같은 값을 여러 번 더한 것이 데이터로 확인된 합계·평균. 고쳐지지 않으면 숫자를 보이지 않는다(query_planner._withhold_repeated).
# 되풀이되는지 확인하지 못했으면 이 코드가 아니라 경고 REPEATS_UNCHECKED다.
REPEATED_TOTALS = frozenset({"REPEATED_KEY_SUM", "UNWOUND_SUM"})
# 답 문장 뒤에 알리는 경고(answer_text.result_warning_parts). 나머지 경고는 내부 기록에만 남는다.
SHOWN_WARNING_CODES = frozenset({"NO_ROWS", "ZERO_VALUE", "EMPTY_VALUE", "RATE_SAME", "GROWING_FUNNEL", "VALUE_NOT_FOUND", "UNUSED_METRIC",
                                 "PERIOD_COVERAGE", "CONDITION_UNMATCHED", "REPEATED_COUNT", "REPEATS_UNCHECKED"})
# 그중 무엇을 세었는지 알리기만 하는 것: 모델이 맞다고 답했으면 문제가 남은 답이 아니다(다시 쓰기와 예시에 쓸 수 있다).
INFORMATIVE_CODES = frozenset({"REPEATED_COUNT"})
NOT_NEEDED, CORRECTED, KEPT, CORRECTION_FAILED = "NOT_NEEDED", "CORRECTED", "KEPT", "CORRECTION_FAILED"
# 모든 그룹에서 같은 rate는 그룹이 이 수 이상일 때 검사한다(같은 그룹 둘은 흔하다).
MIN_ROWS_FOR_CONSTANT_RATE = 3
# 결과 하나에 대한 데이터 읽기 검사를 한 번에 최대 이만큼 돌린다.
MAX_PARALLEL_CHECKS = 4
# 결과가 비었을 때 조건마다 맞는 행이 있는지 보는 조건 수(CONDITION_UNMATCHED). 조건마다 읽기 전용 질의 하나.
MAX_CHECKED_CONDITIONS = 5
# 합계·건수의 되풀이를 확인하는 질의 수(sql_planning._repeated_totals). 집계마다 하나이고, 넘친 것은 확인하지 못한 것으로 알린다.
MAX_REPEAT_PROBES = 5
# 화면과 답에 보이는 조건 글자 수.
MAX_CONDITION_CHARACTERS = 120


def mentioned_names(text: str, names: Mapping[str, Sequence[str]]) -> dict[str, set[str]]:
    """질문이 부르는 정의 이름: 이름(별칭 포함)마다 질문 안의 일치 구간을 찾고, 구간이 겹치면 더 긴 이름만 남긴다
    ("취소 주문 수" 안의 "주문 수"는 따로 부른 것이 아니다). 다른 구간에서 따로 부른 이름은 모두 남는다.
    ``names``는 정의 키 -> 이름들. 돌려주는 것은 남은 구간의 단어 -> 그 단어를 이름으로 가진 정의 키들(둘 이상이면 모호하다)."""
    lowered = text.lower()
    owners: dict[str, set[str]] = {}
    for key, words in names.items():
        for word in words:
            if word and word.strip():
                owners.setdefault(word.strip().lower(), set()).add(key)
    spans = []
    for word in owners:
        start = lowered.find(word)
        while start >= 0:
            spans.append((start, start + len(word), word))
            start = lowered.find(word, start + 1)
    taken: list[tuple[int, int]] = []
    found: dict[str, set[str]] = {}
    for start, end, word in sorted(spans, key=lambda span: (span[0] - span[1], span[0])):
        if any(start < other_end and other_start < end for other_start, other_end in taken):
            continue
        taken.append((start, end))
        found[word] = owners[word]
    return found


def item(code: str, finding: str, **values: Any) -> dict[str, Any]:
    """지적 하나. 값이 None인 화면용 값은 넣지 않는다."""
    return {"code": code, "finding": finding, **{key: value for key, value in values.items() if value is not None}}


def repeated_by(entry: Mapping[str, Any]) -> str:
    """같은 값을 되풀이하게 한 것: 펼친 배열, 또는 이은 표와 그 키(키 없이 이었으면 표만)."""
    return str(entry.get("array") or ".".join(str(entry[key]) for key in ("table", "column") if entry.get(key)))


# 되풀이된 합계의 지적 끝에 붙여 모델에게 보내는 말: 요청이 그렇게 세라고 했으면 그 말을 대야 숫자를 보인다.
REPEAT_QUOTE_REQUEST = (' If the request itself asks for the value once per such copy (the price of every item sold), return the same query with "repeatQuote": '
                        "the words of the request that say so, copied exactly. Without them AIDA shows no number for a total that still repeats.")


def withheld_reason(entry: Mapping[str, Any], request_text: str) -> str:
    """``REPEATED_TOTALS``의 지적 때문에 숫자를 보이지 않는 이유, 요청 언어로."""
    where = repeated_by(entry)
    if any("가" <= char <= "힣" for char in request_text):
        return (f"같은 값이 {where}마다 되풀이되어 합계나 평균이 실제와 달라지는 계산이라 숫자를 보이지 않았습니다. "
                "무엇을 한 건으로 셀지(원래 기록마다 한 번, 또는 이어진 항목마다 한 번) 함께 말해 주시면 다시 계산합니다.")
    return (f"The calculation repeats the same value for each {where}, so the total or average would be wrong and no number is shown. "
            "Say what counts as one record (once per original record, or once per linked item) to calculate it again.")


def split(items: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(다시 쓰기, 경고). 초안 지표를 쓰지 않은 것(UNUSED_METRIC, status DRAFT)과 다시 쓸 수 없다고 표시한 지적(``warnOnly``)은 경고다."""
    rewrites: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for entry in items:
        rewrite = (entry["code"] in REWRITE_CODES and not (entry["code"] == "UNUSED_METRIC" and entry.get("status") != "CONFIRMED")
                   and not entry.get("warnOnly"))
        (rewrites if rewrite else warnings).append(dict(entry))
    return rewrites, warnings


def shown(entry: Mapping[str, Any]) -> dict[str, Any]:
    """화면과 저장 결과에 남기는 형태: 모델용 문장과 내부 표시를 뺀다."""
    return {key: value for key, value in entry.items() if key not in {"finding", "keepable", "warnOnly", "ask"}}


def basis_changes(first: Mapping[str, Any], final: Mapping[str, Any]) -> dict[str, Any]:
    """첫 질의와 보여 주는 질의의 계산 기준(테이블, 적용 기간, 비교 조건) 중 달라진 것만 ``{key: {before, after}}``."""
    return {key: {"before": first.get(key) or [], "after": final.get(key) or []}
            for key in ("tables", "periods", "filters") if (first.get(key) or []) != (final.get(key) or [])}


def self_division_items(statement: str, engine: str) -> list[dict[str, Any]]:
    """상수 배율을 빼면 자기 자신으로 나눈 비율(sql_guard.self_divisions). 상수 결과만으로 잘못이 증명되지는 않으므로
    조건을 만들라고 하지 않고, 의도한 비율인지 확인하게 한다."""
    try:
        divided = self_divisions(statement, engine)
    except AnalysisError:
        return []
    return [item("SELF_DIVISION", f"The query divides {expression[:160]} by itself (apart from any constant factor), so that ratio is the same "
                                  "constant in every row where it is not NULL: check whether this is the intended ratio or the numerator lost its own condition.")
            for expression in divided]


def growing_funnel_items(result: AnalysisResult, value: Any) -> list[dict[str, Any]]:
    """단계마다 개수가 늘어나는 funnel(shipped > ordered). 단계들이 서로 다른 것을 셀 수 있다(주문 뒤의 소포)."""
    if not isinstance(value, str) or value not in result.columns:
        return []
    label = next((column for column in result.columns if column != value), None)
    rows = [row for row in result.rows if isinstance(row.get(value), (int, float)) and not isinstance(row.get(value), bool)]
    for before, after in zip(rows, rows[1:]):
        if after[value] > before[value]:
            name = (lambda row: f"'{row.get(label)}'" if label else "the next stage")
            return [item("GROWING_FUNNEL", f"The funnel grows from {name(before)} ({before[value]:g}) to {name(after)} ({after[value]:g}).",
                         column=value, before=before.get(label) if label else None, after=after.get(label) if label else None)]
    return []


def declaration_items(declared: Mapping[str, Any], parameters: Mapping[str, Any], result: AnalysisResult, row_limit: int) -> list[dict[str, Any]]:
    """결과가 질의 자신이 선언한 계산과 형태에 어긋나는 것. 컬럼 이름은 읽지 않는다: rate는 질의가
    rate라고 말하기 때문에 rate다."""
    found: list[dict[str, Any]] = []
    value_column = parameters.get("valueColumn")
    rows = list(result.rows)
    count = result.row_count or len(rows)
    if parameters.get("shape") == "value" and count > 1:
        found.append(item(
            "VALUE_ROWS", f"The shape is value (one row) but the result has {count} rows: the query groups or joins more than the answer "
                          f"needs. If several rows are right, give the shape that fits.", rows=count))
    records = declared.get("rowsAre") == "records"
    if not records and count >= row_limit:
        entry = item(
            "ROW_LIMIT", f"The result reaches AIDA's limit of {row_limit} rows although its rows are groups: aggregate to the "
                         f"level the question asks for. If the user asks for the individual records, say rowsAre records; if these groups are what "
                         f"the question asks for, return the query unchanged.", rows=count)
        entry["keepable"] = True
        found.append(entry)
    if declared.get("measureKind") == "rate" and isinstance(value_column, str) and value_column in result.columns:
        values = [row.get(value_column) for row in rows if isinstance(row.get(value_column), (int, float)) and not isinstance(row.get(value_column), bool)]
        high = {"fraction": 1, "percent": 100}.get(str(declared.get("rateScale")))
        outside = [value for value in values if high is not None and (value < 0 or value > high)]
        if outside:
            found.append(item(
                "RATE_RANGE", f"'{value_column}' is a rate stated as a {declared.get('rateScale')} but holds {outside[0]:g}, outside 0 to {high}: "
                              f"check its numerator and denominator (or the scale).", column=value_column, value=outside[0]))
        if len(values) >= MIN_ROWS_FOR_CONSTANT_RATE and len(values) == len(rows) and len(set(values)) == 1:
            found.append(item(
                "RATE_SAME", f"The rate '{value_column}' is {values[0]:g} in every one of its {len(values)} groups.",
                column=value_column, value=values[0], rows=len(values)))
    return found


def value_items(result: AnalysisResult, value_column: Any, query: str) -> list[dict[str, Any]]:
    """행이 없거나 답의 값이 0·빈 값이거나 컬럼이 통째로 빈 결과. ``query``는 질의를 부르는 이름(query, pipeline)이다.
    0이나 빈 답만으로 원인(요약 테이블 지연 등)을 추정하지 않는다."""
    if not result.rows:
        return [item("NO_ROWS", f"The {query} returned no rows.")]
    found: list[dict[str, Any]] = []
    only = result.rows[0].get(value_column) if len(result.rows) == 1 else None
    if value_column in result.columns and isinstance(only, (int, float)) and not isinstance(only, bool) and only == 0:
        found.append(item("ZERO_VALUE", f"Result column '{value_column}', the answer's value, is 0.", column=value_column))
    for column in result.columns:
        if all(row.get(column) is None for row in result.rows):
            code = "EMPTY_VALUE" if column == value_column else "EMPTY_COLUMN"
            found.append(item(code, f"Result column '{column}' is empty in every row.", column=column))
    return found
