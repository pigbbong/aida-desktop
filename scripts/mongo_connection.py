"""MongoDB 연결: 저장해도 되는 설정의 검증과 읽기용 클라이언트.

비밀번호는 연결 설정(저장되는 값)에 넣지 않는다. 데스크톱이 Windows 자격 증명 관리자에서 꺼내 요청마다 따로 준다."""

from __future__ import annotations

import datetime
import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from analysis_models import AnalysisError
from mongo_errors import QUERY_TIMEOUT_SECONDS, classified_error

PROVIDER = "MONGODB"
ENGINE = "mongodb"
# 연결·서버 선택 한도(밀리초). 닿지 않는 서버를 오래 기다리지 않는다.
CONNECT_TIMEOUT_MS = 8_000
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_HOST = re.compile(r"^[A-Za-z0-9._\-\[\]:]+$")
_MAX_CA_CERTIFICATE_BYTES = 1024 * 1024


class MongoConnectionMode(str, Enum):
    """``STANDARD``: 호스트와 포트. ``SRV``: DNS SRV 주소(``mongodb+srv://``, Atlas 등)."""

    STANDARD = "STANDARD"
    SRV = "SRV"


# TLS 모드: 끔, 켬(인증서 검증), 켬(인증서 검증 생략: 자체 서명한 내부 서버를 명시적으로 고른 경우).
TLS_MODES = ("DISABLED", "REQUIRED", "TRUST_SERVER_CERTIFICATE")


@dataclass(frozen=True)
class MongoConfig:
    """저장해도 안전한 연결 설정(비밀번호 없음). 사용자 이름이 비면 인증 없이 연결한다."""

    mode: MongoConnectionMode
    host: str
    port: int | None
    database: str
    username: str
    auth_source: str
    tls_mode: str
    ca_certificate_path: str | None = None


def validate_mongo_config(value: Any) -> MongoConfig:
    """데스크톱이 보낸 연결 설정(``connection``)을 검증한다. 비밀은 받지 않는다."""
    if not isinstance(value, Mapping):
        raise AnalysisError("MongoDB connection settings must be an object.")
    allowed = {"mode", "host", "port", "database", "username", "authSource", "tlsMode", "caCertificatePath"}
    if not {"mode", "host", "database", "tlsMode"} <= set(value) <= allowed:
        raise AnalysisError("MongoDB settings contain missing or unsupported fields.")
    try:
        mode = MongoConnectionMode(str(value.get("mode")))
    except ValueError as error:
        raise AnalysisError("MongoDB connection mode must be STANDARD or SRV.") from error
    host = _text(value, "host", 255, required=True)
    if not _HOST.match(host):
        raise AnalysisError("MongoDB host may contain letters, digits, dots, hyphens and brackets only.")
    port = value.get("port")
    if mode == MongoConnectionMode.STANDARD:
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise AnalysisError("MongoDB port must be an integer from 1 to 65535.")
        if ":" in host.strip("[]") and not host.startswith("["):
            raise AnalysisError("Give the MongoDB port in its own field, not in the host.")
    elif port is not None:
        raise AnalysisError("An SRV address has no port; the DNS record gives it.")
    database = _text(value, "database", 63, required=True)
    if any(character in database for character in '/\\. "$*<>:|?'):
        raise AnalysisError("The MongoDB database name contains a character MongoDB does not allow.")
    username = _text(value, "username", 255)
    auth_source = _text(value, "authSource", 63) or ("admin" if username else "")
    tls_mode = value.get("tlsMode")
    if tls_mode not in TLS_MODES:
        raise AnalysisError("MongoDB TLS mode must be DISABLED, REQUIRED or TRUST_SERVER_CERTIFICATE.")
    if mode == MongoConnectionMode.SRV and tls_mode == "DISABLED":
        raise AnalysisError("An SRV address (mongodb+srv) always uses TLS; choose REQUIRED.")
    ca_certificate_path = value.get("caCertificatePath")
    if ca_certificate_path is not None:
        ca_certificate_path = _validated_ca_certificate(ca_certificate_path)
    return MongoConfig(mode, host, port if mode == MongoConnectionMode.STANDARD else None, database, username,
                       auth_source, str(tls_mode), ca_certificate_path)


def config_payload(config: MongoConfig) -> dict[str, Any]:
    """검증한 설정의 wire 모양(저장·재전송용, 비밀 없음)."""
    payload: dict[str, Any] = {"mode": config.mode.value, "host": config.host, "database": config.database,
                               "username": config.username, "authSource": config.auth_source, "tlsMode": config.tls_mode}
    if config.port is not None:
        payload["port"] = config.port
    if config.ca_certificate_path:
        payload["caCertificatePath"] = config.ca_certificate_path
    return payload


def connection_from_payload(payload: Mapping[str, Any]) -> tuple[MongoConfig, str]:
    """요청의 ``provider``·``connection``·``password``. 비밀번호는 사용자 이름이 있을 때만 쓴다."""
    if not isinstance(payload, Mapping):
        raise AnalysisError("MongoDB request must be an object.")
    if str(payload.get("provider", "")).upper() != PROVIDER:
        raise AnalysisError("The NoSQL provider must be MongoDB.")
    config = validate_mongo_config(payload.get("connection"))
    password = payload.get("password", "")
    if not isinstance(password, str) or len(password) > 4096:
        raise AnalysisError("MongoDB password must be text of at most 4096 characters.")
    return config, password


def open_client(config: MongoConfig, password: str, timeout_ms: int = CONNECT_TIMEOUT_MS) -> Any:
    """읽기용 MongoClient. 시간대가 있는 날짜(UTC)를 돌려받고, 가능하면 보조 서버에서 읽는다(운영 서버 부하를 줄인다)."""
    try:
        from pymongo import MongoClient
    except ImportError as error:  # pragma: no cover - 패키징 누락
        raise AnalysisError("The MongoDB driver is missing from this AIDA build.") from error
    options: dict[str, Any] = {
        "serverSelectionTimeoutMS": timeout_ms,
        "connectTimeoutMS": timeout_ms,
        "socketTimeoutMS": int(QUERY_TIMEOUT_SECONDS * 1000) + 10_000,
        "appname": "AIDA",
        "tz_aware": True,
        "tzinfo": datetime.timezone.utc,
        "readPreference": "secondaryPreferred",
        "retryWrites": False,
        "maxPoolSize": 4,
        "uuidRepresentation": "standard",
    }
    if config.username:
        options.update({"username": config.username, "password": password, "authSource": config.auth_source or "admin"})
    if config.tls_mode != "DISABLED":
        options["tls"] = True
        if config.tls_mode == "TRUST_SERVER_CERTIFICATE":
            options["tlsAllowInvalidCertificates"] = True
        if config.ca_certificate_path:
            options["tlsCAFile"] = config.ca_certificate_path
    else:
        options["tls"] = False
    try:
        if config.mode == MongoConnectionMode.SRV:
            # SRV 주소는 만들 때 DNS를 읽는다: 찾지 못하면 여기서 실패한다.
            return MongoClient(f"mongodb+srv://{config.host}/", **options)
        return MongoClient(host=config.host.strip("[]"), port=config.port, **options)
    except Exception as error:  # noqa: BLE001 - 드라이버 오류는 분류해 알린다
        raise classified_error(error) from None


def _text(value: Mapping[str, Any], key: str, max_length: int, required: bool = False) -> str:
    text = value.get(key, "")
    if text is None:
        text = ""
    if not isinstance(text, str) or len(text) > max_length or _CONTROL.search(text):
        raise AnalysisError(f"MongoDB {key} must be text of at most {max_length} characters.")
    text = text.strip()
    if required and not text:
        raise AnalysisError(f"MongoDB {key} is required.")
    # 주소 부분에 연결 문자열의 구분 문자가 있으면 다른 서버나 옵션을 가리킬 수 있다(사용자 이름의 @는 허용한다).
    if key in {"host", "authSource"} and any(character in text for character in "@/?#,"):
        raise AnalysisError(f"MongoDB {key} contains a character used in connection strings.")
    return text


def _validated_ca_certificate(value: Any) -> str:
    """절대 경로로 주어진, 존재하는 작은 PEM 인증서 파일만 받는다."""
    if not isinstance(value, str) or not value or len(value) > 1024 or _CONTROL.search(value) or not os.path.isabs(value):
        raise AnalysisError("The CA certificate file must be an absolute file path.")
    try:
        if not os.path.isfile(value) or os.path.getsize(value) > _MAX_CA_CERTIFICATE_BYTES:
            raise AnalysisError("The CA certificate file was not found or is larger than 1 MB.")
        with open(value, "rb") as handle:
            is_pem = b"-----BEGIN CERTIFICATE-----" in handle.read(_MAX_CA_CERTIFICATE_BYTES)
    except OSError as error:
        raise AnalysisError("The CA certificate file could not be read.") from error
    if not is_pem:
        raise AnalysisError("The CA certificate file must be a PEM certificate (.crt or .pem).")
    return value
