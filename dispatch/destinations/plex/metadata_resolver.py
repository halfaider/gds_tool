"""Plex 메타데이터 파일 경로를 실제 ratingKey로 해석한다."""

import hashlib
import ntpath
import posixpath
import re
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote

from ...transport.http import join_url, request_json

METADATA_EXTENSIONS = frozenset({'.nfo', '.yaml', '.yml', '.json'})
SCOPE_METADATA_FILES = {
    'show': frozenset({'tvshow.nfo', 'show.yaml', 'info.json'}),
    'season': frozenset({'season.nfo'}),
    'movie': frozenset({'movie.nfo', 'info.json'}),
    'artist': frozenset({'artist.nfo', 'artist.yaml'}),
    'album': frozenset({'album.nfo', 'album.yaml'}),
}
TYPE_CODES = {
    'movie': 1,
    'show': 2,
    'season': 3,
    'episode': 4,
    'artist': 8,
    'album': 9,
    'track': 10,
}
SEARCH_PAGE_SIZE = 200
SEARCH_HUB_LIMIT = 100
MAX_SEARCH_RESULTS = 5000
RESOLVER_REVISION = '20261216-dispatch-plex-tv-file-filter-01'
TV_TARGET_KEY_FIELDS = {
    'show': 'grandparentRatingKey',
    'season': 'parentRatingKey',
    'episode': 'ratingKey',
}
TV_EPISODE_SOURCE_TYPE = 2


@dataclass(frozen=True)
class PlexMetadataTarget:
    """개별 갱신할 Plex 메타데이터 아이템의 검증된 식별 정보."""

    rating_key: str
    target_type: str
    title: str
    section_id: str
    section_uuid: str = ''

    def as_dict(self) -> dict[str, Any]:
        """캐시에 저장할 기본 자료형으로 변환한다."""
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> 'PlexMetadataTarget':
        """캐시 항목을 검증된 대상 객체로 변환한다."""
        rating_key = str(value.get('rating_key') or '')
        target_type = str(value.get('target_type') or '').casefold()
        section_id = str(value.get('section_id') or '')
        if not rating_key or target_type not in TYPE_CODES or not section_id:
            raise ValueError('Plex ratingKey 캐시 항목의 식별 정보가 올바르지 않습니다.')
        return cls(
            rating_key=rating_key,
            target_type=target_type,
            title=str(value.get('title') or ''),
            section_id=section_id,
            section_uuid=str(value.get('section_uuid') or ''),
        )


class PlexAPIError(RuntimeError):
    """Plex API가 성공하지 못한 HTTP 상태를 반환했을 때 발생한다."""

    def __init__(
        self,
        status_code: int,
        response_text: str,
        response_headers: dict[str, str],
        request_url: str,
        method: str = 'GET',
        params: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f'Plex API 요청 실패: HTTP {status_code}')
        self.status_code = int(status_code)
        self.response_text = response_text
        self.response_headers = response_headers
        self.request_url = request_url
        self.method = method.upper()
        self.params = dict(params or {})


class PlexFilterTooBroadError(RuntimeError):
    """Plex file 필터가 너무 넓어 결과를 안전하게 확정할 수 없을 때 발생한다."""


def _as_list(value: Any) -> list[dict[str, Any]]:
    """Plex 응답의 단일 객체 또는 목록을 목록으로 통일한다."""
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _get_entries(payload: Any) -> list[dict[str, Any]]:
    """Plex MediaContainer에서 메타데이터 객체 목록을 추출한다."""
    if not isinstance(payload, dict):
        return []
    container = payload.get('MediaContainer')
    if not isinstance(container, dict):
        return []
    for tag in (
        'Metadata', 'Video', 'Movie', 'Show', 'Season',
        'Episode', 'Artist', 'Album', 'Track', 'Directory',
    ):
        entries = _as_list(container.get(tag))
        if entries:
            return entries
    return []


def _get_rating_key(item: dict[str, Any]) -> str:
    """Plex 객체의 ratingKey 또는 metadata key에서 식별자를 추출한다."""
    rating_key = item.get('ratingKey')
    if rating_key:
        return str(rating_key)
    match = re.search(
        r'/library/metadata/([^/?]+)',
        str(item.get('key') or ''),
    )
    return match.group(1) if match else ''


def _get_part_files(item: dict[str, Any]) -> list[str]:
    """Plex 미디어 객체에 연결된 실제 파일 경로를 반환한다."""
    files = []
    for media in _as_list(item.get('Media')):
        for part in _as_list(media.get('Part')):
            if part.get('file'):
                files.append(str(part['file']))
    return files


def _get_path_module(path: str) -> Any:
    """경로 형식에 맞는 POSIX 또는 Windows 경로 모듈을 반환한다."""
    if re.match(r'^[A-Za-z]:[\\/]', path) or '\\' in path:
        return ntpath
    return posixpath


def _normalize_path(path: str, module: Any) -> str:
    """경로 구분 방식에 맞춰 대소문자와 구분자를 정규화한다."""
    return module.normcase(module.normpath(str(path or '').strip().strip('"')))


def _clean_folder_title(value: str) -> str:
    """폴더명의 연도, 배포 태그, 식별자 태그를 제거해 검색 제목을 만든다."""
    title = str(value or '').strip()
    for _ in range(10):
        previous = title
        title = re.sub(r'^\s*\[[^\[\]]*\]\s*', '', title)
        title = re.sub(r'\s*\[[^\[\]]*\]\s*$', '', title)
        title = re.sub(r'^\s*\{[^{}]*\}\s*', '', title)
        title = re.sub(r'\s*\{[^{}]*\}\s*$', '', title)
        title = re.sub(r'\s+\((?:19|20)\d{2}\)\s*$', '', title)
        if title == previous:
            break
    return title.strip()


def _normalized_title(value: str) -> str:
    """비교 시 공백과 문장부호 차이를 제거하고 모든 Unicode 문자를 보존한다."""
    return re.sub(r'[\W_]+', '', str(value or '').casefold())


def _matches_title_aliases(item: dict[str, Any], title: str) -> bool:
    """Plex 아이템의 표시 제목 또는 원제목이 정규화된 입력 제목과 일치하는지 확인한다."""
    normalized = _normalized_title(title)
    return any(
        _normalized_title(value) == normalized
        for value in (item.get('title'), item.get('originalTitle'))
        if value
    )


def _filter_by_year(
    candidates: list[dict[str, Any]], year: str,
) -> list[dict[str, Any]]:
    """검색 후보에서 지정 연도를 우선하고 연도 정보가 없는 후보만 보완한다."""
    exact_matches = [
        item for item in candidates
        if str(item.get('year') or '') == year
    ]
    return exact_matches or [
        item for item in candidates if not item.get('year')
    ]


def _path_is_under(file_path: str, directory: str, module: Any) -> bool:
    """파일 경로가 지정한 디렉터리 아래에 있는지 확인한다."""
    candidate = _normalize_path(file_path, module)
    scope = _normalize_path(directory, module)
    try:
        return module.commonpath((candidate, scope)) == scope
    except (ValueError, OSError):
        return False


def find_library_section(
    response_data: dict[str, Any], target_directory: str,
) -> dict[str, Any] | None:
    """Plex 섹션 응답에서 대상 경로를 포함하는 가장 구체적인 섹션을 찾는다."""
    if not isinstance(response_data, dict):
        return None
    container = response_data.get('MediaContainer') or {}
    if not isinstance(container, dict):
        return None
    sections = _as_list(container.get('Directory'))
    module = _get_path_module(target_directory)
    target = _normalize_path(target_directory, module)
    matches = []
    for section in sections:
        for location in _as_list(section.get('Location')):
            root_path = location.get('path')
            if not root_path or _get_path_module(str(root_path)) is not module:
                continue
            root = _normalize_path(str(root_path), module)
            try:
                if module.commonpath((target, root)) != root:
                    continue
            except (ValueError, OSError):
                continue
            matches.append((len(root), section))

    if not matches:
        return None
    matches.sort(key=lambda value: value[0], reverse=True)
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        raise RuntimeError(
            '입력 경로와 일치하는 Plex 라이브러리 위치가 여러 개입니다.'
        )
    return matches[0][1]


def _normalize_tv_path_component(value: str, module: Any) -> str:
    """Plex TV 경로의 제목 앞뒤에만 붙는 짝이 맞는 인용부호를 정규화한다."""
    normalized = unicodedata.normalize('NFC', str(value or ''))
    normalized = re.sub(
        r'''^(['"])([^'"]+)\1(?=\s+-\s+)''',
        r'\2',
        normalized,
    )
    return module.normcase(normalized)


def _tv_path_components(path: str, module: Any) -> tuple[str, list[str]]:
    """TV 경로를 드라이브와 비교용 폴더 구성 요소로 분리한다."""
    drive, tail = module.splitdrive(_normalize_path(path, module))
    components = [
        _normalize_tv_path_component(part, module)
        for part in re.split(r'[\\/]', tail)
        if part
    ]
    return module.normcase(drive), components


def _tv_path_is_under(file_path: str, directory: str, module: Any) -> bool:
    """TV 경로의 폴더 경계를 비교하면서 Plex 제목 인용부호 차이를 허용한다."""
    if _get_path_module(file_path) is not module:
        return False
    file_drive, file_parts = _tv_path_components(file_path, module)
    root_drive, root_parts = _tv_path_components(directory, module)
    return (
        file_drive == root_drive
        and len(file_parts) > len(root_parts)
        and file_parts[:len(root_parts)] == root_parts
    )


def _tv_path_is_same(left_path: str, right_path: str, module: Any) -> bool:
    """TV 경로 구성 요소가 Plex의 제목 인용부호 차이를 제외하고 같은지 확인한다."""
    if _get_path_module(left_path) is not module:
        return False
    left_drive, left_parts = _tv_path_components(left_path, module)
    right_drive, right_parts = _tv_path_components(right_path, module)
    return left_drive == right_drive and left_parts == right_parts


def _path_matches(
    file_path: str,
    target_path: str,
    target_type: str,
    module: Any,
) -> bool:
    """실제 Part.file과 메타데이터 파일 또는 해당 아이템 폴더의 관계를 확인한다."""
    candidate = _normalize_path(file_path, module)
    target = _normalize_path(target_path, module)
    target_name = module.basename(target).casefold()
    target_extension = module.splitext(target_name)[1]
    target_stem = module.splitext(target_name)[0]

    if target_name in SCOPE_METADATA_FILES.get(target_type, frozenset()):
        if target_type in {'show', 'season'}:
            return _tv_path_is_under(candidate, module.dirname(target), module)
        return _path_is_under(candidate, module.dirname(target), module)

    if target_extension in METADATA_EXTENSIONS:
        candidate_stem = module.splitext(module.basename(candidate))[0]
        candidate_directory = module.dirname(candidate)
        target_directory = module.dirname(target)
        directories_match = (
            _tv_path_is_same(candidate_directory, target_directory, module)
            if target_type == 'episode'
            else _normalize_path(candidate_directory, module)
            == _normalize_path(target_directory, module)
        )
        return (
            directories_match
            and candidate_stem.casefold() == target_stem.casefold()
        )
    return candidate == target


def _filter_by_media_path(
    items: list[dict[str, Any]],
    target_path: str,
    target_type: str,
    module: Any,
) -> list[dict[str, Any]]:
    """검색된 미디어 중 실제 파일 경로가 이벤트 파일과 대응하는 항목만 남긴다."""
    matches = []
    for item in items:
        if any(
            _path_matches(file_path, target_path, target_type, module)
            for file_path in _get_part_files(item)
        ):
            matches.append(item)
    return _deduplicate_items(matches)


def _deduplicate_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """ratingKey를 기준으로 중복 검색 결과를 제거한다."""
    unique = {}
    for item in items:
        rating_key = _get_rating_key(item)
        if rating_key:
            unique[rating_key] = item
    return list(unique.values())


def _select_unique(items: list[dict[str, Any]], description: str) -> dict[str, Any]:
    """모호한 후보를 임의로 선택하지 않고 단일 항목만 허용한다."""
    candidates = _deduplicate_items(items)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise RuntimeError(f'Plex {description} 검색 결과가 없습니다.')
    labels = ', '.join(
        f"{item.get('title') or '(제목 없음)'}"
        f"(ratingKey={_get_rating_key(item)})"
        for item in candidates[:5]
    )
    raise RuntimeError(
        f'Plex {description} 후보가 {len(candidates)}개로 모호합니다: {labels}'
    )


def build_metadata_cache_key(
    base_url: str,
    profile_id: int | str | None,
    local_path: str,
) -> str:
    """같은 Plex 서버의 같은 메타데이터 대상 파일들이 공유할 캐시 키를 만든다."""
    module = _get_path_module(local_path)
    normalized = _normalize_path(local_path, module)
    filename = module.basename(normalized)
    filename_lower = filename.casefold()
    all_scope_files = set().union(*SCOPE_METADATA_FILES.values())

    if filename_lower in all_scope_files:
        normalized = module.dirname(normalized)
    elif module.splitext(filename_lower)[1] in METADATA_EXTENSIONS:
        normalized = module.join(
            module.dirname(normalized),
            module.splitext(filename)[0],
        )
    normalized = _normalize_path(normalized, module)

    server_identity = (
        f'{profile_id or ""}|{str(base_url or "").rstrip("/").casefold()}'
    )
    cache_identity = f'{server_identity}|{normalized}'
    return hashlib.sha256(cache_identity.encode('utf-8')).hexdigest()


def is_metadata_refresh_event(item: dict[str, Any], local_path: str) -> bool:
    """메타데이터 파일의 ADD 또는 REFRESH 이벤트인지 판별한다."""
    if not local_path:
        return False
    scan_mode = str(item.get('scan_mode') or 'ADD').upper()
    if scan_mode not in {'ADD', 'REFRESH'}:
        return False
    module = _get_path_module(local_path)
    return module.splitext(local_path)[1].casefold() in METADATA_EXTENSIONS


def infer_target_type(section_type: str, target_path: str) -> str:
    """Plex 라이브러리 유형과 예약 파일명에 따라 갱신 대상을 추론한다."""
    module = _get_path_module(target_path)
    filename = module.basename(target_path).casefold()
    section_type = str(section_type or '').casefold()

    if section_type == 'show':
        if filename in SCOPE_METADATA_FILES['show']:
            return 'show'
        if filename in SCOPE_METADATA_FILES['season']:
            return 'season'
        return 'episode'
    if section_type == 'movie':
        return 'movie'
    if section_type in {'artist', 'music'}:
        if filename in SCOPE_METADATA_FILES['artist']:
            return 'artist'
        if filename in SCOPE_METADATA_FILES['album']:
            return 'album'
        return 'track'
    raise RuntimeError(
        f'지원하지 않는 Plex 라이브러리 유형입니다: {section_type or "(없음)"}'
    )


def _get_music_scope_names(
    target_path: str,
    target_type: str,
    module: Any,
) -> tuple[str, str]:
    """실제 음악 경로의 마지막 폴더 계층에서 Artist와 Album 이름을 추출한다."""
    target_directory = module.dirname(_normalize_path(target_path, module))
    if target_type == 'artist':
        artist_directory = target_directory
        album_directory = ''
    else:
        album_directory = target_directory
        artist_directory = module.dirname(album_directory)

    artist_name = _clean_folder_title(module.basename(artist_directory))
    album_name = (
        _clean_folder_title(module.basename(album_directory))
        if album_directory else ''
    )
    if not artist_name:
        raise RuntimeError('음악 경로에서 아티스트 폴더를 확인할 수 없습니다.')
    if target_type in {'album', 'track'} and not album_name:
        raise RuntimeError('음악 경로에서 앨범 폴더를 확인할 수 없습니다.')
    return artist_name, album_name


def _get_season_index(value: str) -> int | None:
    """시즌 폴더명에서 시즌 번호를 추출하고 스페셜 시즌은 0으로 반환한다."""
    name = str(value or '').strip().casefold()
    if name in {'special', 'specials', '스페셜', '특집'}:
        return 0
    match = re.match(
        r'^(?:season|s|시즌)[\s._-]*0*(\d+)(?:\b|$)',
        name,
        flags=re.IGNORECASE,
    )
    return int(match.group(1)) if match else None


def _is_season_folder(value: str) -> bool:
    """폴더명이 Plex 시즌 디렉터리 관례에 해당하는지 판별한다."""
    return _get_season_index(value) is not None


def _get_tv_show_directory(
    target_path: str, target_type: str, module: Any,
) -> str:
    """대상 유형과 시즌 폴더 계층으로 Show 폴더의 실제 경로를 찾는다."""
    target_directory = module.dirname(_normalize_path(target_path, module))
    if target_type == 'show':
        return target_directory
    if target_type == 'season':
        return (
            module.dirname(target_directory)
            if _is_season_folder(module.basename(target_directory))
            else target_directory
        )

    current_directory = target_directory
    while current_directory:
        if _is_season_folder(module.basename(current_directory)):
            return module.dirname(current_directory)
        parent_directory = module.dirname(current_directory)
        if parent_directory == current_directory:
            break
        current_directory = parent_directory
    return target_directory


def _get_tv_show_folder(
    target_path: str,
    module: Any,
    target_type: str | None = None,
) -> tuple[str, str]:
    """Show·Season·Episode 메타데이터 경로에서 실제 Show 폴더를 찾는다."""
    target_directory = module.dirname(_normalize_path(target_path, module))
    if target_type is None:
        parent_name = module.basename(target_directory)
        show_directory = (
            module.dirname(target_directory)
            if _is_season_folder(parent_name)
            else target_directory
        )
    else:
        show_directory = _get_tv_show_directory(
            target_path, target_type, module,
        )
    show_folder = module.basename(show_directory)
    show_title = _clean_folder_title(show_folder)
    if not show_title:
        raise RuntimeError('TV 경로에서 Show 폴더를 확인할 수 없습니다.')
    return show_title, show_folder


def _get_tv_file_filter_hints(
    target_path: str, target_type: str, module: Any,
) -> list[str]:
    """Show 별칭과 하위 경로를 결합해 Plex file 필터 후보를 만든다."""
    normalized_path = _normalize_path(target_path, module)
    target_directory = module.dirname(normalized_path)
    show_directory = _get_tv_show_directory(
        normalized_path, target_type, module,
    )
    show_folder = module.basename(show_directory)
    alias_name = (
        show_folder.rsplit(' - ', 1)[1].strip()
        if ' - ' in show_folder else ''
    )
    try:
        relative_directory = module.relpath(target_directory, show_directory)
    except (ValueError, OSError):
        relative_directory = ''

    hints = []
    if alias_name:
        hints.append(
            module.join(alias_name, relative_directory)
            if relative_directory not in {'', '.'}
            else alias_name
        )
    hints.extend((target_directory, module.basename(target_directory)))

    unique_hints = []
    seen = set()
    for hint in hints:
        hint = str(hint or '').strip()
        if len(hint) >= 4 and hint not in seen:
            seen.add(hint)
            unique_hints.append(hint)
    return unique_hints


def _build_file_filter_value(value: str) -> str:
    """Plex file 필터의 쉼표 OR 구문을 피하도록 가장 긴 문자열 조각을 사용한다."""
    fragments = [fragment.strip() for fragment in str(value or '').split(',')]
    return max(
        (fragment for fragment in fragments if fragment),
        key=len,
        default=str(value or ''),
    )


def _get_movie_title(target_path: str, module: Any) -> str:
    """영화 메타데이터 파일의 바로 위 폴더에서 제목을 추출한다."""
    movie_directory = module.dirname(_normalize_path(target_path, module))
    movie_title = _clean_folder_title(module.basename(movie_directory))
    if not movie_title:
        raise RuntimeError('영화 경로에서 제목 폴더를 확인할 수 없습니다.')
    return movie_title


def _get_target_scope(
    target_type: str, target_path: str, module: Any,
) -> tuple[str, str, str]:
    """대상 유형에 맞춰 Show·Artist·Album·Movie 경로 제목을 추출한다."""
    if target_type in {'artist', 'album', 'track'}:
        first_name, second_name = _get_music_scope_names(
            target_path, target_type, module,
        )
        return first_name, second_name, ''
    if target_type in {'show', 'season', 'episode'}:
        show_title, show_folder = _get_tv_show_folder(
            target_path, module, target_type,
        )
        return show_title, '', show_folder
    if target_type == 'movie':
        return _get_movie_title(target_path, module), '', ''
    raise RuntimeError(f'지원하지 않는 Plex 대상 유형입니다: {target_type}')


class PlexMetadataResolver:
    """Plex API 검색과 경로 관계 검증으로 메타데이터 대상 하나를 찾는다."""

    def __init__(
        self,
        base_url: str,
        headers: dict[str, Any],
        base_params: dict[str, Any],
        timeout: int,
        verify_ssl: bool,
    ) -> None:
        self.base_url = str(base_url or '').rstrip('/')
        self.headers = dict(headers or {})
        self.base_params = dict(base_params or {})
        self.timeout = max(1, min(300, int(timeout or 60)))
        self.verify_ssl = bool(verify_ssl)
        self.last_request_url = ''
        self.last_method = 'GET'
        self.last_request_params: dict[str, Any] = {}

    def _request(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Plex JSON API를 호출하고 HTTP 오류를 명시적인 예외로 변환한다."""
        request_url = join_url(self.base_url, path)
        request_params = {
            **self.base_params,
            **dict(params or {}),
        }
        request_headers = dict(self.headers)
        request_headers.update(headers or {})
        self.last_request_url = request_url
        self.last_method = 'GET'
        self.last_request_params = request_params
        status_code, response_data, response_text, response_headers = request_json(
            'GET',
            request_url,
            headers=request_headers,
            params=request_params or None,
            timeout=self.timeout,
            verify_ssl=self.verify_ssl,
        )
        if not 200 <= status_code < 300:
            raise PlexAPIError(
                status_code, response_text, response_headers,
                request_url, params=request_params,
            )
        if not isinstance(response_data, dict):
            raise RuntimeError(f'Plex API 응답 형식이 올바르지 않습니다: {path}')  # noqa: TRY004 - 외부 API 응답 손상은 런타임 오류다.
        return response_data

    def _get_section_context(
        self, target_path: str, module: Any,
    ) -> tuple[dict[str, Any], str]:
        """입력 경로를 포함하는 Plex 라이브러리와 ID를 조회한다."""
        target_directory = module.dirname(_normalize_path(target_path, module))
        payload = self._request(
            '/library/sections', params=self.base_params,
        )
        selected = find_library_section(payload, target_directory)
        if selected is None:
            raise RuntimeError(
                f'입력 경로와 일치하는 Plex 라이브러리가 없습니다: {target_directory}'
            )
        section_id = str(selected.get('key') or selected.get('id') or '')
        if not section_id:
            raise RuntimeError('Plex 라이브러리 ID가 응답에 없습니다.')
        return selected, section_id

    def _get_paginated_entries(
        self,
        path: str,
        description: str,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Plex 메타데이터 목록을 공통 안전 한도와 페이지 정책으로 조회한다."""
        results = []
        start = 0
        while start < MAX_SEARCH_RESULTS:
            headers = {
                'X-Plex-Container-Start': str(start),
                'X-Plex-Container-Size': str(SEARCH_PAGE_SIZE),
            }
            payload = self._request(path, params=params, headers=headers)
            page_items = _get_entries(payload)
            if not page_items:
                break
            results.extend(page_items)
            container = payload.get('MediaContainer') or {}
            try:
                total_size = int(container.get('totalSize'))
            except (TypeError, ValueError, OverflowError):
                total_size = None
            if total_size is not None and total_size > MAX_SEARCH_RESULTS:
                error_type = (
                    PlexFilterTooBroadError
                    if params else RuntimeError
                )
                raise error_type(
                    f'{description}가 {MAX_SEARCH_RESULTS}개를 초과해 '
                    '대상을 안전하게 확정할 수 없습니다.'
                )
            if total_size is not None and len(results) >= total_size:
                break
            if len(page_items) < SEARCH_PAGE_SIZE:
                break
            if len(results) >= MAX_SEARCH_RESULTS:
                error_type = (
                    PlexFilterTooBroadError
                    if params else RuntimeError
                )
                raise error_type(
                    f'{description}가 {MAX_SEARCH_RESULTS}개에 도달해 '
                    '대상을 안전하게 확정할 수 없습니다.'
                )
            start += len(page_items)
        return _deduplicate_items(results)

    def _get_tv_file_filter_candidates(
        self, section_id: str, file_filter: str,
    ) -> list[dict[str, Any]]:
        """라이브러리 내 Episode를 Plex file 경로 필터로 좁혀 조회한다."""
        path = f'/library/sections/{quote(str(section_id), safe="")}/all'
        return self._get_paginated_entries(
            path,
            'TV 파일 경로 필터 결과',
            params={
                'type': TYPE_CODES['episode'],
                'sourceType': TV_EPISODE_SOURCE_TYPE,
                'file': _build_file_filter_value(file_filter),
            },
        )

    def _load_tv_target(
        self,
        rating_key: str,
        target_type: str,
        section_id: str,
        expected_show_key: str = '',
    ) -> dict[str, Any]:
        """상위 Episode에서 찾은 ID의 유형·라이브러리·부모 Show를 검증한다."""
        item = self._load_item(rating_key)
        actual_type = str(item.get('type') or '').casefold()
        if actual_type != target_type:
            raise RuntimeError(
                f'Plex TV 대상 유형이 일치하지 않습니다: '
                f'요청={target_type}, 실제={actual_type or "(없음)"}'
            )
        actual_section = str(item.get('librarySectionID') or section_id)
        if actual_section != str(section_id):
            raise RuntimeError(
                '검색한 Plex TV 대상이 요청한 라이브러리에 속하지 않습니다.'
            )
        if (
            target_type == 'season'
            and expected_show_key
            and str(item.get('parentRatingKey') or '') != expected_show_key
        ):
            raise RuntimeError('검색한 Season이 경로의 Show에 속하지 않습니다.')
        return item

    def _find_tv_file_filter_episodes(
        self,
        section_id: str,
        target_type: str,
        target_path: str,
        module: Any,
    ) -> list[dict[str, Any]]:
        """여러 경로 힌트를 검색하고 실제 Part.file이 일치하는 Episode만 반환한다."""
        for hint in _get_tv_file_filter_hints(
            target_path, target_type, module,
        ):
            try:
                candidates = self._get_tv_file_filter_candidates(
                    section_id, hint,
                )
            except PlexAPIError as exc:
                if exc.status_code in {400, 422}:
                    continue
                raise
            except PlexFilterTooBroadError:
                continue

            candidates = [
                item for item in candidates
                if str(item.get('type') or 'episode').casefold() == 'episode'
                and str(item.get('librarySectionID') or section_id)
                == str(section_id)
            ]
            matches = _filter_by_media_path(
                candidates, target_path, target_type, module,
            )
            if matches:
                return matches
        return []

    def _get_tv_target_keys(
        self,
        episodes: list[dict[str, Any]],
        target_type: str,
    ) -> tuple[str, str]:
        """일치 Episode에서 대상 ratingKey와 검증할 상위 Show 키를 추출한다."""
        target_field = TV_TARGET_KEY_FIELDS[target_type]
        target_keys = {
            _get_rating_key(item) if target_type == 'episode'
            else str(item.get(target_field) or '')
            for item in episodes
        }
        target_keys.discard('')
        if not target_keys:
            return '', ''

        label = {
            'show': 'Show',
            'season': 'Season',
            'episode': 'Episode',
        }[target_type]
        target = _select_unique(
            [
                {'ratingKey': key, 'title': key}
                for key in sorted(target_keys)
            ],
            f'{label} 경로 필터',
        )
        expected_show_key = ''
        if target_type == 'season':
            show_keys = {
                str(item.get('grandparentRatingKey') or '')
                for item in episodes
            }
            show_keys.discard('')
            if show_keys:
                show = _select_unique(
                    [
                        {'ratingKey': key, 'title': key}
                        for key in sorted(show_keys)
                    ],
                    'Season 상위 Show 경로',
                )
                expected_show_key = _get_rating_key(show)
        return _get_rating_key(target), expected_show_key

    def _resolve_tv_file_filter(
        self,
        section_id: str,
        target_type: str,
        target_path: str,
        module: Any,
    ) -> dict[str, Any] | None:
        """경로 필터 Episode의 상위 ratingKey로 TV 대상을 빠르게 확정한다."""
        episodes = self._find_tv_file_filter_episodes(
            section_id, target_type, target_path, module,
        )
        rating_key, expected_show_key = self._get_tv_target_keys(
            episodes, target_type,
        )
        if not rating_key:
            return None
        return self._load_tv_target(
            rating_key,
            target_type,
            section_id,
            expected_show_key=expected_show_key,
        )

    def _search_autocomplete_items(
        self, section_id: str, title: str, target_type: str,
    ) -> list[dict[str, Any]]:
        """지정 라이브러리와 미디어 유형에서 제목 자동완성 후보를 반환한다."""
        type_code = TYPE_CODES.get(target_type)
        if type_code is None:
            raise ValueError(
                f'자동완성을 지원하지 않는 Plex 유형입니다: {target_type}'
            )
        payload = self._request(
            f'/library/sections/{quote(str(section_id), safe="")}/autocomplete',
            params={'title.query': title, 'type': type_code},
        )
        return _deduplicate_items(_get_entries(payload))

    def _search_hub_items(
        self, section_id: str, title: str, target_type: str,
    ) -> list[dict[str, Any]]:
        """Plex Search Hub에서 지정한 미디어 유형의 검색 결과를 반환한다."""
        payload = self._request(
            '/hubs/search',
            params={
                'query': title,
                'sectionId': section_id,
                'limit': SEARCH_HUB_LIMIT,
            },
        )
        container = payload.get('MediaContainer') or {}
        candidates = []
        result_tags = (
            'Metadata', 'Video', 'Directory', 'Show', 'Movie',
            'Season', 'Episode', 'Artist', 'Album', 'Track',
        )
        for hub in _as_list(container.get('Hub')):
            hub_type = str(
                hub.get('type') or hub.get('hubIdentifier') or '',
            ).casefold().rsplit('.', 1)[-1]
            if hub_type != target_type:
                continue
            for tag in result_tags:
                candidates.extend(_as_list(hub.get(tag)))
        return _deduplicate_items(candidates)

    def _load_candidates(
        self,
        candidates: list[dict[str, Any]],
        section_id: str,
        title: str,
        target_type: str,
        allow_original_title: bool = False,
    ) -> list[dict[str, Any]]:
        """검색 후보의 유형·라이브러리·제목을 상세 객체로 검증한다."""
        results = []
        seen_rating_keys = set()
        for candidate in candidates:
            candidate_section = str(candidate.get('librarySectionID') or '')
            if candidate_section and candidate_section != str(section_id):
                continue
            candidate_type = str(candidate.get('type') or '').casefold()
            if candidate_type and candidate_type != target_type:
                continue

            original_title_match = (
                allow_original_title
                and str(candidate.get('reason') or '').casefold()
                == 'originaltitle'
            )
            if (
                not _matches_title_aliases(candidate, title)
                and not original_title_match
            ):
                continue

            rating_key = _get_rating_key(candidate)
            if not rating_key or rating_key in seen_rating_keys:
                continue
            seen_rating_keys.add(rating_key)
            item = self._load_item(rating_key)
            if str(item.get('type') or '').casefold() != target_type:
                continue
            item_section = str(
                item.get('librarySectionID') or candidate_section,
            )
            if item_section != str(section_id):
                continue
            if (
                not _matches_title_aliases(item, title)
                and not original_title_match
            ):
                continue
            results.append(item)
        return results

    def _load_autocomplete_candidates(
        self, section_id: str, title: str, target_type: str,
    ) -> list[dict[str, Any]]:
        """자동완성 후보를 상세 조회해 정확한 대상만 반환한다."""
        return self._load_candidates(
            self._search_autocomplete_items(section_id, title, target_type),
            section_id, title, target_type,
        )

    def _load_hub_candidates(
        self, section_id: str, title: str, target_type: str,
    ) -> list[dict[str, Any]]:
        """Search Hub 후보를 상세 조회해 원제목 검색까지 검증한다."""
        return self._load_candidates(
            self._search_hub_items(section_id, title, target_type),
            section_id, title, target_type, allow_original_title=True,
        )

    def _load_search_candidates(
        self, section_id: str, title: str, target_type: str,
    ) -> list[dict[str, Any]]:
        """자동완성을 우선 사용하고 정확한 후보가 없을 때만 Search Hub를 조회한다."""
        candidates = self._load_autocomplete_candidates(
            section_id, title, target_type,
        )
        if candidates:
            return candidates
        return self._load_hub_candidates(section_id, title, target_type)

    def _load_item(self, rating_key: str) -> dict[str, Any]:
        """ratingKey 상세 객체를 조회한다."""
        payload = self._request(f'/library/metadata/{quote(rating_key, safe="")}')
        return _select_unique(
            _get_entries(payload), f'ratingKey={rating_key} 상세 객체',
        )

    def _get_show_episodes(
        self, show: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Show의 ratingKey로 전체 Episode를 직접 조회한다."""
        rating_key = _get_rating_key(show)
        path = f'/library/metadata/{quote(rating_key, safe="")}/allLeaves'
        return [
            item for item in self._get_paginated_entries(path, 'Show Episode 수')
            if str(item.get('type') or '').casefold() == 'episode'
        ]

    def _get_children(self, rating_key: str) -> list[dict[str, Any]]:
        """Album의 자식 Track을 공통 페이지 조회기로 가져온다."""
        path = f'/library/metadata/{quote(rating_key, safe="")}/children'
        return self._get_paginated_entries(path, 'Album Track 수')

    def _resolve_show(
        self,
        section_id: str,
        show_title: str,
        folder_name: str,
    ) -> dict[str, Any]:
        """Plex 검색 결과를 제목·연도·라이브러리 기준으로 검증해 Show를 확정한다."""
        year_match = re.search(r'\b(19|20)\d{2}\b', folder_name)
        year = year_match.group(0) if year_match else ''
        candidates = self._load_autocomplete_candidates(
            section_id, show_title, 'show',
        )
        if year:
            candidates = _filter_by_year(candidates, year)
        if not candidates:
            candidates = self._load_hub_candidates(
                section_id, show_title, 'show',
            )
            if year:
                candidates = _filter_by_year(candidates, year)
        return _select_unique(
            candidates, f'Show "{show_title}"',
        )

    def _get_season_parent_keys(
        self,
        episodes: list[dict[str, Any]],
        target_path: str,
        module: Any,
    ) -> set[str]:
        """대상 시즌 경로와 Episode parentIndex로 Season ID 후보를 추출한다."""
        parent_keys = {
            str(item.get('parentRatingKey'))
            for item in _filter_by_media_path(
                episodes, target_path, 'season', module,
            )
            if item.get('parentRatingKey')
        }
        if parent_keys:
            return parent_keys

        season_directory = module.dirname(target_path)
        expected_index = _get_season_index(
            module.basename(season_directory),
        )
        if expected_index is None:
            return set()

        for item in episodes:
            try:
                parent_index = int(item.get('parentIndex') or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            parent_key = item.get('parentRatingKey')
            if parent_index == expected_index and parent_key:
                parent_keys.add(str(parent_key))
        return parent_keys

    def _resolve_season(
        self,
        show: dict[str, Any],
        episodes: list[dict[str, Any]],
        target_path: str,
        module: Any,
    ) -> dict[str, Any]:
        """대상 시즌 폴더의 Episode 부모 ratingKey로 Season을 확정한다."""
        parent_keys = self._get_season_parent_keys(
            episodes, target_path, module,
        )
        season_key = _select_unique(
            [{'ratingKey': key, 'title': key} for key in parent_keys],
            'Season 경로',
        )
        season = self._load_item(_get_rating_key(season_key))
        if (
            str(season.get('type') or '').casefold() != 'season'
            or str(season.get('parentRatingKey') or '')
            != _get_rating_key(show)
        ):
            raise RuntimeError('검색한 Season이 해당 Show에 속하지 않습니다.')
        return season

    def _resolve_movie(
        self, section_id: str, title: str, target_path: str, module: Any,
    ) -> dict[str, Any]:
        """영화 제목 검색 결과 중 실제 미디어 경로가 일치하는 항목을 반환한다."""
        candidates = self._load_autocomplete_candidates(
            section_id, title, 'movie',
        )
        if not candidates:
            candidates = self._load_hub_candidates(
                section_id, title, 'movie',
            )
        matches = _filter_by_media_path(
            candidates, target_path, 'movie', module,
        )
        return _select_unique(matches, f'Movie "{title}"')

    def _resolve_artist(
        self, section_id: str, title: str,
    ) -> dict[str, Any]:
        """아티스트 제목이 정확히 일치하는 Artist를 반환한다."""
        candidates = self._load_search_candidates(
            section_id, title, 'artist',
        )
        return _select_unique(candidates, f'Artist "{title}"')

    def _resolve_tv_child(
        self,
        section_id: str,
        show_title: str,
        show_folder: str,
        target_type: str,
        target_path: str,
        module: Any,
    ) -> dict[str, Any]:
        """경로 필터를 우선 사용하고 실패하면 Show의 하위 메타데이터로 찾는다."""
        filtered_target = self._resolve_tv_file_filter(
            section_id, target_type, target_path, module,
        )
        if filtered_target is not None:
            return filtered_target
        show = self._resolve_show(section_id, show_title, show_folder)
        episodes = self._get_show_episodes(show)
        if target_type == 'season':
            return self._resolve_season(show, episodes, target_path, module)
        matches = _filter_by_media_path(
            episodes, target_path, 'episode', module,
        )
        return _select_unique(
            matches, f'Episode "{module.basename(target_path)}"',
        )

    def _resolve_album(
        self, section_id: str, artist_name: str, album_name: str,
    ) -> dict[str, Any]:
        """앨범 제목과 상위 Artist를 함께 비교해 Album을 유일하게 찾는다."""
        candidates = self._load_autocomplete_candidates(
            section_id, album_name, 'album',
        )
        normalized_artist = _normalized_title(artist_name)
        matches = [
            item for item in candidates
            if _normalized_title(str(item.get('parentTitle') or ''))
            == normalized_artist
        ]
        if not matches:
            candidates = self._load_hub_candidates(
                section_id, album_name, 'album',
            )
            matches = [
                item for item in candidates
                if _normalized_title(str(item.get('parentTitle') or ''))
                == normalized_artist
            ]
        return _select_unique(matches, f'Album "{album_name}"')

    def _resolve_track(
        self,
        section_id: str,
        artist_name: str,
        album_name: str,
        target_path: str,
        module: Any,
    ) -> dict[str, Any]:
        """앨범 자식 Track 중 Part.file 경로가 메타데이터 파일과 일치하는 항목을 찾는다."""
        album = self._resolve_album(section_id, artist_name, album_name)
        tracks = [
            item for item in self._get_children(_get_rating_key(album))
            if str(item.get('type') or '').casefold() == 'track'
        ]
        matches = _filter_by_media_path(
            tracks, target_path, 'track', module,
        )
        return _select_unique(
            matches, f'Track "{module.basename(target_path)}"',
        )

    def _resolve_target(
        self,
        target_type: str,
        section_id: str,
        first_name: str,
        second_name: str,
        show_folder: str,
        target_path: str,
        module: Any,
    ) -> dict[str, Any]:
        """유형별 검색 전략으로 메타데이터 아이템 하나를 찾는다."""
        if target_type == 'show':
            filtered_target = self._resolve_tv_file_filter(
                section_id, target_type, target_path, module,
            )
            if filtered_target is not None:
                return filtered_target
            return self._resolve_show(section_id, first_name, show_folder)
        if target_type == 'movie':
            return self._resolve_movie(
                section_id, first_name, target_path, module,
            )
        if target_type == 'artist':
            return self._resolve_artist(section_id, first_name)
        if target_type in {'season', 'episode'}:
            return self._resolve_tv_child(
                section_id, first_name, show_folder,
                target_type, target_path, module,
            )
        if target_type == 'album':
            return self._resolve_album(section_id, first_name, second_name)
        if target_type == 'track':
            return self._resolve_track(
                section_id, first_name, second_name, target_path, module,
            )
        raise RuntimeError(f'지원하지 않는 Plex 대상 유형입니다: {target_type}')

    def _build_target(
        self,
        item: dict[str, Any],
        target_type: str,
        section: dict[str, Any],
        section_id: str,
    ) -> PlexMetadataTarget:
        """검색한 아이템의 유형과 ratingKey를 검증해 대상 객체를 구성한다."""
        actual_type = str(item.get('type') or '').casefold()
        if actual_type != target_type:
            raise RuntimeError(
                f'Plex 아이템 유형이 일치하지 않습니다: '
                f'요청={target_type}, 실제={actual_type or "(없음)"}'
            )
        rating_key = _get_rating_key(item)
        if not rating_key:
            raise RuntimeError('Plex 검색 결과에 ratingKey가 없습니다.')
        return PlexMetadataTarget(
            rating_key=rating_key,
            target_type=target_type,
            title=str(item.get('title') or ''),
            section_id=section_id,
            section_uuid=str(section.get('uuid') or ''),
        )

    def resolve(self, target_path: str) -> PlexMetadataTarget:
        """메타데이터 파일 경로를 검증된 Plex 아이템 식별 정보로 변환한다."""
        module = _get_path_module(target_path)
        normalized_path = _normalize_path(target_path, module)
        section, section_id = self._get_section_context(
            normalized_path, module,
        )
        target_type = infer_target_type(
            str(section.get('type') or ''), normalized_path,
        )
        first_name, second_name, show_folder = _get_target_scope(
            target_type, normalized_path, module,
        )
        item = self._resolve_target(
            target_type, section_id, first_name, second_name,
            show_folder, normalized_path, module,
        )
        return self._build_target(item, target_type, section, section_id)
