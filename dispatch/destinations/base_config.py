"""Destination 설정 구현체의 공통 규약."""

from typing import Any, ClassVar

from ..config.url import validate_destination_url

DEFAULT_REQUEST_FIELDS = frozenset({
    'headers_template',
    'params_template',
    'body_template',
})
STANDARD_REQUEST_FIELDS = DEFAULT_REQUEST_FIELDS - {'body_template'}


class BaseDestinationConfig:
    """일반 HTTP Destination의 공통 설정 규약."""

    destination_ui_type = 'default'
    default_buffer_strategy = 'batch'
    default_buffer_interval = 0
    default_timeout = 0
    fixed_verify_ssl: bool | None = None
    uses_http_templates = True
    supports_buffering = True
    supports_path_rules = True

    request_steps: ClassVar[dict[str, frozenset[str]]] = {}
    operations = ({'value': 'send', 'label': '전송'},)
    default_operation = 'send'

    def normalize_operation(self, value: Any) -> str:
        """Destination 유형에서 지원하는 실행 동작을 검증한다."""
        if value is None or value == '':
            value = self.default_operation
        if not isinstance(value, str):
            raise ValueError('배포 동작 식별자는 문자열이어야 합니다.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.
        operation = value.strip().lower()
        allowed_operations = {
            option['value'] for option in self.operations
        }
        if operation not in allowed_operations:
            raise ValueError('선택한 배포 동작을 이 Destination 유형에서 지원하지 않습니다.')
        return operation

    def normalize_connection(
        self,
        server_config: Any,
        previous_config: Any = None,
    ) -> dict[str, Any]:
        """일반 HTTP 연결 설정을 저장 가능한 구조로 정규화한다."""
        if not isinstance(server_config, dict):
            server_config = {}
        connection = server_config.get('connection')
        connection = connection if isinstance(connection, dict) else {}
        base_url = validate_destination_url(connection.get('url'))
        return {
            'url': base_url[:2048],
            'options': {},
        }

    def normalize_request_settings(self, value: Any) -> dict[str, Any]:
        """공통 요청 템플릿 입력값을 보존하고 문자열 형식과 길이를 검증한다."""
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError('공통 HTTP 요청 설정 형식이 올바르지 않습니다.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.

        # 저장 단계에서는 유형별 실행 지원 여부와 무관하게 입력값을 보존한다.
        # 실제 요청 단계에서 request_steps를 기준으로 사용할 필드를 제한한다.
        normalized: dict[str, Any] = {}
        for field, max_length in (
            ('headers_template', 16384),
            ('params_template', 16384),
            ('body_template', 65536),
        ):
            raw = value.get(field)
            if raw in (None, ''):
                continue
            if not isinstance(raw, str):
                raise ValueError(f'{field} 값은 문자열이어야 합니다.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.
            normalized[field] = raw[:max_length]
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
        """프로필 입력값은 보존하고 유형별 실행 정책은 Dispatcher에서 적용한다."""
        method = str(payload.get('method') or 'POST').upper().strip()
        body_type = str(payload.get('body_type') or 'none').lower().strip()
        if method not in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD'):
            raise ValueError('지원하지 않는 HTTP 메서드입니다.')
        if body_type not in ('none', 'json', 'form', 'raw'):
            raise ValueError('지원하지 않는 Body 형식입니다.')

        if self.uses_http_templates:
            rate_limit_count = max(
                0, min(1000, int(payload.get('rate_limit_count') or 0)),
            )
            rate_limit_period = max(
                1, min(86400, int(payload.get('rate_limit_period') or 1)),
            )

            timeout_value = payload.get('timeout')
            if timeout_value is None:
                timeout_value = preset.get('timeout')
            if timeout_value is None:
                timeout_value = self.default_timeout or 60

            return {
                'server_config': {
                    'connection': {},
                    'buffer': buffer_settings,
                    'request_settings': request_settings,
                },
                'timeout': max(0, min(300, int(timeout_value or 0))),
                'method': method,
                'url_template': str(payload.get('url_template') or '')[:2048],
                'headers_template': str(payload.get('headers_template') or '')[:16384],
                'params_template': str(payload.get('params_template') or '')[:16384],
                'body_type': body_type,
                'body_template': str(payload.get('body_template') or '')[:65536],
                'path_rules': path_rules,
                'rate_limit_count': rate_limit_count,
                'rate_limit_period': rate_limit_period,
                'verify_ssl': bool(payload.get('verify_ssl', True)),
            }

        previous_config = previous_destination.get('server_config')
        connection_data = self.normalize_connection(
            payload.get('server_config'),
            previous_config,
        )
        stored_buffer = (
            buffer_settings
            if self.supports_buffering
            else {'strategy': 'batch', 'interval': 0}
        )
        return {
            'server_config': {
                'connection': {
                    'url': connection_data['url'],
                },
                'options': connection_data['options'],
                'buffer': stored_buffer,
                'request_settings': request_settings,
            },
            'timeout': max(
                1,
                min(300, int(
                    payload.get('timeout')
                    or preset.get('timeout')
                    or self.default_timeout
                    or 10
                )),
            ),
            'method': method,
            'url_template': str(payload.get('url_template') or '')[:2048],
            'headers_template': str(payload.get('headers_template') or '')[:16384],
            'params_template': str(payload.get('params_template') or '')[:16384],
            'body_type': body_type,
            'body_template': str(payload.get('body_template') or '')[:65536],
            'path_rules': path_rules if self.supports_path_rules else [],
            'rate_limit_count': max(
                0, min(1000, int(payload.get('rate_limit_count') or 0)),
            ),
            'rate_limit_period': max(
                1, min(86400, int(payload.get('rate_limit_period') or 1)),
            ),
            'verify_ssl': (
                self.fixed_verify_ssl
                if self.fixed_verify_ssl is not None
                else bool(payload.get('verify_ssl', True))
            ),
        }


__all__ = [
    'DEFAULT_REQUEST_FIELDS',
    'STANDARD_REQUEST_FIELDS',
    'BaseDestinationConfig',
]
