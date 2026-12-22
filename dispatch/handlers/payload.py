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


def parse_positive_integer_id_list(
    value: Any,
    *,
    label: str,
    limit: int = 100,
    allow_empty: bool = True,
) -> list[int]:
    """양의 정수 ID 배열을 엄격하게 검증하며 문자열을 순회 가능한 배열로 취급하지 않는다."""
    if value is None and allow_empty:
        return []
    if not isinstance(value, list):
        raise ValueError(f'{label}는 정수 ID 배열이어야 합니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.
    if len(value) > limit:
        raise ValueError(f'{label}은 최대 {limit}개까지 입력할 수 있습니다.')
    if not allow_empty and not value:
        raise ValueError(f'{label}을 하나 이상 입력하세요.')

    result = []
    seen = set()
    for raw_id in value:
        parsed = parse_integer(raw_id)
        if parsed is None or parsed <= 0:
            raise ValueError(f'{label}에는 양의 정수 ID만 입력할 수 있습니다.')
        if parsed in seen:
            raise ValueError(f'{label}에 중복 ID가 있습니다.')
        seen.add(parsed)
        result.append(parsed)
    return result


def parse_boolean(value: Any, *, label: str, default: bool = False) -> bool:
    """API 입력의 불리언을 명시적인 참·거짓 값으로만 변환한다."""
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {'true', '1', 'yes', 'on'}:
            return True
        if normalized in {'false', '0', 'no', 'off'}:
            return False
    raise ValueError(f'{label}은 true 또는 false여야 합니다.')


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
        raise ValueError(f'{label}는 JSON 객체여야 합니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.
    return value
