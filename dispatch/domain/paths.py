"""Dispatch 공통 경로 규칙."""

import ntpath
import posixpath
from collections.abc import Collection
from pathlib import PurePosixPath
from types import ModuleType
from typing import Any


def get_path_module(path: str) -> ModuleType:
    """경로 구분 형식에 맞는 표준 경로 모듈을 반환한다."""
    if ntpath.splitdrive(path)[0] or '\\' in path:
        return ntpath
    return posixpath


def resolve_is_folder(
    local_path: str,
    is_folder: bool | None,
    file_extensions: Collection[str],
) -> bool | None:
    """명시된 유형을 우선 적용하고, 알려진 파일 확장자로 유형을 추정한다."""
    if isinstance(is_folder, bool):
        return is_folder

    path = str(local_path or '')
    if not path or path.endswith(('/', '\\')):
        return None

    path_module = get_path_module(path)
    basename = path_module.basename(path)
    extension = path_module.splitext(basename)[1].casefold()
    if not extension:
        return None

    known_extensions = {
        str(file_extension).casefold()
        for file_extension in file_extensions
    }
    return False if extension in known_extensions else None


def get_folder_buffer_key(item_dict: dict[str, Any]) -> str:
    """GDS POSIX 경로에서 이벤트를 묶을 부모 폴더 키를 반환한다."""
    path = str((item_dict or {}).get('gds_path') or '').strip().rstrip('/')
    if not path:
        return ''

    parent = PurePosixPath(path).parent
    # PurePosixPath는 부모가 없는 상대 경로에 '.'를 반환하므로 dirname과 맞춘다.
    return '' if parent == PurePosixPath('.') and '/' not in path else str(parent)
