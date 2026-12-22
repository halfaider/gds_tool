"""Shyni Destination 전용 연결 및 요청 단계 설정."""

from typing import ClassVar

from ..base_config import (
    STANDARD_REQUEST_FIELDS,
    BaseDestinationConfig,
)


class ShyniConfig(BaseDestinationConfig):
    """Shyni 연결 정보와 공통 인증 헤더를 관리한다."""
    default_timeout = 60
    operations = ({'value': 'scan', 'label': '라이브러리 스캔'},)
    default_operation = 'scan'
    uses_http_templates = False
    request_steps: ClassVar[dict[str, frozenset[str]]] = {
        'section_lookup': STANDARD_REQUEST_FIELDS,
        'refresh': STANDARD_REQUEST_FIELDS,
    }


__all__ = ['ShyniConfig']
