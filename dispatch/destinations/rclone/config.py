"""Rclone Destination 전용 연결 및 경로 설정을 정규화한다."""

from typing import Any, ClassVar
from urllib.parse import urlsplit

from ...config.url import validate_destination_url
from ..base_config import BaseDestinationConfig

RCLONE_REQUEST_FIELDS = frozenset({
    'headers_template',
    'body_template',
})


def validate_rclone_rc_url(value: Any) -> str:
    """Rclone RC 주소를 검증하고 Query String을 거부한다."""
    rc_url = validate_destination_url(value)
    if urlsplit(rc_url).query:
        raise ValueError('Rclone RC 주소에는 Query String을 포함할 수 없습니다.')
    return rc_url


class RcloneConfig(BaseDestinationConfig):
    """Rclone RC 연결과 API 요청 템플릿을 관리한다."""
    default_timeout = 60
    operations = ({'value': 'refresh', 'label': 'VFS 새로고침'},)
    default_operation = 'refresh'
    uses_http_templates = False
    supports_path_rules = True
    request_steps: ClassVar[dict[str, frozenset[str]]] = {
        'refresh': RCLONE_REQUEST_FIELDS,
        'forget': RCLONE_REQUEST_FIELDS,
    }

    def normalize_connection(
        self,
        server_config: Any,
        previous_config: Any = None,
    ) -> dict[str, Any]:
        """Rclone RC URL과 대상 리모트 설정을 정규화한다."""
        if not isinstance(server_config, dict):
            server_config = {}
        connection = server_config.get('connection')
        connection = connection if isinstance(connection, dict) else {}
        rc_url = validate_rclone_rc_url(connection.get('url'))
        return {
            'url': rc_url[:2048],
            'options': {},
        }


__all__ = [
    'RcloneConfig',
    'validate_rclone_rc_url',
]
