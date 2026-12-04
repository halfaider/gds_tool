"""GDS Dispatch 그룹, Destination, 작업 대기열 및 이력 모델."""

from datetime import datetime
from ...setup import F, ModelBase, P, db


class ModelFPDispatchGroup(ModelBase):
    """Dispatch 실행 조건과 Destination 단계 묶음을 저장하는 모델."""

    P = P
    __tablename__ = 'fp_dispatch_group'
    __table_args__ = {'mysql_collate': 'utf8_general_ci'}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    created_time = db.Column(db.DateTime)
    updated_time = db.Column(db.DateTime)
    enabled = db.Column(db.Boolean, default=True)
    name = db.Column(db.String(120))
    description = db.Column(db.String(500), default='')
    conditions = db.Column(db.JSON, default=dict)

    def __init__(self) -> None:
        """Dispatch 그룹의 기본 설정과 빈 조건식을 초기화한다."""
        now = datetime.now()
        self.created_time = now
        self.updated_time = now
        self.enabled = True
        self.name = ''
        self.description = ''
        self.conditions = {'logic': 'OR', 'groups': []}

    @classmethod
    def get_all(cls) -> list["ModelFPDispatchGroup"]:
        """등록된 모든 Dispatch 그룹을 ID 순서로 조회한다."""
        with F.app.app_context():
            return db.session.query(cls).order_by(cls.id).all()

    @classmethod
    def get_enabled_list(cls) -> list["ModelFPDispatchGroup"]:
        """활성화된 Dispatch 그룹만 ID 순서로 조회한다."""
        with F.app.app_context():
            return db.session.query(cls).filter(
                cls.enabled == True
            ).order_by(cls.id).all()


class ModelFPDestination(ModelBase):
    """그룹에 속한 개별 Destination 설정을 저장하는 모델."""

    P = P
    __tablename__ = 'fp_dispatch_destination'
    __table_args__ = {'mysql_collate': 'utf8_general_ci'}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    created_time = db.Column(db.DateTime)
    updated_time = db.Column(db.DateTime)

    enabled = db.Column(db.Boolean, default=True)
    group_id = db.Column(db.Integer, index=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0)
    name = db.Column(db.String)
    server_type = db.Column(db.String, default='webhook')  # 프리셋 및 전용 Dispatcher 유형
    description = db.Column(db.String, default='')

    path_rules = db.Column(db.JSON, default=list)          # 경로 치환 규칙 항목 형식: [{"from", "to"}]

    method = db.Column(db.String, default='POST')          # 허용 HTTP 메서드
    url_template = db.Column(db.String, default='')
    headers_template = db.Column(db.Text, default='')
    params_template = db.Column(db.Text, default='')
    body_type = db.Column(db.String, default='json')       # 요청 본문 형식
    body_template = db.Column(db.Text, default='')

    timeout = db.Column(db.Integer, default=0)  # 0 = 전역 기본 타임아웃 상속
    verify_ssl = db.Column(db.Boolean, default=True)
    rate_limit_count = db.Column(db.Integer, default=0)   # 0 = 무제한
    rate_limit_period = db.Column(db.Integer, default=1)  # 기준 시간(초)
    # 실행기별 연결 및 추가 옵션을 server_type에 맞게 저장
    server_config = db.Column(db.JSON, default=dict)

    def __init__(self) -> None:
        """Destination 설정의 기본값을 초기화한다."""
        now = datetime.now()
        self.created_time = now
        self.updated_time = now
        self.enabled = True
        self.sort_order = 0
        self.server_type = 'webhook'
        self.description = ''
        self.path_rules = []
        self.method = 'POST'
        self.url_template = ''
        self.headers_template = ''
        self.params_template = ''
        self.body_type = 'json'
        self.body_template = ''
        self.timeout = 0
        self.verify_ssl = True
        self.rate_limit_count = 0
        self.rate_limit_period = 1
        self.server_config = {}

    @classmethod
    def get_all(cls) -> list["ModelFPDestination"]:
        """그룹에 연결된 모든 Destination을 ID 순서로 조회한다."""
        with F.app.app_context():
            return db.session.query(cls).filter(
                cls.group_id.isnot(None)
            ).order_by(cls.id).all()

    @classmethod
    def get_enabled_list(cls) -> list["ModelFPDestination"]:
        """활성화된 Destination을 그룹 및 실행 순서로 조회한다."""
        with F.app.app_context():
            return db.session.query(cls).filter(
                cls.enabled == True,
                cls.group_id.isnot(None),
            ).order_by(cls.group_id, cls.sort_order, cls.id).all()

    @classmethod
    def get_by_group(
        cls, group_id: int, enabled_only: bool = False,
    ) -> list["ModelFPDestination"]:
        """그룹에 속한 Destination을 실행 순서대로 조회한다."""
        with F.app.app_context():
            query = db.session.query(cls).filter(cls.group_id == int(group_id))
            if enabled_only:
                query = query.filter(cls.enabled == True)
            return query.order_by(cls.sort_order, cls.id).all()


class ModelFPDispatchLog(ModelBase):
    """Destination 요청·응답과 Dispatch 결과를 저장하는 이력 모델."""

    P = P
    __tablename__ = 'fp_dispatch_log'
    __table_args__ = {'mysql_collate': 'utf8_general_ci'}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    created_time = db.Column(db.DateTime)

    fp_item_id = db.Column(db.Integer, index=True)
    job_id = db.Column(db.Integer, index=True)
    context_data = db.Column(db.JSON)  # 재전송을 위한 원본 이벤트 컨텍스트 스냅샷
    destination_id = db.Column(db.Integer, index=True)
    destination_name = db.Column(db.String)

    status = db.Column(db.String)       # 실행 상태
    status_code = db.Column(db.Integer)

    request_method = db.Column(db.String)
    request_url = db.Column(db.Text)
    request_headers = db.Column(db.Text)
    request_body = db.Column(db.Text)

    response_data = db.Column(db.Text)
    error_message = db.Column(db.Text)
    elapsed_ms = db.Column(db.Integer)

    def __init__(self) -> None:
        """Dispatch 이력의 생성 시각과 기본 오류 상태를 설정한다."""
        self.created_time = datetime.now()
        self.status = 'ERROR'
        self.elapsed_ms = 0

class ModelFPDispatchJob(ModelBase):
    """Dispatch 그룹 실행을 재시작 후에도 복구할 수 있도록 저장하는 작업 대기열."""

    P = P
    __tablename__ = 'fp_dispatch_job'
    __table_args__ = {'mysql_collate': 'utf8_general_ci'}
    __bind_key__ = P.package_name

    id = db.Column(db.Integer, primary_key=True)
    dedupe_key = db.Column(db.String(191), unique=True, nullable=False)
    created_time = db.Column(db.DateTime, nullable=False)
    updated_time = db.Column(db.DateTime, nullable=False)
    available_time = db.Column(db.DateTime, nullable=False, index=True)
    started_time = db.Column(db.DateTime)
    completed_time = db.Column(db.DateTime)
    lease_until = db.Column(db.DateTime, index=True)

    # SUCCESS는 최신 Destination 이력이 모두 SUCCESS인 경우에만 기록한다.
    status = db.Column(db.String(16), nullable=False, default='PENDING', index=True)
    group_id = db.Column(db.Integer, nullable=False, index=True)
    fp_item_id = db.Column(db.Integer, index=True)
    item_data = db.Column(db.JSON, nullable=False)
    raw_data = db.Column(db.JSON, nullable=False)
    destination_ids = db.Column(db.JSON, nullable=False, default=list)
    start_destination_id = db.Column(db.Integer)
    current_destination_id = db.Column(db.Integer)
    execution_stage = db.Column(db.String(32))
    action_attempts = db.Column(db.Integer, nullable=False, default=0)
    force = db.Column(db.Boolean, nullable=False, default=False)

    # Lease 만료에 따른 워커 복구 시도 횟수만 저장한다.
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    worker_id = db.Column(db.String(128), index=True)
    last_error = db.Column(db.Text)

    def __init__(self) -> None:
        """새 Dispatch 작업을 즉시 실행 가능한 대기 상태로 초기화한다."""
        now = datetime.now()
        self.created_time = now
        self.updated_time = now
        self.available_time = now
        self.status = 'PENDING'
        self.destination_ids = []
        self.action_attempts = 0
        self.attempt_count = 0
        self.force = False
