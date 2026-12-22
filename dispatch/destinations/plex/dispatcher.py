"""Plex Media Server 웹 API를 직접 호출하는 Destination Dispatcher."""

import json
import time
from typing import Any
from urllib.parse import quote

from ....setup import P
from ...config.destination import get_destination_connection
from ...config.template import validate_dispatch_path
from ...domain.metadata import normalize_event_metadata
from ...domain.paths import get_path_module, resolve_is_folder
from ...transport.http import (
    get_header_value,
    join_url,
    mask_sensitive_headers,
    request_json,
)
from ...utils import format_dispatch_log_context
from ..base import BaseDispatcher
from ..execution_log import (
    get_event_context,
    make_failure_log,
    make_request_log,
    update_request_log,
)
from ..request import prepare_step_request
from .config import PlexConfig
from .metadata_cache import get_plex_metadata_cache
from .metadata_resolver import (
    PlexAPIError,
    PlexMetadataResolver,
    PlexMetadataTarget,
    build_metadata_cache_key,
    find_library_section,
    is_metadata_refresh_event,
)

KNOWN_FILE_EXTENSIONS = frozenset({
    # Video
    '.mkv', '.mp4', '.m4v', '.avi', '.mov', '.wmv', '.mpg', '.mpeg',
    '.ts', '.m2ts', '.mts', '.vob', '.webm', '.flv', '.ogv', '.divx',
    '.3gp', '.asf',
    # Audio
    '.mp3', '.m4a', '.m4b', '.flac', '.aac', '.ogg', '.opus', '.wma',
    '.wav', '.aiff', '.alac', '.ape', '.wv',
    # Subtitles
    '.srt', '.smi', '.ssa', '.ass', '.vtt', '.sub', '.idx',
    # Images
    '.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tif', '.tiff', '.webp',
    # Metadata
    '.yaml', '.yml', '.json', '.nfo',
})
METADATA_FILE_EXTENSIONS = frozenset({'.yaml', '.yml', '.json', '.nfo'})


def _normalize_path(path: str) -> tuple[Any, str]:
    """POSIX 또는 Windows 경로를 해당 경로 규칙에 따라 정규화한다."""
    value = validate_dispatch_path(path)
    path_module = get_path_module(value)
    return path_module, path_module.normcase(path_module.normpath(value))


def _is_metadata_file(path: str) -> bool:
    """대상 경로가 메타데이터 파일인지 확인한다."""
    path_module, normalized_path = _normalize_path(path)
    extension = path_module.splitext(normalized_path)[1].casefold()
    return extension in METADATA_FILE_EXTENSIONS


def _is_metadata_remove_file(item: dict[str, Any], path: str) -> bool:
    """메타데이터 파일의 REMOVE_FILE 이벤트인지 확인한다."""
    scan_mode = str(item.get('scan_mode') or 'ADD').upper()
    return scan_mode == 'REMOVE_FILE' and _is_metadata_file(path)


def _make_skipped_log(
    destination: dict[str, Any], item: dict[str, Any],
    raw: dict[str, Any], started_at: float,
) -> dict[str, Any]:
    """Plex 스캔을 생략한 이벤트의 성공 이력을 구성한다."""
    log_data = make_request_log(
        destination, item, raw, 'POST', '',
    )
    log_data.update({
        'status': 'SUCCESS',
        'response_data': (
            '메타데이터 파일 REMOVE_FILE 이벤트이므로 '
            'Plex 스캔을 생략했습니다.'
        ),
        'error_message': '',
        'elapsed_ms': int((time.monotonic() - started_at) * 1000),
    })
    return log_data


def _get_scan_path(
    local_path: str, is_batch: bool, is_folder: bool | None,
) -> str:
    """Plex 부분 스캔 요청에 사용할 폴더 경로를 확정해 반환한다."""
    path_module, target_path = _normalize_path(local_path)
    if is_batch:
        return target_path

    # 유형을 알 수 없으면 파일/폴더를 추측하지 않고 local_path를 그대로 사용한다.
    if is_folder is None:
        return target_path

    # Plex partial scan API에는 알려진 파일 대상의 부모 폴더를 전달한다.
    if is_folder:
        return target_path
    return path_module.dirname(target_path) or target_path


class PlexDispatcher(BaseDispatcher):
    """HTTP로 Plex 라이브러리를 확인하고 부분 라이브러리 스캔을 요청한다."""

    def _connection(
        self, destination: dict[str, Any],
    ) -> tuple[str, int, dict[str, str]]:
        base_url, _options = get_destination_connection(destination)
        timeout = max(1, min(300, int(destination.get('timeout') or 60)))
        return base_url, timeout, {'Accept': 'application/json'}

    def _resolve_section(
        self, base_url: str, headers: dict[str, str], timeout: int,
        verify_ssl: bool, target_path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sections_url = join_url(base_url, '/library/sections')
        status_code, response_data, response_text, response_headers = request_json(
            'GET', sections_url, headers=headers, params=params,
            timeout=timeout, verify_ssl=verify_ssl,
        )
        if not 200 <= status_code < 300:
            raise PlexAPIError(
                status_code, response_text, response_headers, sections_url,
            )
        selected = find_library_section(response_data, target_path)
        if selected is None:
            raise ValueError(
                f'Plex 라이브러리에서 경로를 찾을 수 없습니다: {target_path}'
            )
        section_id = str(selected.get('key') or selected.get('id') or '')
        if not section_id:
            raise ValueError('Plex 라이브러리 ID가 응답에 없습니다.')
        return {'section_id': section_id}

    def _build_refresh_request(
        self, base_url: str, section: dict[str, Any], scan_path: str,
    ) -> tuple[str, dict[str, Any]]:
        """Plex 일반 부분 스캔 요청을 구성한다."""
        request_url = join_url(
            base_url, f"/library/sections/{section['section_id']}/refresh",
        )
        return request_url, {'path': scan_path, 'force': 0}

    def _send_metadata_refresh(
        self,
        destination: dict[str, Any],
        item: dict[str, Any],
        raw: dict[str, Any],
        target: PlexMetadataTarget,
        cache_hit: bool,
        base_url: str,
        base_headers: dict[str, Any],
        timeout: int,
        verify_ssl: bool,
    ) -> dict[str, Any]:
        """확정된 Plex metadata 아이템 하나에 대해서만 새로고침을 요청한다."""
        request_url = join_url(
            base_url,
            f'/library/metadata/{quote(target.rating_key, safe="")}/refresh',
        )
        started_at = time.monotonic()
        refresh_request = prepare_step_request(
            destination, 'refresh', item, raw,
            headers=base_headers, timeout=timeout,
            verify_ssl=verify_ssl,
            protected_params=('path', 'force'),
        )
        headers = refresh_request['headers']
        if not get_header_value(headers, 'x-plex-token'):
            raise ValueError(
                'Plex 공통 Headers 템플릿에 X-Plex-Token을 입력하세요.'
            )
        params = refresh_request['params']
        try:
            status_code, _response_data, response_text, response_headers = request_json(
                'PUT', request_url, headers=headers, params=params,
                timeout=refresh_request['timeout'],
                verify_ssl=refresh_request['verify_ssl'],
            )
        except Exception as exc:
            failure = make_failure_log(
                destination, item, raw, 'PUT', request_url,
                headers, None, exc, started_at,
            )
            failure['request_url'] = make_request_log(
                destination, item, raw, 'PUT', request_url,
                headers=headers, params=params,
            )['request_url']
            return failure
        target_summary = (
            f'대상: {target.target_type} "{target.title}" '
            f'(ratingKey={target.rating_key}, '
            f'캐시={"적중" if cache_hit else "검색"})'
        )
        response_text = '\n'.join(
            value for value in (target_summary, response_text) if value
        )
        log_data = make_request_log(
            destination, item, raw, 'PUT', request_url,
            headers=headers, params=params,
        )
        return update_request_log(
            log_data, status_code, response_text,
            response_headers, started_at,
        )

    def _execute_metadata_refresh(
        self,
        destination: dict[str, Any],
        item: dict[str, Any],
        raw: dict[str, Any],
        local_path: str,
        base_url: str,
        base_headers: dict[str, Any],
        lookup_headers: dict[str, Any],
        lookup_params: dict[str, Any],
        timeout: int,
        verify_ssl: bool,
    ) -> dict[str, Any]:
        """메타데이터 이벤트를 ratingKey 검색·캐시·개별 갱신으로 처리한다."""
        started_at = time.monotonic()
        request_url = join_url(base_url, '/library/sections')
        request_headers = lookup_headers
        request_params = lookup_params
        method = 'GET'
        cache = None
        cache_key = ''
        resolver = None
        resolving = False
        try:
            cache = get_plex_metadata_cache()
            cache_key = build_metadata_cache_key(
                base_url, destination.get('profile_id'), local_path,
            )
            resolver = PlexMetadataResolver(
                base_url, lookup_headers, lookup_params,
                timeout, verify_ssl,
            )
            resolving = True
            target_data, cache_hit = cache.get_or_resolve(
                cache_key,
                lambda: resolver.resolve(local_path).as_dict(),
            )
            resolving = False
            target = PlexMetadataTarget.from_dict(target_data)
            method = 'PUT'
            request_url = join_url(
                base_url,
                f'/library/metadata/{quote(target.rating_key, safe="")}/refresh',
            )
            request_headers = base_headers
            request_params = {}
            result = self._send_metadata_refresh(
                destination, item, raw, target, cache_hit,
                base_url, base_headers, timeout, verify_ssl,
            )

            # 캐시된 ratingKey가 Plex에서 사라진 경우에만 한 번 다시 검색한다.
            if result.get('status_code') == 404 and not cache_hit:
                cache.invalidate_if_matches(cache_key, target.rating_key)
            if cache_hit and result.get('status_code') == 404:
                resolving = True
                target_data = cache.resolve_fresh(
                    cache_key,
                    lambda: resolver.resolve(local_path).as_dict(),
                    stale_rating_key=target.rating_key,
                )
                resolving = False
                target = PlexMetadataTarget.from_dict(target_data)
                request_url = join_url(
                    base_url,
                    f'/library/metadata/{quote(target.rating_key, safe="")}/refresh',
                )
                result = self._send_metadata_refresh(
                    destination, item, raw, target, False,
                    base_url, base_headers, timeout, verify_ssl,
                )
                if result.get('status_code') == 404:
                    cache.invalidate_if_matches(cache_key, target.rating_key)
            result['elapsed_ms'] = int(
                (time.monotonic() - started_at) * 1000
            )
            return result
        except PlexAPIError as exc:
            log_data = make_request_log(
                destination, item, raw, exc.method, exc.request_url,
                headers=request_headers, params=exc.params,
            )
            return update_request_log(
                log_data, exc.status_code, exc.response_text,
                exc.response_headers, started_at,
            )
        except Exception as exc:
            if resolver is not None and resolving:
                request_url = resolver.last_request_url or request_url
                method = resolver.last_method or method
                request_params = resolver.last_request_params
            failure = make_failure_log(
                destination, item, raw, method,
                request_url, request_headers, None,
                exc, started_at,
            )
            failure['request_url'] = make_request_log(
                destination, item, raw, method, request_url,
                headers=request_headers, params=request_params,
            )['request_url']
            return failure

    def execute(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any], default_timeout: int = 60
    ) -> dict[str, Any]:
        started_at = time.monotonic()
        method = 'GET'
        request_url = ''
        headers: dict[str, Any] = {}
        params: dict[str, Any] = {}
        try:
            context = get_event_context(destination, item, raw)
            if context.get('path_error'):
                raise ValueError(context['path_error'])
            local_path = str(context.get('local_path') or '')
            PlexConfig().normalize_operation(destination.get('operation'))
            if _is_metadata_remove_file(item, local_path):
                return _make_skipped_log(
                    destination, item, raw, started_at,
                )
            is_batch = item.get('_dispatch_is_batch') is True
            metadata_refresh = is_metadata_refresh_event(item, local_path)
            is_folder = None
            if not is_batch and not metadata_refresh:
                raw_data = raw if isinstance(raw, dict) else {}
                metadata_is_folder = normalize_event_metadata(
                    ((raw_data.get('msg') or {}).get('data') or {}), item,
                )['is_folder']
                is_folder = resolve_is_folder(
                    local_path, metadata_is_folder, KNOWN_FILE_EXTENSIONS,
                )
                if is_folder is None:
                    P.logger.warning(
                        '파일/폴더 여부 판단 불가: %s path="%s"',
                        format_dispatch_log_context(destination), local_path,
                    )
            scan_path = (
                ''
                if metadata_refresh
                else _get_scan_path(local_path, is_batch, is_folder)
            )
            base_url, timeout, headers = self._connection(destination)
            base_headers = dict(headers)
            timeout = max(1, min(300, int(destination.get('timeout') or default_timeout or timeout)))
            verify_ssl = bool(destination.get('verify_ssl', True))

            method = 'GET'
            request_url = join_url(base_url, '/library/sections')
            lookup_request = prepare_step_request(
                destination, 'section_lookup', item, raw,
                headers=base_headers, timeout=timeout, verify_ssl=verify_ssl,
            )
            headers = lookup_request['headers']
            if not get_header_value(headers, 'x-plex-token'):
                raise ValueError(
                    'Plex 공통 Headers 템플릿에 X-Plex-Token을 입력하세요.'
                )
            params = lookup_request['params']
            if metadata_refresh:
                return self._execute_metadata_refresh(
                    destination, item, raw, local_path,
                    base_url, base_headers, headers, params,
                    lookup_request['timeout'],
                    lookup_request['verify_ssl'],
                )
            section = self._resolve_section(
                base_url, headers, lookup_request['timeout'],
                lookup_request['verify_ssl'], scan_path,
                params=lookup_request['params'],
            )
            method = 'POST'
            request_url, params = self._build_refresh_request(
                base_url, section, scan_path,
            )
            scan_request = prepare_step_request(
                destination, 'refresh', item, raw,
                headers=base_headers, params=params,
                timeout=timeout, verify_ssl=verify_ssl,
                protected_params=('path', 'force'),
            )
            headers = scan_request['headers']
            if not get_header_value(headers, 'x-plex-token'):
                raise ValueError(
                    'Plex 공통 Headers 템플릿에 X-Plex-Token을 입력하세요.'
                )
            params = scan_request['params']
            status_code, _response_data, response_text, response_headers = request_json(
                method, request_url, headers=headers, params=params,
                timeout=scan_request['timeout'],
                verify_ssl=scan_request['verify_ssl'],
            )
            log_data = make_request_log(
                destination, item, raw, method, request_url,
                headers=headers, params=params,
            )
            return update_request_log(
                log_data, status_code, response_text, response_headers,
                started_at,
            )
        except PlexAPIError as exc:
            log_data = make_request_log(
                destination, item, raw, exc.method, exc.request_url,
                headers=headers, params=params,
            )
            return update_request_log(
                log_data, exc.status_code, exc.response_text,
                exc.response_headers, started_at,
            )
        except Exception as exc:
            failure = make_failure_log(
                destination, item, raw, method,
                request_url or (base_url if 'base_url' in locals() else ''),
                headers, None, exc, started_at,
            )
            if request_url and params:
                failure['request_url'] = make_request_log(
                    destination, item, raw, method, request_url,
                    headers=headers, params=params,
                )['request_url']
            return failure

    def execute_batch(
        self, destination: dict[str, Any], events: list[dict[str, Any]],
        default_timeout: int = 60,
    ) -> list[dict[str, Any]]:
        """메타데이터 아이템 갱신과 일반 파일의 부모 폴더 스캔을 분리 처리한다."""
        if not events:
            return []
        if len(events) == 1:
            event = events[0]
            return [self.execute(
                destination,
                event.get('item_data') or {},
                event.get('raw_data') or {},
                default_timeout=default_timeout,
            )]

        profile_id = destination.get('profile_id')
        results: dict[int, dict[str, Any]] = {}
        metadata_groups: dict[str, list[tuple[int, dict[str, Any], dict[str, Any]]]] = {}
        regular_events: list[tuple[int, dict[str, Any]]] = []

        for index, event in enumerate(events):
            event_item = event.get('item_data') or {}
            event_raw = event.get('raw_data') or {}
            event_context = get_event_context(
                destination, event_item, event_raw,
            )
            event_path = str(event_context.get('local_path') or '')
            if (
                not event_context.get('path_error')
                and event_path
                and _is_metadata_remove_file(event_item, event_path)
            ):
                results[index] = _make_skipped_log(
                    destination, event_item, event_raw, time.monotonic(),
                )
            elif (
                not event_context.get('path_error')
                and event_path
                and is_metadata_refresh_event(event_item, event_path)
            ):
                cache_key = build_metadata_cache_key(
                    '', profile_id, event_path,
                )
                metadata_groups.setdefault(cache_key, []).append(
                    (index, event_item, event_raw),
                )
            else:
                regular_events.append((index, event))

        for grouped_events in metadata_groups.values():
            index, event_item, event_raw = grouped_events[0]
            result = self.execute(
                destination, event_item, event_raw,
                default_timeout=default_timeout,
            )
            for event_index, _item, _raw in grouped_events:
                results[event_index] = dict(result)

        if regular_events:
            if len(regular_events) == 1:
                event_index, event = regular_events[0]
                results[event_index] = self.execute(
                    destination,
                    event.get('item_data') or {},
                    event.get('raw_data') or {},
                    default_timeout=default_timeout,
                )
            else:
                regular_results = self._execute_parent_folder_batch(
                    destination,
                    [event for _index, event in regular_events],
                    default_timeout,
                )
                for (event_index, _event), result in zip(
                    regular_events, regular_results,
                ):
                    results[event_index] = result

        return [results[index] for index in range(len(events))]

    def preview(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any],
    ) -> dict[str, Any]:
        """실제 네트워크 호출 없이 Plex 스캔 또는 메타데이터 갱신 계획을 만든다."""
        context = get_event_context(destination, item, raw)
        if context.get('path_error'):
            raise ValueError(context['path_error'])

        local_path = str(context.get('local_path') or '')
        is_batch = item.get('_dispatch_is_batch') is True
        is_metadata_remove = _is_metadata_remove_file(item, local_path)
        metadata_refresh = is_metadata_refresh_event(item, local_path)
        is_folder = None
        if not is_batch and not metadata_refresh:
            raw_data = raw if isinstance(raw, dict) else {}
            metadata_is_folder = normalize_event_metadata(
                ((raw_data.get('msg') or {}).get('data') or {}), item,
            )['is_folder']
            is_folder = resolve_is_folder(
                local_path, metadata_is_folder, KNOWN_FILE_EXTENSIONS,
            )
        scan_path = (
            '' if metadata_refresh
            else _get_scan_path(local_path, is_batch, is_folder)
        )
        PlexConfig().normalize_operation(destination.get('operation'))
        base_url, timeout, base_headers = self._connection(destination)
        verify_ssl = bool(destination.get('verify_ssl', True))
        lookup_request = prepare_step_request(
            destination, 'section_lookup', item, raw,
            headers=base_headers, timeout=timeout, verify_ssl=verify_ssl,
        )
        if not get_header_value(lookup_request['headers'], 'x-plex-token'):
            raise ValueError(
                'Plex 공통 Headers 템플릿에 X-Plex-Token을 입력하세요.'
            )
        lookup_preview = {
            'method': 'GET',
            'url': join_url(base_url, '/library/sections'),
            'headers': json.loads(
                mask_sensitive_headers(lookup_request['headers'])
            ),
            'target_path': local_path if metadata_refresh else scan_path,
            'selection': 'Location 경로 최장 일치',
        }
        if lookup_request['params']:
            lookup_preview['params'] = lookup_request['params']

        if metadata_refresh:
            refresh_request = prepare_step_request(
                destination, 'refresh', item, raw,
                headers=base_headers, timeout=lookup_request['timeout'],
                verify_ssl=lookup_request['verify_ssl'],
                protected_params=('path', 'force'),
            )
            if not get_header_value(refresh_request['headers'], 'x-plex-token'):
                raise ValueError(
                    'Plex 공통 Headers 템플릿에 X-Plex-Token을 입력하세요.'
                )
            return {
                'section_lookup': {
                    **lookup_preview,
                    'selection': '라이브러리 범위 자동완성 우선 검색, 미검색 시 Search Hub 원제목 fallback',
                },
                'scan': {
                    'skipped': True,
                    'reason': (
                        '메타데이터 이벤트는 부분 스캔 대신 '
                        '대상 아이템의 ratingKey를 찾아 개별 갱신합니다.'
                    ),
                },
                'metadata_refresh': {
                    'method': 'PUT',
                    'url': join_url(
                        base_url, '/library/metadata/{ratingKey}/refresh',
                    ),
                    'headers': json.loads(
                        mask_sensitive_headers(refresh_request['headers'])
                    ),
                    'params': refresh_request['params'],
                    'target_type': '라이브러리 유형과 파일명으로 자동 판별',
                    'target_id': '실행 시 ratingKey 조회 또는 캐시 사용',
                },
            }

        scan_url, scan_params = self._build_refresh_request(
            base_url, {'section_id': '{section_id}'}, scan_path,
        )
        scan_request = prepare_step_request(
            destination, 'refresh', item, raw,
            headers=base_headers, params=scan_params,
            timeout=timeout, verify_ssl=verify_ssl,
            protected_params=('path', 'force'),
        )
        if not get_header_value(scan_request['headers'], 'x-plex-token'):
            raise ValueError(
                'Plex 공통 Headers 템플릿에 X-Plex-Token을 입력하세요.'
            )
        scan_preview = {
            'method': 'POST',
            'url': scan_url,
            'headers': json.loads(
                mask_sensitive_headers(scan_request['headers'])
            ),
            'params': scan_request['params'],
        }
        if is_metadata_remove:
            scan_preview.update({
                'skipped': True,
                'reason': (
                    '메타데이터 파일 REMOVE_FILE 이벤트이므로 '
                    'Plex 스캔을 생략합니다.'
                ),
            })
        return {'section_lookup': lookup_preview, 'scan': scan_preview}
