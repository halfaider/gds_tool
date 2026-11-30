"""일반 HTTP Destination 실행 전략."""

from typing import Any

from ..base import BaseDispatcher
from ..execution import execute_http_request
from ...config.template import TemplateRenderer
from ...domain.paths import get_folder_buffer_key


class HttpDispatcher(BaseDispatcher):
    """사용자 정의 HTTP 템플릿과 일반 폴더 배치를 실행한다."""

    def execute(
        self,
        destination: dict[str, Any],
        item: dict[str, Any],
        raw: dict[str, Any],
        default_timeout: int = 10,
    ) -> dict[str, Any]:
        return execute_http_request(
            destination_dict=destination,
            item_dict=item,
            raw_data=raw,
            default_timeout=default_timeout,
        )

    def execute_batch(
        self,
        destination: dict[str, Any],
        events: list[dict[str, Any]],
        default_timeout: int = 10,
    ) -> list[dict[str, Any]]:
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
        batch_item['local_path'] = TemplateRenderer.apply_path_rules(
            folder_key,
            path_rules=destination.get('path_rules'),
        )
        scan_modes = {
            str((event.get('item_data') or {}).get('scan_mode') or 'ADD').upper()
            for event in events
        }
        batch_item['scan_mode'] = (
            next(iter(scan_modes)) if len(scan_modes) == 1 else 'BATCH'
        )

        batch_events = []
        for event in events:
            item = event.get('item_data') or {}
            batch_events.append({
                'item': item,
                'raw': event.get('raw_data') or {},
                'gds_path': item.get('gds_path') or '',
                'scan_mode': item.get('scan_mode') or 'ADD',
                'local_path': TemplateRenderer.apply_path_rules(
                    item.get('gds_path') or '',
                    path_rules=destination.get('path_rules'),
                ),
            })

        result = execute_http_request(
            destination_dict=destination,
            item_dict=batch_item,
            raw_data=events[-1].get('raw_data') or {},
            default_timeout=default_timeout,
            batch_events=batch_events,
        )
        return [dict(result) for _ in events]

    def preview(
        self,
        destination: dict[str, Any],
        item: dict[str, Any],
        raw: dict[str, Any],
    ) -> dict[str, Any]:
        return TemplateRenderer().render_request(
            destination, item, raw_data=raw,
        )
