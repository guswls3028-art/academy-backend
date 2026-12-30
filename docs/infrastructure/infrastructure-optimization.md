# V1.1.0 Infrastructure Optimization Design

**Version:** V1.1.0
**Date:** 2026-03-15
**SSOT Status:** ⚠️ HISTORICAL — superseded by V1.2.0 (2026-04-30) + 영상 파이프라인 대정비 (2026-05-10).
**Scope:** Performance, Cost, Stability, Operational Safety
**Review Status:** Substantially Complete 2026-03-15. ECR lifecycle CONFIRMED working 2026-03-17.

> **주의 (2026-05-11):** 본 문서는 V1.1.0 시점의 설계 기록이며 현재 운영 상태와 다른 부분이 다수 있다.
> - **VIDEO_WORKER_MODE / DAEMON_MAX_DURATION_SECONDS:** 2026-05-10 daemon mode 폐기. 모든 영상이 AWS Batch 처리.
> - **video long path:** 2026-05-10 폐기. queue/CE/jobdef 모두 AWS 에서 삭제.
> - **VCPU=8, MEM=16GB, jobdef timeout 6h, R2 병렬 업로드:** 2026-05-10 적용. 본 문서 수치와 다름.
>
> 현재 운영 SSOT:
> - `backend/docs/releases/README.md`의 CURRENT 행
> - `backend/docs/infrastructure/video-cron-jobs.md` (cron 7종 책임 분담)
> - `backend/apps/worker/video_worker/README.md` (batch_main 단독)
> - 영상 파이프라인 대정비 메모 (2026-05-10)
>
> 본 문서는 *왜 그 시점에 그렇게 결정했는지* 의 history 가 필요할 때만 참조.

> **Historical label warning:** `[CURRENT]` below means current at the V1.1.0 writing
> time, not current production. Use the SSOT links above for live operation.
> This document describes both V1.1.0 infrastructure reality and proposed improvements.
> Items marked **[CURRENT]** were already implemented at that time.
> Items marked **[PROPOSED]** require code/infra changes before they take effect.
> Items marked **[COMPLETED]** were implemented during the V1.1.0 optimization pass.

---

## 1. Design Principles

1. **API stability is non-negotiable.** API serves real users; no CPU-heavy work on API instances.
2. **Video processing is a separate program.** Video worker owns all encoding; never shares an instance with API.
3. **Tenant isolation is absolute.** No change in this document weakens tenant boundaries.
4. **Correctness over speed.** Fast execution is valued, but never at the cost of data integrity or tenant safety.
5. **Non-wasteful, not cheap.** Eliminate unjustified waste; do not cut where UX or reliability suffers.
6. **Zero-downtime deployment must never break.** API uses ASG-native
   launch-before-terminate with MinHealthyPercentage=100% and
   MaxHealthyPercentage=200%; workers use MinHealthyPercentage=0% (SQS buffers
   during refresh).

---

## 2. Target Architecture

```
                     ┌──────────────────────────────────┐
                     │       Cloudflare Pages + R2       │
                     │    Frontend SPA + Video Storage   │
                     └───────────────┬──────────────────┘
                                     │
                     ┌───────────────▼──────────────────┐
                     │    ALB (academy-v1-api-alb)       │
                     │    Target: /healthz (liveness)    │
                     └───────────────┬──────────────────┘
                                     │
         ┌───────────────────────────┼───────────────────────────┐
         │                           │                           │
┌────────▼─────────┐  ┌─────────────▼──────────┐  ┌─────────────▼──────────┐
│  API Server       │  │  Messaging Worker      │  │  AI Worker             │
│  t4g.medium       │  │  t4g.small             │  │  t4g.medium            │
│  ASG: min=1 max=3 │  │  ASG: min=1 max=3     │  │  ASG: min=1 max=5     │
│  Gunicorn 4w      │  │  SQS long-poll         │  │  SQS long-poll         │
│  gevent           │  │  Kakao via Solapi      │  │  1 warm + burst        │
│  ❌ No ffmpeg     │  │                         │  │                        │
│  ❌ No video      │  │                         │  │                        │
│     daemon        │  │                         │  │                        │
└──────────────────┘  └─────────────────────────┘  └────────────────────────┘
         │
         │  ┌─────────────────────────────────────────────────┐
         │  │  Video Worker [PROPOSED: dedicated ASG]            │
         │  │  ⚠ c6g.medium+ recommended (NOT t4g burstable)  │
         │  │  Daemon mode: videos < 90 min [PROPOSED: currently 30min] │
         │  │  Batch fallback: videos >= 90 min [PROPOSED]     │
         │  │  Owns: download, ffmpeg, upload, publish         │
         │  │  Isolated from API completely                    │
         │  │                                                  │
         │  │  CURRENT STATE: Video daemon is ACTIVE on an       │
         │  │  unmanaged instance (VIDEO_WORKER_MODE=daemon),  │
         │  │  processing videos ≤90min. NOT via CI/CD.        │
         │  │  TARGET: Create academy-v1-video-worker-asg      │
         │  │  with launch template + CI/CD deploy job.        │
         │  └─────────────────────────────────────────────────┘
         │
┌────────▼──────────────────────────────────────────────────────┐
│  RDS db.t4g.medium  │  ElastiCache cache.t4g.small (Redis)   │
│  PostgreSQL 15      │  1 node                                 │
│  Single-AZ, 20GB    │  Progress tracking + session cache      │
└───────────────────────────────────────────────────────────────┘
         │
┌────────▼─────────────┐  ┌─────────────────────────────┐
│  SQS Queues (4)       │  │  AWS Batch (fallback)        │
│  ai + ai-dlq          │  │  Long video >= 90min only    │
│  messaging + msg-dlq  │  │  On-demand, terminates after │
└───────────────────────┘  └─────────────────────────────┘
```

### Service Ownership Rules (ABSOLUTE)

| Service | Owns | Must NOT do |
|---------|------|-------------|
| **API** | HTTP requests, presigned URLs, DB writes, health endpoints | ffmpeg, video daemon, any CPU-heavy batch work |
| **Messaging Worker** | SQS → Solapi Kakao Alimtalk, scheduled sends | Video encoding, AI tasks |
| **AI Worker** | OCR, Excel parsing, document analysis | Video encoding, messaging |
| **Video Worker** | Video download, ffmpeg encode, R2 upload, HLS publish | API request handling |
| **Video Batch** | Long videos (>= 90 min) via AWS Batch | Short video processing |

---

## 3. Video Pipeline Design

### 3.1 Encoding Strategy: 2-Tier ABR with Aspect Ratio Preservation **[IMPLEMENTED 2026-03-16]**

현재 인코딩 설정과 검증은 [Video Batch 운영 문서](../operations/runbooks/video-batch.md#hls-encoding)를 따른다. 아래 표는 초기 구현 당시 설정이다.

**구현 완료.** CRF 기반 2단계 ABR. 원본 비율 정확 보존.

| Variant | 해상도 | CRF | maxrate | bufsize | Profile | Audio |
|---------|--------|-----|---------|---------|---------|-------|
| v2 (고화질) | 원본 유지 (≤1080p) | 18 | 12000k | 18000k | High L4.1 | AAC 128k |
| v1 (중화질) | 720p 비율 보존 | 21 | 5000k | 7500k | Main L3.1 | AAC 128k |

**핵심 변경:**
- 고정 비트레이트 → CRF 기반 품질 제어 (장면별 비트레이트 자동 조절)
- 16:9 강제 스케일링 → 원본 비율 정확 보존 (`_compute_output_resolution`)
- 휴대폰 rotation 메타데이터 자동 처리 (90°/270° w↔h 스왑)
- 원본 ≤720p인 경우 단일 variant (업스케일 방지)
- `VIDEO_WORKER_MODE`: 코드 기본값은 `batch`. 운영 비관리 인스턴스는 환경변수로 `daemon` 설정하여 ≤90min 영상 처리 중
- preset: `slow` (텍스트/판서 디테일 보존 우선)
- 2026-04-27: SSOT 정정 — 코드(`apps/worker/video_worker/video/transcoder.py`) 운영값과 동기화. 이전 표(CRF 20/23, preset medium)는 미반영 초안.

**인코딩 시간 (c6g.xlarge 4 vCPU 기준):**
| 영상 길이 | 소요 시간 |
|----------|----------|
| 1분 | ~3분 |
| 10분 | ~15분 |
| 60분 | ~60분 |
| 173분 | ~90-120분 |

**기존 영상 정책:** 원본 파일은 인코딩 성공 후 자동 삭제. 기존 운영 영상 재인코딩 불가 → 현재 HLS 유지. 신규 업로드부터 새 정책 적용.

**Video Worker Instances: AWS Batch Compute Environments**

| CE | 인스턴스 | max vCPU | 용도 |
|----|---------|----------|------|
| academy-v1-video-batch-ce-200gb | c6g.4xlarge / c6g.2xlarge / c6g.xlarge | 40 | 전체 영상 인코딩 |
| academy-v1-video-ops-ce | m6g.medium | 1 | scan/reconcile 운영 작업 |

- 전체 min=0 → 영상 없을 때 0대, 비용 없음
- 비버스트 전용 CPU → 인코딩 성능 안정적

### 3.2 Text Readability — Resolved

V1.1.0 패치로 고화질 variant(v2)가 원본 해상도를 유지하므로 720p 고정 출력의 텍스트 가독성 리스크는 해소됨. 저속 네트워크 시 v1(720p)로 fallback되지만, CRF 23 + 3000kbps로 기존(고정 2500kbps)보다 품질 향상.
| Whiteboard lecture | Any tablet | Board text readable |

**If QA fails → upgrade to single 1080p:**

```python
# One-line change to switch to 1080p
HLS_VARIANT = {
    "name": "1",
    "width": 1920,
    "height": 1080,
    "video_bitrate": "5000k",
    "audio_bitrate": "128k",
}
```

Architecture supports this switch with zero structural changes.

### 3.3 Source Resolution Protection

> [NOTE: This code snippet shows a PROPOSED approach that was not implemented. Actual source resolution logic is in `transcoder.py:_compute_output_resolution()`.]

```python
def _select_variant(input_w: int, input_h: int) -> dict:
    """Do not upscale. If source < 720p, encode at source resolution."""
    if input_w >= HLS_VARIANT["width"] and input_h >= HLS_VARIANT["height"]:
        return HLS_VARIANT
    return {
        **HLS_VARIANT,
        "width": input_w or HLS_VARIANT["width"],
        "height": input_h or HLS_VARIANT["height"],
        "video_bitrate": "2000k",  # Lower bitrate for lower resolution
    }
```

### 3.4 Video Duration Routing

| Duration | Route | Worker |
|----------|-------|--------|
| < 90 min | Daemon (DB polling) | Video Worker ASG |
| >= 90 min | AWS Batch (`SPOT` standard CE) | Batch compute environment |

**Config [APPLIED 2026-03-17]:** `DAEMON_MAX_DURATION_SECONDS=5400` (changed from 1800 in `base.py`, `daemon_main.py`, `video_encoding.py`)

**Video concurrency limits [CURRENT]:** `VIDEO_TENANT_MAX_CONCURRENT=9999`, `VIDEO_GLOBAL_MAX_CONCURRENT=9999` (previously tenant=2/global=20; removed as bottleneck since Batch CE max vCPU provides natural capacity ceiling).

The 90-minute threshold balances:
- Most academy lectures are 60-90 minutes → daemon handles majority
- A 2-hour video takes ~2.5h to process, blocking the daemon queue for too long
- 90 min covers the vast majority of lectures while keeping daemon queue responsive
- Videos >= 90 min route to Batch with dedicated resources and no queue-blocking risk

### 3.5 Upload Path (Future Improvement)

**Current:** Single presigned PUT (2-hour expiry)
**Target:** Multipart presigned upload for files > 100MB

```
[Browser]
  1. POST /videos/upload/init → {upload_id, parts[{partNumber, presignedUrl}]}
  2. PUT each part (5-10MB chunks) → R2 (3-5 parallel)
  3. POST /videos/upload/complete → completeMultipartUpload → ffprobe → enqueue
```

**Benefits:** Resumable uploads, per-part retry, progress tracking, 1GB upload in ~1-2min vs 5-10min.

### 3.6 Performance Expectations

> **[SUPERSEDED]** This table was for a proposed single-720p approach that was NOT implemented. Actual encoding: 2-tier ABR (CRF 20 original + CRF 23 720p), preset=medium. These performance projections are INVALID for the current system. See §3.1 for the implemented encoding strategy.

| Metric | Before (2-variant, medium preset) | After (single 720p, fast preset) | Improvement | Source |
|--------|-----------------------------------|----------------------------------|-------------|--------|
| FFmpeg encode time (10min video) | ~8 min | ~4 min | **~50% faster** | Variant reduction (~25%) + preset (~35%) |
| HLS segments generated | ~300 (2×150) | ~150 | **50% fewer** | Variant reduction |
| R2 upload files | ~300 | ~150 | **50% fewer** | Variant reduction |
| publish_tmp_to_final copies | ~300 | ~150 | **50% faster** | Variant reduction |
| Total time-to-ready (10min video) | ~15 min | ~7.5 min | **~50% faster** | Combined |
| Storage per 10min video | ~230 MB | ~260 MB | +13% (acceptable) | Higher single-variant bitrate |

**Note:** The two improvement sources are independent and measured separately:
- **Variant reduction** (2→1): eliminates ~50% of segments and removes `split` filter_complex. Encoding time savings ~25%.
- **Preset change** (`medium`→`fast` + `-refs 3`): faster per-frame encoding with compensated reference frames. Encoding time savings ~35%.
- Combined total is multiplicative: `(1 - 0.25) × (1 - 0.35) ≈ 0.49`, yielding ~50-55% improvement.

---

## 4. ECR Operational Safety Design

### 4.1 Problem Statement

ECR is not a cost problem. It is an **operational safety problem**. **[COMPLETED — cleanup executed 2026-03-15, lifecycle policy re-applied]**

**Root cause chain:**
1. Docker buildx produces OCI Image Index (multi-arch manifest list) per build
2. Each Index references one Platform Manifest (linux/arm64 child)
3. When `:latest` tag moves to new build, previous Index becomes untagged
4. Previous Platform Manifest remains referenced by its parent Index
5. Lifecycle policies existed but **never evaluated** (`lastEvaluatedAt: 1970-01-01`)
6. `batch-delete-image` on child manifests fails: `ImageReferencedByManifestList`
7. Result: 34,098 images / 5,207 GB accumulated across 5 repos

**This is not just expensive ($213/month). It is a deployment integrity risk:**
- Bloated repos slow ECR operations
- Rollback SHA lookups become harder in noise
- Storage costs grow unboundedly without intervention

### 4.2 Protected Image Set

**Before any deletion, the protected set must be identified:**

| Protected Category | Criterion | Reason |
|-------------------|-----------|--------|
| Current production | Images with `:latest` tag | Active deployment |
| Recent rollback points | Newest 10 images bearing only recognized release SHA tags | Rollback capability |
| Runtime and rollback | Active instance, launch template, Batch definition and successful release manifest digests | Running and recoverable deployments |
| Other tags | QA, manual, unknown or mixed non-release tags remain outside digest deletion | Digest deletion removes all aliases |
| Manifest children | Platform manifests referenced by any protected Index | Structural integrity |

**Rule: NEVER delete a protected image. All cleanup operates on the complement of the protected set.**

### 4.3 Manifest-Aware Cleanup Strategy

Deletion order matters due to OCI Image Index → Platform Manifest references.

```
Step 1: Enumerate all images (full pagination)
Step 2: Resolve runtime digests, protected tags and index children.
Step 3: Require valid release push times before ranking releases.
        Plan only unprotected old release or untagged digests.
Step 4: Recheck tags, push time and manifest type before each batch.
  Phase A: Delete planned indexes first to release child references.
  Phase B: Delete planned platform manifests.
Step 5: Check receipts and read back retained and removed digests.
  Phase C: Leave newly observed digests for the next inventory.
```

**Implementation:** `scripts/v1/ecr-cleanup.py` (manifest-aware, 3 modes: `--dry-run`, `--execute`, `--verify`)

The release workflow runs ECR cleanup under its deployment lock. The weekly
workflow also runs `scripts/v1/batch-jobdef-cleanup.py` under the shared lock.
Only the main weekly workflow can retire
[expired, completed QA tags](../operations/candidate-build-only.md#완료된-qa-태그의-주간-정리)
through a separate tag-only plan. Manual dispatch with `preview_only` shows both
plans without applying them.
The Batch job only deregisters older ACTIVE revisions for the eight production
video names in `CLEANUP_NAMES`. It checks the account, region, name and revision
in each ARN, keeps the newest five per name and verifies the retained and
removed revisions. Development and unrelated definitions stay outside the plan.

Both tools require positive retention. On a changed target, incomplete response
or failed readback, inspect the affected inventory and run a fresh dry run
before resuming through the owning workflow. A partial run may have removed
some planned items. Regression tests in `tests/test_infrastructure_safety_contract.py`
use synthetic AWS replies for these cases.

### 4.4 Lifecycle Policy (V1.1.0 — Corrected)

```json
{
  "rules": [
    {
      "rulePriority": 1,
      "description": "Remove untagged images after 1 day",
      "selection": {
        "tagStatus": "untagged",
        "countType": "sinceImagePushed",
        "countUnit": "days",
        "countNumber": 1
      },
      "action": { "type": "expire" }
    },
    {
      "rulePriority": 2,
      "description": "Keep last 10 sha-tagged images",
      "selection": {
        "tagStatus": "tagged",
        "tagPrefixList": ["sha-"],
        "countType": "imageCountMoreThan",
        "countNumber": 10
      },
      "action": { "type": "expire" }
    },
    {
      "rulePriority": 3,
      "description": "Keep last 5 release/deploy tags",
      "selection": {
        "tagStatus": "tagged",
        "tagPrefixList": ["latest", "v", "prod", "main", "deploy"],
        "countType": "imageCountMoreThan",
        "countNumber": 5
      },
      "action": { "type": "expire" }
    }
  ]
}
```

**Changes from previous policy:**
- `untagged`: 7 days → **1 day** (faster cleanup)
- `sha-`: 50 → **10** (sufficient rollback window for daily deploys)
- Policy was deleted and re-applied on 2026-03-15 to force evaluation cycle

### 4.5 Tag Strategy

| Tag | Mutability | Purpose | Retention |
|-----|-----------|---------|-----------|
| `latest` | Mutable | Current production pointer | Always 1 |
| `sha-XXXXXXXX` | Immutable | Exact commit for rollback | Last 10 |
| `v*`, `prod*`, `main*`, `deploy*` | Varies | Release/environment markers | Last 5 each |
| (untagged) | N/A | Orphaned manifests from tag overwrites | 1 day |

**Catch-all rule:** Any image not matching the above patterns and older than 7 days should be considered for cleanup. The lifecycle policy's `untagged` rule handles most cases; tagged images without known prefixes should be manually reviewed.

### 4.6 Before/After Verification Protocol

**After any ECR cleanup, verify:**

```bash
# 1. Image count per repo (should be < 30 per repo)
for repo in academy-base academy-api academy-ai-worker-cpu academy-messaging-worker academy-video-worker; do
  echo "$repo: $(aws ecr describe-images --repository-name $repo --query 'length(imageDetails)' --output text)"
done

# 2. Storage per repo (should be < 20 GB total)
# (use ecr-cleanup.py --verify)

# 3. Lifecycle policy evaluation status
for repo in ...; do
  aws ecr get-lifecycle-policy --repository-name $repo --query lastEvaluatedAt --output text
done
# Must NOT be 1970-01-01. If still epoch after 48h post-policy-apply, escalate.

# 4. Tagged images still intact
for repo in ...; do
  aws ecr describe-images --repository-name $repo --filter tagStatus=TAGGED --query 'imageDetails[*].imageTags' --output json
done
# Must contain :latest and recent sha- tags
```

### 4.7 Recurrence Prevention

| Mechanism | Purpose |
|-----------|---------|
| Lifecycle policy on all repos | Automatic cleanup of untagged (1 day) and excess sha- (>10) |
| `ecr-cleanup.py --verify` in post-deploy | Catch evaluation failures early |
| Weekly `lastEvaluatedAt` check | Detect if lifecycle stops evaluating |
| CI build report includes image count | Visibility into accumulation trends |
| Weekly cleanup workflow and verification scripts | Keep ECR cleanup executable and independently verifiable |

---

## 5. Cost Optimization

### 5.1 Before/After Cost Projection

| Service | Before (monthly) | After (monthly) | Change | Notes |
|---------|-----------------|-----------------|--------|-------|
| **ECR Storage** | **$213** | **~$5** | **-98%** | 5.2TB → <50GB after cleanup (검증 완료 2026-03-17) |
| **VPC** | $82 | ~$20 | -76% | Interface endpoints removed, self-resolving |
| **EC2 Compute** | $87 | API + Messaging + AI + Tools 각 1대 baseline, backlog 시 worker burst | Stability floor increased | 사용자 대기 경로의 콜드스타트를 없애기 위해 4개 런타임을 warm 유지하고, SQS backlog에서만 추가 확장 |
| **RDS** | $136.44 MTD (2026-06-01..25) | ~$73/mo instance compute floor + storage/backup | -$73/mo projected compute | SSOT downsize to db.t4g.medium, applied |
| **ElastiCache** | $38 | $38 | 0% | Keep cache.t4g.small |
| **EC2-Other** | $44 | $35 | -20% | IPv4 reduction where possible |
| **ALB** | $10 | $10 | 0% | Required |
| **Tax** | $61 | ~$25 | Proportional | |
| **Total** | **~$606** | **managed-service floor + 4 warm EC2 + worker burst** | **usage dependent** | 과거 scale-to-zero 추정치는 더 이상 현재 정책이 아니다. 실제 비용은 다음 완전한 Cost Explorer 기간으로 검증 |

**Cost floor (current reliability policy):** API, Messaging, AI, Tools 각 1대 + managed services. AI/Tools의 추가 상시 비용은 학생 Excel 분석과 문서 변환 첫 요청이 꺼진 인스턴스를 기다리거나 실패하던 운영 비용을 제거하기 위한 선택이다. RI 여부는 warm baseline 적용 후 3개월의 실제 사용률과 Cost Explorer 데이터를 보고 결정한다.

### 5.1.1 Worker Warm-Baseline Policy

| Worker | Current SSOT | Savings | Justification |
|--------|--------------|---------|---------------|
| **Messaging** | t4g.small min/desired=1/1 max=3 | ~$15.18/mo projected compute reduction vs t4g.medium | 90-day CPU avg 0.50%, peak 57.41%; live container ~80 MiB and host available memory 84.3%. Account recovery and Alimtalk delivery stay warm. |
| **AI** | t4g.medium min/desired=1/1 max=5 | One-instance reliability floor | 학생 Excel/문제 생성 첫 요청을 즉시 처리하고, worker-owned live SQS depth 확인 후 burst 용량만 1대로 축소한다. |
| **Tools** | t4g.small min/desired=1/1 max=2 | One-instance reliability floor | Excel/PPT/PDF 변환 첫 요청의 cold start를 제거하며, SQS backlog에서만 2대까지 확장한다. |
| **API** | t4g.medium min/desired=1/1 max=3 | One always-on instance retained | Target tracking adds capacity during bursts; CI preserves desired capacity and Instance Refresh launches the replacement first. |

**Worker Capacity Policy (SSOT):**

Messaging, AI, and Tools idle capacity is min/desired=1/1 because account recovery, student import/AI, and document conversion are user-facing wait paths. Jobs enter SQS, CloudWatch alarms add burst capacity on visible messages, and idle scale-in returns each worker to its one-instance baseline. Release CI first converges the stable baseline, then pins the candidate digest and refreshes with `MinHealthyPercentage=100`, `MaxHealthyPercentage=200`.

### 5.1.2 Reserved Instance Recommendation [PROPOSED]

| Resource | RI Type | On-Demand | RI Price | Savings |
|----------|---------|-----------|----------|---------|
| API t4g.medium x1 | 1yr no-upfront | $29/mo | $18/mo | $11/mo |
| RDS db.t4g.medium | 1yr no-upfront | $0.102/hr on-demand | $0.0792/hr | consider only after 3 months stable on medium |
| **Total RI savings** | | | | **API known + RDS TBD after 3 months** |

**Note:** Only commit to RIs after 3 months of stable warm-baseline usage. AI/Tools now have a one-instance reliability floor, but that policy change alone is not sufficient evidence for a reservation purchase.

### 5.2 What NOT to Cut

| Resource | Why Keep |
|----------|---------|
| API t4g.medium | Gunicorn 4w + gevent needs headroom; downsizing risks latency spikes |
| RDS db.t4g.medium | Current SSOT target after downsize; keep until connection, memory, and slow-query data proves another move safe |
| Redis cache.t4g.small | Video progress + session cache; t4g.micro has only 0.5GB |
| API/Messaging/AI/Tools baseline | All four user-facing runtimes keep one warm instance; worker queues still own burst scale-out. |
| ASG refresh 100%/200% | Launch-before-terminate keeps each one-instance warm baseline available while a candidate is replaced. |

**Measured right-size (2026-07-25):** Messaging moved from `t4g.medium` to `t4g.small`. API stayed `t4g.medium` after a 99.87% CPU burst; RDS/Redis stayed at current classes because their 30-day memory/credit lows did not prove another safe reduction. Evidence: `docs/reports/cost-waste-audit.latest.md`.

### 5.3 Cost Guardrails

**AWS Budget alerts (calibrated to API baseline + worker burst runtime):**
- $300: Informational — steady-state confirmation or expected AI burst
- $340: Warning — investigate sustained cost spike
- $380: Action required — check for runaway resources

### 5.4 Stale Infrastructure Detection Checklist (Monthly)

- [ ] ECR total images < 100 per repo
- [ ] ECR lifecycle `lastEvaluatedAt` is recent (not epoch)
- [ ] No unattached EBS volumes
- [ ] No unassociated Elastic IPs
- [ ] No orphaned NAT Gateways
- [ ] SQS DLQ depth = 0
- [ ] No stopped/unused EC2 instances
- [ ] CloudWatch log groups have retention set (not "Never Expire")

---

## 6. Deployment & Safety

### 6.1 Zero-Downtime Deployment (Updated 2026-03-16)

**API 무중단 배포 — ASG-native launch-before-terminate:**
1. API Launch Template를 검증된 candidate digest로 pin하되 ASG `min`과
   `desired`는 바꾸지 않는다.
2. 현재 burst로 `desired == max`인 경우에만 후보 한 대를 먼저 띄울 수 있도록
   max ceiling을 `desired + 1`로 잠시 확장한다.
3. Instance refresh를 `MinHealthyPercentage=100%`,
   `MaxHealthyPercentage=200%`, `InstanceWarmup=300s`,
   `SkipMatching=false`로 실행한다. 후보가 ALB healthy와 warmup을 통과한 뒤
   기존 인스턴스를 drain한다.
4. 임시 max ceiling을 성공·실패/보상 뒤 원래 값으로 복구하고 readback한다.
   target tracking은 계속 실제 부하에 맞춰 desired를 소유한다.

**워커 배포:**
- `MinHealthyPercentage=0%`, `InstanceWarmup=120s`
- Scale-up 불필요 (SQS 큐가 버퍼 역할, 일시적 워커 부재 허용)

**IAM 요구사항:** `autoscaling:UpdateAutoScalingGroup` (포화 상태의 임시 max
ceiling 확장/복구에만 필요)

**CRITICAL — 배포 후 워커 검증 필수:**
워커 장애는 사일런트 장애. API 200 반환하면서 SQS에 잡만 쌓이고, 사용자는 "영상이 안 나와요" "알림이 안 와요"만 보고한다. 배포 후 반드시:
1. 3개 ASG 인스턴스 Healthy + InService
2. SSM `docker ps` → 3개 컨테이너 `(healthy)`
3. SQS 큐 적체 0, DLQ 0
→ 상세: **RUNBOOK-DEPLOY-CHECKLIST.md** § Step 2~3

### 6.2 CI/CD Concurrency Safety Fix **[COMPLETED]**

**Problem:** `v1-build-and-push-latest.yml` uses `cancel-in-progress: true`. If push B arrives while push A's ASG refresh is in progress, the workflow for push A is cancelled — but the ASG refresh continues as an orphaned AWS operation. The new push B then starts its own ASG refresh, potentially causing two simultaneous refreshes.

**Fix options (choose one):**
1. **`cancel-in-progress: false`** (recommended): Queue push B until push A completes. Simpler, no orphan risk. Slightly slower throughput on rapid pushes.
2. **ASG refresh-in-progress guard**: Before starting ASG refresh, check `InstanceRefreshes` status. If `InProgress`, wait/skip. More complex but allows cancellation of build-only steps.

**Recommended:** Option 1 — change to `cancel-in-progress: false` in the workflow file.

```yaml
concurrency:
  group: v1-build-and-push-latest
  cancel-in-progress: false  # CHANGED: prevent orphaned ASG refreshes
```

### 6.3 Video Batch Deploy Workflow **[SUPERSEDED]**

`video_batch_deploy.yml` was removed. Video worker build/deploy now runs through `.github/workflows/v1-build-and-push-latest.yml` and the v1 resource scripts. Do not reintroduce a separate Video Batch workflow unless the release architecture is explicitly revised.

### 6.4 Worker Drain Strategy (Already Implemented)

All workers handle SIGTERM gracefully:
- **Messaging:** Complete current message → visibility timeout resets for unfinished
- **AI:** Same pattern as messaging
- **Video daemon:** `_shutdown_event` → complete current job → exit
- **Video batch:** SIGTERM → mark job as RETRY_WAIT → safe for spot/scale-in

No additional drain work needed.

### 6.5 Migration Safety (Unchanged)

- Additive only (nullable/default columns)
- No column renames/drops in single release
- Two-release process for breaking schema changes
- Migration runs before API instance refresh using the newly built SHA image in GitHub Actions.
- **Migration-before-runtime failure contract:** additive columns alone do not prove old-code compatibility; historical-ORM tests must prove old INSERT defaults/nullability and the migration itself must not emit states the old binary mutates incorrectly. If runtime deploy fails after a verified rolling-compatible migration, leave the schema in place and roll forward. Generic reverse migration and stateful image rollback remain prohibited.
- **[COMPLETED] `CONN_HEALTH_CHECKS: True`** added to DATABASES settings in both `base.py` and `worker.py`. Without this, Django reuses stale DB connections after RDS recovery, causing post-recovery errors for up to 60 seconds (CONN_MAX_AGE=60).

---

## 7. Monitoring & Continuous Verification

**Existing CloudWatch alarms (confirmed 2026-06-12, enforced by `Ensure-VideoCloudWatchAlarms`, 5 active):**
- `academy-video-BatchJobFailures` (AWS/Batch Failed)
- `academy-video-DeadJobs` (Academy/Video DeadJobs)
- `academy-video-FailedJobs` (Academy/Video FailedJobs)
- `academy-video-QueueRunnable` (AWS/Batch RUNNABLE)
- `academy-video-UploadFailures` (Academy/Video UploadFailures)

**Gap:** Video monitoring exists. API/RDS/Redis/SQS/Messaging alarms are NOT yet created — these are recommended additions below.

| Metric | Threshold | Check Frequency | Action |
|--------|-----------|-----------------|--------|
| `/healthz` response | 200 | Every deploy + continuous ALB | Page on failure |
| `/health` response | 200 | Every deploy | Investigate DB |
| SQS DLQ depth | 0 | Daily | Investigate failed messages |
| **SQS visible backlog age** | **< 300s when `ApproximateNumberOfMessagesVisible > 0`** | **CloudWatch metric-math alarm** | **Worker scale-out/backlog stall — investigate visible messages. Long in-flight OCR jobs are guarded by worker lease/timeout instead of this alarm.** |
| ECR total images | < 100/repo | Weekly | Run ecr-cleanup.py |
| ECR `lastEvaluatedAt` | < 7 days old | Weekly | Re-apply policy if stale. **CONFIRMED working 2026-03-17 (lastEvaluatedAt: 2026-03-17T05:02:57)** |
| RDS CPU | < 70% | CloudWatch | Consider scaling if sustained |
| **RDS FreeStorageSpace** | **> 2 GB** | **CloudWatch alarm** | **Expand storage immediately** |
| **RDS DatabaseConnections** | **< 80% of max** | **CloudWatch alarm** | **Investigate connection leaks** |
| **Redis DatabaseMemoryUsagePercentage** | **< 80%** | **CloudWatch alarm** | **Review eviction policy / scale** |
| **Redis CurrConnections** | **> 0** | **CloudWatch alarm** | **Redis unreachable — messaging halts, video progress lost** |
| Monthly AWS cost | < $380 | Budget alert (calibrated to ~$255 target) | Review spending |
| ASG instances | All Healthy/InService | Every deploy | Investigate unhealthy |
| Video encoding failure rate | < 5% | Weekly (per-job logged) | Review failed jobs |
| Video time-to-ready (P95) | < 15 min for 10min video | Per-job CloudWatch metric | Tune encoding params |

---

## 8. Implementation Priority

| Order | Action | Impact | Effort | Status |
|-------|--------|--------|--------|--------|
| 1 | **CI/CD `cancel-in-progress: false`** | **Prevent orphaned ASG refreshes** | 5 min | ✅ [COMPLETED] |
| 2 | **Video Worker CI/CD** | **Build-and-push only, deploy-infra removed** | Multiple | ✅ [COMPLETED] OIDC+build-arg+permission+params+profile fixed, deploy-infra removed |
| 3 | **Video job auto-recovery** | **EventBridge rules already exist** | — | ✅ [ALREADY EXISTS] 3 rules confirmed |
| 4 | ECR manifest-aware cleanup | $200/mo savings + deployment hygiene | Done | ✅ [COMPLETED] 34,026 images deleted (5.2TB → 5.4GB) |
| 5 | ECR lifecycle policy re-apply | Recurrence prevention | Done | ✅ [CONFIRMED] Applied 2026-03-15, lastEvaluatedAt 2026-03-17T05:02:57 — working |
| 6 | Messaging business-level idempotency | Atomic claim + DB UniqueConstraint + fail-closed | 4 hours | ✅ [COMPLETED] 3-layer defense (Redis lock + DB unique + transport dedup) |
| 7 | AWS Budget alerts | Cost guardrail ($300/$340/$380) | 15 min | ✅ [COMPLETED] academy-monthly-infra created |
| 8 | ~~Single 720p encoding switch~~ | SUPERSEDED by 2-tier ABR (§3.1). Not applicable. | — | SUPERSEDED |
| 9 | DAEMON_MAX_DURATION_SECONDS → 5400 | Daemon handles up to 90min videos | 10 min | ✅ [APPLIED 2026-03-17] base.py, daemon_main.py, video_encoding.py |
| 10 | AI/Tools worker min/desired=1/1 | Remove user-facing cold start; retain SQS burst scaling | Completed | ✅ [CURRENT SSOT] `docs/ssot/params.yaml` |
| 11 | Messaging worker → t4g.small | $15.18/mo projected compute savings | 30 min | ✅ [APPLIED 2026-07-25] 30/90-day CloudWatch + live SSM memory evidence |
| 12 | Video worker ASG separation [PROPOSED] | API stability + encoding throughput | Half day | Pending (infra creation) |
| 13 | Tablet QA for 720p text | RESOLVED — 2-tier ABR retains original resolution in v2 variant (§3.2). | — | RESOLVED |
| 14 | Base image conditional build | Skip rebuild when only app code changed | 30 min | ✅ [COMPLETED] Already implemented in workflow (detect-changes job) |
| 15 | Multipart upload [PROPOSED] | Large file UX improvement | 1-2 days | Pending |

---

## 9. Rollback Runbook

### 9.1 SHA Rollback is a 2-Step Process **[COMPLETED]**

**Problem:** Digest-pinned image rollback only rolls back application code. It does NOT reverse database migrations. If the rolled-back code is incompatible with the new schema, the rollback can still fail or cause runtime errors.

**Mandatory rollback procedure:**

```
Step 1: CLASSIFY THE SERVICE
  ├── API or Messaging (persistent state-machine writer)?
  │   └── Image rollback is fail-closed. Prepare a new immutable roll-forward build.
  └── AI / Tools / isolated Video runtime?
      └── Reviewed immutable-digest rollback is available.

Step 2: DO NOT REVERSE MIGRATIONS BY DEFAULT
  - A previous binary may not understand new persisted states even when columns are additive.
  - A one-time DB/queue zero check cannot cover writes during an ASG rolling overlap.
  - Reverse only under a migration-specific runbook with writer quiesce, RDS snapshot,
    tested reverse contract, and post-restore verification.

Step 3: RECOVER
  $ git revert/cherry-pick the desired source into a new commit
  $ push and build a new immutable release image (API/Messaging roll-forward)
  # Runtime-isolated example only:
  $ pwsh scripts/v1/rollback-ai.ps1 -Sha sha-XXXXXXXX -AwsProfile default

Step 4: VERIFY
  - /healthz returns 200
  - /health returns 200
  - Test affected endpoints manually
```

### 9.2 Migration Reversal Decision Tree

```
New deployment has a bug. Should I roll back?
│
├── Bug is in application logic only (no migration in this deploy)?
│   └── Run the service rollback script; it pins a prior digest and verifies refresh/runtime. Done.
│
├── Deploy included an additive migration (new nullable column/table)?
│   └── Run the service rollback script.
│       Old code ignores new columns. No migration reversal needed.
│
├── Deploy included a column rename, type change, or constraint change?
│   └── REVERSE migration first, THEN roll back code.
│       Order matters: if you roll back code first, it will crash
│       because it expects the old schema.
│
└── Deploy included a column/table drop?
    └── Data is gone. Cannot roll back without backup restore.
        Use RDS point-in-time recovery (RPO: 5 min).
```

---

## 10. Messaging Idempotency **[Critical — must fix]**

### 10.1 Problem

Message sending (SQS → Solapi) had no durable dedup mechanism. Redis-based dedup was **fail-open**: if Redis was unavailable, messages sent without dedup checks. **[COMPLETED — fixed to fail-closed with DB dedup fallback, see code changes in libs/redis/idempotency.py and sqs_main.py]**. Previously this caused:
- Duplicate message delivery to students
- Double billing from Solapi
- User trust erosion

### 10.2 Root Cause

The messaging worker checks Redis for a dedup key before sending. If Redis is down or the key expired, the check passes and the message sends again.

### 10.3 Fix Options

| Option | Approach | Effort | Reliability |
|--------|----------|--------|-------------|
| **A: Pre-check NotificationLog** | Before send, query `NotificationLog` for matching (recipient, template, created_at > now-5min). Skip if exists. | 1 hour | High — DB is always available |
| **B: Solapi external dedup key** | Pass `messageId` to Solapi API; Solapi deduplicates on their side. | 30 min | Highest — if Solapi supports it |
| **C: DB-based dedup key** | Insert dedup record in DB before send; unique constraint prevents double-insert. | 2 hours | High |

**Recommended:** Option A (NotificationLog pre-check) as immediate fix. Option B as future enhancement if Solapi API supports external message IDs.

### 10.4 Implementation Sketch (Option A)

```python
# In messaging worker, before calling solapi_send():
from apps.notifications.models import NotificationLog
from django.utils import timezone
from datetime import timedelta

cutoff = timezone.now() - timedelta(minutes=5)
exists = NotificationLog.objects.filter(
    recipient=phone_number,
    template_code=template_code,
    created_at__gte=cutoff,
    status='SENT',
).exists()

if exists:
    logger.warning(f"Dedup: skipping duplicate message to {phone_number}")
    return  # Skip send
```

---

## 11. Accepted Risks & RPO/RTO

### 11.1 RDS Single-AZ **[Critical — accepted risk]**

| Parameter | Value |
|-----------|-------|
| **Current config** | db.t4g.medium, Single-AZ, 20GB gp3 |
| **RPO (Recovery Point Objective)** | **5 minutes** — automated backups with 5-min backup window |
| **RTO (Recovery Time Objective)** | **10-30 minutes** — Single-AZ failover requires instance replacement |
| **Downtime risk** | AZ failure → 10-30min full database outage |
| **Data loss risk** | Up to 5 minutes of transactions lost on hardware failure |
| **Multi-AZ cost** | +$71/mo (doubles RDS cost) |

**Decision:** Accept Single-AZ risk for now. Academy is a business-hours application; overnight AZ failures have low user impact. Revisit when monthly revenue exceeds $5K or user complaints about availability occur.

**Mitigation:**
- Automated daily snapshots (retained 7 days)
- Point-in-time recovery enabled (5-min granularity)
- `/healthz` is the ALB/container liveness check; `/health` checks DB connectivity for readiness and operational smoke tests
- Manual failover procedure documented: restore from snapshot → update RDS endpoint in SSM Parameter Store

### 11.2 Redis Single-Node

| Parameter | Value |
|-----------|-------|
| **Current config** | cache.t4g.small, 1 node |
| **Failure impact** | Video progress tracking lost, session cache cold |
| **Messaging impact** | **HALTS** (fail-closed by design) — messages accumulate in SQS until Redis recovers. NOT "degrades gracefully." |
| **AI/Video impact** | Degrades gracefully — progress bars stop, processing continues |
| **RTO** | ~5 minutes (ElastiCache auto-replacement) |
| **Mitigation** | Messaging halt is intentional (prevents duplicate SMS). DB dedup fallback exists. AI/Video continue without Redis. |

---

## 12. Operational Recovery Automation

### 12.1 Video Job Auto-Recovery **[ALREADY EXISTS — EventBridge]**

**Status:** Auto-recovery is already implemented via EventBridge rules (confirmed 2026-03-15):
- `academy-v1-enqueue-uploaded-videos` — re-enqueue UPLOADED videos
- `academy-v1-reconcile-video-jobs` — reconcile stale jobs
- `academy-v1-video-scan-stuck-rate` — detect stuck RUNNING jobs

**Previous assessment was incorrect:** §12.1 originally stated "no auto-recovery exists." This was wrong — EventBridge-based recovery was already deployed.

```bash
# Crontab on video worker instance (or via SSM RunCommand)
*/30 * * * * docker exec academy-video-worker python manage.py scan_stuck_video_jobs --auto-fix 2>&1 | logger -t video-recovery
```

**Behavior:**
- Runs every 30 minutes
- Finds videos stuck in `PENDING` for > 30 minutes
- Re-enqueues them for processing
- Logs actions for audit trail

### 12.2 ECR Lifecycle Verification

**Status: CONFIRMED WORKING** (lastEvaluatedAt: 2026-03-17T05:02:57). Lifecycle policies applied 2026-03-15 are actively evaluating.

For current scheduled cleanup, use `.github/workflows/weekly-ecr-cleanup.yml`
and the protections in section 4.3. The workflow already covers all six
repositories and checks the shared lock. Check current policy state and
workflow results before investigating a stale lifecycle evaluation.

### 12.3 Base Image Conditional Build [PROPOSED]

**Problem:** The CI/CD workflow rebuilds `academy-base` on every push, even when only application code changed. Base image rebuild takes ~3 minutes and is unnecessary for most deploys.

**Fix:** Add `if:` guard on the base image build job:

```yaml
build-base:
  if: github.event_name == 'workflow_dispatch' || needs.detect-changes.outputs.force_full == 'true'
  # ... existing build steps
```

This skips base image rebuild on normal pushes. Base image only rebuilds on:
- Manual workflow dispatch
- Changes to `docker/Dockerfile.base`, `requirements/common.txt`, shared
  constraints, or cross-runtime source boundaries. The legacy
  `requirements/requirements.txt` is consumed only by API and Video and does
  not invalidate the Base, AI, Messaging, or Tools images.

---

## 13. Document Lineage

| Version | Date | Changes |
|---------|------|---------|
| V1.0.3 | 2026-03-13 | Video Infrastructure (daemon/batch modes, recovery commands) — SEALED |
| V1.1.0 | 2026-03-14 | Zero-downtime deployment, selective service deploy, SHA tagging |
| V1.1.0 | 2026-03-15 | Infrastructure Optimization: ECR safety, single 720p, service separation, cost optimization |
| V1.1.0 | 2026-03-15 | Round 2 revision: CI/CD concurrency fix, rollback runbook, messaging dedup, RDS RPO/RTO, worker right-sizing, video auto-recovery, cost floor correction ($204), duration threshold 5400s, performance breakdown (50-55%), `-refs 3`, base image conditional build |
| V1.1.0 | 2026-03-15 | Implementation complete: business-level messaging idempotency (atomic claim + DB UniqueConstraint), Video Worker CI narrowed to build-and-push (deploy-infra removed, role separation), cancel-in-progress:false verified in live runs, AWS Budget created, CONN_HEALTH_CHECKS applied, params.yaml moved to SSOT root. ECR lifecycle re-check pending 2026-03-17. |
| V1.1.0 | 2026-03-16 | Zero-downtime deploy: scale-up 1→2 mechanism, IAM `UpdateAutoScalingGroup` 추가, worker refresh timeout 20min, workflow_dispatch force full build. CRITICAL: 배포 후 워커 컨테이너 검증 필수 룰 추가 (RUNBOOK-DEPLOY-CHECKLIST §Step 2-3). |
| V1.1.0 | 2026-03-17 | ECR lifecycle CONFIRMED (lastEvaluatedAt 2026-03-17T05:02:57). DAEMON_MAX_DURATION_SECONDS=5400 APPLIED. Video daemon status clarified (active on unmanaged instance). Video concurrency limits updated (9999/9999). ECR cost status → 검증 완료. |
