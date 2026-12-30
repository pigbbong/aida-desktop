"""Google Cloud 자격 증명과 HTTP 경계(BigQuery·GCS가 함께 쓴다).

자격 증명은 두 가지다.
- ``SERVICE_ACCOUNT_KEY``: 데스크톱이 Windows 자격 증명 관리자에서 꺼내 한 번 넘겨 주는 서비스 계정 키(JSON).
  읽기 전용 범위(``cloud-platform.read-only``, ``devstorage.read_only``)만 요청한다.
- ``LOCAL_GCLOUD_LOGIN``: 이 PC의 gcloud 로그인(``gcloud auth application-default login``)이 남긴 파일을 그 자리에서
  읽는다. 사용자 계정 토큰의 범위는 로그인할 때 정해져 AIDA가 좁힐 수 없다. 그래서 읽기 전용은 질의 검사와
  실행 전 dry run(``bigquery_source``)이 지킨다.

메타데이터 서버나 환경 변수의 다른 자격 증명으로 자동 전환하지 않는다(인증 방식 사이 자동 전환 금지).
비밀(키, 토큰)은 결과·오류·로그에 넣지 않는다.

``AIDA_GOOGLE_API_ENDPOINT``는 로컬 대역(시험·데모용 BigQuery/GCS 흉내 서버) 주소다. loopback ``http`` 주소만 받고,
그때는 토큰 교환도 그 대역으로만 보낸다.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit

from analysis_models import AnalysisError, SourceConnectionError, UnsupportedAnalysisError

GOOGLE_API_ROOT = "https://www.googleapis.com"
BIGQUERY_API_ROOT = "https://bigquery.googleapis.com"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
# 읽기 전용 범위만(BigQuery 질의·목록은 cloud-platform.read-only로 된다: BigQuery API discovery 문서 기준).
READ_ONLY_SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform.read-only",
    "https://www.googleapis.com/auth/devstorage.read_only",
)
# 서비스 계정 키(데스크톱이 필요한 필드만 남긴 것)와 gcloud 로그인 파일의 크기 상한.
MAX_CREDENTIAL_BYTES = 64 * 1024
CONNECT_TIMEOUT_SECONDS = 10.0
# 연결을 만들지 못했을 때 다시 시도하는 횟수(예전 urllib3 Retry(connect=2)와 같다).
CONNECT_RETRIES = 2
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class CloudCredentialKind(str, Enum):
    SERVICE_ACCOUNT_KEY = "SERVICE_ACCOUNT_KEY"
    LOCAL_GCLOUD_LOGIN = "LOCAL_GCLOUD_LOGIN"


def credential_kind(value: Any) -> CloudCredentialKind:
    try:
        return CloudCredentialKind(str(value).strip().upper())
    except ValueError as error:
        raise AnalysisError("The Google Cloud sign-in method must be a service account key or this PC's gcloud login.") from error


def emulator_endpoint() -> str | None:
    """로컬 대역 주소(``http://127.0.0.1:port``) 또는 None. loopback이 아닌 주소는 받지 않는다."""
    value = os.environ.get("AIDA_GOOGLE_API_ENDPOINT", "").strip().rstrip("/")
    if not value:
        return None
    parts = urlsplit(value)
    if parts.scheme != "http" or parts.hostname not in _LOOPBACK or parts.path not in ("", "/") or parts.query:
        raise AnalysisError("AIDA_GOOGLE_API_ENDPOINT must be a loopback http address.")
    return value


def bigquery_root() -> str:
    return emulator_endpoint() or BIGQUERY_API_ROOT


def storage_root() -> str:
    return emulator_endpoint() or GOOGLE_API_ROOT


def local_login_path() -> str:
    """gcloud가 application default 로그인을 두는 파일(``CLOUDSDK_CONFIG``가 있으면 그 폴더)."""
    configured = os.environ.get("CLOUDSDK_CONFIG", "").strip()
    folder = configured or os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "gcloud")
    return os.path.join(folder, "application_default_credentials.json")


def local_login_available() -> bool:
    """이 PC에 쓸 수 있는 gcloud 로그인 파일이 있는지(파일 형식만 본다, 네트워크 없음)."""
    try:
        return _local_login_info()["type"] in {"authorized_user", "service_account"}
    except AnalysisError:
        return False


def _local_login_info() -> Mapping[str, Any]:
    path = local_login_path()
    if not os.path.isfile(path) or os.path.getsize(path) > MAX_CREDENTIAL_BYTES:
        raise AnalysisError("This PC has no gcloud login. Run 'gcloud auth application-default login' first.")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            info = json.load(handle)
    except (OSError, ValueError) as error:
        raise AnalysisError("This PC's gcloud login file could not be read.") from error
    if not isinstance(info, Mapping) or not isinstance(info.get("type"), str):
        raise AnalysisError("This PC's gcloud login file is not a supported sign-in.")
    return info


def _service_account_info(value: Any) -> dict[str, Any]:
    """서비스 계정 키에서 인증에 필요한 필드만 검사해 남긴다. 토큰 주소는 Google 것(대역 실행 중이면 loopback도)만."""
    if not isinstance(value, Mapping) or value.get("type") != "service_account":
        raise AnalysisError("The key is not a Google Cloud service account key (JSON).")
    info: dict[str, Any] = {"type": "service_account"}
    for key in ("client_email", "private_key", "private_key_id", "client_id", "project_id"):
        item = value.get(key)
        if item is not None and not isinstance(item, str):
            raise AnalysisError("The service account key has an invalid field.")
        if item:
            info[key] = item
    if not info.get("client_email") or "-----BEGIN" not in str(info.get("private_key", "")):
        raise AnalysisError("The service account key is missing its account or private key.")
    token_uri = value.get("token_uri")
    info["token_uri"] = GOOGLE_TOKEN_URI
    if isinstance(token_uri, str) and emulator_endpoint() and urlsplit(token_uri).hostname in _LOOPBACK:
        info["token_uri"] = token_uri
    return info


def service_account_email(secret: str) -> str:
    return str(_service_account_info(_secret_json(secret))["client_email"])


def _secret_json(secret: str) -> Any:
    if not isinstance(secret, str) or not secret or len(secret.encode("utf-8")) > MAX_CREDENTIAL_BYTES:
        raise AnalysisError("The service account key is missing or too large.")
    try:
        return json.loads(secret)
    except ValueError as error:
        raise AnalysisError("The service account key is not valid JSON.") from error


def load_credentials(kind: CloudCredentialKind, secret: str | None) -> Any:
    """``kind``의 google-auth 자격 증명. 아직 토큰은 받지 않는다(``GoogleSession``이 필요할 때 받는다)."""
    try:
        from google.oauth2 import credentials as user_credentials
        from google.oauth2 import service_account
    except ImportError as error:
        raise UnsupportedAnalysisError("The packaged sidecar does not include Google Cloud support.") from error

    try:
        if kind == CloudCredentialKind.SERVICE_ACCOUNT_KEY:
            info = _service_account_info(_secret_json(secret or ""))
            return service_account.Credentials.from_service_account_info(info, scopes=READ_ONLY_SCOPES)
        info = _local_login_info()
        if info["type"] == "service_account":
            return service_account.Credentials.from_service_account_info(_service_account_info(info), scopes=READ_ONLY_SCOPES)
        if info["type"] != "authorized_user":
            raise AnalysisError("This PC's gcloud login is not a user or service account sign-in that AIDA supports.")
        if not all(isinstance(info.get(key), str) and info.get(key) for key in ("client_id", "client_secret", "refresh_token")):
            raise AnalysisError("This PC's gcloud login file is incomplete. Run 'gcloud auth application-default login' again.")
        token_uri = GOOGLE_TOKEN_URI
        if emulator_endpoint() and isinstance(info.get("token_uri"), str) and urlsplit(info["token_uri"]).hostname in _LOOPBACK:
            token_uri = info["token_uri"]
        return user_credentials.Credentials(
            token=None, refresh_token=info["refresh_token"], token_uri=token_uri, client_id=info["client_id"],
            client_secret=info["client_secret"], quota_project_id=info.get("quota_project_id") or None,
        )
    except AnalysisError:
        raise
    except (ValueError, KeyError) as error:
        # 키 형식 오류(예: 읽을 수 없는 private key). 원문에는 키 조각이 들어갈 수 있어 옮기지 않는다.
        raise AnalysisError("The Google Cloud credentials could not be read.") from error


class GoogleApiError(Exception):
    """Google API가 돌려준 오류. ``message``는 Google의 설명(자격 증명은 담기지 않는다)."""

    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.message = message


@dataclass
class GoogleSession:
    """자격 증명 하나로 Google REST API를 부르는 작은 client. 토큰은 만료 전에 다시 받는다."""

    credentials: Any
    http: Any = None

    def __post_init__(self) -> None:
        import urllib3

        if self.http is None:
            # 재시도는 ``request``가 남은 시간 안에서 직접 한다(urllib3 재시도는 시도마다 시간 한도를 새로 준다).
            self.http = urllib3.PoolManager(retries=False)

    def access_token(self, deadline: float | None = None) -> str:
        """유효한 access token. ``deadline``(time.monotonic 기준)이 있으면 토큰 갱신도 그 안에서 끝나야 한다."""
        import google.auth.exceptions
        from google.auth.transport.urllib3 import Request

        if not self.credentials.valid:
            base = Request(self.http)

            def bounded(*args: Any, **kwargs: Any) -> Any:
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise google.auth.exceptions.TransportError("time limit")
                    kwargs["timeout"] = min(float(kwargs.get("timeout") or left), left)
                return base(*args, **kwargs)

            try:
                self.credentials.refresh(bounded)
            except google.auth.exceptions.RefreshError as error:
                raise SourceConnectionError(_refresh_message(error)) from error
            except google.auth.exceptions.TransportError as error:
                raise SourceConnectionError("Google Cloud could not be reached to sign in. Check the network connection.") from error
        return str(self.credentials.token)

    def request(self, method: str, url: str, *, body: Mapping[str, Any] | None = None,
                query: Mapping[str, Any] | None = None, timeout: float = 30.0, raw: bool = False) -> Any:
        """JSON 응답(``raw``면 bytes). HTTP 오류는 ``GoogleApiError``, 연결 실패·시간 초과는 ``SourceConnectionError``.
        ``timeout``(초)은 이 호출 전체(토큰 갱신, 연결, 연결 재시도, 응답 읽기)의 한도다."""
        import urllib3

        deadline = time.monotonic() + max(0.001, float(timeout))
        if query:
            url = f"{url}?{urlencode({key: value for key, value in query.items() if value is not None})}"
        headers = {"Authorization": f"Bearer {self.access_token(deadline)}", "Accept": "application/json"}
        encoded = None
        if body is not None:
            encoded = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        failures = 0
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise SourceConnectionError("Google Cloud did not answer within the time limit.")
            try:
                response = self.http.request(method, url, body=encoded, headers=headers, retries=False,
                                             timeout=urllib3.Timeout(total=left, connect=min(CONNECT_TIMEOUT_SECONDS, left)))
                break
            except (urllib3.exceptions.NewConnectionError, urllib3.exceptions.ConnectTimeoutError) as error:
                # 연결을 만들지 못한 경우만 남은 시간 안에서 다시 시도한다(보낸 요청은 다시 보내지 않는다).
                failures += 1
                if failures > CONNECT_RETRIES:
                    raise SourceConnectionError("Google Cloud could not be reached. Check the network connection.") from error
            except urllib3.exceptions.HTTPError as error:
                raise SourceConnectionError("Google Cloud could not be reached. Check the network connection.") from error
        if response.status >= 400:
            raise _api_error(response.status, response.data)
        if raw:
            return response.data
        try:
            return json.loads(response.data or b"{}")
        except ValueError as error:
            raise AnalysisError("Google Cloud returned an unreadable response.") from error


def _api_error(status: int, data: bytes) -> GoogleApiError:
    reason, message = "", f"HTTP {status}"
    try:
        error = json.loads(data or b"{}").get("error", {})
        if isinstance(error, Mapping):
            message = str(error.get("message") or message)
            details = error.get("errors")
            if isinstance(details, list) and details and isinstance(details[0], Mapping):
                reason = str(details[0].get("reason") or "")
            reason = reason or str(error.get("status") or "")
    except (ValueError, AttributeError):
        pass
    return GoogleApiError(status, reason, _without_secrets(message)[:500])


def _without_secrets(text: str) -> str:
    return re.sub(r"(?i)(access_token|refresh_token|assertion|private_key)=\S+", r"\1=***", text)


def _refresh_message(error: Exception) -> str:
    text = str(error.args[0] if error.args else error)
    if "invalid_grant" in text:
        return "Google Cloud did not accept the sign-in: the key or login has expired or was revoked. Sign in again or use a new key."
    return "Google Cloud did not accept the sign-in. Check the key or sign in again."


def access_message(error: GoogleApiError, what: str) -> str:
    """권한·인증 거부를 사용자에게 보이는 문장으로(``what``: 무엇을 하려 했는지)."""
    if error.status == 401:
        return f"Google Cloud did not accept the sign-in while {what}. Sign in again or use a new key."
    if error.status == 403:
        return f"The Google account has no permission for {what}. {error.message}"
    if error.status == 404:
        return f"Google Cloud could not find {what}. {error.message}"
    return f"Google Cloud refused {what}: {error.message}"


def account_email(session: GoogleSession) -> str | None:
    """연결한 계정의 이메일(보여 주기용). 서비스 계정은 키에서, gcloud 사용자 로그인은 tokeninfo에서. 모르면 None."""
    credentials = session.credentials
    email = getattr(credentials, "service_account_email", None)
    if isinstance(email, str) and "@" in email:
        return email
    try:
        info = session.request("GET", f"{emulator_endpoint() or 'https://oauth2.googleapis.com'}/tokeninfo",
                               query={"access_token": session.access_token()}, timeout=10)
    except (GoogleApiError, AnalysisError):
        return None
    email = info.get("email") if isinstance(info, Mapping) else None
    return email if isinstance(email, str) and "@" in email else None


def deadline_after(seconds: float) -> float:
    return time.monotonic() + seconds
