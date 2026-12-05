"""Dispatch 실행 이력 조회 명령을 처리한다."""

from typing import Any

from sqlalchemy import desc, or_

from ...model import ModelFPItem
from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchGroup,
    ModelFPDispatchJob,
    ModelFPDispatchLog,
)
from ...setup import F, P, db
from .history_data import _build_dispatch_event_data
from ..persistence.history_query import build_dispatch_event_status_filters
from .payload import parse_json_object


class DispatchHistoryHandlerMixin:
    """Dispatch 실행 이력 검색과 상세 조회 명령을 제공한다."""

    @staticmethod
    def _handle_dispatch_log_state(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """Destination 이력 화면의 검색 상태를 조회하거나 저장한다."""
        state_keys = {
            'page': 'fp_dispatch_log_page',
            'per_page': 'fp_dispatch_log_per_page',
            'order': 'fp_dispatch_log_order',
            'status': 'fp_dispatch_log_status',
            'mode': 'fp_dispatch_log_mode',
            'scan_mode': 'fp_dispatch_log_scan_mode',
            'search': 'fp_dispatch_log_search',
        }
        allowed_statuses = (
            'all', 'PENDING', 'RUNNING', 'RATE_LIMIT_CHECK',
            'SUCCESS', 'PARTIAL', 'FAILED',
        )
        allowed_modes = ('all', 'VOD', 'MOVIE', 'AV', 'USER')
        allowed_scan_modes = ('all', 'ADD', 'REMOVE_FILE', 'REMOVE_FOLDER', 'REFRESH')
        if arg1 == 'get':
            with F.app.app_context():
                state = {
                    'page': P.ModelSetting.get(state_keys['page']) or '1',
                    'per_page': P.ModelSetting.get(state_keys['per_page']) or '10',
                    'order': P.ModelSetting.get(state_keys['order']) or 'desc',
                    'status': P.ModelSetting.get(state_keys['status']) or 'all',
                    'mode': P.ModelSetting.get(state_keys['mode']) or 'all',
                    'scan_mode': P.ModelSetting.get(state_keys['scan_mode']) or 'all',
                    'search': P.ModelSetting.get(state_keys['search']) or '',
                }
            try:
                state['page'] = max(1, int(state['page']))
            except (TypeError, ValueError):
                state['page'] = 1
            try:
                state['per_page'] = int(state['per_page'])
            except (TypeError, ValueError):
                state['per_page'] = 10
            if state['per_page'] not in (10, 20, 50, 100):
                state['per_page'] = 10
            if state['order'] not in ('asc', 'desc'):
                state['order'] = 'desc'
            if state['status'] not in allowed_statuses:
                state['status'] = 'all'
            if state['mode'] not in allowed_modes:
                state['mode'] = 'all'
            if state['scan_mode'] not in allowed_scan_modes:
                state['scan_mode'] = 'all'
            state['search'] = str(state['search'])[:256]
            return {'ret': 'success', 'state': state}

        if arg1 == 'save':
            try:
                payload = parse_json_object(
                    arg2, label='GDS 변경 이력 검색 상태',
                )
            except ValueError as exc:
                return {'ret': 'warning', 'msg': str(exc)}
            try:
                state = {
                    'page': str(max(1, min(1000000, int(payload.get('page') or 1)))),
                    'per_page': str(int(payload.get('per_page') or 10)),
                    'order': str(payload.get('order') or 'desc'),
                    'status': str(payload.get('status') or 'all'),
                    'mode': str(payload.get('mode') or 'all'),
                    'scan_mode': str(payload.get('scan_mode') or 'all'),
                    'search': str(payload.get('search') or '')[:256],
                }
            except (TypeError, ValueError):
                return {
                    'ret': 'warning',
                    'msg': 'GDS 변경 이력 검색 상태가 올바르지 않습니다.',
                }
            if state['per_page'] not in ('10', '20', '50', '100'):
                state['per_page'] = '10'
            if state['order'] not in ('asc', 'desc'):
                state['order'] = 'desc'
            if state['status'] not in allowed_statuses:
                state['status'] = 'all'
            if state['mode'] not in allowed_modes:
                state['mode'] = 'all'
            if state['scan_mode'] not in allowed_scan_modes:
                state['scan_mode'] = 'all'

            with F.app.app_context():
                for key, value in state.items():
                    P.ModelSetting.set(state_keys[key], value)
            return {'ret': 'success', 'state': state}

        return {
            'ret': 'warning',
            'msg': '지원하지 않는 Destination 이력 상태 명령입니다.',
        }

    @staticmethod
    def _get_dispatch_event_status_filters() -> dict[str, Any]:
        """이벤트 상태 조회에 사용할 공통 SQL 필터를 반환한다."""
        return build_dispatch_event_status_filters(db.session, ModelFPItem)

    @staticmethod
    def _handle_dispatch_log_list(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """Destination 이력 목록을 조건에 따라 조회한다."""
        allowed_modes = ('all', 'VOD', 'MOVIE', 'AV', 'USER')
        allowed_scan_modes = ('all', 'ADD', 'REMOVE_FILE', 'REMOVE_FOLDER', 'REFRESH')
        page = max(1, int(arg1 or 1))
        per_page = min(100, max(10, int(arg2 or 10)))
        try:
            filter_opt = parse_json_object(
                arg3, label='GDS 변경 이력 조회 필터',
            )
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}
        new_item_ids = set()
        if page == 1 and filter_opt.get('order', 'desc') == 'desc':
            raw_new_item_ids = filter_opt.get('new_item_ids', [])
            if isinstance(raw_new_item_ids, list):
                for raw_item_id in raw_new_item_ids:
                    try:
                        new_item_ids.add(int(raw_item_id))
                    except (TypeError, ValueError):
                        continue
        search = str(filter_opt.get('search') or '').strip()
        status_filter = filter_opt.get('status', 'all')
        mode_filter = str(filter_opt.get('mode') or 'all').upper()
        scan_mode_filter = str(filter_opt.get('scan_mode') or 'all').upper()
        order = filter_opt.get('order', 'desc')
        if mode_filter not in allowed_modes:
            mode_filter = 'all'
        if scan_mode_filter not in allowed_scan_modes:
            scan_mode_filter = 'all'

        with F.app.app_context():
            has_logs = db.session.query(ModelFPDispatchLog.id).filter(
                ModelFPDispatchLog.fp_item_id == ModelFPItem.id
            ).exists()
            has_jobs = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.fp_item_id == ModelFPItem.id
            ).exists()
            query = db.session.query(ModelFPItem).filter(or_(
                ModelFPItem.dispatch_status.in_(('PENDING', 'ENQUEUED')),
                has_logs,
                has_jobs,
            ))
            if search:
                query = query.filter(ModelFPItem.gds_path.contains(search))
            if mode_filter != 'all':
                query = query.filter(ModelFPItem.mode == mode_filter)
            if scan_mode_filter != 'all':
                query = query.filter(ModelFPItem.scan_mode == scan_mode_filter)

            if status_filter != 'all':
                status_filters = (
                    DispatchHistoryHandlerMixin._get_dispatch_event_status_filters()
                )
                query = query.filter(
                    status_filters.get(
                        str(status_filter).upper(),
                        ModelFPItem.id.is_(None),
                    )
                )

            requested_page = page
            # 이벤트 ID는 실제 접수 순서를 보존하는 단조 증가 키를 기준으로 정렬한다.
            ordering = (
                (desc(ModelFPItem.id),)
                if order == 'desc'
                else (ModelFPItem.id,)
            )

            total = query.order_by(None).count()
            total_pages = max(1, (total + per_page - 1) // per_page)
            page = min(requested_page, total_pages)
            item_rows = query.order_by(*ordering).limit(
                per_page + len(new_item_ids)
            ).offset((page - 1) * per_page).all()

            event_ids = [item.id for item in item_rows]
            jobs = []
            logs = []
            # SQLite 바인드 변수 제한을 피하기 위해 이벤트 ID를 나눠 조회한다.
            for offset in range(0, len(event_ids), 500):
                event_id_chunk = event_ids[offset:offset + 500]
                jobs.extend(
                    db.session.query(ModelFPDispatchJob).filter(
                        ModelFPDispatchJob.fp_item_id.in_(event_id_chunk)
                    ).order_by(ModelFPDispatchJob.id).all()
                )
                logs.extend(
                    db.session.query(ModelFPDispatchLog).filter(
                        ModelFPDispatchLog.fp_item_id.in_(event_id_chunk)
                    ).order_by(ModelFPDispatchLog.id).all()
                )

            groups_by_id = {
                group.id: group
                for group in db.session.query(ModelFPDispatchGroup).all()
            }
            destinations_by_group = {}
            for destination in db.session.query(ModelFPDestination).order_by(
                ModelFPDestination.group_id,
                ModelFPDestination.sort_order,
                ModelFPDestination.id,
            ).all():
                destinations_by_group.setdefault(destination.group_id, []).append(
                    destination
                )

            jobs_by_event = {}
            logs_by_event = {}
            for job in jobs:
                jobs_by_event.setdefault(job.fp_item_id, []).append(job)
            for log_item in logs:
                logs_by_event.setdefault(log_item.fp_item_id, []).append(log_item)

            event_rows = []
            for item in item_rows:
                event_data = _build_dispatch_event_data(
                    item,
                    jobs_by_event.get(item.id, []),
                    logs_by_event.get(item.id, []),
                    groups_by_id,
                    destinations_by_group,
                    include_details=False,
                    include_groups=False,
                )
                event_rows.append(event_data)

            # 첫 페이지 신규 항목은 추가 표시하되 기본 페이지 크기는 유지한다.
            visible_new_item_count = sum(
                1 for event_data in event_rows
                if event_data['id'] in new_item_ids
            )
            display_limit = per_page + visible_new_item_count
            page_items = event_rows[:display_limit]

            if page != requested_page:
                P.ModelSetting.set('fp_dispatch_log_page', str(page))

        return {
            'ret': 'success',
            'list': page_items,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': total_pages,
        }

    @staticmethod
    def _handle_dispatch_event_detail(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """GDS 변경 이벤트의 상세 이력을 조회한다."""
        try:
            event_id = int(arg1)
        except (TypeError, ValueError):
            return {
                'ret': 'warning',
                'msg': 'GDS 변경 이벤트 ID가 올바르지 않습니다.',
            }
        with F.app.app_context():
            item = ModelFPItem.get_by_id(event_id)
            if item is None or item.dispatch_status == 'DELETED':
                return {'ret': 'warning', 'msg': 'GDS 변경 이력을 찾을 수 없습니다.'}
            jobs = db.session.query(ModelFPDispatchJob).filter(
                ModelFPDispatchJob.fp_item_id == event_id
            ).order_by(ModelFPDispatchJob.id).all()
            logs = db.session.query(ModelFPDispatchLog).filter(
                ModelFPDispatchLog.fp_item_id == event_id
            ).order_by(ModelFPDispatchLog.id).all()
            groups_by_id = {
                group.id: group
                for group in db.session.query(ModelFPDispatchGroup).all()
            }
            destinations_by_group = {}
            for destination in db.session.query(ModelFPDestination).order_by(
                ModelFPDestination.group_id,
                ModelFPDestination.sort_order,
                ModelFPDestination.id,
            ).all():
                destinations_by_group.setdefault(destination.group_id, []).append(
                    destination
                )
            event_data = _build_dispatch_event_data(
                item, jobs, logs, groups_by_id, destinations_by_group,
            )
        return {'ret': 'success', 'data': event_data}
