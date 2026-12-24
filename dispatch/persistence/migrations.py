"""GDS Dispatch 수동 스키마 마이그레이션 도구."""

import hashlib
import json
import ntpath
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

_MIGRATION_BACKUP_PREFIXES = (
    'before_dispatch_migration',
    'before_dispatch_v6_migration',
    'before_dispatch_v6_profile_reset',
    'before_dispatch_v7_migration',
    'before_dispatch_v7_preset_key_migration',
    'before_dispatch_v8_migration',
)
_MIGRATION_BACKUP_MODE = 0o600
_FP_V7_SCHEMA_MARKER = 'profile_reset_v7'
_FP_LEGACY_DESTINATION_COLUMNS = frozenset({
    'server_type', 'server_config', 'method', 'url_template',
    'headers_template', 'params_template', 'body_type',
    'body_template', 'verify_ssl',
})
_FP_V8_HISTORY_INDEXES = {
    'ix_fp_dispatch_log_event_destination_latest': (
        'fp_dispatch_log',
        ('fp_item_id', 'destination_id', 'created_time', 'id'),
    ),
    'ix_fp_dispatch_log_job_destination': (
        'fp_dispatch_log',
        ('job_id', 'destination_id'),
    ),
    'ix_fp_dispatch_job_event_group': (
        'fp_dispatch_job',
        ('fp_item_id', 'group_id', 'id'),
    ),
    'ix_fp_dispatch_job_event_status': (
        'fp_dispatch_job',
        ('fp_item_id', 'status'),
    ),
}


def _get_sqlite_logical_sha256(connection: sqlite3.Connection) -> bytes:
    """SQLite 파일 배치 차이를 제외하고 스키마·데이터 덤프의 해시를 계산한다."""
    digest = hashlib.sha256()
    for statement in connection.iterdump():
        digest.update(statement.encode('utf-8'))
        digest.update(b'\n')
    return digest.digest()


def _create_migration_backup(
    connection: sqlite3.Connection,
    db_path: Path,
    backup_prefix: str,
) -> tuple[Path, bool]:
    """무결성이 확인된 현재 DB 스냅샷을 임시 파일에서 원자적으로 보관한다."""
    backup_pattern = f'{db_path.stem}.{backup_prefix}_*.bak'
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f'.{db_path.stem}.{backup_prefix}_',
        suffix='.tmp',
        dir=db_path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        try:
            if hasattr(os, 'fchmod'):
                os.fchmod(descriptor, _MIGRATION_BACKUP_MODE)
        finally:
            os.close(descriptor)

        backup = sqlite3.connect(temporary_path)
        snapshot = sqlite3.connect(db_path, timeout=30)
        try:
            snapshot.execute('PRAGMA busy_timeout=30000')
            snapshot.backup(backup)
            integrity = backup.execute('PRAGMA integrity_check').fetchone()
            if integrity != ('ok',):
                raise sqlite3.DatabaseError(
                    f'백업 무결성 검사 실패: {integrity}'
                )
            digest = _get_sqlite_logical_sha256(backup)
        finally:
            snapshot.close()
            backup.close()

        with temporary_path.open('r+b') as backup_file:
            os.fsync(backup_file.fileno())

        for existing_path in sorted(
            db_path.parent.glob(backup_pattern),
            key=lambda path: path.name,
        ):
            if existing_path.is_symlink() or not existing_path.is_file():
                raise OSError(
                    f'마이그레이션 백업 파일이 일반 파일이 아닙니다: {existing_path}'
                )
            existing = _connect_sqlite_readonly(existing_path)
            try:
                existing_integrity = existing.execute(
                    'PRAGMA integrity_check',
                ).fetchone()
                existing_digest = (
                    _get_sqlite_logical_sha256(existing)
                    if existing_integrity == ('ok',) else None
                )
            except sqlite3.DatabaseError:
                continue
            finally:
                existing.close()
            if (
                existing_integrity == ('ok',)
                and existing_digest == digest
            ):
                if hasattr(os, 'fchmod'):
                    os.chmod(existing_path, _MIGRATION_BACKUP_MODE)
                return existing_path, False

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        backup_path = db_path.with_name(
            f'{db_path.stem}.{backup_prefix}_{timestamp}.bak'
        )
        os.replace(temporary_path, backup_path)
        if hasattr(os, 'O_DIRECTORY'):
            directory_fd = os.open(
                db_path.parent, os.O_RDONLY | os.O_DIRECTORY,
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        temporary_path.unlink(missing_ok=True)

    return backup_path, True


def secure_fp_migration_backups(db_file: str | Path) -> list[Path]:
    """기존 마이그레이션 백업의 POSIX 파일 모드를 소유자 전용으로 제한한다."""
    if not hasattr(os, 'fchmod'):
        return []

    db_path = Path(db_file)
    secured_backups = []

    for backup_prefix in _MIGRATION_BACKUP_PREFIXES:
        backup_pattern = f'{db_path.stem}.{backup_prefix}_*.bak'
        for backup_path in db_path.parent.glob(backup_pattern):
            if backup_path.is_symlink() or not backup_path.is_file():
                raise OSError(
                    f'마이그레이션 백업 파일이 일반 파일이 아닙니다: {backup_path}'
                )
            if (backup_path.stat().st_mode & 0o777) != _MIGRATION_BACKUP_MODE:
                os.chmod(backup_path, _MIGRATION_BACKUP_MODE)
                secured_backups.append(backup_path)

    return secured_backups


def cleanup_fp_migration_backups(db_file: str | Path) -> list[Path]:
    """검증 완료된 DB의 단계별 중복 백업을 정리하고 최신 백업을 보존한다."""
    db_path = Path(db_file)
    removed_backups = []
    backup_groups = []

    for backup_prefix in _MIGRATION_BACKUP_PREFIXES:
        backup_pattern = f'{db_path.stem}.{backup_prefix}_*.bak'
        backups = sorted(
            db_path.parent.glob(backup_pattern),
            key=lambda path: path.name,
        )
        if not backups:
            continue
        if any(path.is_symlink() for path in backups):
            raise OSError(
                f'심볼릭 링크 백업이 있어 정리를 중단했습니다: {backup_prefix}'
            )

        regular_backups = [path for path in backups if path.is_file()]
        backup_groups.append(regular_backups)

    # 모든 백업 그룹을 먼저 검사해 뒤쪽 그룹의 위험 요소 때문에
    # 앞쪽 그룹만 부분적으로 삭제되는 상황을 방지한다.
    for regular_backups in backup_groups:
        for backup_path in regular_backups[:-1]:
            backup_path.unlink()
            removed_backups.append(backup_path)

        if regular_backups and hasattr(os, 'fchmod'):
            os.chmod(regular_backups[-1], _MIGRATION_BACKUP_MODE)

    return removed_backups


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

        backup_path, backup_created = _create_migration_backup(
            connection, db_path, 'before_dispatch_migration',
        )
        backup_action = '생성' if backup_created else '재사용'
        changes = [f'마이그레이션 전 백업 {backup_action}: {backup_path}']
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


def _get_sqlite_table_columns(
    connection: sqlite3.Connection,
    table_name: str,
) -> set[str]:
    """SQLite 테이블의 컬럼 이름을 조회한다."""
    return {
        row[1]
        for row in connection.execute(
            f'PRAGMA table_info("{table_name}")'
        )
    }


def _has_valid_sqlite_index(
    connection: sqlite3.Connection,
    index_name: str,
    table_name: str,
    expected_columns: tuple[str, ...],
) -> bool:
    """인덱스 존재, 일반 인덱스 속성 및 컬럼 순서를 공통 규칙으로 확인한다."""
    quoted_table = table_name.replace('"', '""')
    quoted_index = index_name.replace('"', '""')
    index = next((
        row for row in connection.execute(
            f'PRAGMA index_list("{quoted_table}")'
        )
        if row[1] == index_name
    ), None)
    if index is None or index[2] != 0 or index[4] != 0:
        return False
    actual_columns = tuple(
        row[2]
        for row in connection.execute(
            f'PRAGMA index_info("{quoted_index}")'
        )
    )
    return actual_columns == expected_columns


def _connect_sqlite_readonly(db_path: Path) -> sqlite3.Connection:
    """검증·점검용 SQLite 연결을 읽기 전용 모드로 연다."""
    uri = f'{db_path.resolve().as_uri()}?mode=ro'
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.execute('PRAGMA busy_timeout=30000')
    return connection


def _set_sqlite_autoincrement_sequence(
    connection: sqlite3.Connection,
    table_name: str,
    last_id: int,
) -> None:
    """초기화한 테이블의 자동 증가 ID를 과거 이력보다 크게 유지한다."""
    if last_id <= 0:
        return

    current = connection.execute(
        'SELECT seq FROM sqlite_sequence WHERE name = ?',
        (table_name,),
    ).fetchone()
    if current is None:
        connection.execute(
            'INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)',
            (table_name, last_id),
        )
    elif int(current[0]) < last_id:
        connection.execute(
            'UPDATE sqlite_sequence SET seq = ? WHERE name = ?',
            (last_id, table_name),
        )


def _is_fp_v7_configuration_reset(
    connection: sqlite3.Connection,
    tables: set[str],
    destination_table: str,
) -> bool:
    """이미 초기화된 프로필 기반 설정 스키마인지 확인한다."""
    required_tables = {
        'fp_dispatch_group', 'fp_dispatch_server_profile',
        'fp_dispatch_schema_meta', destination_table,
    }
    if not required_tables.issubset(tables):
        return False

    marker = connection.execute(
        'SELECT value FROM fp_dispatch_schema_meta WHERE key IN (?, ?) '
        'ORDER BY CASE key WHEN ? THEN 0 ELSE 1 END LIMIT 1',
        (_FP_V7_SCHEMA_MARKER, 'profile_reset_v6', _FP_V7_SCHEMA_MARKER),
    ).fetchone()
    return marker is not None and marker[0] == '1'


def _has_normalized_fp_v7_configuration(
    connection: sqlite3.Connection,
    tables: set[str],
) -> bool:
    """초기화 표식이 없어도 프로필 기반 v7 설정 스키마가 완성됐는지 확인한다."""
    required_tables = {
        'fp_dispatch_group', 'fp_dispatch_server_profile',
        'fp_dispatch_destination', 'fp_dispatch_job',
        'fp_dispatch_schema_meta',
    }
    if not required_tables.issubset(tables):
        return False

    profile_columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_server_profile',
    )
    destination_columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_destination',
    )
    job_columns = _get_sqlite_table_columns(connection, 'fp_dispatch_job')
    legacy_profile_columns = _FP_LEGACY_DESTINATION_COLUMNS
    return (
        {'preset_key', 'path_rules'}.issubset(profile_columns)
        and 'server_type' not in profile_columns
        and _has_valid_sqlite_index(
            connection, 'ix_fp_dispatch_server_profile_preset_key',
            'fp_dispatch_server_profile', ('preset_key',),
        )
        and {'profile_id', 'buffer', 'operation'}.issubset(destination_columns)
        and not ({'path_rules', 'description'} | legacy_profile_columns) & destination_columns
        and {'destination_orders', 'buffer_state'}.issubset(job_columns)
    )


def _ensure_fp_v7_destination_order_snapshot(
    connection: sqlite3.Connection,
    changes: list[str],
) -> None:
    """기존 작업의 순차 실행 순서를 보존하며 v7 순서 스냅샷 컬럼을 추가한다."""
    tables = {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if 'fp_dispatch_job' not in tables:
        raise RuntimeError('마이그레이션 대상 테이블 fp_dispatch_job이 없습니다.')

    columns = _get_sqlite_table_columns(connection, 'fp_dispatch_job')
    if 'destination_orders' in columns:
        return

    connection.execute(
        "ALTER TABLE fp_dispatch_job ADD COLUMN "
        "destination_orders JSON NOT NULL DEFAULT '{}'"
    )
    rows = connection.execute(
        'SELECT id, destination_ids FROM fp_dispatch_job'
    ).fetchall()
    for job_id, raw_destination_ids in rows:
        try:
            destination_ids = (
                json.loads(raw_destination_ids)
                if isinstance(raw_destination_ids, str)
                else raw_destination_ids
            )
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                f'작업 {job_id}의 Destination ID 스냅샷 JSON이 손상되었습니다.'
            ) from exc
        if (
            not isinstance(destination_ids, list)
            or any(
                type(destination_id) is not int or destination_id <= 0
                for destination_id in destination_ids
            )
            or len(destination_ids) != len(set(destination_ids))
        ):
            raise RuntimeError(
                f'작업 {job_id}의 Destination ID 스냅샷 값이 올바르지 않습니다.'
            )
        orders = {
            str(destination_id): order
            for order, destination_id in enumerate(destination_ids)
        }
        connection.execute(
            'UPDATE fp_dispatch_job SET destination_orders = ? WHERE id = ?',
            (json.dumps(orders, ensure_ascii=False), job_id),
        )

    changes.append('fp_dispatch_job.destination_orders 컬럼 추가')
    changes.append('기존 작업의 순차 실행 순서를 고유 순번으로 보존')


def _ensure_fp_v7_destination_operation(
    connection: sqlite3.Connection,
    changes: list[str],
) -> None:
    """Destination별 기본 실행 동작을 저장하고 기존 동작 값을 정규화한다."""
    tables = {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if 'fp_dispatch_destination' not in tables:
        raise RuntimeError('마이그레이션 대상 테이블 fp_dispatch_destination이 없습니다.')

    columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_destination',
    )
    if 'operation' not in columns:
        connection.execute(
            "ALTER TABLE fp_dispatch_destination ADD COLUMN "
            "operation VARCHAR(64) NOT NULL DEFAULT 'send'"
        )
        changes.append('컬럼 추가: fp_dispatch_destination.operation')

    if 'fp_dispatch_server_profile' not in tables:
        return

    profile_columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_server_profile',
    )
    if 'preset_key' in profile_columns:
        preset_column = 'preset_key'
    elif 'server_type' in profile_columns:
        preset_column = 'server_type'
    else:
        raise RuntimeError('서버 프로필에 프리셋 식별자 컬럼이 없습니다.')

    cursor = connection.execute(
        "UPDATE fp_dispatch_destination "
        "SET operation = CASE "
        "WHEN profile_id IN ("
        "SELECT id FROM fp_dispatch_server_profile "
        f"WHERE LOWER(TRIM({preset_column})) IN ('plex', 'kavita', 'shyni', 'bookoasis')"
        ") THEN 'scan' "
        "WHEN profile_id IN ("
        "SELECT id FROM fp_dispatch_server_profile "
        f"WHERE LOWER(TRIM({preset_column})) = 'rclone'"
        ") THEN 'refresh' "
        "ELSE 'send' END "
        "WHERE COALESCE(operation, '') IN ('', 'default', 'send')"
    )
    if cursor.rowcount:
        changes.append(
            f'기존 Destination의 기본 동작을 프리셋별 동작으로 설정: {cursor.rowcount}건'
        )

    cursor = connection.execute(
        "UPDATE fp_dispatch_destination SET operation = 'scan' "
        "WHERE COALESCE(operation, '') != 'scan' AND profile_id IN ("
        "SELECT id FROM fp_dispatch_server_profile "
        f"WHERE LOWER(TRIM({preset_column})) = 'plex'"
        ")"
    )
    if cursor.rowcount:
        changes.append(
            f'기존 Plex 실행 동작을 라이브러리 스캔으로 정규화: {cursor.rowcount}건'
        )


def _ensure_fp_v7_profile_preset_key(
    connection: sqlite3.Connection,
    changes: list[str],
) -> None:
    """v7 서버 프로필 식별자 컬럼과 인덱스를 preset_key로 통일한다."""
    columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_server_profile',
    )
    if 'server_type' in columns and 'preset_key' in columns:
        raise RuntimeError(
            '서버 프로필에 server_type과 preset_key가 모두 존재합니다. '
            '데이터를 임의 병합하지 않고 마이그레이션을 중단합니다.'
        )
    if 'server_type' in columns:
        connection.execute(
            'ALTER TABLE fp_dispatch_server_profile '
            'RENAME COLUMN server_type TO preset_key'
        )
        changes.append(
            '컬럼 이름 변경: fp_dispatch_server_profile.server_type → preset_key'
        )
    elif 'preset_key' not in columns:
        raise RuntimeError(
            '서버 프로필에 마이그레이션할 프리셋 식별자 컬럼이 없습니다.'
        )

    connection.execute(
        'DROP INDEX IF EXISTS ix_fp_dispatch_server_profile_server_type'
    )
    if not _has_valid_sqlite_index(
        connection,
        'ix_fp_dispatch_server_profile_preset_key',
        'fp_dispatch_server_profile',
        ('preset_key',),
    ):
        connection.execute(
            'DROP INDEX IF EXISTS ix_fp_dispatch_server_profile_preset_key'
        )
        connection.execute(
            'CREATE INDEX ix_fp_dispatch_server_profile_preset_key '
            'ON fp_dispatch_server_profile (preset_key)'
        )
        changes.append(
            '인덱스 생성: fp_dispatch_server_profile.preset_key'
        )


def _ensure_fp_v7_profile_path_rules(
    connection: sqlite3.Connection,
    changes: list[str],
) -> None:
    """Destination 경로 치환 규칙을 공유 서버 프로필로 이동한다."""
    tables = {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if not {
        'fp_dispatch_server_profile', 'fp_dispatch_destination',
    }.issubset(tables):
        raise RuntimeError('프로필 경로 규칙 마이그레이션에 필요한 테이블이 없습니다.')

    profile_columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_server_profile',
    )
    if 'path_rules' not in profile_columns:
        connection.execute(
            "ALTER TABLE fp_dispatch_server_profile ADD COLUMN "
            "path_rules JSON NOT NULL DEFAULT '[]'"
        )
        changes.append('컬럼 추가: fp_dispatch_server_profile.path_rules')

    destination_columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_destination',
    )
    if 'path_rules' not in destination_columns:
        return

    profile_rules = {}
    for profile_id, raw_rules in connection.execute(
        'SELECT id, path_rules FROM fp_dispatch_server_profile'
    ).fetchall():
        profile_rules[int(profile_id)] = _decode_profile_path_rules(
            raw_rules, f'서버 프로필 {profile_id}',
        )

    destination_rows = connection.execute(
        'SELECT id, profile_id, path_rules FROM fp_dispatch_destination '
        'ORDER BY profile_id, id'
    ).fetchall()
    rules_by_profile = {}
    for destination_id, profile_id, raw_rules in destination_rows:
        if profile_id is None:
            raise RuntimeError(
                f'Destination {destination_id}에 서버 프로필이 없어 '
                '경로 치환 규칙을 이동할 수 없습니다.'
            )
        rules = _decode_profile_path_rules(
            raw_rules, f'Destination {destination_id}',
        )
        rules_by_profile.setdefault(int(profile_id), []).append(
            (int(destination_id), rules),
        )

    for profile_id, destination_rules in rules_by_profile.items():
        candidates = {}
        for destination_id, rules in destination_rules:
            fingerprint = json.dumps(
                rules, ensure_ascii=False, sort_keys=True,
                separators=(',', ':'),
            )
            candidates.setdefault(fingerprint, {
                'rules': rules,
                'destination_ids': [],
            })['destination_ids'].append(destination_id)

        if len(candidates) > 1:
            details = '; '.join(
                f'{item["destination_ids"]}'
                for item in candidates.values()
            )
            raise RuntimeError(
                f'서버 프로필 {profile_id}를 사용하는 실행 동작의 경로 치환 규칙이 '
                f'서로 다릅니다: {details}. 공통 규칙을 정한 뒤 마이그레이션하세요.'
            )

        candidate = next(iter(candidates.values()))
        current_rules = profile_rules.get(profile_id, [])
        current_fingerprint = json.dumps(
            current_rules, ensure_ascii=False, sort_keys=True,
            separators=(',', ':'),
        )
        candidate_fingerprint = json.dumps(
            candidate['rules'], ensure_ascii=False, sort_keys=True,
            separators=(',', ':'),
        )
        if current_rules and current_fingerprint != candidate_fingerprint:
            raise RuntimeError(
                f'서버 프로필 {profile_id}의 기존 경로 치환 규칙과 '
                '실행 동작의 규칙이 서로 다릅니다. 수동으로 충돌을 해결하세요.'
            )
        if not current_rules and candidate['rules']:
            connection.execute(
                'UPDATE fp_dispatch_server_profile SET path_rules = ? WHERE id = ?',
                (
                    json.dumps(candidate['rules'], ensure_ascii=False),
                    profile_id,
                ),
            )
            changes.append(
                f'서버 프로필 {profile_id}에 기존 경로 치환 규칙 이동'
            )

    connection.execute(
        'ALTER TABLE fp_dispatch_destination DROP COLUMN path_rules'
    )
    changes.append('fp_dispatch_destination.path_rules 컬럼 제거')


def _ensure_fp_v7_destination_description_removed(
    connection: sqlite3.Connection,
    changes: list[str],
) -> None:
    """실행 동작 설명 컬럼을 제거해 Destination을 실행 설정만 보유하도록 정리한다."""
    columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_destination',
    )
    if 'description' not in columns:
        return

    connection.execute(
        'ALTER TABLE fp_dispatch_destination DROP COLUMN description'
    )
    changes.append('fp_dispatch_destination.description 컬럼 제거')


def _decode_profile_path_rules(value: Any, source: str) -> list[dict[str, str]]:
    """마이그레이션 대상 JSON 경로 규칙을 검증해 목록으로 반환한다."""
    try:
        rules = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f'{source}의 경로 치환 규칙 JSON이 손상되었습니다.') from exc
    if rules is None:
        return []
    if not isinstance(rules, list) or len(rules) > 100:
        raise RuntimeError(f'{source}의 경로 치환 규칙 형식이 올바르지 않습니다.')

    normalized_rules = []
    for rule in rules:
        if (
            not isinstance(rule, dict)
            or not isinstance(rule.get('from', ''), str)
            or not isinstance(rule.get('to', ''), str)
        ):
            raise RuntimeError(  # noqa: TRY004 - 손상된 저장 설정은 마이그레이션 오류로 전달한다.
                f'{source}의 경로 치환 규칙 형식이 올바르지 않습니다.'
            )
        source_path = rule.get('from', '').strip()
        target_path = rule.get('to', '').strip()
        if not source_path:
            raise RuntimeError(f'{source}의 경로 치환 원본이 비어 있습니다.')
        for path_value in (source_path, target_path):
            normalized_path = path_value.replace('\\', '/')
            drive, tail = ntpath.splitdrive(path_value)
            if (
                any(ord(char) < 32 or ord(char) == 127 for char in path_value)
                or any(part in ('.', '..') for part in normalized_path.split('/'))
            ):
                raise RuntimeError(f'{source}의 경로 치환 규칙에 안전하지 않은 경로가 있습니다.')
            if (
                drive
                and not drive.startswith(('\\\\', '//'))
                and not tail.startswith(('/', '\\'))
            ):
                raise RuntimeError(
                    f'{source}의 경로 치환 규칙에 드라이브 기준점이 없는 경로가 있습니다.'
                )
        source_drive, source_tail = ntpath.splitdrive(source_path)
        source_normalized = source_path.replace('\\', '/').rstrip('/')
        is_windows_drive_root = (
            bool(source_drive)
            and not source_drive.startswith(('\\\\', '//'))
            and not source_tail.strip('/\\')
        )
        if not source_normalized or is_windows_drive_root:
            raise RuntimeError(f'{source}의 경로 치환 원본을 루트 경로로 지정할 수 없습니다.')
        normalized_rules.append({
            'from': source_path,
            'to': target_path,
        })
    return normalized_rules


def _reset_fp_v7_dispatch_configuration(
    connection: sqlite3.Connection,
    changes: list[str],
) -> None:
    """기존 그룹·동작 설정을 비우고 v7 프로필 기반 스키마를 준비한다."""
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }

    if 'fp_destination' in tables:
        if 'fp_dispatch_destination' in tables:
            existing_count = connection.execute(
                'SELECT COUNT(*) FROM fp_dispatch_destination'
            ).fetchone()[0]
            if existing_count:
                raise RuntimeError(
                    'fp_destination과 fp_dispatch_destination에 모두 데이터가 있습니다. '
                    '자동 병합하지 않고 마이그레이션을 중단합니다.'
                )
            connection.execute('DROP TABLE fp_dispatch_destination')
        connection.execute(
            'ALTER TABLE fp_destination RENAME TO fp_dispatch_destination'
        )
        tables.remove('fp_destination')
        tables.add('fp_dispatch_destination')
        changes.append('Destination 테이블 이름 정규화')

    required_tables = {'fp_dispatch_group', 'fp_dispatch_destination'}
    missing_tables = required_tables - tables
    if missing_tables:
        raise RuntimeError(
            '기존 Dispatch 설정 테이블이 없습니다: '
            + ', '.join(sorted(missing_tables))
        )

    destination_columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_destination',
    )
    legacy_columns = _FP_LEGACY_DESTINATION_COLUMNS
    normalized = (
        'fp_dispatch_server_profile' in tables
        and {'profile_id', 'buffer'}.issubset(destination_columns)
        and not (legacy_columns & destination_columns)
    )
    required_destination_columns = {
        'id', 'group_id', 'name', 'enabled', 'created_time', 'updated_time',
        'sort_order', 'timeout', 'rate_limit_count', 'rate_limit_period',
    }
    if normalized:
        required_destination_columns.update({'profile_id', 'buffer'})
    else:
        required_destination_columns.update(legacy_columns)
    missing_columns = required_destination_columns - destination_columns
    if missing_columns:
        raise RuntimeError(
            '기존 Destination 스키마가 예상과 다릅니다: '
            + ', '.join(sorted(missing_columns))
        )

    group_columns = _get_sqlite_table_columns(connection, 'fp_dispatch_group')
    required_group_columns = {
        'id', 'created_time', 'updated_time', 'enabled',
        'name', 'description', 'conditions',
    }
    missing_group_columns = required_group_columns - group_columns
    if missing_group_columns:
        raise RuntimeError(
            '기존 그룹 스키마가 예상과 다릅니다: '
            + ', '.join(sorted(missing_group_columns))
        )

    last_destination_id = int(connection.execute(
        'SELECT COALESCE(MAX(id), 0) FROM fp_dispatch_destination'
    ).fetchone()[0])
    last_group_id = int(connection.execute(
        'SELECT COALESCE(MAX(id), 0) FROM fp_dispatch_group'
    ).fetchone()[0])

    if 'fp_dispatch_log' in tables:
        last_logged_destination_id = connection.execute(
            'SELECT COALESCE(MAX(destination_id), 0) '
            'FROM fp_dispatch_log'
        ).fetchone()[0]
        last_destination_id = max(
            last_destination_id, int(last_logged_destination_id or 0),
        )

    if 'fp_dispatch_job' in tables:
        job_rows = connection.execute(
            'SELECT group_id, destination_ids, start_destination_id, '
            'current_destination_id FROM fp_dispatch_job'
        ).fetchall()
        for job_row in job_rows:
            last_group_id = max(last_group_id, int(job_row[0] or 0))
            for destination_id in (
                job_row[2], job_row[3],
            ):
                last_destination_id = max(
                    last_destination_id, int(destination_id or 0),
                )
            raw_destination_ids = job_row[1]
            if raw_destination_ids in (None, ''):
                continue
            try:
                job_destination_ids = (
                    json.loads(raw_destination_ids)
                    if isinstance(raw_destination_ids, str)
                    else raw_destination_ids
                )
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    '과거 작업의 Destination ID 스냅샷 JSON이 손상되었습니다.'
                ) from exc
            if not isinstance(job_destination_ids, list):
                raise RuntimeError(  # noqa: TRY004 - 저장된 이력 손상은 마이그레이션 오류다.
                    '과거 작업의 Destination ID 스냅샷은 JSON 배열이어야 합니다.'
                )
            try:
                if job_destination_ids:
                    last_destination_id = max(
                        last_destination_id,
                        *(int(item) for item in job_destination_ids),
                    )
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    '과거 작업의 Destination ID 스냅샷에 잘못된 값이 있습니다.'
                ) from exc

    connection.execute(
        '''
        CREATE TABLE IF NOT EXISTS fp_dispatch_server_profile (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_time DATETIME,
            updated_time DATETIME,
            name VARCHAR(120) NOT NULL,
            description VARCHAR(500) DEFAULT '',
            preset_key VARCHAR(64) NOT NULL,
            server_config JSON DEFAULT '{}',
            method VARCHAR(16) DEFAULT 'POST',
            url_template VARCHAR(2048) DEFAULT '',
            headers_template TEXT DEFAULT '',
            params_template TEXT DEFAULT '',
            body_type VARCHAR(16) DEFAULT 'none',
            body_template TEXT DEFAULT '',
            path_rules JSON NOT NULL DEFAULT '[]',
            verify_ssl BOOLEAN DEFAULT 1
        )
        '''
    )

    connection.execute(
        'CREATE TABLE fp_dispatch_destination_new ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, '
        'created_time DATETIME, updated_time DATETIME, enabled BOOLEAN, '
        'group_id INTEGER NOT NULL, '
        'profile_id INTEGER NOT NULL REFERENCES '
        'fp_dispatch_server_profile(id) ON DELETE RESTRICT, '
        'sort_order INTEGER, operation VARCHAR(64) NOT NULL DEFAULT \'send\', '
        'name VARCHAR(120) NOT NULL, timeout INTEGER DEFAULT 0, '
        'buffer JSON NOT NULL DEFAULT '
        '\'{"strategy":"batch","interval":0}\', '
        'rate_limit_count INTEGER DEFAULT 0, rate_limit_period INTEGER DEFAULT 1)'
    )
    connection.execute('DROP TABLE fp_dispatch_destination')
    connection.execute(
        'ALTER TABLE fp_dispatch_destination_new '
        'RENAME TO fp_dispatch_destination'
    )
    _set_sqlite_autoincrement_sequence(
        connection, 'fp_dispatch_destination', last_destination_id,
    )

    connection.execute(
        'CREATE TABLE fp_dispatch_group_new ('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, '
        'created_time DATETIME, updated_time DATETIME, enabled BOOLEAN, '
        'name VARCHAR(120), description VARCHAR(500) DEFAULT \'\', '
        'conditions JSON)'
    )
    connection.execute('DROP TABLE fp_dispatch_group')
    connection.execute(
        'ALTER TABLE fp_dispatch_group_new RENAME TO fp_dispatch_group'
    )
    _set_sqlite_autoincrement_sequence(
        connection, 'fp_dispatch_group', last_group_id,
    )

    if 'fp_dispatch_server_profile' in tables:
        connection.execute('DELETE FROM fp_dispatch_server_profile')

    connection.execute(
        'CREATE INDEX IF NOT EXISTS ix_fp_dispatch_destination_group_id '
        'ON fp_dispatch_destination (group_id)'
    )
    connection.execute(
        'CREATE INDEX IF NOT EXISTS ix_fp_dispatch_destination_profile_id '
        'ON fp_dispatch_destination (profile_id)'
    )

    cancelled_jobs = 0
    if 'fp_dispatch_job' in tables:
        cancellation_reason = (
            '서버 프로필과 그룹 설정이 초기화되어 기존 대기 작업을 취소했습니다.'
        )
        if 'fp_item' in tables:
            item_columns = _get_sqlite_table_columns(connection, 'fp_item')
            retry_assignments = []
            if 'dispatch_retry_count' in item_columns:
                retry_assignments.append('dispatch_retry_count = 0')
            if 'dispatch_retry_at' in item_columns:
                retry_assignments.append('dispatch_retry_at = NULL')
            assignments = [
                (
                    "dispatch_status = CASE WHEN dispatch_status = 'PENDING' "
                    "THEN 'ENQUEUED' ELSE dispatch_status END"
                ),
                *retry_assignments,
            ]
            connection.execute(
                'UPDATE fp_item SET '
                + ', '.join(assignments)
                + ' WHERE id IN ('
                'SELECT DISTINCT fp_item_id FROM fp_dispatch_job '
                "WHERE status IN ('PENDING', 'RUNNING') "
                'AND fp_item_id IS NOT NULL)'
            )

        now = datetime.now().isoformat(sep=' ', timespec='seconds')
        cursor = connection.execute(
            '''
            UPDATE fp_dispatch_job
            SET status = 'FAILED',
                updated_time = ?,
                completed_time = ?,
                lease_until = NULL,
                worker_id = NULL,
                execution_stage = 'FAILED',
                current_destination_id = CASE
                    WHEN execution_stage IN (
                        'REQUESTING', 'DISCORD_QUEUE_RUNNING'
                    )
                    THEN current_destination_id
                    ELSE NULL
                END,
                action_attempts = CASE
                    WHEN execution_stage IN (
                        'REQUESTING', 'DISCORD_QUEUE_RUNNING'
                    )
                    THEN action_attempts
                    ELSE 0
                END,
                last_error = CASE
                    WHEN COALESCE(last_error, '') = '' THEN ?
                    ELSE last_error || char(10) || ?
                END
            WHERE status IN ('PENDING', 'RUNNING')
            ''',
            (now, now, cancellation_reason, cancellation_reason),
        )
        cancelled_jobs = cursor.rowcount

    changes.append('기존 서버 프로필·그룹·동작 설정 초기화')
    changes.append(
        'Destination 스키마를 프로필 참조 구조로 재구성 '
        '(새 프로필은 생성하지 않음)'
    )
    connection.execute(
        '''
        CREATE TABLE IF NOT EXISTS fp_dispatch_schema_meta (
            key VARCHAR(64) PRIMARY KEY,
            value VARCHAR(255) NOT NULL
        )
        '''
    )
    connection.execute(
        'INSERT OR REPLACE INTO fp_dispatch_schema_meta (key, value) VALUES (?, ?)',
        (_FP_V7_SCHEMA_MARKER, '1'),
    )

    changes.append('기존 서버 프로필·그룹·동작 설정 초기화 완료 표식 저장')
    changes.append('과거 Dispatch 로그 및 작업 이력 보존')
    if cancelled_jobs:
        changes.append(
            f'기존 대기·실행 중 작업 실패 종료: {cancelled_jobs}건'
        )


def _add_fp_v6_retry_columns(
    connection: sqlite3.Connection,
    changes: list[str],
) -> None:
    """FP 이벤트 테이블에 Dispatch 접수 재시도 상태와 인덱스를 추가한다."""
    columns = _get_sqlite_table_columns(connection, 'fp_item')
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


def migrate_fp_v5_to_v6(db_file: str | Path) -> list[str]:
    """FP v5에 접수 재시도 상태 컬럼과 인덱스를 추가해 v6으로 전환한다."""
    db_path = Path(db_file)
    if not db_path.is_file():
        raise FileNotFoundError(f'GDS Tool DB를 찾을 수 없습니다: {db_path}')

    connection = sqlite3.connect(db_path, timeout=30)
    try:
        connection.execute('PRAGMA busy_timeout=30000')
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if 'fp_item' not in tables:
            raise RuntimeError('마이그레이션 대상 테이블 fp_item이 없습니다.')

        item_columns = _get_sqlite_table_columns(connection, 'fp_item')
        retry_columns_ready = {
            'dispatch_retry_count', 'dispatch_retry_at',
            'dispatch_failure_logged',
        }.issubset(item_columns)
        retry_index_ready = connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'index' AND name = ?",
            ('ix_fp_item_dispatch_retry_at',),
        ).fetchone() is not None
        if retry_columns_ready and retry_index_ready:
            return []

        backup_path, backup_created = _create_migration_backup(
            connection, db_path, 'before_dispatch_v6_migration',
        )
        backup_action = '생성' if backup_created else '재사용'
        changes = [f'마이그레이션 전 백업 {backup_action}: {backup_path}']
        try:
            connection.execute('BEGIN IMMEDIATE')
            _add_fp_v6_retry_columns(connection, changes)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        return changes
    finally:
        connection.close()


def _ensure_fp_v7_dispatch_buffer_state(
    connection: sqlite3.Connection,
    changes: list[str],
) -> None:
    """실행 순서별 Batch·Debounce 기준 시각을 보존할 작업 컬럼을 추가한다."""
    columns = _get_sqlite_table_columns(connection, 'fp_dispatch_job')
    if 'buffer_state' in columns:
        return

    connection.execute(
        "ALTER TABLE fp_dispatch_job ADD COLUMN "
        "buffer_state JSON NOT NULL DEFAULT '{}'"
    )
    changes.append('컬럼 추가: fp_dispatch_job.buffer_state')


def _inspect_fp_v7_migration_state(
    connection: sqlite3.Connection,
) -> dict[str, Any]:
    """v7 마이그레이션 분기 판단에 필요한 테이블·컬럼 상태를 수집한다."""
    tables = {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if 'fp_dispatch_destination' not in tables and 'fp_destination' not in tables:
        raise RuntimeError('마이그레이션 대상 Destination 테이블이 없습니다.')

    destination_table = (
        'fp_dispatch_destination'
        if 'fp_dispatch_destination' in tables else 'fp_destination'
    )
    destination_columns = _get_sqlite_table_columns(
        connection, destination_table,
    )
    profile_columns = (
        _get_sqlite_table_columns(connection, 'fp_dispatch_server_profile')
        if 'fp_dispatch_server_profile' in tables else set()
    )
    job_columns = (
        _get_sqlite_table_columns(connection, 'fp_dispatch_job')
        if 'fp_dispatch_job' in tables else set()
    )

    return {
        'tables': tables,
        'destination_columns': destination_columns,
        'profile_columns': profile_columns,
        'job_columns': job_columns,
        'configuration_reset': (
            'fp_dispatch_destination' in tables
            and _is_fp_v7_configuration_reset(
                connection, tables, 'fp_dispatch_destination',
            )
        ),
        'preset_key_index_valid': (
            'fp_dispatch_server_profile' in tables
            and _has_valid_sqlite_index(
                connection,
                'ix_fp_dispatch_server_profile_preset_key',
                'fp_dispatch_server_profile',
                ('preset_key',),
            )
        ),
        'normalized_configuration': _has_normalized_fp_v7_configuration(
            connection, tables,
        ),
    }


def _initialize_pristine_fp_v7_schema_marker(
    connection: sqlite3.Connection,
) -> bool:
    """신규 설치의 빈 프로필 기반 스키마에 v7 초기화 표식을 만든다."""
    tables = {
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    required_tables = {
        'fp_dispatch_group', 'fp_dispatch_server_profile',
        'fp_dispatch_destination', 'fp_dispatch_job', 'fp_dispatch_log',
        'fp_item',
    }
    if (
        not required_tables.issubset(tables)
        or 'fp_dispatch_schema_meta' in tables
        or 'fp_destination' in tables
    ):
        return False

    # 신규 설치는 ORM이 만든 프로필·그룹·동작·작업·로그 테이블이 모두 비어 있다.
    # 기존 DB의 불완전한 마이그레이션이나 사용자 데이터는 자동 복구하지 않는다.
    for table_name in required_tables:
        quoted_name = table_name.replace('"', '""')
        if connection.execute(
            f'SELECT 1 FROM "{quoted_name}" LIMIT 1'
        ).fetchone() is not None:
            return False

    profile_columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_server_profile',
    )
    destination_columns = _get_sqlite_table_columns(
        connection, 'fp_dispatch_destination',
    )
    if not (
        {'preset_key', 'path_rules'}.issubset(profile_columns)
        and {'profile_id', 'buffer', 'operation'}.issubset(destination_columns)
        and 'server_type' not in profile_columns
    ):
        return False

    connection.execute(
        'CREATE TABLE fp_dispatch_schema_meta ('
        'key VARCHAR(64) PRIMARY KEY, value VARCHAR(255) NOT NULL)'
    )
    connection.execute(
        'INSERT INTO fp_dispatch_schema_meta (key, value) VALUES (?, ?)',
        (_FP_V7_SCHEMA_MARKER, '1'),
    )
    return True


def _restore_fp_v7_configuration_marker(
    connection: sqlite3.Connection,
    db_path: Path,
    state: dict[str, Any],
    changes: list[str],
) -> bool:
    """완성된 v7 설정의 누락 표식을 백업 후 복구하고 선행 백업 여부를 반환한다."""
    if state['configuration_reset']:
        return False

    if state['normalized_configuration']:
        backup_path, backup_created = _create_migration_backup(
            connection, db_path, 'before_dispatch_v7_migration',
        )
        backup_action = '생성' if backup_created else '재사용'
        changes.append(
            f'v7 표식 복구 전 백업 {backup_action}: {backup_path}'
        )
        connection.execute(
            'INSERT OR REPLACE INTO fp_dispatch_schema_meta (key, value) '
            'VALUES (?, ?)',
            (_FP_V7_SCHEMA_MARKER, '1'),
        )
        state['configuration_reset'] = True
        changes.append('완료된 v7 프로필 설정을 확인해 초기화 표식을 복구')
        return True

    if (
        'fp_dispatch_server_profile' in state['tables']
        and (
            {'preset_key', 'path_rules'} & state['profile_columns']
            or 'profile_id' in state['destination_columns']
        )
    ):
        raise RuntimeError(
            'v7 초기화 표식이 없고 프로필 기반 설정 스키마도 완전하지 않습니다. '
            '설정을 자동 초기화하지 않고 수동 복구가 필요합니다.'
        )

    return False


def _is_fp_v7_migration_complete(state: dict[str, Any]) -> bool:
    """현재 DB가 v7 필수 구조를 모두 갖춰 추가 변경이 필요 없는지 판정한다."""
    destination_columns = state['destination_columns']
    profile_columns = state['profile_columns']
    job_columns = state['job_columns']
    legacy_columns = _FP_LEGACY_DESTINATION_COLUMNS
    return (
        'fp_destination' not in state['tables']
        and 'fp_dispatch_server_profile' in state['tables']
        and {'profile_id', 'buffer', 'operation'}.issubset(destination_columns)
        and 'preset_key' in profile_columns
        and 'server_type' not in profile_columns
        and 'path_rules' in profile_columns
        and state['preset_key_index_valid']
        and 'path_rules' not in destination_columns
        and 'description' not in destination_columns
        and not (legacy_columns & destination_columns)
        and state['configuration_reset']
        and {'destination_orders', 'buffer_state'}.issubset(job_columns)
    )


def _apply_fp_v7_migration_steps(
    connection: sqlite3.Connection,
    db_path: Path,
    state: dict[str, Any],
    changes: list[str],
    backup_ready: bool,
) -> None:
    """v7 스키마 변경을 기존 순서대로 적용하고 표식·참조 무결성을 확인한다."""
    profile_columns = state['profile_columns']
    configuration_reset = state['configuration_reset']

    if configuration_reset and (
        'server_type' in profile_columns
        and 'preset_key' not in profile_columns
    ):
        preset_key_backup, preset_key_backup_created = _create_migration_backup(
            connection, db_path, 'before_dispatch_v7_preset_key_migration',
        )
        backup_action = '생성' if preset_key_backup_created else '재사용'
        changes.append(
            f'preset_key 컬럼 변경 전 백업 {backup_action}: {preset_key_backup}'
        )

    if not backup_ready:
        backup_path, backup_created = _create_migration_backup(
            connection, db_path, 'before_dispatch_v7_migration',
        )
        backup_action = '생성' if backup_created else '재사용'
        changes.append(f'v7 마이그레이션 전 백업 {backup_action}: {backup_path}')

    if not configuration_reset:
        _reset_fp_v7_dispatch_configuration(connection, changes)
    _ensure_fp_v7_destination_order_snapshot(connection, changes)
    _ensure_fp_v7_destination_operation(connection, changes)
    _ensure_fp_v7_profile_preset_key(connection, changes)
    _ensure_fp_v7_profile_path_rules(connection, changes)
    _ensure_fp_v7_destination_description_removed(connection, changes)
    _ensure_fp_v7_dispatch_buffer_state(connection, changes)
    connection.execute(
        'INSERT OR REPLACE INTO fp_dispatch_schema_meta (key, value) '
        'VALUES (?, ?)',
        (_FP_V7_SCHEMA_MARKER, '1'),
    )

    violations = connection.execute('PRAGMA foreign_key_check').fetchall()
    if violations:
        raise RuntimeError(
            f'v7 Dispatch 참조 무결성 검사에 실패했습니다: {violations[:10]}'
        )


def migrate_fp_v6_to_v7(db_file: str | Path) -> list[str]:
    """기존 v6 DB를 프로필 기반 Dispatch와 실행 순서 스냅샷을 포함한 v7로 전환한다."""
    db_path = Path(db_file)
    if not db_path.is_file():
        raise FileNotFoundError(f'GDS Tool DB를 찾을 수 없습니다: {db_path}')

    connection = sqlite3.connect(db_path, timeout=30)
    try:
        connection.execute('PRAGMA busy_timeout=30000')
        connection.execute('BEGIN IMMEDIATE')
        changes = []
        if _initialize_pristine_fp_v7_schema_marker(connection):
            changes.append('신규 설치의 빈 프로필 기반 스키마 초기화 표식 생성')
        state = _inspect_fp_v7_migration_state(connection)
        backup_ready = _restore_fp_v7_configuration_marker(
            connection, db_path, state, changes,
        )
        if _is_fp_v7_migration_complete(state):
            connection.commit()
            return changes

        _apply_fp_v7_migration_steps(
            connection, db_path, state, changes, backup_ready,
        )
        connection.commit()
        return changes
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def validate_fp_v7_schema(db_file: str | Path) -> None:
    """v7 ORM이 요구하는 Dispatch 스키마·버퍼 상태·참조 무결성을 확인한다."""
    db_path = Path(db_file)
    if not db_path.is_file():
        raise FileNotFoundError(f'GDS Tool DB 파일을 찾을 수 없습니다: {db_path}')

    required_columns = {
        'fp_dispatch_server_profile': {
            'id', 'created_time', 'updated_time', 'name', 'description', 'preset_key', 'server_config',
            'method', 'url_template', 'headers_template', 'params_template',
            'body_type', 'body_template', 'path_rules', 'verify_ssl',
        },
        'fp_dispatch_destination': {
            'id', 'created_time', 'updated_time', 'enabled', 'group_id', 'profile_id', 'sort_order', 'operation', 'name',
            'timeout', 'buffer',
            'rate_limit_count', 'rate_limit_period',
        },
        'fp_dispatch_group': {
            'id', 'created_time', 'updated_time', 'enabled', 'name',
            'description', 'conditions',
        },
        'fp_dispatch_log': {
            'id', 'created_time', 'fp_item_id', 'job_id', 'context_data',
            'destination_id', 'destination_name', 'status', 'status_code',
            'request_method', 'request_url', 'request_headers', 'request_body',
            'response_data', 'error_message', 'elapsed_ms',
        },
        'fp_dispatch_schema_meta': {
            'key', 'value',
        },
        'fp_dispatch_job': {
            'id', 'dedupe_key', 'created_time', 'updated_time',
            'available_time', 'started_time', 'completed_time', 'lease_until',
            'status', 'group_id', 'fp_item_id', 'item_data', 'raw_data',
            'destination_ids', 'destination_orders', 'buffer_state',
            'start_destination_id', 'current_destination_id',
            'execution_stage', 'action_attempts', 'force', 'attempt_count',
            'worker_id', 'last_error',
        },
        'fp_item': {
            'id', 'created_time', 'mode', 'data', 'status', 'gds_path',
            'local_path', 'scan_mode', 'dispatch_status',
            'dispatch_retry_count', 'dispatch_retry_at',
            'dispatch_failure_logged',
        },
    }
    legacy_destination_columns = _FP_LEGACY_DESTINATION_COLUMNS

    connection = _connect_sqlite_readonly(db_path)
    try:
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        missing_tables = set(required_columns) - tables
        if missing_tables:
            raise RuntimeError(
                'v7 필수 테이블이 없습니다: ' + ', '.join(sorted(missing_tables))
            )

        table_columns = {}
        for table_name, expected_columns in required_columns.items():
            table_columns[table_name] = {
                row[1]: row for row in connection.execute(
                    f'PRAGMA table_info("{table_name}")'
                )
            }
            missing_columns = expected_columns - set(table_columns[table_name])
            if missing_columns:
                raise RuntimeError(
                    f'{table_name} v7 필수 컬럼이 없습니다: '
                    + ', '.join(sorted(missing_columns))
                )

        destination_order_rows = connection.execute(
            'SELECT id, destination_ids, destination_orders, buffer_state '
            'FROM fp_dispatch_job'
        ).fetchall()
        for job_id, raw_ids, raw_orders, raw_buffer_state in destination_order_rows:
            try:
                destination_ids = json.loads(raw_ids) if isinstance(raw_ids, str) else raw_ids
                destination_orders = json.loads(raw_orders) if isinstance(raw_orders, str) else raw_orders
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    f'작업 {job_id}의 Destination 실행 순서 JSON이 손상되었습니다.'
                ) from exc
            if (
                not isinstance(destination_ids, list)
                or any(
                    type(destination_id) is not int or destination_id <= 0
                    for destination_id in destination_ids
                )
                or len(destination_ids) != len(set(destination_ids))
                or not isinstance(destination_orders, dict)
            ):
                raise RuntimeError(
                    f'작업 {job_id}의 Destination 실행 순서 스냅샷 형식이 올바르지 않습니다.'
                )
            if set(destination_orders) != {str(item) for item in destination_ids}:
                raise RuntimeError(
                    f'작업 {job_id}의 Destination 실행 순서 ID가 일치하지 않습니다.'
                )
            if any(
                not str(destination_id).isdigit()
                or int(destination_id) not in destination_ids
                or isinstance(order, bool)
                or not isinstance(order, int)
                or order < 0
                for destination_id, order in destination_orders.items()
            ):
                raise RuntimeError(
                    f'작업 {job_id}의 Destination 실행 순서 값이 올바르지 않습니다.'
                )
            try:
                buffer_state = (
                    json.loads(raw_buffer_state)
                    if isinstance(raw_buffer_state, str)
                    else raw_buffer_state
                )
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    f'작업 {job_id}의 버퍼 상태 JSON이 손상되었습니다.'
                ) from exc
            if not isinstance(buffer_state, dict):
                raise RuntimeError(  # noqa: TRY004 - 저장된 버퍼 상태 손상은 마이그레이션 오류다.
                    f'작업 {job_id}의 버퍼 상태는 JSON 객체여야 합니다.'
                )
            for order, stage_state in buffer_state.items():
                if not str(order).isdigit() or not isinstance(stage_state, dict):
                    raise RuntimeError(
                        f'작업 {job_id}의 실행 순서별 버퍼 상태가 올바르지 않습니다.'
                    )
                if not {'batch_started', 'debounce_updated'}.issubset(stage_state):
                    raise RuntimeError(
                        f'작업 {job_id}의 버퍼 기준 시각이 누락되었습니다.'
                    )
                try:
                    datetime.fromisoformat(stage_state['batch_started'])
                    datetime.fromisoformat(stage_state['debounce_updated'])
                except (TypeError, ValueError) as exc:
                    raise RuntimeError(
                        f'작업 {job_id}의 버퍼 기준 시각 형식이 올바르지 않습니다.'
                    ) from exc

        if table_columns['fp_dispatch_job']['buffer_state'][3] != 1:
            raise RuntimeError(
                'fp_dispatch_job.buffer_state가 NOT NULL이 아닙니다.'
            )

        profile_columns = table_columns['fp_dispatch_server_profile']
        if 'server_type' in profile_columns:
            raise RuntimeError(
                'fp_dispatch_server_profile.server_type가 남아 있습니다. '
                'preset_key 컬럼 마이그레이션을 완료해야 합니다.'
            )
        if not _has_valid_sqlite_index(
            connection, 'ix_fp_dispatch_server_profile_preset_key',
            'fp_dispatch_server_profile', ('preset_key',),
        ):
            raise RuntimeError(
                'fp_dispatch_server_profile.preset_key 인덱스가 없거나 컬럼 구성이 올바르지 않습니다.'
            )
        if profile_columns['path_rules'][3] != 1:
            raise RuntimeError(
                'fp_dispatch_server_profile.path_rules가 NOT NULL이 아닙니다.'
            )
        profile_path_rows = connection.execute(
            'SELECT id, path_rules FROM fp_dispatch_server_profile'
        ).fetchall()
        for profile_id, path_rules in profile_path_rows:
            _decode_profile_path_rules(
                path_rules, f'서버 프로필 {profile_id}',
            )

        destination_columns = table_columns['fp_dispatch_destination']
        if 'path_rules' in destination_columns:
            raise RuntimeError(
                'fp_dispatch_destination.path_rules가 남아 있습니다. '
                '프로필 경로 규칙 마이그레이션을 완료해야 합니다.'
            )
        if 'description' in destination_columns:
            raise RuntimeError(
                'fp_dispatch_destination.description이 남아 있습니다. '
                '실행 동작 설명 컬럼 마이그레이션을 완료해야 합니다.'
            )
        if destination_columns['profile_id'][3] != 1:
            raise RuntimeError(
                'fp_dispatch_destination.profile_id가 NOT NULL이 아닙니다.'
            )
        if destination_columns['buffer'][3] != 1:
            raise RuntimeError(
                'fp_dispatch_destination.buffer가 NOT NULL이 아닙니다.'
            )
        if destination_columns['operation'][3] != 1:
            raise RuntimeError(
                'fp_dispatch_destination.operation이 NOT NULL이 아닙니다.'
            )
        remaining_legacy_columns = legacy_destination_columns & set(destination_columns)
        if remaining_legacy_columns:
            raise RuntimeError(
                'v7 Destination에 이전 서버 설정 컬럼이 남아 있습니다: '
                + ', '.join(sorted(remaining_legacy_columns))
            )

        profile_foreign_key = any(
            row[2] == 'fp_dispatch_server_profile'
            and row[3] == 'profile_id'
            and row[4] == 'id'
            and str(row[6]).upper() == 'RESTRICT'
            for row in connection.execute(
                'PRAGMA foreign_key_list("fp_dispatch_destination")'
            )
        )
        if not profile_foreign_key:
            raise RuntimeError(
                'Destination.profile_id의 서버 프로필 RESTRICT 외래 키가 없습니다.'
            )

        missing_profiles = connection.execute(
            'SELECT destination.id '
            'FROM fp_dispatch_destination AS destination '
            'LEFT JOIN fp_dispatch_server_profile AS profile '
            'ON profile.id = destination.profile_id '
            'WHERE profile.id IS NULL LIMIT 1'
        ).fetchone()
        if missing_profiles is not None:
            raise RuntimeError(
                '존재하지 않는 서버 프로필을 참조하는 Destination이 있습니다: '
                f'id={missing_profiles[0]}'
            )

        foreign_key_errors = connection.execute('PRAGMA foreign_key_check').fetchall()
        if foreign_key_errors:
            raise RuntimeError(
                f'DB 외래 키 무결성 검사에 실패했습니다: {foreign_key_errors[:10]}'
            )
    finally:
        connection.close()


def _ensure_fp_v8_history_query_indexes(
    connection: sqlite3.Connection,
    changes: list[str],
) -> None:
    """실행 이력 필터와 최신 로그 조회에 필요한 v8 복합 인덱스를 보장한다."""
    for index_name, (table_name, expected_columns) in _FP_V8_HISTORY_INDEXES.items():
        table_columns = _get_sqlite_table_columns(connection, table_name)
        missing_columns = set(expected_columns) - table_columns
        if missing_columns:
            raise RuntimeError(
                f'{table_name} 실행 이력 인덱스 필수 컬럼이 없습니다: '
                + ', '.join(sorted(missing_columns))
            )

        if _has_valid_sqlite_index(
            connection, index_name, table_name, expected_columns,
        ):
            continue

        existing = connection.execute(
            'SELECT type FROM sqlite_master WHERE name = ?',
            (index_name,),
        ).fetchone()
        if existing is not None:
            if existing[0] != 'index':
                raise RuntimeError(
                    f'v8 인덱스 이름이 다른 DB 객체와 충돌합니다: {index_name}'
                )
            connection.execute(f'DROP INDEX "{index_name}"')
            changes.append(f'잘못된 인덱스 재생성: {index_name}')

        columns_sql = ', '.join(f'"{column}"' for column in expected_columns)
        connection.execute(
            f'CREATE INDEX "{index_name}" ON "{table_name}" ({columns_sql})'
        )
        changes.append(f'v8 실행 이력 조회 인덱스 생성: {index_name}')


def _fp_v8_history_query_indexes_need_update(
    connection: sqlite3.Connection,
) -> bool:
    """v8 실행 이력 인덱스가 누락되거나 정의가 다른지 확인한다."""
    return any(
        not _has_valid_sqlite_index(
            connection, index_name, table_name, expected_columns,
        )
        for index_name, (table_name, expected_columns) in _FP_V8_HISTORY_INDEXES.items()
    )


def migrate_fp_v7_to_v8(db_file: str | Path) -> list[str]:
    """v7 실행 이력 조회용 복합 인덱스를 추가해 v8로 전환한다."""
    db_path = Path(db_file)
    if not db_path.is_file():
        raise FileNotFoundError(f'GDS Tool DB 파일을 찾을 수 없습니다: {db_path}')

    connection = sqlite3.connect(db_path, timeout=30)
    try:
        connection.execute('PRAGMA busy_timeout=30000')
        connection.execute('BEGIN IMMEDIATE')
        # 쓰기 잠금을 먼저 확보해 스키마 검증과 인덱스 생성 사이의 경쟁 변경을 막는다.
        validate_fp_v7_schema(db_path)
        changes = []
        if _fp_v8_history_query_indexes_need_update(connection):
            backup_path, backup_created = _create_migration_backup(
                connection, db_path, 'before_dispatch_v8_migration',
            )
            backup_action = '생성' if backup_created else '재사용'
            changes.append(f'v8 마이그레이션 전 백업 {backup_action}: {backup_path}')
            _ensure_fp_v8_history_query_indexes(connection, changes)
        connection.commit()
        return changes
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def validate_fp_v8_schema(
    db_file: str | Path,
    *,
    validate_base_schema: bool = True,
) -> None:
    """v7 스키마 검증에 더해 v8 실행 이력 조회 인덱스를 확인한다."""
    db_path = Path(db_file)
    if validate_base_schema:
        validate_fp_v7_schema(db_path)

    connection = _connect_sqlite_readonly(db_path)
    try:
        for index_name, (table_name, expected_columns) in _FP_V8_HISTORY_INDEXES.items():
            if not _has_valid_sqlite_index(
                connection, index_name, table_name, expected_columns,
            ):
                raise RuntimeError(
                    f'{index_name} v8 실행 이력 조회 인덱스가 없거나 구성이 올바르지 않습니다.'
                )
    finally:
        connection.close()


def vacuum_and_check_fp_database(db_file: str | Path) -> None:
    """VACUUM을 수행하고 SQLite 전체 무결성을 확인한다."""
    db_path = Path(db_file)
    if not db_path.is_file():
        raise FileNotFoundError(f'GDS Tool DB 파일을 찾을 수 없습니다: {db_path}')

    connection = sqlite3.connect(db_path, timeout=30)
    try:
        connection.execute('PRAGMA busy_timeout=30000')
        connection.execute('VACUUM')
        results = connection.execute('PRAGMA integrity_check').fetchall()
        if results != [('ok',)]:
            details = '; '.join(str(row[0]) for row in results[:10])
            raise RuntimeError(f'DB 무결성 검사 실패: {details}')
    finally:
        connection.close()
