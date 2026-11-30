"""Shyni Destination 전용 연결 및 요청 단계 설정."""

from typing import Any

from ...config.url import validate_destination_url
from ..base_config import (
    STANDARD_REQUEST_FIELDS,
    BaseDestinationConfig,
)


class ShyniConfig(BaseDestinationConfig):
    """Shyni 연결 정보와 공통 인증 헤더를 관리한다."""
    default_timeout = 60
    uses_http_templates = False
    request_steps = {
        'section_lookup': STANDARD_REQUEST_FIELDS,
        'refresh': STANDARD_REQUEST_FIELDS,
    }

    def normalize_connection(
        self,
        server_config: Any,
        previous_config: Any = None,
    ) -> dict[str, Any]:
        """Shyni 연결 주소만 저장하고 인증 정보는 공통 Headers로 관리한다."""
        if not isinstance(server_config, dict):
            server_config = {}
        connection = server_config.get('connection')
        connection = connection if isinstance(connection, dict) else {}
        base_url = validate_destination_url(connection.get('url'))
        return {
            'url': base_url[:2048],
            'options': {},
        }


__all__ = ['ShyniConfig']
