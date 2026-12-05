"""Dispatch 공통 경로 규칙."""

import ntpath
import posixpath
from pathlib import PurePosixPath
from types import ModuleType
from typing import Any


def get_path_module(path: str) -> ModuleType:
    """경로 구분 형식에 맞는 표준 경로 모듈을 반환한다."""
    if ntpath.splitdrive(path)[0] or '\\' in path:
        return ntpath
    return posixpath


def get_folder_buffer_key(item_dict: dict[str, Any]) -> str:
    """GDS POSIX 경로에서 이벤트를 묶을 부모 폴더 키를 반환한다."""
    path = str((item_dict or {}).get('gds_path') or '').strip().rstrip('/')
    if not path:
        return ''

    parent = PurePosixPath(path).parent
    # PurePosixPath는 부모가 없는 상대 경로에 '.'를 반환하므로 dirname과 맞춘다.
    return '' if parent == PurePosixPath('.') and '/' not in path else str(parent)
