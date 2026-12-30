"""provider 중립 cloud LLM 경계와 adapter: API key로 OpenAI(Responses API)·Anthropic(Messages API),
ChatGPT 구독(Sign in with ChatGPT)으로 OpenAI Responses API(``ChatGptPlanProvider``).

제품 agent는 ``LlmProvider``에만 의존한다. vendor API, 인증 방식, 사용량 보고는 adapter 안에 머문다.
credential은 sidecar 실행 한 번 동안만 메모리에 있으며, 오류 메시지, 결과, 프롬프트, 로그 줄에 들어가지 않는다.
모든 호출은 ``LlmLimits``로 제한한다. 두 adapter는 같은 HTTP 시도·재시도·상한 규칙(``_HttpProvider``)을 쓴다.
패키징된 sidecar에 의존성을 늘리지 않으려고 vendor SDK 대신 표준 라이브러리 HTTP로 호출한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
import json
import os
import re
import socket
import threading
import time
from typing import Any, Callable, Mapping, Protocol, Sequence
import urllib.error
import urllib.parse
import urllib.request

from analysis_models import AnalysisError

OPENAI_API_BASE = "https://api.openai.com/v1"
ANTHROPIC_API_BASE = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2026-10-21"
MAX_RESPONSE_BYTES = 2_000_000
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
_API_KEY = re.compile(r"^[\x21-\x7e]{20,512}$")


class LlmErrorKind(str, Enum):
    """데스크톱이 설명할 수 있는 실패 분류. 값은 안정적인 코드다."""

    AUTHENTICATION = "LLM_AUTHENTICATION_FAILED"
    MODEL_ACCESS = "LLM_MODEL_UNAVAILABLE"
    RATE_LIMIT = "LLM_RATE_LIMITED"
    QUOTA = "LLM_QUOTA_EXCEEDED"
    TIMEOUT = "LLM_TIMEOUT"
    UNAVAILABLE = "LLM_UNAVAILABLE"
    REQUEST_REJECTED = "LLM_REQUEST_REJECTED"
    INVALID_RESPONSE = "LLM_INVALID_RESPONSE"
    INVALID_PLAN = "LLM_INVALID_PLAN"
    LIMIT_EXCEEDED = "LLM_LIMIT_EXCEEDED"
    NOT_CONFIGURED = "LLM_NOT_CONFIGURED"
    # ChatGPT 플랜으로 연결했을 때만 나는 실패.
    SIGN_IN_REQUIRED = "LLM_SIGN_IN_REQUIRED"
    PLAN_USAGE_LIMIT = "LLM_PLAN_USAGE_LIMIT"
    PLAN_NOT_ELIGIBLE = "LLM_PLAN_NOT_ELIGIBLE"


# provider 코드 → (회사 이름, 모델 계열 이름). 사용자에게 보이는 문장에 쓴다.
PROVIDER_NAMES: Mapping[str, tuple[str, str]] = {"OPENAI": ("OpenAI", "GPT"), "ANTHROPIC": ("Anthropic", "Claude")}

# {vendor}·{family}는 provider 이름으로 채운다. OpenAI 문장은 바꾸지 않는다(데스크톱이 앞부분으로 오류를 분류한다).
_MESSAGES = {
    LlmErrorKind.AUTHENTICATION: "{vendor} rejected the API key. Check or replace the key in Settings.",
    LlmErrorKind.MODEL_ACCESS: "The selected {family} model is not available for this {vendor} account. Choose another model in Settings.",
    LlmErrorKind.RATE_LIMIT: "{vendor} is limiting requests for this account right now. Wait a moment and try again.",
    LlmErrorKind.QUOTA: "The {vendor} account has no remaining quota or billing credit.",
    LlmErrorKind.TIMEOUT: "{vendor} did not answer in time. Check the network and try again.",
    LlmErrorKind.UNAVAILABLE: "{vendor} could not be reached or is temporarily unavailable. Check the network and try again.",
    LlmErrorKind.REQUEST_REJECTED: "{vendor} rejected the analysis request.",
    LlmErrorKind.INVALID_RESPONSE: "The {family} model returned a response AIDA could not use.",
    LlmErrorKind.INVALID_PLAN: "The {family} model could not produce a valid analysis plan for this request.",
    LlmErrorKind.LIMIT_EXCEEDED: "The analysis reached its {family} usage limit for one run.",
    LlmErrorKind.NOT_CONFIGURED: "The {family} connection is not configured.",
    LlmErrorKind.SIGN_IN_REQUIRED: "The ChatGPT sign-in is no longer valid. Sign in with ChatGPT again in Settings.",
    LlmErrorKind.PLAN_USAGE_LIMIT: "The ChatGPT plan usage limit was reached. Check your usage in ChatGPT, or wait and try again.",
    LlmErrorKind.PLAN_NOT_ELIGIBLE: "This ChatGPT account cannot use its plan in other apps. Check the ChatGPT plan in ChatGPT.",
}

# 이 sidecar 실행이 쓰는 provider. sidecar는 실행마다 provider 하나만 만든다(``llm_provider_from_payload``).
# provider를 모르는 곳(계획 검사 등)에서 만든 오류도 그 provider 이름으로 말하게 한다.
_ACTIVE_PROVIDER = ["OPENAI"]


class LlmError(AnalysisError):
    """분류된, 사용자에게 안전한 LLM 실패. provider 오류 텍스트를 담지 않는다.

    ``repairable``은 완료됐지만 출력이 요청한 JSON 객체가 아닌 답을 표시한다. planner는 같은 모델에
    한 번 더 물을 수 있다. 거부, 불완전한 답, HTTP·네트워크 실패는 복구 대상이 아니다.
    ``provider``가 없으면 이 실행의 provider 이름으로 말한다.
    """

    def __init__(self, kind: LlmErrorKind, detail: str | None = None, *, repairable: bool = False, reason: str | None = None,
                 too_large: bool = False, provider: str | None = None) -> None:
        self.kind = kind
        self.repairable = repairable
        # 요청 자체가 너무 커서 보낼 수 없는 LIMIT_EXCEEDED(호출이 바닥나서가 아님).
        self.too_large = too_large
        # 계획의 무엇이 잘못됐는지에 대한 AIDA 자신의 설명(복구 호출에 돌려준다).
        self.reason = reason
        vendor, family = PROVIDER_NAMES.get(provider or _ACTIVE_PROVIDER[0], PROVIDER_NAMES["OPENAI"])
        message = _MESSAGES[kind].format(vendor=vendor, family=family)
        super().__init__(f"{message} {detail}" if detail else message)


@dataclass(frozen=True)
class LlmLimits:
    """실행당 상한. IPC가 낮출 수는 있지만 올릴 수는 없다.

    ``max_calls``는 HTTP 시도 수를 제한하므로 재시도도 여기에 센다.
    """

    # SQL planner의 테이블 조회(sql_planning.MAX_LOOKUPS)가 이 중 셋을 쓴다.
    max_calls: int = 11
    max_input_characters: int = 120_000
    # 추론도 이 상한에 센다: "why" 계획 하나가 추론 토큰 2,700개와 답 약 1,000개를 썼다.
    max_output_tokens: int = 8_000
    timeout_seconds: float = 60.0
    max_retries: int = 1


@dataclass(frozen=True)
class LlmCallUsage:
    """답을 받은 요청 하나의 토큰, 요청 종류(``JsonRequest.name``)별, 호출 순서대로."""

    name: str
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass(frozen=True)
class LlmUsage:
    """``calls``: 논리적 모델 요청 수, ``attempts``: 재시도를 포함해 보낸 HTTP 요청 수.

    토큰은 OpenAI가 돌려준 답에서만 센다. 실패한 시도는 추정하지 않는다.
    ``cached_input_tokens``는 ``input_tokens``의 일부이고(캐시 요금으로 과금) ``reasoning_tokens``는
    ``output_tokens``의 일부다. ``by_call``은 답마다 항목 하나를 담는다(최대 ``LlmLimits.max_calls``).
    """

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    attempts: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    by_call: tuple[LlmCallUsage, ...] = ()


@dataclass(frozen=True)
class JsonRequest:
    """구조화된 요청 하나: 모델은 JSON 객체로 답해야 한다."""

    name: str
    instructions: str
    input_text: str
    schema: Mapping[str, Any]
    # OpenAI reasoning effort("low", "medium", "high"). None이면 모델 기본값.
    reasoning_effort: str | None = None
    # 키가 같고 공통 앞부분이 긴 요청은 provider의 프롬프트 캐시를 재사용한다(데이터가 아니라 hash만).
    cache_key: str | None = None
    # 이 호출의 더 짧은 시간 한도(provider 한도보다 길지 않음): 마감 안에서 하는 호출. 재시도하지
    # 않으므로(재시도와 대기는 남은 시간을 넘겨 시작될 것이다) 그 마감을 넘겨 돌지 않는다.
    timeout_seconds: float | None = None


class LlmProvider(Protocol):
    """제품 agent가 쓸 수 있는 것. 구현은 vendor와 인증 세부를 숨긴다."""

    provider_name: str
    model: str

    @property
    def usage(self) -> LlmUsage:
        ...

    def complete_json(self, request: JsonRequest) -> Mapping[str, Any]:
        ...


# (method, url, headers, body, timeout) -> (HTTP status, response body)
Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, bytes]]


def urllib_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> tuple[int, bytes]:
    """표준 라이브러리 HTTPS transport. 패키징된 sidecar에 새 의존성을 들이지 않는다."""
    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        return error.code, error.read(MAX_RESPONSE_BYTES + 1)
    except (socket.timeout, TimeoutError) as error:
        raise LlmError(LlmErrorKind.TIMEOUT) from error
    except urllib.error.URLError as error:
        if isinstance(error.reason, (socket.timeout, TimeoutError)):
            raise LlmError(LlmErrorKind.TIMEOUT) from error
        raise LlmError(LlmErrorKind.UNAVAILABLE) from error
    except OSError as error:
        raise LlmError(LlmErrorKind.UNAVAILABLE) from error


@dataclass
class _HttpProvider:
    """API key adapter의 공통 부분: 키·모델 검사, 사용량, 실행당 시도 상한과 재시도.

    vendor마다 ``_headers``(인증 헤더)와 ``_status_error``(HTTP 실패 분류)를 정한다.
    """

    api_key: str = field(repr=False)
    model: str
    limits: LlmLimits = LlmLimits()
    transport: Transport | None = None
    sleep: Callable[[float], None] = time.sleep
    provider_name: str = "OPENAI"
    _usage: LlmUsage = field(default_factory=LlmUsage, init=False)
    # 답의 실행 옆에서 두 번째 호출이 돌 때 사용량은 여러 thread에서 센다.
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        vendor, family = PROVIDER_NAMES[self.provider_name]
        if not isinstance(self.api_key, str) or not _API_KEY.fullmatch(self.api_key):
            raise LlmError(LlmErrorKind.NOT_CONFIGURED, f"Register a valid {vendor} API key in Settings.", provider=self.provider_name)
        if not isinstance(self.model, str) or not _MODEL_ID.fullmatch(self.model):
            raise LlmError(LlmErrorKind.NOT_CONFIGURED, f"Select a {family} model in Settings.", provider=self.provider_name)
        if self.transport is None:
            self.transport = urllib_transport

    @property
    def usage(self) -> LlmUsage:
        return self._usage

    def _check_request(self, request: JsonRequest, extra_characters: int = 0) -> None:
        """보내기 전 상한: 실행당 시도 수, 한 요청의 입력 크기."""
        if self._usage.attempts >= self.limits.max_calls:
            raise LlmError(LlmErrorKind.LIMIT_EXCEEDED, provider=self.provider_name)
        if len(request.instructions) + len(request.input_text) + extra_characters > self.limits.max_input_characters:
            raise LlmError(LlmErrorKind.LIMIT_EXCEEDED, "The project metadata is too large to send in one request.", too_large=True,
                           provider=self.provider_name)

    def _count_call(self) -> None:
        with self._lock:
            self._usage = replace(self._usage, calls=self._usage.calls + 1)

    def _record_answer(self, call: LlmCallUsage) -> None:
        with self._lock:
            self._usage = replace(
                self._usage,
                input_tokens=self._usage.input_tokens + call.input_tokens,
                output_tokens=self._usage.output_tokens + call.output_tokens,
                cached_input_tokens=self._usage.cached_input_tokens + call.cached_input_tokens,
                reasoning_tokens=self._usage.reasoning_tokens + call.reasoning_tokens,
                by_call=(*self._usage.by_call, call),
            )

    def _headers(self) -> dict[str, str]:
        raise NotImplementedError

    def _status_error(self, status: int, payload: bytes) -> LlmError:
        raise NotImplementedError

    def _send(self, method: str, url: str, body: bytes | None, timeout: float | None = None,
              decode: Callable[[bytes], Mapping[str, Any]] | None = None) -> Mapping[str, Any]:
        """``decode``가 있으면 성공한 답 body를 그것으로 읽는다(ChatGPT 플랜의 SSE). 없으면 JSON 객체."""
        headers = self._headers()
        if body is not None:
            headers["Content-Type"] = "application/json"
        attempt = 0
        while True:
            try:
                assert self.transport is not None
                # 확인과 계산을 한 단계로 한다: 두 thread가 예산의 마지막 시도를 함께 가져갈 수 없다.
                with self._lock:
                    if self._usage.attempts >= self.limits.max_calls:
                        raise LlmError(LlmErrorKind.LIMIT_EXCEEDED, provider=self.provider_name)
                    self._usage = replace(self._usage, attempts=self._usage.attempts + 1)
                status, payload = self.transport(method, url, headers, body, timeout or self.limits.timeout_seconds)
                if len(payload) > MAX_RESPONSE_BYTES:
                    raise LlmError(LlmErrorKind.INVALID_RESPONSE, "The answer exceeded the size limit.", provider=self.provider_name)
                if 200 <= status < 300:
                    if decode is not None:
                        return decode(payload)
                    try:
                        document = json.loads(payload)
                    except (json.JSONDecodeError, UnicodeDecodeError) as error:
                        raise LlmError(LlmErrorKind.INVALID_RESPONSE, provider=self.provider_name) from error
                    if not isinstance(document, Mapping):
                        raise LlmError(LlmErrorKind.INVALID_RESPONSE, provider=self.provider_name)
                    return document
                raise self._status_error(status, payload)
            except LlmError as error:
                retryable = error.kind in {LlmErrorKind.RATE_LIMIT, LlmErrorKind.UNAVAILABLE, LlmErrorKind.TIMEOUT}
                # 재시도도 또 하나의 시도이므로 실행당 예산에 들어가야 한다.
                within_budget = self._usage.attempts < self.limits.max_calls
                deadline_call = timeout is not None
                if not retryable or deadline_call or attempt >= self.limits.max_retries or not within_budget:
                    raise
                attempt += 1
                self.sleep(min(2.0 * attempt, 5.0))


@dataclass
class OpenAiResponsesProvider(_HttpProvider):
    """사용자가 제공한 API key를 쓰는 OpenAI Responses API(BYOK)."""

    provider_name: str = "OPENAI"

    def complete_json(self, request: JsonRequest) -> Mapping[str, Any]:
        self._check_request(request)
        document: dict[str, Any] = {
            "model": self.model,
            "instructions": request.instructions,
            "input": request.input_text,
            "max_output_tokens": self.limits.max_output_tokens,
            "store": False,
            "text": {"format": {"type": "json_schema", "name": request.name, "schema": dict(request.schema), "strict": False}},
        }
        # AIDA_REASONING_EFFORT는 측정용으로만 모든 호출의 effort를 정한다(앱은 설정하지 않는다).
        effort = os.environ.get("AIDA_REASONING_EFFORT") or request.reasoning_effort
        if effort in {"low", "medium", "high"}:
            document["reasoning"] = {"effort": effort}
        if request.cache_key and _MODEL_ID.fullmatch(request.cache_key):
            document["prompt_cache_key"] = request.cache_key
        body = json.dumps(document, ensure_ascii=False).encode("utf-8")
        self._count_call()
        timeout = min(request.timeout_seconds, self.limits.timeout_seconds) if request.timeout_seconds else None
        document = self._send("POST", f"{OPENAI_API_BASE}/responses", body, timeout=timeout)
        usage = document.get("usage") if isinstance(document.get("usage"), Mapping) else {}
        self._record_answer(LlmCallUsage(
            name=request.name,
            input_tokens=_count(usage.get("input_tokens")),
            cached_input_tokens=_count(_detail(usage, "input_tokens_details", "cached_tokens")),
            output_tokens=_count(usage.get("output_tokens")),
            reasoning_tokens=_count(_detail(usage, "output_tokens_details", "reasoning_tokens")),
        ))
        if document.get("status") != "completed":
            # "incomplete"는 출력 상한이 답을 잘랐다는 뜻이다. 일부만 있는 계획은 쓰지 않는다.
            raise LlmError(LlmErrorKind.INVALID_RESPONSE, "The answer was incomplete.", provider=self.provider_name)
        return _json_object(_output_text(document), self.provider_name)

    def list_models(self) -> list[str]:
        """이 키가 쓸 수 있는 모델 ID(제한된 호출 한 번, 분석 사용량으로 세지 않음)."""
        document = self._send("GET", f"{OPENAI_API_BASE}/models", None)
        items = document.get("data")
        if not isinstance(items, Sequence):
            raise LlmError(LlmErrorKind.INVALID_RESPONSE, provider=self.provider_name)
        return sorted({item["id"] for item in items if isinstance(item, Mapping) and isinstance(item.get("id"), str)})

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}

    def _status_error(self, status: int, payload: bytes) -> LlmError:
        return _status_error(status, payload)


# ChatGPT 플랜 access token: 공백 없는 출력 가능 ASCII(JWT라 API key보다 길다).
_PLAN_ACCESS_TOKEN = re.compile(r"^[\x21-\x7e]{20,8192}$")
# 오류의 param은 요청 필드 이름일 때만 사용자 문장에 넣는다.
_PLAN_ERROR_PARAM = re.compile(r"^[A-Za-z0-9_.\[\]]{1,60}$")


@dataclass
class ChatGptPlanProvider(OpenAiResponsesProvider):
    """ChatGPT 구독(Sign in with ChatGPT)으로 받은 access token을 쓰는 OpenAI Responses API.

    로그인·token 갱신은 desktop(Rust)이 하고 sidecar는 실행 한 번 동안 쓸 access token만 받는다(``api_key`` 칸).
    플랜 경로가 문서로 받는 필드(model, instructions, input, store, stream)만 보낸다: ``max_output_tokens``·
    ``text.format``·``reasoning``·``prompt_cache_key``는 보내지 않는다. 그래서 JSON 답은 Anthropic adapter처럼
    지시 끝에 스키마를 붙여 받고, 출력 상한은 플랜이 정한다. 답은 SSE stream으로만 오며 body 전체를 읽은 뒤
    (``MAX_RESPONSE_BYTES`` 상한) ``response.completed``가 있어야 성공으로 본다.
    """

    def __post_init__(self) -> None:
        if not isinstance(self.api_key, str) or not _PLAN_ACCESS_TOKEN.fullmatch(self.api_key):
            raise LlmError(LlmErrorKind.NOT_CONFIGURED, "Sign in with ChatGPT in Settings.", provider=self.provider_name)
        if not isinstance(self.model, str) or not _MODEL_ID.fullmatch(self.model):
            raise LlmError(LlmErrorKind.NOT_CONFIGURED, "Select a GPT model in Settings.", provider=self.provider_name)
        if self.transport is None:
            self.transport = urllib_transport

    def complete_json(self, request: JsonRequest) -> Mapping[str, Any]:
        schema_note = _json_only_note(request.schema)
        self._check_request(request, len(schema_note))
        document: dict[str, Any] = {
            "model": self.model,
            "instructions": request.instructions + schema_note,
            "input": [{"role": "user", "content": request.input_text}],
            "store": False,
            "stream": True,
        }
        body = json.dumps(document, ensure_ascii=False).encode("utf-8")
        self._count_call()
        timeout = min(request.timeout_seconds, self.limits.timeout_seconds) if request.timeout_seconds else None
        answer = self._send("POST", f"{OPENAI_API_BASE}/responses", body, timeout=timeout, decode=_read_plan_stream)
        response = answer["response"]
        usage = response.get("usage") if isinstance(response.get("usage"), Mapping) else {}
        self._record_answer(LlmCallUsage(
            name=request.name,
            input_tokens=_count(usage.get("input_tokens")),
            cached_input_tokens=_count(_detail(usage, "input_tokens_details", "cached_tokens")),
            output_tokens=_count(usage.get("output_tokens")),
            reasoning_tokens=_count(_detail(usage, "output_tokens_details", "reasoning_tokens")),
        ))
        # 완료 이벤트의 출력 항목이 있으면 그것을, 없으면 stream으로 받은 조각을 읽는다.
        text = answer["text"]
        if response.get("output"):
            text = _output_text(response)
        if not text:
            raise LlmError(LlmErrorKind.INVALID_RESPONSE, provider=self.provider_name)
        return _json_object(text, self.provider_name)

    def list_models(self) -> list[str]:
        """플랜이 이 앱에 내놓는 모델 slug, 서버 순서대로(목록에 보이게 표시된 것만)."""
        document = self._send("GET", f"{OPENAI_API_BASE}/models", None)
        items = document.get("models")
        if isinstance(items, Sequence):
            slugs = [item["slug"] for item in items if isinstance(item, Mapping) and isinstance(item.get("slug"), str)
                     and item.get("visibility", "list") == "list"]
        elif isinstance(document.get("data"), Sequence):
            slugs = [item["id"] for item in document["data"] if isinstance(item, Mapping) and isinstance(item.get("id"), str)]
        else:
            raise LlmError(LlmErrorKind.INVALID_RESPONSE, provider=self.provider_name)
        return list(dict.fromkeys(slugs))

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Accept": "text/event-stream"}

    def _status_error(self, status: int, payload: bytes) -> LlmError:
        code, param = _plan_error_fields(payload)
        return _plan_error(status, code, param)


def _plan_error_fields(payload: bytes) -> tuple[str, str]:
    """플랜 오류 body의 code와 param. ``{"error": {...}}`` 또는 stream 전의 ``{"detail": "..."}``."""
    try:
        document = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return "", ""
    if not isinstance(document, Mapping):
        return "", ""
    error = document.get("error")
    if isinstance(error, Mapping):
        code = error.get("code") if isinstance(error.get("code"), str) else ""
        param = error.get("param") if isinstance(error.get("param"), str) else ""
        return code, param
    # detail은 문장일 수도 있어 코드 모양일 때만 쓴다.
    detail = document.get("detail")
    if isinstance(detail, str) and re.fullmatch(r"[a-z0-9_]{1,80}", detail):
        return detail, ""
    return "", ""


def _plan_error(status: int, code: str, param: str = "") -> LlmError:
    """status와 플랜 오류 코드로만 분류한다. 메시지 텍스트는 되풀이하지 않는다(param은 필드 이름일 때만)."""
    provider = "OPENAI"
    if code == "subscription_sharing_usage_limit_exceeded":
        return LlmError(LlmErrorKind.PLAN_USAGE_LIMIT, provider=provider)
    if code == "subscription_sharing_user_not_eligible":
        return LlmError(LlmErrorKind.PLAN_NOT_ELIGIBLE, provider=provider)
    if code in {"subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable"}:
        return LlmError(LlmErrorKind.UNAVAILABLE, provider=provider)
    if code == "subscription_sharing_unsupported_capability":
        detail = f"The ChatGPT plan does not support the request field '{param}'." if _PLAN_ERROR_PARAM.fullmatch(param) else None
        return LlmError(LlmErrorKind.REQUEST_REJECTED, detail, provider=provider)
    if status == 401 or code in {"subscription_sharing_invalid_user", "chatpass_v2_scope_not_authorized",
                                  "invalid_authorization_context"}:
        return LlmError(LlmErrorKind.SIGN_IN_REQUIRED, provider=provider)
    if code == "route_not_supported":
        return LlmError(LlmErrorKind.REQUEST_REJECTED, provider=provider)
    if status == 403 or (status == 404 and code in {"model_not_found", ""}) or code == "model_not_found":
        return LlmError(LlmErrorKind.MODEL_ACCESS, provider=provider)
    if status == 429 or code == "rate_limit_exceeded":
        return LlmError(LlmErrorKind.RATE_LIMIT, provider=provider)
    if status >= 500 or code in {"server_error", "server_is_overloaded"}:
        return LlmError(LlmErrorKind.UNAVAILABLE, provider=provider)
    if code == "context_length_exceeded":
        return LlmError(LlmErrorKind.LIMIT_EXCEEDED, "The project metadata is too large for the selected model.", too_large=True,
                        provider=provider)
    return LlmError(LlmErrorKind.REQUEST_REJECTED, provider=provider)


def _read_plan_stream(payload: bytes) -> Mapping[str, Any]:
    """Responses SSE body를 읽어 ``{"response": 완료된 response, "text": 출력 조각}``을 돌려준다.

    ``response.completed``가 없으면 실패다: 실패·중단(``response.failed``, ``error``)은 그 코드로,
    잘린 답(``response.incomplete``)과 끝나지 않은 stream은 쓸 수 없는 답으로 끝낸다.
    """
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise LlmError(LlmErrorKind.INVALID_RESPONSE, provider="OPENAI") from error
    parts: list[str] = []
    for event in _sse_events(text):
        kind = event.get("type")
        if kind == "response.output_text.delta" and isinstance(event.get("delta"), str):
            parts.append(event["delta"])
        elif kind == "response.refusal.delta":
            raise LlmError(LlmErrorKind.INVALID_RESPONSE, "The model declined the request.", provider="OPENAI")
        elif kind == "response.completed":
            response = event.get("response")
            if not isinstance(response, Mapping):
                raise LlmError(LlmErrorKind.INVALID_RESPONSE, provider="OPENAI")
            return {"response": response, "text": "".join(parts)}
        elif kind == "response.incomplete":
            raise LlmError(LlmErrorKind.INVALID_RESPONSE, "The answer was incomplete.", provider="OPENAI")
        elif kind == "response.failed":
            response = event.get("response")
            error = response.get("error") if isinstance(response, Mapping) else None
            raise _stream_error(error)
        elif kind == "error":
            raise _stream_error(event.get("error") if isinstance(event.get("error"), Mapping) else event)
    raise LlmError(LlmErrorKind.INVALID_RESPONSE, "The answer was incomplete.", provider="OPENAI")


def _stream_error(error: Any) -> LlmError:
    """stream 안의 실패를 HTTP 실패와 같은 규칙으로 분류한다(stream 중에는 status가 200이다).

    코드가 없으면 원인을 알 수 없으므로 일시 오류로 보지 않는다(다시 보내지 않는다). 알려진 일시 오류 코드만 재시도 대상이 된다.
    """
    code = error.get("code") if isinstance(error, Mapping) and isinstance(error.get("code"), str) else ""
    param = error.get("param") if isinstance(error, Mapping) and isinstance(error.get("param"), str) else ""
    if not code:
        return LlmError(LlmErrorKind.INVALID_RESPONSE, "The answer failed.", provider="OPENAI")
    return _plan_error(200, code, param)


def _sse_events(text: str) -> list[Mapping[str, Any]]:
    """SSE 이벤트의 ``data:`` 줄을 모아 JSON 객체로 읽는다. JSON이 아닌 data(``[DONE]`` 등)는 건너뛴다."""
    events: list[Mapping[str, Any]] = []
    data: list[str] = []

    def flush() -> None:
        if data:
            try:
                value = json.loads("\n".join(data))
            except json.JSONDecodeError:
                value = None
            if isinstance(value, Mapping):
                events.append(value)
            data.clear()

    for line in text.splitlines():
        if not line:
            flush()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    flush()
    return events


# Anthropic 모델 목록은 쪽마다 최대 1000개. 이 쪽 수까지만 따라간다(한 번 확인의 상한).
MAX_ANTHROPIC_MODEL_PAGES = 5


@dataclass
class AnthropicMessagesProvider(_HttpProvider):
    """사용자가 제공한 API key를 쓰는 Anthropic Messages API(BYOK).

    JSON 답은 지시로 받는다: 스키마를 시스템 지시 끝에 붙이고 그 JSON 객체 하나로만 답하게 한 뒤 읽는다.
    Anthropic의 구조화 출력(``output_config.format``)은 모든 객체에 ``additionalProperties: false``를 요구하는데
    AIDA 스키마에는 키가 정해지지 않은 사전(예: ``columnLabels``)이 있어 쓰지 않는다. 지금 모델들(Opus 5.5 등)은
    강제 tool 호출도 받지 않는다. JSON이 아닌 답은 ``repairable``로 표시해 planner가 한 번 더 물을 수 있다.
    시스템 지시(스키마 포함)에는 prompt cache를 건다. 이 모델들은 thinking이 항상 켜져 있고 thinking 토큰도
    ``max_tokens``(``LlmLimits.max_output_tokens``)에 센다.
    """

    provider_name: str = "ANTHROPIC"

    def complete_json(self, request: JsonRequest) -> Mapping[str, Any]:
        schema_note = _json_only_note(request.schema)
        self._check_request(request, len(schema_note))
        system: dict[str, Any] = {"type": "text", "text": request.instructions + schema_note}
        if request.cache_key:
            system["cache_control"] = {"type": "ephemeral"}
        document: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.limits.max_output_tokens,
            "system": [system],
            "messages": [{"role": "user", "content": request.input_text}],
        }
        # AIDA_REASONING_EFFORT는 측정용으로만 모든 호출의 effort를 정한다(앱은 설정하지 않는다).
        effort = os.environ.get("AIDA_REASONING_EFFORT") or request.reasoning_effort
        if effort in {"low", "medium", "high"}:
            document["output_config"] = {"effort": effort}
        # 서버 쪽 거절 대체(fallbacks)는 쓰지 않는다: 다른 모델이 답하면 기록·사용량의 모델(provider.model)과 실제 실행 모델이
        # 어긋난다. 거절은 아래에서 오류로 끝난다.
        body = json.dumps(document, ensure_ascii=False).encode("utf-8")
        self._count_call()
        timeout = min(request.timeout_seconds, self.limits.timeout_seconds) if request.timeout_seconds else None
        document = self._send("POST", f"{ANTHROPIC_API_BASE}/messages", body, timeout=timeout)
        usage = document.get("usage") if isinstance(document.get("usage"), Mapping) else {}
        cache_read = _count(usage.get("cache_read_input_tokens"))
        # Anthropic의 input_tokens는 캐시 밖 부분만이다. OpenAI처럼 전체 입력(캐시 읽기·쓰기 포함)으로 센다.
        self._record_answer(LlmCallUsage(
            name=request.name,
            input_tokens=_count(usage.get("input_tokens")) + cache_read + _count(usage.get("cache_creation_input_tokens")),
            cached_input_tokens=cache_read,
            output_tokens=_count(usage.get("output_tokens")),
        ))
        stop = document.get("stop_reason")
        if stop == "refusal":
            raise LlmError(LlmErrorKind.INVALID_RESPONSE, "The model declined the request.", provider=self.provider_name)
        if stop != "end_turn":
            # "max_tokens"는 출력 상한이 답을 잘랐다는 뜻이다. 일부만 있는 계획은 쓰지 않는다.
            raise LlmError(LlmErrorKind.INVALID_RESPONSE, "The answer was incomplete.", provider=self.provider_name)
        return _json_object(_anthropic_text(document, self.provider_name), self.provider_name)

    def list_models(self) -> list[str]:
        """이 키가 쓸 수 있는 모델 ID(쪽마다 호출 한 번, 분석 사용량으로 세지 않음)."""
        models: set[str] = set()
        after: str | None = None
        for _ in range(MAX_ANTHROPIC_MODEL_PAGES):
            query = "limit=1000" + (f"&after_id={urllib.parse.quote(after, safe='')}" if after else "")
            document = self._send("GET", f"{ANTHROPIC_API_BASE}/models?{query}", None)
            items = document.get("data")
            if not isinstance(items, Sequence):
                raise LlmError(LlmErrorKind.INVALID_RESPONSE, provider=self.provider_name)
            models.update(item["id"] for item in items if isinstance(item, Mapping) and isinstance(item.get("id"), str))
            last = document.get("last_id")
            if document.get("has_more") is not True or not isinstance(last, str) or not last:
                break
            after = last
        return sorted(models)

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key, "anthropic-version": ANTHROPIC_VERSION, "Accept": "application/json"}

    def _status_error(self, status: int, payload: bytes) -> LlmError:
        return _anthropic_status_error(status, payload)


def _json_only_note(schema: Mapping[str, Any]) -> str:
    """JSON 답을 지시로 받기 위해 시스템 지시 끝에 붙이는 문장과 스키마(요청 종류마다 같아 캐시된다)."""
    return ("\n\nRespond with exactly one JSON object that matches this JSON Schema and nothing else "
            "(no prose before or after, no code fences):\n" + json.dumps(schema, ensure_ascii=False, separators=(",", ":")))


def _json_object(text: str, provider: str) -> Mapping[str, Any]:
    """답 텍스트를 JSON 객체로 읽는다. 앞뒤 공백과 ```json 울타리만 벗긴다. 아니면 다시 물을 수 있는 실패."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[A-Za-z]*\s*|\s*```$", "", stripped)
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError as error:
        raise LlmError(LlmErrorKind.INVALID_RESPONSE, repairable=True, provider=provider) from error
    if not isinstance(value, Mapping):
        raise LlmError(LlmErrorKind.INVALID_RESPONSE, repairable=True, provider=provider)
    return value


def _anthropic_text(document: Mapping[str, Any], provider: str) -> str:
    """답의 text 블록을 이어 붙인다. thinking 블록은 읽지 않는다."""
    parts = [block["text"] for block in document.get("content") or ()
             if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str)]
    if not parts:
        raise LlmError(LlmErrorKind.INVALID_RESPONSE, provider=provider)
    return "".join(parts)


def _anthropic_status_error(status: int, payload: bytes) -> LlmError:
    """status와 Anthropic 오류 종류(``error.type``, 월 지출 한도 코드)로만 분류한다. 메시지 텍스트는 되풀이하지 않는다."""
    kind_name = ""
    detail_code = ""
    try:
        error = json.loads(payload).get("error")
        if isinstance(error, Mapping):
            kind_name = error.get("type") if isinstance(error.get("type"), str) else ""
            details = error.get("details")
            if isinstance(details, Mapping) and isinstance(details.get("error_code"), str):
                detail_code = details["error_code"]
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        pass
    provider = "ANTHROPIC"
    if status == 401 or kind_name == "authentication_error":
        return LlmError(LlmErrorKind.AUTHENTICATION, provider=provider)
    if status == 402 or kind_name == "billing_error" or detail_code == "enforced_spend_limit_reached":
        return LlmError(LlmErrorKind.QUOTA, provider=provider)
    if status in {403, 404} or kind_name in {"permission_error", "not_found_error"}:
        return LlmError(LlmErrorKind.MODEL_ACCESS, provider=provider)
    if status == 429 or kind_name == "rate_limit_error":
        return LlmError(LlmErrorKind.RATE_LIMIT, provider=provider)
    if status >= 500 or kind_name in {"api_error", "overloaded_error"}:
        return LlmError(LlmErrorKind.UNAVAILABLE, provider=provider)
    if status == 413 or kind_name == "request_too_large":
        return LlmError(LlmErrorKind.LIMIT_EXCEEDED, "The project metadata is too large for the selected model.", too_large=True,
                        provider=provider)
    return LlmError(LlmErrorKind.REQUEST_REJECTED, provider=provider)


def _detail(usage: Mapping[str, Any], group: str, key: str) -> Any:
    """OpenAI가 보고하면 ``usage.<group>.<key>``. 세부가 없으면 0으로 센다."""
    details = usage.get(group)
    return details.get(key) if isinstance(details, Mapping) else 0


def _status_error(status: int, payload: bytes) -> LlmError:
    """status와 OpenAI 오류 코드로만 분류한다. 메시지 텍스트는 되풀이하지 않는다."""
    code = ""
    try:
        error = json.loads(payload).get("error")
        if isinstance(error, Mapping) and isinstance(error.get("code"), str):
            code = error["code"]
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        pass
    if status == 401:
        return LlmError(LlmErrorKind.AUTHENTICATION)
    if status == 403 or (status == 404 and code in {"model_not_found", ""}):
        return LlmError(LlmErrorKind.MODEL_ACCESS)
    if status == 429:
        return LlmError(LlmErrorKind.QUOTA if code == "insufficient_quota" else LlmErrorKind.RATE_LIMIT)
    if status >= 500:
        return LlmError(LlmErrorKind.UNAVAILABLE)
    if code == "context_length_exceeded":
        return LlmError(LlmErrorKind.LIMIT_EXCEEDED, "The project metadata is too large for the selected model.", too_large=True)
    return LlmError(LlmErrorKind.REQUEST_REJECTED)


def _output_text(document: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for item in document.get("output") or ():
        if not isinstance(item, Mapping) or item.get("type") != "message":
            continue
        for content in item.get("content") or ():
            if not isinstance(content, Mapping):
                continue
            if content.get("type") == "refusal":
                raise LlmError(LlmErrorKind.INVALID_RESPONSE, "The model declined the request.")
            if content.get("type") == "output_text" and isinstance(content.get("text"), str):
                parts.append(content["text"])
    if not parts:
        raise LlmError(LlmErrorKind.INVALID_RESPONSE)
    return "".join(parts)


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def llm_provider_from_payload(value: Any, transport: Transport | None = None) -> LlmProvider | None:
    """데스크톱의 ``llm`` 요청 객체(``provider``: OPENAI | ANTHROPIC)로 실행 한 번의 provider를 만든다.

    ``llm``이 없으면 cloud 모델이 설정되지 않은 것이다. 설정됐지만 잘못된 연결은 오류이며,
    조용히 다른 planner로 대체하지 않는다.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise LlmError(LlmErrorKind.NOT_CONFIGURED)
    provider = value.get("provider")
    if provider not in _PROVIDER_CLASSES:
        raise LlmError(LlmErrorKind.NOT_CONFIGURED, "Only OpenAI and Anthropic are supported.")
    # 이 실행의 오류 문장이 이 provider 이름으로 말하게 한다(provider를 만들기 전 검사 실패도).
    _ACTIVE_PROVIDER[0] = provider
    auth_method = value.get("authMethod")
    if auth_method == "CHATGPT_PLAN":
        # ChatGPT 구독은 OpenAI 모델에만 있다. 인증 방식끼리 자동으로 바꾸지 않는다.
        if provider != "OPENAI":
            raise LlmError(LlmErrorKind.NOT_CONFIGURED, "A ChatGPT plan can only connect GPT models.")
        return ChatGptPlanProvider(api_key=value.get("accessToken"), model=value.get("model"), transport=transport)
    if auth_method != "API_KEY":
        raise LlmError(LlmErrorKind.NOT_CONFIGURED)
    return _PROVIDER_CLASSES[provider](api_key=value.get("apiKey"), model=value.get("model"), transport=transport)


_PROVIDER_CLASSES: Mapping[str, type[_HttpProvider]] = {"OPENAI": OpenAiResponsesProvider, "ANTHROPIC": AnthropicMessagesProvider}


# OpenAI 모델 목록에는 capability 필드가 없어서 텍스트 생성 모델을
# 이름으로 알아본다: GPT와 o 시리즈, audio/image/embedding 등은 뺀다.
_TEXT_MODEL = re.compile(r"^(gpt-|o\d)")
_NON_TEXT_MODEL_PARTS = (
    "embedding", "tts", "whisper", "dall-e", "image", "audio", "realtime", "transcribe",
    "moderation", "search", "computer-use", "instruct", "codex",
)
MAX_LISTED_MODELS = 100


def is_text_generation_model(model_id: str) -> bool:
    lowered = model_id.lower()
    return bool(_TEXT_MODEL.match(lowered)) and not any(part in lowered for part in _NON_TEXT_MODEL_PARTS)


def is_text_model_of(provider: str, model_id: str) -> bool:
    """provider 모델 목록에서 텍스트 생성 모델을 이름으로 알아본다(Anthropic 목록은 Claude 모델만 담는다)."""
    if provider == "ANTHROPIC":
        return model_id.lower().startswith("claude-")
    return is_text_generation_model(model_id)


def verify_llm_payload(payload: Mapping[str, Any], transport: Transport | None = None) -> Mapping[str, Any]:
    """모델 목록 호출(Anthropic은 쪽마다 한 번)로 키를 확인하고, 쓸 수 있는 텍스트 모델을 돌려준다.
    ``provider``가 없는 예전 요청은 OpenAI다.

    AIDA가 검증한 모델이 AIDA 순서로 먼저 오고 ``verified``로 표시된다.
    ``offeredModels``(AIDA가 설정에 내놓는 모델, desktop이 보냄)가 있으면 그 안에 있는 것만 그 순서로 뒤따른다 —
    옛 세대·미리보기·날짜 스냅샷은 빠진다. 목록 자르기(``MAX_LISTED_MODELS``) 전에 거른다.
    없으면(예전 요청) 나머지 텍스트 모델이 알파벳 순으로 뒤따른다.
    """
    if not isinstance(payload, Mapping):
        raise LlmError(LlmErrorKind.NOT_CONFIGURED)
    verified = payload.get("verifiedModels")
    if not isinstance(verified, list) or not all(isinstance(item, str) and _MODEL_ID.fullmatch(item) for item in verified):
        raise AnalysisError("verifiedModels must be a list of model IDs.")
    offered = payload.get("offeredModels")
    if offered is not None and (not isinstance(offered, list) or not all(isinstance(item, str) and _MODEL_ID.fullmatch(item) for item in offered)):
        raise AnalysisError("offeredModels must be a list of model IDs.")
    # 목록 조회에서는 모델이 상관없다. 유효한 ID면 adapter 검증을 통과한다.
    request = {**payload, "provider": payload.get("provider", "OPENAI")}
    provider = llm_provider_from_payload({**request, "model": verified[0] if verified else "verification"}, transport=transport)
    assert isinstance(provider, (OpenAiResponsesProvider, AnthropicMessagesProvider))
    if isinstance(provider, ChatGptPlanProvider):
        # 플랜 목록은 OpenAI가 이 앱에 내놓는 모델만 서버 순서로 담는다: AIDA 허용 목록으로 거르지 않는다.
        listed = [model for model in provider.list_models() if _MODEL_ID.fullmatch(model)]
        available = set(listed)
        rest = listed
    else:
        available = {model for model in provider.list_models() if _MODEL_ID.fullmatch(model) and is_text_model_of(provider.provider_name, model)}
        rest = [model for model in offered if model in available] if offered is not None else sorted(available)
    ordered = [model for model in verified if model in available] + [model for model in rest if model not in verified]
    return {
        "verified": True,
        "models": [{"id": model, "verified": model in verified} for model in ordered[:MAX_LISTED_MODELS]],
    }
