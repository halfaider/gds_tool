import json
import sqlite3
from contextlib import closing
from urllib.parse import urljoin
from typing import Any

from support import SupportDiscord

from .setup import *
from .model import ModelFPItem
from .mod_fp_dispatch import PageFPDispatch
from .dispatch.core.dispatch import dispatch_event
from .dispatch.persistence.migrations import (
    migrate_fp_v4_to_v5,
    migrate_fp_v5_to_v6,
)


class ModuleFP(PluginModuleBase):

    def __init__(self, P: Any) -> None:
        """GDS 변경사항 모듈과 Dispatch 관리 페이지를 초기화한다."""
        super(ModuleFP, self).__init__(P, name='fp', first_menu='setting')
        self.db_default = {
            f'{self.name}_db_version' : '6',
            f'{self.name}_use_plexscan' : 'False',
            f'{self.name}_ignore_rule' : '',
            f'{self.name}_change_rule' : '',
            f'fp_item_last_list_option' : '',
            f'{self.name}_db_delete_day' : '30',
            f'{self.name}_db_auto_delete' : 'False',
            f'{self.name}_broadcast_path' : '/ROOT/GDRIVE/VIDEO',
        }
        self.web_list_model = ModelFPItem
        self.set_page_list([PageFPDispatch])

    def process_discord_data(self, data: dict[str, Any]) -> None:
        """수신 이벤트를 저장하고 설정에 따라 플렉스 스캔과 Dispatch를 실행한다."""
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
        if command == 'broadcast':
            arg2 = arg2.rstrip('/')
            P.ModelSetting.set(f'{self.name}_broadcast_path', arg2)
            return self.do_broadcast(arg2, arg1)

    def process_normal(self, sub, req):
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
        """FP DB를 최신 Dispatch 스키마 v6으로 마이그레이션한다."""
        try:
            with F.app.app_context():
                db_file = (
                    F.app.config['SQLALCHEMY_BINDS'][P.package_name]
                    .replace('sqlite:///', '')
                    .split('?')[0]
                )
                version_key = f'{self.name}_db_version'
                current_version = str(P.ModelSetting.get(version_key) or '')

                version_changed = False

                # v1~v3: fp_item.scan_mode 추가 후 v4로 승격한다.
                if current_version in ('1', '2', '3'):
                    with closing(sqlite3.connect(db_file, timeout=30)) as connection:
                        connection.execute('PRAGMA busy_timeout=30000')
                        columns = {
                            row[1]
                            for row in connection.execute('PRAGMA table_info("fp_item")')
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
                    for change in migrate_fp_v4_to_v5(db_file):
                        P.logger.info(f'DB 마이그레이션: {change}')
                    current_version = '5'
                    version_changed = True

                # v5 -> v6: 접수 실패 이벤트의 재시도 상태와 조회 인덱스를 추가한다.
                if current_version == '5':
                    for change in migrate_fp_v5_to_v6(db_file):
                        P.logger.info(f'DB 마이그레이션: {change}')
                    current_version = '6'
                    version_changed = True

                if version_changed:
                    P.ModelSetting.set(version_key, current_version)
                    db.session.flush()

                # VACUUM은 트랜잭션 내부에서 실행할 수 없으므로 세션을 먼저 커밋한다.
                db.session.commit()
                with closing(sqlite3.connect(db_file, timeout=30)) as connection:
                    connection.execute('PRAGMA busy_timeout=30000')
                    connection.execute('VACUUM')
                    integrity = connection.execute('PRAGMA integrity_check').fetchone()[0]
                    if integrity != 'ok':
                        raise RuntimeError(f'VACUUM 후 DB 무결성 검사 실패: {integrity}')
                P.logger.info('DB VACUUM 및 무결성 검사 완료')
        except Exception:
            db.session.rollback()
            P.logger.exception('GDS Tool FP DB 마이그레이션 실패')
