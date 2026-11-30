"""사용자 지정 라이브러리 매핑과 웹훅 토큰으로 BookOasis 스캔을 실행한다."""

import ntpath
import posixpath
import time
from typing import Any

from ..base import BaseDispatcher
from ...domain.paths import get_folder_buffer_key
from ...domain.metadata import normalize_event_metadata
from ...config.destination import get_destination_connection
from ...config.template import validate_dispatch_path
from ..request import prepare_step_request
from .config import normalize_library_mappings
from ...transport.http import join_url, request_json
from ..execution_log import (
    get_event_context,
    make_failure_log,
    make_request_log,
    update_request_log,
)


def _get_library_id(library: dict[str, Any]) -> Any:
    """라이브러리 매핑에서 ID를 반환한다."""
    for key in ('id', 'library_id', 'libraryId'):
        if library.get(key) is not None:
            return library[key]
    return None


def _select_library(
    libraries: list[tuple[str, dict[str, Any]]], target_path: str,
) -> tuple[str, dict[str, Any], str] | None:
    """대상 경로를 포함하는 가장 구체적인 라이브러리 매핑을 선택한다."""
    normalized_target = posixpath.normpath(
        validate_dispatch_path(target_path).replace('\\', '/'),
    ).rstrip('/') or '/'
    matches = []
    for library_type, library in libraries:
        physical_path = str(
            library.get('physical_path') or library.get('physicalPath') or ''
        ).replace('\\', '/').rstrip('/')
        if not physical_path:
            continue
        try:
            physical_path = validate_dispatch_path(physical_path)
        except ValueError:
            continue
        normalized_root = posixpath.normpath(physical_path).rstrip('/') or '/'
        if (
            normalized_target == normalized_root
            or normalized_target.startswith(normalized_root.rstrip('/') + '/')
        ):
            library_id = _get_library_id(library)
            if library_id is None:
                continue
            relative_path = posixpath.relpath(normalized_target, normalized_root)
            matches.append((
                len(normalized_root), library_type, library,
                '' if relative_path == '.' else relative_path,
            ))
    if not matches:
        return None
    longest_length = max(item[0] for item in matches)
    best_matches = [item for item in matches if item[0] == longest_length]
    if len(best_matches) > 1:
        raise ValueError(
            f'BookOasis 라이브러리 경로가 중복되어 대상을 결정할 수 없습니다: {target_path}'
        )
    _, library_type, library, relative_path = best_matches[0]
    return library_type, library, relative_path


def _get_scan_folder_path(
    local_path: str, scan_mode: str, is_folder: bool | None = None,
) -> str:
    """BookOasis API에 전달할 스캔 폴더 경로를 확정한다."""
    target_path = validate_dispatch_path(
        str(local_path or '').rstrip('/\\'),
    )
    path_module = (
        ntpath
        if ntpath.splitdrive(target_path)[0] or '\\' in target_path
        else posixpath
    )
    if is_folder is None:
        raise ValueError(
            'BookOasis 스캔 대상의 is_folder 정보가 없어 요청을 중단합니다.'
        )

    # BookOasis 스캔 API의 path는 반드시 폴더 경로여야 한다.
    if scan_mode == 'BATCH' or is_folder:
        return target_path or '/'
    return path_module.dirname(target_path) or path_module.sep


def _get_bookoasis_scan_data(
    destination: dict[str, Any], item: dict[str, Any], raw: dict[str, Any],
) -> tuple[str, str, dict[str, Any], str]:
    """요청 경로와 설정된 라이브러리 중 일치하는 항목을 찾는다."""
    context = get_event_context(destination, item, raw)
    if context.get('path_error'):
        raise ValueError(context['path_error'])

    event_data = ((raw.get('msg') or {}).get('data') or {})
    is_folder = normalize_event_metadata(event_data, item)['is_folder']
    local_path = str(context.get('local_path') or '')
    scan_mode = str(item.get('scan_mode') or 'ADD').upper()
    target_path = posixpath.normpath(
        _get_scan_folder_path(local_path, scan_mode, is_folder)
    )

    _base_url, options = get_destination_connection(destination)
    libraries = normalize_library_mappings(options.get('library_mappings'))
    selected = _select_library(
        [(library['type'], library) for library in libraries],
        target_path,
    )
    if selected is None:
        raise ValueError(
            f'BookOasis 라이브러리 매핑에서 경로를 찾을 수 없습니다: {target_path}'
        )
    library_type, library, relative_path = selected
    return target_path, library_type, library, relative_path


def dispatch_bookoasis(
    destination: dict[str, Any], item: dict[str, Any],
    raw: dict[str, Any], default_timeout: int = 60,
) -> dict[str, Any]:
    """저장된 라이브러리 매핑과 웹훅 토큰으로 스캔 요청을 실행한다."""
    return BookOasisDispatcher()._execute(
        destination, item, raw, default_timeout=default_timeout,
    )


class BookOasisDispatcher(BaseDispatcher):
    """저장된 라이브러리 매핑을 사용해 BookOasis 스캔을 실행한다."""

    def _execute(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any], default_timeout: int = 10,
    ) -> dict[str, Any]:
        started_at = time.monotonic()
        method = 'POST'
        request_url = ''
        headers: dict[str, Any] = {}
        request_body = None
        try:
            _target_path, library_type, library, relative_path = (
                _get_bookoasis_scan_data(destination, item, raw)
            )
            base_url, _options = get_destination_connection(destination)
            library_id = _get_library_id(library)
            timeout = int(destination.get('timeout') or default_timeout or 60)
            verify_ssl = bool(destination.get('verify_ssl', True))
            request_url = join_url(base_url, '/api/webhook/scan')
            params = {
                'library_id': library_id,
                'type': library_type,
            }
            if relative_path:
                params['path'] = relative_path

            scan_request = prepare_step_request(
                destination, 'scan', item, raw,
                params=params, timeout=timeout, verify_ssl=verify_ssl,
                protected_params=('library_id', 'type', 'path'),
            )
            params = scan_request['params']
            if not str(params.get('token') or '').strip():
                raise ValueError(
                    'BookOasis 공통 Params 템플릿에 token을 입력하세요.'
                )
            status_code, _response_data, response_text, response_headers = request_json(
                'POST', request_url,
                headers=scan_request['headers'], params=params,
                timeout=scan_request['timeout'],
                verify_ssl=scan_request['verify_ssl'],
            )
            log_data = make_request_log(
                destination, item, raw, 'POST', request_url,
                headers=scan_request['headers'], params=params,
            )
            return update_request_log(
                log_data, status_code, response_text, response_headers,
                started_at,
            )
        except Exception as exc:
            return make_failure_log(
                destination, item, raw, method, request_url,
                headers, request_body, exc, started_at,
            )

    def execute(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any], default_timeout: int = 10,
    ) -> dict[str, Any]:
        return dispatch_bookoasis(
            destination, item, raw, default_timeout=default_timeout,
        )

    def execute_batch(
        self, destination: dict[str, Any], events: list[dict[str, Any]],
        default_timeout: int = 10,
    ) -> list[dict[str, Any]]:
        if not events:
            return []
        for event in events:
            event_item = event.get('item_data') or {}
            event_raw = event.get('raw_data') or {}
            event_data = (event_raw.get('msg') or {}).get('data') or {}
            if normalize_event_metadata(event_data, event_item)['is_folder'] is None:
                raise ValueError(
                    'BookOasis 배치 이벤트에 is_folder 정보가 없어 스캔 요청을 중단합니다.'
                )

        folder_key = get_folder_buffer_key(events[0].get('item_data') or {})
        if not folder_key or any(
            get_folder_buffer_key(event.get('item_data') or {}) != folder_key
            for event in events
        ):
            raise ValueError('BookOasis 배치 이벤트의 부모 폴더가 일치하지 않습니다.')
        batch_item = dict(events[-1].get('item_data') or {})
        batch_item['gds_path'] = folder_key
        batch_item['scan_mode'] = 'BATCH'
        result = dispatch_bookoasis(
            destination,
            batch_item,
            events[-1].get('raw_data') or {},
            default_timeout=default_timeout,
        )
        return [dict(result) for _ in events]

    def preview(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any],
    ) -> dict[str, Any]:
        base_url, _options = get_destination_connection(destination)
        target_path, library_type, library, relative_path = (
            _get_bookoasis_scan_data(destination, item, raw)
        )
        scan_request = prepare_step_request(
            destination, 'scan', item, raw,
            params={
                'library_id': _get_library_id(library),
                'type': library_type,
                **({'path': relative_path} if relative_path else {}),
            },
            timeout=int(destination.get('timeout') or 60),
            verify_ssl=bool(destination.get('verify_ssl', True)),
            protected_params=('library_id', 'type', 'path'),
        )
        if not str(scan_request['params'].get('token') or '').strip():
            raise ValueError(
                'BookOasis 공통 Params 템플릿에 token을 입력하세요.'
            )
        library_id = _get_library_id(library)
        return {
            'scan': {
                'method': 'POST',
                'url': join_url(base_url, '/api/webhook/scan'),
                'library_id': library_id,
                'type': library_type,
                'path': relative_path,
                'target_path': target_path,
            },
        }
