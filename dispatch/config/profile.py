"""실행 동작과 공유 서버 프로필을 결합하는 공용 설정 도구."""

from typing import Any

PROFILE_RUNTIME_FIELDS = (
    'preset_key',
    'server_config',
    'path_rules',
    'method',
    'url_template',
    'headers_template',
    'params_template',
    'body_type',
    'body_template',
    'verify_ssl',
)


def resolve_destination_config(
    destination: dict[str, Any],
    profile: dict[str, Any],
) -> dict[str, Any]:
    """서버 프로필 설정과 실행 동작별 정책을 합쳐 Dispatcher 입력을 만든다."""
    if not isinstance(destination, dict):
        raise ValueError('실행 동작 설정 형식이 올바르지 않습니다.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.
    if not isinstance(profile, dict):
        raise ValueError('서버 프로필 설정을 찾을 수 없습니다.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.

    resolved = dict(destination)
    for field in PROFILE_RUNTIME_FIELDS:
        resolved[field] = profile.get(field)

    server_config = profile.get('server_config')
    if not isinstance(server_config, dict):
        server_config = {}
    resolved['server_config'] = dict(server_config)
    resolved['profile_name'] = profile.get('name') or ''
    resolved['profile_id'] = profile.get('id')
    return resolved
