"""Destination 공통 요청 설정 정규화 진입점."""

from typing import Any

from ..destinations.config import get_destination_config


def normalize_request_settings(
    server_type: str,
    value: Any,
    destination_config: Any = None,
) -> dict[str, Any]:
    """모든 HTTP 단계에서 공유할 설정값을 정규화한다."""
    config = destination_config or get_destination_config(server_type)
    return config.normalize_request_settings(value)


__all__ = ['normalize_request_settings']
