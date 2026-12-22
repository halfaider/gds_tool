"""Destination별 설정 구현체 Registry."""

from typing import Any

from .base_config import BaseDestinationConfig

DESTINATION_CONFIG_REGISTRY: dict[str, type[BaseDestinationConfig]] = {}
_BUILTIN_CONFIGS_LOADED = False


def _load_builtin_destination_configs() -> None:
    """내장 Destination 설정 구현체를 최초 조회 시 등록한다."""
    global _BUILTIN_CONFIGS_LOADED
    if _BUILTIN_CONFIGS_LOADED:
        return

    from .bookoasis.config import BookOasisConfig
    from .discord.config import DiscordConfig
    from .kavita.config import KavitaConfig
    from .plex.config import PlexConfig
    from .rclone.config import RcloneConfig
    from .shyni.config import ShyniConfig

    DESTINATION_CONFIG_REGISTRY.update({
        'http': BaseDestinationConfig,
        'bookoasis': BookOasisConfig,
        'discord': DiscordConfig,
        'kavita': KavitaConfig,
        'plex': PlexConfig,
        'rclone': RcloneConfig,
        'shyni': ShyniConfig,
    })
    _BUILTIN_CONFIGS_LOADED = True


def get_destination_config(
    dispatcher_type: str,
    preset: dict[str, Any] | None = None,
) -> BaseDestinationConfig:
    """Dispatcher 유형에 연결된 설정 구현체를 반환한다."""
    _load_builtin_destination_configs()
    preset = preset if isinstance(preset, dict) else {}
    dispatcher_type = str(
        preset.get('dispatcher_type') or dispatcher_type or 'http'
    ).strip().lower()
    config_class = DESTINATION_CONFIG_REGISTRY.get(
        dispatcher_type, BaseDestinationConfig,
    )
    return config_class()


def register_destination_config(
    dispatcher_type: str,
    config_class: type[BaseDestinationConfig],
) -> None:
    """Destination 설정 구현체를 Registry에 등록한다."""
    _load_builtin_destination_configs()
    key = str(dispatcher_type or '').strip().lower()
    if (
        not key
        or not isinstance(config_class, type)
        or not issubclass(config_class, BaseDestinationConfig)
    ):
        raise ValueError('dispatcher_type과 BaseDestinationConfig 구현 클래스가 필요합니다.')
    if key in DESTINATION_CONFIG_REGISTRY:
        raise ValueError(f'이미 등록된 Destination 설정 유형입니다: {key}')
    DESTINATION_CONFIG_REGISTRY[key] = config_class


def get_destination_ui_options(
    presets: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """YAML 프리셋 선언 순서대로 선택 항목과 UI 기본값을 반환한다."""
    options = [
        {
            'preset_key': preset_key,
            'label': preset.get('label') or preset_key,
        }
        for preset_key, preset in presets.items()
    ]

    for option in options:
        preset_key = option['preset_key']
        preset = presets.get(preset_key, {})
        dispatcher_type = str(preset.get('dispatcher_type') or 'http')
        config = get_destination_config(dispatcher_type, preset)
        buffer = preset.get('buffer')
        buffer = buffer if isinstance(buffer, dict) else {}

        timeout = preset.get('timeout')
        if timeout is None:
            timeout = config.default_timeout or 60

        buffer_interval = buffer.get('interval')
        if buffer_interval is None:
            buffer_interval = preset.get('buffer_interval')
        if buffer_interval is None:
            buffer_interval = config.default_buffer_interval

        supports_body_template = (
            bool(config.uses_http_templates)
            or any(
                'body_template' in fields
                for fields in config.request_steps.values()
            )
        )
        option.update({
            'destination_ui_type': config.destination_ui_type,
            'operations': [dict(item) for item in config.operations],
            'default_operation': config.default_operation,
            'default_timeout': timeout,
            'default_buffer_strategy': (
                buffer.get('strategy') or config.default_buffer_strategy
            ),
            'default_buffer_interval': buffer_interval,
        })
        if not supports_body_template:
            option['supports_body_template'] = False

    return options


__all__ = [
    'DESTINATION_CONFIG_REGISTRY',
    'BaseDestinationConfig',
    'get_destination_config',
    'get_destination_ui_options',
    'register_destination_config',
]
