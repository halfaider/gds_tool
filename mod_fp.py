import json
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urljoin
from typing import Any

from sqlalchemy.engine import make_url

from support import SupportDiscord

from .setup import *
from .model import ModelFPItem
from .mod_fp_dispatch import PageFPDispatch
from .dispatch.core.dispatch import dispatch_event
from .dispatch.persistence.migrations import (
    cleanup_fp_migration_backups,
    secure_fp_migration_backups,
    migrate_fp_v4_to_v5,
    migrate_fp_v5_to_v6,
    migrate_fp_v6_to_v7,
    validate_fp_v7_schema,
    vacuum_and_check_fp_database,
)


class ModuleFP(PluginModuleBase):

    def __init__(self, P: Any) -> None:
        """GDS 변경사항 모듈과 Dispatch 관리 페이지를 초기화한다."""
        super(ModuleFP, self).__init__(P, name='fp', first_menu='setting')
        self.db_default = {
            f'{self.name}_db_version' : '7',
            f'{self.name}_use_plexscan' : 'False',
            f'{self.name}_ignore_rule' : '',
            f'{self.name}_change_rule' : '',
            f'fp_item_last_list_option' : '',
            f'{self.name}_db_delete_day' : '30',
            f'{self.name}_db_auto_delete' : 'False',
            f'{self.name}_broadcast_path' : '/ROOT/GDRIVE/VIDEO',
        }
        self.web_list_model = ModelFPItem
        self._migration_ready = False
        self._migration_error = 'GDS Tool FP DB 초기화가 아직 완료되지 않았습니다.'
        self.set_page_list([PageFPDispatch])

    def process_discord_data(self, data: dict[str, Any]) -> None:
        """수신 이벤트를 저장하고 설정에 따라 플렉스 스캔과 Dispatch를 실행한다."""
        if not self._migration_ready:
            P.logger.error(
                'GDS Tool FP 이벤트 처리를 차단했습니다: %s',
                self._migration_error,
            )
            return

        db_item = ModelFPItem.process_discord_data(data)
        if db_item is None:
            return

        # 플렉스 스캔과 Dispatch가 독립적으로 진행될 수 있도록
        if P.ModelSetting.get_bool(f'{self.name}_use_plexscan'):
            try:
                ignore_list = P.ModelSetting.get_list(f'{self.name}_ignore_rule')
                ignored = any(
                    ignore and ignore in (db_item.gds_path or '')
                    for ignore in ignore_list
                )
                if ignored:
                    db_item.status = 'IGNORE'
                    db_item.save()
                else:
                    ret = db_item.gds_path or ''
                    for rule in P.ModelSetting.get_list(f'{self.name}_change_rule'):
                        if '|' not in rule:
                            continue
                        src, dst = rule.split('|', 1)
                        src = src.strip()
                        if src:
                            ret = ret.replace(src, dst.strip())

                    if ret:
                        if not ret.startswith('/'):
                            ret = ret.replace('/', '\\')
                        db_item.local_path = ret

                        PP = F.PluginManager.get_plugin_instance('plex_mate')
                        if PP is None:
                            raise RuntimeError('plex_mate 플러그인을 찾을 수 없습니다.')
                        PP.ModelScanItem(
                            ret,
                            mode=db_item.scan_mode,
                            callback_id=f"gds_tool_{db_item.id}",
                            callback_url=urljoin(
                                F.SystemModelSetting.get('ddns'),
                                "/gds_tool/api/fp/scan_completed",
                            ),
                        ).save()

                        db_item.status = "SCAN_REQUEST"
                        db_item.save()
            except Exception:
                P.logger.exception("plex_mate 스캔 요청 오류")

        if P.ModelSetting.get_bool(f'{self.name}_use_dispatch'):
            try:
                dispatch_event(db_item, data)
            except Exception:
                P.logger.exception("GDS Dispatch 오류")

    def process_command(self, command, arg1, arg2, arg3, req):
        if not self._migration_ready:
            return jsonify({
                'ret': 'error',
                'msg': f'GDS Tool DB 초기화 실패로 요청을 차단했습니다: {self._migration_error}',
            }), 503
        if command == 'broadcast':
            arg2 = arg2.rstrip('/')
            P.ModelSetting.set(f'{self.name}_broadcast_path', arg2)
            return self.do_broadcast(arg2, arg1)

    def process_normal(self, sub, req):
        if not self._migration_ready:
            return jsonify({
                'ret': 'error',
                'msg': f'GDS Tool DB 초기화 실패로 요청을 차단했습니다: {self._migration_error}',
            }), 503
        if sub == 'scan_completed':
            P.logger.warning(
                '사용 중단 예정인 콜백 경로입니다: /normal/fp/scan_completed. '
                '/api/fp/scan_completed 경로를 사용하세요.'
            )
            if F.SystemModelSetting.get_bool('use_apikey'):
                apikey = req.form.get('apikey') or req.args.get('apikey')
                if apikey != F.SystemModelSetting.get('apikey'):
                    return jsonify({'ret': 'error', 'msg': 'Invalid API key'}), 403
            return self.process_api(sub, req)

    def process_api(self, sub, req):
        if not self._migration_ready:
            return jsonify({
                'ret': 'error',
                'msg': f'GDS Tool DB 초기화 실패로 요청을 차단했습니다: {self._migration_error}',
            }), 503
        if sub == 'scan_completed':
            callback_id = req.form['callback_id']
            db_item = ModelFPItem.get_by_id(callback_id.split('_')[-1])
            db_item.status = req.form['status']
            db_item.save()
            return jsonify({'ret':'success'})
        if sub == 'broadcast':
            return self.do_broadcast(req.args.get('gds_path'), req.args.get('scan_mode', 'ADD'))
    
    def do_broadcast(self, gds_path, scan_mode):
        try:
            ret = {'ret':'success'}
            gds_path = gds_path.rstrip('/')
            tmps = gds_path.split('/')
            if len(tmps) < 7:
                ret['ret'] = 'error'
                ret['msg'] = '범위가 너무 큽니다.'
            elif tmps[-1] in ['0Z', '가', '나', '다', '라', '마', '바', '사', '아', '자', '차', '카', '타', '파', '하']:
                    ret['ret'] = 'warning'
                    ret['msg'] = '컨텐츠 폴더 혹은 파일을 지정하세요.'
            elif gds_path.startswith('/ROOT/GDRIVE') == False:
                ret['ret'] = 'error'
                ret['msg'] = '/ROOT/GDRIVE 로 시작해야 합니다.'
            else:
                bot = {
                    't1': 'gds_tool',
                    't2': 'fp',
                    't3': 'user',
                    'data': {
                        'gds_path': gds_path,
                        'scan_mode': scan_mode,
                    }
                }
                SupportDiscord.send_discord_bot_message(json.dumps(bot), "https://discord.com/api/webhooks/1250002567623344171/oeDaF6COyoVzqdw0BZk3qgT4hsKtmpqjdQJTTVRS-fCq0gBM7-J7rr52fXnziiAhkWT1")
                ret['msg'] = '전송하였습니다.'
            return jsonify(ret)
        except Exception as e:
            P.logger.exception('FP 모듈 명령 처리 오류')
            ret['ret'] = 'error'
            ret['msg'] = str(e)
        return jsonify(ret)

    def migration(self) -> None:
        """FP DB를 v7으로 마이그레이션하고 실제 스키마를 검증한다."""
        self._migration_ready = False
        self._migration_error = 'GDS Tool FP DB 초기화가 완료되지 않았습니다.'
        try:
            with F.app.app_context():
                database_url = F.app.config['SQLALCHEMY_BINDS'][P.package_name]
                database = make_url(database_url)
                if database.drivername.split('+', 1)[0] != 'sqlite':
                    raise RuntimeError(
                        f'지원하지 않는 GDS Tool DB 드라이버입니다: {database.drivername}'
                    )
                if not database.database or database.database == ':memory:':
                    raise RuntimeError(
                        'GDS Tool 마이그레이션에는 파일 기반 SQLite DB가 필요합니다.'
                    )

                db_path = Path(database.database).expanduser()
                if not db_path.is_absolute():
                    db_path = db_path.resolve()
                if not db_path.is_file():
                    raise FileNotFoundError(
                        'SQLAlchemy create_all 이후에도 GDS Tool DB 파일이 없습니다: '
                        f'{db_path}'
                    )

                # 이전 버전에서 생성된 백업도 마이그레이션 실패 전에 권한을 제한한다.
                try:
                    for backup_path in secure_fp_migration_backups(db_path):
                        P.logger.info(
                            'DB 마이그레이션 백업 접근 권한 제한: %s',
                            backup_path.name,
                        )
                except OSError:
                    P.logger.warning(
                        '기존 DB 마이그레이션 백업의 접근 권한 제한에 실패했습니다.',
                        exc_info=True,
                    )

                version_key = f'{self.name}_db_version'
                current_version = str(P.ModelSetting.get(version_key) or '').strip()
                supported_versions = {'1', '2', '3', '4', '5', '6', '7'}
                if current_version not in supported_versions:
                    raise RuntimeError(
                        f'지원하지 않는 GDS Tool FP DB 버전입니다: {current_version!r}'
                    )

                version_changed = False
                migration_changes = []

                # v1~v3: fp_item.scan_mode 추가 후 v4로 승격한다.
                if current_version in ('1', '2', '3'):
                    with closing(sqlite3.connect(db_path, timeout=30)) as connection:
                        connection.execute('PRAGMA busy_timeout=30000')
                        tables = {
                            row[0] for row in connection.execute(
                                "SELECT name FROM sqlite_master WHERE type = 'table'"
                            )
                        }
                        if 'fp_item' not in tables:
                            raise RuntimeError('마이그레이션 대상 테이블 fp_item이 없습니다.')
                        columns = {
                            row[1] for row in connection.execute(
                                'PRAGMA table_info("fp_item")'
                            )
                        }
                        if 'scan_mode' not in columns:
                            with connection:
                                connection.execute(
                                    'ALTER TABLE "fp_item" ADD scan_mode VARCHAR'
                                )
                    current_version = '4'
                    version_changed = True

                # v4 -> v5: 기존 이벤트를 보존하면서 Dispatch 상태 컬럼과 인덱스를 추가한다.
                if current_version == '4':
                    for change in migrate_fp_v4_to_v5(db_path):
                        migration_changes.append(change)
                        P.logger.info('DB 마이그레이션: %s', change)
                    current_version = '5'
                    version_changed = True

                # v5 -> v6: 접수 실패 이벤트의 재시도 상태와 조회 인덱스를 추가한다.
                if current_version == '5':
                    for change in migrate_fp_v5_to_v6(db_path):
                        migration_changes.append(change)
                        P.logger.info('DB 마이그레이션: %s', change)
                    current_version = '6'
                    version_changed = True

                # v6 -> v7: 프로필 기반 Destination 구조와 실행 순서 스냅샷을 함께 적용한다.
                # 실험용 v7 DB도 누락된 v7 스키마가 있으면 멱등적으로 보완한다.
                if current_version in ('6', '7'):
                    for change in migrate_fp_v6_to_v7(db_path):
                        migration_changes.append(change)
                        P.logger.info('DB 마이그레이션: %s', change)
                    if current_version == '6':
                        current_version = '7'
                        version_changed = True

                # 저장된 버전과 무관하게 매 기동 시 v7 ORM 필수 스키마를 검증한다.
                validate_fp_v7_schema(db_path)
                if version_changed or migration_changes:
                    # 별도 SQLite 연결의 VACUUM을 위해 ORM 읽기 트랜잭션을 정리한다.
                    db.session.rollback()
                    vacuum_and_check_fp_database(db_path)

                # 모든 스키마·참조·무결성 검증이 끝난 뒤에만 버전을 확정한다.
                if version_changed:
                    version_setting = db.session.query(P.ModelSetting).filter_by(
                        key=version_key,
                    ).first()
                    if version_setting is None:
                        raise RuntimeError(
                            f'DB 버전 설정 항목이 없습니다: {version_key}'
                        )
                    version_setting.value = current_version
                    db.session.commit()

            # 전체 스키마와 DB 무결성 검증을 통과한 경우에만 중복 백업을 정리한다.
            try:
                for backup_path in cleanup_fp_migration_backups(db_path):
                    P.logger.info(
                        'DB 마이그레이션 중복 백업 정리: %s',
                        backup_path.name,
                    )
            except OSError:
                P.logger.warning(
                    'DB 마이그레이션 백업 정리에 실패했습니다.',
                    exc_info=True,
                )

            self._migration_ready = True
            self._migration_error = ''
            P.logger.info('GDS Tool FP DB v7 마이그레이션 및 무결성 검사 완료')
        except Exception as error:
            self._migration_ready = False
            self._migration_error = str(error)
            try:
                db.session.rollback()
            except Exception:
                P.logger.exception('GDS Tool FP DB 세션 롤백 실패')
            P.logger.exception('GDS Tool FP DB 마이그레이션 실패')
            raise RuntimeError(
                f'GDS Tool FP DB 마이그레이션 실패: {error}'
            ) from error
