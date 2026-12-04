"""Dispatch 명령 입력의 JSON 객체 파싱을 공통 처리한다."""

import json
from typing import Any


def parse_json_object(value: Any, *, label: str) -> dict[str, Any]:
    """선택적 JSON 입력을 객체로 파싱하고 사용자 입력 오류를 구분한다."""
    if value is None:
        return {}
    if isinstance(value, str):
        if not value.strip():
            return {}
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f'{label}의 JSON 문법이 올바르지 않습니다.'
            ) from exc

    if not isinstance(value, dict):
        raise ValueError(f'{label}는 JSON 객체여야 합니다.')
    return value
