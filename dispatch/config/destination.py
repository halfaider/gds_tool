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


def normalize_destination_type(value: Any) -> str:
    """Destination 유형 식별자를 검증하고 소문자로 정규화한다."""
    server_type = str(value or 'webhook').strip().lower()
    if not re.fullmatch(
        r'[a-z0-9][a-z0-9_-]{0,63}', server_type,
    ):
        raise ValueError('Destination 유형 식별자가 올바르지 않습니다.')
    return server_type


def normalize_buffer_settings(
    server_type: str,
    value: Any,
    destination_config: Any = None,
    preset: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Destination 버퍼 설정을 유형 및 프리셋 기본값으로 정규화한다."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError('버퍼 설정 형식이 올바르지 않습니다.')
    config = destination_config or get_destination_config(server_type)
    preset = preset if isinstance(preset, dict) else {}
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
    strategy = str(value.get('strategy', default_strategy)).lower()
    if strategy not in ('batch', 'debounce'):
        raise ValueError('버퍼 처리 방식은 batch 또는 debounce여야 합니다.')
    raw_interval = value.get('interval')
    try:
        interval = float(
            default_interval if raw_interval is None else (raw_interval or 0)
        )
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
