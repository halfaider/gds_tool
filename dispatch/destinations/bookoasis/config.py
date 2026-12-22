"""BookOasis Destination 전용 설정 검증과 정규화."""

import json
import ntpath
import posixpath
from typing import Any, ClassVar

from ...config.template import validate_dispatch_path
from ...config.url import validate_destination_url
from ..base_config import (
    STANDARD_REQUEST_FIELDS,
    BaseDestinationConfig,
)


def normalize_library_mappings(value: Any) -> list[dict[str, Any]]:
    """BookOasis 라이브러리 응답을 경로 매핑 목록으로 정규화한다."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError('BookOasis 라이브러리 매핑은 올바른 JSON이어야 합니다.') from exc

    if isinstance(value, dict) and value.get('success') is False:
        raise ValueError('BookOasis 라이브러리 목록 조회에 실패한 응답입니다.')

    if isinstance(value, list):
        libraries = [item for item in value if isinstance(item, dict)]
    elif isinstance(value, dict):
        libraries = []
        for key in ('libraries', 'data', 'items', 'results'):
            nested = value.get(key)
            if isinstance(nested, list):
                libraries = [item for item in nested if isinstance(item, dict)]
                break
            if isinstance(nested, dict):
                for nested_key in ('libraries', 'items', 'results'):
                    items = nested.get(nested_key)
                    if isinstance(items, list):
                        libraries = [item for item in items if isinstance(item, dict)]
                        break
                if libraries:
                    break
    else:
        libraries = []

    if not libraries:
        raise ValueError('BookOasis 라이브러리 매핑을 하나 이상 입력하세요.')

    normalized = []
    for index, library in enumerate(libraries, start=1):
        raw_path = (
            library.get('physical_path')
            if library.get('physical_path') is not None
            else library.get('physicalPath')
        )
        # 전체보기처럼 실제 파일 시스템 경로가 없는 가상 라이브러리는 제외한다.
        if raw_path is None or (isinstance(raw_path, str) and not raw_path.strip()):
            continue
        if not isinstance(raw_path, str):
            raise ValueError(  # noqa: TRY004 - 외부 라이브러리 데이터 검증은 ValueError로 통일한다.
                f'BookOasis 라이브러리 매핑 {index}번의 physical_path 형식이 올바르지 않습니다.'
            )

        library_id = (
            library.get('library_id')
            if library.get('library_id') is not None
            else library.get('id')
        )
        if (
            isinstance(library_id, bool)
            or not isinstance(library_id, (str, int))
            or not str(library_id).strip()
            or len(str(library_id)) > 128
        ):
            raise ValueError(
                f'BookOasis 라이브러리 매핑 {index}번의 id가 올바르지 않습니다.'
            )

        library_type = str(
            library.get('type') or library.get('library_type') or 'general'
        ).strip().lower()
        if library_type not in ('general', 'adult'):
            raise ValueError(
                f'BookOasis 라이브러리 매핑 {index}번의 type은 general 또는 adult여야 합니다.'
            )

        physical_path = validate_dispatch_path(raw_path.strip())
        normalized_path = physical_path.replace('\\\\', '/')
        if not (posixpath.isabs(normalized_path) or ntpath.isabs(physical_path)):
            raise ValueError(
                f'BookOasis 라이브러리 매핑 {index}번의 physical_path는 절대 경로여야 합니다.'
            )

        path_root = posixpath.normpath(normalized_path)
        if path_root in ('', '/', '.') or (
            ntpath.splitdrive(physical_path)
            and ntpath.normpath(physical_path).rstrip('\\/') == ntpath.splitdrive(physical_path)[0]
        ):
            raise ValueError(
                'BookOasis 라이브러리 경로를 파일 시스템 루트로 지정할 수 없습니다.'
            )

        mapping = {
            'id': library_id,
            'type': library_type,
            'physical_path': physical_path,
        }
        for field, max_length in (
            ('name', 256),
            ('content_kind', 128),
            ('content_kind_name', 128),
        ):
            field_value = library.get(field)
            if field_value is not None:
                if not isinstance(field_value, str) or len(field_value) > max_length:
                    raise ValueError(
                        f'BookOasis 라이브러리 매핑 {index}번의 {field} 형식이 올바르지 않습니다.'
                    )
                mapping[field] = field_value
        normalized.append(mapping)

    if not normalized:
        raise ValueError(
            '실제 경로가 지정된 BookOasis 라이브러리 매핑이 없습니다. '
            'physical_path가 비어 있는 가상 라이브러리는 사용할 수 없습니다.'
        )
    if len(normalized) > 100:
        raise ValueError('BookOasis 라이브러리 매핑은 최대 100개까지 등록할 수 있습니다.')
    return normalized


class BookOasisConfig(BaseDestinationConfig):
    """BookOasis의 웹훅 토큰과 라이브러리 매핑을 정규화한다."""
    destination_ui_type = 'bookoasis'
    default_timeout = 60
    operations = ({'value': 'scan', 'label': '라이브러리 스캔'},)
    default_operation = 'scan'
    uses_http_templates = False
    request_steps: ClassVar[dict[str, frozenset[str]]] = {
        'scan': STANDARD_REQUEST_FIELDS,
    }

    def normalize_connection(
        self,
        server_config: Any,
        previous_config: Any = None,
    ) -> dict[str, Any]:
        """BookOasis 연결 정보와 전용 옵션을 저장 구조로 변환한다."""
        if not isinstance(server_config, dict):
            server_config = {}
        if not isinstance(previous_config, dict):
            previous_config = {}

        connection = server_config.get('connection')
        connection = connection if isinstance(connection, dict) else {}
        options = server_config.get('options')
        options = options if isinstance(options, dict) else {}

        old_options = previous_config.get('options')
        old_options = old_options if isinstance(old_options, dict) else {}

        base_url = validate_destination_url(connection.get('url'))
        raw_mappings = options.get('library_mappings')
        if raw_mappings in (None, '', []):
            raw_mappings = old_options.get('library_mappings')
        library_mappings = normalize_library_mappings(raw_mappings)

        return {
            'url': base_url[:2048],
            'options': {'library_mappings': library_mappings},
        }


__all__ = ['BookOasisConfig', 'normalize_library_mappings']
