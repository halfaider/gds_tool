"""Plex Media Server 웹 API를 직접 호출하는 Destination Dispatcher."""

import json
import time
from typing import Any

from ..base import BaseDispatcher
from ....setup import P
from ...domain.metadata import normalize_event_metadata
from ...domain.paths import get_path_module, resolve_is_folder
from ...config.destination import get_destination_connection
from ...config.template import validate_dispatch_path
from .config import PlexConfig
from ..request import prepare_step_request
from ...transport.http import (
    get_header_value,
    join_url,
    mask_sensitive_headers,
    request_json,
)
from ..execution_log import (
    get_event_context,
    make_failure_log,
    make_request_log,
    update_request_log,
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
METADATA_REFRESH_SCAN_MODES = frozenset({'ADD', 'REFRESH'})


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


def _requires_forced_metadata_refresh(item: dict[str, Any], path: str) -> bool:
    """메타데이터 파일 ADD 또는 REFRESH 이벤트의 강제 갱신 여부를 반환한다."""
    scan_mode = str(item.get('scan_mode') or 'ADD').upper()
    return (
        scan_mode in METADATA_REFRESH_SCAN_MODES
        and _is_metadata_file(path)
    )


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


def _extract_sections(response_data: Any) -> list[dict[str, Any]]:
    """Plex 라이브러리 섹션과 각 섹션에 설정된 위치 경로를 조회한다."""
    if not isinstance(response_data, dict):
        return []
    container = response_data.get('MediaContainer') or {}
    if not isinstance(container, dict):
        return []
    sections = container.get('Directory') or []
    if isinstance(sections, dict):
        sections = [sections]
    if not isinstance(sections, list):
        return []

    result = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        locations = section.get('Location') or []
        if isinstance(locations, dict):
            locations = [locations]
        if not isinstance(locations, list):
            continue
        for location in locations:
            if not isinstance(location, dict) or not location.get('path'):
                continue
            section_id = section.get('key') or section.get('id')
            if section_id is None:
                continue
            result.append({
                'section_id': str(section_id),
                'name': str(section.get('title') or ''),
                'root_path': str(location['path']),
            })
    return result


def _select_section(
    sections: list[dict[str, Any]], target_path: str,
) -> tuple[dict[str, Any], str] | None:
    """대상 경로를 포함하는 가장 구체적인 라이브러리 위치를 선택한다."""
    target_module, normalized_target = _normalize_path(target_path)
    matches = []
    for section in sections:
        try:
            root_module, normalized_root = _normalize_path(section.get('root_path') or '')
            if root_module is not target_module:
                continue
            if target_module.commonpath((normalized_target, normalized_root)) != normalized_root:
                continue
        except (ValueError, OSError):
            continue
        relative_path = target_module.relpath(normalized_target, normalized_root)
        matches.append((len(normalized_root), section, relative_path))

    if not matches:
        return None
    matches.sort(key=lambda item: item[0], reverse=True)
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        raise ValueError(f'Plex 라이브러리 경로가 중복되어 대상을 결정할 수 없습니다: {target_path}')
    _, section, relative_path = matches[0]
    return section, '' if relative_path == '.' else relative_path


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
    ) -> tuple[dict[str, Any], str]:
        sections_url = join_url(base_url, '/library/sections')
        status_code, response_data, response_text, response_headers = request_json(
            'GET', sections_url, headers=headers, params=params,
            timeout=timeout, verify_ssl=verify_ssl,
        )
        if not 200 <= status_code < 300:
            raise PlexAPIError(
                status_code, response_text, response_headers, sections_url,
            )
        selected = _select_section(_extract_sections(response_data), target_path)
        if selected is None:
            raise ValueError(
                f'Plex 라이브러리에서 경로를 찾을 수 없습니다: {target_path}'
            )
        section, relative_path = selected
        return section, relative_path

    def _build_refresh_request(
        self, base_url: str, section: dict[str, Any], scan_path: str,
        force: bool,
    ) -> tuple[str, dict[str, Any]]:
        """Plex 라이브러리 스캔 요청을 구성한다."""
        request_url = join_url(
            base_url, f"/library/sections/{section['section_id']}/refresh",
        )
        return request_url, {'path': scan_path, 'force': int(force)}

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
            is_folder = None
            if not is_batch:
                raw_data = raw if isinstance(raw, dict) else {}
                metadata_is_folder = normalize_event_metadata(
                    ((raw_data.get('msg') or {}).get('data') or {}), item,
                )['is_folder']
                is_folder = resolve_is_folder(
                    local_path, metadata_is_folder, KNOWN_FILE_EXTENSIONS,
                )
                if is_folder is None:
                    P.logger.warning(
                        '파일/폴더 여부 판단 불가: path="%s"',
                        local_path,
                    )
            scan_path = _get_scan_path(local_path, is_batch, is_folder)
            force_refresh = (
                item.get('_dispatch_force') is True
                if is_batch
                else _requires_forced_metadata_refresh(item, local_path)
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
            section, _relative_path = self._resolve_section(
                base_url, headers, lookup_request['timeout'],
                lookup_request['verify_ssl'], scan_path,
                params=lookup_request['params'],
            )
            method = 'POST'
            request_url, params = self._build_refresh_request(
                base_url, section, scan_path, force_refresh,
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
                destination, item, raw, 'GET', exc.request_url,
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
        """여러 이벤트는 공통 부모 폴더를 대상으로 선택한 동작을 실행한다."""
        if len(events) == 1:
            event = events[0]
            return [self.execute(
                destination,
                event.get('item_data') or {},
                event.get('raw_data') or {},
                default_timeout=default_timeout,
            )]

        batch_events = list(events)
        actionable_events = []
        force_refresh = False
        for event in events:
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
                continue
            actionable_events.append(event)
            if (
                not event_context.get('path_error')
                and event_path
                and _requires_forced_metadata_refresh(event_item, event_path)
            ):
                force_refresh = True

        if not actionable_events:
            started_at = time.monotonic()
            return [
                _make_skipped_log(
                    destination,
                    event.get('item_data') or {},
                    event.get('raw_data') or {},
                    started_at,
                )
                for event in events
            ]

        last_event = dict(actionable_events[-1])
        last_item = dict(last_event.get('item_data') or {})
        last_item['_dispatch_force'] = force_refresh
        batch_events[-1] = {
            **last_event,
            'item_data': last_item,
        }
        return self._execute_parent_folder_batch(
            destination, batch_events, default_timeout,
        )

    def preview(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any],
    ) -> dict[str, Any]:
        context = get_event_context(destination, item, raw)
        if context.get('path_error'):
            raise ValueError(context['path_error'])
        local_path = str(context.get('local_path') or '')
        is_batch = item.get('_dispatch_is_batch') is True
        is_metadata_remove = _is_metadata_remove_file(item, local_path)
        is_folder = None
        if not is_batch:
            raw_data = raw if isinstance(raw, dict) else {}
            metadata_is_folder = normalize_event_metadata(
                ((raw_data.get('msg') or {}).get('data') or {}), item,
            )['is_folder']
            is_folder = resolve_is_folder(
                local_path, metadata_is_folder, KNOWN_FILE_EXTENSIONS,
            )
        scan_path = _get_scan_path(local_path, is_batch, is_folder)
        PlexConfig().normalize_operation(destination.get('operation'))
        base_url, timeout, headers = self._connection(destination)
        lookup_request = prepare_step_request(
            destination, 'section_lookup', item, raw,
            headers=headers, timeout=timeout,
            verify_ssl=bool(destination.get('verify_ssl', True)),
        )
        scan_url, scan_params = self._build_refresh_request(
            base_url, {'section_id': '{section_id}'}, scan_path,
            _requires_forced_metadata_refresh(item, local_path),
        )
        scan_request = prepare_step_request(
            destination, 'refresh', item, raw,
            headers=headers, params=scan_params,
            timeout=timeout,
            verify_ssl=bool(destination.get('verify_ssl', True)),
            protected_params=('path', 'force'),
        )
        if (
            not get_header_value(lookup_request['headers'], 'x-plex-token')
            or not get_header_value(scan_request['headers'], 'x-plex-token')
        ):
            raise ValueError(
                'Plex 공통 Headers 템플릿에 X-Plex-Token을 입력하세요.'
            )
        preview_headers = json.loads(
            mask_sensitive_headers(lookup_request['headers'])
        )
        scan_headers = json.loads(
            mask_sensitive_headers(scan_request['headers'])
        )
        lookup_preview = {
            'method': 'GET',
            'url': join_url(base_url, '/library/sections'),
            'headers': preview_headers,
            'target_path': scan_path,
            'selection': 'Location 경로 최장 일치',
        }
        if lookup_request['params']:
            lookup_preview['params'] = lookup_request['params']
        return {
            'section_lookup': lookup_preview,
            'scan': {
                'method': 'POST',
                'url': scan_url,
                'headers': scan_headers,
                'params': scan_request['params'],
                **({
                    'skipped': True,
                    'reason': (
                        '메타데이터 파일 REMOVE_FILE 이벤트이므로 '
                        'Plex 스캔을 생략합니다.'
                    ),
                } if is_metadata_remove else {}),
            },
        }


class PlexAPIError(RuntimeError):
    """Plex 라이브러리 조회 API가 실패 응답을 반환했을 때 발생하는 예외."""

    def __init__(
        self, status_code: int, response_text: str,
        response_headers: dict[str, str], request_url: str,
    ) -> None:
        super().__init__(f'Plex 라이브러리 조회 실패: HTTP {status_code}')
        self.status_code = status_code
        self.response_text = response_text
        self.response_headers = response_headers
        self.request_url = request_url
