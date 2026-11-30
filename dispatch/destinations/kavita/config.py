"""Kavita Destination의 연결 및 요청 설정을 정규화한다."""

from typing import Any

from ..base_config import (
    DEFAULT_REQUEST_FIELDS,
    BaseDestinationConfig,
)
from ...config.url import validate_destination_url


class KavitaConfig(BaseDestinationConfig):
    """Kavita 연결 정보와 인증 요청 설정을 관리한다."""
    default_timeout = 60
    uses_http_templates = False
    request_steps = {
        'authenticate': DEFAULT_REQUEST_FIELDS,
        'scan': DEFAULT_REQUEST_FIELDS,
    }

    def normalize_connection(
        self,
        server_config: Any,
        previous_config: Any = None,
    ) -> dict[str, Any]:
        """Kavita 연결 URL을 저장 구조로 변환한다."""
        if not isinstance(server_config, dict):
            server_config = {}
        connection = server_config.get('connection')
        connection = connection if isinstance(connection, dict) else {}
        base_url = validate_destination_url(connection.get('url'))
        return {
            'url': base_url[:2048],
            'options': {},
        }


__all__ = ['KavitaConfig']
