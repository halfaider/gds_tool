"""Plex Destination 전용 연결 및 요청 단계 설정."""

from typing import Any, ClassVar

from ..base_config import (
    STANDARD_REQUEST_FIELDS,
    BaseDestinationConfig,
)


class PlexConfig(BaseDestinationConfig):
    """Plex 토큰과 전용 API 요청 단계를 관리한다."""
    default_timeout = 60
    operations = ({'value': 'scan', 'label': '라이브러리 스캔'},)
    default_operation = 'scan'
    uses_http_templates = False
    request_steps: ClassVar[dict[str, frozenset[str]]] = {
        'section_lookup': STANDARD_REQUEST_FIELDS,
        'refresh': STANDARD_REQUEST_FIELDS,
    }

    def normalize_request_settings(self, value: Any) -> dict[str, Any]:
        """Plex는 요청 단계에서 Body 템플릿을 사용하지 않으므로 저장하지 않는다."""
        normalized = super().normalize_request_settings(value)
        normalized.pop('body_template', None)
        return normalized

    def normalize_settings(
        self,
        payload: dict[str, Any],
        previous_destination: dict[str, Any],
        preset: dict[str, Any],
        buffer_settings: dict[str, Any],
        request_settings: dict[str, Any],
        path_rules: list[dict[str, str]],
    ) -> dict[str, Any]:
        """미사용 Plex Body 설정을 빈 값으로 정규화한다."""
        request_settings = self.normalize_request_settings(request_settings)
        normalized = super().normalize_settings(
            payload, previous_destination, preset, buffer_settings,
            request_settings, path_rules,
        )
        normalized['body_type'] = 'none'
        normalized['body_template'] = ''
        return normalized


__all__ = ['PlexConfig']
