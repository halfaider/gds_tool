"""Dispatch 이벤트 메타데이터 정규화 유틸리티."""

from typing import Any


def normalize_event_item(
    item_data: dict[str, Any] | None,
    raw_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """단건·배치 실행에 사용할 이벤트 항목의 메타데이터를 정규화한다."""
    item = dict(item_data or {})
    raw = raw_data if isinstance(raw_data, dict) else item.get('data')
    if not isinstance(raw, dict):
        raw = {}
    message = raw.get('msg')
    msg_data = message.get('data') if isinstance(message, dict) else None
    item.update(normalize_event_metadata(msg_data, item))
    return item


def normalize_event_metadata(
    msg_data: dict[str, Any] | None,
    item_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """GDS 이벤트의 파일/폴더 여부와 크기를 공통 형식으로 정규화한다."""
    msg_data = msg_data if isinstance(msg_data, dict) else {}
    item_data = item_data if isinstance(item_data, dict) else {}

    is_folder_value = (
        msg_data.get('is_folder')
        if 'is_folder' in msg_data
        else item_data.get('is_folder')
    )
    is_folder = (
        is_folder_value if isinstance(is_folder_value, bool) else None
    )

    try:
        size = max(0, int(msg_data.get('size', item_data.get('size', 0)) or 0))
    except (TypeError, ValueError, OverflowError):
        size = 0

    return {
        'is_folder': is_folder,
        'size': size,
    }
