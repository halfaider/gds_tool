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
from .history_data import build_dispatch_event_data
from ..persistence.history_query import build_dispatch_event_status_filters
from .payload import parse_json_object, parse_positive_integer_ids


def _parse_event_ids(value: Any) -> list[int]:
    """Socket 갱신 요청의 이벤트 ID를 중복 없이 500개까지 정규화한다."""
    return parse_positive_integer_ids(value, limit=500)


def _build_dispatch_log_query() -> Any:
    """실행 이력 목록에 표시할 이벤트의 기본 조회 조건을 구성한다."""
    has_logs = db.session.query(ModelFPDispatchLog.id).filter(
        ModelFPDispatchLog.fp_item_id == ModelFPItem.id,
    ).correlate(ModelFPItem).exists()
    has_jobs = db.session.query(ModelFPDispatchJob.id).filter(
        ModelFPDispatchJob.fp_item_id == ModelFPItem.id,
    ).correlate(ModelFPItem).exists()
    return db.session.query(ModelFPItem).filter(or_(
        ModelFPItem.dispatch_status.in_(('PENDING', 'ENQUEUED')),
        has_logs,
        has_jobs,
    ))


def _apply_dispatch_log_filters(query: Any, filter_opt: dict[str, Any]) -> Any:
    """목록 필터를 적용한다. 실시간 기존 행 갱신에는 호출하지 않는다."""
    allowed_modes = ('all', 'VOD', 'MOVIE', 'AV', 'USER')
    allowed_scan_modes = ('all', 'ADD', 'REMOVE_FILE', 'REMOVE_FOLDER', 'REFRESH')
    search = str(filter_opt.get('search') or '').strip()
    mode_filter = str(filter_opt.get('mode') or 'all').upper()
    scan_mode_filter = str(filter_opt.get('scan_mode') or 'all').upper()
    status_filter = str(filter_opt.get('status') or 'all').upper()

    if mode_filter not in allowed_modes:
        mode_filter = 'all'
    if scan_mode_filter not in allowed_scan_modes:
        scan_mode_filter = 'all'
    if search:
        query = query.filter(ModelFPItem.gds_path.contains(search))
    if mode_filter != 'all':
        query = query.filter(ModelFPItem.mode == mode_filter)
    if scan_mode_filter != 'all':
        query = query.filter(ModelFPItem.scan_mode == scan_mode_filter)
    if status_filter != 'ALL':
        status_filters = build_dispatch_event_status_filters(db.session, ModelFPItem)
        query = query.filter(status_filters.get(
            status_filter,
            ModelFPItem.id.is_(None),
        ))
    return query


def _save_dispatch_log_settings(state: dict[str, str]) -> None:
    """검색 상태 변경분을 한 트랜잭션으로 저장한다."""
    model_setting = getattr(P, 'ModelSetting', None)
    if model_setting is None:
        return

    session = F.db.session
    stored_rows = session.query(model_setting).filter(
        model_setting.key.in_(state),
    ).with_for_update().all()
    stored_by_key = {row.key: row for row in stored_rows}
    changed = False
    for key, value in state.items():
        row = stored_by_key.get(key)
        if row is None:
            session.add(model_setting(key, value))
            changed = True
        elif row.value != value:
            row.value = value
            changed = True
    if changed:
        session.commit()


def _load_dispatch_event_records(
    event_ids: list[int],
) -> tuple[list[ModelFPDispatchJob], list[ModelFPDispatchLog]]:
    """요청한 이벤트 ID에 연결된 Job과 Log를 배치 조회한다."""
    jobs = []
    logs = []
    for offset in range(0, len(event_ids), 500):
        event_id_chunk = event_ids[offset:offset + 500]
        jobs.extend(
            db.session.query(ModelFPDispatchJob).filter(
                ModelFPDispatchJob.fp_item_id.in_(event_id_chunk),
            ).order_by(ModelFPDispatchJob.id).all()
        )
        logs.extend(
            db.session.query(ModelFPDispatchLog).filter(
                ModelFPDispatchLog.fp_item_id.in_(event_id_chunk),
            ).order_by(ModelFPDispatchLog.id).all()
        )
    return jobs, logs


def _get_dispatch_context_ids(
    jobs: list[ModelFPDispatchJob],
    logs: list[ModelFPDispatchLog],
) -> tuple[set[int], set[int], set[int]]:
    """Job·Log가 참조하는 Destination과 Group ID를 수집한다."""
    destination_ids = {
        log_item.destination_id
        for log_item in logs
        if log_item.destination_id is not None
    }
    fallback_group_ids = set()
    group_ids = {
        job.group_id for job in jobs if job.group_id is not None
    }
    for job in jobs:
        raw_snapshot_ids = job.destination_ids
        snapshot_ids = parse_positive_integer_ids(raw_snapshot_ids)
        destination_ids.update(snapshot_ids)
        if not raw_snapshot_ids and job.group_id is not None:
            fallback_group_ids.add(job.group_id)
        for destination_id in (
            job.start_destination_id,
            job.current_destination_id,
        ):
            if destination_id is not None:
                destination_ids.add(destination_id)
    return destination_ids, fallback_group_ids, group_ids


def _load_dispatch_event_settings(
    jobs: list[ModelFPDispatchJob],
    logs: list[ModelFPDispatchLog],
) -> tuple[
    dict[int, ModelFPDispatchGroup],
    dict[int, list[ModelFPDestination]],
]:
    """페이지의 실행 이력에서 참조하는 Group·Destination만 조회한다."""
    destination_ids, fallback_group_ids, group_ids = (
        _get_dispatch_context_ids(jobs, logs)
    )
    destination_filters = []
    if destination_ids:
        destination_filters.append(ModelFPDestination.id.in_(destination_ids))
    if fallback_group_ids:
        destination_filters.append(
            ModelFPDestination.group_id.in_(fallback_group_ids)
        )

    destinations = []
    if destination_filters:
        destinations = db.session.query(ModelFPDestination).filter(
            or_(*destination_filters),
        ).order_by(
            ModelFPDestination.group_id,
            ModelFPDestination.sort_order,
            ModelFPDestination.id,
        ).all()

    destinations_by_group = {}
    for destination in destinations:
        destinations_by_group.setdefault(destination.group_id, []).append(
            destination
        )
        group_ids.add(destination.group_id)

    groups = []
    if group_ids:
        groups = db.session.query(ModelFPDispatchGroup).filter(
            ModelFPDispatchGroup.id.in_(group_ids),
        ).all()
    groups_by_id = {group.id: group for group in groups}
    return groups_by_id, destinations_by_group


def _load_dispatch_event_context(
    event_ids: list[int],
) -> tuple[
    dict[int, list[ModelFPDispatchJob]],
    dict[int, list[ModelFPDispatchLog]],
    dict[int, ModelFPDispatchGroup],
    dict[int, list[ModelFPDestination]],
]:
    """페이지 이벤트가 참조하는 Job·Log·설정 데이터만 배치 조회한다."""
    jobs, logs = _load_dispatch_event_records(event_ids)
    groups_by_id, destinations_by_group = _load_dispatch_event_settings(
        jobs, logs,
    )

    jobs_by_event = {}
    logs_by_event = {}
    for job in jobs:
        jobs_by_event.setdefault(job.fp_item_id, []).append(job)
    for log_item in logs:
        logs_by_event.setdefault(log_item.fp_item_id, []).append(log_item)
    return jobs_by_event, logs_by_event, groups_by_id, destinations_by_group


def _build_dispatch_event_rows(items: list[ModelFPItem]) -> list[dict[str, Any]]:
    """이벤트와 연결된 Job·Log를 이용해 목록 행 데이터를 구성한다."""
    if not items:
        return []

    context = _load_dispatch_event_context([item.id for item in items])
    jobs_by_event, logs_by_event, groups_by_id, destinations_by_group = context
    return [
        build_dispatch_event_data(
            item,
            jobs_by_event.get(item.id, []),
            logs_by_event.get(item.id, []),
            groups_by_id,
            destinations_by_group,
            include_details=False,
            include_groups=False,
        )
        for item in items
    ]


def _load_updated_dispatch_items(event_ids: list[int]) -> list[ModelFPItem]:
    """현재 목록에 있는 이벤트의 최신 상태를 필터 조건 없이 조회한다."""
    if not event_ids:
        return []
    return db.session.query(ModelFPItem).filter(
        ModelFPItem.id.in_(event_ids),
        or_(
            ModelFPItem.dispatch_status.is_(None),
            ModelFPItem.dispatch_status != 'DELETED',
        ),
    ).order_by(desc(ModelFPItem.id)).all()


def _load_matching_new_dispatch_items(
    event_ids: list[int], filter_opt: dict[str, Any],
) -> list[ModelFPItem]:
    """신규 이벤트에만 현재 목록 필터를 적용해 조회한다."""
    if not event_ids:
        return []
    query = _build_dispatch_log_query().filter(ModelFPItem.id.in_(event_ids))
    return _apply_dispatch_log_filters(
        query, filter_opt,
    ).order_by(desc(ModelFPItem.id)).all()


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
            'all', 'PENDING', 'RUNNING', 'SUCCESS', 'PARTIAL', 'FAILED',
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
            'msg': '지원하지 않는 배포 실행 이력 상태 명령입니다.',
        }

    @staticmethod
    def _handle_dispatch_log_list(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """사용자가 요청한 필터 기준으로 실행 이력 목록을 새로 조회한다."""
        page = max(1, int(arg1 or 1))
        requested_per_page = int(arg2 or 10)
        per_page = (
            requested_per_page
            if requested_per_page in (10, 20, 50, 100)
            else 10
        )
        try:
            filter_opt = parse_json_object(
                arg3, label='GDS 변경 이력 조회 필터',
            )
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}

        order = str(filter_opt.get('order') or 'desc').lower()
        if order not in ('asc', 'desc'):
            order = 'desc'
        status = str(filter_opt.get('status') or 'all')
        status = 'all' if status.lower() == 'all' else status.upper()
        if status not in (
            'all', 'PENDING', 'RUNNING', 'SUCCESS', 'PARTIAL', 'FAILED',
        ):
            status = 'all'
        mode = str(filter_opt.get('mode') or 'all').upper()
        if mode not in ('ALL', 'VOD', 'MOVIE', 'AV', 'USER'):
            mode = 'ALL'
        scan_mode = str(filter_opt.get('scan_mode') or 'all').upper()
        if scan_mode not in (
            'ALL', 'ADD', 'REMOVE_FILE', 'REMOVE_FOLDER', 'REFRESH',
        ):
            scan_mode = 'ALL'
        search = str(filter_opt.get('search') or '').strip()[:256]
        filter_opt = {
            'order': order,
            'status': status,
            'mode': 'all' if mode == 'ALL' else mode,
            'scan_mode': 'all' if scan_mode == 'ALL' else scan_mode,
            'search': search,
        }
        ordering = (
            (desc(ModelFPItem.id),)
            if order == 'desc'
            else (ModelFPItem.id,)
        )
        with F.app.app_context():
            query = _apply_dispatch_log_filters(
                _build_dispatch_log_query(), filter_opt,
            )
            total = query.order_by(None).count()
            total_pages = max(1, (total + per_page - 1) // per_page)
            page = min(page, total_pages)
            item_rows = query.order_by(*ordering).limit(per_page).offset(
                (page - 1) * per_page
            ).all()
            page_items = _build_dispatch_event_rows(item_rows)

            state = {
                'fp_dispatch_log_page': str(page),
                'fp_dispatch_log_per_page': str(per_page),
                'fp_dispatch_log_order': order,
                'fp_dispatch_log_status': status,
                'fp_dispatch_log_mode': filter_opt['mode'],
                'fp_dispatch_log_scan_mode': filter_opt['scan_mode'],
                'fp_dispatch_log_search': search,
            }
            try:
                _save_dispatch_log_settings(state)
            except Exception:
                try:
                    F.db.session.rollback()
                except Exception:
                    P.logger.exception(
                        'Dispatch 실행 이력 검색 상태 저장 실패 후 rollback에 실패했습니다.'
                    )
                P.logger.exception(
                    'Dispatch 실행 이력 검색 상태 저장에 실패했습니다.'
                )

        return {
            'ret': 'success',
            'list': page_items,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': total_pages,
        }

    @staticmethod
    def _handle_dispatch_log_updates(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """기존 표시 행과 새로 추가할 항목만 선택적으로 갱신한다."""
        try:
            payload = parse_json_object(
                arg1, label='GDS 실시간 실행 이력 갱신',
            )
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}

        updated_ids = _parse_event_ids(payload.get('updated_ids'))
        try:
            page = max(1, int(payload.get('page') or 1))
        except (TypeError, ValueError, OverflowError):
            page = 1
        order = str(payload.get('order') or 'desc').lower()
        new_item_ids = (
            _parse_event_ids(payload.get('new_item_ids'))
            if page == 1 and order == 'desc'
            else []
        )
        filter_opt = payload.get('filters')
        if not isinstance(filter_opt, dict):
            filter_opt = {}

        with F.app.app_context():
            updated_items = _load_updated_dispatch_items(updated_ids)
            new_items = _load_matching_new_dispatch_items(
                new_item_ids, filter_opt,
            )
            items_by_id = {
                item.id: item for item in updated_items + new_items
            }
            event_rows = _build_dispatch_event_rows(
                sorted(items_by_id.values(), key=lambda item: item.id, reverse=True),
            )
            rows_by_id = {row['id']: row for row in event_rows}

        return {
            'ret': 'success',
            'updated': [
                rows_by_id[item_id]
                for item_id in updated_ids
                if item_id in rows_by_id
            ],
            'new_items': [
                rows_by_id[item.id]
                for item in new_items
                if item.id in rows_by_id
            ],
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
            event_data = build_dispatch_event_data(
                item, jobs, logs, groups_by_id, destinations_by_group,
            )
        return {'ret': 'success', 'data': event_data}
