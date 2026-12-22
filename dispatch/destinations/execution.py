"""공용 HTTP Destination 실행."""

import json
import logging
import time
from typing import Any

import requests

from ..config.template import TemplateRenderer
from ..transport.http import (
    extract_remaining_reset_after,
    extract_retry_after_details,
    format_dispatch_error,
    mask_sensitive_headers,
    mask_sensitive_text,
    mask_sensitive_url,
    parse_float,
    read_response_limited,
    send_http_request,
)
from ..utils import format_dispatch_log_context, truncate_text
from .request import prepare_step_request

logger = logging.getLogger(__name__)


def execute_http_request(
    destination_dict: dict[str, Any], item_dict: dict[str, Any],
    raw_data: dict[str, Any] | None = None, default_timeout: int = 10,
    batch_events: list[dict[str, Any]] | None = None,
    rendered_request: dict[str, Any] | None = None,
    request_step: str | None = None,
) -> dict[str, Any]:
    """HTTP 요청을 렌더링·실행하고 공통 결과 로그를 반환한다."""
    renderer = TemplateRenderer()
    start_ts = time.monotonic()
    rendered = None

    item_snapshot = dict(item_dict or {})
    item_snapshot.pop('_dispatch_is_batch', None)
    raw_snapshot = (
        raw_data
        if isinstance(raw_data, dict)
        else item_snapshot.get('data', {})
    )
    path_exception: ValueError | None = None
    try:
        local_path = renderer.apply_path_rules(
            item_snapshot.get('gds_path') or '',
            path_rules=destination_dict.get('path_rules'),
        )
    except ValueError as exc:
        local_path = ''
        path_exception = exc

    log_data = {
        'fp_item_id': item_snapshot.get('id'),
        'gds_path': item_snapshot.get('gds_path'),
        'local_path': local_path,
        'path_error': (
            str(path_exception) if path_exception is not None else None
        ),
        'scan_mode': item_snapshot.get('scan_mode'),
        # 이벤트 ID가 없는 수동 실행 이력도 재실행할 수 있도록 요청 시점의 데이터를 보존한다.
        'context_data': {
            'item': item_snapshot,
            'raw': raw_snapshot if isinstance(raw_snapshot, dict) else {},
        },
        'destination_id': destination_dict.get('id'),
        'destination_name': destination_dict.get('name') or '',
        'status': 'ERROR',
        'status_code': None,
        'request_method': (destination_dict.get('method') or 'POST').upper(),
        'request_url': mask_sensitive_url(destination_dict.get('url_template') or ''),
        'request_headers': '{}',
        'request_body': '',
        'response_data': '',
        'error_message': '',
        'elapsed_ms': 0,
    }

    try:
        if path_exception is not None:
            raise path_exception

        rendered = (
            rendered_request
            if rendered_request is not None
            else renderer.render_request(
                destination_dict,
                item_dict,
                raw_data=raw_data,
                batch_events=batch_events,
            )
        )
        log_data['request_method'] = rendered['method']
        log_data['request_url'] = mask_sensitive_url(rendered['url'])
        log_data['request_headers'] = truncate_text(mask_sensitive_headers(rendered['headers']))
        log_data['request_body'] = truncate_text(mask_sensitive_text(rendered['body']))

        if not rendered['url']:
            raise ValueError('렌더링된 요청 URL이 비어 있습니다.')

        timeout = max(1, min(300, int(destination_dict.get('timeout') or default_timeout or 10)))
        verify_ssl = bool(destination_dict.get('verify_ssl', True))
        body_type = rendered['body_type']
        body_text = rendered['body']
        body = None
        if rendered['method'] not in ('GET', 'HEAD') and body_type != 'none' and body_text:
            if body_type == 'json':
                try:
                    body = json.loads(body_text)
                except ValueError as exc:
                    raise ValueError(f'JSON 바디 파싱 실패: {exc}') from exc
            elif body_type == 'form':
                body = TemplateRenderer.parse_kv_or_json(body_text)
            else:
                body = body_text.encode('utf-8')
        else:
            body_type = 'none'

        if request_step:
            if body_type != 'json':
                raise ValueError('이 Destination 요청 단계는 JSON Body 형식만 지원합니다.')
            prepared = prepare_step_request(
                destination_dict, request_step, item_snapshot, raw_snapshot,
                headers=rendered['headers'], params=rendered['params'],
                body=body, timeout=timeout, verify_ssl=verify_ssl,
                protected_headers=('content-type',),
                protected_body_fields=('embeds',),
                batch_events=batch_events,
            )
            rendered['headers'] = prepared['headers']
            rendered['params'] = prepared['params']
            body = prepared['body']
            timeout = prepared['timeout']
            verify_ssl = prepared['verify_ssl']
            log_data['request_headers'] = truncate_text(
                mask_sensitive_headers(rendered['headers'])
            )
            log_data['request_body'] = truncate_text(
                mask_sensitive_text(json.dumps(body, ensure_ascii=False))
            )

        response = send_http_request(
            rendered['method'],
            rendered['url'],
            headers=rendered['headers'],
            params=rendered['params'],
            body_type=body_type,
            body=body,
            timeout=timeout,
            verify_ssl=verify_ssl,
            stream=True,
        )
        try:
            log_data['status_code'] = response.status_code
            response_text = read_response_limited(response)
            log_data['response_data'] = truncate_text(mask_sensitive_text(response_text))
            response_headers = {
                str(key): str(value)
                for key, value in (getattr(response, 'headers', None) or {}).items()
            }
            headers = {key.lower(): value for key, value in response_headers.items()}
            reset_after = parse_float(
                headers.get('x-ratelimit-reset-after')
                or headers.get('ratelimit-reset')
            )
            reset_ts = parse_float(headers.get('x-ratelimit-reset'))
            if reset_after is None and reset_ts and reset_ts > 1_000_000_000:
                reset_after = max(0.0, reset_ts - time.time())
            response_json = {}
            try:
                parsed_response = json.loads(response_text)
                if isinstance(parsed_response, dict):
                    response_json = parsed_response
            except (TypeError, ValueError):
                pass
            log_data['_rate_limit'] = {
                'bucket': headers.get('x-ratelimit-bucket'),
                'resource': headers.get('x-ratelimit-resource'),
                'limit': parse_float(headers.get('x-ratelimit-limit')),
                'remaining': parse_float(headers.get('x-ratelimit-remaining')),
                'reset_after': reset_after,
                'scope': headers.get('x-ratelimit-scope'),
                'global': (
                    headers.get('x-ratelimit-global', '').lower() in ('true', '1')
                    or bool(response_json.get('global'))
                ),
            }

            if 200 <= response.status_code < 300:
                if response_json.get('success') is False:
                    detail = next((
                        str(response_json[key]).strip()
                        for key in ('message', 'error', 'detail')
                        if response_json.get(key) not in (None, '')
                    ), '응답 본문에서 success=false를 반환했습니다.')
                    log_data['status'] = 'FAIL'
                    log_data['error_message'] = format_dispatch_error(
                        'FAIL', detail, status_code=response.status_code,
                    )
                else:
                    log_data['status'] = 'SUCCESS'
                    reset_after = extract_remaining_reset_after(response)
                    if reset_after > 0:
                        log_data['reset_after'] = reset_after
            else:
                log_data['status'] = 'FAIL'
                log_data['error_message'] = format_dispatch_error(
                    log_data['status'], status_code=response.status_code,
                )
                if response.status_code in (429, 503):
                    log_data['rate_limited'] = True
                    logger.debug(
                        'Dispatch rate-limit response: %s status=%s scope=%s headers=%s',
                        format_dispatch_log_context(destination_dict),
                        response.status_code,
                        headers.get('x-ratelimit-scope') or 'unknown',
                        mask_sensitive_headers(response_headers),
                    )
                    retry_after, retry_source, retry_candidates = extract_retry_after_details(
                        response, body_text=response_text,
                    )
                    log_data['retry_after'] = retry_after
                    logger.debug(
                        'Dispatch response retry delay extracted: %s source=%s wait=%.3fs candidates=%s',
                        format_dispatch_log_context(destination_dict),
                        retry_source, retry_after, retry_candidates,
                    )
        finally:
            response.close()

    except requests.exceptions.SSLError as ssl_error:
        log_data['status'] = 'ERROR'
        log_data['error_message'] = format_dispatch_error('ERROR', ssl_error)
    except requests.Timeout as timeout_error:
        log_data['status'] = 'TIMEOUT'
        log_data['error_message'] = format_dispatch_error('TIMEOUT', timeout_error)
    except requests.ConnectionError as connection_error:
        log_data['status'] = 'NETWORK_ERROR'
        log_data['error_message'] = format_dispatch_error('NETWORK_ERROR', connection_error)
    except Exception as exc:
        log_data['status'] = 'ERROR'
        log_data['error_message'] = format_dispatch_error('ERROR', exc)
    finally:
        log_data['elapsed_ms'] = int((time.monotonic() - start_ts) * 1000)

    return log_data
