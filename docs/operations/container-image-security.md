# 컨테이너 이미지 보안 게이트

운영 후보 이미지는 immutable ECR digest로 식별하며 persistent development보다
먼저 기본 ECR scan을 완료해야 한다. 실행 정본은
`.github/workflows/v1-build-and-push-latest.yml`과
`scripts/v1/ecr-critical-scan-gate.py`다.

## 2027-01-01 glibc u6 High 두 건의 한시 수용

2027-01-01 사용자는 환경 설정과 문자 변환에 따른 메모리 손상·코드 실행 위험,
대상과 기한, 나머지 차단 유지 및 수정 시 회수 조건을 확인하고
**“두 건만 위 범위·기한으로 허용하고 배포 진행”**이라고 승인했다.
근거는 같은 날 작업 지침 조정 대화 `01a2cf45-4cef-7653-904a-b924560da43d`의
해당 문답이다. [High 정책](../ssot/ecr-high-risk-baseline.json)은 공통 기반,
API, 영상·메시징·AI CPU·Tools 워커 여섯 저장소에서만 아래 두 High를
정확히 `glibc / 2.41-12+deb13u6`에 한해 수용한다. 저장소별 상한은 2다.
**2027-01-08 09:00 KST부터 만료**된다. UTC 기준 `expiresOn`은
`2027-01-07`이며 자동으로 연장하지 않는다.

- [CVE-2026-146837](https://security-tracker.debian.org/tracker/CVE-2026-146837)의
  경우 언어 설정과 메시지 카탈로그에 대한 제어가 겹치면 서비스 장애나 코드
  실행 위험이 있다. #1010의 개발자 메일 변경은 언어 환경을 설정하지 않는다.
- [CVE-2026-146838](https://security-tracker.debian.org/tracker/CVE-2026-146838)의
  경우 특정 문자 변환에서 메모리 손상 위험이 있다. 기본 로케일은 해당 조건에
  해당하지 않으나 문서·미디어 처리 등 네이티브 변환 전체의 비도달성은 미확인이다.

1월 1일 12:31~12:32 KST에 [실패한 #1010 후보](https://github.com/guswls3028-art/academy-backend/actions/runs/52872147227)의
서비스 다섯 개와 직전 성공 manifest `0a1284260b`의 서비스 다섯 개, 재사용
기반 `sha256:06445a0b796a5ae2fee515f46bac5e340f79966b968adc5ade98b54f8d4726dd`를
digest로 재검사했다. 11개 모두 COMPLETE, 위 두 High와 Critical 0건이었다.
ARM64 이미지 설정은 모두 `appuser`, `LANG=C.UTF-8`이었다. 실행 시 환경
재설정이나 하위 프로세스까지 강제하는 통제는 아니므로 잔여 위험이 있다.

다른 CVE·패키지·버전, Critical 차단과 glibc 교체·취약 입력 재현 보류는
유지한다. 새 후보 여섯 digest의 신선한 검사, 격리 개발 실사용과 정리,
사전 운영 및 임시 인스턴스 종료, 운영 승인·순차 교체·실제 반영 검증은 그대로
수행한다. 공식 수정판을 적용하는 변경에서 즉시 두 항목을 삭제하고 상한을
0으로 복원한다. 기반과 다섯 서비스를 다시 빌드해 여섯 검사 결과를 확인한다.
수정판 적용 전 만료되면 기존 게이트가 배포를 차단한다.

### OCR 런타임의 ICU 76 의존성 제거

2026-12-26 [후보 검사](https://github.com/guswls3028-art/academy-backend/actions/runs/51908955810)에서
Debian trixie의 `icu 76.1-4`가 [CVE-2026-137326](https://security-tracker.debian.org/tracker/CVE-2026-137326)으로 차단됐다.
운영 API 패키지의 의존성과 동적 연결을 읽기 전용으로 대조했다.
`tesseract` 실행 파일과 `libtesseract.so.5`는 ICU를 사용하지 않는다.
학습 도구 `combine_lang_model`, `set_unicharset_properties`, `text2image`,
`unicharset_extractor`가 ICU를 불러온다. 앱에서 이 네 명령을 호출하는 경로는 없다.

빌더는 서명 검증한 기존 Tesseract 소스를 그대로 빌드·검사한다. Debian 패키지
조립 직전에 이 네 학습용 명령과 매뉴얼만 제외하고 실제 공유 라이브러리 의존성을
다시 생성한다. 두 패키지에 ICU 의존성이나 제외한 파일이 남으면 실패한다.
API·AI CPU는 GLib을 직접 설치하지 않는다. 전이 의존성으로 설치되면 기존 최소 버전
검사를 적용하고 패키지가 없으면 동적 라이브러리 캐시에도 GLib이 없는지 확인한다.
Tools는 기존 GLib 설치와 검증을 유지한다.
빌더의 개발 라이브러리는 실행 이미지에 복사하지 않는다.

API·AI CPU·Tools는 최종 패키지와 시스템 라이브러리 경로에 ICU 76이 남아 있으면
이미지 생성을 중지한다. 빌더와 세 실행 이미지는 CLI, ABI, 영문과 한글 OCR,
한영 혼합 모드의 단어 단위 TSV 출력을 검사한다. ECR 허용 범위와 필수 릴리스
검증은 그대로 유지한다. 실패하면 기존 운영 이미지를 유지하고 의존성과 각 실행
검사 결과를 확인한 뒤 새 후보로 재검증한다.

### shadow 보안 업데이트 DSA-6714-1

2026-12-16 [성적 취합 후보 검사](https://github.com/guswls3028-art/academy-backend/actions/runs/49670234879)에서
Debian trixie의 `shadow 1:4.17.4-2`가 [CVE-2026-150246](https://security-tracker.debian.org/tracker/CVE-2026-150246)로 차단됐다.
공통 이미지의 각 빌드 단계와 Tools의 CUPS 빌드에서 `upgrade-apt.sh`가 서명된 패키지 목록으로
`passwd`와 `login.defs`를 함께 갱신한다. 두 패키지의 소스 버전이 같고
`1:4.17.5-0+deb13u1` 이상이어야 한다. ARM64 실행 검사에서도 두 버전과
`appuser`의 실행 UID 1000을 확인한다. 여섯 이미지의 ECR 검사에서 High와 Critical이
각각 0건이어야 승격한다.

### glibc 보안 업데이트 DSA-6693-1

2026-12-10에 기존 AI 워커 이미지를 다시 검사한 결과 `glibc 2.41-12+deb13u5`에서
High 두 건이 검출됐다. Debian trixie의 두 취약점 수정 버전은
`2.41-12+deb13u6`이다. [CVE-2026-84243](https://security-tracker.debian.org/tracker/CVE-2026-84243) · [CVE-2026-136270](https://security-tracker.debian.org/tracker/CVE-2026-136270)

공통 이미지 빌드에서 서명된 패키지 목록을 갱신하고 `libc6`와 `libc-bin`을 함께 설치한다.
빌드와 ARM64 실행 검사 모두 두 패키지의 버전 일치와 수정 버전 이상을 요구한다.
새 후보는 여섯 이미지 각각의 ECR 검사에서 High와 Critical 0건을 확인한 뒤 승격한다.

### util-linux 2.41.6 호환 빌드

12월 2일 검증 이미지 5개에서 Debian `util-linux 2.41.5-0+deb13u1`의
CVE-2026-76642, CVE-2026-78408, CVE-2026-78409, CVE-2026-78410이 High로
보고됐다. 검증 이미지 세트 발행이 중단됐고 해당 실행의 임시 태그 5개를 정리했다.
[검증 실행](https://github.com/guswls3028-art/academy-backend/actions/runs/46767339209)

공통 이미지는 공식 2.41 유지보수판과 trixie의 기존 Debian 패키징을 조합한다.
`build-util-linux.sh`가 두 소스의 SHA-256과 Debian이 배포하는 업스트림 키로
서명을 확인한다. 안정판에서 가져온 패치 두 개는 2.41.6에 이미 포함됐음을
대조한다. ARM64에서 확인된 누락 헤더와 후속 보안 수정을 포함한 공식 유지보수 브랜치의
변경분(`ba905a187495`까지)을 SHA-256으로 고정해 적용한다. Debian 패키지 빌드와
단위 검사는 일반 사용자로 실행한다. ARM64 빌드 컨테이너에서 seccomp 필터가
활성화된 경우 배포판 setarch로 같은 사용자·옵션을 먼저 검사한다. 전체 옵션 변경이
정확히 EPERM으로 거부된 환경에서만 해당 하위 검사의 마지막 명령 대신 동일한 거부를
기대한다. 새 바이너리의 옵션별 출력과 전체 패키지 검사는 유지하며 권한은 추가하지 않는다.
[공식 릴리스](https://github.com/util-linux/util-linux/releases/tag/v2.41.6) · [Debian 패키지 상태](https://security-tracker.debian.org/tracker/source-package/util-linux)

런타임은 기존에 설치된 이 소스의 패키지를 같은 빌드에서 교체한다.
`verify-util-linux.sh`는 각 패키지의 원본 버전, APT 의존성, 파일시스템 조회와
파일 잠금을 확인한다. 배포에는 여섯 이미지의 완료 스캔과 기존 격리 실사용 검사가 필요하다.

공통 이미지의 Cyrus SASL 패키지 두 개는 Debian의 2026-11-14 보관본에서 받는다.
sid 목록에서 검토된 버전이 교체된 뒤에도 같은 바이너리를 빌드에 사용하기 위한 설정이다.
임시 다운로드 목록의 서명과 패키지 버전 `2.1.28+dfsg1-12`, arm64·amd64별
SHA-256, 기존 라이브러리 심볼을 검사한다. [Debian 보관본](https://snapshot.debian.org/archive/debian/20261114T090000Z/dists/sid/)

후보 빌드 전에 `prepare-build`가 배포 잠금을 갱신하고 여섯 ECR 저장소를
이름으로 한 번에 조회한다. 모두 `IMMUTABLE_WITH_EXCLUSION`, 단 하나의
`WILDCARD=latest` 예외, `scanOnPush=true`이면 쓰기 없이 빌드를 진행한다.
설정이 다른 항목만 수정하고, ECR이 저장소 부재를 보고하면 개별 조회로
확인한 누락 저장소만 생성한다. 변경 후에는 여섯 저장소를 다시 조회한다.
조회 권한 오류, 응답의 저장소 이름 불일치, 복구 후의 설정 불일치는 빌드를 차단한다.

## 2026-11-25 glibc stable 수정 검증 및 High 예외 종료

Debian trixie stable의 `glibc 2.41-12+deb13u5`는
[CVE-2026-19499](https://security-tracker.debian.org/tracker/CVE-2026-19499)와
[CVE-2026-5435](https://security-tracker.debian.org/tracker/CVE-2026-5435)의 공식 수정판이다.
공식 InRelease 서명, ARM64 패키지 목록과 바이너리 SHA-256, 패키지 메타데이터 및
AArch64 ELF를 확인했다. 탐지 감소만으로 예외를 종료한 것이 아니다.

[정규 배포 45490658504](https://github.com/guswls3028-art/academy-backend/actions/runs/45490658504)의
source는 `352df7e7c382dbf017de4f3a055a882eea51d5fd`다.
[운영 성공 manifest](https://github.com/guswls3028-art/academy-backend/blob/6e9b9baae1dad7008fc749dc80d3289ae8175a2b/docs/reports/release-manifest.latest.json)의
여섯 immutable ARM64 이미지에서 manifest/config와 패키지 변경 레이어의 SHA-256을
검증하고 최종 dpkg 상태의 `libc6`·`libc-bin`이 모두 `2.41-12+deb13u5`임을 읽었다.
운영 ASG·Batch digest를 같은 이미지에 연결했으며, 운영 컨테이너 안에서 별도
취약 입력 재현이나 패키지 교체를 실행하지 않았다. 여섯 COMPLETE scan은
High 0·Critical 0이다.

동일 후보의 격리 개발 저장·실제 인코딩과 production 자원 접근 거절,
preprod CDN 재생·임시 인스턴스 종료, 운영 API/DB·영상 재생 및 영향 OMR 읽기
검증을 재사용한다. 합성 개발 자료는 잔여 객체·tenant·user 모두 0이며 공유 운영
잠금 반환을 확인했다.

따라서 `glibc / 2.41-12+deb13u4`의 두 exact 예외를 High 정본에서 제거한다.
기존 exact identity 건수 계약에 맞춰 여섯 저장소의 High 상한도 2에서 0으로
축소한다. 두 finding이 다시 나타나거나 다른 High/Critical이 검출되면 후보는
실패한다. 10월 21일 무기한 승인은 만료 처리하지 않고 아래 이력으로 보존한다.
SASL 수용, 기존 native/platform HOLD와 새 후보의 필수 릴리스 검증은 변경하지 않는다.

## 보안 스캔으로 배포가 멈춘 경우

배포 담당자는 실패한 실행·단계와 이미지별 저장소·digest·CVE·패키지·버전을
공유 배포 기록에 남기고, 원인 해소를 우선 맡는다. 새 앱 변경의 준비 검사와
서버 변경에 의존하지 않는 배포는 검증된 런타임 및 기존 슬롯 조건에 맞춰 진행한다.
현재 진행 중인 실사용 검사와 운영 이용을 먼저 보호한다.

배포판 패키지와 공식 업스트림 태그를 함께 확인한다. 수정 PR을 닫았거나
별도 브랜치에 반영한 경우 지원 중인 유지보수 브랜치의 정확한 커밋과
조상 관계를 확인한다. 지원되는 패키지와 수정 커밋을 찾으면 호환성 및
출처를 검증하고, 새 후보에서 여섯 이미지의 최신 완료 스캔과 기존 실사용
절차를 수행한다. 차단이 지속되면 담당자, 확인한 출처와 다음 확인 조건을
남기고 기존 복구 감시에 연결한다.

## 2026-12-06 Debian 보안 패키지로 OpenSSL 교체

공통 base의 OpenSSL은 Debian 13 보안 패키지 `3.5.10-1~deb13u1`을 사용한다.
[중단된 릴리스](https://github.com/guswls3028-art/academy-backend/actions/runs/47618686432)의
AI 이미지에 검출된 High 9건이 이 패키지에서 수정됐다. [Debian DSA-6682-1](https://security-tracker.debian.org/tracker/DSA-6682-1)

`fetch-fixed-openssl.sh`는 날짜가 고정된 보안 저장소의 서명과 InRelease SHA-256을
검증하고 같은 버전의 CLI, 라이브러리, legacy provider와 개발 헤더를 받는다.
이 과정으로 이전 유지보수 스냅샷의 네이티브 소스 빌드를 대체한다. 런타임은
세 패키지의 버전, provider 로딩, Python TLS와 libcrypto ABI를 검사한다.
출처와 인덱스 체크섬은 기존 `openssl-build.json` 위치에 기록한다.
후속 릴리스는 여섯 이미지의 완료 스캔 및 기존 격리 개발·preprod 검증을 거친다.

## 2026-11-24 OpenSSL 3.5 유지보수 스냅샷 (이전 구성)

[배포 44934386925](https://github.com/guswls3028-art/academy-backend/actions/runs/44934386925)의
완료 스캔은 기존 `openssl / 3.5.7-1~deb13u3`에서 신규 High 7건을 검출했다.
공식 [OpenSSL 3.5 유지보수 커밋](https://github.com/openssl/openssl/commit/1ad851363d5b8588b0d40edcc045fd633e93f0c2)에는
해당 일곱 건의 수정이 포함됐다. [Debian 보안 추적기](https://security-tracker.debian.org/tracker/source-package/openssl)에는
stable 패키지의 해당 수정이 아직 게시되지 않아 공통 base를 3.5 유지보수 소스로 빌드한다.

`docker/native-security/build-openssl.sh`는 해당 소스와 Debian stable
`3.5.9-1~deb13u1` 패키징의 SHA-256을 대조한다. 기존 Debian 아키텍처 설정,
패치, 패키지 이름과 공유 라이브러리 ABI로 빌드하며 Debian의 네이티브
테스트와 심볼 검사를 적용한다. 설치 버전의 `~dev20261124+git1ad85136` 표기는
유지보수 스냅샷을 식별한다. 런타임에는 같은 소스로 빌드한 CLI, 공유 라이브러리,
legacy provider를 설치하고 Python TLS 런타임과 provider 로드를 확인한다.
출처와 체크섬은 이미지의
`/usr/local/share/academy/native-security/openssl-build.json`에 보존한다.

정식 후보는 독립된 새 여섯 개 digest에 기존 ECR 정책을 적용한다.
다른 신규 보고나 스캐너의 패키지 판정은 새 scan으로 확인한다.
정식 Debian 호환 수정판이 게시되면 동일 ABI, 패키지 식별과 운영 경로를
검증한 뒤 패키징 대체 범위를 다시 결정한다.

## 2026-11-24 Kerberos stable 보안 갱신

[QA 이미지 45386280631](https://github.com/guswls3028-art/academy-backend/actions/runs/45386280631)의
새 base 완료 스캔에는 이전 OpenSSL 항목이 없었고, 기존
`krb5 / 1.21.3-5+deb13u1+academy1`에서 High 6건이 검출됐다.
[DSA-6650-1](https://security-tracker.debian.org/tracker/DSA-6650-1)은
`CVE-2026-112314`, `CVE-2026-112320`–`CVE-2026-112323`,
`CVE-2026-119079`의 stable 수정판을 `1.21.3-5+deb13u2`로 명시한다.

`build-krb5.sh`는 공식 보안 소스의 해시와 동일 버전의 signed APT 패키지로
클라이언트 라이브러리 네 개를 함께 갱신한다. stable 보안 패치와 이전
`krb5_rd_cred` 수정 두 건을 적용해 `1.21.3-5+deb13u2+academy1`을 만든다.
기존 공개 심볼, 패키지 간 버전 의존성과 Kerberos/GSSAPI 실행 검증을 유지한다.
수정 후보의 정확한 새 digest에서 기존 ECR 정책을 다시 실행한다.

## 2026-11-13 PostgreSQL 클라이언트 라이브러리 수정

배포 후보의 ECR scan이 Debian trixie `libpq5`의 source package인
`postgresql-17 / 17.11-0+deb13u1`에서 신규 High 38건을 검출했다. Debian sid의
공식 수정 패키지 `libpq5`와 `libpq-dev` `18.7-1` 두 개만 임시 APT 목록에서
서명 검증 후 내려받고, arm64·amd64별 SHA-256과 패키지 메타데이터를 검증한다.
APT 목록은 [2026-11-14 Debian snapshot](https://snapshot.debian.org/archive/debian/20261114T090000Z/)을 가리킨다.
이 보존본의 목록 만료 검사는 해당 임시 소스에서만 해제하며 Debian 서명과
두 패키지의 기존 체크섬 검증을 유지한다.
런타임에는 `libpq5`만 설치하며 나머지 APT 패키지는 기존 trixie 소스를 사용한다.
[차단된 배포](https://github.com/guswls3028-art/academy-backend/actions/runs/43398146196) ·
[PostgreSQL 보안 릴리스](https://www.postgresql.org/about/news/postgresql-187-1712-1616-1520-1425-and-19-rc-2-released-3442/)

Psycopg는 기존 2.9.12를 소스에서 빌드해 수정된 시스템 `libpq`에 연결한다. 공통
base와 운영 서비스 다섯 이미지에서 `verify-libpq.py`로 빌드·실행 버전과 실제
로드된 파일의 패키지 소유권을 확인한다. 모든 이미지의 완료 ECR scan, 격리 개발의
DB 연결, preprod, 운영 rolling 검증을 통과해야 한다. 운영 RDS 버전 변경과
High/Critical 허용 정책 변경은 이 배포 범위에 포함하지 않는다.

## 2026-11-09 ECR High 허용 목록 축소

운영 성공 manifest `bc176407086733bffcbdb8ecae5cca37dd40e192`의 이미지 여섯 개와
실패한 후보의 서비스 이미지 다섯 개를 ECR digest로 재스캔했다. 후보가 재사용한
공통 base는 운영 manifest와 동일한 digest다. 20:34:57~20:35:28 KST에 전부
`COMPLETE`를 확인했다. 각 digest의 Critical은 0건이고 High는 이전에 승인된
`CVE-2026-19499`와 `CVE-2026-5435` 두 건이다. [실패한 후보 실행](https://github.com/guswls3028-art/academy-backend/actions/runs/42458212082)

운영 스캔에서 사라진 항목의 검토 절차에 따라 만료된
`CVE-2026-84243 / glibc / 2.41-12+deb13u4`를 허용 목록에서 삭제하고 여섯
저장소의 High 상한을 3에서 2로 낮춘다. 이 항목이 High 또는 Critical로 다시
검출되면 후보는 격리 개발 진입 전에 실패한다. 새 후보는 여섯 digest의
신선한 완료 스캔과 이후 릴리스 검증을 거친다.

Debian trixie는 해당 glibc 버전을 여전히 취약한 상태로 기록한다. 공격 전제와
잔여 위험은 아래 최초 승인 기록에 있으며, glibc 교체와 취약 입력 재현은 기존
HOLD 범위에 속한다. [Debian 보안 추적기](https://security-tracker.debian.org/tracker/CVE-2026-84243)

## 2026-11-05 APT stable 보안 수정

영상 이어보기 PR736의 배포41983409246은 후보 scan에서 신규 High
`CVE-2026-109518 / apt / 3.0.3`을 발견해 development 전에 중단됐다.
[Debian DSA-6607-1](https://lists.debian.org/debian-security-announce/2026/msg00526.html)과
[공식 tracker](https://security-tracker.debian.org/tracker/CVE-2026-109518)는
trixie-security의 `3.0.4`를 수정본으로 기록한다. 악성 mirror 또는 통신 경로가
APT 다운로드의 redirect와 retry를 이용하면 검증되지 않은 패키지가 설치될 수 있다.

기존 Python digest의 공통 builder·runtime과 Tools의 별도 CUPS builder는
다른 패키지 설치 전에 `upgrade-apt.sh`로 `apt`와 `libapt-pkg7.0`을 공식
`3.0.4`로 설치한다. 이 최초 update/install에는 `Acquire::Retries=0`을 지정해
구버전의 취약한 retry 경로를 막는다. 설치된 두 패키지의 exact version과 source
`apt`, 패키지 의존성을 검증한 뒤 기존 빌드를 계속한다. mirror에 수정본이 없거나
버전·source·의존성이 맞지 않으면 빌드를 중단한다. 패키지 metadata는 보존한다.

공통 base를 상속하는 다섯 서비스에도 같은 수정이 전달된다. native 이미지 계약은
`verify-fixed-libs.sh`에서 설치 결과와 의존성을 재검증하며, 여섯 exact candidate의
fresh COMPLETE scan과 격리 development·preprod·임시 서버 종료·운영 승인·rolling·
runtime readback을 모두 요구한다. 기존 High/Critical 수용 정책과 HOLD는 유지한다.
이 절은 빌드 계약이며 해당 후보의 배포 완료를 뜻하지 않는다.

## 2026-11-02 SQLite 공식 수정 라이브러리 소스 계약

새 scan의 `CVE-2026-119373`, `CVE-2026-119374`, `CVE-2026-119379`는
[Debian tracker](https://security-tracker.debian.org/tracker/source-package/sqlite3)에서
trixie `3.46.1-7+deb13u2`와 sid `3.53.4-2`가 미수정이다.
공식 수정이 포함된 [SQLite 3.54.1](https://sqlite.org/releaselog/3_54_1.html)을
기존 공통 base의 native `.deb` 경로로 빌드한다. 이는 소스 계약이며 이미지 빌드,
fresh scan, 격리 실사용 및 운영 readback을 대신하는 배포 완료 증거가 아니다.

- `build-sqlite.sh`는 공식 canonical `sqlite-src-3540100.zip`의 SHA-256·공식
  SHA3-256·manifest source ID를 고정한다. 기존 옵션을 parser 생성에도 전달해
  amalgamation을 생성하고 그 hash를 기록한다. 미리 생성된 amalgamation에
  옵션 문자열만 추가하는 방식은 UPDATE/DELETE LIMIT를 보존하지 못한다.
  Tcl·개발 헤더는 builder에서만 사용한다. 배포판·Python base
  digest·glibc·APT source는 유지하며 SQLite shared library만 교체한다.
- 기존 stable 라이브러리의 전체 export·SONAME·컴파일 옵션을 먼저 기록한다.
  같은 버전 Debian 개발 패키지의 원본 헤더 선언과 실제 export의 교집합을
  공개 ABI로 분류하며, 공개 변수·session API도 포함한다. 그 밖의 export는
  hash가 고정된 원래 3.46.1 소스의 `SQLITE_PRIVATE` 선언을 확인해야 한다.
  미분류 항목은 실패하고 변경된 내부 export 목록도 빌드 기록에 남긴다.
  compiler 식별 문자열을 제외한 기존 옵션은 값까지 보존하고, 삭제된 옵션·공개 심볼,
  `libsqlite3.so.0` 변경 또는 FTS5/threading 축소는 빌드를 실패시킨다.
  새 공개 심볼은 허용한다. 정상 in-memory SQL·FTS5 생성/쓰기/검색과, 기존
  session extension이 있으면 정상 생성한 changeset 적용만 검사한다.
  기존 UPDATE/DELETE ORDER BY LIMIT·view ROWID 옵션도 정상 SQL로 확인하므로
  컴파일 옵션 문자열만 남고 실제 parser 기능이 빠진 후보는 통과하지 않는다.
  손상된 DB나 취약점 재현 입력은 사용하지 않는다.
- 패키지는 실제 upstream 버전의 `libsqlite3-0 / Source: sqlite3 /
  3.54.1-1+academy1`이며 CLI는 포함하지 않는다. 버전 문자열만 바꾸거나
  scanner용 metadata를 제거하지 않는다. baseline과 새 라이브러리 hash를
  패키지에 보존한다.
- 공통 base 및 다섯 서비스의 마지막 OS 패키지 처리 뒤에는 exact package·source,
  library hash·C API source ID·기존 심볼/옵션과 Python `_sqlite3`의 실제 연결을
  재확인한다. Messaging은 Python 의존성 설치 뒤 확인한다. 설치 단계에서 이전
  라이브러리가 돌아오거나 다른 Python SQLite에 연결되면 이미지 빌드를 중단한다.
- 라이브러리 교체 자체는 기존 보안 수용 정책을 변경하지 않았다. 배포 후 종료한
  SQLite 예외는 아래 기록을 따른다. 다른 CVE 또는 새 패키지 버전의 finding은
  이전 exact 승인을 승계하지 않는다. 여섯 fresh COMPLETE scan, native arm64/amd64,
  기존 development/preprod·운영 검증을 모두 통과해야 한다. 호환성 실패는
  원인을 수정하고 재검증하며 실패 조건을 완화하지 않는다.

소스 검증은 `tests/test_native_sqlite_security.py`, 빌드 검증은
`verify-sqlite.py`, 최종 공통 native 검증은 `verify-fixed-libs.sh`가 소유한다.

## 2026-11-02 배포 후 SQLite 한시 예외 종료

배포 [41337097224](https://github.com/guswls3028-art/academy-backend/actions/runs/41337097224)의
소스 `64dba2aece826d53a51641ecfd9b4b0cdbbda6a1`은 공식 production 성공과
운영 반영·소유 자원 정리를 완료했다. 공통 base와 다섯 서비스의 exact digest에
연결된 여섯 COMPLETE scan은 각각 기존 glibc High 3건·Critical 0건이며,
`CVE-2026-119373`, `CVE-2026-119374`, `CVE-2026-119379`,
`CVE-2026-119586`은 관측되지 않았다. 배포된 native 패키지는 위 소스 계약의
`3.54.1-1+academy1`이다. 이는 해당 후보의 관측 결과이며 CLI 취약점의 보편적
수정·비도달성이나 이후 후보의 안전을 선언하지 않는다.

따라서 `ecr-high-risk-baseline.json`에서 이전 exact identity
`CVE-2026-119586 / sqlite3 / 3.46.1-7+deb13u2` 한 건을 제거하고 기존 여섯
저장소의 High 상한을 4에서 3으로 되돌린다. 기존 glibc 세 항목은 내용·범위·기한을
그대로 보존하며 Critical 정책·기존 HOLD도 변경하지 않는다. 원래 승인과 거부
이력은 다음 절에 보존한다. 라이브러리 재업그레이드나 새 위험 수용은 없다.
운영 데이터와 이미지에는 변경을 가하지 않으며, 정책 적용 후에는 이전 SQLite
identity가 다시 나타나도 차단한다. 새 버전의 SQLite finding도 자동 승계하지 않는다.
이전 이미지로 되돌리는 경우에도 fresh scan과 현재 정책을 통과해야 한다.

증거는 workspace `_artifacts/backend716-01a1954c/release-evidence.json` 및
같은 경로의 `deploy-41337097224/` 아래 `release-manifest.successful.json`,
`all-six-image-scan-readback.json`, `academy-*-scan.json`,
`live-probes.sanitized.json`, `ownership-close-readback.json`에 보존한다.
독립 exact digest 감사는 `_artifacts/deploy-resume-01a18f8d/scan64dba-root-audit.json`이다.
정책 검증은 `tests/test_ecr_critical_scan_gate.py`가 여섯 저장소의 glibc 세 항목
허용, 상한 3, 이전·새 SQLite identity 거부, glibc 기한 및 Critical 차단을 확인한다.

이 JSON 변경은 Markdown 전용 변경이 아니므로 필수 CI 전체를 유지한다.
main 반영은 `v1-build-and-push-latest.yml`을 시작하고 새 scan 정책을 적용한다.
이 변경 자체는 Docker/native 입력을 바꾸지 않지만, 실제 이미지 재사용·빌드와
rollout은 당시 누적 diff 및 기존 워크플로가 결정한다. 배포 담당자가 다른 릴리스와
통합 시점을 정하며 기존 release lock·승인·실사용·cleanup 게이트는 생략하지 않는다.

<a id="sqlite-delegated-review-20261101"></a>

## 2026-11-01 OMR 복구 배포의 SQLite 한시 결정 (종료 이력)

다음은 당시 승인 범위와 근거를 보존한 기록이다. 위 2026-11-02 종료 이후의
현재 정책은 SQLite 예외를 허용하지 않는다.

OMR 복구 PR716의 배포41303507718은 `CVE-2026-119586` / `sqlite3` /
`3.46.1-7+deb13u2` High로 development 진입 전에 중단됐다. 새 서비스 이미지
다섯 개의 완료 scan은 기존 glibc 세 항목과 이 항목의 High 4·Critical 0이다.
재사용 base의 이전 완료 scan은 High 3이며 새 SQLite 항목이 없다는 증거가 아니다.

초기 PR719는 glibc 위험 수용 뒤의 상시 위임 메시지
`01a19337-27eb-7933-98df-77ba41319935`와 후속 배포 지시를 근거로 제안됐다.
자동 승인 검토는 새 SQLite 위험의 구체적인 동의 범위가 확인되지 않았다는 이유로
그 경로를 거부했다. 이 거부와 상시 위임의 재해석에 대한 거부 이력은 보존하며,
당시 SQLite 승인을 이전 상시 위임에서 추론하지 않는다.

이후 사용자가 기존 여섯 이미지의 `CVE-2026-119586` / `sqlite3` /
`3.46.1-7+deb13u2`, **2026-11-08 09:00 KST** 만료, 해결되지 않은 취약점과
잔여 코드 실행 위험, 다른 취약점·Critical 차단 기준 유지를 명시한 질문에
**“명시한 범위의 임시 예외 허용”**이라고 직접 답했다. 출처는 채팅
`01a18f8b-6856-79a1-93ff-cec66d5f7e20`의 사용자 메시지
`01a1978e-e754-7901-9bb7-e1b610119f12`다. 루트 채팅에서도 같은 범위·기한에 대해
**“해당 범위·기한의 한시 위험 수용 승인”**을 직접 확인했다.
원래 관리형 검토 채널은 이 새 동의를 원문으로 재검증한 뒤 동일한 메시지 전달
경로에서 수락을 확인했다. 이는 전달 결과이며 게시·병합·배포의 동작별 검토나
아래 릴리스 게이트를 대신하지 않는다.
근거는 workspace의 `_artifacts/deploy-resume-01a18f8d/direct-decisions-20261101.json`과
`_artifacts/sessions/delivery-ownership-01a19579/managed-review-evidence.json`의
`subsequentDirectDecision`에 보존한다. turn 시작 시각을 개별 메시지 시각으로
해석하지 않는다.

이 직접 승인에 따른 한시 결정은 위 SQLite exact identity 한 건을 기존 여섯
저장소에만 추가하고 High 상한을 3에서 4로 맞췄다. **2026-11-08 09:00 KST까지**로
제한하고 `expiresOn: 2026-11-07`로 기록했으며, 위 종료 조치로 먼저 제거했다.
기존 glibc 세 항목의 범위·기한과 Critical 정책·기존 HOLD는 변경하지 않는다.
다른 CVE/패키지/버전/저장소와 자동 연장은 이 결정에 포함하지 않는다.

[Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-119586)와
[공식 CNA 기록](https://raw.githubusercontent.com/CVEProject/cvelistV5/main/cves/2026/119xxx/CVE-2026-119586.json)은
SQLite CLI `.recover` 출력의 악성 dot-command를 CLI에 다시 입력할 때 OS 명령이
실행될 수 있다고 설명한다. 확인한 Debian trixie·sid는 unfixed이고 upstream
3.54.1도 영향 범위여서 검증된 수정 버전은 없다.

여섯 exact OCI manifest와 모든 압축 layer digest를 직접 검증하고 whiteout을 반영한
파일·패키지 목록에서 `libsqlite3-0`만 설치돼 있고 `sqlite3` CLI 패키지 및
`sqlite`/`sqlite3` 이름의 파일·심볼릭 링크는 없음을 확인했다. 이미지는 실행하지 않았다.
공유 라이브러리는 기존 Python SQLite/FTS5 계약에 필요하다. 이 정적 증거는 모든
동적 경로의 비도달성·취약점 수정·오탐의 확정이 아니며, 취약 CLI와 악성 DB 복구
경로가 사용 가능해지면 코드 실행 위험이 남는다.

증거는 `_artifacts/backend716-01a1954c/`의 `candidate-scan-readback.json`,
`sqlite-oci-academy-*.json`, `security-exception-proposal.json` 및 독립 검토
`_artifacts/omr-assignment-01a195bd/security-proposal-independent-review.json`에 보존한다.
정책 계약은 exact identity·다른 identity 거부·만료·기존 승인 보존을 검증한다.
이 결정은 배포 완료가 아니며 새 후보도 fresh exact scan·native·격리 개발 실사용과
cleanup0·preprod와 임시 인스턴스 종료·공식 production 승인·healthy rolling·exact live
검증을 모두 통과해야 한다. 관리형 action-time 거부를 우회하는 권한도 부여하지 않는다.

<a id="glibc-approval-20261101"></a>

## 2026-11-01 QR 출석 배포의 신규 glibc High 한시 승인

QR 출석 PR707의 배포41178314899는 신규 `CVE-2026-84243`가 기존 High 2건에
추가되어 development 진입 전에 실패했다. 기존 두 항목의 무기한 승인은
이 신규 CVE를 포함하지 않았다.

사용자는 `glibc / 2.41-12+deb13u4`와 기존 여섯 이미지 저장소에 한정해
**2026-11-08 09:00 KST까지** 서비스 장애·코드 실행 위험을 수용한다는 질문에
**“해당 범위와 기한의 위험 수용을 승인”**이라고 직접 답했다.
이 승인에 따라 `ecr-high-risk-baseline.json`에 신규 exact identity 한 건을
추가하고 여섯 저장소의 High 상한을 2에서 3으로 맞춘다.
게이트가 UTC 날짜로 판정하므로 `expiresOn: 2026-11-07`로 기록해
11월 8일 00:00 UTC부터 만료된다. 기존 두 무기한 항목과 Critical 정책은 유지한다.

[Debian CVE-2026-84243](https://security-tracker.debian.org/tracker/CVE-2026-84243)는
확인 당시 trixie의 해당 버전을 vulnerable로 기록하며 수정 패키지가 없다.
공격자가 LANGUAGE/locale 환경과 읽을 수 있는 악성 메시지 카탈로그를 제어하면
gettext 경로에서 장애 또는 코드 실행이 가능하다. Academy 런타임의 실제 악용
가능성이나 비도달성은 입증하지 않았으며, 이 승인은 취약점 수정 완료를 뜻하지 않는다.

실패 실행의 다섯 서비스 digest와 재사용 base
`sha256:dd3f865315c4bbb6bc703b759e59c0f3a4f08261eef74941131a70e4d42427f3`의
완료 scan에서 각각 High 3·Critical 0을 확인했다. 새 후보는 신선한 여섯 exact
scan부터 격리 개발 실사용·preprod·임시 인스턴스 종료·운영 승인·rolling·실사용·
cleanup0을 모두 통과해야 한다. 다른 CVE/버전/저장소 수용, 자동 연장 또는
기존 glibc 교체·취약 입력 재현 HOLD 해제는 포함하지 않는다.
승인과 readback은 `_artifacts/sessions/deploy-hardening-01a19314/`에 보존한다.

## 2026-10-25 Brotli stable 보안 수정

출결 이름 정렬 PR674의 배포40155954828은 후보 scan에서
`CVE-2026-111497 / brotli / 1.1.0-2` Critical이 탐지되어 격리 개발·preprod·운영
교체 전에 중단됐다. [Debian 보안 tracker](https://security-tracker.debian.org/tracker/CVE-2026-111497)는
trixie-security의 `1.1.0-2+deb13u1`을 수정본으로 기록한다.

기존 Tesseract/libcurl 의존성이 Brotli를 사용하는 API·AI CPU·Tools 세 이미지의
APT 단계에서 `libbrotli1`을 해당 stable 수정 버전으로 명시 설치하고 실제 설치
버전을 검사한다. 배포판·glibc·기존 native 수정본·Python 요구사항은 변경하지
않는다. 버전을 제공하지 않는 mirror나 일치하지 않는 설치 결과는 빌드 실패로
처리하며 이전 이미지를 운영에 유지한다. Critical acceptance와 High 정책은
변경하지 않고 새 immutable 후보의 완료 scan, 격리 개발 실사용·preprod·rolling
및 운영 readback을 모두 요구한다. 계약 회귀는 세 이미지의 수정 패키지와 실제
버전 검사를 고정하며 기존 공통 base·Video·Messaging에 새 Brotli 의존성을
추가하지 않는다.

<a id="glibc-approval-20261021"></a>

## 2026-10-21 온라인 제출 수정 배포의 glibc 두 예외 무기한 승인 (이력: 2026-11-25 종료)

이 절은 당시의 명시 승인과 잔여 위험을 보존한다. 두 예외는 위의 공식 stable
수정판 운영 검증 후 정본에서 제거했으며, 현재 후보에 적용하는 승인이 아니다.

[온라인 제출 수정 PR669](https://github.com/guswls3028-art/academy-backend/pull/669)의
[배포39552635486](https://github.com/guswls3028-art/academy-backend/actions/runs/39552635486)은
기존 예외 만료로 후보 scan 게이트에서 중단됐다. 격리 development·preprod·운영
교체는 실행되지 않았으며 공유 잠금 반환을 확인했다.

사용자는 기존 여섯 저장소의 `CVE-2026-19499`, `CVE-2026-5435`,
`glibc / 2.41-12+deb13u4`에 대한 메모리 손상·서비스 장애 위험과 실제 서비스의
악용 가능성 미확인을 전달받고 **“전부 수용 무제한”**이라고 명시 승인했다.
이는 바로 위 두 exact identity와 기존 여섯 저장소의 **기한 제한 없는 위험 수용**이다.
미래 CVE, 다른 패키지·버전·저장소, Critical 수용까지 확대하지 않는다.

정본 `docs/ssot/ecr-high-risk-baseline.json`의 두 항목은 `expiresOn: null`,
`indefiniteAcceptance: true`, 승인일 `approvedOn`과 이 절의 `approvalReference`로
기록한다. schemaVersion 3의 명시적 무기한 형식이며, 이 표시가 없는 항목은
계속 유효한 만료일을 요구한다. 누락된 승인 기록, 잘못된 표시와 날짜·무기한의
충돌은 차단한다. Critical 정책은 변경하지 않으며 각 저장소 High 상한은 2다.
이는 사용자의 새 승인 반영이지 자동 갱신이 아니다. 새 후보는 계속 신선한
COMPLETE scan과 exact identity 검사를 통과해야 한다.

10월 21일 15:37–15:45 KST 여섯 후보 digest의 scan은 모두 COMPLETE,
High 2·Critical 0이었다. 서비스 이미지는 실패 실행의 immutable 태그
`sha-00ec3fc204f40d9f71518efced294af8317b577d-run-39552635486-1`, base는
`sha256:fb6c6defc3d6c7b34043a40576462004ef37cda8e1cdc797bb6e7e09386c0d5b`의
재검사다. 이는 다음 후보의 검사를 대체하지 않는다.
[Debian CVE-2026-19499](https://security-tracker.debian.org/tracker/CVE-2026-19499)와
[CVE-2026-5435](https://security-tracker.debian.org/tracker/CVE-2026-5435)는 당일
해당 trixie 버전을 vulnerable로 유지하며 stable 수정본은 확인되지 않았다.
이 승인은 취약점 수정이나 비도달성의 증명이 아니다.

기존 glibc 교체·취약 입력 재현 HOLD와 native·scan·격리 development·preprod,
임시 인스턴스 종료·플랫폼 승인·rolling·실사용·cleanup 0 조건은 그대로 유지한다.
승인 원문과 digest/scan 증거는
`_artifacts/online-submit-fix-01a15c9f/security-approval-20261021.json`과
`candidate-scan-readback.json`에 보존한다. 실패 실행은 소급 변경하지 않고 새
정책을 포함한 main source로 정규 배포한다.

## 2026-10-20 온라인 시험 총점·재응시 수정 배포의 glibc 두 예외 재승인 (이력)

민원 기능의 실제 화면 검증에서 온라인 자동 채점 점수가 선택 총점에 미확정으로
남는 문제와 재응시 후 최초 점수의 확정 판정 문제가 확인됐다.
[PR666](https://github.com/guswls3028-art/academy-backend/pull/666)은 과거 점수를
변경하지 않는 조회 호환 수정이며, 종전 예외는 **10월 20일 09:00 KST**에 만료됐다.
사용자는 정확한 두 항목과 잔여 메모리 손상·서비스 장애 위험, 실제 도달성 미확인을
전달받고 **“10월 21일 오전 9시까지 위 두 항목만 한시 수용”**이라고 명시 승인했다.

- `CVE-2026-19499`, `CVE-2026-5435 / glibc / 2.41-12+deb13u4`만 해당한다.
- 기존 `academy-base`, `academy-api`, `academy-video-worker`,
  `academy-messaging-worker`, `academy-ai-worker-cpu`, `academy-tools-worker`만 유지한다.
- 만료는 **2026-10-21 09:00 KST**, 즉 `expiresOn: 2026-10-20` UTC 종료다.
  각 저장소 High 상한 2와 Critical 수용 없음은 변경하지 않는다.

현재 성공 릴리스39334061045의 여섯 exact digest를 재조회한 결과는 모두 COMPLETE,
High 2·Critical 0이다. base scan은 10월 19일 23:42 KST, 서비스 다섯 scan은
10월 20일 07:25–07:26 KST에 완료됐다. 이는 기존 이미지의 관측이며 **새 후보의
신선한 scan을 대체하지 않는다**. 새 후보에서도 동일 exact 범위만 허용한다.
10월 20일 [Debian CVE-2026-19499](https://security-tracker.debian.org/tracker/CVE-2026-19499)와
[CVE-2026-5435](https://security-tracker.debian.org/tracker/CVE-2026-5435)는 trixie의
해당 버전을 vulnerable로 유지하고 stable 수정본은 확인되지 않았다.
이 승인은 수정이나 비도달성의 증명이 아니며 자동 연장도 허용하지 않는다.

기존 glibc 교체·취약 입력 재현 HOLD, native·scan·격리 development·preprod와
임시 인스턴스 종료·플랫폼 승인·rolling·실사용·cleanup 0 조건을 모두 유지한다.
승인 원문, exact digest와 scan 원본은
`_artifacts/sessions/assessment-feedback-01a15422/featureArtifacts/security-readback-20261020/`에 보존한다.

## 2026-10-19 민원 기능 배포의 glibc 두 예외 재승인 (이력)

민원 기능 PR663의 [배포39269386805](https://github.com/guswls3028-art/academy-backend/actions/runs/39269386805)는
기존 glibc 예외가 **10월 19일 09:00 KST**에 만료되어 후보 보안 게이트에서
중단했다. 격리 development·preprod·운영 교체는 실행되지 않았으며 공유 잠금은
반환됐다. 실패한 실행을 소급 승인하지 않고 새 정책 source로 공식 배포한다.

사용자는 기존 여섯 이미지의 두 High 항목, 잔여 메모리 손상·서비스 장애 위험과
실제 도달성 미확인을 전달받은 뒤 **“10월 20일 오전 9시까지 위 두 항목 한시 수용”**이라고
명시 승인했다. 이번 민원 기능 배포에 한해 다음 범위만 갱신한다.

- `CVE-2026-19499`, `CVE-2026-5435 / glibc / 2.41-12+deb13u4`.
- `academy-base`, `academy-api`, `academy-video-worker`,
  `academy-messaging-worker`, `academy-ai-worker-cpu`, `academy-tools-worker`.
- 만료 **2026-10-20 09:00 KST**, 즉 `expiresOn: 2026-10-19` UTC 종료.
  각 저장소 High 상한은 2이며 Critical 수용은 비어 있다. 자동 연장은 없다.

10월 19일 23:35–23:42 KST의 여섯 COMPLETE scan에서 정확히 위 두 High만
검출됐고 Critical은 0이다. 서비스 다섯 이미지는 실패 실행의 immutable 후보
태그 `sha-2677ba90e5195bb3d75a65001c0eb3d09b48568e-run-39269386805-1`,
base는 재사용 digest `sha256:fb6c6defc3d6c7b34043a40576462004ef37cda8e1cdc797bb6e7e09386c0d5b`를
새로 검사했다. [Debian CVE-2026-19499](https://security-tracker.debian.org/tracker/CVE-2026-19499)와
[CVE-2026-5435](https://security-tracker.debian.org/tracker/CVE-2026-5435) tracker는
당일 trixie의 해당 버전을 vulnerable로 기록하며 stable 수정본은 확인되지 않았다.
이 승인은 수정이나 비도달성의 증명이 아니다.

새 identity·package/version·저장소 확대·Critical·만료는 계속 차단한다.
기존 native·신선한 scan·격리 development·preprod/임시 인스턴스 종료·플랫폼 승인·
rolling·영향 동선 실사용·cleanup 0 게이트와 기존 glibc 교체/취약 입력 재현의
차단 범위도 유지한다. 승인 원문과 여섯 exact digest/scan 요약은
`_artifacts/sessions/assessment-security-01a15422/security-approval-20261019.json`과
`candidate-security-readback.json`, 원본 scan은
`_artifacts/sessions/assessment-feedback-01a15422/scan-*.json`에 보존한다.

## 2026-10-18 system Cyrus 공식 수정 패키지 후보 (이력)

사용자는 한시 수용 만료 전 근본 조치와, 기존 모델 차단에 관련되지 않은 조치의
선행 완료를 요청했다. [Debian 공식 tracker](https://security-tracker.debian.org/tracker/CVE-2026-107161)는
10월 16일 공개한 `cyrus-sasl2 2.1.28+dfsg1-12`를 fixed로 기록한다. 이 새 vendor
패키지 교체는 기존에 차단된 LDAP/SASL 제거·glibc 교체·취약 입력 재현 작업과
분리하며 그 작업트리와 차단 상태를 보존한다.

공통 base의 `fetch-fixed-sasl.sh`는 Debian 서명으로 검증한 임시 APT 목록에서
`libsasl2-2`와 `libsasl2-modules-db` 두 패키지만 exact version으로 내려받고,
arm64/amd64별 SHA-256을 추가 확인한다. sid의 고정된 두 바이너리를 사용하는
범위 한정 예외이며 base 배포판·glibc·APT 설치 소스는 trixie 그대로 유지한다.
의존성은 기존 libc6(최소 2.38), libssl3t64, libdb5.3t64로 충족되며 설치 후
`dpkg --audit`와 `apt-get check`가 실패하면 빌드를 중단한다. Debian 패키지와
source identity를 그대로 설치하고 자체 버전 표기나 metadata 제거를 하지 않는다.
core의 기존 공개 심볼을 모두 유지해야 하며 마지막 APT 단계 뒤의 기존 SASL
검사는 fixed 패키지 쌍과 `EXTERNAL`, DIGEST-MD5 거부를 함께 확인한다.
추가 인증 플러그인은 설치하지 않는다.

이 후보의 정책은 여섯 저장소에서 Cyrus 수용을 제거하고 High 상한을 3→2로
낮췄다. 당시 glibc 두 exact identity와 **2026-10-19 09:00 KST** 만료를 유지했으며,
현재 만료는 위 10월 19일 명시 승인에 따른다.
Cyrus가 하나라도 다시 검출되면 미검토 High로 차단한다. 새 후보의 여섯 COMPLETE
scan, arm64 native 검증, 격리 development DB/TLS·Excel/PPT/R2 실사용과 cleanup 0,
preprod/임시 인스턴스 종료, 정규 rolling 및 운영 readback 전에 완료로 표시하지 않는다.

적용 범위는 system Debian 패키지다. `psycopg2-binary` wheel의 별도 SASL 구현을
수정했다고 주장하지 않는다. PyPI 최신 2.9.13 arm64 wheel도 9월 9일 배포되어
이번 Debian 수정판보다 이르며, 버전 업그레이드만으로 해당 구현의 수정 여부를
증명할 수 없다. wheel/기존 소스 연결 전환과 glibc 두 건은 별도 미완료 상태로 남는다.

## 2026-10-18 base addendum: 동일 Cyrus의 academy-base 추가 승인 (이력)

아래 최초 승인을 반영한 PR659의 [배포39076470310](https://github.com/guswls3028-art/academy-backend/actions/runs/39076470310)은
`academy-base`의 새 scan에서 동일 Cyrus 항목을 검출해 중단했다. base digest
`sha256:5691af13d98b2838209669291d105d7b72f4648c957ca1b32ab30bf637be8379`는
변하지 않았지만, 10월 17일 04:37:50 KST scan의 High 2건과 달리 10월 18일
07:54:29 KST COMPLETE scan은 High 3건·Critical 0건이다. 같은 이미지의 검출
결과가 바뀐 사실은 확인했으며 scanner 내부 재분류 원인까지 확인한 것은 아니다.
다른 다섯 저장소도 승인된 세 identity만 있으며 여섯 scan 모두 COMPLETE·Critical 0이다.
개발·preprod·운영은 실행되지 않았고 공유 잠금은 반환됐다.

최초 승인은 base를 제외했으므로 자동 확대하지 않았다. 정확한 추가 범위와 잔여
메모리 손상·장애 위험, 실제 도달성 미확인을 전달한 뒤 사용자가
**“academy-base도 같은 기한으로 추가 수용 승인”**이라고 명시 승인했다.
`CVE-2026-107161 / cyrus-sasl2 / 2.1.28+dfsg1-9`의 저장소 목록에
`academy-base`만 추가하고 그 High 상한만 2에서 3으로 바꾼다.
기존 서비스 다섯 저장소, glibc 두 항목과 만료 **2026-10-19 09:00 KST**
(`expiresOn: 2026-10-18` UTC 종료)는 변경하지 않는다. Critical 수용은 비어 있다.

이는 호환 수정본이나 비도달성의 증명이 아니다. 아래 vendor·잔여 위험과 모든
native·신선한 scan·격리 개발 P2/ACK/cleanup 0·preprod/종료·승인·rolling·운영
검증 조건을 유지하며 새 정책 source의 공식 배포로 다시 검증한다.
승인 원문은 `_artifacts/session-closeout-01a14bb1/security-base-addendum-approval-20261018.json`,
범위 검토와 exact scan은 `_artifacts/sessions/weekly-p2-01a13ee0/`의
`security-base-addendum-decision.json`, `approved-candidate-security-readback.json`에 보존한다.

## 2026-10-18 P2 배포의 Cyrus 한시 수용 및 glibc 재승인 (이력: base 제외)

PR658의 [배포39072408861](https://github.com/guswls3028-art/academy-backend/actions/runs/39072408861)은
후보 보안 검사에서 기존 승인에 없는 `CVE-2026-107161`을 검출해 중단했다.
여섯 scan은 COMPLETE·Critical 0이며 base에는 기존 glibc High 2건,
서비스 이미지 다섯 개에는 Cyrus를 포함한 High 3건이 있다. 개발·preprod·운영
교체는 실행되지 않았고 공유 잠금은 반환됐다. 실패 실행을 소급 승인하지 않는다.

사용자는 10월 18일 **“검토안의 대상 범위대로 새 Cyrus 취약점과 기존 glibc 2건을
10월 19일 오전 9시(KST)까지 한시 수용 승인함. 배포·운영 검증까지 마무리하고
완료된 세션 정리해줘.”**라고 명시 승인했다.

- `CVE-2026-107161 / cyrus-sasl2 / 2.1.28+dfsg1-9`: `academy-api`,
  `academy-video-worker`, `academy-messaging-worker`, `academy-ai-worker-cpu`,
  `academy-tools-worker`만 허용하며 `academy-base`는 제외한다.
- `CVE-2026-19499`, `CVE-2026-5435 / glibc / 2.41-12+deb13u4`:
  위 다섯 저장소와 `academy-base`의 기존 범위만 갱신한다.
- 만료는 **2026-10-19 09:00 KST**, 즉 `expiresOn: 2026-10-18` UTC 종료다.
  High 상한은 base 2, 나머지 3이며 Critical 수용은 비어 있다. 자동 연장은 없다.

10월 18일 [Debian Cyrus tracker](https://security-tracker.debian.org/tracker/CVE-2026-107161)는
trixie `2.1.28+dfsg1-9`를 vulnerable, sid `2.1.28+dfsg1-12`를 fixed로 표시한다.
sid 수정본은 호환 가능한 stable 수정본의 검증을 대신하지 않는다. DIGEST-MD5
challenge 처리의 heap 손상·장애 위험과 기존 glibc 잔여 위험은 남는다.
실제 도달 가능성은 입증하거나 배제하지 않았으며, 과거 native 검사를 새 후보의
비도달성 증거로 쓰지 않는다. 기존 native oracle 및 예상 밖 mechanism 차단을 유지한다.

release owner `weekly-p2-01a13ee0`는 이 정책이 포함된 새 source로 공식 배포를 시작한다.
새 CVE·package/version·범위 변경·Critical·만료는 계속 실패하며, 신선한 immutable scan,
격리 개발의 P2 실제 queue/worker/R2 복구 및 cleanup 0, preprod와 임시 인스턴스 종료,
플랫폼 승인·공유 잠금, 호환 rolling, runtime·영향 동선 검증을 모두 유지한다.
승인 원문은 `_artifacts/session-closeout-01a14bb1/security-approval-20261018.json`,
후보 증거는 `_artifacts/sessions/weekly-p2-01a13ee0/candidate-security-readback.json`에 보존한다.

## 2026-10-17 출석 정렬 배포의 glibc 두 예외 재승인 (이력)

출석 미도착 우선 정렬 후보를 준비하면서 기존 승인이 **10월 17일 09:00 KST**에
만료되어 `load_high_baselines`가 차단하는 것을 확인했다. 자동 갱신하거나
만료 기간의 배포를 소급 승인하지 않았다. 사용자는 잔여 메모리 손상·서비스 장애
위험, Debian stable 수정본 부재, 정확한 두 CVE·패키지·6개 저장소·기한을 전달받고
**“해당 범위·기한의 한시 수용 승인”**으로 새 승인을 명시했다.

- 대상: `CVE-2026-19499`, `CVE-2026-5435`, 정확히 `glibc 2.41-12+deb13u4`.
- 저장소: `academy-base`, `academy-api`, `academy-video-worker`,
  `academy-messaging-worker`, `academy-ai-worker-cpu`, `academy-tools-worker`.
- 만료: **2026-10-17 UTC 종료, 즉 10월 18일 09:00 KST**. 자동 연장은 없다.
- 저장소별 High 상한은 2, Critical 수용은 빈 상태를 유지한다. 새 identity,
  package/version 변경, Critical, 만료와 기존 native·scan·개발·preprod·임시
  인스턴스 종료·rolling·실사용·cleanup 실패는 계속 차단한다.

당시 성공 manifest의 source는 `ee658e8ff96dd696a84755a4a82b4741a68a3351`,
공식 배포는 [run38954773713](https://github.com/guswls3028-art/academy-backend/actions/runs/38954773713)이다.
10월 17일 조회한 여섯 exact digest의 COMPLETE scan은 같은 날 04:37~04:55 KST에
완료됐으며, 모두 위 High 2건·Critical 0건이다. 이는 기존 배포 이미지의 증거이며
새 후보의 보안 검사를 대신하지 않는다. 두 Debian tracker의 trixie 패키지는
여전히 vulnerable/no-dsa이고 stable 수정본은 없다. 아래 10월 16일 native 검사는
과거 실행 경로 증거로만 보존하며 새 후보의 비도달성을 주장하지 않는다.

release owner `attendance-visible-01a1499b`가 이 기한 안의 새 후보와 실제 scan을
다시 확인한다. 조회 증거는 `_artifacts/attendance-visible-01a1499b/security-review.json`에
보존한다. 기존 승인과 검토 근거는 아래 이력에 남긴다.

## 2026-10-16 glibc 두 예외의 명시 승인과 Cyrus 수용 제거 (이력)

계정 probe의 PostgreSQL transaction 경계를 고친 PR651의 공식 배포
[run38827165225](https://github.com/guswls3028-art/academy-backend/actions/runs/38827165225)은
기존 예외 만료 후 후보 보안 검사에서 차단됐다. 개발·preprod·운영 전환은
실행되지 않았고 공유 배포 잠금 해제는 성공했다. 실패한 배포를 소급 승인하지 않는다.

사용자는 미수정 메모리 손상·장애 위험과 정확한 대상·기한을 전달받은 뒤
**“해당 범위·기한의 한시 수용 승인”**으로 아래 두 High identity만 명시 승인했다.
적용 저장소는 `academy-base`, `academy-api`, `academy-video-worker`,
`academy-messaging-worker`, `academy-ai-worker-cpu`, `academy-tools-worker`다.
만료는 **2026-10-16 UTC 종료, 즉 10월 17일 09:00 KST**이며 자동 연장은 없다.

| CVE | 정확한 package/version | 현재 vendor 상태 |
|---|---|---|
| `CVE-2026-19499` | `glibc / 2.41-12+deb13u4` | [Debian](https://security-tracker.debian.org/tracker/CVE-2026-19499) trixie는 vulnerable, `no-dsa / Minor issue`; stable 수정본 없음 |
| `CVE-2026-5435` | `glibc / 2.41-12+deb13u4` | [Debian](https://security-tracker.debian.org/tracker/CVE-2026-5435) trixie는 vulnerable, `no-dsa / Minor issue`; stable 수정본 없음 |

10월 16일 09:24 KST 조회한 exact 후보 조합은 API·AI의 새 이미지와 성공 manifest
`1c61cd287df2a5e4406d85f665f08b64c15cac14`의 base·Video·Messaging·Tools다.
여섯 COMPLETE scan은 모두 24시간 이내이며 위 High 2건과 Critical 0건이다.
현재 scan에는 `CVE-2026-107161`이 없어 Cyrus 수용을 제거하고 저장소별 High 상한을
3에서 2로 낮춘다. [Cyrus vendor](https://security-tracker.debian.org/tracker/CVE-2026-107161)는
아직 unfixed다. scanner 목록에서 사라진 것을 vendor 수정이나 비도달성 증거로
해석하지 않으며, 같은 Cyrus High가 다시 나타나도 새 검토 없이 통과하지 않는다.

읽기 전용 SSM `d705d38b-98ef-4c81-bbf1-544919d603ae`는 **현재 성공 runtime**
`1c61cd287df2a5e4406d85f665f08b64c15cac14`에 대응하는 격리 개발 인스턴스
`i-009f8d2aa80aaa23d`의 API·AI·Tools exact digest를 확인했다. 실패 후보를 실행한
검사가 아니다. 세 컨테이너 모두 기존 `verify-sasl.py` hash
`2676232c220c934c99dff12cd54fe9fe2bbdc8deedd8362a3aec3b5edce9c452`가 일치하고
EXTERNAL만 있으며 DIGEST-MD5는 `SASL_NOMECH(-4)`로 거부됐다. API 909·AI 1308·
Tools 863개 ELF에서 `strfmon`, `strfmon_l`, `ns_printrrf`, `ns_printrr`, `fp_nquery`의
undefined dynamic reference와 검사 오류는 각각 0개였다. `dlsym`, 정적 링크,
다른 이미지와 미실행 경로는 배제하지 못하므로 잔여 위험은 남는다.

Critical 수용은 비어 있고 새 CVE·package/version 변경·만료는 계속 차단한다.
기존 native ABI·최종 APT 이후 oracle, 후보 scan, 격리 개발·preprod·임시 인스턴스
종료·호환 migration·healthy rolling·실사용·cleanup 게이트는 모두 유지한다.
release owner `account-qa-01a13ee0`가 다음 후보 게시 및 만료 전에 다시 검토하며,
수정 증거 또는 새로운 정확한 승인이 없으면 만료 차단을 유지한다.

증거는 `_artifacts/sessions/account-qa-01a13ee0/security-expiry-review/`의
`current-scans.json`(여섯 raw scan의 digest·시각·SHA-256), `native-command.json`,
`native-result.json`, `decision.json`에 보존한다. 아래 기록은 당시 결정의 이력이다.

## 2026-10-13 세 예외의 재검토와 제한된 수용

사용자는 기존 세 보안 예외의 필요한 조치를 자율적으로 마무리하도록
**“모든권한 있음”**으로 위임했다. 확인 시각은 10월 13일 15:14 KST로 이전
만료(같은 날 09:00 KST) 이후였다. 기존 정책을 현재 날짜로 읽으면 실제로
`High risk acceptance expired`로 실패한다. 이전 승인 기간을 소급하거나
취약점 수정 완료로 처리하지 않는다.

게시에 대한 자동 승인 심사는 일반 위임만으로 정확한 설정·범위·기한의 승인을
확인할 수 없어 거부했다. 이후 사용자는 아래 세 CVE/package/version을 기존
다섯 서비스와 `academy-base`, 총 여섯 저장소에서 **10월 16일 09:00 KST까지**
허용하는 질문에 **“해당 범위·기한의 한시 수용 승인”**이라고 명시 승인했다.
이는 취약점 미수정과 Critical·새 CVE·다른 버전·만료 차단 유지를 포함한 승인이다.

현재 성공 manifest `d2a003cfa0a0d831fea9ca4c755cba0b71a7c9a1`의 여섯 exact
digest를 다시 조회했다. 최초 검토 당시 서비스 다섯 개의 COMPLETE scan은 24시간 이내이며
아래 exact High 세 건, Critical 0건이다. 24시간이 지난 base는 재스캔했고
**2026-10-13 06:22:40 UTC** COMPLETE 결과에서 동일한 glibc 두 건이 추가됐다.
따라서 base 상한도 관측한 **3건**으로 맞추고, 아래 세 identity만 여섯
repository에 적용한다. 새로운 CVE나 다른 package/version을 허용하지 않는다.
명시 승인 후 10월 13일 23시대 KST 게시 전 확인에서는 24시간이 지난 서비스
다섯 개를 공식 gate로 다시 스캔했다. 여섯 이미지 모두 COMPLETE이며 exact High
세 건과 Critical 0건이 유지되어 통과했다. base의 같은 날 완료 결과는 재사용했다.

| CVE | 정확한 package/version | 현재 수정본과 검증 범위 |
|---|---|---|
| `CVE-2026-107161` | `cyrus-sasl2 / 2.1.28+dfsg1-9` | [Debian](https://security-tracker.debian.org/tracker/CVE-2026-107161)은 unfixed이며 [upstream PR892](https://github.com/cyrusimap/cyrus-sasl/pull/892)는 병합 없이 닫혔다. 설치된 system DIGEST-MD5 mechanism의 부재를 재검증했다. |
| `CVE-2026-19499` | `glibc / 2.41-12+deb13u4` | [Debian](https://security-tracker.debian.org/tracker/CVE-2026-19499) trixie 수정본이 없으며 `no-dsa / Minor issue`다. testing/unstable의 수정 glibc는 별도의 core runtime 교체다. |
| `CVE-2026-5435` | `glibc / 2.41-12+deb13u4` | [Debian](https://security-tracker.debian.org/tracker/CVE-2026-5435) trixie 수정본이 없으며 `no-dsa / Minor issue`다. 폐기 예정 DNS 출력 함수의 직접 참조를 제한적으로 재검토했다. |

읽기 전용 SSM `d2886ac6-40e9-4590-adef-4e2923dc9c92`는 격리 개발 인스턴스
`i-011413fe45a1d97e9`의 API·AI·Tools가 위 manifest의 exact digest임을 확인한 뒤
다음 검사를 실행했다. 패키지 설치, 서비스 설정·데이터 변경, 외부 발송은 없다.

- 기존 `verify-sasl.py` SHA-256
  `2676232c220c934c99dff12cd54fe9fe2bbdc8deedd8362a3aec3b5edce9c452`가 세 컨테이너에서
  일치한다. `libsasl2-2`·`libsasl2-modules-db`만 있고 mechanism은 `EXTERNAL`뿐이며
  DIGEST-MD5 시작은 정확한 `SASL_NOMECH(-4)`로 거부된다. 마지막 APT 이후 기존
  빌드 oracle과 libpq/curl/LDAP ABI 보존 조건을 유지한다.
- API 908개·AI 1308개·Tools 863개 ELF에서 `strfmon`, `strfmon_l`, `ns_printrrf`,
  `ns_printrr`, `fp_nquery`의 undefined dynamic reference는 0개, 검사 오류도 0개다.
  현재 앱 소스의 직접 참조도 없다. symbol alias, `dlsym`, 정적 링크, 다른 서비스
  컨테이너와 미실행 경로는 배제하지 못한다. wheel 내 별도 SASL 구현도 oracle의
  범위 밖이며 잔여 메모리 손상 위험은 남아 있다.

release owner는 이 근거와 사용자의 정확한 범위·기한에 대한 명시 승인에 따라
**2026-10-15 UTC 종료, 즉 10월 16일 09:00 KST까지만** 한시 수용한다.
이는 수정본이 없는 stable runtime을 검증되지 않은 libc 교체로 바꾸는 위험과
현재 완화 조건의 잔여 위험을 비교한 제한적 결정이다. Critical acceptance는
계속 비어 있고, 만료·새 identity·예상 밖 SASL 플러그인·oracle 실패는 차단한다.
후속 후보의 scan과 개발·preprod·임시 인스턴스 종료·rolling·실사용·cleanup 게이트도
유지한다. 이번 변경은 보안 정책과 기록만 바꾸며 운영 이미지를 교체하지 않는다.

이 작업의 소유자가 **10월 15일 09:00 KST 이전**에 vendor 상태, exact image scan과
완화 조건을 다시 검토한다. 유효한 수정 후보는 정상 release 경로로 검증한 뒤
해당 예외를 제거하며, 수정 증거가 없으면 자동 연장하지 않는다. 만료 시 새 후보는
계속 실패하고 기존 운영의 취약점 잔여 상태를 명시적으로 보고한다. 예약 실행은
이 기한을 보완할 뿐 실행 시각이나 성공을 보증하지 않으며, 정책의 날짜 검사가
최종 차단 장치다.

소유 증거는 `_artifacts/sessions/security-expiry-01a13042/`의
`current-scans.json`, `scan-academy-base-refreshed.json`, `native-result.json`,
`expired-gate-before.log`, `approved-scans.json`, `approved-live-six-image-gate.log`에
보존한다. 아래 날짜별 기록은 당시 결정의 이력이다.

## 2026-10-12 glibc 두 진단의 승인된 한시 수용

사진 분할·보고서 재분석 보존 수정 PR629의
[run38200263352](https://github.com/guswls3028-art/academy-backend/actions/runs/38200263352)은
ECR High 검사에서 중단됐다. 새 서비스 이미지 5개가 공통으로
`CVE-2026-19499`, `CVE-2026-5435` / `glibc` / `2.41-12+deb13u4`를 반환했고,
기존 Cyrus High와 합쳐 3건이었다. Critical은 없었으며 개발·preprod·운영
전환은 실행되지 않았다. 공유 잠금 해제 job114653422063은 성공했다.

- [CVE-2026-19499](https://security-tracker.debian.org/tracker/CVE-2026-19499)는
  `strfmon/strfmon_l`의 특정 우측 정렬 출력에서 버퍼 경계를 넘는 문제다.
  [CVE-2026-5435](https://security-tracker.debian.org/tracker/CVE-2026-5435)는
  폐기 예정 DNS 진단 함수의 TSIG 출력 경계 문제다. 확인 시점의 Debian trixie는
  두 건 모두 수정 패키지가 없고 `no-dsa / Minor issue`로 분류한다.
- 읽기 전용 SSM `bf2aa85e-9ebf-4187-be15-3c04f23b9599`는 이전에 검증한 c8
  개발 API/AI 이미지에도 같은 libc 버전이 있음을 확인했다. API 908개·AI 1308개
  ELF의 동적 심볼 참조와 앱 소스에서 해당 정확한 함수 이름의 직접 호출은
  발견되지 않았다. alias, `dlsym`, 정적 링크, 다른 서비스 이미지와 미실행 경로는
  이 검사로 배제하지 못하며, 비도달성·오탐·수정 완료를 주장하지 않는다.
- 사용자는 위 대상·남은 메모리 손상 위험·만료 조건을 제시받은 뒤 10월 12일
  **“무조건 승인”**으로 한시 수용을 명시 승인했다. 이는 해당 질문의 정확한 범위에
  대한 승인으로 기록하며 다른 취약점이나 무기한 허용으로 확대하지 않는다.

정책은 `docs/ssot/ecr-high-risk-baseline.json`에 두 exact identity를 API·Video·
Messaging·AI·Tools의 **High에만** 추가한다. 만료는 **2026-10-12 UTC 종료**, 즉
**10월 13일 09:00 KST**이며 자동 연장은 없다. base repository의 상한 1,
빈 Critical acceptance, 기존 Cyrus 만료일은 그대로다. 다른 CVE·package·version,
Critical 상승 또는 만료는 계속 실패한다. 이미 쓰는 기반 라이브러리를 testing/unstable로
교체하는 별도 위험과 보고서 데이터 손실 교정 지연 비용을 비교한 제한적 수용이다.

실패 run을 성공으로 바꾸지 않는다. 승인 정책의 CI 이후 새 공식 릴리스에서
신선한 전체 이미지 scan, 격리 개발·preprod·임시 인스턴스 종료, 사진 업로드와
수동/보고서 보존 재분석·cleanup zero를 확인한 뒤에만 운영 전환한다.
사진 검증의 남은 2회는 기존 승인 총 10회 안에서 사용한다. 호환 migration,
health 기반 rolling 및 정확한 운영 readback과 frontend 동일 artifact canary도 유지한다.

## 2026-10-11 Cyrus 사용 경로 재검토

`domain-native-review-20261011-01a1269a` release owner는 사용자의 잔여 품질 검증·
수정·운영 반영 위임에 따라 만료된 Cyrus 수용을 새로 검토했다. 이전 만료를
자동 연장하거나 실패 후보를 다시 승인한 것이 아니다.

- [Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-107161)는
  trixie `2.1.28+dfsg1-9`를 여전히 unfixed로 기록한다.
  [upstream PR892](https://github.com/cyrusimap/cyrus-sasl/pull/892)는 10월 8일
  작성자 저장소 삭제로 닫혔으며 병합되지 않았다.
- 성공 manifest `357b459c2198985d223d4905a6342b12534e69dc`의 여섯 exact digest를
  10월 11일 조회했다. COMPLETE scan(10월 10일 22:25–22:27 UTC)은 모두
  `CVE-2026-107161 / cyrus-sasl2 / 2.1.28+dfsg1-9` High 1건, Critical 0건이다.
  이는 현재 상태의 비교 근거이며 새 후보의 scan을 대체하지 않는다.
- read-only SSM `372dc96c-9a88-4ea1-9502-7fa9889203ad`는 격리 개발 인스턴스
  `i-0671d8b4355a2cff4`의 manifest와 일치하는 API·AI·Tools 컨테이너에서
  실제 SASL oracle을 다시 실행했다. 세 컨테이너 모두 core/DB 패키지 두 개,
  `EXTERNAL`만 존재, DIGEST-MD5 시작은 `SASL_NOMECH(-4)`였다.
  oracle SHA-256은 `2676232c220c934c99dff12cd54fe9fe2bbdc8deedd8362a3aec3b5edce9c452`다.
  기존 arm64 및 최종 APT 경계 검사는 변경하지 않는다.

설치된 system SASL의 해당 mechanism 부재와 기존 libpq/curl/LDAP ABI 보존을
조건으로, 이 exact identity만 **2026-10-12 UTC 종료**까지 여섯 repository에서
수용한다. 10월 13일 UTC부터 다시 실패하며 자동 갱신은 없다. 기존에 제거한
GCC 예외, 다른 package/version, 새로운 High 및 Critical은 계속 차단한다.
현재 운영에도 존재하는 동일 finding으로 검증된 제품 교정을 멈추는 비용과,
해당 plugin이 없는 실행 경로의 잔여 위험을 비교한 한시 결정이다.
vendor 수정 완료나 모든 라이브러리의 안전성을 주장하지 않으며, wheel에 포함된
별도 구현은 이 oracle 범위 밖이다.

이 PR 검증과 새 immutable 후보의 여섯 신선한 COMPLETE scan, 최종 package
oracle, development·preprod·임시 인스턴스 종료·정상 rolling·실사용 readback을
모두 통과하기 전에는 새 제품 수정의 운영 완료로 집계하지 않는다. 소유 증거는
`_artifacts/sessions/domain-unverified-closure-20261011-01a1269a/native-current-scans.json`과
`native-runtime-result.json`이며 날짜별 기록은 아래에 보존한다.

## 2026-10-10 Kerberos 후보 차단과 수정 후보

학생 일괄 삭제·복원 입력 검증의 [run37946734823](https://github.com/guswls3028-art/academy-backend/actions/runs/37946734823)는
`CVE-2026-107778` / `krb5` / `1.21.3-5+deb13u1` High로 development 전에
차단됐다. AI 후보 `sha256:41b24f588d9a50c7ac43d26fabe19ce8e7698fa3744042c22f6446e4f9c23d36`의
COMPLETE scan에서 Cyrus와 함께 High 2건을 확인했다. 운영 교체는 실행되지
않았고 공유 잠금은 해제됐다. 기존 성공 backend `0e4f6a21e`를 유지한다.

[공식 CVE 기록](https://github.com/CVEProject/cvelistV5/blob/main/cves/2026/107xxx/CVE-2026-107778.json)은
1.22.2까지의 `krb5_rd_cred` 배열 길이 불일치에 의한 NULL 참조를 설명한다.
공식 Debian trixie 수정 패키지와 새 upstream 정식 릴리스는 확인되지 않았다.
`build-krb5.sh` 후보는 기존 1.21.3과 Debian deb13u1 패치 전부를 유지하고,
[배열 경계 수정](https://github.com/krb5/krb5/commit/48afa9abb89ab2176bb20624d87d010b9984fc08)과
[누락 principal 후속 수정](https://github.com/krb5/krb5/commit/5031b854ad8ba6cce20cdd8c991f81dbc3f924bd)을
SHA-256으로 고정해 적용한다. 실제 source identity `krb5`와
`1.21.3-5+deb13u1+academy1` 버전을 보존하며 미래 릴리스로 표시하지 않는다.
Debian `libkrb5-3`·`libgssapi-krb5-2`·`libk5crypto3`·`libkrb5support0`의 클라이언트
라이브러리 네 개를 함께 빌드하고 각 공개 심볼 집합, 의존성, SPAKE 플러그인,
부속 파일과 관리 스크립트는 보존한다. GSSAPI의 정확한 libkrb5 버전 의존성도
같은 수정 버전으로 유지한다. Debian 빌드 hardening 설정을 사용한다.

격리 arm64 빌드는 upstream 검사와 실제 라이브러리의 정상 credential 읽기를
통과해야 한다. 합성된 배열 불일치·누락 client·누락 server 세 입력은 원본에서
SIGSEGV로 재현되고 수정본에서 정확한 `KRB5KRB_AP_ERR_MODIFIED`로 거부돼야
한다. 설정/ABI/fixture 오류나 다른 비정상 종료를 취약점 재현으로 인정하지 않는다.
실제 계정·KDC·네트워크를 사용하지 않으며 마지막 APT 이후 각 이미지에서
정상/오류 입력과 패키지 identity를 다시 확인한다. Messaging은 base를 상속한다.
네 패키지의 버전/source와 실제 GSSAPI 초기화·mechanism 반환·해제도 확인한다.
Python wheel에 별도로 포함된 Kerberos 구현은 이 검사의 보증 범위가 아니다.

첫 ARM 후보 `37c3bb310`의 [job113898074584](https://github.com/guswls3028-art/academy-backend/actions/runs/37953478314/job/113898074584)는
원본의 세 SIGSEGV, 수정본의 정상/오류 입력 및 공개 심볼 검사를 통과했다.
그러나 libkrb5 하나만 갱신하면 Debian GSSAPI의 정확한 버전 의존성이 깨져
최종 `apt-get check`가 실패했다. 설치 검사를 완화하지 않고 위 네 라이브러리를
같은 소스로 빌드하도록 수정했다. 첫 실패를 완성된 이미지 증거로 사용하지 않는다.

최종 `97bbf8548`은 전체 CI와 ARM 원본/수정/ABI/패키지 의존 검사를 통과했다.
후보 [run37957602402 attempt3](https://github.com/guswls3028-art/academy-backend/actions/runs/37957602402)
의 새 base/API/AI/Messaging 스캔도 통과했고 Tools scan에서도 Kerberos 항목은
사라졌다. 그러나 Tools의 GnuTLS 항목 때문에 전체 후보는 실패했다. attempt1의
Office download checksum 실패와 attempt2의 다른 attempt artifact 재사용 거부는
보존한다. 공식 ARM archive 실제 SHA256은 기존 pin과 일치했고 attempt3 빌드는 성공했다.

이는 **검증 중인 후보**다. High 예외·상한·만료를 변경하지 않는다. 원본 버전을
유지한 backport가 스캐너에서 인정될지는 별도 사실이며, 신선한 immutable scan과
모든 기존 development/preprod/운영 게이트가 통과하기 전에는 보안 해결 또는
학생 후속 수정의 운영 완료를 선언하지 않는다.

### Tools GnuTLS 후속 (2026-10-10)

위 후보 Tools `sha256:b6fb07daea26813aef8cb23129e765eebd3c3bf61a4884b64810c00abb2c6431`의
COMPLETE scan에는 `gnutls28 / 3.8.9-3+deb13u4`의 Critical `CVE-2026-95210`과
High `CVE-2026-95209`, `CVE-2026-95184`가 남았다. Debian tracker의 지원 릴리스는
아직 vulnerable이다. [CVE 기록](https://github.com/CVEProject/cvelistV5/blob/main/cves/2026/95xxx/CVE-2026-95210.json)과
[Debian 상태](https://security-tracker.debian.org/tracker/source-package/gnutls28)가 외부 근거다.

Tools는 headless 파일 변환을 위해 CUPS 클라이언트 라이브러리를 로드하며 인쇄
서버를 운영하지 않는다. 후보 `build-cups-openssl.sh`는 CUPS 2.4.10과 Debian u2의
전체 보안 패치를 유지하면서 upstream의 정식 `--with-tls=openssl` 옵션으로 빌드한다.
별도 자격 증명 없는 stage에서 컴파일하고 최종 Tools에 라이브러리 패키지만 설치한다.
기존 exported symbol을 모두 유지하고 package의 GnuTLS 의존을 실제 OpenSSL 의존으로
바꾸며 실제 버전 `2.4.10-3+deb13u2+academy1`을 기록한다. SSL을 끄거나 자체 인증서
검증을 구현하지 않는다. [upstream 빌드 안내](https://github.com/OpenPrinting/cups/blob/v2.4.10/INSTALL.md)를 따른다.

CUPS의 `testlang`을 먼저 완료한 뒤 나머지 단위 검사를 병렬 실행한다.
`testppd`가 같은 디렉터리에 만드는 `zh_TW` 링크가 언어 검사의 번역 목록에 섞이면
해당 언어 파일을 제공하지 않는 2.4.10의 검사 결과가 달라진다.

검증 조건은 upstream library unit tests, 기존 ELF symbol 보존, OpenSSL 실제 연결,
옵션 API 정상/없는 값 처리, GnuTLS 패키지 의존·물리 라이브러리 부재, 한글 DOCX→PDF의
실제 텍스트 보존이다. 기존 개발 Excel/PPT/R2·preprod·여섯 이미지 scan·운영 게이트도
유지한다. `aa5f3eccc` 전체 필수 CI와 실제 ARM base 검사는 통과했다. 후보
[run37969236636](https://github.com/guswls3028-art/academy-backend/actions/runs/37969236636)의
Tools 빌드에서 upstream library tests·원래 ELF symbol·실제 OpenSSL 연결·옵션 API·
GnuTLS 물리 부재가 통과했다. 그러나 실제 DOCX→PDF 내용 비교가 실패해 전체 후보는
중단됐다. 후속 `2f91a0391`은 전체 필수 CI를 통과하고, 후보
[run37973395491](https://github.com/guswls3028-art/academy-backend/actions/runs/37973395491)에서
고정 합성 PDF와 추출 결과를 보존했다. 실제 1쪽 PDF를 Poppler로 렌더링하면
`수업 분석 자료`가 정상 표시되지만 PyMuPDF 1.25.3은 공백을 별도 줄로 추출하여
한글 run을 `수업분석자료`로 반환했다. 같은 실제 PDF로 재현한 검증기 오판이다.
후속 검사는 이 공백 표현만 정규화하며 모든 한글 글자의 순서·영문 문장·1쪽 조건을
유지한다. 빈 내용·누락 글자·순서 변경·잘못된 페이지 수는 계속 거절한다. 실패 때
고정 합성 PDF를 보존하는 진단도 유지한다. 사용자 문서를 받는 검증기가 아니며,
이 선행 실패를 운영 수정 완료나 새 스캔 성공으로 집계하지 않는다.

## 2026-10-09 GCC 예외 종료

release owner가 [run37908819030의 실제 스캔](https://github.com/guswls3028-art/academy-backend/actions/runs/37908819030/job/113751609811)을
확인했다. 아래 여섯 immutable 후보 모두 신선한 COMPLETE 스캔을 통과했고
Critical 0, High 1이었다. 각 repository에서 기존 GCC 두 identity가 사라졌다는
게이트 readback을 확인했다. 이를 근거로 `CVE-2026-102010`, `CVE-2026-95619` /
`gcc-14` / `14.2.0-19` 예외를 삭제하고 repository별 High 상한을 3에서 1로 낮춘다.

| 이미지 | 확인한 digest |
|---|---|
| base | `sha256:66625864c442768ffc257f71360170b3f10f341c3ec795a1bf20a7a1d7d15d86` |
| API | `sha256:a72ef99e0f95c656a653aeb527347164fbbc543e29f3082cdd8198727756554f` |
| Video | `sha256:a89242685c3c154d6e218c4168408b3a7765f4755f942b0b39794eba7b85a00d` |
| Messaging | `sha256:578f29d237455ae4c3ca6f50216909003d67cbec6e761dc748c5c7eebaefe6f1` |
| AI | `sha256:15be4b8158882eed3947d65a1404574319eadb3948232995569d32498b4611c7` |
| Tools | `sha256:7810f874d88468dd993f8d8b4f9b0a0ecaa48a1db0476799cd37422a217479dd` |

예외 기한을 연장하거나 스캐너를 무시하는 변경이 아니다. GCC 두 identity가
다시 나타나면 건수가 1 이하라도 unreviewed High로 거절한다. 사용하지 않는
예외의 과거 만료가 깨끗한 후보까지 차단하던 문제를 제거한다. 아래 GCC 수용
기록은 과거 판단으로 보존하며 현재 정책으로 적용하지 않는다.

Cyrus identity·범위·근거·**2026-10-10 UTC 종료** 기한은 그대로 유지한다.
이 finding의 upstream 해결을 주장하지 않는다. Critical, 새로운 High, 이후의
Cyrus 만료, 이미지 빌드 검증과 모든 배포 게이트는 계속 실패 시 차단한다.
`tests/test_ecr_critical_scan_gate.py`는 여섯 repository의 GCC 재출현 거절,
2026-10-10 정상 후보 통과와 2026-10-11 Cyrus 예외 만료를 검증한다.

## 2026-10-09 SASL 후보 차단과 런타임 검증

학원 선택 경계 후보 [37877184870](https://github.com/guswls3028-art/academy-backend/actions/runs/37877184870)는
`CVE-2026-107161` / `cyrus-sasl2` / `2.1.28+dfsg1-9` High로 development 진입 전에
차단됐다. 운영 migration·교체는 건너뛰었고 공유 잠금은 해제됐다. 학생 상세의
기존 성공 backend `bf23b8f5`와 frontend `a9cd3567`은 그대로 운영 중이다.

[Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-107161)와
[NVD](https://nvd.nist.gov/vuln/detail/CVE-2026-107161)는 DIGEST-MD5 플러그인의
문자열 이스케이프 후 크기 계산 오류를 설명하며, 확인 시 Debian 수정본은 없다.
[upstream PR892](https://github.com/cyrusimap/cyrus-sasl/pull/892)는 병합되지 않고
닫혀 있으므로 공식 수정 릴리스로 간주하지 않는다.

실패한 AI 후보의 digest로 검증한 공통/마지막 APT 레이어에는 `libsasl2-2`와
`libsasl2-modules-db`만 설치돼 있었고 DIGEST-MD5 플러그인 패키지는 없었다.
`libpq5`와 `libcurl4t64`가 LDAP를 통해 SASL core에 의존하므로 필요한 라이브러리나
package metadata를 지워 진단을 숨기지 않는다. 이 정적 관찰만으로 전체 후보가
안전하거나 upstream 취약점이 수정됐다고 선언하지 않는다.

`docker/native-security/verify-sasl.py`는 허용한 core/DB 패키지와 plugin 파일,
실제로 로드한 system SASL의 mechanism 목록을 확인한다. core의 정상 초기화와
EXTERNAL mechanism을 확인한 뒤 DIGEST-MD5 client 시작이 정확히 `SASL_NOMECH`로
거부돼야 한다. 초기화·callback 실패는 부재 증거로 인정하지 않는다. base와 최종
API·AI·Video APT, Tools의 문서 변환기 설치 뒤 실행하며 Messaging은 base를 상속한다.
arm64 native CI에서도 실행한다. wheel에 포함된 다른 구현의 안전성은 이 검사의
범위가 아니며 기존 DB·문서·영상 실사용과 모든 출시 게이트가 별도로 필요하다.

### 실제 arm64 확인과 정확한 identity의 한시 검토

`student-domain-20261009-01a10bcb` release owner는 사용자의 Academy 운영 위임 범위에서
2026-10-09에 이 identity를 개별 검토했다. [arm64 CI job113655196989](https://github.com/guswls3028-art/academy-backend/actions/runs/37879336666/job/113655196989)는
소스 `118980b07dd990b18bd428f059061c2e01f8c2c9`의 실제 빌드와 최종 실행에서
core/DB 패키지 두 개, mechanism `EXTERNAL` 하나, DIGEST-MD5 시작 결과 `-4`를
각각 확인했다. 모의 객체 테스트나 파일명 검사만으로 내린 판단이 아니다.

이 증거와 모든 최종 이미지의 같은 빌드 검사를 조건으로 위의 exact
`CVE/package/version` 하나를 여섯 governed repository에서 **2026-10-10 UTC 종료**까지
한시적으로 수용한다. `ecr-high-risk-baseline.json`은 이 정확한 identity만 허용한다.
GCC 두 예외는 위 최신 스캔 근거에 따라 종료했다. 같은 source의
다른 버전·새 CVE·Critical·새 플러그인 구성은 계속 차단한다. 앱이나 vendor package가
전반적으로 안전하거나 취약점이 수정됐다는 주장은 하지 않는다.

운영 승격은 새 소스의 여섯 신선한 COMPLETE scan, 해당 이미지 빌드 검증,
격리 development·preprod·임시 인스턴스 종료 및 기존 continuity 게이트를 모두
통과해야 한다. 이전 실패 후보를 예외 적용만으로 재승격하지 않으며, 정확한 새
소스/manifest/runtime 확인 전에는 학원 선택·직원 수정의 운영 완료로 집계하지 않는다.

## 2026-10-07 TIFF 후보 차단과 수정 릴리스

직원 급여 후보 [37584132062](https://github.com/guswls3028-art/academy-backend/actions/runs/37584132062)는
`CVE-2026-52490` / `tiff` / `4.7.0-3+deb13u3` Critical로 development 진입 전에
차단됐다. 운영 교체는 실행되지 않았고 기존 성공 manifest를 유지한다.
[Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-52490)는 trixie
수정 패키지를 제공하지 않지만 upstream 4.7.2 및 Debian `4.7.2-1`의 수정을 기록한다.

공통 base는 Debian 공식 원본 소스를 DSC의 SHA-256
`c5086d8f7c5ba51ca98241f24a8bd1cb66218c399077aeccbf6a236cf3152acc`로 확인하고
4.7.2를 빌드한다. 기존 `tiff` source identity와 `libtiff6` / `libtiffxx6` package,
두 `.so.6` ABI, JPEG·JBIG·LERC·LZMA·WebP·Zstd·Deflate 압축 의존성을 유지한다.
실제 수정 버전 `4.7.2-1+academy1`을 패키징하며 CLI 도구나 개발 헤더는 runtime에
추가하지 않는다. upstream `make check`와 arm64 native 이미지 검사를 통과해야 한다.

`docker/native-security/verify-tiff.py`는 설치된 package/source identity와 실제 로드한
4.7.2, C/C++ ABI 및 기존 codec 14종을 확인한다. Pillow로 만든 16×16 RGB 합성 TIFF 7종을 `tiff-fixtures/`에 고정하고
system `libtiff.so.6`로 직접 열어 RGBA 픽셀을 대조한다. base와 API·AI·Tools·Video의
마지막 APT 설치 뒤 검사하며 Messaging은 검증된 base를 상속한다. 누락 codec,
ABI 실패, 잘못된 픽셀 또는 package downgrade는 빌드를 차단한다.
Critical acceptance·High 한도는 변경하지 않는다. 새 후보의 신선한 scan, 격리 개발,
preprod 및 운영 검증이 완료되기 전에는 이 수정을 운영 반영으로 기록하지 않는다.

## 2026-10-03 GCC 한시 위험 수용과 배포 재개 조건

배포 복구와 부적절한 차단 규칙 교정 요청에 따라 release owner는 기존 운영에도
존재하는 GCC 진단 2건을 모든 패치의 무기한 금지 조건에서 분리한다. 실행 정책은
`docs/ssot/ecr-high-risk-baseline.json`의 exact identity이며, High 전체를 허용하는
스위치나 스캐너 필터가 아니다. 이 변경은 아래 10월 1일의 GCC 예외 금지 결정을
대체하며 취약점 수정 완료, 비도달성 또는 오탐을 선언하지 않는다.

- 대상은 여섯 governed repository의 `CVE-2026-102010`, `CVE-2026-95619` /
  `gcc-14` / `14.2.0-19` High 2건뿐이다. Critical은 0이며 다른 CVE·package·version 또는
  severity 상승은 계속 차단한다. 실제 finding이 사라진 후보는 통과하고 정책을
  후속 검토에서 제거한다.
- 만료는 **2026-10-09 UTC 종료**이며 한국 시각 **10월 10일 09:00**부터 실패한다.
  자동 연장은 없으며 만료 전 release owner가 vendor 상태와 실제 노출을 다시
  검토하고 수정·제거 또는 별도 정책 변경의 근거를 남긴다.
- 10월 3일 KST 기존 scan 조회에서는 첫 identity 1건이 보였다. 아래 새 scan의
  후보·운영 비교에서 두 번째 identity도 확인했다. 운영 scan은 새 후보 scan을 대체하지 않는다.
  아래 Debian tracker는 여전히 수정 package를 제공하지 않는다. 현재 운영을
  그대로 두면서 검증된 앱·보안 수정까지 모두 멈추는 비용과 잔여 위험을 비교한
  한시적 운영 판단이며, 라이브러리의 사용 가능성이 없다는 증명은 아니다.
- `erase_if`가 실제 도달 가능하다면 crash나 메모리 손상이 가능하다. 기존
  wheel·native code의 도달 가능성은 미확인이므로 이 위험을 해결된 것으로
  기록하지 않는다. package metadata·이름을 바꾸거나 필요한 런타임을 삭제해
  finding을 감추지 않는다.
- 여섯 immutable digest의 **신선한 COMPLETE scan**, 격리 development와 실제
  이용 검증, 격리 preprod 및 임시 인스턴스 종료, 호환 migration, health 기반
  rolling 교체와 exact runtime·영향 경로 확인은 모두 유지한다. 프런트엔드의
  동일 artifact QA와 cleanup zero도 별도 필수 조건이다.

### 추가 진단의 개별 검토와 실제 allocator 검사

[공식 후보 37091442044](https://github.com/guswls3028-art/academy-backend/actions/runs/37091442044)는
첫 identity만 허용된 상태에서 두 번째 High를 탐지해 development 이전에 실패했다.
이어 마지막 성공 `0ede78be20ee0e39fbbefe5b06a6ff5bebec419d`의 여섯 운영 digest를
명시적으로 재스캔했고, **2026-10-03 03:24 UTC** 완료 결과와 새 후보 여섯 digest가
모두 위의 exact High 2건과 Critical 0으로 일치했다. 새 finding을 자동으로
수용한 것이 아니라 이 비교와 아래 upstream 분석을 토대로 별도 검토했다.

[Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-95619)는 해당
package를 unfixed로 유지한다. [upstream 수정](https://github.com/gcc-mirror/gcc/commit/59d235ffa5a69231eb42e5290d52dc8c90d28b7a)은
aligned `operator new`의 크기 반올림 overflow를 다루며 POSIX allocator 경로와
다른 구현을 구분한다. 운영체제 이름만으로 우리 바이너리가 안전하다고 단정하지 않는다.

`docker/native-security/verify-aligned-new.py`는 system `libstdc++6`를 직접 로드해
정상 할당·정렬·해제 3건과 upstream의 overflow 입력 9건 거부를 검사한다. 별도
빌드 프로세스의 주소 공간은 512 MiB로 제한하고 반환 메모리를 읽거나 쓰지 않는다.
base와 API·Video·AI·Tools의 마지막 APT 설치 뒤 실행하며 Messaging은 검증된 base를
상속한다. 설치된 library의 누락·ABI 오류·정상 할당 실패·overflow 수용은 빌드를
실패시킨다. system package가 없는 경우는 별도 결과로 기록하며 검사용 library를
추가 설치하지 않는다. native arm64 CI와 실제 후보 build 결과를 확인해야 한다.

이 검사는 정적으로 링크되거나 wheel에 포함된 별도 C++ 구현까지 증명하지 않는다.
취약 package를 수정·오탐 처리했다고 기록하지 않으며, 첫 PBDS 취약점의 미확인
도달 가능성도 그대로다. 현재 운영을 유지하면서 앱·보안 수정까지 지연하는 비용과
잔여 메모리 손상 위험을 비교해 두 번째 exact identity에도 같은 짧은 만료일을
적용한다. 다른 identity나 version은 계속 새 검토 전까지 차단한다.

### 이력: 2026-10-01 GCC 후보 중단

Django 5.2.17을 고정한 main `2804eb66e2917aee09653ec81eae5f7950ea871c`의
[공식 실행 36796021929](https://github.com/guswls3028-art/academy-backend/actions/runs/36796021929)은
이미지 빌드를 완료했지만 ECR 보안 게이트에서 중단됐다. immutable tag는
`sha-2804eb66e2917aee09653ec81eae5f7950ea871c-run-36796021929-1`이며,
여섯 repository의 완료 scan을 직접 재조회한 결과 모두 `CVE-2026-102010` /
`gcc-14` / `14.2.0-19` High 1건을 반환했다. 최초 오류가 AI repository에서
발생했다는 사실은 나머지 이미지의 통과를 의미하지 않는다.

이 후보의 development, preprod, 운영 migration·API·worker 교체·검증은 모두
실행되지 않았고 공유 배포 잠금은 해제됐다. 마지막 성공 운영 이미지와 소스는
[성공 manifest](../reports/release-manifest.latest.json)를 기준으로 유지한다.
main의 Django pin 변경을 운영 반영 완료로 기록하지 않는다. 당시에는 여섯
repository의 High 상한 0과 빈 acceptance 때문에 중단했다. 현재 후보는 위의
한시 exact 정책 및 나머지 모든 게이트를 적용한다.

확인 당시 [Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-102010)는
trixie `gcc-14`를 vulnerable로 분류하며 수정 패키지를 제시하지 않았다.
[upstream 수정 aaa8351f4d2e636f9680a1f0a8ebc2f0a60611e6](https://github.com/gcc-mirror/gcc/commit/aaa8351f4d2e636f9680a1f0a8ebc2f0a60611e6)은
PBDS binary heap의 `erase_if` 재할당 뒤 entry pointer를 갱신하는 헤더 수정이다.
실패한 AI digest의 APT 레이어에는 `gcc-14-base`, `libgcc-s1`, `libstdc++6`가
설치돼 있었다. 해당 레이어에서 PBDS 헤더를 찾지 못한 결과만으로 wheel 등
미리 컴파일된 코드의 비도달성이나 scanner 오탐을 확정하지 않는다.

당시의 '수정 package와 High 0만 허용하고 acceptance는 금지' 조건은 위
2026-10-03 한시 정책으로 대체됐다. 이전 보고서의 HOLD 표현을 별도의 현재
배포 금지 규칙으로 중복 적용하지 않는다. 실패 run은 실패 이력으로 보존한다.

## 빌드 입력과 런타임 패키지

- `requirements/constraints.txt`의 DRF는 3.18.3으로 고정한다.
  [공식 3.18.2 보안 수정](https://github.com/encode/django-rest-framework/releases/tag/3.18.2)은
  큰 Accept 헤더의 과도한 CPU 사용, JSON의 비문자 charset을 통한 본문 제한 우회,
  TokenProxy 삭제 누락을 해결한다. 3.18.3은 3.18.2에서 잘못 바뀐
  `order_by_precedence` 반환 형식도 복구한다. 3.18의 목록 검증 오류 형식 변경은
  `LIST_SERIALIZER_ERRORS_AS_DICT=False`로 기존 행별 오류 배열 계약을 유지한다.
  이 호환 설정 제거는 API 소비자 전환과 별도 검증 없이 수행하지 않는다.
  조건부 유일성 필드의 기본값 처리도 달라지므로 강의 `is_system` 기본값은
  생성 시에만 적용한다. 전체 수정 요청에서 생략한 기존 시스템 강의 표시를
  `False`로 덮어쓰지 않으며, 생성·전체/부분 수정·명시값 회귀로 이를 검증한다.
  기존 JSON/URL-encoded 본문 크기 제한과 AdminRenderer 권한 보호,
  Python 3.11과 drf-spectacular/drf-yasg를 유지한다. JSON의 기본
  2.5 MiB 제한을 해제하지 않으며 multipart 파일은 별도 업로드 검증·디스크 스풀
  경계를 유지한다. `tests/test_drf_request_size_boundary.py`는 정상 한국어 JSON,
  과대 JSON/Form 및 비문자 charset의 HTTP 400, 과대 Content-Type의 415,
  과대 Accept token의 406과 정상 JSON 협상 복구, 기존 행별 오류 배열,
  3 MiB multipart 파일 성공·스풀을 검증한다. multipart 파일의 긴 boundary 등
  전체 Content-Type이 256자를 넘으면 파서 선택 전에 거부되므로 일반 업로드
  성공 증거를 함께 유지한다. 공통 pin 변경은 모든 이미지 재검증 대상이며,
  코드 병합만으로 운영 반영 완료로 간주하지 않는다.
- 공통 Python 이미지는 `docker/Dockerfile.base`의 두 stage 모두 같은 upstream
  OCI index digest로 고정한다. 태그가 이동해도 승인되지 않은 OS 변경이 빌드에
  섞이지 않는다.
- Docker Dependabot이 `/docker`를 매주 확인하며, base digest 변경은 일반 PR과
  ECR scan을 다시 통과해야 한다. Python 3.11 minor line을 유지하고 3.12+
  전환은 별도 호환성 검증 없이는 자동 제안하지 않는다.
- 변경 감지나 수동 전체 빌드가 공통 base 빌드를 선택하면 workflow run ID와
  attempt를 `APT_REFRESH_TOKEN`으로 전달한다. 이 값은 builder/runtime의 APT
  설치 레이어를 무효화하므로 오래된 `apt-get update` 결과를 BuildKit 캐시에서
  재사용하지 않고, 당시 Debian 저장소의 최신 보안 패키지를 설치한다. base가
  선택되지 않은 일반 앱 코드 빌드는 기존 digest를 재사용한다.
- 공통 runtime은 `openssl`과 `util-linux`를 명시적으로 설치하고 각각
  `3.5.7-1~deb13u3`, `2.41.5-0+deb13u1` 이상인지 빌드 중 검증한다. upstream
  slim digest에 더 낮은 essential package가 들어 있어도 단순 `apt-get update`에
  의존하지 않으며, Debian stable 보안 수정본이 후보에 실제 포함되지 않으면
  이미지 빌드가 실패한다.
  2026-09-30 OMR 후보 run `36706733524`는 AI 이미지의 `openssl`
  `3.5.7-1~deb13u2`에 새 High finding 세 건(`CVE-2026-72897`,
  `CVE-2026-84782`, `CVE-2026-84784`)이 발생해 development 진입 전에
  중단됐다. [Debian DSA-6531-1](https://security-tracker.debian.org/tracker/DSA-6531-1)의
  trixie-security 수정판 `3.5.7-1~deb13u3`을 새 base에 실제 설치하도록 위 최소
  버전을 올렸다. 새 후보의 완료 ECR scan에서 세 finding이 사라질 때까지
  운영 승격을 재개하지 않는다.
- pip Dependabot은 같은 호환 버전이 필요한 `boto3`/`botocore`를 한 PR로
  갱신하고, 개발 의존성 및 GitHub Actions minor/patch는 각각 묶어 중복 CI를
  줄인다. 모든 묶음은 개별 업데이트와 같은 전체 품질·이미지 scan 게이트를
  통과해야 한다.
- 공개 보고서 읽기의 Tools 전용 변환기는 공식 rhwp 0.8.7과 LibreOffice
  26.8.1 배포물을 아키텍처별 SHA-256으로 고정한다. 설치 정본은
  `scripts/install-resource-reader.py`, `scripts/install-resource-office.py`다.
  LibreOffice는 공급자의 공식 보관소에서 `26.8.1.1` 경로로 내려받는다.
  연결이 실패하면 LibreOffice 공식 빌드 서버의 동일 버전·아키텍처 파일을
  처음부터 다시 받는다. 고정된 체크섬 또는 크기 제한을 위반하면 설치를 중단한다.
  arm64와 amd64 아카이브 모두 기존에 고정한 SHA-256으로 검증한다.
  LibreOffice는 공식 vendor DEB의 Writer/Calc/Impress·그림/수식·필수 core만
  설치하며 Java/Python/JavaScript macro provider, updater, desktop integration을
  설치하지 않는다. Debian libreoffice-common의 ucf/Perl 의존성을 들이지 않으며
  아래 Perl 제거·dpkg 무결성·완료 ECR scan 게이트를 그대로 통과해야 한다.
  native child는 자격 증명 없는 임시 HOME, CPU/메모리/출력 제한과 seccomp
  네트워크 차단에서 실행된다. 자세한 사용자/변환/복구 계약은
  [공개 보고서 게시판](../domain/public-resource-board.md)을 따른다.
- 런타임에는 앱이 실제 사용하는 패키지만 둔다. DB migration과 점검은 Django와
  AWS/RDS readback을 사용하므로 `postgresql-client` CLI는 제거했고, Python
  PostgreSQL 연결에 필요한 `libpq5`는 유지한다.
- 최종 런타임 이미지는 upstream `python:3.11-slim`에서 상속한 미사용
  `perl-base`를 마지막 apt 경계 뒤에 제거한다. 공통 base가 상속만 하는
  Messaging을 봉인하고, API·Video·AI·Tools는 각 전용 apt 설치가 끝난 뒤 다시
  제거해 전이 의존성의 재유입도 막는다. 정리된 base 위에서 Debian 패키지의
  debconf/postinst 구성이 Perl을 요구하므로, 이 네 이미지의 최종 runtime apt
  `RUN`은 설치 목록 맨 앞에 `perl-base`를 구성 전용 prerequisite로 명시한다.
  `dpkg --configure -a` 뒤 즉시 purge·autoremove·clean하며 이 계층 밖으로 Perl을
  복사하거나 유지하지 않는다. Debian trixie `5.40.1-6`에는 stable 수정본이 없으며
  forky/sid 패키지를 stable 이미지에 섞지 않는다. 모든 제거 경계는
  `dpkg --audit`와 `apt-get check`가 정상이고, `dpkg-query`와 `command -v perl`이
  모두 실패해야 빌드를 계속한다. 후속 Tesseract,
  OpenCV/embedded FFmpeg, sentence-transformers와 각 entrypoint 검증이 비-Perl
  런타임을 봉인한다. 따라서 어떤 runtime repository도 Perl Critical/High 예외
  범위에 포함하지 않으며, Perl이 다시 들어오면 완료 ECR scan에서 신규
  finding으로 실패 폐쇄한다.
- Video의 비공개 `ffmpeg-builder` stage는 `build-essential`·`git`의 실제 빌드
  의존성인 Perl toolchain을 유지할 수 있다. 이 stage는 ECR에 publish하지 않고
  final stage로는 `/opt/academy-ffmpeg`만 정확히 복사한다. broad filesystem,
  dpkg database, interpreter 또는 Perl module copy는 계약 테스트가 차단하며,
  최종 이미지 검증은 복사된 트리와 FFmpeg 동적 링크에도 Perl payload가 없는지
  확인한다.
- builder의 Python 패키지는 최종 `appuser` 소유권을 지정한
  `COPY --chown`으로 runtime에 한 번만 기록한다. 앱 소스도 같은 방식으로
  복사하며 별도 `RUN chown -R`을 두지 않는다. 별도 chown 레이어는 같은 파일
  바이트를 이미지에 다시 저장해 ECR 크기와 cold pull을 늘리기 때문이다.
- 서비스 Dockerfile은 apt/Python requirements를 `academy/`, `apps/`, `libs/`
  소스보다 먼저 설치한다. 코드 변경은 entrypoint 검증과 소스 레이어만
  무효화하며, requirements가 그대로면 의존성 설치 캐시를 재사용한다.
- 시스템 FFmpeg는 실제 변환을 수행하는 격리된 AWS Batch Video 이미지에만 둔다.
  Debian stable FFmpeg에 수정 패키지가 없는 보안 결함은 High 상한을 올려
  넘기지 않는다. Video 이미지는 공식 FFmpeg GitHub mirror의 전체 commit SHA를
  고정하고 checkout SHA를 빌드 중 재검증한 뒤 source build를 사용한다. 현재
  `db05df9d135fb56a4babb836d5e9f5c1d984e087`은
  CVE-2026-70628과 CVE-2026-70632 수정을 모두 포함한다. 최종 이미지에는
  Debian `ffmpeg`/`libav*` 패키지를 넣지 않고, 고정 빌드의 `ffmpeg`와
  `ffprobe`, H.264 `libx264`, AAC, HLS 실제 변환 smoke를 이미지 빌드에서
  통과시킨다. checkout한 전체 SHA는 설치 디렉터리의
  `academy-source-commit` 마커에 기록하고 최종 stage에서 다시 대조한다.
  FFmpeg가 shallow checkout SHA를 자체 version 문자열에 노출하는지에는
  의존하지 않는다. Video source build와 공통 base의 빌드·native 보안 검사는
  공개 저장소용 GitHub `ubuntu-24.04-arm`에서 수행한다. API·Messaging·AI·Tools
  runtime 이미지는 기존 x64 runner와 QEMU 경계를 유지한다. commit을 바꿀 때는 두 수정의 ancestry,
  전체 SHA, 설치 마커, HLS smoke,
  ECR 완료 스캔과 기존 High 상한 비증가를 함께 확인한다. Debian FFmpeg와
  전이 패키지를 제거한 뒤 Video 이미지의 High 상한도 공통 base와 함께 낮췄다.
  현재 상한은 아래 후보 정책과 SSOT JSON을 따른다.
  API의 upload-complete probe는 실패 허용 보조 검사이고 Video worker가 최종 검증과
  변환을 소유한다. AI frame extraction은 OpenCV wheel에 포함된 FFmpeg 지원을 쓰며,
  wheel이 그 기능을 잃으면 AI 이미지 빌드가 즉시 실패한다. AI와 Video 런타임은
  GUI가 없는 `opencv-python-headless`를 사용하므로 system `libglib2.0-0`을 OpenCV
  호환용으로 직접 설치하지 않는다. Video 후보에는 GLib가 남지 않으며, API·AI·Tools
  OCR 런타임은 Debian `tesseract-ocr`의 필수 전이 의존성으로만 정확한 GLib
  패키지를 포함한다. OpenCV import/FFmpeg smoke와 완료된 ECR scan이 이 경계를
  봉인한다.
- Debian Tesseract 실행 파일과 `libtesseract5`는 `libcurl4t64`를 직접 요구한다.
  따라서 이 패키지는 OCR을 소유하는 API·AI·Tools에만 존재하고 Base·Video·Messaging은
  포함하지 않는다. Trixie stable의 `8.14.1-2+deb13u4`는
  CVE-2026-8924와 CVE-2026-8927 수정 전 버전이므로 세 OCR Dockerfile은 공식
  2026-12-05자 서명된 `trixie-backports` 스냅샷에서 `8.23.0-2~bpo13+1`을 설치한다.
  [실패한 빌드](https://github.com/guswls3028-art/academy-backend/actions/runs/47630023823)에서
  일반 미러가 이전 고정 버전을 더 이상 제공하지 않는 것을 확인했다. 날짜가 고정된
  저장소의 메타데이터 만료 검사만 해당 소스에 한해 해제하고 Debian 아카이브 서명을 검증한다. 빌드 중
  필요한 backports 의존성 폐쇄도 `libnghttp3-9=1.15.0-1~bpo13+1`,
  `libngtcp2-16=1.22.1-1~bpo13+1`,
  `libngtcp2-crypto-ossl0=1.22.1-1~bpo13+1`로 함께 고정한다. 그렇지 않으면 APT가
  stable의 이전 HTTP/3 라이브러리를 유지해 libcurl 설치를 거부한다. 각
  `dpkg-query` 결과가 exact pin과 다르면 즉시 실패하고, backports source와 APT
  index는 같은 패키지 경계가 끝날 때 제거한다. 이 예외는 Debian suite 전환이나
  전체 backports upgrade가 아니며 Tesseract의 필수 공유 라이브러리 폐쇄만 올린다.
  `tests/test_ecr_critical_scan_gate.py`가 세 affected image와 세 unaffected image의
  exact 경계를 검사한다. 세 Dockerfile의 `curl-fixed-system` target은 공통 base와
  실제 OCR APT 계층만 따로 빌드·실행·scan할 수 있게 하며 최종 runtime은 그 target을
  그대로 상속한다. 완료 ECR scan은 두 CVE가 어떤 affected digest에도 남아 있으면
  기존 Critical gate에서 계속 실패 폐쇄한다.

## Expat 2.9.0 보안 경계와 Python XML 호환성

2026-10-17 배포38948995652의 후보는 Expat `2.8.4+academy1-1`의 High6과
기존 glibc High2로 development 이전에 차단됐다. 공통 base는
[공식 Expat2.9.0](https://github.com/libexpat/libexpat/releases/tag/R_2_9_0)으로
교체한다. 이 릴리스는 기존 UTF-16 surrogate pair 수정과
`CVE-2026-77214`의 `XML_ParseBuffer` 용량 검사,
`CVE-2026-102633`의 32비트 정수 오버플로 수정을 포함한다.
원본 tarball은 공식 release asset의 SHA-256
`1e6371862cc31999b368c3b89b49994f0677e1bab5f1b2b85ae3741f5d803051`로 고정한다.
패키지 정체성은 `Package: libexpat1`, `Source: expat`,
실제 빌드 버전 `2.9.0+academy1-1`이다. 이전 임시 수정 patch는 제거한다.

수정 전 실패 증거를 유지하기 위해 2.8.4 원본과
[공식 회귀28fcfba](https://github.com/libexpat/libexpat/commit/28fcfba540f6933aa8904a1514c4811713d2ab72)는
빌드 단계의 negative control에만 사용한다. 두 입력 모두 SHA-256으로 검증하고
회귀 patch는 검증된 저장소 바이트를 fuzz 없이 적용한다. 해당 라이브러리는
최종 이미지에 복사하지 않는다. `--unpatched-baseline`은 이 실패 재현에만
사용하며 runtime package/Python/wide 검사와 함께 사용할 수 없다.
Debian 패키지가 제공하는 `libexpat.so.1`·`libexpatw.so.1` ABI를 모두 보존하고
원본 라이선스를 포함한다. 빌드 입력·검증의 정본은 `docker/native-security/`다.

고정된 Python OCI의 Python3.11.15는 Expat2.7.4를 `pyexpat`에 내장하므로
시스템 라이브러리만 교체하면 그 취약 경로가 남는다. 같은 Python3.11.15 원본과
SOABI를 확인한 뒤 `pyexpat`·`_elementtree` 두 확장만 함께 재빌드한다.
`_elementtree`는 `pyexpat`의 Expat major/minor/micro CAPI가 정확히 같아야 하므로
한 모듈만 교체하지 않는다. `pyexpat`가 수정된 시스템 `libexpat.so.1`에 연결되고
별도 Expat 구현이나 임시 빌드 경로를 내장하지 않는지 검사한다. 실행 이미지에는
두 확장과 빌드 출처 기록만 복사하며 CPython 전체나 컴파일 도구를 교체하지 않는다.

공식 arm64 native 이미지 검사는 아래 성공·실패 경계를 모두 요구한다.

- 원본2.8.4에 회귀 테스트만 적용했을 때 normal·`XML_MIN_SIZE` 빌드에서 해당
  테스트만 실패하고, 잘못된 UTF-16 허용을 별도 동작 검사에서도 재현한다.
- 2.9.0 normal 빌드의 upstream 테스트가 성공한다. 2.9.0에서 제거된
  `XML_MIN_SIZE`는 이전 negative control에만 사용한다. 배포한 두 ABI는 원래
  이 옵션과 함께 제거된 `XML_ATTR_INFO`를 사용하지 않았다.
  upstream 테스트는 ushort wide ABI를 명시적으로 지원하지 않으므로 wide
  라이브러리는 실제 parser의 정상/비정상 UTF-16 입력 및 한글·emoji의
  16비트 callback 출력 바이트를 검사한다. 테스트를 위해 libc와 호환되지 않는
  `wchar_t` ABI로 바꾸지 않는다. 이 출력 검사도 최종 서비스 이미지에서 실행한다.
  시스템 라이브러리와 Python XML 두 경로에서 UTF-16 LE/BE의 정상 한글·emoji·
  유효 surrogate pair는 허용하고 비정상 pair는 거부한다.
- 두 실제 native ABI에서 buffer 미확보·용량 초과 요청을 정확한 오류로 거부하고,
  정상 입력 및 오류 후 재시도가 성공하는지 검사한다. 32비트 전용 정수 경로는
  upstream 수정 소스로 제공되며 ARM64 실행을 32비트 검증으로 주장하지 않는다.
- CPython의 pyexpat·ElementTree·C accelerator·minidom·SAX 회귀와 실제로 로드한
  확장의 경로·버전 검증이 성공한다. 검사 파일이나 소스 비교만으로 대체하지 않는다.
- 공통 base와 API·Video·AI·Tools의 마지막 APT 설치 뒤에도 정확한 package/source와
  실제 Python XML 동작을 재검증한다. Messaging은 검증한 공통 base를 상속한다.

빌드·호환성 실패는 이미지를 중단시키며 운영 데이터의 재처리나 변경을 유발하지
않는다. 실제 수정과 ECR scan의 판정은 별도 증거다. 새 릴리스가 동작 검사를
통과해도 새 여섯 digest의 완료 스캔에서 해당 Expat 취약점의 Critical/High 0과
현재 exact 정책 준수를 확인하기 전에는 배포 가능하다고 판단하지 않는다.
scanner가 해당 Expat 취약점을 계속 High로 분류하면 실패 상태를 유지하며
그 항목의 상한·acceptance를 추가하거나 package/source 이름을 바꾸어 넘기지 않는다.
glibc의 기존 exact 승인 identity·상한·만료일은 이 교체에서 변경하지 않는다.
전체 배포에는 기존 격리 개발·preprod·운영 연속성·runtime readback 게이트도 적용한다.

첫 검증35534369800/c95e의 x64/QEMU 빌드는 45분 제한으로 종료됐다. 공식 로그에서
normal·`XML_MIN_SIZE`의 수정 전 실패 재현과 수정 후 upstream·UTF-16 검사는
성공했지만 wide configure 도중 종료되어 Python 두 확장과 최종 이미지는
검증하지 못했다. 컴파일·검사 실패를 관측한 결과로 혼동하지 않는다.
반복 실행이나 한도 증가 대신 Quality의 `native-security-image`와 배포의
`prepare-build`만 기존 Video와 같은 ARM runner로 실행한다. 이미지 목표
`linux/arm64`, 고정된 소스·검사·OIDC·배포 잠금·스캔, Quality의 45분 한도는
유지한다. 실제 완료 여부와 소요 시간은 이 변경 후의 공식 실행으로 확인한다.

## Critical 및 High 판정

1. 후보 manifest의 여섯 digest 모두(`source=built`와 `source=prior-success`)에
   같은 완료 scan/현재 정책 판정을 적용한다. 알 수 없는 source는 실패한다.
   각 digest의 scan 결과가 없거나 완료 시각이 24시간 이상 지난 경우 CI가
   repository-scoped `ecr:StartImageScan` 권한으로 scan을 호출한다. 재사용
   digest라는 이유로 scan을 건너뛰지 않는다. ECR이 동일 digest scan quota가
   이미 소비됐다고 응답해도 24시간 미만의 `COMPLETE` readback을 요구한다.
   `imageScanCompletedAt`은 [AWS CLI 출력 형식](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-files.html#cli-configure-files-settings)의
   timezone 포함 ISO 8601 또는 유한 UTC epoch 초로 검증하며 누락·잘못된 형식·
   미래 시각은 실패 폐쇄한다. `wire` 숫자 출력도 같은 UTC 경계를 적용하며
   Boolean·NaN·무한대·범위 밖 숫자는 허용하지 않는다. poll마다 UTC 현재 시각으로 유효 시간을 다시
   검사한다. 재scan 시작이 성공했으면 요청 UTC 초보다 이른 완료 결과를 새
   결과로 인정하지 않는다. 새 완료 결과가 기한 안에 확인되지 않으면 과거의
   High 0 결과로 대체하지 않는다. AWS의 [기본 scan 제한](https://docs.aws.amazon.com/AmazonECR/latest/APIReference/API_StartImageScan.html)은
   이미지별 24시간에 한 번이며 이 제한을 통과 조건 완화로 사용하지 않는다.
2. scan이 `COMPLETE`가 아니거나 Critical/High finding identity(CVE, package,
   version)가 불완전하면 실패 폐쇄한다. ECR severity count와 중복 제거한 exact
   identity 수가 다를 때도 결과를 신뢰하지 않는다.
3. 승인되지 않은 Critical은 하나라도 있으면 development/preprod/production으로
   진행하지 않는다.
4. 예외는 `docs/ssot/ecr-critical-risk-acceptance.json`에 repository, CVE,
   package, version, 만료일, Debian tracker와 도달 가능성 근거를 모두 정확히
   적은 항목만 허용한다. wildcard는 없으며 package version이나 CVE가 달라지면
   즉시 실패한다.
5. 만료일 다음 날부터는 scan 전에 전체 게이트가 실패한다. 만료 연장은 새
   vendor 상태와 실제 사용 경로를 다시 검토한 PR로만 가능하다.
6. High는 `docs/ssot/ecr-high-risk-baseline.json` schema 3의 repository별 상한과
   `acceptedHighFindings` exact identity를 모두 비교한다. metadata 없는 별도 known
   목록은 허용하지 않는다. 모든 High 항목은 exact Debian tracker, 실제 런타임의
   도달 가능성 근거와 hard expiration을 가져야 하며, 만료 다음 날에는 scan 전에
   실패한다. 수가 상한 이하라도 CVE, package, version 중 하나가 바뀌거나 다른 High가
   기존 항목을 대체하면 실패한다. 상한 초과 진단은 검토된 정책을 초과했다는 뜻이며,
   운영 이미지 대비 회귀를 판정한 것이 아니다. 관측된 High가 유효한 검토 identity의
   부분집합이고 severity count와 exact identity 수가 일치하면 통과한다.
   scan에서 사라진 검토 항목은 exact identity를 notice로 보고하며, 운영 scan readback을
   근거로 검토 후 identity와 상한을 함께 줄인다. notice는 정책을 자동 변경하거나
   만료를 면제하지 않는다. 알 수 없는 항목, identity/count 불일치, 잘못된 schema,
   신선도 미충족 scan 또는 만료된 예외는 development/preprod로 진행할 수 없다.

### 2026-09-20 후보 정책: 수정 패키지 설치와 예외 제거

Debian trixie에 기존 예외 다섯 건의 수정본이 공개되어 만료를 연장하지 않는다.
공통 base는 `libc6`·`libc-bin`을 명시적으로 설치해 `2.41-12+deb13u4` 이상,
`libsqlite3-0`을 `3.46.1-7+deb13u2` 이상으로 검증한다.
근거는 Debian의 [glibc 5450](https://security-tracker.debian.org/tracker/CVE-2026-5450),
[glibc 5928](https://security-tracker.debian.org/tracker/CVE-2026-5928),
[SQLite 11822](https://security-tracker.debian.org/tracker/CVE-2026-11822),
[SQLite 11824](https://security-tracker.debian.org/tracker/CVE-2026-11824) 수정 상태다.
OCR API·AI·Tools는 Tesseract의 전이 의존성 `libglib2.0-0t64`를
`2.84.4-3~deb13u4` 이상으로 검증한다
([GLib 58016](https://security-tracker.debian.org/tracker/CVE-2026-58016)).
상위 Python OCI digest와 stable suite는 유지하며, native 검증은 실제 libc 로드와
SQLite FTS5 생성·쓰기·검색도 실행한다.

당시 두 SSOT의 허용 identity를 비우고 여섯 repository의 High 상한을 모두
0으로 낮췄다. 해당 vendor-fixed 취약점의 예외는 현재도 복원하지 않는다.
현재 후보는 두 SSOT의 빈 허용 identity 목록과 여섯 immutable digest 완료
scan을 적용한다. 검토되지 않은 새 finding은 계속 후보를 중단한다.
이전 만료일·identity 교체·부분집합 및 사라진 항목 보고 테스트는 `tests/fixtures/security-20260919/`의
명시적 과거 스냅샷으로 유지한다. 해당 fixture는 배포 허가에 사용하지 않는다.

### 과거 기준선 증거: 2026-09-12 완료 스캔

후보 run [`34687613434`](https://github.com/guswls3028-art/academy-backend/actions/runs/34687613434)
(source `a36a02bf9fba1b24adf2d561598f2ebcd463404f`, immutable tag
`sha-a36a02bf9fba1b24adf2d561598f2ebcd463404f-run-34687613434-1`)의 여섯
이미지를 `ap-northeast-2` ECR에서 digest로 직접 조회했다. 아래 scan은 모두
`COMPLETE`이며 각각 Critical 1건, High 3건이다. AI에서 먼저 검출한 stale
baseline 때문에 release는 development/preprod/production을 모두 건너뛰었고
shared lock 반환 job은 성공했다. 이 증거는 운영 적용이나 실제 업무 성공을
뜻하지 않는다.

| Repository | Exact digest | Scan completed (UTC, 2026-09-12) |
|---|---|---|
| academy-base | `sha256:9ba1411263ed92d1acf58f9e168b814f76882ca6d3f910eb8b1e5c9226c6d832` | 10:46:26 |
| academy-api | `sha256:df46e15a3cab016f870866916e5330fad7ffae7816fa926184d0b39be26c16f9` | 10:52:49 |
| academy-video-worker | `sha256:2a24151e539a35a2770bb4514f2edfa075627f22a357cbff268048128f578f6f` | 10:52:02 |
| academy-messaging-worker | `sha256:75ff3977f70ddc58bdc50a44a712e2730991eca61a4c79701efc222228e3f5ca` | 10:48:27 |
| academy-ai-worker-cpu | `sha256:32057ee189e939726cbcc67fde29bdc5d4f1eb65cbaef224c11a3f3bab427543` | 11:08:08 |
| academy-tools-worker | `sha256:3bf3d7db489ef78912fbb6d0865f9a3e706ef47df0c635aff0e2d3463ede974a` | 10:51:16 |

여섯 repository에 남은 High exact identity는 `sqlite3` `3.46.1-7+deb13u1`의
`CVE-2026-11822`, `CVE-2026-11824`와 `glibc` `2.41-12+deb13u3`의
`CVE-2026-5928`뿐이다. Critical도 기존 acceptance인 `CVE-2026-5450` / `glibc` /
`2.41-12+deb13u3` 하나뿐이며 새 예외는 없다.

API·AI·Tools 각각에서 기존 High 13개가 모두 사라졌다. 삭제 대상은
`glib2.0` `2.84.4-3~deb13u3`의 `CVE-2026-16118`, `CVE-2026-58010`부터
`CVE-2026-58015`까지 7개와, `libssh2` `1.11.1-1+deb13u1`의
`CVE-2026-58050`, `CVE-2026-58051`, `CVE-2026-66032`부터 `CVE-2026-66035`까지
6개다. 따라서 이 13개 acceptance를 제거하고 세 repository의 High 상한을
16에서 3으로 낮춘다. Base·Video·Messaging의 상한 3, 남은 세 acceptance의
identity·repository·근거·`2026-09-19` 만료일, Critical acceptance 및 판정 코드는
그대로 유지한다. 삭제한 identity가 같은 총수 안에서 다시 나타나도 신규 High로
실패하며, 감소·증가·다른 package/version·만료도 기존대로 실패 폐쇄한다.

ECR basic finding 응답은 설치 패키지 inventory나 `fixedVersion`을 제공하지
않으므로, finding 부재를 패키지 제거 또는 vendor 수정의 증거로 확대 해석하지
않는다. 이는 완료된 exact 후보 scan에 근거한 기준선 축소이며 package/build
입력 변경이 아니다. 회귀 검증은 baseline에서 생성하지 않은 세 High fixture를
여섯 repository에 적용하고, 삭제한 13개 identity가 세 OCR repository 각각에
재유입될 때 차단됨을 확인한다.

수정 PR을 병합한 뒤 새 head의 공식 전체 release로 새로운 immutable 후보와
완료 scan을 만들어야 한다. main push가 전체 build를 선택하고 migration gate도
허용하는 후보만 그 run을 사용한다. contract migration이 포함되면 자동 push는
계속 차단되며, [배포 방식](deployment-modes.md)의 구버전 호환성 조건을 확인한
release owner가 기존 run 종료 뒤 정확한 main SHA에서
`workflow_dispatch`와 `allow_contract_migrations=true`로 전체 release를 진행한다.
그 밖에 전체 build가 선택되지 않은 경우도 겹치지 않는 새 dispatch를 사용한다.
예전 run의 재실행은 예전 checkout의
기준선을 다시 사용한다. 실패 job만 재실행하면 attempt별 baseline artifact와
image tag도 이전 성공 build와 달라지므로 복구 경로로 사용하지 않는다. 새 run도
기존 development, isolated preprod/종료, production continuity gate를 모두
통과해야 하며 기준선 변경이나 과거 scan만으로 운영 적용을 완료 처리하지 않는다.

### 이전 후보의 판단 근거

2026-08-20 후보 `sha-31d3845d9...-run-32316780655-1`의 완료된 ECR scan을
재검토했다. Base·Video·Messaging은 glibc 1건과 Perl 3건으로 Critical 4건,
API·AI·Tools는 여기에 GLib 1건이 더해져 Critical 5건이었다. Debian 공식
tracker는 이 exact Trixie 패키지를 계속 affected 또는 `no-dsa`/minor로 표시하고
stable 수정 패키지를 제공하지 않는다. Academy의 Python entrypoint, Perl 미사용,
GLib D-Bus introspection 미사용 경계를 다시 확인한 뒤 이 다섯 exact
CVE/package/version 항목만 2026-09-19까지 재승인했다. 이전 Mbed TLS Critical
3건은 같은 후보의 완료 scan에서 더 이상 관측되지 않아 acceptance에서 즉시
삭제했다. 다시 나타나거나 identity가 달라지면 새 Critical로 실패 폐쇄한다.

2026-08-09 ECR 데이터베이스 갱신으로 동일한 GLib `2.84.4-3~deb13u3`에
`CVE-2026-58010`부터 `CVE-2026-58015`까지 여섯 High가 새로 나타났다. 후보와 직전
운영 digest의 finding identity를 대조해 패키지 변경이 아니라 신규 공개분임을
확인했다. Debian은 여섯 건 모두 trixie `no-dsa`/minor로 분류하며, 각각 GVariant
비정상 역직렬화, 잘못 생성된 GDateTime, `G_REGEX_RAW` case escape, 다중 문자
GIOChannel terminator, 빈 locale key-file 값, 악성 D-Bus 서버가 전제인 제한된
over-read/DoS 경로다. Academy OCR 경로는 이 API와 D-Bus를 사용하지 않는다.
따라서 Tesseract를 포함하는 API·AI·Tools만 검증된 현재 수치 18로 올렸고,
Base·Video·Messaging 상한 8은 유지했다. vendor 수정 패키지가 나오면 세 상한을
실제 scan readback에 맞춰 즉시 다시 낮춘다.

2026-08-11 ECR 데이터베이스 갱신은 같은 API·AI·Tools 이미지의 Debian
`libssh2` `1.11.1-1+deb13u1`에 `CVE-2026-58050`과 `CVE-2026-58051`을
추가했다. 직전 운영 AI digest와 새 후보의 finding identity를 비교했을 때
추가분은 이 두 건뿐이었고, 새 후보 여섯 개의 완료된 scan은 Base·Video·Messaging
High 8, API·AI·Tools High 20을 각각 반환했다. Debian tracker에는 아직 stable
수정 버전이 없다. 58050은 악성 SSH publickey 응답을 처리하는 32-bit allocation
overflow이고 Academy 운영 이미지는 ARM64다. 58051도 악성 SSH 서버의 publickey
subsystem 응답과 오류 cleanup이 전제다. 저장소의 앱·워커 entrypoint에는 SSH,
SFTP, SCP, Paramiko 또는 libssh2 실행 경로가 없고 운영 원격 명령은 컨테이너 밖의
AWS SSM이 소유한다. 따라서 불안정 Debian 패키지를 혼합하지 않고 완료된 scan의
현재 수치 20으로 세 상한만 갱신한다. vendor 추적은
`https://security-tracker.debian.org/tracker/CVE-2026-58050`과
`https://security-tracker.debian.org/tracker/CVE-2026-58051`이며, 수정 패키지가
나오면 새 이미지를 빌드·스캔하고 상한을 즉시 낮춘다.

2026-08-15 현재 같은 `libssh2` 패키지에 `CVE-2026-66032`부터
`CVE-2026-66035`까지 네 High가 추가되어 API·AI·Tools의 exact 집합은 공통 8건,
GLib 6건, libssh2 6건인 총 20건이다. Debian tracker는 trixie
`1.11.1-1+deb13u1`을 네 건 모두 vulnerable로, forky/sid `1.11.1-5`를 fixed로
표시한다. Academy 이미지에 다른 suite 패키지를 섞지 않으며, trixie 수정 패키지가
나오면 새 digest의 완료 scan에서 제거를 확인한 뒤 identity와 상한을 함께 낮춘다.
현재 앱·워커 entrypoint에는 SSH/SFTP client 호출 경로가 없다는 도달 가능성 경계는
유지하지만, 그 사실이 다른 CVE나 버전으로의 조용한 교체를 허용하지는 않는다.

2026-08-22 후보 `sha-8f8014d5a...-run-32493438087-1`의 완료된 ECR scan에서
새 API digest `sha256:1c9210dc...`와 AI digest `sha256:b395f75c...`는 동일한
`libssh2` `1.11.1-1+deb13u1`을 유지하면서 `CVE-2026-66032`만 남기고
`CVE-2026-58050`, `CVE-2026-58051`, `CVE-2026-66033`, `CVE-2026-66034`,
`CVE-2026-66035`를 더 이상 반환하지 않았다. 두 digest의 exact High 집합은 공통
8건, GLib 6건, libssh2 1건인 총 15건이므로 API·AI 상한과 다섯 finding의
repository identity를 함께 낮췄다. 같은 후보의 Video·Messaging은 기존 8건을
유지했다. 후속 후보 `sha-d06e895c1...-run-32498688185-1`은 새 Tools digest
`sha256:35123a457b7903688bd7553f5fb84a6938be5f72aef4f60d2f105618ed6b7481`을
빌드했다. 그 digest의 완료 scan도 동일한 다섯 CVE를 더 이상 반환하지 않고 공통
8건, GLib 6건, libssh2 1건인 exact High 15건을 반환했다. 따라서 Tools 상한을
15로 낮추고 기준선에서 다섯 finding을 제거했다. 이는 패키지 업그레이드나 위험
승인 확대가 아니라 ECR의 digest별 완료 scan readback을 exact 기준선에 반영한
것이다.

후속 후보 `sha-f92c02728...-run-32532674189-1`의 완료된 ECR scan에서는 API
`sha256:dd4ee4be...`, AI `sha256:ee976e64...`, Tools `sha256:bb19687d...` 세
digest 모두 같은 패키지의 마지막 `CVE-2026-66032`도 더 이상 반환하지 않았다.
세 digest의 exact High 집합은 공통 8건과 GLib 6건인 14건이며 나머지 finding
identity와 package version은 변하지 않았다. 따라서 세 저장소 상한을 14로
낮추고 마지막 libssh2 identity를 제거한다. 해당 후보는 stale 기준선 때문에
development 진입 전에 실패했고 production을 변경하지 않았으며, 이 축소를 포함한
다음 후보가 전체 release gate를 다시 통과해야 한다.

2026-08-23 sender/runtime 후보 `sha-43e9946e...-run-32614790812-1`의 새 API
`sha256:ebf04e84...`와 AI `sha256:d5cf49af...` 완료 scan은 같은 Debian trixie
`libssh2` `1.11.1-1+deb13u1`에서 앞서 사라졌던 여섯 High를 모두 다시 반환했다.
두 digest 모두 공통 8건, GLib 6건, libssh2 6건인 exact 20건이며 package version은
변하지 않았다. Debian tracker에서 trixie는 여섯 건 모두 vulnerable이고 stable
수정 패키지가 없다. 저장소와 두 runtime entrypoint에
SSH, SFTP, SCP, Paramiko 또는 libssh2 client 경로가 없고, 이 패키지는 API·AI의
Tesseract/libcurl 전이 의존으로만 존재한다. 따라서 다른 Debian suite 패키지를
혼합하지 않고 여섯 exact identity만 `acceptedHighFindings`에서 2026-09-19까지
한시 수용한다. 운영 Tools digest의 11:05 KST 완료 scan은 여전히 14건이고 동일 digest
재scan은 ECR quota로 거부됐으므로 Tools를 추론으로 승인하지 않고 상한 14를 유지한다.
새 Tools digest가 같은 finding을 실제 반환하면 그 exact 후보에서 별도 검토한다.
Debian stable fix나 API·AI ECR identity 변화가 먼저 나오면 acceptance를 즉시 제거한다.
run `32614790812`는 이 판정 전에 실패하여 development/preprod/production runtime을
변경하지 않았고 shared lock을 반환했다.

같은 날 후속 후보 `sha-2cd2ed8e...-run-32626283905-1`의 새 Tools digest
`sha256:f06386b6...` 완료 scan도 동일한 Debian trixie `libssh2`
`1.11.1-1+deb13u1` 여섯 High를 정확히 반환했다. 공통 8건, GLib 6건,
libssh2 6건인 총 20건이며 그 밖의 CVE, package, version 변화는 없다. Debian
tracker JSON은 여섯 건 모두 trixie에서 open이고 fixed version이 없음을 다시
확인했다. Tools Dockerfile은 API와 같은 Tesseract 전이 의존성으로 libssh2를
포함하지만 저장소의 Tools entrypoint, 앱, requirements에는 SSH, SFTP, SCP,
Paramiko 또는 libssh2 호출이 없다. 따라서 기존 2026-09-19 만료와 rationale을
그대로 적용해 여섯 exact identity의 repository 범위에 Tools만 추가하고 상한을
20으로 맞춘다. run `32626283905`는 이 scan gate에서 실패해
development/preprod/production runtime을 변경하지 않았고 shared lock을 반환했다.
다른 Tools finding이나 package version은 이 검토로 허용되지 않는다.

2026-08-26 후보 `sha-ff7e45a0...-run-32908570937-1`의 여섯 완료 scan은
Debian trixie `openssl` `3.5.6-1~deb13u2`에 새 High 여섯 건을 동일하게
반환했다. Base·Video·Messaging은 14건, API·AI·Tools는 26건이며 기존 exact
identity에는 변화가 없었다. `CVE-2026-14457`의 RPK key-only 설정,
`CVE-2026-18798`·`CVE-2026-63075`의 QUIC, `CVE-2026-54874`의 DTLS,
`CVE-2026-63072`의 CMS decrypt, `CVE-2026-63076`의 CMP/PBM 경로는 Academy
런타임에서 사용하지 않는다. 외부 HTTPS는 ALB에서 일반 인증서 TLS로 종료되고
컨테이너는 Gunicorn HTTP를 제공하며 QUIC·DTLS·CMS·CMP·raw-public-key
entrypoint가 없다. 따라서 exact package/version/CVE와 repository 여섯 개만
`2026-09-19`까지 한시 수용하고 상한을 완료 scan 수치로 맞춘다. vendor 수정
Debian 패키지가 나오거나 identity가 달라지면 예외를 제거하고 여섯 이미지를 다시
빌드·스캔한다. 이 후보는 scan gate에서 development 진입 전에 실패했고 shared
lock을 반환했으므로, 다음 후보가 persistent development부터 production mechanical
playback까지 전체 release gate를 새로 통과해야 한다.

같은 날 change-risk 계약 merge `11bc01f15...`의 후보 run `32933546410`은
AI digest `sha256:0c2f7416...` scan에서 기존 기준선 외 `CVE-2026-14456`
(`openssl` `3.5.6-1~deb13u2`)과 `CVE-2026-16118` (`glib2.0`
`2.84.4-3~deb13u3`)을 각각 한 건 발견하고 development 진입 전에 실패 폐쇄했다.
Debian trixie security에는 OpenSSL 수정판 `3.5.7-1~deb13u2`가 있으므로 공통
base가 `openssl`을 명시적으로 갱신하고 그 최소 버전을 빌드 중 검사한다. 이에 따라
이전 OpenSSL High 여섯 건의 한시 승인도 제거하고 여섯 image 상한을 함께 낮춘다.
GLib 건은 Debian stable 수정판이 아직 없고, 공격자가 로컬 사용자 쓰기 가능한
`XDG_DATA_HOME/mime/magic`을 만든 뒤 GLib content-type guess를 호출해야 한다.
API·AI·Tools는 로컬 사용자 세션과 사용자 제공 XDG MIME database를 노출하지 않고
Python validator를 사용하므로 exact 세 repository/package/CVE만 `2026-09-19`까지
한시 수용한다. 다음 후보는 공통 base와 여섯 runtime image를 모두 새 digest로
빌드·scan해 OpenSSL 제거와 GLib exact identity를 실측해야 하며, 그 전에는 어떤
development/preprod/production runtime도 변경하지 않는다.

2026-08-29 문서·배포 스크립트 정리 merge `6989a7b0c...`의 후보 run
`33210363052`는 AI digest `sha256:2af9fcd0...`의 완료 scan에서 직전 성공 AI
digest의 High 21건 외에 `CVE-2026-53615` (`util-linux` `2.41-5`) 한 건을
정확히 추가로 반환해 development 진입 전에 실패 폐쇄했다. Debian trixie
security는 `2.41.5-0+deb13u1`을 수정 버전으로 제공하므로 High 상한이나 예외를
늘리지 않는다. 공통 base가 `util-linux`를 명시적으로 갱신하고 해당 최소 버전을
빌드 중 검사하며, 다음 후보는 여섯 runtime image의 완료 scan에서 이 finding이
제거됐음을 실측한 뒤에만 development/preprod/production으로 진행한다. 실패한
run은 shared lock을 반환했고 운영 runtime을 변경하지 않았다.

현재 Critical 한시 항목은 Debian stable에 수정본이 아직 없거나 Debian이
`no-dsa`/minor로 분류한 glibc·GLib finding이다. GLib의
`g_dbus_node_info_new_for_xml` malformed introspection-XML 경로는 OCR CLI와
Academy Python 워커가 호출하지 않으며, 워커는 D-Bus introspection XML을 입력으로
받지 않는다. glibc 취약 native `scanf` 경로도 Academy Python 앱의 실행
경로가 아니다. 모든 최종 runtime은 미사용 `perl-base`를 제거하므로 Perl 예외를
갖지 않는다. Debian trixie가 glibc·GLib 패키지를 계속 vulnerable 또는
`no-dsa`로 표시하는 동안 다른 suite 패키지를 혼합하지 않고 정확한 현재 버전에
대한 한시 승인만 2026-09-19까지 유지한다. 이 판단은 위험을 삭제하지 않으며 다음
연장은 다시 vendor 상태와 실제 실행 경로를 검토한 PR이 필요하다.

2026-09-01 후보 run `33499266157`은 새 Debian DB가 반환한
`CVE-2026-42496`·`CVE-2026-8376` (`perl` `5.40.1-6`)을 AI 완료 scan에서
승인되지 않은 Critical로 탐지해 development 전에 실패 폐쇄했다. 같은 후보의
API·Video 완료 scan에도 두 identity가 존재함을 확인했다. 저장소와 runtime
entrypoint에는 Perl 실행 경로가 없고 stable 수정판도 없으므로 위험 승인을 늘리지
않는다. 공통 base에서 제거한 직후 API의 Tesseract apt를 실행한 failure-first
빌드는 Perl 기반 debconf frontend 부재로 `fontconfig-config` postinst가 code
100을 반환했다. 따라서 후속 apt가 있는 이미지는 같은 계층에서만 `perl-base`를
잠시 복원해 패키지 구성을 마친 뒤 제거한다. 공통 base와 전용 apt 경계의 최종
상태에서 `perl-base`를 제거하고, 기존 Perl
Critical 3건과 High 5건도 SSOT에서 함께 삭제한다. 다음 후보는 Base·API·Video·
Messaging·AI·Tools 여섯 완료 scan에서 새 두 CVE와 기존 Perl identity가 모두
사라지고 High exact identity가 새 상한과 일치해야만 release를 진행한다. 실패한
run은 development/preprod/production을 변경하지 않았고 shared lock을 반환했다.

2026-09-06 성적 편집 인계 후보 `sha-0134ce8c...-run-34013277396-1`은
development 진입 전 ECR High 게이트에서 신규 공개된 native-library finding을
차단했다. 여섯 새 digest의 완료 scan을 직접 재조회한 결과 `CVE-2026-86145`
(`pcre2` `10.46-1~deb13u1`)와 `CVE-2026-85091` (`zlib`
`1.3.dfsg+really1.3.1-1`)은 여섯 repository 모두에 있었고,
`CVE-2026-86140` (`libxml2`
`2.12.7+dfsg+really2.9.14-2.1+deb13u3`)은 API·Video·AI·Tools 네
repository에만 있었다. 실패한 run은 development/preprod/production을 모두
건너뛰고 shared lock을 반환했다.

이 세 finding은 High 상한이나 acceptance를 늘리지 않고
`docker/native-security/build-fixed-libs.sh`가 공통 base build에서 수정한다.
모든 원본과 patch는 HTTPS URL과 SHA-256으로 고정한다. zlib은 공개된
`e3dc0a85...` 수정 커밋을 기존 `zlib1g` ABI로 패키징하고, pcre2는 수정 릴리스
10.48의 8-bit shared library만 기존 `libpcre2-8-0` ABI로 패키징한다. libxml2는
새 SONAME으로 직접 교체하지 않는다. trixie `deb13u3` 전체 patch series를 먼저
적용한 2.9.14 source에 공식 `d1686f91...` bounds-check patch만 backport하여
`libxml2.so.2`를 유지한다. 세 package는 base runtime의 같은 Debian package
이름을 원자적으로 upgrade하므로 이후 service `apt` layer가 취약 버전으로
downgrade하지 않는다.

libxml2 원본은 checksum-pinned GNOME 2.9.14 전체 tarball을 사용하고, Debian이
`+dfsg` repack에서 제외한 upstream test fixture까지 builder 안에서만 실행한다.
runtime 패키지에는 test fixture나 build tool을 포함하지 않는다. Base build는 세
upstream test suite, exact package 최소 버전, Python zlib
round-trip, libxml2 dynamic load, PCRE2 match를 모두 확인한다. base/security 파일이
바뀐 PR은 `Native security arm64 image contract`가 production과 같은 arm64 이미지를
실제로 build하고 같은 ABI 확인을 컨테이너 안에서 반복한다. 어떤 source hash,
patch, build, ABI load 또는 version check가 달라도 이미지 생성 자체가 실패한다.
다음 후보는 기존 상한 Base 3, API 16, Video 3, Messaging 3, AI 16, Tools 16을
그대로 만족하면서 세 CVE가 여섯 완료 scan에 없음을 입증해야만 persistent
development, isolated preprod, production 순서로 진행한다.

첫 수정 후보 run `34024203103`은 여섯 이미지를 정상 build했지만 AI 완료
scan에서 `CVE-2023-45853`을 Critical로 다시 탐지해 같은 위치에서 실패
폐쇄했다. development 이후 단계는 실행되지 않았고 shared lock은 반환됐다.
ECR이 보고한 package는 `zlib` / `1.3.3~academy.git20260904.e3dc0a8-1`이었다.
그러나 이 CVE는 zlib core가 아니라 `contrib/MiniZip`에만 해당하고 Academy
runtime package에는 `libz.so`만 들어간다. 또한 고정한 upstream commit의
`zlib.h` 선언은 `1.3.2.1-motley`이며 같은 commit에 `CVE-2026-85091`의
`gz_vacate` 수정이 존재한다.

후속 package는 Debian의 `+really` 관례를 사용한
`1:1.3.3+really1.3.2.1+academy.git20260904.e3dc0a8-1`로 scanner의 1.3.3
수정 경계보다 뒤에 정렬하면서 실제 upstream snapshot 1.3.2.1도 함께 기록한다.
source package는 계속 `zlib`으로 노출하여 이후의 실제 libz finding도 scanner가
탐지할 수 있게 하고, binary package와 ABI도 `zlib1g` / `libz.so.1`로 유지한다.
build와 runtime 검증은 upstream version 선언, `gz_vacate` 수정 줄, Debian version
정렬 범위 `(1:1.3.3, 1:1.3.4)`, MiniZip·pyminizip 파일 부재, 취약 MiniZip symbol
`zipOpenNewFileInZip4_64` 부재를 모두 확인한다. 이 변경은 finding acceptance나
service별 High 상한을 추가하지 않는다. 다음 후보의 여섯 완료 scan이 두 zlib
CVE의 부재와 기존 exact 상한을 모두 입증하기 전에는 release를 진행하지 않는다.

후속 run `34029279591`도 모든 service image를 build했지만 ECR이 semver 형태의
custom version을 upstream MiniZip package처럼 분류하여 같은 Critical finding을
다시 반환했다. development, preprod, production은 모두 실행되지 않았고 shared
lock은 반환됐다. 비교 대상으로 같은 ECR scanner가 Debian 기본 version
`1.3.dfsg+really1.3.1-1`에는 실제 libz core finding인 `CVE-2026-85091`만
반환하고 MiniZip finding은 반환하지 않은 것을 확인했다. 이 비교 readback은
run `34013277396`의 `academy-ai-worker-cpu` digest
`sha256:80e269750cd3676516e66f10d0c613b579e13ddb56f488299c980a1da510bf03`
완료 scan이며, 전체 31개 finding 중 zlib finding은 해당 High 1개뿐이었다.

따라서 fixed package는 source와 binary identity를 `zlib` / `zlib1g`로 계속
노출하되 version을 Debian 계열과 같은
`1:1.3.dfsg+really1.3.2.1+academy.git20260904.e3dc0a8-1`로 기록한다. 이는
실제 upstream snapshot `1.3.2.1`을 숨기지 않고, 이전 Debian runtime
`1:1.3.dfsg+really1.3.1-1`보다 뒤에 정렬되며 다음 upstream snapshot보다
앞에 정렬된다. checksum-pinned source, `gz_vacate` 수정, MiniZip 파일·취약 symbol
부재, zlib ABI 검증과 기존 acceptance·High 상한은 바꾸지 않는다. 다음 release는
ECR 완료 scan에서 실제 core finding과 MiniZip 오분류가 모두 없는 것을 확인해야만
development 이후 단계로 진행한다.

집중 검증:

```powershell
python -m pytest tests/test_ecr_critical_scan_gate.py -q
python -m pytest tests/test_release_performance_contract.py -q
pwsh scripts/v1/test-workflow-governance-contract.ps1
```


## Tesseract 5.5.4: Trixie-native OCR package repair

V1 run45456790122 stopped before development on CVE-2026-88048 in the AI image's
Debian Trixie tesseract5.5.0-1. No rollout occurred. The fixed Debian source is
5.5.4-1; the forky CLI requires ICU78 whereas Trixie supplies ICU76, so runtime
images must not install forky binaries or add its apt distribution.

`docker/native-security/build-tesseract.sh` checks the exact SHA256 of the official
Debian signed DSC and all three source archives, verifies the DSC with Debian's
maintainer keyring, and retains Debian compilation and tests on Trixie.
Revision `5.5.4-1+academy2` excludes four training utilities before Debian computes
dependencies as described in the ICU section above. Source identity remains
`tesseract`; CLI `tesseract` and SONAME `libtesseract.so.5` remain. Debian generates
native runtime dependencies; no dependency field is weakened or borrowed from forky.

The base builder validates installed packages using normal generated English and
Korean text and trusted system language packs. It exports only the two runtime
debs; API, AI CPU and Tools install and verify those same packages after their
Python dependencies. Korean, English and orientation packs remain available.
Messaging/Video do not install OCR packages. The benign verifier neither loads
untrusted traineddata nor reproduces the vulnerability. Static tests alone do
not prove the rebuild or OCR: official arm64 native-image CI must build and pass
the actual verifier, followed by all affected service-image checks and fresh ECR
scans under unchanged acceptance/severity gates. No successful scan or live
convergence is claimed until the release operator verifies exact digests and
normal isolated development/preprod/runtime gates.

Primary metadata: [Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-88048),
[fixed Debian source](https://deb.debian.org/debian/pool/main/t/tesseract/tesseract_5.5.4-1.dsc),
[forky runtime dependencies](https://packages.debian.org/forky/tesseract-ocr).
