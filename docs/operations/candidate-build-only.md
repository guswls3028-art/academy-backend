# PR 후보 이미지 빌드 전용 경로

실행 정본은 `.github/workflows/candidate-build-only.yml`과
`scripts/v1/candidate_build_only.py`다. 이 경로는 열린 동일 저장소 PR의 정확한
head SHA를 검증용 ECR 이미지로 만드는 운영자 수동 작업이다. 정식 릴리스 후보,
production manifest, `latest`, DB, EC2, SSM, IAM, 배포는 변경하지 않는다.

## 입력과 신뢰 경계

릴리스 담당자가 **현재 main**의 `Candidate PR build only`를 수동 실행하며
`pr_number`와 40자리 `source_sha`를 입력한다. Controller는 GitHub API로 현재
main SHA, 열린 같은 저장소 PR의 head/base, 정확한 PR head와 현재 main의
`Backend Quality Gate` 최신 pull_request 실행 성공을 확인한다. 정적·Django·PG
계약 잡과 native 감지 잡은 성공해야 하며, native 이미지 잡만 변경 감지에 따라
성공 또는 건너뜀을 허용한다. PR이 품질 게이트 workflow 자체를 수정했으면
중단한다. 게이트는 PR head를 현재 main과 합친 revision에서 실행되므로 해당
실행의 PR base SHA도 현재 main과 일치해야 한다. 환경 승인 대기 또는 장시간
빌드 뒤 PR/CI/main이 바뀌면 권한 작업과 최종 readback에서 다시 중단한다.

PR 코드는 자격 증명을 보존하지 않는 ARM64 작업에서만 Docker build 입력으로
사용한다. 이 작업은 AWS 권한, `production` 환경, 공유 production BuildKit
캐시에 접근하지 않는다. 각 이미지는 별도 ARM64 runner에서 빌드해 압축 Docker
archive와 SHA-256·이미지 config ID·OS/architecture·실행 ID/attempt 영수증을
1일 artifact로 남긴다. 권한 작업은 main controller만 checkout하며 Dockerfile,
PR 스크립트, 이미지 entrypoint를 실행하지 않는다. archive의 경로, 멤버 수,
팽창 크기, 단일 이미지 태그, config ID와 SHA-256을 확인한 뒤 `docker load`한다.
기존 `production` 환경 OIDC 역할에 ECR repository 범위의 inline session policy를
적용한다. 이 정책은 발급된 세션의 권한을 줄이지만 별도 IAM trust boundary는
아니다. 따라서 main workflow와 Docker/archive parser의 보안이 여전히 중요하다.
`docker save` 전에는 이미지 virtual size보다 2 GiB 이상 추가 여유 공간을
확인하고, 출력 archive 크기 상한도 검사한다.

공통 base와 Messaging은 마지막 **성공·완전한** production manifest의 immutable
tag/digest를 출처로 삼는다. base 입력은 Dockerfile, native-security,
`requirements/common.txt`, constraints, `.dockerignore`와 이전 이미지의 빌드
commit을 PR head와 비교한다. Messaging은 추가로 해당 Dockerfile, requirements,
`academy/`, `apps/`, `libs/`, `manage.py` 전체를 비교한다. base가 달라지면
Messaging도 재빌드한다. 재사용하는 경우 ECR에서 원본 tag의 digest를 다시
읽어 manifest와 같아야만 base를 export하고 Messaging을 유지한다. 증명이
불가능하면 안전하게 중단하거나 PR 소스에서 다시 빌드한다.

기존 production push workflow는 이 경로의 workflow 파일과 두 controller
Python 파일만 정확히 변경 감지에서 제외한다. 성공 매니페스트가 유효하고
다른 런타임 차이가 없는 push에서는 이 파일들 때문에 API/AI 교체가 일어나지
않는다. 같은 push에 `apps/`, 다른 `scripts/` 등 실제
런타임 입력이 섞이면 기존 선택 빌드와 정식 릴리스 게이트가 계속 적용된다.

## 결과와 사용 범위

API, AI CPU, Tools와 새로 빌드가 필요한 base/Messaging만 기존 ECR 저장소에
`qa-pr-<PR>-<headSHA>-run-<runID>-<attempt>` 고유 태그로 푸시한다. 재사용
base/Messaging은 기존 성공 태그와 digest를 그대로 표시한다. 신규 태그의
저장소 불변성·scanOnPush를 readback하고, 기존 ECR Critical/High 정책으로
완료 스캔을 통과해야 한다. 최종 작업은 다섯 이미지의 태그와 digest를 전부
재조회하고, 각 신규 이미지의 개별 publish 영수증에 기록된 source/run,
archive SHA-256, ECR digest와 대조한 뒤에만
`candidate-complete-<runID>-<attempt>` QA 전용 receipt를
발행한다. 개별 push 성공 또는 부분 receipt는 완전한 이미지 세트가 아니다.
선택되지 않은 base 빌드 또는 export의 건너뜀은 게시·최종 검증까지 전파되지
않도록 두 단계의 조건에 명시적인 취소 검사를 둔다. 실제 검증·빌드·게시 성공
조건은 유지한다. 마지막 무권한 완료 검사는 게시나 receipt 발행이 건너뛰어져도
실행을 실패로 판정한다. workflow의 녹색 상태만 보고 부분 이미지를 사용하지 않는다.
Video worker는 이 작업의 빌드 대상이 아니며, 이 receipt는 여섯 이미지
production 후보 manifest나 정식 릴리스 게이트를 대체하지 않는다. 후속 QA는
해당 receipt의 정확한 digest만 사용하고 정식 배포는 기존 immutable 후보 →
persistent development → preprod → production 절차를 별도로 통과한다.
재사용 Messaging은 마지막 성공 매니페스트의 스캔 판정을 사용한다. 새로운
취약점이나 만료된 예외에 대한 재검사는 정식 여섯 이미지 릴리스 게이트에서
수행한다.

## 완료된 QA 태그의 주간 정리

`weekly-ecr-cleanup.yml`의 main 실행만 기존 공통 배포 잠금 아래에서
`ecr-cleanup.py --qa-plan`을 사용한다. 배포 직후와 일반 단독 실행은
QA 태그를 계속 보존한다. 수동 실행에서 `preview_only`를 켜면 ECR과 Batch
계획만 표시한다. 다음 실행은 이전 파일을 재사용하지 않고 다시 계획한다.

주간 정리는 태그에 기록된 PR·커밋·run·attempt를 읽기 전용 GitHub API로
대조한다. 동일 저장소 main 대상 PR의 종료, 해당 run의 성공한 게시·전체
검증·receipt 확인 잡 완료, 새 이미지 게시가 모두 21일을 지나야 한다.
한 실행에서 새로 게시한 서비스 전부가 각 게시 잡 시간 안에 올라온 단독 QA
태그여야 한다. 재사용한 운영 이미지는 대상이 아니다. 마지막 pull이 7일
이내이면 해당 실행 전체를 남긴다. ECR manifest를 읽는 감사 작업도 pull
시각에 영향을 줄 수 있다. 계속 사용할 후보는 보존 기한 전에 새 PR 후보
절차로 다시 검증한다. 완료 receipt의 1일 만료 조건은 바뀌지 않는다.

활성 ASG·Batch 및 마지막 성공 manifest가 참조하는 digest, 혼합 태그,
불변성이 확인되지 않은 저장소, 인덱스가 있는 저장소는 제외한다. PR 또는
실행의 증거가 없거나 불완전하면 보존한다. dry-run이 기록한 저장소·태그·
digest·시각 목록과 실행 직전 계획이 다르면 QA 정리를 생략한다. 한 번에
최대 100개 실행을 처리하고 나머지는 다음 주에 다시 평가한다.

실행 직전에 잠금과 각 저장소의 대상을 다시 읽고 **태그만** 해제한다.
ECR에서 마지막 태그를 제거하면 이미지도 삭제되어 이전 digest 복구가 보장되지
않는다. 응답의 태그·digest 또는 삭제 후 재조회가 다르면 이후 작업을 중단한다.
부분 처리 시 주간 계획과 ECR을 대조하고 아래 부분 게시 절차로 남은 태그를
확인한다. digest 일괄 삭제로 재시도하지 않는다. 다시 필요하면 열린 PR의
현재 커밋을 새 실행으로 빌드한다. `tests/test_infrastructure_safety_contract.py`가
보존 조건과 계획 변경, 응답 누락, 삭제 후 검증 실패를 모의 응답으로 확인한다.

## 실패와 정리

- archive와 영수증은 `run_id`뿐 아니라 `run_attempt`에 묶인다. 실패 뒤에는
  새 run 또는 전체 작업 재실행을 사용한다. GitHub의 `Re-run failed jobs`만
  실행하면 성공했던 base/export 작업은 이전 attempt에 남아 새 attempt의 정확한
  artifact가 없으므로 중단된다. 이전 attempt 이름으로 바꾸거나 receipt 검사를
  생략해 복구하지 않는다.
- PR close/head 변경, main 변경, CI 재실행·실패·base 불일치, manifest 출처 또는
  ECR digest 불일치, artifact 검증/공간 부족, scan 실패는 중단 조건이다. 새 main과
  head에 대해 새 run을 시작한다. artifact는 1일 후 만료되므로 만료 후에는
  소스/이미지 증명에 이전 artifact를 사용하지 않는다.
- 부분 push가 남으면 그 run의 `qa-pr-*` 태그와 각 digest를 정확히 열거하고
  production `latest`·성공 manifest·다른 QA 참조가 없는지 확인한다. 릴리스
  담당자가 대상 repository/tag/digest와 개수를 고정한 뒤에만 해당 태그를
  정리하고 삭제 후 readback한다. 다른 태그나 untagged image를 묶어서 지우지
  않는다. 완료 receipt가 없으면 부분 이미지를 QA 후보로 사용하지 않는다.
- ARM64 hosted runner의 14 GB 저장 공간에서 AI 모델·base·archive가 동시에
  커질 수 있다. 빌드 실패는 비용/용량 신호이며 production runner나 자격
  증명 작업으로 PR Docker build를 옮겨 해결하지 않는다. 더 큰 격리 runner가
  필요하면 별도 운영 변경으로 검토한다.
