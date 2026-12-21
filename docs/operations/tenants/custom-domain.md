# 신규 테넌트 온보딩 — 커스텀 도메인

고객이 도메인·브랜드·대표 계정 정보를 전달한 시점부터 실제 로그인 검증까지의
정본 절차다. Cloudflare, 운영 DB, 백엔드, 프론트엔드 중 하나라도 빠지면 완료가
아니다.

## 원칙

- 테넌트 코드와 도메인을 추정하지 않는다.
- 운영 DB에서 ID 충돌을 먼저 확인하고 비어 있는 ID를 명시한다.
- 비밀번호는 채팅 외 문서·Git·셸 명령·감사 로그에 저장하지 않는다.
- 가비아 네임서버 위임 전에는 Pages CNAME을 만들지 않는다.
- 운영 DB는 대상 도메인과 명령을 지원하는 운영 백엔드 revision에서 `provision_tenant`로 반영한다.
- 백엔드 배포는 상시 격리 development, 임시 격리 preproduction,
  ASG 무중단 교체를 순서대로 통과해야 한다.
- 같은 명령을 다시 실행해도 중복 생성되지 않아야 한다.
- 신규 테넌트마다 모든 제품을 고객별 목록에 추가하지 않는다. 아래 서비스
  매트릭스에서 `개별 등록`으로 분류된 경계만 변경하고 공유형 경계는 tenant
  isolation과 안전 기본값을 검증한다.
- 완료 판정은 체크박스만으로 하지 않고 읽기 전용
  `audit_tenant_onboarding`과 외부 DNS/HTTPS/R2 probe를 함께 통과해야 한다.

`setup_three_tenants`는 기존 테넌트 복구용 레거시 명령이다. 신규 온보딩 목록에
테넌트를 추가하지 않는다.

## 운영자 빠른 실행표

매번 [onboarding-run-sheet.md](onboarding-run-sheet.md)를 테넌트별 메모로
복사한다. G 번호는 증거를 기록하는 항목이다. G1에서 대상을 확정하면 zone·위임, 코드·브랜딩과 배포 준비, 운영 명령·구독·계정 입력 및 충돌 점검을 병행한다. 위임과 Pages 대상이 확인되면 G6 연결을 즉시 시작해 인증서 발급 시간을 확보한다. 중단 후에는 완료 증거를 재사용하고, 운영 변경을 재시도하기 전에 대상과 현재 상태를 다시 읽는다.

고객이 처음 여는 주소는 실제 운영 도메인이다. 별도 랜딩 페이지, 데모 화면, 프리뷰를 만들지 않는다. G5~G8의 운영 테넌트·승인된 계정·구독과 권한이 준비되면 해당 도메인에서 로그인하고 역할별 기본 화면과 격리를 확인해 먼저 안내한다. 추가 워커·기능별 실사용 점검과 G9 봉인은 계속 진행한다. 배포 자체에 필요한 격리·실사용·무중단 게이트는 해당 배포 전에 통과한다.

| 게이트 | 실행 | 통과 증거 |
|---|---|---|
| G0 입력 확정 | 코드·ID·도메인·브랜드·과금·메시징 결정 | 비밀정보 없는 입력표 |
| G1 충돌 확인 | `check_tenants`, 호스트·코드 검색 | 사용할 ID·코드·도메인 확정 |
| G2 DNS 준비 | Cloudflare zone 생성, NS 1·2차 전달 | zone과 발급 NS |
| G3 소스 준비 | 개별 등록 경계와 공유 서비스 안전 기본값 | 로컬 검사와 시각 검증 |
| G4 운영 호환성·배포 | 대상 도메인과 기능에 필요한 변경을 정식 배포 | 정확한 운영 revision과 해당 배포 증거 |
| G5 운영 DB | 프로비저닝·R2 읽기 자동 적용·구독·메시징·안전 기본값 감사 | owner 전 DB 및 R2 감사 PASS |
| G6 Pages·HTTPS | G2 위임 확인 직후 apex/`www` Pages·CNAME 연결 | Pages 상태·DNS 대상·인증서와 두 URL의 응답 |
| G7 대표 계정 | G5 후 관리명령으로 원장과 요청된 학생·보호자 직접 등록 | 소유자 수와 role `owner` |
| G8 실제 인계 | 커스텀 도메인 로그인·최초 비밀번호 변경·격리 확인 | owner 화면과 빈 초기 데이터 |
| G9 최종 봉인 | owner 포함 audit와 외부 probe 재실행 | audit PASS와 증거 링크 |

운영 신규 테넌트에는 개발자 콘솔의 목록 화면에 있는 간편 생성 폼을 사용하지
않는다. 이 폼만으로는 명시적 운영 ID, 양쪽 코드 배포, DNS, 구독, 전체 브랜딩을
완료할 수 없다. 운영 DB 생성은 명시한 운영 백엔드 호환성을 확인한 뒤 범용 `provision_tenant`만 사용하고,
G7은 운영 관리명령으로 직접 진행한다. 인증된 개발자 콘솔의 소유자 탭도 대표 계정 등록을 지원한다.

목록의 간편 생성 폼은 개발·QA의 최소 Tenant·Domain·Program 레코드만 원자적으로
만든다. 대표 계정 입력을 받거나 owner 등록 요청을 이어서 보내지 않으며, 생성
성공 응답은 상세 화면이 다시 확인할 수 있도록 활성 상태와 기본·전체 도메인을
포함한다. 이 폼으로 만든 레코드는 구독, 전체 브랜딩, runtime host/CORS/CSRF,
외부 DNS/HTTPS가 준비됐다는 증거가 아니다. 운영 화면에서 발견한 경우 새 owner를
먼저 만들지 말고 G0~G5의 입력·충돌·배포·프로비저닝·감사 상태부터 대조한다.

### 신규 등록 시 작업 순서와 재개

- 전용 도메인과 `<code>.hakwonplus.com`을 먼저 구분한다. 기존 공용 영역의
  하위 주소는 도메인 구매, 새 영역 생성, 등록기관 위임과 NS 회신을 생략한다.
  기존 `hakwonplus.com`의 소유 계정·위임과 두 대상 호스트의 충돌은 확인한다.
  부모 영역 전체에 대한 DNS 변경이나 와일드카드 추가는 하지 않는다.
- G1 직후 독립적인 두 저장소의 변경과 PR 검사를 동시에 시작한다. 운영에서
  해당 호스트와 브랜드를 이미 지원하는 쪽은 버전과 실제 응답을 확인해
  그대로 사용한다. 설정·계정·기간만 바뀌면 제품 재배포가 필요 없다.
  새 주소가 정적 허용 목록이나 화면 레지스트리에 없으면 해당 배포가 필요하다.
- 두 배포가 필요하면 백엔드가 실제로 진행 중이고 호환성이 확인된 뒤,
  프런트의 백엔드 확인 대기 한도 안에 끝날 때 빌드와 프리뷰를 겹친다.
  [프런트 배포 계약](https://github.com/guswls3028-art/academy-frontend/blob/main/docs/DEPLOYMENT-OPERATIONS.md)의
  동일 산출물 실사용과 정리 검사는 유지한다. 백엔드 반영 뒤 프런트 검사를
  기다리는 동안 G5와 G7을 순서대로 실행하고 영상 업로드 검증도 진행한다.
- 공유 하위 주소는 Pages에 먼저 등록할 수 있다. 7절의 전용 도메인 스크립트에
  부모 도메인을 넣지 않는다. 신규 호스트가 이전 프런트에서 부모 학원으로
  해석될 수 있으므로 두 호스트의 `core/og-meta` 코드·표시명, 배포된 프런트
  revision과 호스트별 코드 매핑이 맞을 때만 해당 CNAME을 공개한다.
  공개 직후에는 해당 두 URL만 추가 점검하고 실제 로그인까지 확인해 안내한다.
- 같은 배포 파일과 입력에서 통과한 결과는 재사용한다. 실패 후에는 실패한
  경계와 영향을 받는 결과만 다시 확인한다. 기간은 실제 만료일을 먼저 확인한다.
  한 달과 2주 계약은 `extend_subscription --months 1 --days 14`로 한 번만 계산한다.
  입금 사실만으로 임의 청구서를 만들거나 이미 반영한 기간을 다시 연장하지 않는다.

정식 배포 담당자는 기존 감시가 없을 때만 아래 읽기 전용 명령을 실행한다.
각 인수는 GitHub의 운영 실행 번호, 시도 번호, 전체 main SHA 순이다.
한 저장소만 대기 중이면 해당 인수만 전달한다.

```powershell
python -B scripts/codex/watch_tenant_release.py --backend <run>:<attempt>:<sha> --frontend <run>:<attempt>:<sha> --wait 7200
```

30초마다 두 상태를 병렬로 조회하며 조치할 일이 생기면 바로 반환한다.
종료 코드 3은 운영 승인 대기다. [승인 절차](../github-governance.md)에 따라
정확한 환경과 선행 검사를 대조한다. 4는 한쪽 성공이므로 그쪽의 운영 실측을
시작하고 나머지 실행만 추적한다. 0은 지정한 실행 모두 성공, 1은 대기 중,
2는 실행 불일치·실패·조회 오류로 재확인이 필요하다는 뜻이다.
이 도구는 승인, 배포, 데이터 변경을 수행하지 않는다. 실행 성공 뒤에도 실제
반영 버전과 고객 동선, 잠금과 임시 자원 정리를 확인한다.

### 서비스 전수 매트릭스

새 기능이 추가되면 이 표에서 어느 경계에 속하는지 먼저 정하고, 고객별 등록이
필요해졌다면 같은 변경에서 이 문서와 감사 명령을 갱신한다.

| 경계 | 신규 테넌트 처리 | 완료 증거 |
|---|---|---|
| API 요청 라우팅·세션 | **개별 등록**: backend host, CORS, CSRF와 DB `TenantDomain` apex/`www` | runtime 설정 audit, 실제 로그인 |
| 브라우저→Video R2 업로드 | **개별 origin 수렴**: API origin 목록을 R2 bucket CORS에도 적용 | apex/`www` PUT 200, ACAO, ETag, abort 잔여 0 |
| 프런트 로그인·내부 헤더·학생앱·성적표·OG/PWA | **개별 등록**: tenant registry, 테마, 팔레트, 정적 에셋 | build, 1366/390, 역할별 라이트/다크 |
| Tenant·Program·구독 | **개별 등록**: `provision_tenant`, `contract` 또는 `exempt` | DB audit와 이용 가능 readback |
| 대표 계정·권한 | **개별 등록**: G5 감사 후 직접 등록, 기존 원장은 동일 계정·정보 대조 | active owner 1명, 실제 도메인 로그인 |
| 알림톡 | **기본 활성**: 공용 owner 채널·exact 승인 템플릿 사용. 별도 카카오 채널은 운영자가 provider 실조회와 template fingerprint 검증 후 활성화. 대표·관리자가 제품 화면에서 전체 사용을 끌 수 있음 | `messaging_is_active=true`와 채널/승인 봉투 audit; 공급사 credential을 문서에 남기지 않음 |
| 결제·청구 | **명시 결정**: 기간 계약 또는 승인된 과금 제외 중 하나만 선택 | 만료·다음 결제일 또는 runtime exempt ID audit |
| Video Batch·AI·Tools·공용 큐 | **공유형**: 고객별 worker/queue 목록 추가 금지, payload·DB·R2 key의 tenant scope 사용 | 정식 배포 worker/queue gate와 역할별 기능 smoke |
| 브라우저에서 R2 파일 읽기 | **개별 origin 자동 등록**. 운영 등록 명령이 아래 세 버킷의 apex와 `www`를 수렴 | G5·G9 `TENANT_R2_READ_PASS` 및 해당 화면 검증 |
| 일반 R2 다운로드·문서 변환 | **공유형**: tenant-prefixed key와 서명/CDN 경계 사용, 버킷 복제 금지 | 배포의 XLSX/PPT/R2 real-use smoke |
| 제품 분석·오류 관측 | **공유형**: runtime tenant context 사용, 고객별 SDK 키 추가 금지 | 이벤트·로그의 tenant 식별과 타 tenant 미노출 |
| 학생가입·클리닉 자동승인·영상 동시접속 제한 | **안전 기본값**: 수동승인, 수동승인, 제한 없음(0); 별도 승인 기능은 기본 온보딩 봉인 뒤 변경 | `safety.defaults` audit |

## 1. 입력 시트

작업 전에 아래 값을 확정한다. 비밀번호는 입력 시트에 적지 않는다.

| 값 | 예시 | 규칙 |
|---|---|---|
| 표시명 | 새봄수학 | 고객 화면에 표시할 정식 이름 |
| 코드 | saebom | 소문자 영문·숫자·하이픈 |
| 운영 ID | 10 | 운영 DB에서 비어 있는 양의 정수 |
| apex 도메인 | saebom.com | `www` 제외 |
| 대표자 표시명 | 홍길동 | 직원관리 대표 행 |
| 대표 로그인 ID | 별도 전달 | 문서·커밋에 기록하지 않음 |
| 과금 모드 | `contract` | `contract` 또는 승인 근거가 있는 `exempt` |
| 초기 이용기간 | 30일 | `contract`의 계약값. 추정하지 않음 |
| 메시징 모드 | `approved` | 공용 채널과 승인 양식이 기본이며 고객이 전체 사용을 중지하면 `disabled` |
| 브랜드 색상 | `#123456`, `#fedcba` | 로고 실측 또는 고객 지정 |
| 로고 원본 | PNG/SVG | 고객 제공 원본 보존 |
| 안전 기본값 | 수동/수동/0 | 학생가입·클리닉·영상 제한. 변경은 별도 승인 |
| 고객 메모 | 요청 기능·운영 방식 | 비밀정보 제외 |

운영 ID와 기존 코드를 읽기 전용으로 확인한다.

```powershell
cd C:\academy\backend
.\scripts\v1\run-api-management-remote.ps1 -Command "check_tenants"
```

## 2. Phase 1 — Cloudflare zone과 네임서버

먼저 변경 대상을 확인하고 zone을 생성한다.

```powershell
cd C:\academy\backend
.\scripts\add-cloudflare-zone.ps1 -Domain "saebom.com" -WhatIf
.\scripts\add-cloudflare-zone.ps1 -Domain "saebom.com" -Confirm:$false
```

zone과 Pages 스크립트는 같은 운영 Cloudflare 인증 설정을 사용한다. 한글 도메인과 퓨니코드 표기를 모두 받는다. zone 생성 또는 재조회 후 계정, 도메인과 할당된 네임서버 두 개를 대조해 1·2차를 출력한다. 이미 등록된 도메인은 `-WhatIf`로 네임서버를 다시 확인할 수 있다.

운영자가 가비아에 전달할 문구:

> 가비아 도메인 관리 → 네임서버 설정에서 가비아 기본 1·2·3차를 지우고,
> 전달드린 Cloudflare 1·2차만 입력해 주세요. IP 칸은 비워 두고 저장한 뒤
> “등록했다”라고 알려주세요.

### 수동 중단 게이트

공용 DNS에서 발급 NS 위임을 확인하기 전에는 다음 작업을 실행하지 않는다.

- `pages-add-custom-domain.ps1` 실제 실행
- apex/`www` CNAME 생성
- 외부 HTTPS 성공 판정

전용 도메인의 위임을 기다리는 동안 운영 DB 충돌 확인, 프로비저닝 dry-run 준비, 구독·owner 입력 확인과 필요한 코드 변경·검증을 진행한다.

### 메일 발신과 도메인 사칭 방지

웹 도메인 연결과 이메일 발신 인증은 별도 경계다. 도메인 소유자에게 실제
발신 여부를 확인하고, 기존 MX·SPF·DKIM·DMARC와 하위 도메인의 발신 설정을
읽은 뒤 정확한 소유 zone만 변경한다. 메일 제공자가 있으면 제공자의 승인된
SPF/DKIM과 정렬을 먼저 검증하며, 미사용을 추정하여 `-all`을 적용하지 않는다.

현재 `hakwonplus.com`, `tchul.com`은 소유자가 메일 발신에 사용하지 않음을
확인한 도메인이다. 2026-11-05에 다음 TXT를 적용하고 공용 DNS 두 곳에서
확인했다. 다른 테넌트 도메인은 이 확인 범위에 포함하지 않는다.

| 이름 | TXT 값 | 목적 |
|---|---|---|
| 도메인 apex | `v=spf1 -all` | 허용된 메일 발신 서버 없음 |
| `_dmarc.<도메인>` | `v=DMARC1; p=reject; sp=reject` | 정렬된 인증에 실패한 해당 도메인·하위 도메인 발신 거부 요청 |

SPF·DMARC는 수신 서버의 정책 판단을 위한 DNS 설정이며 웹 로그인·API 권한을
대체하지 않는다. DKIM 발신 키나 수신함·보고서 수신 주소를 임의로 만들지 않는다.
웹 A/AAAA/CNAME과 기존 사용자 작성 레코드는 보존한다. 설정 후 authoritative
API readback과 `1.1.1.1`, `8.8.8.8`의 TXT 조회에서 정책이 각각 하나인지 확인하고,
웹 HTTPS와 API health가 정상인지 다시 확인한다. 메일을 도입할 때는 먼저 실제
발신 제공자 SPF/DKIM을 등록하고 정렬된 정상 메일을 검증한 뒤 정책을 변경한다.
잘못 적용했다면 이 작업에서 만든 정확한 레코드만 이전 상태로 복구한다.

근거: [비발신 도메인 보호 지침](https://www.gov.uk/guidance/protect-domains-that-dont-send-email),
[DMARC RFC 7489](https://www.rfc-editor.org/rfc/rfc7489.html).

## 3. 코드·브랜딩 준비

### 백엔드

`apps/api/config/settings/prod.py`의 세 위치에 apex와 `www`를 추가한다.

- `ALLOWED_HOSTS`
- `CORS_ALLOWED_ORIGINS`
- `CSRF_TRUSTED_ORIGINS`

Pages 배포의 CORS 정규식은 공식 계정 API로 확인한 `academy-frontend-26b.pages.dev` 할당 주소의
`<배포 해시 또는 브랜치>.academy-frontend-26b.pages.dev` HTTPS origin만 허용한다.
프로젝트 기본 주소와 고객 도메인은 위 명시 목록을 사용한다.
Cloudflare 프로젝트 **이름** `academy-frontend`를 호스트로 추정하지 않는다.
2026-11-05 공식 계정의 `/pages/projects/academy-frontend` 응답에서 `subdomain`은
`academy-frontend-26b.pages.dev`이며 `domains`에는 현재 고객 도메인들이 연결돼 있다.
호스트·CORS·CSRF의 명시 목록도 이 실제 주소를 사용한다. 소유가 확인되지 않은
`academy-frontend.pages.dev`와 그 preview는 허용하지 않는다. 프로젝트 이전 시
공식 API의 `subdomain`, 연결된 `domains`, 실제 `deployment.url`을 함께 확인한 뒤
해당 경계와 테스트를 갱신한다. 프로젝트 이름만 확인하는 검증은 불충분하다.
기존 광범위 정규식은 실제 `-26b` 기본 주소를 허용했지만 한 단계 preview는 이미
거부하고 있었다. 새 정책은 실제 기본 주소를 유지하고 실제 preview를 복구하며,
이름이 비슷한 별도 프로젝트를 차단한다. 이름에
`academy-frontend`를 포함한 다른 Pages 프로젝트, 다른 suffix·scheme·port는
허용하지 않는다. 이는 응답을 읽을 수 있는 브라우저 출처 경계이며 JWT·tenant·role
검사를 생략하지 않는다. 미등록 고객 origin은 목록을 검토해 등록하고, CORS
오류를 전체 wildcard 허용으로 복구하지 않는다. 회귀 검증은
`tests/test_production_cors.py`의 실제 CORS middleware GET/OPTIONS 34건과 기존
`tests/test_tenant_isolation.py`, `tests/test_tenant_access_security.py`를 사용한다.
배포 후 정상 고객 origin·소유 preview origin은 ACAO 일치, 유사 이름의 외부
origin은 ACAO/credentials 미노출, 무인증 업무 요청은 계속 거부되는지 확인한다.
Pages preview 이름의 형식은 [Cloudflare 소유 문서](https://developers.cloudflare.com/pages/configuration/preview-deployments/)를 따른다.

영상 파일은 API가 발급한 URL로 브라우저에서 R2에 직접 전송되므로 API CORS만
갱신해서는 부족하다. `setup_r2_cors`는 하드코딩된 고객 목록이 아니라 현재
`CORS_ALLOWED_ORIGINS`를 사용한다. 운영 영상 버킷의 기존 규칙을 먼저 읽고, 정확한
대상 버킷과 추가 origin을 확인한 뒤 bucket CORS 변경 권한이 있는 운영자 환경에서
수렴한다.

```powershell
python manage.py setup_r2_cors --bucket academy-video
```

운영 API의 object 전용 R2 credential은 `PutBucketCors`가 거부될 수 있다. 이 경우
`AccessDenied`를 성공으로 처리하지 말고, 출력된 정책을 Cloudflare account API 또는
대시보드에서 같은 버킷에 적용한다. 적용 뒤 신규 apex와 `www`가 모두 readback되는지,
브라우저 형태의 multipart PUT 응답이 200인지, `Access-Control-Allow-Origin`이 정확한
origin인지, `Access-Control-Expose-Headers`에 `ETag`가 있는지 확인하고 임시 upload를
abort해 잔여 객체가 없음을 확인한다.

100MB 초과 영상의 제품 계약은 100MB 파트, 동시 전송 3개, 파트별 최초 시도와 최대
3회 재시도다. 브라우저는 성공 응답의 `ETag`를 읽을 수 있어야 하며 complete 요청은
네트워크 완료 순서와 무관하게 `PartNumber` 오름차순이어야 한다. API도 part 번호를
1~10000의 중복 없는 목록으로 다시 검증하고 정렬한 뒤 R2에 전달한다. 실제 origin
canary는 101MB 이상의 임시 객체로 init→presign→browser PUT→complete→HEAD 크기 확인→
exact object delete를 실행한다. 같은 실행에서 별도 multipart upload를 abort하고,
종료 시 두 exact key와 미완성 multipart upload가 모두 0인지 확인한다. presigned URL,
서명 query, R2 credential은 출력하거나 증거 파일에 저장하지 않는다.

공개 게시판의 PDF·변환 문서는 `R2_ADMIN_BUCKET`(운영 기본값 `academy-admin`)의
서명된 GET URL을 사용한다. 홈페이지 사용 여부와 관계없이 모든 운영 테넌트에
이 버킷과 설문 첨부·커뮤니티 미디어(`academy-storage`), 과제 미디어(`academy-ai`)의
HTTPS apex 및 `www`에서 GET·HEAD와 `Range` 요청 헤더를 허용한다.
부분 읽기를 위해 `Accept-Ranges`, `Content-Length`, `Content-Range`, `Content-Type`,
`Content-Encoding` 응답 헤더를 노출한다. 기존 origin·메서드·규칙을 보존한 상태로
정확한 신규 origin의 읽기 규칙을 수렴하며, 영상 업로드용 정책으로 전체 admin
버킷 규칙을 덮어쓰지 않는다. 권한 설정과 API 정상 응답만으로 문서 열람 성공을
판정하지 않는다. 기존 공개 문서가 있으면 해당 홈페이지에서 실제 본문 읽기를
확인하고, 합성 문서 업로드·게시·새로고침 검증은 같은 산출물의 격리 개발 환경에서
수행한다. 게시판 권한·원본 보존·실패 복구는
[공개 게시판 소유 문서](../../domain/public-resource-board.md)를 따른다.

DB 프로비저닝 코드는 고객별 목록에 추가하지 않는다. 배포 후 범용 명령
`provision_tenant`를 사용한다.

### 프론트엔드

다음 경계를 모두 반영한다.

| 경계 | 파일 |
|---|---|
| ID·호스트·브랜드 레지스트리 | `src/shared/tenant/tenants/` |
| 로그인 테마 | `src/auth/themes/<code>.css`, `LoginPage.tsx` |
| 공용 헤더 팔레트 | `src/shared/tenant/tenants/<code>.ts`의 `headerPalette` |
| 학생앱 테마 | `src/app_student/shared/ui/theme/tenants/`, `StudentLayout.tsx` |
| 성적표 색상 | `src/app_admin/domains/scores/utils/studentScoreReportTheme.ts` |
| PWA 아이콘 | `src/shared/pwa/tenantPwaMeta.ts` |
| 서버 렌더 OG·manifest·sitemap | `functions/[[path]].ts` |
| 정적 로고 | `public/tenants/<code>/` |

학원플러스의 공개 OG 메타 API는 별도 업로드가 없을 때 검색·공유·설치용 기본 이미지를
용도별로 반환한다. 학원플러스의 랜딩 설치 매니페스트와 플랫폼 콘솔 푸시 아이콘 주소는 백엔드
`apps/core/hakwonplus_assets.py`에 둔다. 학원플러스 로고를 교체할 때는
프런트엔드의 아이콘 버전과 맞춰 기존 설치 앱도 변경을 감지할 수 있게 한다.
랜딩 매니페스트는 프런트엔드의 절대 주소를, 콘솔 알림은 같은 출처의 상대
주소를 사용한다. 검증할 때는 매니페스트의 두 크기와 푸시 페이로드의 아이콘·배지가
승인된 PNG를 가리키는지 확인한다. 다른 학원은 해당 학원의 설정을 따른다.

필수 정적 파일:

```text
logo.png
icon.png
favicon.png
og-image.png
apple-touch-icon.png
pwa-192.png
pwa-512.png
```

네이버 Search Advisor 코드는 발급된 경우에만 `functions/[[path]].ts`에
추가한다. 임의 값을 만들지 않는다.

### 로그인 브랜딩 게이트

로고를 흰색 공용 카드 위에 축소 배치하는 것만으로 브랜딩 완료 처리하지 않는다.
원본을 실제 크기로 열어 배경 유형과 시각 재료를 먼저 분류한다.

- 단색 배경 포함 로고: 페이지·브랜드 스테이지를 같은 색으로 이어 붙이거나
  원본 전체를 풀블리드 비주얼로 사용한다.
- 사진 배경 포함 로고: 사진을 브랜드 스테이지 전체에 사용하고 로그인 패널까지
  명도·채도·강조색을 이어 간다.
- 투명 로고: 고객 지정색 또는 로고 실측색으로 페이지 배경과 로그인 패널을
  별도로 설계한다.
- `primary_color` 하나만으로 화면을 끝내지 않는다. 배경·표면·본문·보조본문·
  강조·포커스의 4~6개 색상 토큰을 정한다.
- 장식은 브랜드 소재에서 가져온 한 가지 대표 장면만 사용한다. 입력·복구·
  회원가입 동작보다 장식이 앞서지 않게 한다.

전체 화면 구성이 필요한 브랜드는 `LoginPage.tsx`의 로그인 장면 정의와
`data-auth-part` 구조를 재사용하고, 실제 시각 결정은
`src/auth/themes/<code>.css`가 소유한다. 내부 테넌트 ID나 운영 용어는 화면 문구에
노출하지 않는다.

로컬 완료 조건:

- 데스크톱 1280×720 및 1366px에서 카드가 세로 스크롤 없이 보임
- 모바일 390×844에서 한 열로 접히고 가로 스크롤이 없음
- 로그인 폼 하단과 약관 푸터가 겹치지 않음
- 키보드 포커스가 브랜드 강조색으로 식별됨
- `prefers-reduced-motion`에서 필수 정보가 애니메이션에 의존하지 않음
- DOM에서 올바른 `data-tenant`, 제목, 로그인 폼을 확인
- 스크린샷을 직접 검토해 로고 배경 경계와 문구 겹침이 없음

### 로그인 후 공용 헤더 브랜딩 게이트

프런트 세부 계약은 워크스페이스의 `frontend/docs/TENANT-BRANDING.md`를 따른다.
로그인 화면만 브랜딩하고 내부 상단바에 원본 로고를 축소 배치한 상태는 완료가
아니다.

- 관리자·선생·학생·학부모 헤더를 모두 확인한다. 학부모는 학생 레이아웃을
  공유하지만 별도 역할로 로그인해 프로필 영역까지 확인한다.
- 투명 로고는 공용 헤더 표면을 유지한다.
- 불투명 단색·사진 배경 로고는 `headerPalette`에 이미지 모서리 배경색,
  중간 표면색, 제목색, 강조색을 등록한다.
- 팔레트가 있는 테넌트는 Program의 큰 `logo_url`보다 레지스트리의
  `headerLogoUrl`을 상단바에서 우선한다.
- 라이트·다크와 1366px·390px 조합에서 로고 모서리 경계, 제목 대비,
  가로 넘침, 홈·메뉴·알림·프로필 동작을 확인한다.
- 좁은 화면에서 제목이 줄어드는 것은 허용하지만 로고가 다른 조작과 겹치거나
  사라지는 것은 허용하지 않는다.

## 4. Phase 2 — 가비아 위임 확인 후

공용 DNS에서 Cloudflare 네임서버가 보이는지 확인한다.

```powershell
Resolve-DnsName -Type NS saebom.com -Server 1.1.1.1
Resolve-DnsName -Type NS saebom.com -Server 8.8.8.8
```

두 조회 모두 Phase 1에서 발급한 값이어야 한다. 가비아 기본
`ns.gabia.*`가 보이면 위임을 다시 확인하는 동안 다른 준비를 계속한다. 두 조회가 맞으면 아래 7절의 Pages·DNS 연결을 바로 실행한다.

## 5. 배포

백엔드와 프론트엔드는 각각 독립 저장소의 정식 배포 경로를 사용한다.

- 백엔드: `.github/workflows/v1-build-and-push-latest.yml`
  - immutable digest 후보
  - 상시 격리 development에서 전용 DB·큐·R2, 운영 자원 접근 거부,
    `/healthz`·`/health`, 이미지 identity, 합성 XLSX/PPT/R2 실사용 smoke
  - development 통과 후보를 임시 격리 preproduction에서 전용 DB migration,
    production settings 경계, health, CDN playback으로 검증
  - 운영 migration
  - ASG/ALB health-gated rolling refresh
  - 배포 후 digest·worker·queue·health 확인
- 프론트엔드: `.github/workflows/quality-gate.yml`
  - typecheck/lint/build/E2E gate
  - GitHub Actions가 Cloudflare Pages의 단일 production deploy owner인지 확인

운영 백엔드 revision에서 신규 도메인의 host/CORS/CSRF와 범용 명령의 호환성을 확인한 뒤 운영 DB를 변경한다. 이미 충족된 경계는 그 revision의 증거를 사용한다. 독립적인 프런트 배포나 기능별 추가 QA가 진행되는 동안 G5와 조건이 충족된 G7을 수행할 수 있다. 고객 로그인 확인에는 실제 서비스 중인 프런트와 백엔드가 모두 호환돼야 한다.

## 6. 운영 DB 프로비저닝

먼저 owner 없이 dry-run을 실행한다. 표시명에 공백이 있으면 따옴표를 유지한다.

```powershell
cd C:\academy\backend
.\scripts\v1\run-api-management-remote.ps1 -Command 'provision_tenant saebom --tenant-id 10 --name "새봄수학" --domain saebom.com --login-title "새봄수학" --login-subtitle "saebom.com" --window-title "새봄수학" --logo-url /tenants/saebom/logo.png --primary-color "#123456" --dry-run'
```

출력의 코드·ID·primary domain이 입력 시트와 정확히 같을 때만 실제 실행한다.

```powershell
.\scripts\v1\run-api-management-remote.ps1 -Command 'provision_tenant saebom --tenant-id 10 --name "새봄수학" --domain saebom.com --login-title "새봄수학" --login-subtitle "saebom.com" --window-title "새봄수학" --logo-url /tenants/saebom/logo.png --primary-color "#123456"'
```

### 운영 등록 시 R2 읽기 자동 설정

전용 도메인과 공유 하위 주소 모두 위 `run-api-management-remote.ps1` 경로를 사용한다.
등록은 운영자 환경의 최신 깨끗한 main에서 실행한다. `--dry-run`과 실패한 DB 명령은
R2에 접근하지 않는다. 실제 `provision_tenant` 성공 뒤 운영자 스크립트가 배포 원본과
공유 잠금을 확인하고 SSM에서 활성 테넌트 ID·코드·두 도메인의 소유 관계, 운영
host/CORS/CSRF, 버킷명을 다시 읽는다. 기존 운영자 Cloudflare 인증으로 동일 계정의
Academy Pages 프로젝트와 두 활성 바인딩을 확인한다. 공유 하위 주소는 G5에서
DNS 공개 전일 수 있다. 동일 계정의 활성 `hakwonplus.com` 영역과 정확한 두 바인딩을
확인한 경우에만 공개 전 `pending`을 허용한다. G6에서 HTTPS를 확인하고 G9 인계
감사에서는 반드시 두 바인딩이 모두 활성 상태여야 한다. 앱이나 워커에 관리 키를 넣지 않는다.

세 버킷의 정책을 먼저 읽고, 누락된 HTTPS 출처에만 위 읽기 권한을 추가한다.
기존 쓰기 규칙을 확장하지 않는다. 저장 직전 재조회, 전체 정책 대조와 각 출처의
GET·HEAD + Range OPTIONS를 통과해야 `TENANT_R2_READ_PASS`가 나온다. 객체 자체의
인증과 테넌트별 키, 서명 URL, 별도 영상 업로드 절차는 그대로 유지한다.

DB 커밋과 외부 정책 변경은 별개다. Pages 활성화 대기, 잠금 경합, 기존 규칙 충돌,
정책 조회·적용 또는 검증 실패 시 G5를 미완료로 두고 현재 상태를 먼저 확인한다.
시간 초과 시 기존 SSM 실행 결과부터 대조한다. 원인을 해소한 뒤 같은 등록 명령을 다시
실행하면 기존 계정과 데이터를 보존하며 누락분만 반영한다. 기존 권한과 충돌하거나
다른 변경이 감지되면 해당 규칙을 검토한다. 기존 정책 전체를 덮어쓰지 않는다.

운영 `audit_tenant_onboarding`도 같은 스크립트로 실행한다. 읽기 전용으로 세 정책과
실제 OPTIONS를 재검사하며 `TENANT_ONBOARDING_AUDIT_PASS`와 `TENANT_R2_READ_PASS`
두 결과가 필요하다. Django 관리 명령 단독 실행은 외부 설정을 수행하지 않는다.
오프라인 회귀 검사는 `scripts/v1/test-tenant-r2-read.ps1`을 사용한다.

### 대표 계정 표준 절차

학원 대표의 이름과 확인한 휴대폰 번호를 함께 입력한다. `prepare_tenant_accounts`와 플랫폼 대표 신규 등록은 해당 회원에게 복구 연락처를 연결한다. 기존 계정은 입력값과 실제 소속·프로필이 일치해야 재개할 수 있다. 알림톡 승인 모드는 복구 준비가 안 되면 계정 준비 트랜잭션을 취소한다. 이어지는 `--require-owner` 검사에서 `owner.recovery`로 연락처와 승인 템플릿을 함께 다시 확인한다. 누락되면 본인 확인 후 플랫폼에서 대표 연락처를 저장하고 재검사한다. 발송 비활성 학원의 설정을 임의로 켜지 않는다. [복구 서비스 계약](../../domain/account-recovery.md#학원-대표-본인-인증)을 참조한다.

공용 로그인 검색은 프런트엔드 운영 테넌트 레지스트리의 이름과 주 도메인을 사용한다. 개설 시 `https://hakwonplus.com/login/<code>`가 해당 학원의 주 도메인 `/login`으로 이동하고 전용 주소에서 새로 로그인하는지 확인한다. 등록되지 않은 코드에서는 인증을 시작하지 않는다. 고객에게는 학원 전용 주소를 안내하고 해당 화면에서 앱을 설치하도록 한다.

G5 감사 후, 검증된 `prepare_tenant_accounts` 명령을 실행할 수 있는 운영 API 관리 경계에서 직접 등록한다. 대상 테넌트 ID·코드·활성 상태, 기본 apex와 보조 `www`, 과금·메시징 모드를 확인한다. 대표자와 요청된 학생·보호자를 한 트랜잭션으로 처리하며, 사용자 브라우저 세션이나 운영자 로그인 토큰 발급·대리 로그인은 필요하지 않다.

입력은 담당자가 제공한 JSON 한 건이다. `owner`에는 `username`과 `password`가 필요하다. `name`과 `phone`은 선택이며 생략하거나 비워 두면 기존 값을 보존한다. 신규 등록 시 테넌트의 대표자 표시명이 비어 있으면 입력한 이름을 쓰고, 이름도 없으면 로그인 ID를 쓴다. 학생도 요청한 경우에만 `student`에 `ps_number`, `name`, `parent_phone`, `initial_password`를 넣는다. 학생 `phone`은 선택이다. 보호자 비밀번호는 별도로 요청할 필요가 없다. 새 보호자는 제품의 초기 비밀번호 정책을 따르며 정책도 지정값도 없으면 명령이 임의 값을 생성한다. 기존 활성 보호자의 자격 증명은 보존한다.

다음은 운영자가 승인된 관리 실행 환경 안에서 **해당 작업 전용 SSM SecureString**의 JSON을 자식 프로세스 stdin에만 전달하는 예다. 관리 경계의 IAM 권한, 실행 대상 revision, 파라미터의 정확한 이름·유형·버전과 대상 테넌트를 먼저 대조한다. 예시의 `parameter_name`, `version`, `tenant_code`, `tenant_id`, `apex`, `billing_mode`, `messaging_mode`는 미리 확인한 비밀값 없는 실행 메타데이터다.

```python
import subprocess
import sys
import boto3

ssm = boto3.client("ssm", region_name="ap-northeast-2")
item = ssm.get_parameter(Name=f"{parameter_name}:{version}", WithDecryption=True)["Parameter"]
if (item["Name"], item["Version"], item["Type"]) != (parameter_name, version, "SecureString"):
    raise RuntimeError("SecureString identity mismatch")
subprocess.run(
    [sys.executable, "manage.py", "prepare_tenant_accounts", tenant_code,
     "--tenant-id", str(tenant_id), "--domain", apex,
     "--billing-mode", billing_mode, "--messaging-mode", messaging_mode],
    input=item["Value"].encode("utf-8"), check=True,
)
```

비밀값을 파일, 명령 인수, 환경변수, 셸 추적, 로그 또는 문서에 넣지 않는다. 일회용 SecureString은 해당 작업의 보존·삭제 절차에 따라 정리한다. 명령은 생성 여부만 출력하고 생성 감사에는 대상 계정 참조와 실행 출처를 남긴다. 동일 원장·학생의 ID, 프로필과 활성 역할이 일치하면 계정은 그대로 유지한다. 확인된 대표 이름과 번호를 다시 제공하면 누락된 복구 연락처 연결만 보완한다. 기존 사용자를 승격하거나 기존 비밀번호를 덮어쓰지 않는다. 신원 충돌이나 학생 생성 실패 시 원장 생성과 감사 기록까지 함께 롤백한다. 담당자는 대상 정보를 대조한 후 재시도한다.

G7 뒤에는 `--require-owner`로 계정 준비를 확인한다. G8의 실제 도메인 인증·대표자 비밀번호 변경·재로그인 및 G9의 인계 감사는 아래 기준을 따른다. G8에서 초기 목록을 확인할 때 직접 등록을 요청한 학생은 승인된 초기 데이터로 대조한다.

#### 인증된 콘솔로 대표 계정을 등록하는 대안

1. 승인된 플랫폼 운영 계정의 기존 브라우저 세션 또는 비밀 저장소를 사용해
   `https://dev.hakwonplus.com/dev/tenants/<tenant-id>`로 이동한다. 플랫폼
   계정 값을 고객에게 다시 요청하거나 작업 기록에 복사하지 않는다.
2. `소유자` 탭에서 대상 테넌트명·ID와 현재 소유자 수를 먼저 확인한다.
3. 소유자가 없을 때만 `+ 소유자 추가`를 열고 고객이 전달한 로그인 ID,
   4~128자의 임시 비밀번호와 선택 항목인 표시명·전화번호를 한 번 입력한다.
4. 생성 뒤 소유자 수가 1 증가했고 해당 행의 역할이 `소유자`인지 확인한다.
5. 개발자 콘솔의 `운영 로그인`(임퍼소네이션)이 아니라 인계 체크포인트가 여는
   실제 커스텀 도메인 `/login`에서 임시 비밀번호로 인증한다.
6. `/admin` 진입 뒤 `비밀번호 변경` 화면이 나오면 초기 인증 통과다. 최종
   비밀번호는 대표자가 직접 정하게 인계한다.
7. 변경 뒤 새 비밀번호로 다시 로그인해 role `owner`, 테넌트 브랜드, 빈 초기
   학생·강의·성적 목록, 다른 테넌트 데이터 미노출을 확인한다.

기존 소유자 행이 있으면 추가 폼을 다시 제출하지 않는다. owner 등록 API는 동일
테넌트·동일 ID가 이미 활성 owner이면 `409 owner_already_registered`로 실패하고
비밀번호·표시명·전화번호·멤버십을 변경하지 않는다. 기존 테넌트 사용자를 owner로
승격할 때는 첫 요청이 `409 owner_promotion_confirmation_required`로 중단된다.
개발자 콘솔에서 현재 역할과 대상 ID를 다시 확인하고 승격을 명시적으로 확인한 두
번째 요청만 멤버십 역할을 `owner`로 바꾼다. 두 요청 모두 기존 비밀번호·표시명·
전화번호·`must_change_password`·`token_version`을 변경하지 않는다. 비활성 계정과
동일 표시 ID가 여러 개인 모호한 계정은 승격하지 않는다. 비밀번호 재설정은 전용
계정 관리 절차에서 대상 원장과 테넌트를 다시 확인한 뒤 수행한다.

기존 원장의 자격 증명을 다시 맞춰야 할 때는 소유자 행의 `비밀번호 재설정`을
사용한다. 콘솔은 `POST tenants/<tenant_id>/owners/<user_id>/password/`에 4~128자의
임시 비밀번호만 보내며, 플랫폼 운영 테넌트의 owner만 실행할 수 있다. API는 대상
테넌트의 활성 owner 멤버십과 활성 사용자 계정을 다시 잠금 확인하고 비밀번호를
바꾼 뒤 `token_version`을 올려 기존 세션을 폐기하고 `must_change_password=true`로
만든다. 학부모·학생·직원 프로필과 멤버십은 변경하지 않으며, 대기 중인 공개 계정
복구 비밀번호는 제거한다. 비활성 계정이나 더 이상 owner가 아닌 계정은 실패
종료한다. 감사 로그에는 `owner.password_reset`과 대상 user ID만 기록하고 비밀번호
원문은 요청 외의 응답·감사 로그·문서에 남기지 않는다.

소유자 목록 조회가 실패하면 콘솔은 0명으로 표시하지 않고 추가 기능을 잠근다.
반드시 `다시 시도`로 실제 목록을 읽어낸 뒤 생성·승격한다. owner 입력은 저장 전
아이디·표시명·전화번호의 DB 길이 제한과 신규 임시 비밀번호 4~128자를 검증하며
잘못된 입력은 400으로 끝나고 부분 사용자나 멤버십을 만들지 않는다. 프로필 수정
감사 로그에는 변경 필드명만 남기고 값은 남기지 않는다. owner 멤버십은 남아
있지만 사용자 계정이 비활성이면 목록에 `계정 비활성`을 함께 표시하며, 이 행을
로그인 가능한 owner 수로 간주하지 않는다.

소유자 목록 응답의 `handoffStatus`가 인계 상태의 서버 단일 계약이다. 값은 비활성
사용자 `account_inactive`, usable password 없음 `password_setup_required`, 최초
비밀번호 변경 대기 `first_login_pending`, 인계 완료 `complete` 중 하나다. 판단 순서는
이 순서대로 fail-closed이며, `isActive`·`hasUsablePassword`·`mustChangePassword`는
기존 소비자 호환과 운영 근거를 위해 함께 제공한다. 개발자 콘솔은 이 값으로 가장
먼저 처리할 owner의 다음 동작과 2단계 진행률을 표시하고, 상태 새로고침으로
대표자의 외부 비밀번호 변경을 다시 읽는다.

신규 owner가 로그인하면 비밀번호 변경을 권유한다. 현재 로그인 세션에서 안내를 미루고 원장 권한으로 업무를 계속할 수 있다. API도 최초 변경 여부로 업무 접근을 차단하지 않는다.
G7의 `--require-owner`는 활성 owner 멤버십 한 건, 활성 사용자와 사용 가능한 비밀번호를 검사한다. G8은 대표자의 실제 변경과 새 비밀번호 재로그인·격리 확인까지 기록한다. G9의 `--require-owner-handoff`는 owner 준비 상태와 `must_change_password=false`를 검사한다. 플래그만으로 변경 주체를 확인할 수 없으므로 대표자의 실제 인계 증거도 보존한다. 비밀번호 원문은 문서·Git·셸 명령·스크린샷·작업 결과에 남기지 않는다.

Program 생성 직후에는 이용기간이 비어 있어 로그인 화면에 이용 연장 안내가 뜬다.
입력 시트에서 확정한 기간으로 공식 구독 명령을 dry-run한 뒤 적용한다. 아래 30일은
예시이며 계약값을 대신하지 않는다.

```powershell
.\scripts\v1\run-api-management-remote.ps1 -Command 'extend_subscription --tenant saebom --days 30 --confirm-live --dry-run'
.\scripts\v1\run-api-management-remote.ps1 -Command 'extend_subscription --tenant saebom --days 30 --confirm-live'
```

적용 결과에서 `subscription_expires_at`과 `next_billing_at`이 함께 설정되고,
로그인 화면의 이용 연장 안내가 사라졌는지 확인한다.

명시적으로 승인된 `exempt` 테넌트는 `extend_subscription`을 실행하지 않는다.
운영 SSM의 `BILLING_EXEMPT_TENANT_IDS`에 정확한 신규 ID만 추가하고 기존 ID를
보존한 뒤 정식 API ASG 교체를 통과한다. 이 모드에서는 만료일과 다음 결제일이
모두 `NULL`이고 runtime `is_subscription_active=True`여야 한다. 설정 파일이나
문서에 tenant별 비밀정보를 넣지 않는다.

메시징은 온보딩 뒤 `messaging_is_active=true`를 기본으로 즉시 사용 가능하게 한다. 대표·관리자는 제품의 **알림톡 전체 사용**에서 직접 중지·재개한다. 제품
메시징은 [messaging-policy.md](../../ssot/messaging-policy.md)의 공용 Solapi 계정과
exact 승인 템플릿을 사용한다. 신규 tenant provider/공급사 키를 만들지
않는다. 학생가입 자동승인과 클리닉 자동승인은 `false`, 영상 동시 세션·디바이스
제한은 `0`으로 먼저 봉인하고 고객별 변경은 기본 온보딩 완료 후 별도 승인으로
적용한다.

알림톡을 요청한 학원에서는 대표 계정 준비 후 `GET /api/v1/messaging/auto-send/`로 실제 저장된 이벤트 설정을 확인한다. 신규 학원에서 설정이 비어 있으면 대표·관리자 자격으로 `POST /api/v1/messaging/provision-defaults/`에 빈 객체를 보내 기본값을 채운다. 응답의 생성·복원 건수와 GET 재조회 결과를 기록한다. 고객이 지운 문구와 직접 정한 연결은 보존한다. 승인 여부와 활성 상태를 이벤트별로 확인하고, 과거 테스트 발송의 전달 결과는 공용 발신 테넌트와 `source_tenant_id`를 함께 지정해 조회한다.

공유 카드에는 실제 고객 명칭과 설명을 지정한다. 운영 `core/program`의 표시명, `core/og-meta`와 실제 도메인이 반환하는 HTML의 제목·설명·로고를 대조한다. 브라우저에서 보는 로그인 화면과 카카오 스크랩 서버가 받는 HTML을 각각 확인한다.

owner 생성 전 G5 읽기 전용 감사를 실행한다. `contract`/`exempt`와
기본 `approved`를 사용하되 고객이 명시적으로 전체 사용을 끈 경우에만 `disabled`로 감사한다.

```powershell
.\scripts\v1\run-api-management-remote.ps1 -Command 'audit_tenant_onboarding saebom --tenant-id 10 --domain saebom.com --billing-mode contract --messaging-mode approved'
```

`TENANT_ONBOARDING_AUDIT_PASS`가 아니면 owner를 만들지 않는다. 실패 key에 해당하는
G1·G3·G5 경계를 고친 뒤 같은 읽기 전용 명령을 다시 실행한다.

## 7. Pages·DNS 활성화

전용 도메인은 4절의 공용 NS 위임을 확인한 즉시 Cloudflare에서 정확한 zone·계정, Pages 프로젝트와 할당된 target, 기존 apex/`www` 레코드를 읽는다. 대상이 일치하고 기존 서비스와 충돌하지 않으면 DB·애플리케이션 배포와 병행해 아래 명령을 실행한다. 기존 운영 서비스를 교체해야 하거나 소유 관계가 불명확한 레코드는 보존하고 해당 대상의 전환 범위를 먼저 확정한다.

```powershell
cd C:\academy\backend
.\scripts\pages-add-custom-domain.ps1 -Domain "saebom.com" -WhatIf
.\scripts\pages-add-custom-domain.ps1 -Domain "saebom.com" -Confirm:$false
```

스크립트는 지정 계정의 활성 zone, 두 공개 DNS의 NS 위임, Pages 프로젝트의 할당 주소를 확인한다. apex와 `www` 양쪽을 먼저 조회해 충돌하는 라우팅 레코드가 있으면 기존 상태를 보존하고 중단한다. 누락된 Pages 등록과 `academy-frontend-26b.pages.dev` 대상의 proxied CNAME만 생성한다. 각 호스트의 `PagesStatus`와 `ProxiedCname` 출력은 공급사에서 다시 읽은 값이다. 전용 인증서 발급이 진행 중이면 발급 후 HTTPS를 다시 확인한다.

연결 뒤 공용 NS와 Pages 등록 상태, apex/`www`의 proxied CNAME 대상을 다시 읽고 두 호스트의 HTTPS 인증서를 확인한다. DNS·TLS가 먼저 준비돼도 계정과 역할별 화면이 확인되기 전까지는 고객 로그인 준비 중으로 기록한다.

## 8. 완료 검증과 G9 봉인

```powershell
Resolve-DnsName -Type NS saebom.com -Server 1.1.1.1
curl.exe -sS -o NUL -w "%{http_code}`n" https://saebom.com/login
curl.exe -sS -o NUL -w "%{http_code}`n" https://www.saebom.com/login
```

다음 항목을 모두 확인한다.

- apex와 `www`가 HTTP 200
- 인증서 정상
- 제목·favicon·OG·PWA manifest가 해당 브랜드
- 데스크톱 1366px·모바일 390px 로그인 화면
- 로고가 페이지 배경·로그인 패널과 시각적으로 이어지고 흰 공용 카드에 고립되지 않음
- 관리자·선생·학생·학부모의 라이트·다크 공용 헤더에서 로고가 네모 사진처럼
  고립되지 않고, 헤더 전용 에셋·팔레트가 적용됨
- 대표 계정 로그인과 최초 비밀번호 변경
- 로그인 후 역할이 owner
- 새 테넌트의 학생·강의·성적 목록이 비어 있음
- 다른 테넌트 데이터가 보이지 않음
- 백엔드 `/healthz`, `/health` 정상
- 신규 apex와 `www`에서 browser 형태 R2 PUT 200, 정확한 ACAO·ETag 노출,
  multipart abort 뒤 임시 객체 0

프론트 가용성 스크립트로 신규 URL만 좁게 재검증할 수 있다.

```powershell
cd C:\academy\frontend
$env:TENANT_AVAILABILITY_URLS = "https://saebom.com/login,https://www.saebom.com/login"
pnpm verify:tenant-availability
Remove-Item Env:TENANT_AVAILABILITY_URLS
```

마지막으로 owner 인계 포함 감사 명령을 실행한다. G5와 동일한 과금·메시징
모드를 유지하며 `--require-owner --require-owner-handoff`를 추가한다.

```powershell
cd C:\academy\backend
.\scripts\v1\run-api-management-remote.ps1 -Command 'audit_tenant_onboarding saebom --tenant-id 10 --domain saebom.com --billing-mode contract --messaging-mode approved --require-owner --require-owner-handoff'
```

G9 완료 증거에는 `TENANT_ONBOARDING_AUDIT_PASS`, `TENANT_R2_READ_PASS`, backend/frontend 배포 revision,
DNS·HTTPS, R2 probe, 1366/390 역할별 화면, 합성 QA tenant/user/object 0 readback을
함께 연결한다. 하나라도 없으면 “부분 완료”이며 신규 테넌트 운영 완료로 보고하지
않는다.

## 9. 실패 시 중단·복구

| 증상 | 확인·조치 |
|---|---|
| NS가 가비아 값 | 가비아 저장/전파 대기. Pages 실제 실행 중단 |
| Cloudflare 1014/1016 | `get-zone-dns.ps1`로 apex/`www`와 Pages target 확인 |
| CORS/CSRF 오류 | 배포된 backend revision과 `prod.py` 두 origin 확인 |
| tenant required/404 | 운영 DB의 `TenantDomain` apex/`www`와 활성 상태 확인 |
| 다른 학원 브랜딩 | frontend registry hostname/code/ID 확인 |
| 다른 학원 데이터 노출 | 즉시 도메인 비활성화 후 tenant isolation incident로 처리 |
| 소유자 0명 | 대상 tenant ID 재확인 후 G5 후 관리명령으로 원장과 요청된 학생·보호자 직접 등록 |
| 소유자는 있으나 로그인 실패 | ID를 재생성하지 말고 대상 도메인·테넌트와 계정 활성 상태 확인 |
| 로그인 후 비밀번호 변경 화면 | 정상 초기 인증 상태. 대표자에게 최종 비밀번호 설정 인계 |
| 개발자 콘솔 임퍼소네이션만 성공 | 실제 비밀번호·도메인 인증 증거가 아니므로 G8 미완료 |
| `owner.credential_ready` 실패 | 계정을 재생성하지 말고 활성 owner의 비밀번호 설정 상태를 개발자 콘솔에서 확인 |
| `owner.handoff_complete` 실패 | 대표자의 커스텀 도메인 로그인과 최초 비밀번호 변경을 인계하고 완료 후 감사를 재실행 |
| `TENANT_ONBOARDING_AUDIT_FAILED` | 출력된 key의 G1·G3·G5·G7·G8 소유 경계로 돌아가 수정. 감사 명령은 데이터를 고치지 않음 |
| 영상만 네트워크 오류 | API presign 성공 여부와 별개로 R2 bucket CORS의 apex/`www`, ACAO, ETag를 직접 확인 |

관련 스크립트:

| 용도 | 경로 |
|---|---|
| zone 생성·NS 재조회 | `scripts/add-cloudflare-zone.ps1` |
| Cloudflare 전체 NS 조회 | `scripts/get-cloudflare-nameservers.ps1` |
| Pages·CNAME 활성화 | `scripts/pages-add-custom-domain.ps1` |
| zone 레코드 조회 | `scripts/get-zone-dns.ps1` |
| DB 범용 프로비저닝 | `python manage.py provision_tenant` |
| 신규 테넌트 최종 감사 | `python manage.py audit_tenant_onboarding` |
| 운영 Django 명령 | `scripts/v1/run-api-management-remote.ps1` |
