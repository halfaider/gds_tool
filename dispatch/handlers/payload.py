"""Dispatch 명령 입력의 JSON 객체 파싱을 공통 처리한다."""

import json
from typing import Any


def parse_integer(value: Any) -> int | None:
    """불리언과 소수부가 있는 실수를 제외하고 정수 값을 파싱한다."""
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return parsed


def parse_positive_integer_ids(
    value: Any, *, limit: int | None = None,
) -> list[int]:
    """리스트에서 양의 정수 ID를 입력 순서대로 중복 없이 추출한다."""
    if not isinstance(value, list) or (limit is not None and limit <= 0):
        return []

    result = []
    seen = set()
    for raw_id in value:
        parsed = parse_integer(raw_id)
        if parsed is None or parsed <= 0 or parsed in seen:
            continue
        seen.add(parsed)
        result.append(parsed)
        if limit is not None and len(result) >= limit:
            break
    return result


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
