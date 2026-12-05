"""Dispatch 그룹과 Destination 설정 CRUD를 처리한다."""

import re
from datetime import datetime
from typing import Any

from ..config.conditions import ConditionEvaluator
from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchGroup,
    ModelFPDispatchJob,
)
from ...setup import F, db
from ..persistence.transaction import write_transaction_scope
from ..config.destination import (
    normalize_buffer_settings,
    normalize_destination_path_rules,
    normalize_destination_type,
)
from ..destinations.config import get_destination_config
from ..config.presets import get_destination_presets
from ..transport.http import restore_sensitive_template, restore_sensitive_url
from .payload import parse_json_object


def _normalize_group_conditions(raw_conditions: Any) -> dict[str, Any]:
    """사용자 입력 그룹 조건의 형식과 필드를 검증하고 표준 구조로 정규화한다."""
    if raw_conditions is None:
        raw_conditions = {'logic': 'OR', 'groups': []}
    if not isinstance(raw_conditions, dict) or not isinstance(raw_conditions.get('groups', []), list):
        raise ValueError('조건 그룹 형식이 올바르지 않습니다.')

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
            raise ValueError('조건 그룹 형식이 올바르지 않습니다.')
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
                raise ValueError('조건 형식이 올바르지 않습니다.')
            field = condition.get('field')
            operator = condition.get('operator')
            if not isinstance(field, str) or field not in ConditionEvaluator.SUPPORTED_FIELDS:
                raise ValueError('지원하지 않는 조건 필드입니다.')
            if not isinstance(operator, str) or operator not in ConditionEvaluator.SUPPORTED_OPERATORS:
                raise ValueError('지원하지 않는 조건 연산자입니다.')
            value = '' if condition.get('value') is None else str(condition.get('value'))
            value = value[:2048]
            if operator == 'regex':
                if len(value) > 256 or re.search(r'\([^)]*[+*{][^)]*\)[+*{]', value):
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
        """Destination 그룹과 실행 단계 순서를 저장한다."""
        try:
            payload = parse_json_object(arg1, label='그룹 저장 데이터')
            conditions = _normalize_group_conditions(payload.get('conditions'))
            raw_group_id = payload.get('id')
            if isinstance(raw_group_id, bool):
                raise ValueError('Destination 그룹 ID가 올바르지 않습니다.')
            if raw_group_id in (None, ''):
                group_id = None
            else:
                try:
                    group_id = int(raw_group_id)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(
                        'Destination 그룹 ID가 올바르지 않습니다.'
                    ) from exc
                if group_id <= 0 or (
                    isinstance(raw_group_id, float)
                    and raw_group_id != group_id
                ):
                    raise ValueError('Destination 그룹 ID가 올바르지 않습니다.')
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
                return {'ret': 'warning', 'msg': 'Destination 그룹을 찾을 수 없습니다.'}


            name = str(payload.get('name') or '').strip()[:120]
            if not name:
                return {'ret': 'warning', 'msg': '그룹 이름을 입력하세요.'}

            try:
                destination_ids = [int(item) for item in payload.get('destination_ids', [])]
            except (TypeError, ValueError):
                return {'ret': 'warning', 'msg': 'Destination 단계 순서 데이터가 올바르지 않습니다.'}
            if len(destination_ids) > 100 or len(destination_ids) != len(set(destination_ids)):
                return {'ret': 'warning', 'msg': 'Destination 단계 순서 목록이 올바르지 않습니다.'}

            group_item.name = name
            group_item.description = str(payload.get('description') or '')[:500]
            group_item.enabled = bool(payload.get('enabled', True))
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
                    'msg': '그룹의 실행 단계 목록이 변경되었습니다. 다시 열어 저장하세요.',
                }

            for order, destination_id in enumerate(destination_ids):
                step_by_id[destination_id].sort_order = order
            db.session.commit()
            return {'ret': 'success', 'msg': '그룹과 실행 순서를 저장했습니다.', 'id': group_item.id}

    @staticmethod
    def _handle_group_toggle(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """Destination 그룹의 활성화 상태를 전환한다."""
        with F.app.app_context():
            group_item = ModelFPDispatchGroup.get_by_id(int(arg1))
            if group_item is None:
                return {'ret': 'warning', 'msg': 'Destination 그룹을 찾을 수 없습니다.'}
            group_item.enabled = not bool(group_item.enabled)
            group_item.updated_time = datetime.now()
            group_item.save()
            return {'ret': 'success', 'enabled': group_item.enabled}

    @staticmethod
    def _handle_group_delete(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """대기 작업이 없는 Destination 그룹을 삭제한다."""
        try:
            group_id = int(arg1)
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': 'Destination 그룹 ID가 올바르지 않습니다.'}

        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPDispatchGroup,
        ):
            group_item = db.session.query(ModelFPDispatchGroup).filter(
                ModelFPDispatchGroup.id == group_id
            ).first()
            if group_item is None:
                return {'ret': 'warning', 'msg': 'Destination 그룹을 찾을 수 없습니다.'}
            active_job = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.group_id == group_item.id,
                ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
            ).first()
            if active_job:
                return {
                    'ret': 'warning',
                    'msg': '대기 중이거나 실행 중인 작업이 있습니다. 작업이 완료된 뒤 그룹을 삭제하세요.',
                }
            db.session.query(ModelFPDestination).filter(
                ModelFPDestination.group_id == group_item.id
            ).delete(synchronize_session=False)
            db.session.delete(group_item)
            db.session.commit()
            return {'ret': 'success', 'msg': '그룹과 내부 Destination을 삭제했습니다.'}

    @staticmethod
    def _handle_dispatch_save(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """Destination 단계 설정을 검증하고 저장한다."""
        try:
            payload = parse_json_object(arg1, label='Destination 저장 데이터')
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}
        try:
            group_id = int(payload.get('group_id'))
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': 'Destination 그룹을 선택하세요.'}

        wh_id = payload.get('id')
        try:
            destination_id = int(wh_id) if wh_id else None
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': 'Destination ID가 올바르지 않습니다.'}

        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPDispatchGroup,
        ):
            group_item = db.session.query(ModelFPDispatchGroup).filter(
                ModelFPDispatchGroup.id == group_id
            ).first()
            if group_item is None:
                return {'ret': 'warning', 'msg': 'Destination 그룹을 찾을 수 없습니다.'}

            wh = (
                db.session.query(ModelFPDestination).filter(
                    ModelFPDestination.id == destination_id
                ).first()
                if wh_id else ModelFPDestination()
            )
            if wh is None:
                return {'ret': 'warning', 'msg': 'Destination을 찾을 수 없습니다.'}
            name = str(payload.get('name') or '').strip()[:120]
            if not name:
                return {'ret': 'warning', 'msg': 'Destination 이름을 입력하세요.'}

            try:
                server_type = normalize_destination_type(payload.get('server_type'))
            except ValueError as exc:
                return {'ret': 'warning', 'msg': str(exc)}
            server_presets = get_destination_presets()
            invalid_entries = getattr(server_presets, 'invalid_entries', {})
            if server_type in invalid_entries:
                return {
                    'ret': 'danger',
                    'msg': (
                        f'Destination 프리셋이 유효하지 않습니다: '
                        f'{invalid_entries[server_type]}'
                    ),
                }
            if server_type not in server_presets:
                return {
                    'ret': 'warning',
                    'msg': f'등록되지 않은 Destination 프리셋 유형입니다: {server_type}',
                }
            server_preset = server_presets[server_type]
            destination_config = get_destination_config(
                server_type, server_preset,
            )
            previous_destination = wh.as_dict() if wh_id else {}
            same_destination_type = bool(
                wh_id and wh.server_type == server_type
            )
            previous_server_config = previous_destination.get('server_config')
            previous_server_config = (
                previous_server_config
                if isinstance(previous_server_config, dict) else {}
            )
            previous_request_settings = previous_server_config.get(
                'request_settings',
            )
            previous_request_settings = (
                previous_request_settings
                if isinstance(previous_request_settings, dict) else {}
            )
            raw_request_settings = payload.get('request_settings')
            if isinstance(raw_request_settings, dict):
                raw_request_settings = dict(raw_request_settings)
                for field in (
                    'headers_template', 'params_template', 'body_template',
                ):
                    if field in raw_request_settings:
                        raw_request_settings[field] = restore_sensitive_template(
                            raw_request_settings[field],
                            previous_request_settings.get(field)
                            if same_destination_type else '',
                        )

            try:
                buffer_settings = normalize_buffer_settings(
                    server_type,
                    payload.get('buffer'),
                    destination_config=destination_config,
                    preset=server_preset,
                )
                request_settings = destination_config.normalize_request_settings(
                    raw_request_settings,
                )
                path_rules = (
                    normalize_destination_path_rules(payload.get('path_rules'))
                    if destination_config.supports_path_rules else []
                )
                settings_payload = dict(payload)
                settings_payload['url_template'] = restore_sensitive_url(
                    str(payload.get('url_template') or '')[:2048],
                    previous_destination.get('url_template', '')
                    if same_destination_type else '',
                )
                for field in (
                    'headers_template', 'params_template', 'body_template',
                ):
                    settings_payload[field] = restore_sensitive_template(
                        settings_payload.get(field),
                        previous_destination.get(field)
                        if same_destination_type else '',
                    )

                server_config_payload = settings_payload.get('server_config')
                if isinstance(server_config_payload, dict):
                    server_config_payload = dict(server_config_payload)
                    connection = server_config_payload.get('connection')
                    if isinstance(connection, dict):
                        connection = dict(connection)
                        old_connection = previous_server_config.get('connection')
                        old_connection = (
                            old_connection
                            if isinstance(old_connection, dict) else {}
                        )
                        connection['url'] = restore_sensitive_url(
                            connection.get('url'),
                            old_connection.get('url')
                            if same_destination_type else '',
                        )
                        server_config_payload['connection'] = connection
                    settings_payload['server_config'] = server_config_payload

                normalized_settings = destination_config.normalize_settings(
                    settings_payload,
                    previous_destination,
                    server_preset,
                    buffer_settings,
                    request_settings,
                    path_rules,
                )
            except ValueError as exc:
                return {'ret': 'warning', 'msg': str(exc)}

            wh.enabled = bool(payload.get('enabled', True))
            wh.group_id = group_id
            wh.name = name
            wh.server_type = server_type
            wh.description = str(payload.get('description') or '')[:500]
            for field, value in normalized_settings.items():
                setattr(wh, field, value)

            if not wh_id:
                existing_steps = db.session.query(ModelFPDestination).filter(
                    ModelFPDestination.group_id == group_id
                ).all()

                if len(existing_steps) >= 100:
                    return {'ret': 'warning', 'msg': '그룹당 실행 단계는 최대 100개까지 등록할 수 있습니다.'}
                wh.sort_order = max([item.sort_order or 0 for item in existing_steps] or [-1]) + 1
            # 기존 Destination의 순서는 dispatch_reorder에서만 변경한다.
            wh.updated_time = datetime.now()
            db.session.add(wh)
            db.session.commit()
            return {'ret': 'success', 'msg': '저장하였습니다.', 'id': wh.id}

    @staticmethod
    def _handle_dispatch_reorder(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """그룹 내 Destination 실행 순서를 저장한다."""
        try:
            payload = parse_json_object(arg1, label='Destination 순서 데이터')
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}
        try:
            group_id = int(payload.get('group_id'))
            destination_ids = [int(item) for item in payload.get('ids', [])]
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': 'Destination 순서 데이터가 올바르지 않습니다.'}
        if len(destination_ids) > 100 or len(destination_ids) != len(set(destination_ids)):
            return {'ret': 'warning', 'msg': 'Destination 순서 목록이 올바르지 않습니다.'}
        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPDestination,
        ):
            steps = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.group_id == group_id
            ).all()
            step_by_id = {item.id: item for item in steps}
            if set(destination_ids) != set(step_by_id):
                return {'ret': 'warning', 'msg': '그룹의 Destination 목록이 변경되었습니다. 새로고침 후 다시 시도하세요.'}
            for order, destination_id in enumerate(destination_ids):
                step_by_id[destination_id].sort_order = order
            db.session.commit()
        return {'ret': 'success', 'msg': '실행 순서를 저장했습니다.'}

    @staticmethod
    def _handle_dispatch_toggle(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """Destination 단계의 활성화 상태를 전환한다."""
        with F.app.app_context():
            wh = ModelFPDestination.get_by_id(int(arg1))
            if wh is None:
                return {'ret': 'warning', 'msg': 'Destination을 찾을 수 없습니다.'}
            wh.enabled = not bool(wh.enabled)
            wh.updated_time = datetime.now()
            wh.save()
            return {'ret': 'success', 'enabled': wh.enabled}

    @staticmethod
    def _handle_dispatch_delete(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """활성 작업에서 사용하지 않는 Destination 단계를 삭제한다."""
        try:
            destination_id = int(arg1)
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': 'Destination ID가 올바르지 않습니다.'}

        with F.app.app_context(), write_transaction_scope(
            db.session, ModelFPDestination,
        ):
            destination = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.id == destination_id
            ).first()
            if destination is None:
                return {'ret': 'warning', 'msg': 'Destination을 찾을 수 없습니다.'}
            active_job = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.group_id == destination.group_id,
                ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
            ).first()
            snapshot_jobs = db.session.query(
                ModelFPDispatchJob.destination_ids
            ).filter(
                ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING'))
            ).all()
            is_in_active_snapshot = any(
                destination.id in (row[0] or [])
                for row in snapshot_jobs
            )
            if active_job or is_in_active_snapshot:
                return {
                    'ret': 'warning',
                    'msg': '대기 중이거나 실행 중인 작업에서 사용하는 단계입니다. 작업이 완료된 뒤 삭제하세요.',
                }
            deleted = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.id == destination.id
            ).delete(synchronize_session=False)
            db.session.commit()
            if deleted == 1:
                return {'ret': 'success', 'msg': '삭제하였습니다.'}
            return {'ret': 'warning', 'msg': '삭제 실패'}
