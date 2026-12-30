"""모델에게 보내는 프롬프트 파일(`scripts/prompts/*.md`).

각 파일은 모델에게 보내는 텍스트 그대로이며 아무것도 잘라 내지 않는다. 코드가 가진 값
(한도, 연산 목록)은 `${name}` placeholder로 두고 여기서 채우므로, 프롬프트가 그것이 설명하는
상수와 어긋나지 않는다. 응답 schema와 검증은 코드에 남는다.
패키징된 sidecar는 이 폴더를 함께 묶는다(scripts/build-sidecar.ps1 참고).
"""

from __future__ import annotations

from pathlib import Path
from string import Template
import sys
from typing import Any

# 소스 checkout에서는 이 모듈 옆, 패키징됐을 때는 PyInstaller 압축 해제 폴더 아래.
PROMPTS_DIRECTORY = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "prompts"


def load_prompt(name: str, **values: Any) -> str:
    """`prompts/<name>.md`를 읽고 모든 `${placeholder}`를 채운다. 값이 빠지면 오류다."""
    if not name or not name.replace("_", "").isalnum():
        raise ValueError("Prompt names are letters, digits and underscores.")
    path = PROMPTS_DIRECTORY / f"{name}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise RuntimeError(f"Prompt file '{name}.md' is missing from the sidecar.") from error
    try:
        return Template(text).substitute({key: str(value) for key, value in values.items()})
    except (KeyError, ValueError) as error:
        raise RuntimeError(f"Prompt file '{name}.md' has a placeholder that code did not fill: {error}.") from error
