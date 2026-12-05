"""Dispatch 전반에서 공유하는 일반 유틸리티."""

from typing import Any


def strip_wrapping_quotes(value: Any) -> str:
    """문자열 바깥의 짝이 맞는 따옴표 한 쌍을 제거한다."""
    normalized = str('' if value is None else value).strip()
    if (
        len(normalized) >= 2
        and normalized[0] in ('"', "'")
        and normalized[-1] == normalized[0]
    ):
        return normalized[1:-1].strip()
    return normalized
