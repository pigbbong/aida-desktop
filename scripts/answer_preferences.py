"""정정에서 배운 프로젝트 선호(사용자가 이런 질문은 이렇게 계산하길 원한다).

사용자가 답을 고치면(follow_up CORRECTION) 같은 모델 호출이 그 정정이 앞으로도 적용할 기준인지 판단하고, 그렇다면 선호 문장
하나와 그 선호가 다루는 용어를 돌려준다(``follow_up.FollowUp.preference``). 데스크톱이 프로젝트 단위로 저장하고(가장 오래 안 쓴
것부터 정리, 정정한 채팅·프로젝트를 지우면 함께 지움) 요청마다 사용 중인 선호를 ``answerPreferences``로 보낸다. 여기서는:

- 모델에 보낼 선호를 고른다(``to_send``): 최대 ``MAX_SENT``개까지 모두 보내고, 이 요청에 맞는 것만 따르는 일은 모델이 한다. 같은 뜻을 다른
  말로 물으면("노쇼 비율"과 "노쇼율") 글자로는 알 수 없기 때문이다. 상한을 넘을 때만 관련도(용어·단어 겹침) → 나중에 배운 순으로 고른다.
- 그중 용어가 요청에 글자로 있는 선호를 가린다(``relevant``): 저장한 답을 다시 쓸지 정하는 계획 키에만 쓴다.
- 새 선호가 대체할 기존 선호를 찾는다: 같은 용어를 다루는 것(최신 정정이 우선).

계산 규칙이 아니라 모델에게 주는 사용자 선호다. 질문·정의·메모가 명시한 것이 우선한다(지시문). 테이블 메모에 더하는 ``rule``("앞으로 …")과
다르다: 그것은 사용자가 명시한 영구 규칙이고, 이것은 정정에서 배운, 자동으로 관리되는 기억이다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

MAX_SENT = 20
MAX_TEXT = 300
MAX_TERMS = 4
MAX_TERM = 40
MAX_RECEIVED = 200


@dataclass(frozen=True)
class Preference:
    """저장된 선호 하나. ``last_used``는 비교 가능한 시각 문자열(없으면 만든 시각), ``use_count``는 적용된 횟수, ``created``는 배운 시각."""

    id: str
    text: str
    terms: tuple[str, ...]
    last_used: str = ""
    use_count: int = 0
    created: str = ""


def clean_text(value: Any) -> str | None:
    """선호 문장: 앞뒤 공백을 빼고 MAX_TEXT자로 자른다. 비면 None."""
    return value.strip()[:MAX_TEXT] if isinstance(value, str) and value.strip() else None


def clean_terms(value: Any) -> tuple[str, ...]:
    """선호가 다루는 용어: 글자인 것만, 중복 없이 MAX_TERMS개."""
    terms: list[str] = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str) and item.strip() and item.strip()[:MAX_TERM] not in terms:
            terms.append(item.strip()[:MAX_TERM])
    return tuple(terms[:MAX_TERMS])


def preferences_from_payload(value: Any) -> tuple[Preference, ...]:
    """요청의 ``answerPreferences``를 검증해 읽는다. 형식이 맞지 않는 항목은 건너뛴다(선호는 답을 막지 않는다).
    같은 용어를 다루는 선호가 둘 이상이면 나중에 배운 것만 남긴다(데스크톱은 지우지 않고 사용자가 저장한 답의 것을 모두 보낸다)."""
    preferences = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
            continue
        text = clean_text(item.get("text"))
        if text is None:
            continue
        count = item.get("useCount")
        preferences.append(Preference(id=item["id"], text=text, terms=clean_terms(item.get("terms")),
                                      last_used=str(item.get("lastUsedAt") or item.get("createdAt") or ""),
                                      use_count=count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 0,
                                      created=str(item.get("createdAt") or "")))
    kept_terms: list[str] = []
    superseded: set[str] = set()
    for preference in sorted(preferences, key=lambda item: item.created, reverse=True):
        if any(_same_term(old, new) for old in preference.terms for new in kept_terms):
            superseded.add(preference.id)
        kept_terms.extend(preference.terms)
    return tuple(preference for preference in preferences if preference.id not in superseded)[:MAX_RECEIVED]


# 숫자로 시작하는 한글 단어의 숫자("7월", "3분기", "10월"의 앞 숫자).
_LEADING_NUMBER = re.compile(r"^[0-9]+(?=[가-힣])")


def _tokens(text: str, numbers_alike: bool = False) -> list[str]:
    """비교할 단어(한 글자는 버린다). ``numbers_alike``이면 숫자로 시작하는 한글 단어의 숫자를 "#"로 바꿔 단위는 살린다
    ("7월"과 "10월"은 "#월", "3분기"는 "#분기", "3일"은 "#일"): 숫자만 다른 같은 표현을 찾을 때(선호 고르기)만 쓴다.
    같은 용어를 대체해 지울 때는 쓰지 않는다(숫자별로 다른 기준을 저장했을 수 있다)."""
    words = re.findall(r"[0-9A-Za-z가-힣]+", text.lower())
    if numbers_alike:
        words = [_LEADING_NUMBER.sub("#", word) for word in words]
    return [word for word in words if len(word) > 1]


def _match(left: str, right: str) -> bool:
    """두 단어가 같은 말인가: 같거나, 한쪽이 다른 쪽으로 시작한다(한국어 조사·어미: "쿠폰"과 "쿠폰을"). 숫자를 "#"로 바꾼 단어는
    "#"를 단 채로 비교한다("#월"과 "#월에는"). 한쪽만 "#"이면 숫자 없는 같은 단위 용어와도 같다("#분기"와 "분기").
    "#"는 ``_tokens(numbers_alike=True)``에서만 생긴다."""
    def same(a: str, b: str) -> bool:
        return a == b or (min(len(a), len(b)) >= 2 and (a.startswith(b) or b.startswith(a)))

    if same(left, right):
        return True
    return left.startswith("#") != right.startswith("#") and same(left.lstrip("#"), right.lstrip("#"))


def _covers(words: Sequence[str], term: str, numbers_alike: bool = False) -> bool:
    """용어가 요청에 있다: 용어의 단어 중 두 개(한 단어 용어면 그 단어)가 요청 단어에 있다. 모델이 붙인 "여부" 같은 덧말 때문에
    같은 주제를 놓치지 않게 한다("반품 승인 여부"는 "승인된 반품"의 질문에도 해당한다). ``words``와 같은 방식으로 용어를 자른다."""
    parts = _tokens(term, numbers_alike)
    hits = sum(1 for part in parts if any(_match(word, part) for word in words))
    return bool(parts) and hits >= min(len(parts), 2)


def relevance(preference: Preference, request_text: str) -> int:
    """관련도: 선호가 다루는 용어가 요청에 있어야 관련 있다(용어마다 2점, 숫자만 다른 같은 표현도 있다고 본다: "3분기 이후"와 "2분기 이후"). 그다음 선호 문장과 겹치는 단어 수(같은 말은 한 번)를 더한다.
    용어 없이 흔한 단어("주문", "상품")만 겹치는 선호는 관련 없다: 다른 주제의 기준이 끼어들면 답을 흐린다."""
    words = _tokens(request_text, numbers_alike=True)
    term_hits = sum(1 for term in preference.terms if _covers(words, term, numbers_alike=True))
    if term_hits == 0:
        return 0
    text_words = set(_tokens(preference.text, numbers_alike=True))
    overlap = sum(1 for other in text_words if any(_match(word, other) for word in words))
    return term_hits * 2 + overlap


def relevant(preferences: Iterable[Preference], request_text: str) -> list[Preference]:
    """용어가 요청에 글자로 있는 선호, 받은 순서 그대로."""
    return [preference for preference in preferences if relevance(preference, request_text) > 0]


def to_send(preferences: Iterable[Preference], request_text: str, learned: Preference | None = None) -> list[Preference]:
    """모델에 보낼 선호 최대 ``MAX_SENT``개, 나중에 배운 것부터(어긋나면 앞의 것을 따르라고 지시문이 말한다). 이번 말이 가르친
    ``learned``가 맨 앞이다. 용어가 요청에 없어도 보낸다. 상한을 넘으면 관련도 → 나중에 배운 순으로 고른다: 보낸 것은 모두 사용으로
    기록되므로 최근 사용으로 고르면 한 번 뽑힌 것만 계속 뽑힌다."""
    newest = sorted(preferences, key=lambda preference: preference.created, reverse=True)
    chosen = sorted(newest, key=lambda preference: relevance(preference, request_text), reverse=True)[:MAX_SENT - (1 if learned else 0)]
    chosen.sort(key=lambda preference: preference.created, reverse=True)
    return [learned, *chosen] if learned else chosen


def _same_term(left: str, right: str) -> bool:
    """두 용어가 같은 주제다: 서로 상대를 덮는다(``_covers``를 양쪽으로). 숫자까지 같은 글자로 비교한다: 대체는 기존 기억을 지우므로
    선호 고르기보다 엄격하다("2분기 이후" 정정이 "3분기 이후" 선호를 지우지 않는다)."""
    return _covers(_tokens(left), right) and _covers(_tokens(right), left)


def replaced_by(preferences: Iterable[Preference], terms: Sequence[str]) -> list[str]:
    """새 선호(그 용어 ``terms``)가 대체할 기존 선호의 id: 같은 용어를 하나라도 다루는 것."""
    return [preference.id for preference in preferences if any(_same_term(old, new) for old in preference.terms for new in terms)]
