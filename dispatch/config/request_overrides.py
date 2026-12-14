"""Destination 공통 요청 설정 정규화 진입점."""

from typing import Any

from ..destinations.config import get_destination_config


def normalize_request_settings(
    dispatcher_type: str,
    value: Any,
    destination_config: Any = None,
) -> dict[str, Any]:
    """Destination 프로필의 공통 요청 템플릿 입력값을 정규화한다."""
    config = destination_config or get_destination_config(dispatcher_type)
    return config.normalize_request_settings(value)


__all__ = ['normalize_request_settings']
