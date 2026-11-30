"""Destination 유형을 해당 Dispatcher 구현 클래스에 연결한다."""

from typing import Any

from ..config.template import validate_path_rules
from .base import BaseDispatcher
from .config import get_destination_config
from .bookoasis.dispatcher import BookOasisDispatcher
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
    server_type: str,
    preset: dict[str, Any],
) -> str:
    """Destination 프리셋의 Dispatcher와 설정 구현체 등록 여부를 검증한다."""
    from .config import DESTINATION_CONFIG_REGISTRY

    if not isinstance(preset, dict):
        raise ValueError('Destination 프리셋 설정은 객체여야 합니다.')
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
    server_type = str(destination.get('server_type') or 'webhook').strip().lower()
    invalid_presets = getattr(presets, 'invalid_entries', {})
    if server_type in invalid_presets:
        raise ValueError(
            f'유효하지 않은 Destination 프리셋입니다: '
            f'{server_type} ({invalid_presets[server_type]})'
        )
    if server_type not in presets:
        raise ValueError(
            f'등록되지 않은 Destination 프리셋 유형입니다: {server_type}'
        )

    preset = presets[server_type]
    dispatcher_type = validate_destination_preset(server_type, preset)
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
