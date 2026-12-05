# 정성원 개발 큐와 ECS 역할 설계

`identity.py`는 서울 계정에서 `academy-v1-development-jsw-review-` 접두사의 `ai`, `tools`, `messaging`, `video-delete-r2` 네 개의 SQS 표준 큐를 준비한다. SDK의 큐 URL 조회, 속성 조회, 등록 호출을 위한 API 권한과 배포 시 설정 주입 권한을 별도 정책으로 출력한다. IAM 역할과 ECS 서비스의 생성은 별도 배포 단계다.

```sh
python -B scripts/v1/jsw_review/identity.py --show-spec
python -B scripts/v1/jsw_review/identity.py
python -B scripts/v1/jsw_review/identity.py --apply-queues
python -B -m unittest scripts.v1.jsw_review.test_identity -v
```

기본 실행은 큐 소유권과 정책 시뮬레이션을 조회한다. 적용 시 공용 배포 잠금을 취득하고 생성 직전마다 잠금 소유를 확인한다. 네 큐는 SQS 관리 암호화와 개발 테넌트 소유 태그를 사용한다. 기존 이름의 소유권·정책·암호화가 다르면 중단한다. 중간에 멈추면 같은 명령이 이미 생성한 큐의 설정을 검사한 뒤 나머지를 만든다. 소비자는 별도 워커 경계에서 배포·검증한다.

## ECS 배포 시 권한

AI·Tools·메시징 소비자는 프로세스별 전용 Fargate 서비스와 역할을 쓴다. `ai_tools.py roles --kind KIND`는 해당 작업자의 역할·로그·경보를 준비하고 IAM의 실제 정책 결정을 조회한다. 소비자는 자기 큐에서 수신·삭제·가시성 갱신을 할 수 있다. 실행 역할은 해당 이미지와 DB 프록시를 가져오고 작업자의 DB·R2·TLS 캐시 비밀을 주입한다. AI만 서울의 글로벌 Nova 2 Lite 프로필을 호출할 수 있으며 직접 모델 접근은 허용하지 않는다. 프로필은 국외에서 처리될 수 있고, 정성원 검수 화면은 합성 자료와 교사 동의를 전제로 한다. [AWS 글로벌 추론 프로필](https://docs.aws.amazon.com/bedrock/latest/userguide/global-cross-region-inference.html)

공식 후보 영수증과 이미지 검사 통과 후 `ai_tools.py rehearse --kind KIND --run RUN`으로 전용 태스크를 띄운다. 태스크는 자기 역할·DB·학원·비공개 버킷·큐·TLS 캐시를 확인한 후 패키지의 워커 진입점을 실행한다. 합성 작업에서 성공한 DB 결과, 큐 ACK와 화면에서 내려받은 실제 산출물을 확인한 뒤 `ai_tools.py promote --kind KIND --run RUN --rehearsal ARN`으로 같은 정의를 승격한다. 서비스가 해당 정의에서 정상인 것을 확인하고 리허설 태스크를 종료한다. 큐에서 20분 이상 기다리는 작업과 AI·Tools의 15분 내 작업 실패 2건은 전용 CloudWatch 경보로 확인한다. 실패 시 담당자는 전용 서비스 로그에서 작업 ID와 큐 ACK를 대조하고 원본·체크포인트를 보존한 채 다시 시도한다.

| 주체 | 실행 시점 | 허용 범위 |
| --- | --- | --- |
| `academy-jsw-review-task` | Django API에서 AWS SDK 사용 | 전용 큐 네 개에서 `GetQueueUrl`, `GetQueueAttributes`, `SendMessage` |
| `academy-jsw-review-execution` | ECS가 태스크 시작 | `/academy/jsw-review/{db,db-client,r2,origin,tunnel,app}` 여섯 파라미터의 `ssm:GetParameters`, API·전용 PgBouncer·전용 cloudflared ECR pull, 전용 로그 그룹 `/academy/jsw-review`의 stream 생성·쓰기 |

두 역할의 신뢰 주체는 `ecs-tasks.amazonaws.com`이고 소스 계정과 서울 ECS ARN을 고정한다. AWS가 클러스터별 신뢰 조건을 지원하지 않아 배포자 쪽 `iam:PassRole`을 이 두 역할과 `iam:PassedToService=ecs-tasks.amazonaws.com`에 제한해야 한다. 실행 역할에서 ECR 로그인만 전체 리소스를 요구한다. SSM은 표준 AWS 관리 키를 전제한다. 고객 관리 키를 사용하는 경우 별도 정확한 KMS 키와 SSM 경유 조건을 검토한다. ECS가 각 컨테이너의 `secrets`에 지정된 값만 주입하도록 구성하고, DB 프록시 자격과 터널 자격은 해당 컨테이너에만 배정한다. 하나의 SSM JSON에 섞인 여러 자격을 다른 권한의 컨테이너에 통째로 주입하지 않는다. 애플리케이션 태스크 역할로 SSM에서 비밀을 읽는 권한은 부여하지 않는다. [AWS ECS 태스크 역할](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-iam-roles.html), [태스크 실행 역할과 SSM 주입](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task_execution_IAM_role.html)

AWS IAM 시뮬레이션은 명시한 두 권한 문서의 허용·거부 결과를 확인한다. 실제 태스크의 역할 인수, 이미지 pull, 설정 주입 및 SQS 호출은 별도 배포 후 확인한다. 역할을 공유 QA 호스트에 연결하거나 호스트용 별도 SSM 자격을 발급하지 않는다.

## 2026-12-05 서울 사전 확인

- 전용 큐 4개를 공용 잠금 아래 생성했다. 재실행은 기존 4개를 읽어 동일 계정·리전·소유 태그·암호화·개별 정책을 검증했다. 가시·처리 중·지연 메시지는 모두 0개였다. 제안한 두 역할 문서의 AWS IAM 정책 시뮬레이션 68건과 로컬 회귀 검사 6건이 통과했고 잠금 해제를 재조회했다.
- 기존 개발 호스트는 ECS 미등록이었다. 해당 역할의 `ecs:RegisterContainerInstance`, `ecs:DiscoverPollEndpoint`, `ecs:Poll`은 IAM 시뮬레이션에서 모두 거부됐다. ECS 클러스터 세 개는 Batch 명칭이며 서비스, 등록 인스턴스, 실행 중 태스크가 각각 0이었다. EKS 클러스터, 정성원 개발 명칭의 EC2, 해당 테넌트·앱 태그의 EC2/ECS/EKS/App Runner/Lambda 컴퓨트는 조회 범위에서 0이었다.
- 기존 VPC에는 사용 가능한 NAT, NAT 기본 경로, IPv6 기본 경로, SQS VPC 엔드포인트가 없었다. IPv4 인터넷 게이트웨이 기본 경로는 세 개였다. EC2의 `awsvpc` 태스크 ENI는 공인 IPv4를 받을 수 없어 이 상태로 외부 R2에 도달할 수 없다. 전용 ENI와 IMDS 차단을 추가해도 동일 EC2의 앱은 커널을 공유한다. [AWS EC2 태스크 네트워킹](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-networking-awsvpc.html), [AWS 태스크 격리 경계](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task-iam-roles.html)
- 기존 Docker 브리지의 아웃바운드가 가능해도, 호스트 교체 시 보호된 설정 주입과 단기 태스크 자격 발급은 별도 제어기가 필요하다. 독립 Fargate 태스크는 기존 서울 VPC/IGW, 태스크 공인 IPv4, 수신 규칙이 없는 보안 그룹으로 외부 송신을 할 수 있다. 배포 전에는 전용 DB 허용 경로와 서비스 비용을 확인한다. 기존 공용 QA 호스트의 공식 접근 경계는 [상시 개발 런타임](../../../docs/operations/persistent-development-runtime.md)을 따른다.
