"""Exercise the original mock receipts and weekly sibling evidence without database access."""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import patch
from uuid import UUID

from infra.operations.development_1628 import scope, weekly
from infra.operations.development_1628.admission import RecoveryError, digest


class OriginalEvidenceTests(unittest.TestCase):
    def test_retained_content_attribution_and_visibility(self):
        owner = 1
        ids = list(range(23))
        rows = []
        for pk in ids:
            row = scope.Log(
                pk=pk,
                tenant_id=owner,
                status="sent",
                success=True,
                source_tenant_id=1628,
                message_body="synthetic",
            )
            rows.append(row)
        fields = sorted(
            f.attname
            for f in scope.Log._meta.concrete_fields
            if f.attname not in {"source_tenant_id", "retired_source_tenant_id"}
        )
        case = {
            "retained_ids_sha256": digest(ids),
            "retained_content_sha256": digest(
                [(r.pk, digest({f: getattr(r, f) for f in fields})) for r in rows]
            ),
        }
        with (
            patch.object(scope.Log.objects, "filter") as records,
            patch.object(scope, "notification_logs_for_business_tenant") as general,
            patch.object(scope, "_alimtalk_logs_for_business_tenant") as browser,
        ):
            records.return_value.order_by.return_value = rows
            general.return_value.filter.return_value.exists.return_value = False
            browser.return_value.filter.return_value.exists.return_value = False
            scope.retained_history(case, owner, ids)
            browser.return_value.filter.return_value.exists.return_value = True
            with self.assertRaises(RecoveryError):
                scope.retained_history(case, owner, ids)
            browser.return_value.filter.return_value.exists.return_value = False
            rows[0].source_tenant_id = None
            with self.assertRaises(RecoveryError):
                scope.retained_history(case, owner, ids)
            for row in rows:
                row.source_tenant_id = None
                row.retired_source_tenant_id = 1628
            scope.retained_history(case, owner, ids, retired=True)
            rows[0].retired_source_tenant_id = 1629
            with self.assertRaises(RecoveryError):
                scope.retained_history(case, owner, ids, retired=True)
            rows[0].retired_source_tenant_id = 1628
            rows[-1].message_body = "changed"
            with self.assertRaises(RecoveryError):
                scope.retained_history(case, owner, ids, retired=True)

    def test_original_worker_release_and_acknowledgments(self):
        case = json.loads(Path(scope.__file__).with_name("case.json").read_text(encoding="utf8"))
        date = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
        seal = Row(pk=case["setup_audit_id"], created_at=date)
        kinds = sorted(scope.WORKERS) * 2
        jobs = [Row(job_id=f"fixture-{i}", job_type=kind) for i, kind in enumerate(kinds)]
        rows = []
        for i, job in enumerate(jobs, 1):
            worker = scope.WORKERS[job.job_type]
            payload = {
                "release": case["original_backend_release"],
                "queue": scope.QUEUES[worker],
                "message_id": str(UUID(int=i)),
                "job_type": job.job_type,
            }
            rows.append(
                Row(pk=i, created_at=date, actor_username=worker, summary=job.job_id, payload=payload)
            )
        with patch.object(scope.OpsAuditLog.objects, "filter", return_value=rows) as query:
            count, _ = scope.original_worker_receipts(case, seal, jobs, date)
            self.assertEqual(count, 6)
            self.assertEqual(query.call_args.kwargs["payload__setup_id"], 98057)
            self.assertEqual(query.call_args.kwargs["payload__tenant_id"], 1628)
            rows[0].payload["release"] = "different-release"
            with self.assertRaises(RecoveryError):
                scope.original_worker_receipts(case, seal, jobs, date)
            rows[0].payload["release"] = case["original_backend_release"]
            rows[-1] = rows[0]
            with self.assertRaises(RecoveryError):
                scope.original_worker_receipts(case, seal, jobs, date)

    def test_weekly_siblings_and_no_delivery_evidence(self):
        date = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
        tenant = Row(pk=1628)
        token = UUID(int=9)
        dispatch = Row(
            pk=token,
            token_id=token,
            outbox_ids=[9757, 9758],
            actor_id=35,
            created_at=date,
            session=Row(lecture_id=90),
        )
        notices, publications = [], []
        for index in range(2):
            enrollment_id = 40 + index
            student = Row(tenant_id=tenant.pk, pk=index + 10, parent_id=71)
            enrollment = Row(tenant_id=tenant.pk, student=student, lecture_id=90)
            publications.append(
                Row(pk=index, enrollment_id=enrollment_id, enrollment=enrollment, body="synthetic")
            )
            origin = f"{token.hex}:{enrollment_id}"
            payload = {
                "target_id": student.pk,
                "actor_id": 35,
                "tenant_id": tenant.pk,
                "target_type": "parent",
                "message_mode": "alimtalk",
                "event_type": weekly.TRIGGER,
                "origin_type": weekly.TRIGGER,
                "origin_id": origin,
                "occurrence_key": f"weekly:{origin}",
            }
            notices.append(
                Row(
                    pk=9757 + index,
                    payload=payload,
                    origin_id=origin,
                    origin_type=weekly.TRIGGER,
                    trigger=weekly.TRIGGER,
                    business_idempotency_key=str(student.pk),
                    status="pending",
                    attempt_count=0,
                    sent_at=None,
                    last_attempt_at=None,
                    next_attempt_at=None,
                    error_message="",
                    created_at=date,
                    dispatch_key=UUID(int=10 + index),
                )
            )
        with (
            patch.object(weekly.WeeklyGuideDispatch.objects, "get", return_value=dispatch),
            patch.object(weekly.ScheduledNotification.objects, "filter") as boxes,
            patch.object(weekly.WeeklyGuidePublication.objects, "filter") as pubs,
            patch.object(weekly.NotificationLog.objects, "filter") as logs,
            patch.object(
                weekly,
                "build_enqueued_business_key",
                side_effect=lambda **kw: str(kw["payload"]["target_id"]),
            ),
        ):
            boxes.return_value.filter.return_value.order_by.return_value = notices
            pubs.return_value.select_related.return_value.order_by.return_value = publications
            logs.return_value.exists.return_value = False

            def proof():
                return weekly.weekly_proof(tenant, [35], date, date, dispatch.outbox_ids)

            self.assertRegex(proof(), "^[a-f0-9]{64}$")
            notices[0].attempt_count = 1
            with self.assertRaises(RecoveryError):
                proof()
            notices[0].attempt_count = 0
            logs.return_value.exists.return_value = True
            with self.assertRaises(RecoveryError):
                proof()
            logs.return_value.exists.return_value = False
            notices[1].payload["target_id"] = notices[0].payload["target_id"]
            with self.assertRaises(RecoveryError):
                proof()
