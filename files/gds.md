## GDS 변경사항

디스코드 봇을 통해 GDS 변경사항을 수신 받는 후 타 플러그인과 연동한다.   
현재는 비디오 변경사항을 받아서 PLEX MATE를 통한 스캔만 구현되어 있다.

메인서버의 아래 두 가지 파일처리를 자동 방송하며 GDS 관리자가 개별적으로 방송할 수도 있다.   
- 방송중 파일처리   
- S-Moive 게시판 파일처리   


여담으로 이 모든 것은 구버전에 있었던 Google Drive API - changes 사용으로 대체되어야 한다.   

----
<br>

## 방송하기

- 기본적으로 PLEX MATE - 스캔 - 설정 - 테스트 항목을 통한 실행과 같으며 모든 사용자들 PLEX에 영향을 준다.   
- /ROOT/GDRIVE - 으로 시작해야 함.
- 모드
    * 추가 : 폴더 추가, 폴더 안 영상 파일 추가. 
    * 파일 삭제 : 폴더 안 영상 파일 삭제.
    * 폴더 삭제 : 폴더 삭제.
    * 메타새로고침 : 컨텐츠 루트 폴더를 지정. 주로 자막파일 추가,삭제,교체시 사용
- API
    * URL : /gds_tool/api/fp/broadcast
    * PARAM 
        - gds_path : 경로. /ROOT/GDRIVE 으로 시작 (필수)  
        - scan_mode: 생략시 ADD (optional)   
        - apikey : apikey (필수) 

  ```python
      import urllib.parse
      import requests
      
      gds_path = '/ROOT1/GDRIVE/VIDEO/방송중/교양/우리들의 지식살롱 (2024) [KBS LIFE]/우리들의 지식살롱.E10.240614.1080p-ST.mp4'
      
      # urllib.parse.quote_plus 사용
      url = f"{HOST}/gds_tool/api/fp/broadcast?gds_path={urllib.parse.quote_plus(gds_path)}&apikey={APIKEY}"
      result = requests.get(url).json()   
    
      # 또는 urllib.parse.urlencode 사용
      data = {
          "gds_path": gds_path,
          "apikey": APIKEY,
      }
      url = f"{HOST}/gds_tool/api/fp/broadcast?{urllib.parse.urlencode(data)}"
      result = requests.get(url).json()
  ```

----
<br>

## 배포

배포는 GDS 변경 이벤트가 수신되었을 때 설정한 조건에 따라 외부 서비스 API 호출, 알림 전송, Rclone VFS 갱신 등의 작업을 실행하는 기능입니다. 실행 결과는 배포 실행 이력에서 확인할 수 있습니다.

### 배포 활성화

1. **GDS 변경사항 - 설정**으로 이동한다.
2. **배포 사용**을 활성화하고 설정을 저장한다.
3. **GDS 변경사항 - 배포 관리**에서 배포 그룹과 실행 동작을 등록한다.

전역 설정이 비활성화되어 있으면 새 GDS 이벤트에 대해 배포 작업을 접수하지 않습니다. 그룹 또는 실행 동작도 각각 활성화되어 있어야 실행됩니다. **Plex Scan 사용**과 **배포 사용**은 별도 설정이므로 각각의 기능만 독립적으로 사용할 수도 있습니다.

### 배포 그룹과 실행 계획

배포 그룹은 실행 조건과 실행 계획을 관리합니다. 실행 계획은 그룹에 등록한 **실행 동작의 순서와 병렬 실행 관계**로 구성됩니다.

- 설정한 조건에 일치하는 그룹은 서로 독립적으로 실행됩니다.
- 실행 계획은 실행 순서 번호가 낮은 동작부터 진행합니다. **같은 실행 순서 번호**를 가진 동작은 서로 병렬 실행하고, 해당 순서의 동작이 모두 완료된 뒤 다음 순서로 진행합니다. 순서는 실행 계획 목록에서 지정하고 **그룹 저장**을 눌러 반영합니다.
- 그룹과 실행 동작에는 각각 활성화 설정이 있습니다. 활성화 여부는 새 이벤트부터 적용되며 이미 대기열에 접수된 작업은 완료될 때까지 진행합니다.
- 그룹 내부에서 앞선 순서의 실행 동작이 실패하면 후속 순서는 실행하지 않습니다. 특정 동작의 실패가 다른 이벤트나 그룹의 실행에는 영향을 주지 않습니다.

그룹을 만들 때는 이름을 입력하고 필요하면 설명을 추가합니다. 이후 **+ 동작 추가**로 HTTP 요청이나 서비스별 Dispatcher 작업을 실행 동작으로 등록합니다.

### 그룹 실행 조건

그룹 실행 조건은 GDS 이벤트의 속성을 비교해 해당 그룹을 실행할지 결정합니다. 그룹 조건을 등록하지 않으면 모든 GDS 이벤트에 대해서 실행됩니다.

사용할 수 있는 조건 필드는 다음과 같습니다.

| 필드 | 설명 | 예시 |
| --- | --- | --- |
| `mode` | 이벤트 유형 | `VOD`, `MOVIE`, `AV`, `USER` |
| `scan_mode` | 변경 작업 | `ADD`, `REMOVE_FILE`, `REMOVE_FOLDER`, `REFRESH` |
| `gds_path` | GDS 원본 경로 | `/ROOT/GDRIVE/VIDEO/...` |
| `channel` | 수신 Discord 채널 | `bot_gds_movie` |
| `user` | 이벤트 전송 사용자 | `사용자명` |

조건 연산자는 다음과 같습니다.

| 연산자 | 의미 |
| --- | --- |
| `eq` / `neq` | 일치 / 불일치 |
| `in` / `not_in` | 쉼표로 구분한 목록에 포함 / 미포함 |
| `startswith` / `endswith` | 문자열 시작 / 끝 일치 |
| `contains` / `not_contains` | 문자열 포함 / 미포함 |
| `regex` | 정규식 일치 |

화면 상단의 **그룹 조합 AND / OR**는 이 그룹이 실행되는 조건을 조합하는 방식입니다. 조건 그룹 안의 **AND / OR**는 조건 그룹에 속한 세부 조건의 조합 방식입니다.

예를 들어 다음과 같이 구성할 수 있습니다.

- 조건 그룹 1: `mode = VOD` AND `gds_path startswith /ROOT/GDRIVE/VIDEO/방송중`
- 조건 그룹 2: `mode = MOVIE`
- 그룹 조합: OR

이 경우 VOD 경로가 `/ROOT/GDRIVE/VIDEO/방송중`이거나 MOVIE 이벤트일 경우 해당 그룹이 실행됩니다.

### 서버 프로필 및 실행 동작 설정

서버 연결 정보, 인증/서비스 옵션, 경로 치환 규칙은 **서버 프로필**에 저장하고, 그룹에서 실행할 이름/동작/실행 정책은 **실행 동작**에 저장합니다. 하나의 서버 프로필을 여러 그룹의 실행 동작에서 공유할 수 있습니다. 프로필을 수정하면 해당 프로필을 참조하는 모든 실행 동작에 변경 내용이 적용됩니다. 대기열에 이미 등록된 작업도 실행 시점에 최신 프로필과 실행 동작 설정을 읽으므로, 아직 실행되지 않은 동작에는 수정 내용이 반영됩니다. 단, 작업이 접수될 때 대상 동작 ID와 실행 순서는 스냅샷으로 보존하므로 이후 실행 계획을 변경해도 이미 접수된 작업의 계획은 바뀌지 않습니다. 사용 중인 프로필은 삭제할 수 없으며, 실행 동작에서 참조 중인 프로필의 서버 프리셋도 변경할 수 없습니다.

페이지는 **서버 프로필 → 배포 그룹 관리 → 배포 실행 이력** 순서로 구성됩니다. 먼저 서버 프로필을 등록한 다음 배포 그룹에서 해당 프로필을 선택해 실행 동작을 추가하세요.

기본 프리셋은 새 서버 프로필을 만들 때 초기값으로 사용합니다. 프리셋은 `files/dispatch_presets.yaml`에서 관리하며 서버 프리셋 선택 순서는 YAML 선언 순서를 따릅니다. 사용자 프리셋 설정 파일은 Flaskfarm 데이터 경로 아래 `db/gds_tool_dispatch_presets.yaml`에 생성됩니다. 이 파일에 기본 프리셋과 같은 이름을 지정하면 입력한 항목만 기본 설정에 덮어씁니다. 중첩 객체는 항목별로 병합하고 경로 규칙 같은 목록은 사용자 값으로 교체합니다. 새로운 이름을 추가하면 사용자 프리셋으로 등록됩니다. 사용자 설정 파일이 없으면 기본 프리셋을 주석 처리한 참고용 템플릿으로 자동 생성됩니다.

프리셋의 `dispatcher_type`은 `유형별 입력값`에서 확인하세요.

**서버 프로필**에서 설정하는 서버 연결 및 요청 항목은 다음과 같습니다.

- **HTTP 메서드:** GET, HEAD, POST, PUT, PATCH, DELETE 중 선택
- **SSL 검증:** HTTPS 인증서 검증 여부를 설정
- **URL:** 서버 주소 혹은 경로를 포함한 요청 URL (경로에 Jinja2 템플릿 변수 사용 가능)
- **Headers / Query Params:** JSON 객체 또는 줄 단위 `Key: Value` 형식으로 입력 (Jinja2 템플릿 변수 사용 가능)
- **Body 형식:** None, JSON, Form, Raw Text 중 선택
- **Body 템플릿:** 요청 본문 (Jinja2 템플릿 변수 사용 가능)
- **서비스별 추가 설정:** BookOasis 라이브러리 매핑 등 해당 서버 프리셋에 필요한 설정
- **경로 치환 규칙:** GDS 원본 경로를 해당 서버가 사용하는 로컬 또는 원격 경로로 변환합니다. 이 프로필을 사용하는 모든 실행 동작에 공통 적용됩니다. 한 줄에 `원본|대상` 형식으로 입력하고 여러 규칙은 줄바꿈으로 구분합니다.

공통 요청 입력값은 서버 프리셋별 실행 지원 여부와 관계없이 프로필에 저장합니다. 실제 요청에서는 각 Destination이 지원하는 Headers, Query Params, Body 템플릿만 적용하며, 프로토콜에서 형식이 정해진 경우에는 실행 로직이 메서드와 Body 형식을 고정합니다. 예를 들어 Rclone RC와 Discord Webhook은 프로필의 Body 형식 선택값과 관계없이 JSON으로 요청합니다.

**실행 동작**에서 설정하는 실행 정책은 다음과 같습니다.

- **활성화 / 이름:** 그룹 내에서 동작을 실행할지 여부와 구분할 이름을 설정
- **실행 동작:** 선택한 서버 프로필 유형이 제공하는 동작을 선택합니다. 동작이 하나뿐인 유형도 선택란에 한 가지 항목이 명시적으로 표시됩니다.
- **Rate Limit:** 설정한 시간 당 요청 횟수 제한 (0은 무제한)
- **요청 타임아웃:** 0이면 전역 기본 타임아웃(GDS 변경사항 - 설정)을 사용
- **이벤트 버퍼링:** 동일한 부모 폴더의 이벤트를 수집해 처리 (Batch는 첫 이벤트, Debounce는 마지막 이벤트 이후 대기 시간이 지나면 처리)
  - 일반 HTTP는 부모 폴더 기준 단일 요청에 `events` 배열을 전달합니다.
  - Kavita, Plex, BookOasis는 부모 폴더 기준 한 번의 스캔 요청으로 통합합니다.
  - Rclone은 삭제 이벤트의 파일/폴더 경로를 유형별 다중 필드(`file`, `file2`, `dir`, `dir2` 등)로 묶어 VFS `forget` 요청 한 번으로 처리합니다. 삭제만 있는 배치는 별도 부모 갱신을 하지 않으며, ADD/REFRESH가 함께 있을 때만 공통 부모 폴더를 한 번 새로고침합니다.
  - Discord는 embed를 모아 요청당 최대 10개씩 전송합니다.
  - Shyni는 파일별 `local_path`와 ffprobe 데이터를 보존하기 위해 버퍼링 후에도 이벤트별로 스캔 요청합니다.

실행 동작은 서버 프리셋별로 다음과 같이 제공됩니다. 하나의 실행 동작은 하나의 동작을 수행합니다. 여러 동작을 연속 실행하려면 같은 프로필을 참조하는 실행 동작을 각각 추가하고 서로 다른 실행 순서 번호를 지정하세요. 같은 번호를 지정하면 병렬 실행됩니다.

| 서버 프로필 유형 | 동작 식별자 | 화면 표시 이름 |
| --- | --- | --- |
| Plex | `scan` | 라이브러리 스캔 |
| Plex Mate | `send` | 전송 |
| Kavita | `scan` | 라이브러리 스캔 |
| Shyni | `scan` | 라이브러리 스캔 |
| BookOasis | `scan` | 라이브러리 스캔 |
| Rclone | `refresh` | VFS 새로고침 |
| Discord | `send` | 웹훅 전송 |
| 일반 웹훅 및 기타 HTTP 프리셋 | `send` | 전송 |

Plex는 라이브러리 스캔만 지원하며 메타데이터 새로고침 동작은 제공하지 않습니다. Rclone은 추가/갱신 이벤트에서 VFS 새로고침을 수행하고, 삭제 이벤트에서는 같은 동작 내부에서 캐시 `forget`을 실행합니다.

#### Jinja2 템플릿 변수

URL, Headers, Query Params, Body에서 다음 변수를 사용할 수 있습니다.

| 구분 | 변수들 |
| --- | --- |
| 공통 | `gds_path`, `local_path`, `mode`, `scan_mode`, `channel`, `user`, `dirname`, `basename`, `filename`, `ext`, `event_count` |
| 현재 이벤트 | `item`, `item.id`, `item.created_time`, `item.mode`, `item.scan_mode`, `item.gds_path`, `item.local_path`, `item.status`, `item.dispatch_status`, `item.data`, `raw` |
| 배치 이벤트 | `events`, `events[0].item`, `events[0].raw`, `events[0].gds_path`, `events[0].scan_mode`, `events[0].local_path` |

- `gds_path`는 GDS 원본 경로이며 `local_path`는 해당 서버 프로필에 설정한 경로 치환 규칙을 적용한 경로입니다.
- `dirname`, `basename`, `filename`, `ext`는 치환된 `local_path`를 기준으로 계산합니다.
- `mode`는 이벤트 유형(`VOD`, `MOVIE`, `AV`, `USER`), `scan_mode`는 변경 작업(`ADD`, `REMOVE_FILE`, `REMOVE_FOLDER`, `REFRESH`)입니다.
- `item`은 현재 GDS 변경 이벤트 객체입니다. `item.data`와 `raw`에는 원본 Discord 수신 데이터가 들어 있습니다. `item.status`는 GDS 이벤트 처리 상태, `item.dispatch_status`는 배포 접수 상태입니다.
- `channel`은 수신 Discord 채널, `user`는 이벤트 전송 사용자입니다.
- `event_count`는 현재 요청에 버퍼링된 이벤트 수 입니다.

`events`는 같은 부모 폴더에서 모인 이벤트 배열입니다. 각 항목에는 `item`, `raw`, `gds_path`, `scan_mode`, `local_path`가 포함됩니다. 각 이벤트의 `local_path`에도 현재 서버 프로필의 경로 치환 규칙이 적용됩니다. 버퍼링하지 않는 요청에서도 현재 이벤트 한 건을 담은 배열로 제공됩니다.

사용 예시 - JSON Body:

```jinja2
{
  "mode": {{ mode | tojson }},
  "scan_mode": {{ scan_mode | tojson }},
  "gds_path": {{ gds_path | tojson }},
  "local_path": {{ local_path | tojson }},
  "user": {{ user | tojson }}
}
```

#### Jinja2 필터

다음 사용자 정의 필터를 사용할 수 있습니다.

| 필터 | 설명 |
| --- | --- |
| `urlencode` | URL 쿼리 문자열 인코딩 |
| `quote` | URL 경로 요소 인코딩 |
| `tojson` | JSON 문자열로 변환 |
| `replace_win` | 경로 구분자를 Windows 형식(`\`)으로 변경 |

필터는 변수 뒤에 파이프(`|`)를 붙여 사용합니다. 예: `{{ gds_path | urlencode }}`

### 서버 프로필 유형별 입력값

서버 프로필 편집 화면은 유형과 상관없이 공통 입력란을 표시하지만 실제로 사용하는 입력값은 유형에 따라 다릅니다. `dispatcher_type`이 `http`인 유형들은 별도의 전용 동작 없이 입력값을 그대로 요청에 활용합니다. 특정 `dispatcher_type`은 사전 요청이나 전송 방식이 일반적이지 않기 때문에 `http`처럼 모든 입력값을 활용하지 않습니다. 예를 들어 플렉스에 스캔을 보내려면 GET으로 전체 라이브러리 목록을 가져와 라이브러리 ID를 알아낸 다음 POST로 스캔 요청을 해야 합니다. 그렇기 때문에 각 API 요청에 필요한 입력값은 내부에서 정해진 값을 강제로 사용합니다. 반대로 텔레그램은 내부에서 강제하는 값이 없기 때문에 HTTP 메서드를 GET으로 지정하면 API 오류가 발생합니다.

| 유형                | dispatcher_type | HTTP 메서드 | URL               | Headers              | Query Params        | Body 형식      | Body 템플릿                  |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **웹훅**            | http            | 사용자 지정 | 사용자 지정         | 사용자 지정           | 사용자 지정           | 사용자 지정      | 사용자 지정                  |
| **Stash**          | http            | 사용자 지정 | Stash GraphQL 주소 | 사용자 지정           | 사용자 지정           | 사용자 지정     | 사용자 지정                   |
| **Telegram**       | http            | 사용자 지정 | API 주소           | 사용자 지정            | 사용자 지정           | 사용자 지정     | 사용자 지정                   |
| **Rclone**         | rclone          | 무시       | 서버 주소           | 사용자 지정           | 무시                 | 무시           | `{"fs": "gds:"}`로 리모트 지정 |
| **Discord**        | discord         | 무시       | 웹훅 주소           | 사용자 지정           | 사용자 지정           | 무시           | 사용자 지정                   |
| **Kavita**         | kavita          | 무시       | 서버 주소           | `x-api-key` 필요     | 사용자 지정           | 무시           | 사용자 지정                   |
| **Shyni**          | shyni           | 무시       | 서버 주소           | `x-plex-token` 필요  | 사용자 지정           | 무시           | 무시                         |
| **BookOasis**      | bookoasis       | POST       | 서버 주소           | 사용자 지정           | `token` 필요         | 무시           | 무시                         |
| **Plex**           | plex            | 무시       | 서버 주소           | `x-plex-token` 필요  | 사용자 지정           | 무시           | 무시                         |
| **Plex Mate**      | http            | POST       | `/plex_mate/api/scan/do_scan` 경로를 포함한 API 주소 | 사용자 지정 | 무시 | Form | `apikey`, `target`, `mode` |

#### 공통 입력값과 추가 주의사항

- **Headers / Query Params:** Kavita, Shyni, Plex처럼 내부 HTTP 요청이 여러 번 실행되는 경우 요청마다 설정한 헤더와 쿼리가 적용됩니다. 만약 설정한 헤더와 쿼리를 서버에서 지원하지 않을 경우 실패할 수 있습니다.
- **Plex Mate API:** 서버 프로필 URL은 Flaskfarm의 `/plex_mate/api/scan/do_scan`까지 포함해 입력합니다. Form Body의 `apikey`에는 Flaskfarm API 인증 키를 입력하고, `target`에는 `local_path`, `mode`에는 `scan_mode`를 전달합니다. API 인증이 비활성화된 환경에서는 `apikey` 검사가 적용되지 않습니다.
- **인증 헤더:** 별도 Basic Auth 사용자명/비밀번호 입력란은 없습니다. Basic Auth는 사용자명과 비밀번호를 `username:password`로 합친 뒤 Base64로 인코딩해 `Authorization: Basic <Base64값>` 형식으로 Headers에 직접 입력합니다.
  ```bash
  printf 'Authorization: Basic %s\n' "$(printf '%s' 'username:password' | base64)"
  ```
- **SSL 검증:** SSL 검증은 프로토콜이 https일 때만 검증합니다.
- **Rate Limit:** Discord는 자체 API의 전역/Bucket 제한을 따릅니다.
- **경로 치환 규칙:** Rclone은 로컬 파일 시스템 경로가 아니라 대상 VFS 리모트 경로 기준으로 서버 프로필의 치환 규칙을 설정해야 합니다.
- **BookOasis 라이브러리 매핑:** 브라우저에서 BookOasis에 로그인한 뒤 `/api/media/libraries?type=general`의 응답 JSON을 라이브러리 매핑 입력란에 붙여넣으세요. `id`와 `physical_path`가 실제 매핑에 필요합니다.
- **Rclone 대상 리모트:** Rclone Remote Control 서버가 여러 VFS 리모트를 관리중이라면 대상 리모트 정보를 입력해야 합니다. Body 템플릿에 JSON 객체로 `{"fs": "gds:"}`처럼 지정하세요.

유형별 시뮬레이션은 내부 요청 흐름과 계산된 경로를 표시하지만 실제 요청을 보내지 않습니다. 서버 프로필을 선택한 실행 동작의 테스트는 대상 서비스에 실제 API 요청을 전송합니다.

### 이벤트 버퍼링

실행 동작에 도달한 이벤트 중 **같은 부모 폴더에 속한 이벤트**를 모아 한 번에 요청하기 위해 사용합니다. 버퍼링 설정은 실행 동작마다 독립적으로 적용됩니다. 같은 실행 순서의 서로 다른 동작은 각자의 버퍼 마감 시각에 따라 실행을 시작하며 병렬로 처리됩니다. 한 동작의 대기가 다른 동작의 대기 시간을 늘리지 않습니다. 다만 다음 실행 순서는 현재 순서에 속한 모든 동작의 실행과 대기가 끝난 뒤에 시작합니다.

- **처리 방식 - Batch:** 해당 실행 순서에 처음 도달한 이벤트 시점부터 지정한 대기 시간이 지나면 처리합니다. 같은 순서의 다른 동작은 각자의 대기 시간을 따릅니다.
- **처리 방식 - Debounce:** 해당 실행 동작에 마지막 이벤트가 들어온 뒤 지정한 대기 시간이 지나면 처리합니다. 이벤트가 계속 들어오더라도 최초 이벤트부터 1시간이 지나면 강제 처리합니다.
- **대기 시간 0초:** 버퍼링 없이 즉시 실행 대상으로 처리합니다. 같은 실행 순서에 버퍼링을 사용하는 다른 동작이 있더라도 0초 동작은 그 동작의 대기를 기다리지 않습니다. 단, 다음 실행 순서는 현재 순서의 모든 동작이 완료된 후 시작합니다.
- **Plex Mate:** Plex Mate는 자체 스캔 작업 큐에서 요청을 대기·처리하므로, Plex Mate API를 사용하는 실행 동작은 Dispatch의 이벤트 대기시간을 **0초로 설정하는 것을 권장**합니다. Dispatch까지 별도로 버퍼링하면 양쪽에서 대기 처리가 중복되어 스캔 요청 반영이 불필요하게 지연될 수 있습니다.

버퍼링된 사용자 HTTP 요청에서는 `events`와 `event_count`를 사용해 여러 이벤트를 한 번의 요청으로 전달할 수 있습니다. 템플릿에서 배열을 순회하려면 다음과 같이 작성합니다.

```jinja2
{
  "events": [
    {% for event in events %}
    {
      "gds_path": {{ event.gds_path | tojson }},
      "local_path": {{ event.local_path | tojson }},
      "scan_mode": {{ event.scan_mode | tojson }}
    }{% if not loop.last %},{% endif %}
    {% endfor %}
  ]
}
```

Discord 유형은 메시지의 Embed를 최대 10개씩 묶어 한 번에 전송합니다. 그래서 Discord는 처리 방식을 Batch로 고정하며 Discord API 응답에 따라 전역 Rate Limit 대기열에서 전송 시점을 조정합니다.

### 테스트 및 수동 데이터 주입

**실행 동작의 테스트 버튼**은 입력한 샘플 데이터를 사용해 해당 동작으로 실제 요청을 전송합니다.

**배포 실행 이력** 탭 상단의 **수동 데이터 주입 테스트**에서는 다음 기능을 사용할 수 있습니다.

- **시뮬레이션:** 입력한 이벤트에 일치하는 그룹과 각 그룹의 실행 계획을 확인하고 HTTP 요청 템플릿, 서비스별 Dispatcher의 인증/조회/스캔 요청 순서 또는 Rclone 작업의 미리보기 결과를 확인합니다. 실제 요청은 전송하지 않습니다.
- **실제 주입 실행:** 입력한 이벤트를 실제 배포 작업 대기열에 등록합니다. 조건에 일치한 그룹의 실행 계획이 실행됩니다.
- **실제 주입 시 DB에도 테스트 레코드 저장:** 선택하면 테스트 이벤트를 GDS 변경사항 DB에도 저장합니다.

Raw Discord JSON 탭을 사용하면 실제 수신 데이터 구조를 기준으로 테스트할 수 있습니다.

### 배포 실행 이력

**배포 실행 이력**은 GDS 변경 이벤트 하나를 기준으로 표시합니다. 이벤트 상세를 열면 해당 이벤트로 실행된 그룹과 그룹 내 실행 동작별 결과를 확인할 수 있습니다.

- 상태, 최근순/오래된순, 페이지 크기 및 GDS 경로 검색으로 이력을 필터링할 수 있습니다.
- 실패한 실행은 원인 분석을 위해 요청/응답 상세를 보존합니다. 재실행은 원본 GDS 이벤트와 현재 배포 그룹의 설정을 사용합니다.
- 이벤트 이력은 원본 GDS 변경 이벤트(`fp_item`)에 종속됩니다. 원본 이벤트가 삭제되면 연결된 배포 작업과 로그도 함께 삭제됩니다.
- 이벤트 DB의 보존 기간/전체 삭제/개별 삭제는 GDS 변경사항 설정의 **DB** 탭과 수신목록에서 관리합니다. 실행 중인 배포 작업이 연결된 이벤트는 삭제 대상에서 제외됩니다.

대기 중인 작업이 사용하는 배포 그룹이나 실행 동작은 삭제할 수 없습니다. 실행이 끝난 뒤 삭제해야 합니다.
