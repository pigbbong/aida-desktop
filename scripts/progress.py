"""데스크톱용 분석 진행 상황: 요청이 도는 동안 단계마다 stderr에 고정된 한 줄.

Rust는 ``STAGES``의 단계를 가진 정확히 ``AIDA_PROGRESS <STAGE>`` 형식의 줄만 읽고
(``tests/fixtures/contracts/analysis-progress.json``) 그 단계를 보여 준다. 다른 stderr
바이트는 모두 무시하므로, 이 경로로는 경로, 값, 드라이버 텍스트가 화면에 닿을 수 없다. sidecar
진입점이 켜지 않으면 보고는 꺼져 있어서 테스트와 라이브러리 사용은 조용하다.
"""

from __future__ import annotations

import sys
import time
from typing import Callable, TextIO

PREFIX = "AIDA_PROGRESS "
# 데이터 찾기와 계획 -> 고른 테이블에 대한 질의 작성(SQL planner) -> 집계 실행 -> 요청한 차트 만들기.
STAGES = ("PLANNING", "WRITING_QUERY", "AGGREGATING", "CHARTING")

_reporter: Callable[[str], None] | None = None
# 각 단계가 시작된 때(monotonic 초). 보고가 켜져 있든 아니든 유지한다: 실행 시간이 어디에
# 쓰였는지의 내부 기록(``stage_seconds``)으로, 느리거나 멈춘 실행을 나중에 설명할 수 있게 한다.
_started: float | None = None
_marks: list[tuple[str, float]] = []


def start_timing() -> None:
    """실행의 단계 기록을 시작한다(sidecar가 분석 명령마다 한 번 부른다)."""
    global _started
    _started = time.monotonic()
    _marks.clear()


def stop_timing() -> None:
    """실행의 단계 기록을 끝낸다(sidecar가 답한 뒤 부른다)."""
    global _started
    _started = None
    _marks.clear()


def stage_seconds() -> dict[str, float]:
    """지금까지 단계별로 쓴 초(첫 단계 전은 "SETUP", 반복된 단계는 합산)와 "TOTAL".
    재는 실행이 없으면 비어 있다."""
    if _started is None:
        return {}
    now = time.monotonic()
    spent: dict[str, float] = {}
    previous_stage, previous_at = "SETUP", _started
    for stage, at in _marks:
        spent[previous_stage] = spent.get(previous_stage, 0.0) + at - previous_at
        previous_stage, previous_at = stage, at
    spent[previous_stage] = spent.get(previous_stage, 0.0) + now - previous_at
    spent["TOTAL"] = now - _started
    return {stage: round(seconds, 1) for stage, seconds in spent.items()}


def enable(stream: TextIO | None = None) -> None:
    """단계를 ``stream``(기본값 stderr)에 쓴다. sidecar의 분석 명령이 부른다."""
    target = stream or sys.stderr

    def write(stage: str) -> None:
        target.write(f"{PREFIX}{stage}\n")
        target.flush()

    set_reporter(write)


def set_reporter(reporter: Callable[[str], None] | None) -> None:
    """reporter를 바꾼다(``None``이면 보고를 끈다). 테스트가 단계를 기록할 때 쓴다."""
    global _reporter
    _reporter = reporter


def report(stage: str) -> None:
    if stage not in STAGES:
        raise ValueError(f"Unknown progress stage: {stage}")
    if _started is not None:
        _marks.append((stage, time.monotonic()))
    if _reporter is not None:
        try:
            _reporter(stage)
        except (OSError, ValueError):
            pass  # 진행 보고는 최선 노력이다. 닫힌 stream이 분석을 실패시키지 않는다
