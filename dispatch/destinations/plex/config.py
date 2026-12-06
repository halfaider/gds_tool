"""Plex Destination 전용 연결 및 요청 단계 설정."""

from ..base_config import (
    BaseDestinationConfig,
    DEFAULT_REQUEST_FIELDS,
)


class PlexConfig(BaseDestinationConfig):
    """Plex 토큰과 전용 API 요청 단계를 관리한다."""
    default_timeout = 60
    operations = ({'value': 'scan', 'label': '라이브러리 스캔'},)
    default_operation = 'scan'
    uses_http_templates = False
    request_steps = {
        'section_lookup': DEFAULT_REQUEST_FIELDS,
        'refresh': DEFAULT_REQUEST_FIELDS,
    }


__all__ = ['PlexConfig']
