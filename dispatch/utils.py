"""Dispatch 전반에서 공유하는 일반 유틸리티."""

import json
from typing import Any

MAX_LOG_TEXT_BYTES = 65536  # UTF-8 바이트


def _format_log_value(value: Any) -> str:
    """로그 필드의 값을 공백·유니코드에 안전한 문자열로 직렬화한다."""
    if value is None:
        return 'none'
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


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


def format_dispatch_log_context(destination: dict[str, Any]) -> str:
    """Dispatcher 로그에 사용할 실행·Destination·프로필 식별 정보를 구성한다."""
    runtime_context = destination.get('_dispatch_log_context') or {}
    job_ids = list(dict.fromkeys(
        value for value in runtime_context.get('job_ids', [])
        if value is not None
    ))
    item_ids = list(dict.fromkeys(
        value for value in runtime_context.get('fp_item_ids', [])
        if value is not None
    ))

    fields = [
        f'group_id={_format_log_value(destination.get("group_id"))}',
        (
            f'job_ids={_format_log_value(job_ids)}'
            if runtime_context.get('batch')
            else f'job_id={_format_log_value(job_ids[0] if job_ids else None)}'
        ),
        f'destination_id={_format_log_value(destination.get("id"))}',
        f'destination_name={_format_log_value(destination.get("name") or "")}',
        f'operation={_format_log_value(destination.get("operation"))}',
        f'profile_id={_format_log_value(destination.get("profile_id"))}',
        f'profile_name={_format_log_value(destination.get("profile_name") or "")}',
        (
            f'fp_item_ids={_format_log_value(item_ids)}'
            if runtime_context.get('batch')
            else f'fp_item_id={_format_log_value(item_ids[0] if item_ids else None)}'
        ),
    ]
    return ' '.join(fields)


def format_operation_completion_context(
    destination: dict[str, Any],
    job_id: int | None,
    fp_item_id: int | None,
) -> str:
    """Operation 완료 로그의 식별 정보를 넓은 범위부터 구성한다."""
    fields = [
        f'group_id={_format_log_value(destination.get("group_id"))}',
        f'fp_item_id={_format_log_value(fp_item_id)}',
        f'job_id={_format_log_value(job_id)}',
        f'destination_id={_format_log_value(destination.get("id"))}',
        f'operation={_format_log_value(destination.get("operation"))}',
    ]
    return ' '.join(fields)
