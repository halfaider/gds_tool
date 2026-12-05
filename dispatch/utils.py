"""Dispatch 전반에서 공유하는 일반 유틸리티."""

from typing import Any


MAX_LOG_TEXT_BYTES = 65536  # UTF-8 바이트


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


def truncate_text(text: Any, max_bytes: int = MAX_LOG_TEXT_BYTES) -> str:
    """UTF-8 바이트 한도를 기준으로 문자열을 자른다."""
    if text is None:
        return ''
    raw = str(text).encode('utf-8', errors='replace')
    if len(raw) <= max_bytes:
        return raw.decode('utf-8', errors='replace')
    suffix = '\n...[truncated]'
    content_limit = max(0, max_bytes - len(suffix.encode('utf-8')))
    truncated = raw[:content_limit].decode('utf-8', errors='ignore')
    return truncated + suffix
