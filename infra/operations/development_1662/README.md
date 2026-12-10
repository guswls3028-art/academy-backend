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

소스 검토 접수는 [백엔드 이슈 919](https://github.com/guswls3028-art/academy-backend/issues/919)에서 추적한다. 이 소스 단계에는 권한 부여, 등록, 데이터 변경 또는 호스트 반환 절차가 없다. 이 조회용 Automation 소스의 Git 지문은 [보호 환경 워크플로](../../../.github/workflows/review-development-1662-recovery.yml)의 `document_sha256`에 사용할 수 없다.

쓰기 실행 심사에는 해당 사건의 고정 **정리 실행 문서**에 대한 소스 검토와 등록본 내용 재조회가 남는다. 실행이 허용된 뒤에도 원 호스트의 DB·스토리지·작업·리스너 잔여, 원 학원 귀속과 직원 조회 결과를 독립적으로 확인해야 호스트를 반환할 수 있다.
