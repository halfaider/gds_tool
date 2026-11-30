"""Plex Destination 전용 연결 및 요청 단계 설정."""

from typing import Any

from ..base_config import (
    BaseDestinationConfig,
    DEFAULT_REQUEST_FIELDS,
)
from ...config.url import validate_destination_url


class PlexConfig(BaseDestinationConfig):
    """Plex 토큰과 전용 API 요청 단계를 관리한다."""
    default_timeout = 60
    uses_http_templates = False
    request_steps = {
        'section_lookup': DEFAULT_REQUEST_FIELDS,
        'refresh': DEFAULT_REQUEST_FIELDS,
    }

    def normalize_connection(
        self, server_config: Any, previous_config: Any = None,
    ) -> dict[str, Any]:
        """Plex 연결 URL을 저장하고 인증은 공통 Headers로 관리한다."""
        if not isinstance(server_config, dict):
            server_config = {}
        connection = server_config.get('connection')
        connection = connection if isinstance(connection, dict) else {}
        base_url = validate_destination_url(connection.get('url'))
        return {
            'url': base_url[:2048],
            'options': {},
        }


__all__ = ['PlexConfig']
