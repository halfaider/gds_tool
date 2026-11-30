"""Dispatch 데이터베이스 트랜잭션 유틸리티."""

from typing import Any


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
