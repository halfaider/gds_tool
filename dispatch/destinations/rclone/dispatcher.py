"""Rclone RC VFS Destination 전용 실행 로직."""

import json
import posixpath
import time
from collections.abc import Mapping
from typing import Any

import requests

from ....setup import P
from ...config.template import TemplateRenderer, validate_dispatch_path
from ...config.url import validate_destination_url
from ...domain.metadata import normalize_event_metadata
from ...domain.paths import get_folder_buffer_key
from ...transport.http import (
    extract_retry_after,
    format_dispatch_error,
    join_url,
    mask_sensitive_headers,
    mask_sensitive_template,
    mask_sensitive_text,
    mask_sensitive_url,
    read_response_limited,
    send_http_request,
)
from ...utils import format_dispatch_log_context, truncate_text
from ..base import BaseDispatcher
from ..request import prepare_step_request


class _RcloneRequestData(dict):
    """이벤트별 요청 문맥을 JSON 본문에 포함하지 않고 함께 전달한다."""

    def __init__(
        self, payload: dict[str, Any], destination: dict[str, Any],
        item: dict[str, Any],
    ) -> None:
        super().__init__(payload)
        self.destination_dict = destination
        self.item_dict = item


class RcloneVFSRefreshError(RuntimeError):
    def __init__(
        self, message: str, status_code: int | None = None,
        request_url: str = '', failure_status: str = 'ERROR',
        retry_after: float = 0.0,
        request_headers: str | None = None,
        request_body: str | None = None,
        response_data: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Rclone VFS 요청 오류의 HTTP, 재시도 및 로그 정보를 보관한다."""
        super().__init__(message)
        self.detail = str(detail if detail is not None else message)
        self.status_code = status_code
        self.request_url = request_url
        self.failure_status = failure_status
        self.request_headers = request_headers
        self.request_body = request_body
        self.response_data = response_data
        try:
            self.retry_after = max(0.0, float(retry_after or 0))
        except (TypeError, ValueError):
            self.retry_after = 0.0


def _get_request_log_from_error(exc: Exception) -> dict[str, str | None]:
    """예외에 보관된 실패 요청·응답 상세를 로그 필드로 반환한다."""
    return {
        'request_headers': getattr(exc, 'request_headers', None),
        'request_body': getattr(exc, 'request_body', None),
        'response_data': getattr(exc, 'response_data', None),
    }


def _make_rclone_batch_failure_body(
    operations: list[dict[str, Any]], failed_request_body: str | None,
) -> str | None:
    """배치에서 완료한 작업과 마지막 실패 요청을 하나의 로그 본문으로 묶는다."""
    failure_body = None
    if failed_request_body:
        try:
            failure_body = json.loads(failed_request_body)
        except (TypeError, ValueError):
            failure_body = failed_request_body

    if operations and failure_body is not None:
        payload = {
            'completed_operations': operations,
            'failed_request': failure_body,
        }
    elif failure_body is not None:
        payload = failure_body
    elif operations:
        payload = {'completed_operations': operations}
    else:
        return None
    return truncate_text(mask_sensitive_text(json.dumps(payload, ensure_ascii=False)))


def _is_rclone_path_error(message: Any) -> bool:
    """예외 메시지가 경로 누락 또는 VFS 캐시 관련 오류인지 판별한다."""
    message = str(message or '').lower()
    return any(marker in message for marker in (
        'path not found',
        'directory not found',
        'file not found',
        'file does not exist',
        'directory does not exist',
        'no such file',
        'no such directory',
        'path does not exist',
        'unknown path',
        'not cached',
        'not in cache',
        'invalid argument',
    ))


def _post_rclone_vfs(
    endpoint: str, request_data: dict[str, Any],
    timeout: int, endpoint_name: str,
    destination_dict: dict[str, Any] | None = None,
    item_dict: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any], dict[str, str | None]]:
    """Rclone RC VFS 요청과 응답을 수집하고 성공 시 상세 로그 정보를 반환한다."""
    destination_dict = dict(
        destination_dict
        or getattr(request_data, 'destination_dict', None)
        or {'preset_key': 'rclone'}
    )
    destination_dict.setdefault('_dispatch_type', 'rclone')
    item_dict = dict(item_dict or getattr(request_data, 'item_dict', None) or {})
    request_payload = dict(request_data)
    request_headers = {'Content-Type': 'application/json'}
    prepared = prepare_step_request(
        destination_dict, endpoint_name, item_dict, {},
        headers=request_headers, body=request_payload,
        timeout=timeout,
        verify_ssl=bool(destination_dict.get('verify_ssl', True)),
        protected_headers=('content-type',),
        protected_body_fields=tuple(
            key for key in request_payload
            if key.casefold().startswith(('file', 'dir'))
        ),
    )
    request_headers = prepared['headers']
    actual_body = prepared['body']
    if not isinstance(actual_body, dict) or not str(actual_body.get('fs') or '').strip():
        raise ValueError('Rclone Body 템플릿에 대상 리모트 fs를 지정해야 합니다.')
    if isinstance(request_data, dict):
        request_data.clear()
        request_data.update(actual_body)
    request_log: dict[str, str | None] = {
        'request_headers': truncate_text(mask_sensitive_headers(request_headers)),
        'request_body': truncate_text(mask_sensitive_text(
            json.dumps(actual_body, ensure_ascii=False)
        )),
        'response_data': None,
    }
    response = None
    try:
        # Rclone RC API는 프로필의 Body 형식 선택과 무관하게 JSON 요청만 사용한다.
        response = send_http_request(
            'POST',
            endpoint,
            headers=request_headers,
            params=prepared['params'],
            body_type='json',
            body=actual_body,
            timeout=prepared['timeout'],
            verify_ssl=prepared['verify_ssl'],
            stream=True,
            # RC 인증정보가 다른 호스트로 전달되지 않도록 리다이렉트를 따르지 않는다.
            allow_redirects=False,
        )
        prepared_headers = getattr(
            getattr(response, 'request', None), 'headers', None,
        )
        if isinstance(prepared_headers, Mapping):
            request_log['request_headers'] = truncate_text(
                mask_sensitive_headers(dict(prepared_headers))
            )

        response_text = read_response_limited(response)
        request_log['response_data'] = truncate_text(
            mask_sensitive_text(response_text)
        )
        try:
            result = json.loads(response_text)
        except (TypeError, ValueError):
            result = None

        if 300 <= response.status_code < 400:
            raise RcloneVFSRefreshError(
                f'Rclone RC 리다이렉트 응답은 허용하지 않습니다. HTTP {response.status_code}',
                status_code=response.status_code,
                request_url=endpoint,
                detail='Rclone RC 리다이렉트 응답은 허용하지 않습니다.',
                **request_log,
            )
        if not response.ok:
            status = 'NETWORK_ERROR' if response.status_code in (502, 503, 504) else 'ERROR'
            detail = (
                str(result.get('error') or result)
                if isinstance(result, dict)
                else response_text[:2048]
            )
            retry_after = (
                extract_retry_after(response, body_text=response_text)
                if response.status_code in (429, 503) else 0.0
            )
            raise RcloneVFSRefreshError(
                f'HTTP {response.status_code}: {detail or response.reason}',
                status_code=response.status_code,
                request_url=endpoint,
                failure_status=status,
                retry_after=retry_after,
                detail=detail or getattr(response, 'reason', ''),
                **request_log,
            )
        if not isinstance(result, dict):
            raise RcloneVFSRefreshError(
                f'Rclone VFS {endpoint_name} 응답 형식이 올바르지 않습니다.',
                status_code=response.status_code,
                request_url=endpoint,
                detail=f'Rclone VFS {endpoint_name} 응답 형식이 올바르지 않습니다.',
                **request_log,
            )
        if result.get('error'):
            raise RcloneVFSRefreshError(
                str(result['error']),
                status_code=response.status_code,
                request_url=endpoint,
                detail=str(result['error']),
                **request_log,
            )
        return response.status_code, result, request_log
    except RcloneVFSRefreshError:
        raise
    except requests.Timeout as exc:
        raise RcloneVFSRefreshError(
            str(exc),
            request_url=endpoint,
            failure_status='TIMEOUT',
            detail=str(exc),
            **request_log,
        ) from exc
    except requests.ConnectionError as exc:
        raise RcloneVFSRefreshError(
            str(exc),
            request_url=endpoint,
            failure_status='NETWORK_ERROR',
            detail=str(exc),
            **request_log,
        ) from exc
    except Exception as exc:
        raise RcloneVFSRefreshError(
            str(exc),
            request_url=endpoint,
            failure_status='ERROR',
            detail=str(exc),
            **request_log,
        ) from exc
    finally:
        if response is not None:
            response.close()


def _make_rclone_refresh_request(
    directory: str | None = None,
) -> dict[str, str]:
    """Rclone VFS refresh 요청의 기본 JSON 데이터를 구성한다."""
    request_data = {
        'recursive': 'false',
    }
    if directory and directory != '.':
        request_data['dir'] = directory
    return request_data


def _log_rclone_vfs_success(
    endpoint_name: str, endpoint: str, status_code: int,
    request_data: dict[str, Any], action_path: str, detail: str = '',
    destination_dict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """성공한 Rclone VFS 요청을 로그에 남기고 공통 결과 구조로 반환한다."""
    P.logger.debug(
        'Rclone VFS %s completed: %s path="%s" status_code=%s%s',
        endpoint_name,
        format_dispatch_log_context(destination_dict or {}),
        action_path,
        status_code,
        f' detail="{detail}"' if detail else '',
    )
    return {
        'status_code': status_code,
        'request_url': endpoint,
        'request_body': request_data,
    }


def _get_rclone_vfs_context(
    item_dict: dict[str, Any], destination_dict: dict[str, Any],
    endpoint_name: str, timeout: int | None = None,
) -> dict[str, Any]:
    """Rclone VFS 요청에 필요한 주소, 경로 및 타임아웃을 준비한다."""
    server_config = destination_dict.get('server_config') or {}
    connection = server_config.get('connection') or {}
    rc_url = validate_destination_url(connection.get('url'))
    mapped_path = TemplateRenderer.apply_path_rules(
        (item_dict or {}).get('gds_path') or '',
        path_rules=destination_dict.get('path_rules'),
    )
    validate_dispatch_path(mapped_path, allow_empty=True)
    if '\\' in mapped_path:
        raise ValueError('Rclone 경로 치환 결과에는 POSIX 경로 구분자를 사용해야 합니다.')
    relative_path = posixpath.normpath('/' + mapped_path.lstrip('/')).lstrip('/') or '.'
    endpoint = join_url(rc_url, f'/vfs/{endpoint_name}')
    request_timeout = timeout or destination_dict.get('timeout') or 60

    return {
        'endpoint': endpoint,
        'relative_path': relative_path,
        'timeout': max(1, min(300, int(request_timeout))),
    }


def _forget_rclone_vfs(
    item_dict: dict[str, Any],
    destination_dict: dict[str, Any],
    timeout: int | None = None,
    allow_missing: bool = False,
) -> dict[str, Any]:
    """삭제 이벤트의 파일 또는 디렉터리를 Rclone VFS에서 forget한다."""
    scan_mode = str((item_dict or {}).get('scan_mode') or '').upper()
    endpoint_name = 'forget'
    context = _get_rclone_vfs_context(item_dict, destination_dict, endpoint_name, timeout)
    endpoint = context['endpoint']
    relative_path = context['relative_path']
    path_key = 'file' if scan_mode == 'REMOVE_FILE' else 'dir'
    request_data = {
        path_key: relative_path,
    }

    request_log: dict[str, str | None] = {}
    try:
        request_data = _RcloneRequestData(request_data, destination_dict, item_dict)
        status_code, result, request_log = _post_rclone_vfs(
            endpoint, request_data, context['timeout'], endpoint_name,
        )
        forgotten = result.get('forgotten')
        if not isinstance(forgotten, list):
            raise RcloneVFSRefreshError(
                'Rclone VFS forget 응답에 forgotten 목록이 없습니다.',
                status_code=status_code,
                request_url=endpoint,
                **request_log,
            )
        if relative_path not in forgotten and not allow_missing:
            raise RcloneVFSRefreshError(
                f'Rclone VFS forget 응답에 대상 경로가 없습니다: {relative_path}',
                status_code=status_code,
                request_url=endpoint,
                **request_log,
            )
        action_path = relative_path
        return _log_rclone_vfs_success(
            endpoint_name, endpoint, status_code, request_data, action_path,
            destination_dict=destination_dict,
        )
    except Exception as exc:
        status_code = getattr(exc, 'status_code', None)
        failure_status = getattr(exc, 'failure_status', 'ERROR')
        if isinstance(exc, requests.Timeout):
            failure_status = 'TIMEOUT'
        elif isinstance(exc, requests.ConnectionError):
            failure_status = 'NETWORK_ERROR'
        error_request_log = _get_request_log_from_error(exc)
        if not any(error_request_log.values()):
            error_request_log = request_log
        P.logger.warning(
            'Rclone VFS %s failed: %s error=%s',
            endpoint_name,
            format_dispatch_log_context(destination_dict),
            mask_sensitive_text(exc),
        )
        raise RcloneVFSRefreshError(
            f'Rclone VFS forget 실패 path="{relative_path}": {mask_sensitive_text(exc)}',
            status_code=status_code,
            request_url=getattr(exc, 'request_url', '') or endpoint,
            failure_status=failure_status,
            retry_after=getattr(exc, 'retry_after', 0.0),
            detail=getattr(exc, 'detail', str(exc)),
            **error_request_log,
        ) from exc


def _forget_rclone_vfs_batch(
    items: list[dict[str, Any]],
    destination_dict: dict[str, Any],
    timeout: int | None = None,
) -> dict[str, Any]:
    """삭제 이벤트의 파일·디렉터리 경로를 하나의 VFS forget 요청으로 무효화한다."""
    if not items:
        raise ValueError('Rclone forget 배치에 처리할 이벤트가 없습니다.')

    payload: dict[str, str] = {}
    forgotten_paths = set()
    seen_paths = set()
    file_index = 0
    dir_index = 0
    first_item = items[0]
    context = _get_rclone_vfs_context(
        first_item, destination_dict, 'forget', timeout,
    )
    endpoint = context['endpoint']
    request_timeout = context['timeout']

    for item in items:
        scan_mode = str(item.get('scan_mode') or '').upper()
        if scan_mode not in ('REMOVE_FILE', 'REMOVE_FOLDER'):
            raise ValueError(
                f'Rclone forget 배치에 삭제 이외의 작업이 포함되었습니다: {scan_mode}'
            )
        item_context = _get_rclone_vfs_context(
            item, destination_dict, 'forget', timeout,
        )
        if item_context['endpoint'] != endpoint:
            raise ValueError('Rclone forget 배치의 요청 주소가 일치하지 않습니다.')

        relative_path = item_context['relative_path']
        path_key = 'file' if scan_mode == 'REMOVE_FILE' else 'dir'
        path_identity = (path_key, relative_path)
        if path_identity in seen_paths:
            continue
        seen_paths.add(path_identity)
        forgotten_paths.add(relative_path)

        if path_key == 'file':
            file_index += 1
            key = 'file' if file_index == 1 else f'file{file_index}'
        else:
            dir_index += 1
            key = 'dir' if dir_index == 1 else f'dir{dir_index}'
        payload[key] = relative_path

    if not payload:
        raise ValueError('Rclone forget 배치에 유효한 삭제 경로가 없습니다.')

    request_data = _RcloneRequestData(payload, destination_dict, first_item)
    request_log: dict[str, str | None] = {}
    try:
        status_code, result, request_log = _post_rclone_vfs(
            endpoint, request_data, request_timeout, 'forget',
        )
        forgotten = result.get('forgotten')
        if not isinstance(forgotten, list):
            raise RcloneVFSRefreshError(
                'Rclone VFS forget 응답에 forgotten 목록이 없습니다.',
                status_code=status_code,
                request_url=endpoint,
                **request_log,
            )
        # 단건 forget과 동일하게 이미 캐시에 없는 경로는 성공적인 no-op으로 취급한다.
        # Rclone은 실제로 제거된 항목만 forgotten 목록에 반환할 수 있다.
        return _log_rclone_vfs_success(
            'forget', endpoint, status_code, request_data,
            f'{len(forgotten_paths)}개 경로', destination_dict=destination_dict,
        )
    except Exception as exc:
        status_code = getattr(exc, 'status_code', None)
        failure_status = getattr(exc, 'failure_status', 'ERROR')
        if isinstance(exc, requests.Timeout):
            failure_status = 'TIMEOUT'
        elif isinstance(exc, requests.ConnectionError):
            failure_status = 'NETWORK_ERROR'
        error_request_log = _get_request_log_from_error(exc)
        if not any(error_request_log.values()):
            error_request_log = request_log
        P.logger.warning(
            'Rclone VFS batch forget failed: %s error=%s',
            format_dispatch_log_context(destination_dict), mask_sensitive_text(exc),
        )
        raise RcloneVFSRefreshError(
            f'Rclone VFS forget 배치 실패: {mask_sensitive_text(exc)}',
            status_code=status_code,
            request_url=getattr(exc, 'request_url', '') or endpoint,
            failure_status=failure_status,
            retry_after=getattr(exc, 'retry_after', 0.0),
            detail=getattr(exc, 'detail', str(exc)),
            **error_request_log,
        ) from exc


def _refresh_rclone_vfs(
    item_dict: dict[str, Any], destination_dict: dict[str, Any], timeout: int | None = None,
) -> dict[str, Any]:
    """파일/폴더 구분 없이 가장 가까운 비루트 부모 디렉터리의 VFS 캐시를 갱신한다."""
    endpoint_name = 'refresh'
    context = _get_rclone_vfs_context(item_dict, destination_dict, endpoint_name, timeout)
    endpoint = context['endpoint']
    relative_path = context['relative_path']
    request_timeout = context['timeout']

    last_error = None
    last_status_code = None
    failure_status = 'ERROR'
    last_retry_after = 0.0
    last_request_log: dict[str, str | None] = {}

    try:
        if relative_path == '.':
            raise RcloneVFSRefreshError(
                'Rclone VFS refresh 실패: 원격 리모트 루트는 대상 갱신 성공으로 인정하지 않습니다.',
                request_url=endpoint,
                detail='원격 리모트 루트까지 도달했으며 갱신에 성공한 하위 경로가 없습니다.',
            )

        # 파일/폴더 구분 없이 가장 가까운 부모 디렉터리부터 갱신한다.
        # 원격 리모트 루트와 대상 경로 자체는 성공 후보에서 제외한다.
        parent_paths = []
        parent_path = posixpath.dirname(relative_path) or '.'
        while parent_path not in ('', '.'):
            parent_paths.append(parent_path)
            parent_path = posixpath.dirname(parent_path) or '.'

        parent_success = None
        last_parent_error = None
        for parent_path in parent_paths:
            request_data = _make_rclone_refresh_request(parent_path)
            try:
                request_data = _RcloneRequestData(request_data, destination_dict, item_dict)
                status_code, result, request_log = _post_rclone_vfs(
                    endpoint, request_data, request_timeout, endpoint_name,
                )
                last_request_log = request_log
                refresh_results = result.get('result')
                if not isinstance(refresh_results, dict):
                    raise RcloneVFSRefreshError(
                        'Rclone VFS refresh 응답에 result 객체가 없습니다.',
                        status_code=status_code,
                        request_url=endpoint,
                        **request_log,
                    )

                parent_result = (
                    refresh_results.get(parent_path)
                    or refresh_results.get('/' + parent_path.lstrip('/'))
                )
                if isinstance(parent_result, str) and parent_result.strip().lower() == 'ok':
                    parent_success = (status_code, request_data, parent_path)
                    break

                detail = str(parent_result or 'file does not exist')
                raise RcloneVFSRefreshError(
                    f'Rclone VFS refresh 실패 ({parent_path}): {detail}',
                    status_code=status_code,
                    request_url=endpoint,
                    detail=detail,
                    **request_log,
                )
            except RcloneVFSRefreshError as exc:
                if _is_rclone_path_error(exc):
                    # 실제 실패한 상위 경로를 남기고 다음 상위 디렉터리를 확인한다.
                    last_parent_error = RcloneVFSRefreshError(
                        f'Rclone VFS refresh 실패 ({parent_path}): {mask_sensitive_text(exc)}',
                        status_code=exc.status_code,
                        request_url=exc.request_url or endpoint,
                        failure_status=exc.failure_status,
                        retry_after=exc.retry_after,
                        detail=f'{parent_path}: {getattr(exc, "detail", str(exc))}',
                        **_get_request_log_from_error(exc),
                    )
                    continue
                raise

        if parent_success:
            status_code, request_data, refreshed_path = parent_success
            action_path = refreshed_path
            return _log_rclone_vfs_success(
                endpoint_name, endpoint, status_code, request_data, action_path,
                destination_dict=destination_dict,
            )

        if last_parent_error:
            raise last_parent_error
        raise RcloneVFSRefreshError(
            'Rclone VFS refresh 실패: 원격 리모트 루트에 도달하기 전 갱신에 성공한 상위 디렉터리가 없습니다.',
            request_url=endpoint,
            detail='원격 리모트 루트에 도달하기 전 갱신에 성공한 상위 디렉터리가 없습니다.',
            **last_request_log,
        )

    except requests.Timeout as exc:
        last_error = exc
        failure_status = 'TIMEOUT'
    except requests.ConnectionError as exc:
        last_error = exc
        failure_status = 'NETWORK_ERROR'
    except Exception as exc:
        last_error = exc
        if isinstance(exc, RcloneVFSRefreshError):
            last_status_code = exc.status_code
            failure_status = exc.failure_status
            last_retry_after = exc.retry_after
        else:
            failure_status = 'ERROR'

    P.logger.warning(
        'Rclone VFS %s failed: %s error=%s',
        endpoint_name,
        format_dispatch_log_context(destination_dict),
        mask_sensitive_text(last_error),
    )
    raise RcloneVFSRefreshError(
        f'Rclone VFS {endpoint_name} 실패 path="{relative_path}": {mask_sensitive_text(last_error)}',
        status_code=last_status_code,
        request_url=endpoint,
        failure_status=failure_status,
        retry_after=last_retry_after,
        detail=getattr(last_error, 'detail', str(last_error)),
        **(
            _get_request_log_from_error(last_error)
            if last_error and any(_get_request_log_from_error(last_error).values())
            else last_request_log
        ),
    )


def _execute_rclone_vfs(
    item_dict: dict[str, Any], destination_dict: dict[str, Any],
    timeout: int | None = None,
) -> dict[str, Any]:
    """GDS 변경 유형에 따라 Rclone VFS refresh 또는 forget을 실행한다."""
    scan_mode = str((item_dict or {}).get('scan_mode') or 'ADD').upper()
    if scan_mode in ('REMOVE_FILE', 'REMOVE_FOLDER'):
        # 응답을 받기 전에 forget이 성공했을 수 있으므로 재실행 가능한 no-op을 허용한다.
        return _forget_rclone_vfs(
            item_dict, destination_dict, timeout, allow_missing=True,
        )
    return _refresh_rclone_vfs(item_dict, destination_dict, timeout)


def execute_rclone_destination(
    destination_dict: dict[str, Any], item_dict: dict[str, Any],
    raw_data: dict[str, Any] | None = None,
    default_timeout: int = 60,
) -> dict[str, Any]:
    """Rclone VFS 실행 결과를 일반 Destination과 같은 이력 구조로 변환한다."""
    started_at = time.monotonic()
    item_snapshot = dict(item_dict or {})
    raw_snapshot = raw_data if isinstance(raw_data, dict) else item_snapshot.get('data', {})
    if not isinstance(raw_snapshot, dict):
        raw_snapshot = {}
    message = raw_snapshot.get('msg')
    event_data = message.get('data') if isinstance(message, dict) else None
    item_snapshot.update(normalize_event_metadata(event_data, item_snapshot))
    connection = (destination_dict.get('server_config') or {}).get('connection') or {}
    rc_url = connection.get('url') or ''
    log_data = {
        'fp_item_id': item_snapshot.get('id'),
        'gds_path': item_snapshot.get('gds_path'),
        'scan_mode': item_snapshot.get('scan_mode'),
        'context_data': {
            'item': item_snapshot,
            'raw': raw_snapshot if isinstance(raw_snapshot, dict) else {},
        },
        'destination_id': destination_dict.get('id'),
        'destination_name': destination_dict.get('name') or '',
        'status': 'ERROR',
        'status_code': None,
        'request_method': 'POST',
        'request_url': mask_sensitive_url(rc_url),
        'request_headers': None,
        'request_body': None,
        'response_data': None,
        'error_message': None,
        'elapsed_ms': 0,
    }
    try:
        timeout = int(
            destination_dict.get('timeout') or default_timeout or 60
        )
        result = _execute_rclone_vfs(
            item_snapshot, destination_dict, timeout=timeout,
        )
        log_data.update({
            'status': 'SUCCESS',
            'status_code': result.get('status_code'),
            'request_url': mask_sensitive_url(result.get('request_url') or ''),
            'request_body': truncate_text(mask_sensitive_text(
                json.dumps(result.get('request_body') or {}, ensure_ascii=False)
            )),
        })
    except Exception as exc:
        log_data.update({
            'status': getattr(exc, 'failure_status', 'ERROR'),
            'status_code': getattr(exc, 'status_code', None),
            'request_url': mask_sensitive_url(getattr(exc, 'request_url', '') or rc_url),
            'error_message': format_dispatch_error(
                getattr(exc, 'failure_status', 'ERROR'),
                (
                    None
                    if getattr(exc, 'status_code', None) is not None
                    and not 200 <= int(exc.status_code) < 300
                    else getattr(exc, 'detail', str(exc))
                ),
                getattr(exc, 'status_code', None),
            ),
            'retry_after': getattr(exc, 'retry_after', 0.0),
            **_get_request_log_from_error(exc),
        })
    finally:
        log_data['elapsed_ms'] = int((time.monotonic() - started_at) * 1000)
    return log_data


def execute_rclone_batch_destination(
    destination_dict: dict[str, Any],
    items: list[dict[str, Any]],
    default_timeout: int = 60,
) -> dict[str, Any]:
    """같은 부모 폴더의 GDS 이벤트를 Rclone VFS 작업 하나로 처리한다."""
    started_at = time.monotonic()
    items = [dict(item) for item in items if item]
    if not items:
        raise ValueError('Rclone 배치에 처리할 이벤트가 없습니다.')

    folder_path = get_folder_buffer_key(items[0])
    if not folder_path or any(
        get_folder_buffer_key(item) != folder_path for item in items
    ):
        raise ValueError('Rclone 배치 이벤트의 부모 폴더가 일치하지 않습니다.')

    connection = (destination_dict.get('server_config') or {}).get('connection') or {}
    log_data = {
        'status': 'ERROR',
        'status_code': None,
        'request_method': 'POST',
        'request_url': mask_sensitive_url(connection.get('url') or ''),
        'request_headers': None,
        'request_body': None,
        'response_data': None,
        'error_message': None,
        'elapsed_ms': 0,
    }
    operations = []
    try:
        timeout = int(
            destination_dict.get('timeout') or default_timeout or 60
        )
        delete_items = [
            item for item in items
            if str(item.get('scan_mode') or '').upper()
            in ('REMOVE_FILE', 'REMOVE_FOLDER')
        ]
        refresh_items = [
            item for item in items
            if str(item.get('scan_mode') or '').upper()
            not in ('REMOVE_FILE', 'REMOVE_FOLDER')
        ]

        forget_result = None
        if delete_items:
            # 파일·폴더 삭제 경로를 유형별 다중 필드로 한 번에 무효화한다.
            forget_result = _forget_rclone_vfs_batch(
                delete_items, destination_dict, timeout=timeout,
            )
            operations.append({
                'action': 'forget',
                'request': forget_result.get('request_body') or {},
                'status_code': forget_result.get('status_code'),
            })

        refresh_result = None
        if refresh_items:
            # ADD/REFRESH가 포함된 경우에만 공통 부모 폴더를 새로 읽는다.
            refresh_result = _refresh_rclone_vfs(
                refresh_items[0], destination_dict, timeout=timeout,
            )
            operations.append({
                'action': 'refresh',
                'request': refresh_result.get('request_body') or {},
                'status_code': refresh_result.get('status_code'),
            })

        final_result = refresh_result or forget_result
        if final_result is None:
            raise ValueError('Rclone 배치에 처리할 이벤트가 없습니다.')

        log_data.update({
            'status': 'SUCCESS',
            'status_code': final_result.get('status_code'),
            'request_url': mask_sensitive_url(final_result.get('request_url') or ''),
            'request_body': truncate_text(mask_sensitive_text(
                json.dumps(operations, ensure_ascii=False)
            )),
        })
    except Exception as exc:
        log_data.update({
            'status': getattr(exc, 'failure_status', 'ERROR'),
            'status_code': getattr(exc, 'status_code', None),
            'request_url': mask_sensitive_url(
                getattr(exc, 'request_url', '') or connection.get('url') or ''
            ),
            'request_headers': getattr(exc, 'request_headers', None),
            'request_body': _make_rclone_batch_failure_body(
                operations, getattr(exc, 'request_body', None),
            ),
            'response_data': getattr(exc, 'response_data', None),
            'error_message': format_dispatch_error(
                getattr(exc, 'failure_status', 'ERROR'),
                (
                    None
                    if getattr(exc, 'status_code', None) is not None
                    and not 200 <= int(exc.status_code) < 300
                    else getattr(exc, 'detail', str(exc))
                ),
                getattr(exc, 'status_code', None),
            ),
            'retry_after': getattr(exc, 'retry_after', 0.0),
        })
        P.logger.warning(
            'Rclone VFS job failed: %s path="%s" error=%s',
            format_dispatch_log_context(destination_dict),
            folder_path,
            mask_sensitive_text(exc),
        )
    finally:
        log_data['elapsed_ms'] = int((time.monotonic() - started_at) * 1000)
    return log_data


def preview_rclone_destination(
    destination_dict: dict[str, Any], scan_mode: str,
) -> dict[str, Any]:
    """수동 테스트 화면에 표시할 Rclone 작업과 공개 설정 정보를 구성한다."""
    server_config = destination_dict.get('server_config') or {}
    connection = server_config.get('connection') or {}
    return {
        'action': (
            'forget'
            if str(scan_mode or '').upper() in ('REMOVE_FILE', 'REMOVE_FOLDER')
            else 'refresh'
        ),
        'server_config': {
            'connection': {
                'url': mask_sensitive_url(connection.get('url') or ''),
            },
            'request_settings': {
                'body_template': mask_sensitive_template(
                    (server_config.get('request_settings') or {}).get('body_template') or ''
                ),
            },
        },
    }


class RcloneDispatcher(BaseDispatcher):
    """Rclone VFS 전용 실행 및 폴더 단위 배치 전략."""

    def execute(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any], default_timeout: int = 10,
    ) -> dict[str, Any]:
        return execute_rclone_destination(
            destination, item, raw, default_timeout=default_timeout,
        )

    def execute_batch(
        self, destination: dict[str, Any], events: list[dict[str, Any]],
        default_timeout: int = 10,
    ) -> list[dict[str, Any]]:
        if not events:
            return []
        result = execute_rclone_batch_destination(
            destination,
            [event.get('item_data') or {} for event in events],
            default_timeout=default_timeout,
        )
        return [dict(result) for _ in events]

    def preview(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any],
    ) -> dict[str, Any]:
        return preview_rclone_destination(
            destination, str(item.get('scan_mode') or 'ADD'),
        )

    def get_event_local_path(
        self, destination: dict[str, Any], item: dict[str, Any],
    ) -> None:
        return None
