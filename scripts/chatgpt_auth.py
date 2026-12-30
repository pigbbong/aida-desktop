"""Sign in with ChatGPT(OAuth 2.0 authorization code + PKCE)의 HTTP 부분.

desktop(Rust)이 loopback callback을 받고 token을 보관한다. 이 모듈은 실행 한 번에 한 가지 일만 한다:
로그인 주소 만들기, code를 token으로 바꾸기, refresh token으로 새 access token 받기, refresh token 폐기.
token·code·verifier는 결과로만 돌려주고 오류 문장, 로그에 넣지 않는다. 서버의 오류 설명 문장도 되풀이하지 않는다.
id_token은 token endpoint에서 TLS로 직접 받으므로 서명 대신 iss·aud·exp·nonce·sub를 검사한다(OIDC Core 3.1.3.7).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import re
import secrets
import time
from typing import Any, Mapping
import urllib.parse

from analysis_models import AnalysisError
from llm_provider import LlmError, MAX_RESPONSE_BYTES, Transport, urllib_transport

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = f"{ISSUER}/api/accounts/authorize"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
REVOKE_URL = f"{ISSUER}/api/accounts/oauth/revoke"
RESOURCE = "https://api.openai.com/v1"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
# 처음 로그인할 때 쓰는 client id. 로그인이 끝나면 OpenAI가 이 앱 설치에 고유 client id를 준다.
DYNAMIC_CLIENT_ID = "dynamic_agent_client"
AGENT_NAME = "AIDA"
TIMEOUT_SECONDS = 30.0
# id_token 만료 검사의 시계 오차 허용(초).
CLOCK_SKEW_SECONDS = 120

_REDIRECT_URI = re.compile(r"^http://127\.0\.0\.1:([0-9]{1,5})/auth/callback$")
_HOST_ID = re.compile(r"^urn:uuid:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
_LOGIN_HINT = re.compile(r"^[^\x00-\x20\x7f]{3,254}$")
_TOKEN = re.compile(r"^[\x21-\x7e]{20,8192}$")
_CODE = re.compile(r"^[\x21-\x7e]{1,2048}$")
_VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_SUBJECT = re.compile(r"^[\x21-\x7e]{1,255}$")
_ERROR_CODE = re.compile(r"^[a-z0-9_]{1,80}$")

# 다시 로그인해야만 풀리는 refresh 실패 코드. 그 밖의 실패(네트워크, 5xx)는 저장된 로그인을 지우지 않는다.
SIGN_IN_AGAIN_CODES = frozenset({
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
})


class ChatGptSignInError(AnalysisError):
    """사용자에게 보여도 되는 로그인 실패. 서버 문장·token을 담지 않는다."""


_SIGN_IN_FAILED = "ChatGPT sign-in could not be completed. Sign in with ChatGPT again."
_SCOPE_MISSING = "ChatGPT sign-in did not allow AIDA to use the ChatGPT plan. Sign in again and allow access."
_UNREACHABLE = "ChatGPT sign-in could not reach OpenAI. Check the network and try again."


@dataclass(frozen=True)
class _Tokens:
    access_token: str
    refresh_token: str | None
    expires_in: int
    id_claims: Mapping[str, Any] | None
    scopes: tuple[str, ...]


def _base64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _text(payload: Mapping[str, Any], key: str, pattern: re.Pattern[str], *, optional: bool = False) -> str | None:
    """요청 필드 검사. 실패 문장에는 필드 이름만 넣는다(값은 넣지 않는다)."""
    value = payload.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise AnalysisError(f"{key} is missing or invalid.")
    return value


def _redirect_uri(payload: Mapping[str, Any]) -> str:
    uri = _text(payload, "redirectUri", _REDIRECT_URI)
    assert uri is not None
    port = int(_REDIRECT_URI.fullmatch(uri).group(1))  # type: ignore[union-attr]
    if not 1 <= port <= 65535:
        raise AnalysisError("redirectUri is missing or invalid.")
    return uri


def _issued_client_id(payload: Mapping[str, Any]) -> str:
    client_id = _text(payload, "clientId", _CLIENT_ID)
    if client_id == DYNAMIC_CLIENT_ID:
        raise AnalysisError("clientId is missing or invalid.")
    assert client_id is not None
    return client_id


def sign_in_start_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """로그인 주소와 이번 로그인의 PKCE verifier·state·nonce(네트워크 없음).

    저장된 client id가 없으면 처음 등록(``dynamic_agent_client`` + 앱 이름)으로 연다.
    """
    if not isinstance(payload, Mapping):
        raise AnalysisError("The sign-in request must be an object.")
    redirect_uri = _redirect_uri(payload)
    host_id = _text(payload, "hostId", _HOST_ID)
    client_id = _text(payload, "clientId", _CLIENT_ID, optional=True) or DYNAMIC_CLIENT_ID
    login_hint = _text(payload, "loginHint", _LOGIN_HINT, optional=True)
    verifier = _base64url(secrets.token_bytes(32))
    state = _base64url(secrets.token_bytes(32))
    nonce = _base64url(secrets.token_bytes(32))
    query: dict[str, str] = {"client_id": client_id}
    if client_id == DYNAMIC_CLIENT_ID:
        query["agent_name_hint"] = AGENT_NAME
    assert host_id is not None
    query["ext_agent_host_id"] = host_id
    if login_hint and client_id != DYNAMIC_CLIENT_ID:
        query["login_hint"] = login_hint
    query.update({
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "resource": RESOURCE,
        "state": state,
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": _base64url(hashlib.sha256(verifier.encode("ascii")).digest()),
    })
    return {
        "authorizeUrl": f"{AUTHORIZE_URL}?{urllib.parse.urlencode(query, quote_via=urllib.parse.quote)}",
        "codeVerifier": verifier,
        "state": state,
        "nonce": nonce,
    }


def _post_form(url: str, fields: Mapping[str, str], transport: Transport) -> tuple[int, Mapping[str, Any]]:
    """form POST 한 번. 답은 JSON 객체로 읽고, 아니면 빈 객체(분류는 status로만 한다)."""
    body = urllib.parse.urlencode(fields).encode("ascii")
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    status, raw = transport("POST", url, headers, body, TIMEOUT_SECONDS)
    if len(raw) > MAX_RESPONSE_BYTES:
        return status, {}
    try:
        document = json.loads(raw) if raw else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        document = {}
    return status, document if isinstance(document, Mapping) else {}


def _error_code(document: Mapping[str, Any]) -> str:
    """OAuth 오류 코드(``{"error": "invalid_grant"}`` 또는 ``{"error": {"code": ...}}``). 설명 문장은 읽지 않는다."""
    error = document.get("error")
    if isinstance(error, Mapping):
        error = error.get("code")
    return error if isinstance(error, str) and _ERROR_CODE.fullmatch(error) else ""


def _claims(id_token: Any) -> Mapping[str, Any]:
    """id_token의 claims 부분(서명은 검사하지 않는다: 모듈 설명 참고)."""
    if not isinstance(id_token, str) or id_token.count(".") != 2 or len(id_token) > 16_384:
        raise ChatGptSignInError(_SIGN_IN_FAILED)
    part = id_token.split(".")[1]
    try:
        value = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (ValueError, UnicodeDecodeError):
        raise ChatGptSignInError(_SIGN_IN_FAILED) from None
    if not isinstance(value, Mapping):
        raise ChatGptSignInError(_SIGN_IN_FAILED)
    return value


def _check_claims(claims: Mapping[str, Any], client_id: str, nonce: str | None, now: float) -> None:
    """iss·aud·exp·sub, 로그인 때는 nonce까지. 하나라도 어긋나면 이 로그인을 쓰지 않는다."""
    issuer = claims.get("iss")
    audience = claims.get("aud")
    expires = claims.get("exp")
    audiences = audience if isinstance(audience, list) else [audience]
    valid = (
        isinstance(issuer, str) and issuer.rstrip("/") == ISSUER
        and client_id in audiences
        and isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires + CLOCK_SKEW_SECONDS > now
        and isinstance(claims.get("sub"), str) and bool(_SUBJECT.fullmatch(claims["sub"]))
        and (nonce is None or claims.get("nonce") == nonce)
    )
    if not valid:
        raise ChatGptSignInError(_SIGN_IN_FAILED)


def _tokens(document: Mapping[str, Any]) -> _Tokens:
    """token endpoint의 성공 답. access token 모양·bearer·플랜 scope를 검사한다."""
    access = document.get("access_token")
    refresh = document.get("refresh_token")
    token_type = document.get("token_type", "bearer")
    if not isinstance(access, str) or not _TOKEN.fullmatch(access):
        raise ChatGptSignInError(_SIGN_IN_FAILED)
    if refresh is not None and (not isinstance(refresh, str) or not _TOKEN.fullmatch(refresh)):
        raise ChatGptSignInError(_SIGN_IN_FAILED)
    if not isinstance(token_type, str) or token_type.lower() != "bearer":
        raise ChatGptSignInError(_SIGN_IN_FAILED)
    scope = document.get("scope")
    scopes = tuple(scope.split()) if isinstance(scope, str) else ()
    # 허락한 scope를 알려 주면 플랜 사용이 들어 있어야 한다(빠졌으면 이 로그인으로는 모델을 부를 수 없다).
    if isinstance(scope, str) and PLAN_SCOPE not in scopes:
        raise ChatGptSignInError(_SCOPE_MISSING)
    expires_in = document.get("expires_in")
    seconds = expires_in if isinstance(expires_in, int) and not isinstance(expires_in, bool) else 3600
    id_token = document.get("id_token")
    return _Tokens(access, refresh, max(60, min(seconds, 86_400)), _claims(id_token) if id_token is not None else None, scopes)


def sign_in_finish_payload(payload: Mapping[str, Any], transport: Transport | None = None,
                           clock: Any = time.time) -> Mapping[str, Any]:
    """callback으로 받은 code를 token으로 바꾼다. 로그인이므로 id_token과 refresh token이 있어야 한다."""
    if not isinstance(payload, Mapping):
        raise AnalysisError("The sign-in request must be an object.")
    client_id = _issued_client_id(payload)
    code = _text(payload, "code", _CODE)
    verifier = _text(payload, "codeVerifier", _VERIFIER)
    redirect_uri = _redirect_uri(payload)
    nonce = _text(payload, "nonce", _NONCE)
    assert code is not None and verifier is not None
    try:
        status, document = _post_form(TOKEN_URL, {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "resource": RESOURCE,
        }, transport or urllib_transport)
    except LlmError:
        raise ChatGptSignInError(_UNREACHABLE) from None
    if status >= 500:
        raise ChatGptSignInError(_UNREACHABLE)
    if not 200 <= status < 300:
        raise ChatGptSignInError(_SIGN_IN_FAILED)
    tokens = _tokens(document)
    if tokens.id_claims is None or tokens.refresh_token is None:
        raise ChatGptSignInError(_SIGN_IN_FAILED)
    _check_claims(tokens.id_claims, client_id, nonce, clock())
    email = tokens.id_claims.get("email")
    return {
        "accessToken": tokens.access_token,
        "refreshToken": tokens.refresh_token,
        "expiresIn": tokens.expires_in,
        "subject": tokens.id_claims["sub"],
        "email": email if isinstance(email, str) and _LOGIN_HINT.fullmatch(email) else None,
        "scopes": list(tokens.scopes),
    }


def refresh_payload(payload: Mapping[str, Any], transport: Transport | None = None, clock: Any = time.time) -> Mapping[str, Any]:
    """refresh token으로 새 access token을 받는다. 결과 ``outcome``으로 desktop이 할 일을 정한다.

    - ``REFRESHED``: 새 token(refresh token은 돌려 쓰기라 새 것이 오면 그것을 저장한다).
    - ``SIGN_IN_REQUIRED``: 다시 로그인해야 한다(저장된 refresh token을 지운다). ``clientRejected``면 client id도 버린다.
    - ``UNAVAILABLE``: 네트워크·서버 문제. 저장된 로그인은 그대로 둔다.
    """
    if not isinstance(payload, Mapping):
        raise AnalysisError("The refresh request must be an object.")
    client_id = _issued_client_id(payload)
    refresh_token = _text(payload, "refreshToken", _TOKEN)
    subject = _text(payload, "subject", _SUBJECT, optional=True)
    assert refresh_token is not None
    try:
        status, document = _post_form(TOKEN_URL, {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_token,
            "resource": RESOURCE,
        }, transport or urllib_transport)
    except LlmError:
        return {"outcome": "UNAVAILABLE"}
    if status >= 500 or status in {403, 408, 429}:
        return {"outcome": "UNAVAILABLE"}
    if not 200 <= status < 300:
        code = _error_code(document)
        if code == "invalid_client":
            return {"outcome": "SIGN_IN_REQUIRED", "clientRejected": True}
        if code in SIGN_IN_AGAIN_CODES or status in {400, 401}:
            return {"outcome": "SIGN_IN_REQUIRED", "clientRejected": False}
        return {"outcome": "UNAVAILABLE"}
    try:
        tokens = _tokens(document)
        if tokens.id_claims is not None:
            _check_claims(tokens.id_claims, client_id, None, clock())
            # 다른 계정의 token으로 바뀌었으면 쓰지 않는다.
            if subject is not None and tokens.id_claims["sub"] != subject:
                raise ChatGptSignInError(_SIGN_IN_FAILED)
    except ChatGptSignInError:
        return {"outcome": "SIGN_IN_REQUIRED", "clientRejected": False}
    return {
        "outcome": "REFRESHED",
        "accessToken": tokens.access_token,
        "refreshToken": tokens.refresh_token,
        "expiresIn": tokens.expires_in,
    }


def sign_out_payload(payload: Mapping[str, Any], transport: Transport | None = None) -> Mapping[str, Any]:
    """refresh token을 폐기한다(네트워크·5xx면 한 번 더). 실패해도 desktop은 이 PC의 로그인을 지운다."""
    if not isinstance(payload, Mapping):
        raise AnalysisError("The sign-out request must be an object.")
    client_id = _issued_client_id(payload)
    refresh_token = _text(payload, "refreshToken", _TOKEN)
    assert refresh_token is not None
    fields = {"token": refresh_token, "token_type_hint": "refresh_token", "client_id": client_id}
    for _ in range(2):
        try:
            status, _document = _post_form(REVOKE_URL, fields, transport or urllib_transport)
        except LlmError:
            continue
        if 200 <= status < 300:
            return {"revoked": True}
        if status < 500:
            return {"revoked": False}
    return {"revoked": False}
