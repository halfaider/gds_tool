"""Destination 입력 검증과 표준 설정 구성."""

import re
from typing import Any

from ..destinations.config import get_destination_config
from .template import validate_path_rules
from .url import validate_destination_url


def get_destination_connection(
    destination: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Destination 서버 URL과 추가 옵션을 검증해 반환한다."""
    server_config = destination.get('server_config') or {}
    connection = server_config.get('connection') or {}
    options = server_config.get('options') or {}
    base_url = validate_destination_url(connection.get('url'))
    return base_url, options


def normalize_preset_key(value: Any) -> str:
    """서버 프리셋 식별자를 검증하고 소문자로 정규화한다."""
    if value is None:
        preset_key = 'webhook'
    elif isinstance(value, str):
        preset_key = value.strip().lower() or 'webhook'
    else:
        raise ValueError('서버 프리셋 식별자는 문자열이어야 합니다.')

    if not re.fullmatch(
        r'[a-z0-9][a-z0-9_-]{0,63}', preset_key,
    ):
        raise ValueError('서버 프리셋 식별자가 올바르지 않습니다.')
    return preset_key


def normalize_buffer_settings(
    value: Any,
    destination_config: Any = None,
    preset: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Destination 버퍼 설정을 프리셋 기본값으로 정규화한다."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError('버퍼 설정 형식이 올바르지 않습니다.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.
    preset = preset if isinstance(preset, dict) else {}
    dispatcher_type = str(preset.get('dispatcher_type') or 'http')
    config = destination_config or get_destination_config(dispatcher_type, preset)
    preset_buffer = preset.get('buffer')
    preset_buffer = preset_buffer if isinstance(preset_buffer, dict) else {}

    default_strategy = (
        preset_buffer.get('strategy') or config.default_buffer_strategy
    )
    default_interval = preset_buffer.get('interval')
    if default_interval is None:
        default_interval = preset.get(
            'buffer_interval', config.default_buffer_interval,
        )
    strategy = str(value.get('strategy', default_strategy)).strip().lower()
    if strategy not in ('batch', 'debounce'):
        raise ValueError('버퍼 처리 방식은 batch 또는 debounce여야 합니다.')
    raw_interval = value.get('interval')
    interval_value = (
        default_interval if raw_interval is None
        else 0 if raw_interval == ''
        else raw_interval
    )
    if isinstance(interval_value, bool):
        raise ValueError('버퍼 대기 시간은 숫자로 입력하세요.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.
    try:
        interval = float(interval_value)
    except (TypeError, ValueError) as exc:
        raise ValueError('버퍼 대기 시간은 숫자로 입력하세요.') from exc
    if not 0 <= interval <= 86400:
        raise ValueError('버퍼 대기 시간은 0~86400초 범위여야 합니다.')
    return {
        'strategy': strategy,
        'interval': interval,
    }


def normalize_destination_path_rules(value: Any) -> list[dict[str, str]]:
    """Destination 경로 치환 규칙을 검증하고 정규화한다."""
    if value is None:
        value = []
    if not isinstance(value, list) or len(value) > 100 or any(
        not isinstance(rule, dict)
        or not isinstance(rule.get('from', ''), str)
        or not isinstance(rule.get('to', ''), str)
        for rule in value
    ):
        raise ValueError('경로 치환 규칙 형식이 올바르지 않습니다.')
    return validate_path_rules(value)
