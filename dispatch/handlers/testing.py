"""수동 주입과 Destination 테스트 명령을 처리한다."""

import json
from typing import Any

from ...model import ModelFPItem
from ...setup import F, P
from ..core.dispatch import (
    dispatch_event,
    find_matching_dispatch_groups,
)
from ..core.ingress import simulate_manual_inject
from ..core.runner import run_single_dispatch
from ..domain.metadata import normalize_event_metadata


class DispatchTestingHandlerMixin:
    """Destination 수동 테스트 및 이벤트 주입 명령을 제공한다."""

    @staticmethod
    def _save_dispatch_inject_state(state: Any) -> None:
        """수동 주입 및 단건 Destination 테스트의 입력값을 저장한다."""
        if not isinstance(state, dict):
            return
        form = state.get('form') if isinstance(state.get('form'), dict) else {}
        is_folder = form.get('is_folder')
        saved_state = {
            'form': {
                'channel': str(form.get('channel') or '')[:128],
                'mode': str(form.get('mode') or '')[:32],
                'scan_mode': str(form.get('scan_mode') or '')[:32],
                'gds_path': str(form.get('gds_path') or '')[:4096],
                'user': str(form.get('user') or '')[:256],
                'is_folder': is_folder if isinstance(is_folder, bool) else None,
            },
            'raw_json': str(state.get('raw_json') or '')[:65536],
            'save_item': bool(state.get('save_item', False)),
        }
        with F.app.app_context():
            P.ModelSetting.set(
                'fp_dispatch_inject_state',
                json.dumps(saved_state, ensure_ascii=False),
            )

    @staticmethod
    def _handle_dispatch_test_single(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """선택한 Destination 단계를 테스트 실행한다."""
        payload = json.loads(arg1) if isinstance(arg1, str) else (arg1 or {})
        DispatchTestingHandlerMixin._save_dispatch_inject_state(
            payload.get('state'),
        )
        destination_id = payload.get('destination_id')
        sample = payload.get('sample') or {}
        item_override = {
            'id': None,
            'mode': sample.get('mode') or 'USER',
            'scan_mode': sample.get('scan_mode') or 'ADD',
            'gds_path': sample.get('gds_path') or '/ROOT/GDRIVE/VIDEO/sample.mkv',
            'is_folder': (
                sample.get('is_folder')
                if isinstance(sample.get('is_folder'), bool) else None
            ),
            'data': {
                'ch': sample.get('channel') or 'bot_gds_user',
                'user': sample.get('user') or 'test_user',
            },
        }
        try:
            result = run_single_dispatch(
                fp_item_id=None,
                destination_id=int(destination_id),
                item_override=item_override,
                raw_override=item_override['data'],
                save_log=False,
            )
        except Exception as exc:
            return {'ret': 'error', 'msg': str(exc)}
        if result is not None:
            result.pop('context_data', None)
        return {'ret': 'success', 'data': result}

    @staticmethod
    def _handle_dispatch_inject_state(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """수동 데이터 주입 테스트의 마지막 입력 상태를 반환한다."""
        if arg1 != 'get':
            return {'ret': 'error', 'msg': '지원하지 않는 수동 주입 상태 명령입니다.'}
        with F.app.app_context():
            raw_state = P.ModelSetting.get('fp_dispatch_inject_state') or '{}'
        try:
            state = json.loads(raw_state)
        except (TypeError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        return {'ret': 'success', 'state': state}

    @staticmethod
    def _handle_dispatch_inject(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """수동 이벤트를 검증하거나 Destination 대기열에 등록한다."""
        payload = json.loads(arg1) if isinstance(arg1, str) else (arg1 or {})
        DispatchTestingHandlerMixin._save_dispatch_inject_state(
            payload.get('state'),
        )
        dry_run = bool(payload.get('dry_run', True))
        save_item = bool(payload.get('save_item', False))
        raw_json = payload.get('raw_json')

        if raw_json:
            try:
                raw_data = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
            except json.JSONDecodeError:
                return {
                    'ret': 'error',
                    'msg': 'Raw Discord 데이터의 JSON 문법이 올바르지 않습니다.',
                }
            if not isinstance(raw_data, dict):
                return {
                    'ret': 'error',
                    'msg': 'Raw Discord 데이터는 JSON 객체여야 합니다.',
                }
            channel = raw_data.get('ch', '')
            if channel not in (
                'bot_gds_vod', 'bot_gds_movie', 'bot_gds_av', 'bot_gds_user',
            ):
                return {
                    'ret': 'error',
                    'msg': '지원하지 않는 Discord 채널입니다.',
                }
            message = raw_data.get('msg') or {}
            message_data = message.get('data') if isinstance(message, dict) else None
            if not isinstance(message_data, dict):
                return {
                    'ret': 'error',
                    'msg': 'Discord 메시지 데이터가 없습니다.',
                }

            if save_item and not dry_run:
                db_item = ModelFPItem.process_discord_data(raw_data)
                if db_item is None:
                    return {
                        'ret': 'error',
                        'msg': 'Discord 이벤트를 처리할 수 없습니다.',
                    }
                db_item.dispatch_status = 'PENDING'
                db_item.save()
                item_dict = db_item.as_dict()
            else:
                # DB에 저장하지 않고 정규화 필드만 추출한다.
                temp_item = ModelFPItem()
                temp_item.data = raw_data
                if channel == 'bot_gds_vod':
                    temp_item.mode = 'VOD'
                    temp_item.scan_mode = 'ADD'
                    temp_item.gds_path = (
                        f"{message_data.get('r_fold', '')}/"
                        f"{message_data.get('r_file', '')}"
                    )
                elif channel == 'bot_gds_movie':
                    temp_item.mode = 'MOVIE'
                    temp_item.scan_mode = 'ADD'
                    temp_item.gds_path = message_data.get('gds_path', '')
                elif channel == 'bot_gds_av':
                    temp_item.mode = 'AV'
                    temp_item.scan_mode = 'ADD'
                    temp_item.gds_path = message_data.get('gds_path', '')
                else:
                    temp_item.mode = 'USER'
                    temp_item.scan_mode = message_data.get('scan_mode') or 'ADD'
                    temp_item.gds_path = message_data.get('gds_path') or ''
                item_dict = temp_item.as_dict()
        else:
            channel = payload.get('channel') or 'bot_gds_user'
            mode = payload.get('mode') or 'USER'
            scan_mode = payload.get('scan_mode') or 'ADD'
            gds_path = payload.get('gds_path') or ''
            user = payload.get('user') or ''
            message_data = {'gds_path': gds_path, 'scan_mode': scan_mode}
            if isinstance(payload.get('is_folder'), bool):
                message_data['is_folder'] = payload['is_folder']
            raw_data = {
                'ch': channel,
                'user': user,
                'msg': {'data': message_data},
            }
            if save_item and not dry_run:
                db_item = ModelFPItem()
                db_item.mode = mode
                db_item.scan_mode = scan_mode
                db_item.gds_path = gds_path
                db_item.data = raw_data
                db_item.dispatch_status = 'PENDING'
                db_item.save()
                item_dict = db_item.as_dict()
            else:
                item_dict = {
                    'id': None,
                    'mode': mode,
                    'scan_mode': scan_mode,
                    'gds_path': gds_path,
                    'data': raw_data,
                }

        # 파일/폴더 유형과 파일 크기는 DB 컬럼이 아닌 이벤트 JSON에서 전달한다.
        message_data = ((raw_data.get('msg') or {}).get('data') or {})
        item_dict.update(normalize_event_metadata(message_data, item_dict))

        if dry_run:
            simulation = simulate_manual_inject(item_dict, raw_data=raw_data)
            return {
                'ret': 'success',
                'mode': 'dry_run',
                'data': simulation,
            }

        matched_groups = find_matching_dispatch_groups(
            item_dict, raw_data=raw_data,
        )
        if not matched_groups:
            dispatch_event(item_dict, raw_data=raw_data)
            return {
                'ret': 'warning',
                'mode': 'live',
                'dispatched_ids': [],
                'msg': '조건에 일치하는 배포 그룹이 없습니다.',
            }

        dispatched = dispatch_event(item_dict, raw_data=raw_data)
        if len(dispatched) != len(matched_groups):
            return {
                'ret': 'error',
                'mode': 'live',
                'dispatched_ids': dispatched,
                'msg': (
                    f'{len(matched_groups)}개 그룹 중 {len(dispatched)}개만 '
                    'DB 대기열에 등록했습니다. 실패한 그룹의 실행 이력을 확인하세요.'
                ),
            }
        return {
            'ret': 'success',
            'mode': 'live',
            'dispatched_ids': dispatched,
            'msg': f'{len(dispatched)}개 그룹을 DB 대기열에 등록했습니다.',
        }
