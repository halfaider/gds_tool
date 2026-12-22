"""Dispatch 그룹과 Destination 설정 CRUD를 처리한다."""

import re
from datetime import datetime
from typing import Any

from ...setup import F, db
from ..config.conditions import ConditionEvaluator, is_safe_regex_pattern
from ..config.destination import (
    normalize_buffer_settings,
    normalize_destination_path_rules,
    normalize_preset_key,
)
from ..config.presets import get_destination_presets
from ..destinations.config import get_destination_config
from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchGroup,
    ModelFPDispatchJob,
    ModelFPServerProfile,
)
from ..persistence.transaction import write_transaction_scope
from ..transport.http import (
    restore_sanitized_server_config,
    restore_sensitive_template,
    restore_sensitive_url,
)
from .payload import (
    parse_boolean,
    parse_integer,
    parse_json_object,
    parse_positive_integer_id_list,
)


def _parse_destination_order_value(value: Any) -> int:
    """Destination 실행 순서 값을 제한된 정수로 검증한다."""
    if isinstance(value, bool):
        raise ValueError('실행 순서는 0 이상의 정수여야 합니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.
    try:
        order = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('실행 순서는 0 이상의 정수여야 합니다.') from exc
    if order < 0 or order > 1_000_000 or (
        isinstance(value, float) and value != order
    ):
        raise ValueError('실행 순서는 0 이상 1000000 이하의 정수여야 합니다.')
    if isinstance(value, str) and value.strip() != str(order):
        raise ValueError('실행 순서는 정수 형식이어야 합니다.')
    return order


def _normalize_destination_order_entries(
    raw_entries: Any,
) -> dict[int, int]:
    """그룹 저장 요청의 Destination ID와 실행 순서 목록을 검증한다."""
    if not isinstance(raw_entries, list):
        raise ValueError('배포 실행 순서 데이터가 올바르지 않습니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.
    if len(raw_entries) > 100:
        raise ValueError('그룹당 실행 동작은 최대 100개까지 등록할 수 있습니다.')

    normalized = {}
    for entry in raw_entries:
        if not isinstance(entry, dict):
            raise ValueError('배포 실행 순서 데이터가 올바르지 않습니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.
        raw_id = entry.get('id')
        if isinstance(raw_id, bool):
            raise ValueError('실행 계획의 동작 ID가 올바르지 않습니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.
        if isinstance(raw_id, int):
            destination_id = raw_id
        elif isinstance(raw_id, str) and raw_id.strip().isdigit():
            destination_id = int(raw_id.strip())
        elif isinstance(raw_id, float) and raw_id.is_integer():
            destination_id = int(raw_id)
        else:
            raise ValueError('실행 계획의 동작 ID가 올바르지 않습니다.')
        if destination_id <= 0:
            raise ValueError('실행 계획의 동작 ID가 올바르지 않습니다.')
        if destination_id in normalized:
            raise ValueError('실행 계획에 중복된 동작 ID가 있습니다.')
        normalized[destination_id] = _parse_destination_order_value(
            entry.get('order'),
        )
    return normalized


def _has_active_destination_snapshot(destination_ids: set[int]) -> bool:
    """대기 또는 실행 중인 작업이 지정한 Destination ID를 참조하는지 확인한다."""
    if not destination_ids:
        return False

    active_snapshots = db.session.query(
        ModelFPDispatchJob.destination_ids
    ).filter(
        ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
    ).all()
    return any(
        destination_ids.intersection(row[0] or [])
        for row in active_snapshots
    )


def _normalize_group_conditions(raw_conditions: Any) -> dict[str, Any]:
    """사용자 입력 그룹 조건의 형식과 필드를 검증하고 표준 구조로 정규화한다."""
    if raw_conditions is None:
        raw_conditions = {'logic': 'OR', 'groups': []}
    if not isinstance(raw_conditions, dict) or not isinstance(raw_conditions.get('groups', []), list):
        raise ValueError('조건 그룹 형식이 올바르지 않습니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.

    group_logic = str(raw_conditions.get('logic') or 'OR').upper()
    groups = raw_conditions.get('groups') or []
    if group_logic not in ('AND', 'OR'):
        raise ValueError('그룹 조합은 AND 또는 OR이어야 합니다.')
    if len(groups) > 20:
        raise ValueError('조건 그룹은 최대 20개까지 등록할 수 있습니다.')

    total_conditions = 0
    normalized_groups = []
    for group_data in groups:
        if not isinstance(group_data, dict):
            raise ValueError('조건 그룹 형식이 올바르지 않습니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.
        group_logic_inner = str(group_data.get('logic') or 'AND').upper()
        group_conditions = group_data.get('conditions')
        if group_logic_inner not in ('AND', 'OR'):
            raise ValueError('그룹 내부 조건 조합은 AND 또는 OR이어야 합니다.')
        if not isinstance(group_conditions, list) or not group_conditions:
            raise ValueError('비어 있는 조건 그룹은 저장할 수 없습니다.')
        total_conditions += len(group_conditions)
        if total_conditions > 100:
            raise ValueError('조건은 전체 최대 100개까지 등록할 수 있습니다.')

        normalized_group = []
        for condition in group_conditions:
            if not isinstance(condition, dict):
                raise ValueError('조건 형식이 올바르지 않습니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.
            field = condition.get('field')
            operator = condition.get('operator')
            if not isinstance(field, str) or field not in ConditionEvaluator.SUPPORTED_FIELDS:
                raise ValueError('지원하지 않는 조건 필드입니다.')
            if not isinstance(operator, str) or operator not in ConditionEvaluator.SUPPORTED_OPERATORS:
                raise ValueError('지원하지 않는 조건 연산자입니다.')
            value = '' if condition.get('value') is None else str(condition.get('value'))
            value = value[:2048]
            if operator in ('contains', 'not_contains') and not value:
                raise ValueError(
                    f'{operator} 조건에는 비어 있지 않은 값을 입력하세요.'
                )
            if operator == 'regex':
                if not value.strip():
                    raise ValueError('정규식 조건에는 비어 있지 않은 패턴을 입력하세요.')
                if not is_safe_regex_pattern(value):
                    raise ValueError('정규식이 너무 길거나 위험한 중첩 반복 패턴을 포함합니다.')
                try:
                    re.compile(value)
                except re.error as exc:
                    raise ValueError(f'정규식 문법이 올바르지 않습니다: {exc}')
            normalized_group.append({
                'field': field,
                'operator': operator,
                'value': value,
            })
        normalized_groups.append({
            'logic': group_logic_inner,
            'conditions': normalized_group,
        })
    return {'logic': group_logic, 'groups': normalized_groups}


class DispatchSettingsHandlerMixin:
    """Dispatch 그룹 및 Destination 설정 명령을 제공한다."""

    @staticmethod
    def _handle_group_save(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """Destination 그룹과 실행 계획의 동작 순서를 저장한다."""
        try:
            payload = parse_json_object(arg1, label='그룹 저장 데이터')
            conditions = _normalize_group_conditions(payload.get('conditions'))
            enabled = parse_boolean(
                payload.get('enabled'), label='그룹 활성화', default=True,
            )
            raw_group_id = payload.get('id')
            if isinstance(raw_group_id, bool):
                raise ValueError('배포 그룹 ID가 올바르지 않습니다.')  # noqa: TRY004 - API 입력 검증 오류는 ValueError로 통일한다.
            if raw_group_id in (None, ''):
                group_id = None
            else:
                try:
                    group_id = int(raw_group_id)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(
                        '배포 그룹 ID가 올바르지 않습니다.'
                    ) from exc
                if group_id <= 0 or (
                    isinstance(raw_group_id, float)
                    and raw_group_id != group_id
                ):
                    raise ValueError('배포 그룹 ID가 올바르지 않습니다.')
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}
        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPDispatchGroup,
        ):
            group_item = (
                db.session.query(ModelFPDispatchGroup).filter(
                    ModelFPDispatchGroup.id == group_id
                ).first()
                if group_id is not None else ModelFPDispatchGroup()
            )
            if group_item is None:
                return {'ret': 'warning', 'msg': '배포 그룹을 찾을 수 없습니다.'}


            name = str(payload.get('name') or '').strip()[:120]
            if not name:
                return {'ret': 'warning', 'msg': '그룹 이름을 입력하세요.'}

            try:
                destination_ids = parse_positive_integer_id_list(
                    payload.get('destination_ids'),
                    label='실행 동작 ID 목록', limit=100,
                )
                raw_destination_orders = payload.get('destination_orders')
                destination_orders = (
                    _normalize_destination_order_entries(raw_destination_orders)
                    if raw_destination_orders is not None else {
                        destination_id: order
                        for order, destination_id in enumerate(destination_ids)
                    }
                )
                if set(destination_orders) != set(destination_ids):
                    raise ValueError
            except (TypeError, ValueError, OverflowError) as exc:
                return {
                    'ret': 'warning',
                    'msg': str(exc) or '실행 계획 순서 데이터가 올바르지 않습니다.',
                }

            group_item.name = name
            group_item.description = str(payload.get('description') or '')[:500]
            group_item.enabled = enabled
            group_item.conditions = conditions
            group_item.updated_time = datetime.now()
            if group_item.id is None:
                db.session.add(group_item)
                db.session.flush()

            steps = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.group_id == group_item.id
            ).all()
            step_by_id = {item.id: item for item in steps}
            if set(destination_ids) != set(step_by_id):
                return {
                    'ret': 'warning',
                    'msg': '그룹의 실행 계획이 변경되었습니다. 다시 열어 저장하세요.',
                }

            for destination_id, order in destination_orders.items():
                step_by_id[destination_id].sort_order = order
            db.session.commit()
            return {'ret': 'success', 'msg': '그룹과 실행 순서를 저장했습니다.', 'id': group_item.id}

    @staticmethod
    def _handle_group_toggle(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """Destination 그룹의 활성화 상태를 전환한다."""
        group_id = parse_integer(arg1)
        if group_id is None or group_id <= 0:
            return {'ret': 'warning', 'msg': '배포 그룹 ID가 올바르지 않습니다.'}
        with F.app.app_context():
            group_item = ModelFPDispatchGroup.get_by_id(group_id)
            if group_item is None:
                return {'ret': 'warning', 'msg': '배포 그룹을 찾을 수 없습니다.'}
            group_item.enabled = not bool(group_item.enabled)
            group_item.updated_time = datetime.now()
            group_item.save()
            return {'ret': 'success', 'enabled': group_item.enabled}

    @staticmethod
    def _handle_group_delete(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """활성 작업이 그룹 또는 내부 실행 동작을 참조하지 않을 때 그룹을 삭제한다."""
        try:
            group_id = int(arg1)
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': '배포 그룹 ID가 올바르지 않습니다.'}

        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPDispatchGroup,
        ):
            group_item = db.session.query(ModelFPDispatchGroup).filter(
                ModelFPDispatchGroup.id == group_id
            ).first()
            if group_item is None:
                return {'ret': 'warning', 'msg': '배포 그룹을 찾을 수 없습니다.'}
            active_job = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.group_id == group_item.id,
                ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
            ).first()
            group_destination_ids = {
                row[0]
                for row in db.session.query(ModelFPDestination.id).filter(
                    ModelFPDestination.group_id == group_item.id,
                ).all()
            }
            if active_job or _has_active_destination_snapshot(group_destination_ids):
                return {
                    'ret': 'warning',
                    'msg': (
                        '대기 중이거나 실행 중인 작업에서 사용하는 그룹 또는 실행 동작입니다. '
                        '작업이 완료된 뒤 그룹을 삭제하세요.'
                    ),
                }
            db.session.query(ModelFPDestination).filter(
                ModelFPDestination.group_id == group_item.id
            ).delete(synchronize_session=False)
            db.session.delete(group_item)
            db.session.commit()
            return {'ret': 'success', 'msg': '그룹과 내부 실행 동작을 삭제했습니다.'}

    @staticmethod
    def _handle_profile_save(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """서버 프로필의 연결 정보와 요청 설정을 검증하고 저장한다."""
        try:
            payload = parse_json_object(arg1, label='서버 프로필 저장 데이터')
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}

        raw_profile_id = payload.get('id')
        try:
            profile_id = int(raw_profile_id) if raw_profile_id else None
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': '서버 프로필 ID가 올바르지 않습니다.'}

        name = str(payload.get('name') or '').strip()[:120]
        if not name:
            return {'ret': 'warning', 'msg': '서버 프로필 이름을 입력하세요.'}

        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPServerProfile,
        ):
            profile = (
                db.session.query(ModelFPServerProfile).filter(
                    ModelFPServerProfile.id == profile_id,
                ).first()
                if profile_id else ModelFPServerProfile()
            )
            if profile is None:
                return {'ret': 'warning', 'msg': '서버 프로필을 찾을 수 없습니다.'}

            raw_preset_key = payload.get('preset_key')
            if (
                raw_preset_key is None
                or (
                    isinstance(raw_preset_key, str)
                    and not raw_preset_key.strip()
                )
            ):
                raw_preset_key = profile.preset_key if profile_id else None
            try:
                preset_key = normalize_preset_key(raw_preset_key)
            except ValueError as exc:
                return {'ret': 'warning', 'msg': str(exc)}

            if profile_id and profile.preset_key != preset_key:
                usage_count = db.session.query(ModelFPDestination.id).filter(
                    ModelFPDestination.profile_id == profile_id,
                ).count()
                if usage_count:
                    return {
                        'ret': 'warning',
                        'msg': (
                            '사용 중인 서버 프로필의 프리셋은 변경할 수 없습니다. '
                            '새 프로필을 만들고 실행 동작에 다시 할당하세요.'
                        ),
                    }

            server_presets = get_destination_presets()
            invalid_entries = getattr(server_presets, 'invalid_entries', {})
            if preset_key in invalid_entries:
                return {
                    'ret': 'danger',
                    'msg': f'서버 프리셋이 유효하지 않습니다: {invalid_entries[preset_key]}',
                }
            if preset_key not in server_presets:
                return {
                    'ret': 'warning',
                    'msg': f'등록되지 않은 서버 프리셋입니다: {preset_key}',
                }

            preset = server_presets[preset_key]
            dispatcher_type = str(preset.get('dispatcher_type') or 'http')
            destination_config = get_destination_config(dispatcher_type, preset)
            previous_profile = profile.as_dict() if profile_id else {}
            same_preset_key = bool(
                profile_id and profile.preset_key == preset_key
            )
            previous_server_config = previous_profile.get('server_config')
            previous_server_config = (
                previous_server_config
                if isinstance(previous_server_config, dict) else {}
            )
            previous_request_settings = previous_server_config.get('request_settings')
            previous_request_settings = (
                previous_request_settings
                if isinstance(previous_request_settings, dict) else {}
            )

            raw_request_settings = payload.get('request_settings')
            if isinstance(raw_request_settings, dict):
                raw_request_settings = dict(raw_request_settings)
                for field in ('headers_template', 'params_template', 'body_template'):
                    if field in raw_request_settings:
                        raw_request_settings[field] = restore_sensitive_template(
                            raw_request_settings[field],
                            previous_request_settings.get(field)
                            if same_preset_key else '',
                        )

            settings_payload = dict(payload)
            settings_payload['url_template'] = restore_sensitive_url(
                str(payload.get('url_template') or '')[:2048],
                previous_profile.get('url_template') if same_preset_key else '',
            )
            for field in ('headers_template', 'params_template', 'body_template'):
                settings_payload[field] = restore_sensitive_template(
                    payload.get(field),
                    previous_profile.get(field) if same_preset_key else '',
                )
            if not isinstance(raw_request_settings, dict):
                raw_request_settings = {}
            else:
                raw_request_settings = dict(raw_request_settings)
            for field in ('headers_template', 'params_template', 'body_template'):
                if field not in raw_request_settings:
                    raw_request_settings[field] = settings_payload.get(field)

            server_config_payload = settings_payload.get('server_config')
            if isinstance(server_config_payload, dict):
                server_config_payload = restore_sanitized_server_config(
                    server_config_payload,
                    previous_server_config if same_preset_key else {},
                )
                connection = server_config_payload.get('connection')
                if isinstance(connection, dict):
                    connection = dict(connection)
                    old_connection = previous_server_config.get('connection')
                    old_connection = (
                        old_connection if isinstance(old_connection, dict) else {}
                    )
                    connection['url'] = restore_sensitive_url(
                        connection.get('url'),
                        old_connection.get('url') if same_preset_key else '',
                    )
                    server_config_payload['connection'] = connection
                settings_payload['server_config'] = server_config_payload

            try:
                request_settings = destination_config.normalize_request_settings(
                    raw_request_settings,
                )
                raw_path_rules = payload.get('path_rules')
                if raw_path_rules is None:
                    raw_path_rules = (
                        previous_profile.get('path_rules')
                        if same_preset_key
                        else preset.get('path_rules')
                    )
                path_rules = (
                    normalize_destination_path_rules(raw_path_rules)
                    if destination_config.supports_path_rules else []
                )
                normalized = destination_config.normalize_settings(
                    settings_payload,
                    previous_profile,
                    preset,
                    {'strategy': 'batch', 'interval': 0},
                    request_settings,
                    [],
                )
            except (TypeError, ValueError, OverflowError) as exc:
                return {'ret': 'warning', 'msg': str(exc)}

            server_config = normalized.get('server_config')
            server_config = (
                dict(server_config) if isinstance(server_config, dict) else {}
            )
            # 이벤트 버퍼링은 서버 연결이 아닌 실행 동작 설정이다.
            server_config.pop('buffer', None)

            profile.name = name
            profile.description = str(payload.get('description') or '')[:500]
            profile.preset_key = preset_key
            profile.server_config = server_config
            profile.path_rules = path_rules
            profile.method = normalized.get('method') or 'POST'
            profile.url_template = normalized.get('url_template') or ''
            profile.headers_template = normalized.get('headers_template') or ''
            profile.params_template = normalized.get('params_template') or ''
            profile.body_type = normalized.get('body_type') or 'none'
            profile.body_template = normalized.get('body_template') or ''
            profile.verify_ssl = bool(normalized.get('verify_ssl', True))
            profile.updated_time = datetime.now()
            db.session.add(profile)
            db.session.commit()
            return {
                'ret': 'success',
                'msg': '서버 프로필을 저장했습니다.',
                'id': profile.id,
            }

    @staticmethod
    def _handle_profile_delete(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """실행 동작에서 사용하지 않는 서버 프로필만 삭제한다."""
        try:
            profile_id = int(arg1)
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': '서버 프로필 ID가 올바르지 않습니다.'}
        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPServerProfile,
        ):
            profile = db.session.query(ModelFPServerProfile).filter(
                ModelFPServerProfile.id == profile_id,
            ).first()
            if profile is None:
                return {'ret': 'warning', 'msg': '서버 프로필을 찾을 수 없습니다.'}
            usage_count = db.session.query(ModelFPDestination.id).filter(
                ModelFPDestination.profile_id == profile_id,
            ).count()
            if usage_count:
                return {
                    'ret': 'warning',
                    'msg': (
                        f'이 서버 프로필을 사용하는 실행 동작이 {usage_count}개 있습니다. '
                        '모든 실행 동작의 프로필을 변경한 뒤 삭제하세요.'
                    ),
                }
            db.session.delete(profile)
            db.session.commit()
            return {'ret': 'success', 'msg': '서버 프로필을 삭제했습니다.'}

    @staticmethod
    def _handle_dispatch_save(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """서버 프로필 참조와 그룹별 실행 정책을 실행 동작에 저장한다."""
        try:
            payload = parse_json_object(arg1, label='실행 동작 저장 데이터')
            enabled = parse_boolean(
                payload.get('enabled'), label='실행 동작 활성화', default=True,
            )
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}
        try:
            group_id = int(payload.get('group_id'))
            profile_id = int(payload.get('profile_id'))
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': '배포 그룹과 서버 프로필을 선택하세요.'}

        raw_destination_id = payload.get('id')
        try:
            destination_id = int(raw_destination_id) if raw_destination_id else None
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': '실행 동작 ID가 올바르지 않습니다.'}

        name = str(payload.get('name') or '').strip()[:120]
        if not name:
            return {'ret': 'warning', 'msg': '실행 동작 이름을 입력하세요.'}

        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPDispatchGroup,
        ):
            group_item = db.session.query(ModelFPDispatchGroup).filter(
                ModelFPDispatchGroup.id == group_id,
            ).first()
            if group_item is None:
                return {'ret': 'warning', 'msg': '배포 그룹을 찾을 수 없습니다.'}

            profile = db.session.query(ModelFPServerProfile).filter(
                ModelFPServerProfile.id == profile_id,
            ).first()
            if profile is None:
                return {'ret': 'warning', 'msg': '선택한 서버 프로필을 찾을 수 없습니다.'}

            destination = (
                db.session.query(ModelFPDestination).filter(
                    ModelFPDestination.id == destination_id,
                ).first()
                if destination_id else ModelFPDestination()
            )
            if destination is None:
                return {'ret': 'warning', 'msg': '실행 동작을 찾을 수 없습니다.'}
            if destination_id and destination.group_id != group_id:
                return {
                    'ret': 'warning',
                    'msg': '다른 그룹에 속한 실행 동작은 이 그룹에서 수정할 수 없습니다.',
                }

            presets = get_destination_presets()
            preset = presets.get(profile.preset_key)
            if preset is None:
                return {
                    'ret': 'warning',
                    'msg': f'등록되지 않은 서버 프리셋입니다: {profile.preset_key}',
                }
            dispatcher_type = str(preset.get('dispatcher_type') or 'http')
            destination_config = get_destination_config(
                dispatcher_type, preset,
            )
            try:
                buffer_settings = normalize_buffer_settings(
                    payload.get('buffer'),
                    destination_config=destination_config,
                    preset=preset,
                )
                operation = destination_config.normalize_operation(
                    payload.get('operation'),
                )
                default_timeout = (
                    preset.get('timeout')
                    or destination_config.default_timeout
                    or 60
                )
                timeout_value = payload.get(
                    'timeout',
                    destination.timeout if destination_id else default_timeout,
                )
                timeout_value = int(
                    default_timeout if timeout_value in (None, '') else timeout_value
                )
                timeout = max(0, min(300, timeout_value))
                rate_limit_count = max(
                    0, min(1000, int(payload.get(
                        'rate_limit_count',
                        destination.rate_limit_count if destination_id else preset.get('rate_limit_count', 0),
                    ) or 0)),
                )
                rate_limit_period = max(
                    1, min(86400, int(payload.get(
                        'rate_limit_period',
                        destination.rate_limit_period if destination_id else preset.get('rate_limit_period', 1),
                    ) or 1)),
                )
            except (TypeError, ValueError, OverflowError) as exc:
                return {'ret': 'warning', 'msg': str(exc)}

            existing_steps = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.group_id == group_id,
            ).all()
            if not destination_id and len(existing_steps) >= 100:
                return {
                    'ret': 'warning',
                    'msg': '그룹당 실행 동작은 최대 100개까지 등록할 수 있습니다.',
                }

            destination.enabled = enabled
            destination.group_id = group_id
            destination.profile_id = profile_id
            destination.operation = operation
            destination.name = name
            destination.timeout = timeout
            destination.buffer = buffer_settings
            destination.rate_limit_count = rate_limit_count
            destination.rate_limit_period = rate_limit_period

            if not destination_id:
                raw_order = payload.get('sort_order')
                if raw_order is None:
                    destination.sort_order = max(
                        [item.sort_order or 0 for item in existing_steps] or [-1]
                    ) + 1
                else:
                    try:
                        destination.sort_order = _parse_destination_order_value(
                            raw_order,
                        )
                    except ValueError as exc:
                        return {'ret': 'warning', 'msg': str(exc)}
            destination.updated_time = datetime.now()
            db.session.add(destination)
            db.session.commit()
            return {
                'ret': 'success',
                'msg': '저장하였습니다.',
                'id': destination.id,
            }

    @staticmethod
    def _handle_dispatch_reorder(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """그룹 내 Destination 실행 순서를 저장한다."""
        try:
            payload = parse_json_object(arg1, label='실행 계획 순서 데이터')
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}
        try:
            group_id = parse_integer(payload.get('group_id'))
            destination_ids = parse_positive_integer_id_list(
                payload.get('ids'), label='실행 계획 순서 목록',
                limit=100,
            )
            if group_id is None or group_id <= 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': '실행 계획 순서 데이터가 올바르지 않습니다.'}
        if len(destination_ids) > 100 or len(destination_ids) != len(set(destination_ids)):
            return {'ret': 'warning', 'msg': '실행 계획 순서 목록이 올바르지 않습니다.'}
        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPDestination,
        ):
            destinations = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.group_id == group_id
            ).all()
            destination_by_id = {item.id: item for item in destinations}
            if set(destination_ids) != set(destination_by_id):
                return {'ret': 'warning', 'msg': '그룹의 실행 계획이 변경되었습니다. 새로고침 후 다시 시도하세요.'}
            for order, destination_id in enumerate(destination_ids):
                destination_by_id[destination_id].sort_order = order
            db.session.commit()
        return {'ret': 'success', 'msg': '실행 순서를 저장했습니다.'}

    @staticmethod
    def _handle_dispatch_toggle(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """실행 동작의 활성화 상태를 전환한다."""
        destination_id = parse_integer(arg1)
        if destination_id is None or destination_id <= 0:
            return {'ret': 'warning', 'msg': '실행 동작 ID가 올바르지 않습니다.'}
        with F.app.app_context():
            wh = ModelFPDestination.get_by_id(destination_id)
            if wh is None:
                return {'ret': 'warning', 'msg': '실행 동작을 찾을 수 없습니다.'}
            wh.enabled = not bool(wh.enabled)
            wh.updated_time = datetime.now()
            wh.save()
            return {'ret': 'success', 'enabled': wh.enabled}

    @staticmethod
    def _handle_dispatch_delete(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """활성 작업에서 사용하지 않는 실행 동작을 삭제한다."""
        try:
            destination_id = int(arg1)
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': '실행 동작 ID가 올바르지 않습니다.'}

        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPDestination,
        ):
            destination = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.id == destination_id
            ).first()
            if destination is None:
                return {'ret': 'warning', 'msg': '실행 동작을 찾을 수 없습니다.'}
            active_job = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.group_id == destination.group_id,
                ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
            ).first()
            is_in_active_snapshot = _has_active_destination_snapshot({
                destination.id,
            })
            if active_job or is_in_active_snapshot:
                return {
                    'ret': 'warning',
                    'msg': '대기 중이거나 실행 중인 작업에서 사용하는 실행 동작입니다. 작업이 완료된 뒤 삭제하세요.',
                }
            deleted = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.id == destination.id
            ).delete(synchronize_session=False)
            db.session.commit()
            if deleted == 1:
                return {'ret': 'success', 'msg': '삭제하였습니다.'}
            return {'ret': 'warning', 'msg': '삭제 실패'}
