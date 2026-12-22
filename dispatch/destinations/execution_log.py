"""Destination 실행 결과 로그 데이터 구성."""

import json
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from ..config.template import TemplateRenderer
from ..transport.http import (
    extract_retry_after_details,
    format_dispatch_error,
    mask_sensitive_headers,
    mask_sensitive_text,
    mask_sensitive_url,
)
from ..utils import truncate_text


def get_event_context(
    destination: dict[str, Any], item: dict[str, Any], raw: dict[str, Any],
) -> dict[str, Any]:
    """Destination 실행 이력에 사용할 이벤트 컨텍스트를 구성한다."""
    item_snapshot = dict(item or {})
    item_snapshot.pop('_dispatch_is_batch', None)
    raw_snapshot = raw if isinstance(raw, dict) else item_snapshot.get('data', {})
    if not isinstance(raw_snapshot, dict):
        raw_snapshot = {}
    path_error = None
    try:
        local_path = TemplateRenderer.apply_path_rules(
            item_snapshot.get('gds_path') or '',
            path_rules=destination.get('path_rules'),
        )
    except ValueError as exc:
        # 실패 로그를 구성할 때도 원본 경로와 오류 메시지는 보존한다.
        local_path = ''
        path_error = str(exc)
    return {
        'fp_item_id': item_snapshot.get('id'),
        'gds_path': item_snapshot.get('gds_path'),
        'scan_mode': item_snapshot.get('scan_mode'),
        'local_path': local_path,
        'path_error': path_error,
        'context_data': {'item': item_snapshot, 'raw': raw_snapshot},
        'destination_id': destination.get('id'),
        'destination_name': destination.get('name') or '',
    }


def make_request_log(
    destination: dict[str, Any], item: dict[str, Any], raw: dict[str, Any],
    method: str, url: str, headers: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None, body: Any = None,
) -> dict[str, Any]:
    """비밀정보를 마스킹한 공통 요청 로그를 만든다."""
    log_data = get_event_context(destination, item, raw)
    request_url = str(url or '')
    if params:
        parts = urlsplit(request_url)
        combined_query = parse_qsl(parts.query, keep_blank_values=True)
        combined_query.extend(parse_qsl(
            urlencode(params, doseq=True), keep_blank_values=True,
        ))
        request_url = urlunsplit((
            parts.scheme, parts.netloc, parts.path,
            urlencode(combined_query, doseq=True), parts.fragment,
        ))
    log_data.update({
        'status': 'ERROR',
        'status_code': None,
        'request_method': str(method or 'GET').upper(),
        'request_url': mask_sensitive_url(request_url),
        'request_headers': mask_sensitive_headers(headers or {}),
        'request_body': truncate_text(mask_sensitive_text(
            json.dumps(body, ensure_ascii=False) if body is not None else ''
        )),
        'response_data': '',
        'error_message': '',
        'elapsed_ms': 0,
    })
    return log_data


def update_request_log(
    log_data: dict[str, Any], status_code: int, response_text: str,
    response_headers: dict[str, str], started_at: float,
) -> dict[str, Any]:
    """HTTP 응답을 공통 실행 로그 구조에 반영한다."""
    log_data['status_code'] = status_code
    log_data['status'] = 'SUCCESS' if 200 <= status_code < 300 else 'FAIL'
    log_data['response_data'] = truncate_text(mask_sensitive_text(response_text))
    try:
        response_payload = json.loads(response_text or '')
    except (TypeError, ValueError):
        response_payload = None
    if (
        200 <= status_code < 300
        and isinstance(response_payload, dict)
        and response_payload.get('success') is False
    ):
        detail = next((
            str(response_payload[key]).strip()
            for key in ('message', 'error', 'detail')
            if response_payload.get(key) not in (None, '')
        ), '응답 본문에서 success=false를 반환했습니다.')
        log_data['status'] = 'FAIL'
        log_data['error_message'] = format_dispatch_error(
            'FAIL', detail, status_code=status_code,
        )
    if status_code < 200 or status_code >= 300:
        log_data['error_message'] = format_dispatch_error(
            log_data['status'], status_code=status_code,
        )
    log_data['elapsed_ms'] = int((time.monotonic() - started_at) * 1000)
    if status_code in (429, 503):
        retry_after, retry_source, retry_candidates = extract_retry_after_details(
            SimpleNamespace(headers=response_headers), body_text=response_text,
        )
        if retry_after > 0:
            log_data['retry_after'] = retry_after
        log_data['rate_limited'] = True
        log_data['retry_after_source'] = retry_source
        log_data['retry_after_candidates'] = retry_candidates
    return log_data


def make_failure_log(
    destination: dict[str, Any], item: dict[str, Any], raw: dict[str, Any],
    method: str, url: str, headers: dict[str, Any] | None,
    body: Any, exc: Exception, started_at: float,
) -> dict[str, Any]:
    """연결·파싱 오류의 민감정보를 마스킹한 실패 로그를 만든다."""
    log_data = make_request_log(
        destination, item, raw, method, url, headers=headers, body=body,
    )
    if isinstance(exc, requests.exceptions.SSLError):
        log_data['status'] = 'ERROR'
    elif isinstance(exc, requests.Timeout):
        log_data['status'] = 'TIMEOUT'
    elif isinstance(exc, requests.ConnectionError):
        log_data['status'] = 'NETWORK_ERROR'
    log_data['error_message'] = format_dispatch_error(
        log_data['status'], exc,
    )
    log_data['elapsed_ms'] = int((time.monotonic() - started_at) * 1000)
    return log_data
