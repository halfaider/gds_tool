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
