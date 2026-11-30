"""Shyni 섹션 조회 및 Plex 호환 새로 고침 Destination Dispatcher."""

import ntpath
import posixpath
import time
from typing import Any

from ..base import BaseDispatcher
from ...transport.http import format_dispatch_error, join_url, mask_sensitive_text, request_json
from ...config.destination import get_destination_connection
from ..request import prepare_step_request
from ..execution_log import (
    get_event_context,
    make_failure_log,
    make_request_log,
    update_request_log,
)


def _extract_section_id(data: dict[str, Any]) -> Any:
    """알려진 Shyni 응답 구조에서 섹션 식별자를 추출한다."""
    for key in ('section_id', 'sectionId', 'id', 'key'):
        if data.get(key) is not None:
            return data[key]
    for key in ('section', 'data', 'result'):
        nested = data.get(key)
        if isinstance(nested, dict):
            value = _extract_section_id(nested)
            if value is not None:
                return value
    return None


def _get_scan_probe(raw: dict[str, Any]) -> tuple[str, Any] | None:
    """GDS 이벤트에 포함된 probe 데이터를 검증 없이 Shyni 형식으로 전달한다."""
    message = raw.get('msg') or {}
    data = message.get('data') if isinstance(message, dict) else None
    if not isinstance(data, dict):
        data = raw.get('data') if isinstance(raw.get('data'), dict) else {}
    for key in ('scan_probe', 'ffprobe_data', 'ffprobe'):
        if key in data:
            return 'scan_probe', data[key]
    return None


class ShyniDispatcher(BaseDispatcher):
    """경로에 해당하는 Plex 섹션을 확인하고 지정된 대상의 새로 고침을 요청한다."""

    def execute(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any], default_timeout: int = 10,
    ) -> dict[str, Any]:
        started_at = time.monotonic()
        method = 'POST'
        request_url = ''
        headers: dict[str, Any] = {}
        body: dict[str, Any] | None = None
        try:
            base_url, _ = get_destination_connection(destination)
            timeout = int(destination.get('timeout') or default_timeout or 60)
            verify_ssl = bool(destination.get('verify_ssl', True))
            base_headers = {'Accept': 'application/json'}

            context = get_event_context(destination, item, raw)
            if context.get('path_error'):
                raise ValueError(context['path_error'])
            local_path = str(context.get('local_path') or '')
            if not local_path:
                raise ValueError('Shyni 스캔 경로가 비어 있습니다.')
            scan_mode = str(item.get('scan_mode') or 'ADD').upper()
            path_module = (
                ntpath
                if ntpath.splitdrive(local_path)[0] or '\\' in local_path
                else posixpath
            )
            if scan_mode == 'REMOVE_FILE':
                target_path = path_module.dirname(local_path) or path_module.sep
                refresh_mode = 'remove'
            elif scan_mode == 'REMOVE_FOLDER':
                target_path = local_path
                refresh_mode = 'remove'
            else:
                target_path = local_path
                refresh_mode = 'add'

            section_url = join_url(base_url, '/compat/section_by_path')
            lookup_request = prepare_step_request(
                destination, 'section_lookup', item, raw,
                headers=base_headers, params={'path': target_path},
                timeout=timeout, verify_ssl=verify_ssl,
                protected_params=('path',),
            )
            headers = lookup_request['headers']
            if not any(
                str(key).lower() == 'x-plex-token' and str(value).strip()
                for key, value in headers.items()
            ):
                raise ValueError('Shyni 공통 Headers에 X-Plex-Token을 입력하세요.')
            lookup_params = lookup_request['params']
            status_code, section_data, response_text, response_headers = request_json(
                'GET', section_url, headers=headers,
                params=lookup_params, timeout=lookup_request['timeout'],
                verify_ssl=lookup_request['verify_ssl'],
            )
            if not 200 <= status_code < 300:
                log_data = make_request_log(
                    destination, item, raw, 'GET', section_url,
                    headers=headers, params=lookup_params,
                )
                return update_request_log(
                    log_data, status_code, response_text, response_headers,
                    started_at,
                )
            section_id = _extract_section_id(section_data)
            if section_id is None:
                log_data = make_request_log(
                    destination, item, raw, 'GET', section_url,
                    headers=headers, params=lookup_params,
                )
                log_data['status'] = 'ERROR'
                log_data['response_data'] = mask_sensitive_text(response_text)
                log_data['error_message'] = format_dispatch_error(
                    'ERROR', 'Shyni 경로 조회 응답에 section ID가 없습니다.',
                )
                log_data['elapsed_ms'] = int((time.monotonic() - started_at) * 1000)
                return log_data

            request_url = join_url(
                base_url, f'/library/sections/{section_id}/refresh',
            )
            probe = _get_scan_probe(raw) if refresh_mode == 'add' else None
            if probe is not None:
                body = {probe[0]: probe[1]}
            params = {'path': target_path, 'mode': refresh_mode}
            refresh_request = prepare_step_request(
                destination, 'refresh', item, raw,
                headers=base_headers, params=params, body=body,
                timeout=timeout, verify_ssl=verify_ssl,
                protected_params=('path', 'mode'),
                protected_body_fields=tuple((body or {}).keys()),
            )
            headers = refresh_request['headers']
            params = refresh_request['params']
            body = refresh_request['body']
            status_code, _response_data, response_text, response_headers = request_json(
                method, request_url, headers=headers, params=params,
                body=body, timeout=refresh_request['timeout'],
                verify_ssl=refresh_request['verify_ssl'],
            )
            log_data = make_request_log(
                destination, item, raw, method, request_url,
                headers=headers, params=params, body=body,
            )
            return update_request_log(
                log_data, status_code, response_text, response_headers,
                started_at,
            )
        except Exception as exc:
            return make_failure_log(
                destination, item, raw, method, request_url,
                headers, body, exc, started_at,
            )

    def preview(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any],
    ) -> dict[str, Any]:
        base_url, _ = get_destination_connection(destination)
        context = get_event_context(destination, item, raw)
        if context.get('path_error'):
            raise ValueError(context['path_error'])
        local_path = str(context.get('local_path') or '')
        scan_mode = str(item.get('scan_mode') or 'ADD').upper()
        path_module = (
            ntpath
            if ntpath.splitdrive(local_path)[0] or '\\' in local_path
            else posixpath
        )
        if scan_mode == 'REMOVE_FILE':
            target_path = path_module.dirname(local_path) or path_module.sep
            refresh_mode = 'remove'
        elif scan_mode == 'REMOVE_FOLDER':
            target_path = local_path
            refresh_mode = 'remove'
        else:
            target_path = local_path
            refresh_mode = 'add'
        result = {
            'section_lookup': {
                'method': 'GET',
                'url': join_url(base_url, '/compat/section_by_path'),
                'params': {'path': target_path},
            },
            'refresh': {
                'method': 'POST',
                'url': join_url(base_url, '/library/sections/{section_id}/refresh'),
                'params': {'path': target_path, 'mode': refresh_mode},
                'headers': {'X-Plex-Token': '<공통 Headers 템플릿>'},
            },
        }
        probe = _get_scan_probe(raw) if refresh_mode == 'add' else None
        if probe is not None:
            result['refresh']['body'] = {probe[0]: probe[1]}
        return result
