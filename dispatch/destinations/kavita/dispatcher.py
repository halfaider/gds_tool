"""Kavita 인증 및 라이브러리 스캔 Destination Dispatcher."""

import time
from typing import Any

import requests

from ..base import BaseDispatcher
from ...transport.http import format_dispatch_error, join_url, mask_sensitive_text, request_json
from ...config.destination import get_destination_connection
from ...config.template import validate_dispatch_path
from ...domain.paths import get_folder_buffer_key
from ..request import prepare_step_request
from ..execution_log import (
    get_event_context,
    make_failure_log,
    make_request_log,
    update_request_log,
)


def _get_scan_path(local_path: Any) -> str:
    """Kavita 스캔 API에 전달할 비어 있지 않은 로컬 경로를 반환한다."""
    target_path = validate_dispatch_path(
        str(local_path or '').rstrip('/\\\\'),
        allow_empty=True,
    )
    if not target_path.strip():
        raise ValueError('Kavita 스캔 대상 경로가 비어 있습니다.')
    return target_path


class KavitaDispatcher(BaseDispatcher):
    """Kavita 인증 키로 인증한 뒤 매핑된 폴더를 스캔한다."""

    def _execute(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any], default_timeout: int,
    ) -> dict[str, Any]:
        started_at = time.monotonic()
        method = 'POST'
        base_url = ''
        request_url = ''
        headers: dict[str, Any] = {}
        body: dict[str, Any] | None = None
        try:
            context = get_event_context(destination, item, raw)
            if context.get('path_error'):
                raise ValueError(context['path_error'])
            target_path = _get_scan_path(context.get('local_path'))

            base_url, _ = get_destination_connection(destination)

            timeout = int(destination.get('timeout') or default_timeout or 10)
            verify_ssl = bool(destination.get('verify_ssl', True))
            session = requests.Session()

            auth_url = join_url(base_url, '/api/Plugin/authenticate')
            request_url = auth_url
            auth_headers = {'Content-Type': 'application/json'}
            auth_request = prepare_step_request(
                destination, 'authenticate', item, raw,
                headers=auth_headers, timeout=timeout, verify_ssl=verify_ssl,
                protected_headers=('content-type',),
            )
            auth_headers = auth_request['headers']
            api_key = next(
                (
                    str(value).strip()
                    for key, value in auth_headers.items()
                    if str(key).lower() == 'x-api-key' and str(value).strip()
                ),
                '',
            )
            if not api_key:
                raise ValueError('Kavita Headers에 x-api-key를 입력하세요.')
            headers = auth_headers
            status_code, response_data, response_text, response_headers = request_json(
                'POST', auth_url, headers=auth_headers,
                params=auth_request['params'], body=auth_request['body'],
                timeout=auth_request['timeout'],
                verify_ssl=auth_request['verify_ssl'], session=session,
            )
            auth_log = make_request_log(
                destination, item, raw, 'POST', auth_url,
                headers=auth_headers, params=auth_request['params'],
                body=auth_request['body'],
            )
            if not 200 <= status_code < 300:
                return update_request_log(
                    auth_log, status_code, response_text, response_headers,
                    started_at,
                )

            token = (
                response_data.get('token')
                or response_data.get('accessToken')
                or response_data.get('access_token')
            )
            if not token and isinstance(response_data.get('data'), dict):
                token = (
                    response_data['data'].get('token')
                    or response_data['data'].get('accessToken')
                )
            if not token:
                auth_log['status_code'] = status_code
                auth_log['response_data'] = mask_sensitive_text(response_text)
                auth_log['error_message'] = format_dispatch_error(
                    'ERROR', 'Kavita 인증 응답에 JWT token이 없습니다.',
                )
                auth_log['elapsed_ms'] = int((time.monotonic() - started_at) * 1000)
                return auth_log

            # Kavita scan-folder API는 파일 경로와 폴더 경로를 모두 처리한다.
            request_url = join_url(base_url, '/api/Library/scan-folder')
            headers = {
                'Authorization': f'Bearer {token}',
                'Content-Type': 'application/json',
            }
            body = {'folderPath': target_path, 'apiKey': api_key}
            scan_request = prepare_step_request(
                destination, 'scan', item, raw,
                headers=headers, body=body, timeout=timeout,
                verify_ssl=verify_ssl,
                protected_headers=('authorization', 'content-type'),
                protected_body_fields=('folderPath', 'apiKey'),
            )
            headers = scan_request['headers']
            body = scan_request['body']
            status_code, _response_data, response_text, response_headers = request_json(
                method, request_url, headers=headers,
                params=scan_request['params'], body=body,
                timeout=scan_request['timeout'],
                verify_ssl=scan_request['verify_ssl'], session=session,
            )
            log_data = make_request_log(
                destination, item, raw, method, request_url,
                headers=headers, params=scan_request['params'], body=body,
            )
            return update_request_log(
                log_data, status_code, response_text, response_headers,
                started_at,
            )
        except Exception as exc:
            return make_failure_log(
                destination, item, raw, method, request_url or base_url,
                headers, body, exc, started_at,
            )
        finally:
            if 'session' in locals():
                session.close()

    def execute(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any], default_timeout: int = 10,
    ) -> dict[str, Any]:
        return self._execute(destination, item, raw, default_timeout)

    def execute_batch(
        self, destination: dict[str, Any], events: list[dict[str, Any]],
        default_timeout: int = 10,
    ) -> list[dict[str, Any]]:
        """버퍼링된 이벤트의 부모 폴더를 한 번만 스캔한다."""
        if not events:
            return []

        folder_key = get_folder_buffer_key(events[0].get('item_data') or {})
        if not folder_key or any(
            get_folder_buffer_key(event.get('item_data') or {}) != folder_key
            for event in events
        ):
            raise ValueError('Destination 배치 이벤트의 부모 폴더가 일치하지 않습니다.')

        batch_item = dict(events[-1].get('item_data') or {})
        batch_item['gds_path'] = folder_key
        batch_item['scan_mode'] = 'BATCH'
        result = self.execute(
            destination, batch_item, events[-1].get('raw_data') or {},
            default_timeout=default_timeout,
        )
        return [dict(result) for _ in events]

    def preview(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any],
    ) -> dict[str, Any]:
        context = get_event_context(destination, item, raw)
        if context.get('path_error'):
            raise ValueError(context['path_error'])
        target_path = _get_scan_path(context.get('local_path'))
        base_url, _ = get_destination_connection(destination)
        return {
            'authentication': {
                'method': 'POST',
                'url': join_url(base_url, '/api/Plugin/authenticate'),
                'headers': {'x-api-key': 'Headers 템플릿에서 설정'},
            },
            'scan': {
                'method': 'POST',
                'url': join_url(base_url, '/api/Library/scan-folder'),
                'headers': {'Authorization': 'Bearer <JWT>'},
                'body': {'folderPath': target_path, 'apiKey': '<x-api-key 헤더 값>'},
            },
        }
