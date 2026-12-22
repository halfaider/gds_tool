"""Destination 유형을 해당 Dispatcher 구현 클래스에 연결한다."""

from typing import Any

from ..config.template import validate_path_rules
from .base import BaseDispatcher
from .bookoasis.dispatcher import BookOasisDispatcher
from .config import get_destination_config
from .discord.dispatcher import DiscordDispatcher
from .http.dispatcher import HttpDispatcher
from .kavita.dispatcher import KavitaDispatcher
from .plex.dispatcher import PlexDispatcher
from .rclone.dispatcher import RcloneDispatcher
from .shyni.dispatcher import ShyniDispatcher

DISPATCHER_REGISTRY: dict[str, type[BaseDispatcher]] = {
    'http': HttpDispatcher,
    'rclone': RcloneDispatcher,
    'discord': DiscordDispatcher,
    'kavita': KavitaDispatcher,
    'plex': PlexDispatcher,
    'bookoasis': BookOasisDispatcher,
    'shyni': ShyniDispatcher,
}


def validate_destination_preset(
    preset: dict[str, Any],
) -> str:
    """Destination 프리셋의 Dispatcher와 설정 구현체 등록 여부를 검증한다."""
    from .config import DESTINATION_CONFIG_REGISTRY

    if not isinstance(preset, dict):
        raise ValueError('Destination 프리셋 설정은 객체여야 합니다.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.
    validate_path_rules(preset.get('path_rules'))

    dispatcher_type = str(preset.get('dispatcher_type') or 'http').strip().lower()
    if dispatcher_type not in DISPATCHER_REGISTRY:
        raise ValueError(
            f'등록되지 않은 Destination Dispatcher 유형입니다: {dispatcher_type}'
        )
    get_destination_config(dispatcher_type)
    if dispatcher_type not in DESTINATION_CONFIG_REGISTRY:
        raise ValueError(
            f'Destination Dispatcher 설정 구현체가 등록되지 않았습니다: {dispatcher_type}'
        )
    return dispatcher_type


def get_dispatcher(
    destination: dict[str, Any],
    presets: dict[str, dict[str, Any]],
) -> BaseDispatcher:
    """검증된 Destination 프리셋에 해당하는 Dispatcher를 반환한다."""
    preset_key = str(destination.get('preset_key') or 'webhook').strip().lower()
    invalid_presets = getattr(presets, 'invalid_entries', {})
    if preset_key in invalid_presets:
        raise ValueError(
            f'유효하지 않은 서버 프리셋입니다: '
            f'{preset_key} ({invalid_presets[preset_key]})'
        )
    if preset_key not in presets:
        raise ValueError(
            f'등록되지 않은 서버 프리셋입니다: {preset_key}'
        )

    preset = presets[preset_key]
    dispatcher_type = validate_destination_preset(preset)
    destination['_dispatch_type'] = dispatcher_type
    dispatcher_class = DISPATCHER_REGISTRY[dispatcher_type]
    return dispatcher_class()


def register_dispatcher(
    dispatcher_type: str,
    dispatcher_class: type[BaseDispatcher],
) -> None:
    """Destination Dispatcher 구현을 추가로 등록한다."""
    key = str(dispatcher_type or '').strip().lower()
    if (
        not key
        or not isinstance(dispatcher_class, type)
        or not issubclass(dispatcher_class, BaseDispatcher)
    ):
        raise ValueError('dispatcher_type과 BaseDispatcher 구현 클래스가 필요합니다.')
    if key in DISPATCHER_REGISTRY:
        raise ValueError(f'이미 등록된 Dispatcher 유형입니다: {key}')
    DISPATCHER_REGISTRY[key] = dispatcher_class


__all__ = [
    'DISPATCHER_REGISTRY',
    'get_dispatcher',
    'register_dispatcher',
    'validate_destination_preset',
]
