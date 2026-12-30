"""결정적 분석 경계가 공유하는 자원·payload 한도."""

MAX_RESULT_ROWS = 500
DEFAULT_RESULT_ROWS = 100
# 모델이 쓴 질의 결과 중 답과 차트를 만드는 행 수(표는 여전히 DEFAULT_RESULT_ROWS 단위 페이지로
# 보여 주고 그 페이지만 저장한다). 이를 넘으면 답에 앞 행만 썼다고 밝힌다.
MAX_ANSWER_ROWS = 50_000
MAX_SEARCH_TERM_LENGTH = 256
# 요청 하나가 담을 수 있는 소스 수: 연결된 데이터베이스는 테이블 하나가 소스 하나이고, 회사 데이터베이스는 수백 개다
# (2026-11-10의 107개 테이블 점검은 이전 한도 64에서 모든 질문이 실패했다). planner는 큰 카탈로그에서
# 먼저 테이블을 고르므로(query_planner.SINGLE_CALL_MAX_CHARACTERS) 이것은 요청 크기만 제한한다.
MAX_REQUEST_SOURCES = 500
# sidecar를 떠나는 결과의 텍스트 셀 하나의 글자 수(저장, 표시, 차트, 답: sidecar_protocol과
# 답 문장). 많은 행을 한 셀로 합친 질의(이벤트 로그)가 800만 자 셀과 15 MB 결과 기록을
# 만들었다. 이를 넘으면 셀은 "…"로 끝난다. 분석 안에서 쓰는 값(필터, 키)은 그대로 둔다.
MAX_RESULT_CELL_CHARACTERS = 4_096
MAX_SEARCH_FIELDS = 8
