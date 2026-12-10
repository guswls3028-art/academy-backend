# 개발 학원 1662 복구 심사 자료

프런트 실행 `48111009694/1`의 정리가 R2 오류로 중단된 사건이다. 이 디렉터리는 개발 운영 검토자가 당시 실사, 실행 전 인프라 식별, 공용 이력 보존과 R2 재개 판단을 각각 검증하는 소스를 담는다. 최초 실사의 범위와 수량은 [사건 보고서](../../../docs/reports/incidents/2026-12-09-development-1662-recovery.md)에 있다.

| 소스 | 입력과 판정 범위 |
|---|---|
| [review_evidence.py](review_evidence.py) | 보관 중인 원본 계획과 원 호스트 실사 기록의 바이트 지문을 확인한다. 44개 계정, R2 객체 78개, DB 삭제 영향 예측 805행, 종료 AI 작업과 결과 각 39개, 공용 발송 기록 58건, 모의 수동 예약과 퇴원 확인의 연결을 대조한다. 결과는 실사 당시 상태에 해당한다. |
| [control_plane_preflight.json](control_plane_preflight.json) | 입력 변수가 없는 SSM Automation 소스다. 계정, 원 인스턴스의 상태·태그·개발 보안 그룹 연결, ECR의 지정 태그와 지문을 AWS 조회 3건으로 확인한다. 실행 중인 컨테이너와 DB의 동일성은 호스트에서 별도 확인해야 한다. |
| [retention.py](retention.py) | 원 개발 릴리스의 PostgreSQL 읽기 전용 트랜잭션에서 기본 학원과 보조 학원의 ID·코드, 최초 생성 기록을 검사한다. `--expect-state attached`는 정리 전, `--expect-state retired`는 정리 후에 사용한다. 공용 이력 58건의 PK, 소유자, 원 학원 귀속, 내용 지문과 직원 조회 두 경로의 노출 0건을 확인한다. |
| [storage_comparison.py](storage_comparison.py) | 로컬의 원본·관측 객체 목록을 비교한다. 원본 전체의 키·ETag·크기가 계획 지문과 수량·바이트에 일치해야 한다. 일부가 사라진 경우 남은 수를 집계하고, 새 키나 같은 이름의 변경 객체가 있으면 실패한다. |

## 로컬 검증

백엔드 루트에서 원본 파일을 가진 검토자가 다음 명령을 사용할 수 있다. 원본 파일은 저장소 외부에 보관한다. 출력은 판정·수량·지문으로 제한한다.

```text
python -B -m infra.operations.development_1662.review_evidence --plan <plan.json> --readback <readback.txt>
python -B -m infra.operations.development_1662.storage_comparison --plan <plan.json> --original-list <original.json> --observed-list <observed.json>
python -B -m unittest tests.test_development_1662_evidence tests.test_development_1662_preflight tests.test_development_1662_storage
python -B manage.py test tests.test_development_1662_retention --settings=apps.api.config.settings.test
```

스토리지 목록은 각 원소가 `[key, ETag, size]`인 JSON 배열이며 ETag는 조회 값의 따옴표까지 유지한다. 이 도구는 제공된 파일만 읽는다. 원본 전체 목록은 최초 변경 전에 기존 지문과 대조해 보관해야 한다. 현재 목록의 완전성, 모든 페이지의 열거, 보조 학원 경로와 미완료 멀티파트의 부재는 독립 조회에서 확인한다. 빈 파일 목록만으로는 저장소 잔여 0건을 증명할 수 없다.

## 등록 및 실행 심사

현재 저장소를 확인할 때는 다음 명령을 사용한다. 기존 운영자 인증으로 개발 버킷의 1662·1663 경로 14개를 끝까지 조회한다. 원 목록과 이름·ETag·크기가 같아도 원 실행이 끝난 뒤 다시 작성한 파일은 비교에서 거부한다. 출력에는 건수만 남긴다.

```powershell
pwsh -File infra/operations/development_1662/observe-storage.ps1 -Plan <plan.json> -OriginalList <original.json>
```

조회 결과는 확인 당시 완성된 객체의 상태다. 미완료 업로드와 진행 중인 작업은 기존 복구 절차에서 별도로 확인한다. [원 실행 48111009694/1](https://github.com/guswls3028-art/academy-frontend/actions/runs/48111009694/attempts/1) · [Cloudflare 객체 목록 API](https://developers.cloudflare.com/api/resources/r2/subresources/buckets/subresources/objects/methods/list/)

[정리 변경안](change-request.md)에 대상별 변경·보존 결과, 중단 후 재개 조건, 등록·실행에 필요한 근거를 기록했다. 변경안의 로컬 소스와 격리 DB 테스트는 이 문서에서 확인할 수 있다.

원 실행의 소유권과 분리된 [운영자 도구](controller.py)는 [이슈 919](https://github.com/guswls3028-art/academy-backend/issues/919)의 단일 사건에만 사용한다. 환경·학원·명령·키를 입력받지 않는다. 원본 실사와 목록 파일은 Git 밖에 둔다.

1. 기존 배포와 개발 세션을 조율한 뒤 검토·병합된 깨끗한 최신 main에서 `python scripts/v1/deployment_lock.py acquire --owner operator-development-1662-48111009694-1`로 공유 잠금을 취득한다. 모든 단계에서 원 배포·이미지·인스턴스와 잠금을 다시 확인한다.
2. `python -B -m infra.operations.development_1662.controller Register --plan <plan.json> --readback <readback.txt> --original-list <original.json>`으로 [고정 문서](document.py) 버전 1을 등록한다. 본문·비공개 상태·계정·버전·지문을 재조회한다. 같은 명령에서 단계만 `Plan`으로 바꾸면 원 이미지의 읽기 전용 트랜잭션에서 삭제·FK 영향, 수동 작업 연결, 작업별 소비 확인, 저장소·캐시를 대조한다.
3. [보호 환경 워크플로](../../../.github/workflows/review-development-1662-recovery.yml)에 원 계획 SHA-256과 **등록한 문서에서 다시 읽은** SHA-256을 제출한다. 담당자는 805행, 원본 78개 중 일치하는 잔여 객체, 종료 작업의 캐시, 보존할 공용 기록 58건, 개발 API·AI·Tools 일시 중단을 함께 검토한다. [심사 검증](admission.py)은 현재 main, 첫 시도, 두 지문, 설정된 심사자와 한 시간 이내 결정을 요구한다.
4. `Apply` 단계에만 `--review <심사 실행 번호>`를 추가한다. [원 호스트 점검](host.py)은 유휴 상태에서 원 API·AI·Tools 컨테이너를 정상 종료한다. 다른 개발 학원도 이때 접속이 잠시 중단된다. Redis·메시징·원 EC2는 계속 실행한다. [정리 작업](recovery.py)은 원 API 이미지에서 승인과 대상을 재검증하고 객체·캐시를 대조한 뒤 DB 변경과 영수증을 한 트랜잭션에 기록한다. 별도 프로세스로 사후 상태를 검사하고, 실패 시에도 같은 컨테이너를 재개해 세 가지 상태 응답과 네 이미지를 확인한다.
5. 응답이 유실되면 명령 ID의 종료 상태를 확인하고 `Inspect`로 커밋 여부를 조회한다. 미커밋이면 원본 목록으로 `Plan`부터 재대조한다. 새 객체, 변경된 파일, 처리 중 작업, 새 데이터나 복원 실패는 원 호스트를 보존한 상태에서 원인을 수정한다. 성공한 경우에도 별도의 `Inspect`에서 두 학원과 사용자·토큰·작업·캐시·스토리지·리스너 잔여 0, 공용 58건의 내용·귀속과 직원 노출 0을 확인한다. 검증 증거를 보관하고 이 사건의 등록본과 소유 잠금만 정리한다.
