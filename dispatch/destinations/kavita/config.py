"""Kavita Destination의 연결 및 요청 설정을 정규화한다."""

from typing import ClassVar

from ..base_config import (
    DEFAULT_REQUEST_FIELDS,
    BaseDestinationConfig,
)


class KavitaConfig(BaseDestinationConfig):
    """Kavita 연결 정보와 인증 요청 설정을 관리한다."""
    default_timeout = 60
    operations = ({'value': 'scan', 'label': '라이브러리 스캔'},)
    default_operation = 'scan'
    uses_http_templates = False
    request_steps: ClassVar[dict[str, frozenset[str]]] = {
        'authenticate': DEFAULT_REQUEST_FIELDS,
        'scan': DEFAULT_REQUEST_FIELDS,
    }


__all__ = ['KavitaConfig']
