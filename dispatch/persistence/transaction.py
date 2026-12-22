"""Dispatch 데이터베이스 트랜잭션 유틸리티."""

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from sqlalchemy.exc import DBAPIError, TimeoutError


def is_transient_database_error(error: BaseException) -> bool:
    """일시적인 DB 연결·잠금·요청 시간 초과 오류인지 판별한다."""
    current: BaseException | None = error
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if getattr(current, 'external_request_may_have_succeeded', False):
            # DB 로그 저장 실패는 외부 요청 성공 뒤 발생할 수 있어
            # 자동 재실행하면 동일 요청을 중복 발송할 위험이 있다.
            return False
        if isinstance(current, TimeoutError):
            return True
        if isinstance(current, DBAPIError):
            if current.connection_invalidated:
                return True
            original = current.orig
            message = str(original or current).casefold()
            transient_markers = (
                'database is locked', 'database is busy',
                'database table is locked', 'deadlock detected',
                'deadlock found', 'lock wait timeout',
                'server has gone away', 'connection is closed',
                'connection already closed', 'connection reset',
                'connection refused', 'could not connect',
                'cannot connect', "can't connect", 'connection timed out',
                'timeout expired', 'too many connections',
                'remaining connection slots are reserved',
                'broken pipe', 'terminating connection due to',
                'network is unreachable', 'temporary failure in name resolution',
            )
            if isinstance(original, (sqlite3.OperationalError, sqlite3.InterfaceError, OSError)) and any(
                marker in message for marker in transient_markers
            ):
                return True
            if any(marker in message for marker in transient_markers):
                return True
        current = current.__cause__ or current.__context__
    return False


def begin_write_transaction(session: Any, model: Any) -> Any:
    """모델이 사용하는 데이터베이스 바인드에서 SQLite IMMEDIATE 트랜잭션을 시작한다.

    SQLite는 행 단위 SELECT FOR UPDATE를 지원하지 않는다. BEGIN IMMEDIATE는
    조회·수정·삭제 여부를 결정하기 전에 데이터베이스 쓰기 잠금을 확보한다.
    DBAPI 연결에서 이미 트랜잭션이 시작된 경우에는 앞선 쓰기 작업이 SQLite
    쓰기 잠금을 이미 확보한 상태이므로 기존 트랜잭션을 그대로 유지한다.
    다른 데이터베이스 엔진에서는 호출 쿼리가 해당 엔진의 기본 트랜잭션과
    행 잠금 동작을 그대로 사용한다.
    """
    connection = session.connection(bind_arguments={'mapper': model})
    if connection.dialect.name != 'sqlite':
        return connection

    raw_connection = connection.connection.driver_connection
    if not raw_connection.in_transaction:
        connection.exec_driver_sql('BEGIN IMMEDIATE')
    return connection


@contextmanager
def write_transaction_scope(
    session: Any, model: Any,
) -> Generator[None, None, None]:
    """쓰기 트랜잭션을 시작하고 미커밋 상태로 끝나면 롤백한다.

    호출자는 작업이 성공한 경우 명시적으로 commit()해야 한다. 정상 반환,
    조기 반환, 예외 발생 여부와 관계없이 커밋되지 않은 트랜잭션은 정리한다.
    """
    try:
        begin_write_transaction(session, model)
        yield
    finally:
        current_session = session() if callable(session) else session
        if current_session.in_transaction():
            current_session.rollback()
