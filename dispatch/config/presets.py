"""Destination 프리셋 YAML 로더."""

import re
from pathlib import Path
from typing import Any

import yaml

_REPORTED_PRESET_ERRORS: dict[str, str] = {}


class DestinationPresetMap(dict[str, dict[str, Any]]):
    """검증 통과 프리셋과 거부된 항목의 오류를 함께 보관한다."""

    invalid_entries: dict[str, str]

    def __init__(
        self,
        presets: dict[str, dict[str, Any]],
        invalid_entries: dict[str, str],
    ) -> None:
        """유효 프리셋과 거부된 프리셋 오류를 초기화한다."""
        super().__init__(presets)
        self.invalid_entries = invalid_entries


def _load_preset_mapping(path: Path, source_name: str) -> dict[Any, Any]:
    """YAML 최상위 값이 객체인지 검증한다."""
    data = yaml.safe_load(path.read_text(encoding='utf-8'))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f'{source_name}은 객체 형식이어야 합니다.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.
    return data


def _merge_preset_config(
    destination: dict[str, Any], source: dict[str, Any],
) -> None:
    """사용자 설정의 중첩 객체를 기본 프리셋에 재귀 병합한다."""
    for key, value in source.items():
        current = destination.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _merge_preset_config(current, value)
        else:
            destination[key] = value


def load_server_presets(
    default_path: str, user_path: str | None = None,
) -> dict[str, dict[str, Any]]:
    """기본 YAML 프리셋에 사용자 YAML의 추가·재정의 항목을 병합한다."""
    default_data = _load_preset_mapping(
        Path(default_path), '기본 Destination 프리셋 YAML',
    )

    presets: dict[str, dict[str, Any]] = {}
    for name, config in default_data.items():
        if not isinstance(config, dict):
            raise ValueError(  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.
                f'기본 Destination 프리셋 설정은 객체여야 합니다: {name}'
            )
        presets[str(name)] = dict(config)

    if user_path:
        user_file = Path(user_path)
        if not user_file.exists():
            user_file.parent.mkdir(parents=True, exist_ok=True)
            default_template = Path(default_path).read_text(encoding='utf-8')
            commented_defaults = ''.join(
                f'# {line}' if line.strip() else '#\n'
                for line in default_template.splitlines(keepends=True)
            )
            user_file.write_text(
                '# 기본 프리셋은 files/dispatch_presets.yaml에서 관리합니다.\n'
                '# 아래 기본 템플릿은 참고용으로 주석 처리되어 있습니다.\n'
                '# 기본 프리셋을 재정의하거나 사용자 프리셋을 추가하려면\n'
                '# 해당 항목의 주석을 해제하고 수정하세요.\n\n'
                f'{commented_defaults}',
                encoding='utf-8',
            )
        user_data = _load_preset_mapping(
            user_file, '사용자 Destination 프리셋 YAML',
        )

        for name, config in user_data.items():
            if (
                not isinstance(name, str)
                or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', name)
            ):
                raise ValueError(f'사용할 수 없는 Destination 프리셋 이름입니다: {name}')
            if not isinstance(config, dict):
                raise ValueError(f'Destination 프리셋 설정은 객체여야 합니다: {name}')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.
            preset = presets.setdefault(name, {})
            _merge_preset_config(preset, config)
            preset.setdefault('label', name)

    return presets


def validate_server_presets(
    presets: dict[str, dict[str, Any]], logger: Any,
) -> DestinationPresetMap:
    """호환되지 않는 프리셋을 오류 로그와 함께 제외한다."""
    from ..destinations.registry import validate_destination_preset

    valid_presets: dict[str, dict[str, Any]] = {}
    invalid_entries: dict[str, str] = {}
    for preset_key, preset in presets.items():
        try:
            validate_destination_preset(preset)
        except (TypeError, ValueError) as exc:
            error_message = str(exc)
            invalid_entries[preset_key] = error_message
            if _REPORTED_PRESET_ERRORS.get(preset_key) != error_message:
                logger.error(
                    '서버 프리셋을 등록하지 않습니다: preset_key=%s error=%s',
                    preset_key, error_message,
                )
                _REPORTED_PRESET_ERRORS[preset_key] = error_message
            continue
        valid_presets[preset_key] = preset

    for preset_key in tuple(_REPORTED_PRESET_ERRORS):
        if preset_key not in invalid_entries:
            _REPORTED_PRESET_ERRORS.pop(preset_key, None)

    return DestinationPresetMap(valid_presets, invalid_entries)


def get_destination_presets() -> dict[str, dict[str, Any]]:
    """기본·사용자 프리셋을 병합하고 유효한 항목만 반환한다."""
    from ...setup import F, P

    default_path = Path(__file__).parents[2] / 'files' / 'dispatch_presets.yaml'
    user_path = Path(F.config['path_data']) / 'db' / 'gds_tool_dispatch_presets.yaml'
    try:
        presets = load_server_presets(str(default_path), str(user_path))
        return validate_server_presets(presets, P.logger)
    except (OSError, ValueError, yaml.YAMLError):
        P.logger.exception(
            'Destination 프리셋 YAML을 읽지 못했습니다. '
            '설정을 수정한 뒤 다시 시도하세요. 기본 프리셋으로 대체하지 않습니다.'
        )
        raise
