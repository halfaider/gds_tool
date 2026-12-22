import json
import math
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import deepcopy
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from ..domain.hosts import (
    DestinationHostResolutionError,
    ResolvedDestinationHost,
    resolve_destination_host,
)
from ..utils import MAX_LOG_TEXT_BYTES, truncate_text

MAX_JSON_RESPONSE_BYTES = 16 * 1024 * 1024
_ACTIVE_DISPATCH_DEADLINE: ContextVar[float | None] = ContextVar(
    'gds_dispatch_deadline', default=None,
)

__all__ = [
    'extract_remaining_reset_after',
    'extract_retry_after',
    'extract_retry_after_details',
    'format_dispatch_error',
    'get_header_value',
    'is_sensitive_key',
    'join_url',
    'mask_sensitive_headers',
    'mask_sensitive_template',
    'mask_sensitive_text',
    'mask_sensitive_url',
    'parse_float',
    'read_response_limited',
    'request_json',
    'restore_sanitized_server_config',
    'restore_sensitive_template',
    'restore_sensitive_url',
    'send_http_request',
]
SENSITIVE_HEADER_KEYS = {
    'authorization', 'proxy-authorization', 'www-authenticate',
    'x-plex-token', 'x-api-key', 'api-key', 'apikey', 'x-auth-token',
    'cookie', 'set-cookie', 'x-auth-key',
}
SENSITIVE_KEY_PARTS = (
    'token', 'secret', 'password', 'passwd', 'api-key', 'apikey',
    'api_key', 'access-key', 'private-key', 'authorization', 'cookie',
    'credential', 'signature', 'jwt', 'session-id', 'sessionid',
)


def get_header_value(
    headers: dict[str, Any] | None,
    name: str,
) -> str:
    """헤더 이름을 대소문자 구분 없이 조회하고 비어 있지 않은 값을 반환한다."""
    if not isinstance(headers, dict):
        return ''
    normalized_name = str(name or '').strip().casefold()
    if not normalized_name:
        return ''
    for key, value in headers.items():
        if str(key).strip().casefold() != normalized_name or value is None:
            continue
        normalized_value = str(value).strip()
        if normalized_value:
            return normalized_value
    return ''


@contextmanager
def dispatch_deadline(timeout_seconds: float) -> Iterator[float]:
    """하나의 Destination 실행에서 공유하는 monotonic 마감 시각을 설정한다."""
    timeout = max(0.001, float(timeout_seconds or 0.001))
    now = time.monotonic()
    candidate = now + timeout
    current = _ACTIVE_DISPATCH_DEADLINE.get()
    deadline = min(current, candidate) if current is not None else candidate
    token = _ACTIVE_DISPATCH_DEADLINE.set(deadline)
    try:
        yield deadline
    finally:
        _ACTIVE_DISPATCH_DEADLINE.reset(token)


def get_dispatch_deadline_remaining() -> float | None:
    """현재 Destination 실행 deadline까지 남은 초를 반환한다."""
    deadline = _ACTIVE_DISPATCH_DEADLINE.get()
    if deadline is None:
        return None
    return max(0.0, deadline - time.monotonic())


def _limit_timeout_to_deadline(timeout: Any) -> Any:
    """현재 요청 timeout을 실행 전체의 남은 시간 이하로 제한한다."""
    deadline = _ACTIVE_DISPATCH_DEADLINE.get()
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise requests.Timeout('Destination 전체 실행 제한 시간을 초과했습니다.')
    if isinstance(timeout, tuple):
        return tuple(min(float(value), remaining) for value in timeout)
    try:
        return min(float(timeout), remaining)
    except (TypeError, ValueError, OverflowError):
        return remaining


def _raise_if_dispatch_deadline_expired() -> None:
    """응답 스트림 처리 중 실행 전체 마감 시간을 넘겼는지 확인한다."""
    deadline = _ACTIVE_DISPATCH_DEADLINE.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise requests.Timeout('Destination 전체 실행 제한 시간을 초과했습니다.')


def join_url(base_url: str, path: str) -> str:
    """기본 URL의 Query String을 유지하면서 API 경로를 덧붙인다."""
    parts = urlsplit(base_url)
    return urlunsplit((
        parts.scheme,
        parts.netloc,
        parts.path.rstrip('/') + '/' + path.lstrip('/'),
        parts.query,
        '',
    ))


def is_sensitive_key(key: Any) -> bool:
    """키 이름을 기준으로 인증 비밀정보 포함 여부를 판별한다."""
    raw_key = str(key or '').strip()
    normalized = re.sub(r'([a-z0-9])([A-Z])', r'\1-\2', raw_key)
    normalized = normalized.lower().replace('_', '-')
    if normalized in SENSITIVE_HEADER_KEYS or normalized in ('auth', 'session', 'jwt'):
        return True
    return any(part in normalized for part in SENSITIVE_KEY_PARTS)


def restore_sanitized_server_config(
    sanitized: Any,
    original: Any,
) -> Any:
    """마스킹된 서버 설정의 비밀값을 기존 설정에서 재귀적으로 복원한다."""
    if isinstance(sanitized, dict):
        original_values = original if isinstance(original, dict) else {}
        restored = {}
        configured_fields = {}

        for key, value in sanitized.items():
            if isinstance(key, str) and key.endswith('_configured'):
                sensitive_key = key[:-len('_configured')]
                if is_sensitive_key(sensitive_key):
                    configured_fields[sensitive_key] = value is True
                    continue

            restored[key] = restore_sanitized_server_config(
                value,
                original_values.get(key),
            )

        for sensitive_key, is_configured in configured_fields.items():
            if not is_configured:
                continue
            provided_secret = restored.get(sensitive_key)
            if provided_secret is not None and not (
                isinstance(provided_secret, str) and not provided_secret.strip()
            ):
                continue
            original_secret = original_values.get(sensitive_key)
            if original_secret:
                restored[sensitive_key] = deepcopy(original_secret)

        return restored

    if isinstance(sanitized, list):
        original_values = original if isinstance(original, list) else []
        return [
            restore_sanitized_server_config(
                value,
                original_values[index] if index < len(original_values) else None,
            )
            for index, value in enumerate(sanitized)
        ]

    return sanitized


def _mask_unstructured_text(text: str) -> str:
    """JSON 외부의 URL·토큰·비밀번호 패턴을 마스킹한다."""
    text = re.sub(
        r'https?://[^\s"<>]+',
        lambda match: mask_sensitive_url(match.group(0)),
        text,
    )
    text = re.sub(
        r'(?i)(["\']?(?:authorization|auth|api[-_]?key|apikey|access[-_]?token|refresh[-_]?token|token|password|passwd|secret|client[-_]?secret|cookie|credential|signature|jwt|session(?:[-_]?id)?|api[-_]?key)["\']?\s*[:=]\s*)((?:Bearer|Basic|Token)\s+)?(["\']?)[^&;,\s"\'<>]+={0,2}',
        lambda match: match.group(1) + (match.group(2) or '') + match.group(3) + '********',
        text,
    )
    text = re.sub(
        r'(?i)(<(?:authorization|auth|api[-_]?key|apikey|access[-_]?token|refresh[-_]?token|token|password|passwd|secret|client[-_]?secret|cookie|credential|signature|jwt|session(?:[-_]?id)?)\b[^>]*>).*?(</(?:authorization|auth|api[-_]?key|apikey|access[-_]?token|refresh[-_]?token|token|password|passwd|secret|client[-_]?secret|cookie|credential|signature|jwt|session(?:[-_]?id)?)\s*>)',
        r'\1********\2',
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(
        r'(?i)Bearer\s+[A-Za-z0-9._~+/=-]+',
        'Bearer ********',
        text,
    )
    text = re.sub(
        r'(?i)\bBasic\s+[A-Za-z0-9+/]+={0,2}',
        'Basic ********',
        text,
    )
    text = re.sub(
        r'(?i)(/api/webhooks/[^/]+/)[^/?#\s]+',
        lambda match: match.group(1) + '********',
        text,
    )
    return text


def _mask_json_value(value: Any) -> Any:
    """JSON 값의 중첩 구조를 순회하며 민감한 값을 마스킹한다."""
    if isinstance(value, dict):
        return {
            key: ('********' if is_sensitive_key(key) else _mask_json_value(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_mask_json_value(item) for item in value]
    if isinstance(value, str):
        return _mask_unstructured_text(value)
    return value


def mask_sensitive_headers(headers_dict: dict[str, Any]) -> str:
    """HTTP 헤더를 민감정보 마스킹 후 JSON 문자열로 반환한다."""
    if not isinstance(headers_dict, dict):
        return '{}'
    masked = {
        str(key): (
            '********' if is_sensitive_key(key)
            else _mask_unstructured_text(value) if isinstance(value, str)
            else value
        )
        for key, value in headers_dict.items()
    }
    return json.dumps(masked, ensure_ascii=False)


def mask_sensitive_url(url: str | None) -> str:
    """URL 인증정보와 민감한 쿼리 매개변수를 마스킹한다."""
    try:
        parts = urlsplit(str(url or ''))
        query = [
            (key, '********' if is_sensitive_key(key) else value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
        ]
        fragment_pairs = parse_qsl(parts.fragment, keep_blank_values=True)
        if fragment_pairs:
            fragment = urlencode([
                (key, '********' if is_sensitive_key(key) else value)
                for key, value in fragment_pairs
            ], safe='*')
        else:
            fragment = re.sub(
                r'(?i)(^|[&#;])((?:access[-_]?token|refresh[-_]?token|token|api[-_]?key|secret|password|auth(?:orization)?))='
                r'([^&#;]*)',
                r'\1\2=********',
                parts.fragment,
            )
        path = re.sub(
            r'(?i)(/api/webhooks/[^/]+/)[^/?#]+',
            lambda match: match.group(1) + '********',
            parts.path,
        )
        path = re.sub(
            r'(?i)(/bot)[^/]+(/)',
            lambda match: match.group(1) + '********' + match.group(2),
            path,
        )
        netloc = parts.netloc
        if '@' in netloc:
            host = netloc.rsplit('@', 1)[-1]
            netloc = '********@' + host
        return urlunsplit((parts.scheme, netloc, path, urlencode(query, safe='*'), fragment))
    except Exception:
        return '[URL masked]'


def restore_sensitive_url(masked_url: str | None, original_url: str | None) -> str:
    """수정하지 않은 URL 인증정보와 민감한 Query 값을 기존 값으로 복원한다."""
    value = str(masked_url or '')
    original = str(original_url or '')
    if not original:
        return value
    if value == mask_sensitive_url(original):
        return original

    try:
        original_parts = urlsplit(original)
        edited_parts = urlsplit(value)
        if (
            original_parts.scheme.lower() != edited_parts.scheme.lower()
            or (original_parts.hostname or '').lower()
            != (edited_parts.hostname or '').lower()
            or original_parts.port != edited_parts.port
        ):
            return value

        original_query = parse_qsl(
            original_parts.query, keep_blank_values=True,
        )
        edited_query = parse_qsl(
            edited_parts.query, keep_blank_values=True,
        )
        original_values: dict[str, list[str]] = {}
        for key, item in original_query:
            if is_sensitive_key(key):
                original_values.setdefault(key.lower(), []).append(item)

        occurrence_counts: dict[str, int] = {}
        restored_query = []
        query_changed = False
        for key, item in edited_query:
            normalized_key = key.lower()
            occurrence = occurrence_counts.get(normalized_key, 0)
            occurrence_counts[normalized_key] = occurrence + 1
            saved_values = original_values.get(normalized_key, [])
            if (
                is_sensitive_key(key)
                and item == '********'
                and occurrence < len(saved_values)
            ):
                item = saved_values[occurrence]
                query_changed = True
            restored_query.append((key, item))

        netloc = edited_parts.netloc
        netloc_changed = False
        if '@' in original_parts.netloc and '@' in netloc:
            original_userinfo = original_parts.netloc.rsplit('@', 1)[0]
            edited_userinfo, edited_host = netloc.rsplit('@', 1)
            if edited_userinfo == '********':
                netloc = f'{original_userinfo}@{edited_host}'
                netloc_changed = True

        path = edited_parts.path
        path_changed = False
        for pattern in (
            r'(?i)(/api/webhooks/[^/]+/)([^/?#]+)',
            r'(?i)(/bot)([^/]+)(/)',
        ):
            original_match = re.search(pattern, original_parts.path)
            edited_match = re.search(pattern, path)
            if not original_match or not edited_match:
                continue
            if (
                original_match.group(1) == edited_match.group(1)
                and edited_match.group(2) == '********'
            ):
                start, end = edited_match.span(2)
                path = path[:start] + original_match.group(2) + path[end:]
                path_changed = True

        if not (query_changed or netloc_changed or path_changed):
            return value
        query = (
            urlencode(restored_query, safe='*')
            if query_changed else edited_parts.query
        )
        return urlunsplit((
            edited_parts.scheme,
            netloc,
            path,
            query,
            edited_parts.fragment,
        ))
    except (TypeError, ValueError):
        return value


_TEMPLATE_ASSIGNMENT_PATTERNS = (
    re.compile(
        r'(?P<key_quote>["\'])(?P<key>[^"\']+)(?P=key_quote)\s*[:=]\s*'
        r'(?P<value_quote>["\'])(?P<value>.*?)(?P=value_quote)',
        re.DOTALL,
    ),
    re.compile(
        r'(?P<key>[A-Za-z][A-Za-z0-9_.-]*)\s*[:=]\s*'
        r'(?P<value_quote>["\'])(?P<value>.*?)(?P=value_quote)',
        re.DOTALL,
    ),
    re.compile(
        r'(?P<key>[A-Za-z][A-Za-z0-9_.-]*)\s*[:=]\s*'
        r'(?P<value>\{\{.*?\}\}|\{%.*?%\}|[^\r\n,;&}\]]+)',
        re.DOTALL,
    ),
    re.compile(
        r'<(?P<key>[A-Za-z][A-Za-z0-9_.-]*)\b[^>]*>'
        r'(?P<value>.*?)</(?P=key)\s*>',
        re.IGNORECASE | re.DOTALL,
    ),
)


def _find_sensitive_template_values(
    template: str,
) -> list[tuple[int, int, str, str, int]]:
    """템플릿에서 민감한 키에 연결된 값과 키별 순번을 찾는다."""
    matches = []
    occupied_spans = set()
    for pattern in _TEMPLATE_ASSIGNMENT_PATTERNS:
        for match in pattern.finditer(template):
            key = match.group('key')
            if not is_sensitive_key(key):
                continue
            start, end = match.span('value')
            if start == end or (start, end) in occupied_spans:
                continue
            if any(
                start < existing_end and end > existing_start
                for existing_start, existing_end in occupied_spans
            ):
                continue
            occupied_spans.add((start, end))
            matches.append((start, end, key, match.group('value'), 0))

    matches.sort(key=lambda item: item[0])
    key_counts: dict[str, int] = {}
    indexed_matches = []
    for start, end, key, value, _index in matches:
        normalized_key = key.strip().lower().replace('_', '-')
        occurrence = key_counts.get(normalized_key, 0)
        key_counts[normalized_key] = occurrence + 1
        indexed_matches.append((start, end, normalized_key, value, occurrence))
    return indexed_matches


def _mask_template_value(value: str) -> str:
    """민감한 템플릿 값을 인증 방식 접두사만 남기고 마스킹한다."""
    leading_length = len(value) - len(value.lstrip())
    trailing_length = len(value) - len(value.rstrip())
    leading = value[:leading_length]
    trailing = value[len(value) - trailing_length:] if trailing_length else ''
    content = value.strip()
    scheme = re.match(r'(?i)^(?:bearer|basic|token)\s+', content)
    masked = (scheme.group(0) if scheme else '') + '********'
    return leading + masked + trailing


def mask_sensitive_template(template: str | None) -> str:
    """템플릿의 민감한 값만 마스킹하고 나머지 서식과 표현식을 보존한다."""
    value = str(template or '')
    replacements = []
    for start, end, _key, original_value, _occurrence in (
        _find_sensitive_template_values(value)
    ):
        replacements.append((start, end, _mask_template_value(original_value)))
    for start, end, replacement in reversed(replacements):
        value = value[:start] + replacement + value[end:]

    value = re.sub(
        r'https?://[^\s"<>]+',
        lambda match: mask_sensitive_url(match.group(0)),
        value,
    )
    value = re.sub(
        r'(?i)Bearer\s+[A-Za-z0-9._~+/=-]+',
        'Bearer ********',
        value,
    )
    return re.sub(
        r'(?i)(/api/webhooks/[^/]+/)[^/?#\s]+',
        lambda match: match.group(1) + '********',
        value,
    )


def _is_masked_template_value(value: str) -> bool:
    """템플릿 값이 저장된 비밀정보를 유지하기 위한 마스킹 값인지 판별한다."""
    return bool(re.fullmatch(
        r'(?i)(?:(?:bearer|basic|token)\s+)?\*{4,}',
        value.strip(),
    ))


def restore_sensitive_template(
    masked_template: str | None, original_template: str | None,
) -> str:
    """수정하지 않은 민감 항목만 기존 템플릿 값으로 복원한다."""
    value = str(masked_template or '')
    original = str(original_template or '')
    if not original:
        return value
    if value == mask_sensitive_template(original):
        return original

    original_values = {
        (key, occurrence): secret
        for _start, _end, key, secret, occurrence in (
            _find_sensitive_template_values(original)
        )
    }
    replacements = []
    for start, end, key, current_value, occurrence in (
        _find_sensitive_template_values(value)
    ):
        if not _is_masked_template_value(current_value):
            continue
        original_value = original_values.get((key, occurrence))
        if original_value is not None:
            replacements.append((start, end, original_value))

    for start, end, replacement in reversed(replacements):
        value = value[:start] + replacement + value[end:]

    # 템플릿 내부 URL의 인증정보와 Query String도 같은 서버라면 복원한다.
    url_pattern = r'https?://[^\s"\'<>]+'
    for original_url in re.findall(url_pattern, original):
        for match in re.finditer(url_pattern, value):
            restored_url = restore_sensitive_url(match.group(0), original_url)
            if restored_url != match.group(0):
                start, end = match.span()
                value = value[:start] + restored_url + value[end:]
                break
    return value


def mask_sensitive_text(value: Any) -> str:
    """문자열 또는 JSON 본문의 민감정보를 마스킹한다."""
    if value is None:
        return ''
    text = str(value)
    try:
        parsed = json.loads(text)
        masked = _mask_json_value(parsed)
        if masked == parsed:
            return text
        return json.dumps(masked, ensure_ascii=False)
    except (ValueError, TypeError):
        return _mask_unstructured_text(text)


def format_dispatch_error(
    status: str, message: Any = None, status_code: int | None = None,
) -> str:
    """모든 Destination의 실행 오류 메시지를 동일한 형식으로 만든다."""
    normalized_status = str(status or 'ERROR').upper()
    code = None
    try:
        code = int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        code = None

    if code is not None and not 200 <= code < 300:
        prefix = f'HTTP {code}'
        if not message:
            try:
                message = HTTPStatus(code).phrase
            except ValueError:
                message = 'HTTP request failed'
    elif normalized_status == 'TIMEOUT':
        prefix = 'TIMEOUT'
    elif normalized_status == 'NETWORK_ERROR':
        prefix = 'NETWORK_ERROR'
    else:
        prefix = 'ERROR'

    detail = mask_sensitive_text(message).strip() if message is not None else ''
    if code is not None and not 200 <= code < 300:
        detail = re.sub(rf'^HTTP\s+{code}\s*:?\s*', '', detail, flags=re.IGNORECASE)
        detail = re.sub(rf'^{code}\s+', '', detail)
    return truncate_text(f'{prefix}: {detail}' if detail else prefix)


def read_response_limited(
    resp: requests.Response, max_bytes: int = MAX_LOG_TEXT_BYTES,
) -> str:
    """응답 스트림을 바이트 한도 내에서 읽고 초과 시 잘림 표시를 추가한다."""
    _raise_if_dispatch_deadline_expired()
    chunks = []
    total = 0
    truncated = False
    suffix = '\n...[truncated]'
    content_limit = max(0, max_bytes - len(suffix.encode('utf-8')))
    for chunk in resp.iter_content(chunk_size=8192):
        _raise_if_dispatch_deadline_expired()
        if not chunk:
            continue
        remaining = content_limit - total
        if remaining <= 0:
            truncated = True
            break
        if len(chunk) > remaining:
            chunks.append(chunk[:remaining])
            total += remaining
            truncated = True
            break
        chunks.append(chunk)
        total += len(chunk)
    _raise_if_dispatch_deadline_expired()
    raw = b''.join(chunks)
    encoding = getattr(resp, 'encoding', None) or 'utf-8'
    try:
        text = raw.decode(encoding, errors='replace')
    except LookupError:
        text = raw.decode('utf-8', errors='replace')
    return text + (suffix if truncated else '')


def parse_float(val: Any) -> float | None:
    """유한한 실수만 반환하고 변환 불가·무한대·NaN은 제외한다."""
    try:
        number = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def extract_retry_after_details(
    resp: requests.Response, max_backoff: float = 3600.0,
    body_text: str | None = None,
) -> tuple[float, str, dict[str, Any]]:
    """429/503 응답에서 대기 시간과 선택 출처, 후보 값을 함께 반환한다."""
    headers = {str(k).lower(): str(v) for k, v in (getattr(resp, 'headers', None) or {}).items()}
    candidates: dict[str, Any] = {}
    parsed: list[tuple[str, float]] = []
    shared_rate_limit = (
        getattr(resp, 'status_code', None) == 429
        and headers.get('x-ratelimit-scope', '').lower() == 'shared'
    )

    # 공유 리소스 429는 일반 버킷의 Reset 값이 재시도 시점을 나타내지 않는다.
    retry_after_hdr = headers.get('retry-after')
    if retry_after_hdr:
        candidates['retry_after_header'] = retry_after_hdr
        sec = parse_float(retry_after_hdr.strip())
        if sec is not None:
            parsed.append(('Retry-After', sec))
        else:
            with suppress(Exception):
                dt = parsedate_to_datetime(retry_after_hdr.strip())
                parsed.append(('Retry-After(date)', dt.timestamp() - time.time()))

    for key in ('x-ratelimit-reset-after', 'ratelimit-reset'):
        raw_value = headers.get(key)
        if raw_value is not None:
            candidates[key] = raw_value
        sec = parse_float(raw_value)
        if sec is not None and not shared_rate_limit:
            parsed.append((key, sec))

    reset_raw = headers.get('x-ratelimit-reset')
    if reset_raw is not None:
        candidates['x-ratelimit-reset'] = reset_raw
    reset_ts = parse_float(reset_raw)
    if (
        reset_ts is not None
        and reset_ts > 1_000_000_000
        and not shared_rate_limit
    ):
        parsed.append(('x-ratelimit-reset', reset_ts - time.time()))

    with suppress(Exception):
        body = json.loads(body_text) if body_text is not None else resp.json()
        if isinstance(body, dict):
            for key in ('retry_after', 'retryAfter'):
                if key in body:
                    candidates[f'body.{key}'] = body[key]
                sec = parse_float(body.get(key))
                if sec is not None:
                    parsed.append((f'body.{key}', sec))
            params = body.get('parameters')
            if isinstance(params, dict):
                if 'retry_after' in params:
                    candidates['body.parameters.retry_after'] = params['retry_after']
                sec = parse_float(params.get('retry_after'))
                if sec is not None:
                    parsed.append(('body.parameters.retry_after', sec))

    if parsed:
        source, seconds = parsed[0]
        return min(max(seconds, 0.1), float(max_backoff)), source, candidates

    return 0.0, 'not_provided', candidates


def extract_retry_after(
    resp: requests.Response, max_backoff: float = 3600.0,
    body_text: str | None = None,
) -> float:
    """429/503 응답에서 재시도 대기 시간(초)을 추출한다."""
    wait_seconds, _, _ = extract_retry_after_details(
        resp, max_backoff=max_backoff, body_text=body_text,
    )
    return wait_seconds


def extract_remaining_reset_after(
    resp: requests.Response, max_backoff: float = 3600.0,
) -> float:
    """성공 응답에서도 남은 버킷이 0이면 선제 쿨다운 시간(초)을 반환한다."""
    headers = {str(k).lower(): str(v) for k, v in (getattr(resp, 'headers', None) or {}).items()}
    rem = parse_float(headers.get('x-ratelimit-remaining') or headers.get('ratelimit-remaining'))
    if rem is not None and rem <= 0:
        for key in ('x-ratelimit-reset-after', 'ratelimit-reset'):
            sec = parse_float(headers.get(key))
            if sec is not None and sec > 0:
                return min(sec, float(max_backoff))

        reset_ts = parse_float(headers.get('x-ratelimit-reset'))
        if reset_ts is not None and reset_ts > 1_000_000_000:
            remaining = max(0.0, reset_ts - time.time())
            return min(remaining, float(max_backoff))
    return 0.0


class _PinnedHostAdapter(requests.adapters.HTTPAdapter):
    """검증된 IP로만 연결하고 Host·TLS SNI는 원래 hostname으로 유지한다.

    URL 자체는 바꾸지 않으므로 requests가 만드는 Host 헤더는 원래
    hostname을 유지하고, HTTPS에서는 server_hostname과 assert_hostname을
    원래 hostname으로 지정해 SNI와 인증서 검증을 그대로 수행한다.
    """

    def __init__(self, resolved: ResolvedDestinationHost) -> None:
        super().__init__()
        self._resolved = resolved
        self._pinned_address = resolved.addresses[0]

    def _validate_request_target(self, request: Any) -> None:
        parts = urlsplit(request.url or '')
        host = (parts.hostname or '').rstrip('.').lower()
        port = parts.port or (443 if parts.scheme.lower() == 'https' else 80)
        if (
            parts.scheme.lower() != self._resolved.scheme
            or host != self._resolved.hostname
            or port != self._resolved.port
        ):
            raise ValueError(
                'Destination 요청 대상이 검증된 호스트와 일치하지 않습니다.'
            )

    def get_connection_with_tls_context(
        self, request: Any, verify: Any,
        proxies: dict[str, str] | None = None, cert: Any = None,
    ) -> Any:
        if proxies:
            raise ValueError(
                'Destination 요청에는 프록시를 사용할 수 없습니다.'
            )
        self._validate_request_target(request)
        host_params, pool_kwargs = self.build_connection_pool_key_attributes(
            request, verify, cert,
        )
        host_params['host'] = self._pinned_address
        if self._resolved.scheme == 'https':
            pool_kwargs['assert_hostname'] = self._resolved.hostname
            pool_kwargs['server_hostname'] = self._resolved.hostname
        return self.poolmanager.connection_from_host(
            **host_params, pool_kwargs=pool_kwargs,
        )

    def send(self, request: Any, **kwargs: Any) -> requests.Response:
        self._validate_request_target(request)
        if 'host' not in request.headers:
            default_port = 443 if self._resolved.scheme == 'https' else 80
            host_header = self._resolved.hostname
            if ':' in host_header and not host_header.startswith('['):
                host_header = f'[{host_header}]'
            if self._resolved.port != default_port:
                host_header = f'{host_header}:{self._resolved.port}'
            request.headers['Host'] = host_header
        last_error: Exception | None = None
        for address in self._resolved.addresses:
            self._pinned_address = address
            try:
                attempt_kwargs = dict(kwargs)
                attempt_kwargs['timeout'] = _limit_timeout_to_deadline(
                    attempt_kwargs.get('timeout'),
                )
                return super().send(request, **attempt_kwargs)
            except (requests.ConnectionError, requests.Timeout) as exc:
                if not _is_connect_failure(exc):
                    raise
                last_error = exc
        assert last_error is not None
        raise last_error


def _is_connect_failure(exc: BaseException) -> bool:
    """요청 전송 전에 연결 단계에서 실패했는지 판별한다."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (NewConnectionError, ConnectTimeoutError)):
            return True
        reason = getattr(current, 'reason', None)
        if isinstance(reason, BaseException) and _is_connect_failure(reason):
            return True
        current = current.__cause__ or current.__context__
    return False


def _send_pinned_request(
    method: str, url: str,
    session: requests.Session | None = None, **kwargs: Any,
) -> requests.Response:
    """호스트를 한 번 해석·검증하고 그 IP로 고정해 요청을 보낸다.

    프록시를 거치면 프록시가 DNS를 다시 해석하므로 환경 프록시를 사용하지
    않는다. 전달된 Session의 헤더·쿠키·인증 정보는 복사해 사용하고,
    응답 쿠키는 원래 Session으로 되돌린다.
    """
    try:
        resolved = resolve_destination_host(url)
    except DestinationHostResolutionError as exc:
        raise requests.ConnectionError(str(exc)) from exc
    _raise_if_dispatch_deadline_expired()
    adapter = _PinnedHostAdapter(resolved)
    pinned_session = requests.Session()
    pinned_session.trust_env = False
    if session is not None:
        pinned_session.headers.update(session.headers)
        pinned_session.cookies.update(session.cookies)
        pinned_session.auth = session.auth
        pinned_session.params = dict(session.params or {})
    pinned_session.mount('http://', adapter)
    pinned_session.mount('https://', adapter)
    response = pinned_session.request(method, url, **kwargs)
    if session is not None:
        session.cookies.update(response.cookies)
    return response


def send_http_request(
    method: str, url: str, *, headers: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None, body_type: str = 'none',
    body: Any = None, timeout: int = 10,
    verify_ssl: bool = True, stream: bool = False,
    allow_redirects: bool = False,
) -> requests.Response:
    """HTTP Destination과 Rclone이 공통으로 사용하는 요청 전송 함수."""
    request_kwargs: dict[str, Any] = {
        'headers': headers or None,
        'params': params or None,
        'timeout': timeout,
        'verify': verify_ssl,
        'stream': stream,
        'allow_redirects': allow_redirects,
    }
    request_kwargs['timeout'] = _limit_timeout_to_deadline(timeout)
    if body_type == 'json':
        request_kwargs['json'] = body
    elif body_type in ('form', 'raw'):
        request_kwargs['data'] = body
    elif body_type != 'none':
        raise ValueError(f'지원하지 않는 Body 형식입니다: {body_type}')
    return _send_pinned_request(method, url, **request_kwargs)


def request_json(
    method: str, url: str, *, headers: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None, body: Any = None,
    timeout: int = 10, verify_ssl: bool = True,
    session: requests.Session | None = None,
) -> tuple[int, Any, str, dict[str, str]]:
    """JSON 요청을 보내고 상태 코드·본문·헤더를 반환한다.

    전달된 Session을 재사용하며, 응답만 여기서 닫는다. Session의 생명주기는
    호출자가 관리한다.
    """
    kwargs: dict[str, Any] = {
        'headers': headers or None,
        'params': params or None,
        'timeout': max(1, min(300, int(timeout or 10))),
        'verify': bool(verify_ssl),
        'allow_redirects': False,
        'stream': True,
    }
    kwargs['timeout'] = _limit_timeout_to_deadline(kwargs['timeout'])
    if body is not None:
        kwargs['json'] = body

    response = _send_pinned_request(method, url, session=session, **kwargs)
    try:
        status_code = int(response.status_code)
        response_body = read_response_limited(
            response, max_bytes=MAX_JSON_RESPONSE_BYTES,
        )
        if response_body.endswith('\n...[truncated]'):
            raise ValueError(
                'JSON API 응답이 허용 크기(16 MiB)를 초과했습니다.'
            )
        response_text = truncate_text(response_body)
        response_headers = {
            str(key): str(value)
            for key, value in (getattr(response, 'headers', None) or {}).items()
        }
        try:
            response_json = json.loads(response_body)
        except (TypeError, ValueError):
            response_json = {}
        if not isinstance(response_json, (dict, list)):
            response_json = {}
        return status_code, response_json, response_text, response_headers
    finally:
        response.close()


# 이 파일에는 HTTP 전송과 응답 처리만 둔다.
