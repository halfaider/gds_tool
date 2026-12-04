"""GDS Dispatch 수동 스키마 마이그레이션 도구."""

import sqlite3
from datetime import datetime
from pathlib import Path


def migrate_fp_v4_to_v5(db_file: str | Path) -> list[str]:
    """FP v4 데이터베이스에 Dispatch 이벤트 상태 컬럼을 추가한다."""
    db_path = Path(db_file)
    if not db_path.is_file():
        raise FileNotFoundError(f'GDS Tool DB를 찾을 수 없습니다: {db_path}')

    connection = sqlite3.connect(db_path, timeout=30)
    try:
        connection.execute('PRAGMA busy_timeout=30000')
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if 'fp_item' not in tables:
            raise RuntimeError('마이그레이션 대상 테이블 fp_item이 없습니다.')

        columns = {
            row[1]
            for row in connection.execute('PRAGMA table_info("fp_item")')
        }
        column_missing = 'dispatch_status' not in columns
        index_exists = connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'index' AND name = ?",
            ('ix_fp_item_dispatch_status',),
        ).fetchone() is not None
        if not column_missing and index_exists:
            return []

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        backup_path = db_path.with_name(
            f'{db_path.stem}.before_dispatch_migration_{timestamp}.bak'
        )
        backup = sqlite3.connect(backup_path)
        try:
            connection.backup(backup)
        finally:
            backup.close()

        changes = [f'마이그레이션 전 백업: {backup_path}']
        try:
            connection.execute('BEGIN IMMEDIATE')
            columns = {
                row[1]
                for row in connection.execute('PRAGMA table_info("fp_item")')
            }
            if 'dispatch_status' not in columns:
                connection.execute(
                    "ALTER TABLE fp_item ADD COLUMN "
                    "dispatch_status VARCHAR(16) DEFAULT 'SKIPPED'"
                )
                changes.append('컬럼 추가: fp_item.dispatch_status')

            index_exists = connection.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'index' AND name = ?",
                ('ix_fp_item_dispatch_status',),
            ).fetchone() is not None
            if not index_exists:
                connection.execute(
                    'CREATE INDEX ix_fp_item_dispatch_status '
                    'ON fp_item (dispatch_status)'
                )
                changes.append('인덱스 생성: ix_fp_item_dispatch_status')
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        return changes
    finally:
        connection.close()


def migrate_fp_v5_to_v6(db_file: str | Path) -> list[str]:
    """FP v5 데이터베이스에 접수 재시도 상태 컬럼과 인덱스를 추가한다."""
    db_path = Path(db_file)
    if not db_path.is_file():
        raise FileNotFoundError(f'GDS Tool DB를 찾을 수 없습니다: {db_path}')

    connection = sqlite3.connect(db_path, timeout=30)
    try:
        connection.execute('PRAGMA busy_timeout=30000')
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if 'fp_item' not in tables:
            raise RuntimeError('마이그레이션 대상 테이블 fp_item이 없습니다.')

        columns = {
            row[1]
            for row in connection.execute('PRAGMA table_info("fp_item")')
        }
        missing_columns = {
            'dispatch_retry_count',
            'dispatch_retry_at',
            'dispatch_failure_logged',
        } - columns
        index_exists = connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'index' AND name = ?",
            ('ix_fp_item_dispatch_retry_at',),
        ).fetchone() is not None
        if not missing_columns and index_exists:
            return []

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        backup_path = db_path.with_name(
            f'{db_path.stem}.before_dispatch_v6_migration_{timestamp}.bak'
        )
        backup = sqlite3.connect(backup_path)
        try:
            connection.backup(backup)
        finally:
            backup.close()

        changes = [f'마이그레이션 전 백업: {backup_path}']
        try:
            connection.execute('BEGIN IMMEDIATE')
            columns = {
                row[1]
                for row in connection.execute('PRAGMA table_info("fp_item")')
            }
            if 'dispatch_retry_count' not in columns:
                connection.execute(
                    'ALTER TABLE fp_item ADD COLUMN '
                    'dispatch_retry_count INTEGER NOT NULL DEFAULT 0'
                )
                changes.append('컬럼 추가: fp_item.dispatch_retry_count')
            if 'dispatch_retry_at' not in columns:
                connection.execute(
                    'ALTER TABLE fp_item ADD COLUMN dispatch_retry_at DATETIME'
                )
                changes.append('컬럼 추가: fp_item.dispatch_retry_at')
            if 'dispatch_failure_logged' not in columns:
                connection.execute(
                    'ALTER TABLE fp_item ADD COLUMN '
                    'dispatch_failure_logged BOOLEAN NOT NULL DEFAULT 0'
                )
                changes.append('컬럼 추가: fp_item.dispatch_failure_logged')

            index_exists = connection.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'index' AND name = ?",
                ('ix_fp_item_dispatch_retry_at',),
            ).fetchone() is not None
            if not index_exists:
                connection.execute(
                    'CREATE INDEX ix_fp_item_dispatch_retry_at '
                    'ON fp_item (dispatch_retry_at)'
                )
                changes.append('인덱스 생성: ix_fp_item_dispatch_retry_at')
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        return changes
    finally:
        connection.close()
