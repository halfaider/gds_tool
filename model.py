import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, desc, or_, select

from .setup import *
from .dispatch.persistence.transaction import begin_write_transaction


class ModelActivity(ModelBase):
    P = P
    __tablename__ = f'{P.package_name}_activity'
    __table_args__ = {'mysql_collate': 'utf8_general_ci'}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    json = db.Column(db.JSON)
    created_time = db.Column(db.DateTime)

    folderid = db.Column(db.String)
    last_item_time = db.Column(db.DateTime)

    def __init__(self, folderid):
        self.folderid = folderid
        self.last_item_time = None
        self.created_time = datetime.now()

        with F.app.app_context():
            db.session.add(self)
            db.session.commit()

    def update_item(self, dt):
        if self.last_item_time == None or dt > self.last_item_time:
            self.last_item_time = dt
            self.save()
            return True
        return False

    @classmethod
    def get_by_folderid(cls, folderid):
        try:
            with F.app.app_context():
                return F.db.session.query(cls).filter_by(folderid=folderid).first()
        except Exception as e:
            cls.P.logger.error(f'Exception:{str(e)}')
            cls.P.logger.error(traceback.format_exc())


class ModelRequestItem(ModelBase):
    """복사 요청 항목을 저장하는 모델."""

    P = P
    __tablename__ = 'request_item'
    __table_args__ = {'mysql_collate': 'utf8_general_ci'}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    created_time = db.Column(db.DateTime)

    copy_type = db.Column(db.String)  # folder, file
    source_id = db.Column(db.String)
    target_name = db.Column(db.String)  # 폴더면 폴더명, 파일이면 파일명

    call_from = db.Column(db.String)
    board_type = db.Column(db.String)
    category_type = db.Column(db.String)
    remote_path = db.Column(db.String)
    size = db.Column(db.Integer)
    count = db.Column(db.Integer)

    status = db.Column(db.String)  # 'ready' 'request' 'clone' 'completed'
    clone_completed_time = db.Column(db.DateTime)
    completed_time = db.Column(db.DateTime)
    request_time = db.Column(db.DateTime)

    clone_folderid = db.Column(db.String)

    def __init__(self) -> None:
        """요청 항목의 생성 시각과 초기 상태를 설정한다."""
        self.created_time = datetime.now()
        self.status = 'ready'

    @classmethod
    def get_by_source_id(cls, source_id: str) -> "ModelRequestItem | None":
        """원본 폴더 ID로 기존 요청 항목을 조회한다."""
        with F.app.app_context():
            return db.session.query(cls).filter_by(source_id=source_id).first()

    @classmethod
    def make_query(
        cls, req: Any, order: str = 'desc', search: str = '',
        option1: str = 'all', option2: str = 'all',
    ) -> Any:
        """요청 목록 화면의 검색·필터 조건을 적용한 쿼리를 반환한다."""
        with F.app.app_context():
            query = db.session.query(cls)
            query = cls.make_query_search(F.db.session.query(cls), search, cls.target_name)

            if option1 != 'all':
                query = query.filter(cls.board_type == option1)
            if option2 != 'all':
                query = query.filter(cls.status.like(option2 + '%'))
            query = query.order_by(desc(cls.id)) if order == 'desc' else query.order_by(cls.id)
            return query


class ModelFPItem(ModelBase):
    """Discord에서 수신한 GDS 변경 이벤트를 저장하는 모델."""

    P = P
    __tablename__ = 'fp_item'
    __table_args__ = {'mysql_collate': 'utf8_general_ci'}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    created_time = db.Column(db.DateTime)

    mode = db.Column(db.String)
    data = db.Column(db.JSON)
    status = db.Column(db.String)
    gds_path = db.Column(db.String)
    local_path = db.Column(db.String)
    scan_mode = db.Column(db.String)
    # SKIPPED: Dispatch 비활성화, PENDING: 접수 대기, NO_MATCH: 조건 일치 그룹 없음,
    # ENQUEUED: 작업 대기열 등록, DELETED: Dispatch 이력에서 삭제
    dispatch_status = db.Column(db.String(16), default='SKIPPED', index=True)
    dispatch_retry_count = db.Column(db.Integer, nullable=False, default=0)
    dispatch_retry_at = db.Column(db.DateTime, index=True)
    dispatch_failure_logged = db.Column(db.Boolean, nullable=False, default=False)

    def __init__(self) -> None:
        """변경 이벤트의 생성 시각과 기본 처리 상태를 설정한다."""
        self.created_time = datetime.now()
        self.status = 'READY'
        self.dispatch_status = 'SKIPPED'
        self.dispatch_retry_count = 0
        self.dispatch_retry_at = None
        self.dispatch_failure_logged = False

    @classmethod
    def _get_dispatch_history_tables(cls) -> tuple[Any, Any]:
        """같은 DB 바인드에 등록된 Dispatch 작업·로그 테이블을 반환한다."""
        tables = cls.__table__.metadata.tables
        job_table = tables.get('fp_dispatch_job')
        log_table = tables.get('fp_dispatch_log')
        if job_table is None or log_table is None:
            raise RuntimeError('Dispatch 작업·로그 테이블을 찾을 수 없습니다.')
        return job_table, log_table

    @classmethod
    def _delete_dispatch_history(
        cls, connection: Any, event_ids: Any,
    ) -> tuple[int, int]:
        """동일한 DB 연결에서 이벤트 ID에 연결된 Dispatch 로그와 작업을 삭제한다."""
        job_table, log_table = cls._get_dispatch_history_tables()
        event_id_select = select(event_ids.c.id)
        deleted_logs = connection.execute(
            delete(log_table).where(log_table.c.fp_item_id.in_(event_id_select))
        ).rowcount or 0
        deleted_jobs = connection.execute(
            delete(job_table).where(job_table.c.fp_item_id.in_(event_id_select))
        ).rowcount or 0
        return deleted_jobs, deleted_logs

    @classmethod
    def cleanup_orphaned_dispatch_history(cls) -> tuple[int, int]:
        """원본 이벤트가 이미 사라진 과거 Dispatch 이력을 정리한다."""
        try:
            with F.app.app_context():
                connection = begin_write_transaction(db.session, cls)
                job_table, log_table = cls._get_dispatch_history_tables()
                job_item_exists = select(cls.id).where(
                    cls.id == job_table.c.fp_item_id
                ).exists()
                log_item_exists = select(cls.id).where(
                    cls.id == log_table.c.fp_item_id
                ).exists()
                orphan_job_ids = select(
                    job_table.c.fp_item_id.label('event_id')
                ).where(
                    job_table.c.fp_item_id.isnot(None),
                    ~job_item_exists,
                )
                orphan_log_ids = select(
                    log_table.c.fp_item_id.label('event_id')
                ).where(
                    log_table.c.fp_item_id.isnot(None),
                    ~log_item_exists,
                )
                orphan_ids = orphan_job_ids.union(orphan_log_ids).subquery()
                running_ids = select(job_table.c.fp_item_id).where(
                    job_table.c.fp_item_id.isnot(None),
                    job_table.c.status == 'RUNNING',
                    job_table.c.lease_until.isnot(None),
                    job_table.c.lease_until > datetime.now(),
                )
                cleanup_ids = select(orphan_ids.c.event_id).where(
                    ~orphan_ids.c.event_id.in_(running_ids)
                )
                deleted_logs = connection.execute(
                    delete(log_table).where(log_table.c.fp_item_id.in_(cleanup_ids))
                ).rowcount or 0
                deleted_jobs = connection.execute(
                    delete(job_table).where(job_table.c.fp_item_id.in_(cleanup_ids))
                ).rowcount or 0
                db.session.commit()
                return deleted_jobs, deleted_logs
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            cls.P.logger.exception('고아 Dispatch 이력 정리 실패')
            return 0, 0

    @classmethod
    def cleanup_dispatch_history_for_missing_event(
        cls,
        event_id: int,
        raise_errors: bool = False,
    ) -> bool:
        """원본 이벤트가 없는 경우 실행 중인 작업을 제외하고 연결 이력을 정리한다."""
        try:
            event_id = int(event_id)
            with F.app.app_context():
                connection = begin_write_transaction(db.session, cls)
                if connection.execute(
                    select(cls.id).where(cls.id == event_id)
                ).first():
                    db.session.rollback()
                    return False

                job_table, log_table = cls._get_dispatch_history_tables()
                now = datetime.now()
                active_job = connection.execute(
                    select(job_table.c.id).where(
                        job_table.c.fp_item_id == event_id,
                        job_table.c.status == 'RUNNING',
                        job_table.c.lease_until > now,
                    )
                ).first()
                if active_job:
                    connection.execute(
                        delete(job_table).where(
                            job_table.c.fp_item_id == event_id,
                            or_(
                                job_table.c.status != 'RUNNING',
                                job_table.c.lease_until.is_(None),
                                job_table.c.lease_until <= now,
                            ),
                        )
                    )
                    db.session.commit()
                    return False

                connection.execute(
                    delete(log_table).where(log_table.c.fp_item_id == event_id)
                )
                connection.execute(
                    delete(job_table).where(job_table.c.fp_item_id == event_id)
                )
                db.session.commit()
                return True
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            cls.P.logger.exception(
                '고아 Dispatch 이력 정리 실패: fp_item_id=%s', event_id,
            )
            if raise_errors:
                raise
            return False

    @classmethod
    def delete_by_id(cls, id: Any) -> bool:
        """DB 쓰기 잠금을 확보한 뒤 이벤트와 연결된 Dispatch 이력을 삭제한다."""
        try:
            event_id = int(id)
            with F.app.app_context():
                connection = begin_write_transaction(db.session, cls)

                item = db.session.query(cls).filter_by(
                    id=event_id
                ).with_for_update().first()
                if item is None:
                    db.session.rollback()
                    return False

                job_table, log_table = cls._get_dispatch_history_tables()
                running_job = connection.execute(
                    select(job_table.c.id).where(
                        job_table.c.fp_item_id == event_id,
                        job_table.c.status == 'RUNNING',
                    ).with_for_update()
                ).first()
                if running_job:
                    db.session.rollback()
                    cls.P.logger.warning(
                        'Skip fp_item deletion while Dispatch is running: fp_item_id=%s',
                        event_id,
                    )
                    return False

                # Core Table 작업도 ModelFPItem과 동일한 plugin DB 연결에서 실행한다.
                connection.execute(
                    delete(log_table).where(log_table.c.fp_item_id == event_id)
                )
                connection.execute(
                    delete(job_table).where(job_table.c.fp_item_id == event_id)
                )
                db.session.delete(item)
                db.session.commit()
                return True
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            cls.P.logger.exception('GDS 이벤트 및 Dispatch 이력 삭제 실패: id=%s', id)
            return False

    @classmethod
    def _delete_unlinked_dispatch_history(
        cls, connection: Any, cutoff: datetime | None, event_ids: Any,
    ) -> tuple[int, int, int]:
        """보존 기간이 지난 독립 Job과 연결·고립 Log를 함께 정리한다."""
        job_table, log_table = cls._get_dispatch_history_tables()
        null_job_conditions = [job_table.c.fp_item_id.is_(None)]
        if cutoff is not None:
            null_job_conditions.append(job_table.c.created_time < cutoff)

        # Core 테이블은 fp_item과 같은 바인드의 연결로 조회·잠금·삭제한다.
        null_job_rows = connection.execute(
            select(job_table.c.id, job_table.c.status)
            .where(*null_job_conditions)
            .order_by(job_table.c.id)
            .with_for_update()
        ).all()
        running_null_count = sum(
            status == 'RUNNING' for _job_id, status in null_job_rows
        )
        deletable_null_job_ids = select(job_table.c.id).where(
            *null_job_conditions,
            or_(
                job_table.c.status.is_(None),
                job_table.c.status != 'RUNNING',
            ),
        )

        event_job_ids = select(job_table.c.id).where(
            job_table.c.fp_item_id.in_(select(event_ids.c.id)),
        )
        deleted_job_ids = select(job_table.c.id).where(or_(
            job_table.c.id.in_(deletable_null_job_ids),
            job_table.c.id.in_(event_job_ids),
        ))
        parent_job_exists = select(job_table.c.id).where(
            job_table.c.id == log_table.c.job_id,
        ).exists()
        standalone_log_filter = or_(
            log_table.c.job_id.is_(None),
            ~parent_job_exists,
        )
        if cutoff is not None:
            standalone_log_filter = and_(
                standalone_log_filter,
                log_table.c.created_time < cutoff,
            )

        # Job에 속한 Log는 Job의 보존 여부를 따르고, 부모가 없는 Log만
        # 자체 생성 시각으로 판단한다. 삭제 대상 Job의 Log는 생성 시각과 무관하게 삭제한다.
        deleted_null_logs = connection.execute(
            delete(log_table).where(
                log_table.c.fp_item_id.is_(None),
                or_(
                    log_table.c.job_id.in_(deleted_job_ids),
                    standalone_log_filter,
                ),
            )
        ).rowcount or 0
        deleted_null_jobs = connection.execute(
            delete(job_table).where(
                job_table.c.id.in_(deletable_null_job_ids),
            )
        ).rowcount or 0
        return deleted_null_jobs, deleted_null_logs, running_null_count

    @classmethod
    def delete_all(cls, day: Any = None) -> int:
        """기간에 해당하는 이벤트와 독립 Dispatch 이력을 실행 중 작업을 보호하며 삭제한다."""
        deleted_count = 0
        deleted_jobs = 0
        deleted_logs = 0
        deleted_null_jobs = 0
        deleted_null_logs = 0
        try:
            with F.app.app_context():
                connection = begin_write_transaction(db.session, cls)
                cutoff = None
                query = db.session.query(cls.id)
                if day is not None and day not in (0, '0'):
                    cutoff = datetime.now() - timedelta(days=int(day))
                    query = query.filter(cls.created_time < cutoff)

                # SQLite에서는 앞서 확보한 IMMEDIATE 잠금으로 선점과 삭제를 직렬화한다.
                # 다른 DB는 행 잠금을 유지하도록 FOR UPDATE를 함께 사용한다.
                query.order_by(cls.id).with_for_update().all()

                job_table, _ = cls._get_dispatch_history_tables()
                running_ids = select(job_table.c.fp_item_id).where(
                    job_table.c.fp_item_id.isnot(None),
                    job_table.c.status == 'RUNNING',
                )
                running_count = query.filter(cls.id.in_(running_ids)).count()
                query = query.filter(~cls.id.in_(running_ids))
                deleted_count = query.count()
                event_ids = query.subquery()

                (
                    deleted_null_jobs,
                    deleted_null_logs,
                    running_null_count,
                ) = cls._delete_unlinked_dispatch_history(
                    connection, cutoff, event_ids,
                )

                if deleted_count:
                    deleted_jobs, deleted_logs = cls._delete_dispatch_history(
                        connection, event_ids,
                    )
                    connection.execute(
                        delete(cls.__table__).where(
                            cls.__table__.c.id.in_(select(event_ids.c.id))
                        )
                    )
                    db.session.expire_all()
                db.session.commit()

                if running_count or running_null_count:
                    cls.P.logger.warning(
                        'Skipped Dispatch records with running jobs during DB cleanup: '
                        'fp_items=%s unlinked_jobs=%s',
                        running_count, running_null_count,
                    )
                if (
                    deleted_count or deleted_jobs or deleted_logs
                    or deleted_null_jobs or deleted_null_logs
                ):
                    cls.P.logger.info(
                        'GDS DB cleanup completed: fp_items=%s linked_jobs=%s '
                        'linked_logs=%s unlinked_jobs=%s unlinked_logs=%s',
                        deleted_count, deleted_jobs, deleted_logs,
                        deleted_null_jobs, deleted_null_logs,
                    )

            if deleted_count or deleted_null_jobs or deleted_null_logs:
                try:
                    db_file = (
                        F.app.config['SQLALCHEMY_BINDS'][cls.P.package_name]
                        .replace('sqlite:///', '')
                        .split('?')[0]
                    )
                    with closing(sqlite3.connect(db_file)) as connection:
                        connection.execute('VACUUM')
                except Exception:
                    cls.P.logger.warning('GDS DB VACUUM 실패', exc_info=True)
            return deleted_count
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            cls.P.logger.exception('GDS 이벤트 및 Dispatch 이력 일괄 삭제 실패')
            return -1

    @classmethod
    def make_query(
        cls, req: Any, order: str = 'desc', search: str = '',
        option1: str = 'all', option2: str = 'all',
    ) -> Any:
        """GDS 변경 이벤트 목록의 검색·필터 쿼리를 구성한다."""
        with F.app.app_context():
            query = db.session.query(cls)
            query = cls.make_query_search(F.db.session.query(cls), search, cls.gds_path)

            if option1 != 'all':
                query = query.filter(cls.mode == option1)
            if option2 != 'all':
                query = query.filter(cls.status.like(option2 + '%'))
            query = query.order_by(desc(cls.id)) if order == 'desc' else query.order_by(cls.id)
            return query

    @classmethod
    def process_discord_data(cls, data: dict[str, Any]) -> "ModelFPItem | None":
        """지원하는 Discord 이벤트를 DB 항목으로 변환해 저장한다."""
        try:
            P.logger.debug(data)
            db_item = ModelFPItem()
            if data['ch'] == 'bot_gds_vod':
                db_item.mode = 'VOD'
                db_item.scan_mode = 'ADD'
                db_item.data = data
                db_item.gds_path = data['msg']['data']['r_fold'] + '/' + data['msg']['data']['r_file']
            elif data['ch'] == 'bot_gds_movie':
                db_item.mode = 'MOVIE'
                db_item.scan_mode = 'ADD'
                db_item.data = data
                db_item.gds_path = data['msg']['data']['gds_path']
            elif data['ch'] == 'bot_gds_av':
                db_item.mode = 'AV'
                db_item.scan_mode = 'ADD'
                db_item.data = data
                db_item.gds_path = data['msg']['data']['gds_path']
            elif data['ch'] == 'bot_gds_user':
                db_item.mode = 'USER'
                db_item.scan_mode = data['msg']['data']['scan_mode']
                db_item.data = data
                db_item.gds_path = data['msg']['data']['gds_path']
            else:
                return None
            db_item.dispatch_status = (
                'PENDING' if P.ModelSetting.get_bool('fp_use_dispatch') else 'SKIPPED'
            )
            db_item.save()
            return db_item
        except Exception:
            P.logger.exception("디스코드 데이터 처리 오류")
