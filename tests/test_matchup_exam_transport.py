"""The indexer keeps question positions, never image data, across downloads."""
import sys
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread, get_ident
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from academy.adapters.ai.storage.downloader import cleanup_tmp_for_path, download_to_tmp
from academy.application.use_cases.ai.pipelines.matchup_index_exam import _ocr_exam_questions
from apps.infrastructure.storage import r2


def response(data):
    stream = MagicMock()
    stream.__enter__.return_value = stream
    stream.iter_content.return_value = [data]
    return stream


def stub_ocr(monkeypatch, recognize):
    class Reader:
        def __init__(self, count):
            self.texts = [""] * count

        def add(self, position, path):
            self.texts[position] = recognize(path).text

        def finish(self):
            return self.texts

    monkeypatch.setitem(sys.modules, "academy.adapters.ai.ocr.google", SimpleNamespace(ExamTextOCR=Reader))


def test_connections_are_job_local_and_each_image_has_its_own_scope(monkeypatch, tmp_path):
    images = [response(data) for data in (b"first", b"", b"third", b"last", b"next")]
    clients = [MagicMock(), MagicMock()]
    sessions = [MagicMock(), MagicMock()]
    for client, session in zip(clients, sessions, strict=True):
        client.generate_presigned_url.side_effect = lambda **kw: "https://test.invalid/" + kw["Params"]["Key"]
        session.__enter__.return_value = session
    sessions[0].get.side_effect = images[:4]
    sessions[1].get.side_effect = images[4:]
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("requests.Session", Mock(side_effect=sessions))
    monkeypatch.setattr(r2.boto3, "client", Mock(side_effect=clients))
    monkeypatch.setattr(r2, "_storage_bucket", lambda: "test")
    seen = []

    def recognize(path):
        paths = list(tmp_path.iterdir())
        assert 1 <= len(paths) <= 2
        seen.append(Path(path).read_bytes())
        if seen[-1] == b"third":
            raise TimeoutError("OCR unavailable")
        return SimpleNamespace(text=seen[-1].decode())

    stub_ocr(monkeypatch, recognize)
    rows = [{"number": n, "image_key": key} for n, key in enumerate(("a.png", "", "b.png", "c.png", "d.png"), 1)]
    assert _ocr_exam_questions(rows, "first") == (["first", "", "", "", "last"], 3)
    assert _ocr_exam_questions(rows[:1], "next") == (["next"], 1)
    assert seen == [b"first", b"third", b"last", b"next"]
    assert not list(tmp_path.iterdir())
    assert [s.cookies.clear.call_count for s in sessions] == [4, 1]
    assert [c.generate_presigned_url.call_count for c in clients] == [4, 1]
    assert all(call.kwargs == {"stream": True, "timeout": 60}
               for session in sessions for call in session.get.call_args_list)
    for client in clients:
        client.close.assert_called_once_with()
    for item in [*sessions, *images]:
        item.__exit__.assert_called_once()


@pytest.mark.parametrize("interrupt", [False, True])
def test_only_next_image_overlaps_ocr_and_interrupt_removes_both(monkeypatch, tmp_path, interrupt):
    caller = get_ident()
    ready = Event()
    signed, fetched, seen = [], [], []
    rows = [{"number": i, "image_key": f"{i}.png"} for i in range(1, 4)]
    session = MagicMock()
    session.__enter__.return_value = session
    session.get.side_effect = [response(bytes([n])) for n in range(1, 4)]

    def sign(*, key, expires_in):
        signed.append((key, get_ident()))
        return "https://test.invalid/" + key

    def fetch(**kwargs):
        path = download_to_tmp(**kwargs)
        fetched.append((Path(path).read_bytes(), get_ident()))
        if len(fetched) == 2:
            ready.set()
        return path

    class Interrupted(BaseException):
        pass

    def recognize(path):
        if not ready.wait(5):
            raise AssertionError("No download overlap")
        seen.append((Path(path).read_bytes(), get_ident(), len(fetched), len(list(tmp_path.iterdir()))))
        if interrupt:
            raise Interrupted
        return SimpleNamespace(text=str(len(seen)))

    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("requests.Session", lambda: session)
    monkeypatch.setattr(r2, "generate_presigned_get_url_storage", sign)
    monkeypatch.setattr("academy.adapters.ai.storage.downloader.download_to_tmp", fetch)
    stub_ocr(monkeypatch, recognize)
    if interrupt:
        with pytest.raises(Interrupted):
            _ocr_exam_questions(rows, "interrupted")
    else:
        assert _ocr_exam_questions(rows, "complete") == (["1", "2", "3"], 3)
    assert seen[0] == (bytes([1]), caller, 2, 2)
    assert [(data, thread) for data, thread, _, _ in seen] == [
        (bytes([n]), caller) for n in range(1, 2 if interrupt else 4)
    ]
    assert len(fetched) == (2 if interrupt else 3)
    assert len({thread for _, thread in fetched}) == 1 and fetched[0][1] != caller
    assert signed == [(r["image_key"], caller) for r in rows[:len(fetched)]]
    assert session.cookies.clear.call_count == len(fetched)
    session.__exit__.assert_called_once()
    assert not list(tmp_path.iterdir())


def test_failed_signing_and_thread_start_keep_current_and_later_images(monkeypatch, tmp_path):
    session = MagicMock()
    session.__enter__.return_value = session
    session.get.side_effect = [response(b"first"), response(b"third")]
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("requests.Session", lambda: session)
    monkeypatch.setattr(Thread, "start", Mock(side_effect=RuntimeError("thread limit")))
    monkeypatch.setattr(r2, "generate_presigned_get_url_storage", Mock(side_effect=[
        "https://test.invalid/first.png", ValueError("cannot sign"), "https://test.invalid/third.png",
    ]))
    stub_ocr(monkeypatch, lambda p: SimpleNamespace(text=Path(p).read_text()))
    rows = [{"number": i, "image_key": f"{i}.png"} for i in range(1, 4)]
    assert _ocr_exam_questions(rows, "fallback") == (["first", "", "third"], 2)
    assert session.get.call_count == session.cookies.clear.call_count == 2
    assert not list(tmp_path.iterdir())


def test_ordinary_download_works_without_borrowed_transport(monkeypatch, tmp_path):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    stream = response(b"original")
    with patch("requests.get", return_value=stream) as get:
        path = download_to_tmp(download_url="https://test.invalid/1.png", job_id="original")
    try:
        get.assert_called_once_with("https://test.invalid/1.png", stream=True, timeout=60)
        assert Path(path).read_bytes() == b"original"
        stream.__exit__.assert_called_once()
    finally:
        cleanup_tmp_for_path(path)
    assert not list(tmp_path.iterdir())


class ExamIndexReadbackTests(TestCase):
    def test_index_requires_downloads_and_owned_persisted_rows(self):
        from apps.core.models import Tenant
        from apps.core.services import wrong_note_development_scenario as smoke
        from apps.domains.ai.callbacks import _handle_matchup_index_result
        from apps.domains.ai.models import AIJobModel, AIResultModel
        from apps.domains.exams.models import Exam, ExamQuestion, Sheet
        from apps.domains.matchup.models import MatchupProblem

        tenant = Tenant.objects.create(name="Exam QA", code="qa-index")
        seal = SimpleNamespace(target_tenant_id=tenant.pk, created_at=timezone.now())
        exams, indexes = [], []
        for name in ("exam", "homework"):
            exam = Exam.objects.create(tenant=tenant, title=name, exam_type="regular")
            exams.append(exam)
            sheet = Sheet.objects.create(exam=exam, total_questions=2)
            items = []
            for n in (1, 2):
                key = f"tenants/{tenant.pk}/{name}/{n}.png"
                ExamQuestion.objects.create(sheet=sheet, number=n, image_key=key, score=50)
                items.append(dict(number=n, source_question_number=n, image_key=key, text="", embedding=None))
            index = AIJobModel.objects.create(
                job_id=name, job_type="matchup_index_exam", tenant_id=str(tenant.pk),
                source_id=str(exam.pk), source_domain="matchup_index", status="DONE",
                started_at=seal.created_at + timedelta(seconds=1 if name == "exam" else 10),
                completed_at=seal.created_at + timedelta(seconds=4 if name == "exam" else 11),
            )
            indexes.append(index)
            result = dict(exam_id=str(exam.pk), problems=items, indexed=2, downloaded_images=2)
            stored = AIResultModel.objects.create(job=index, payload=result)
            _handle_matchup_index_result(job_id=index.job_id, status="DONE", source_id=index.source_id,
                                         result_payload=result, error=None)
        job = SimpleNamespace(job_id="analysis", job_type="question_segmentation",
                              created_at=seal.created_at + timedelta(seconds=2),
                              started_at=seal.created_at + timedelta(seconds=6))
        with patch.object(smoke, "require_acks") as check:
            stats = {}
            timing = smoke.verify_exam_indexes(seal, [job], *exams, index_stats=stats)
            self.assertEqual(timing["analysis"], {"before_worker": 4000, "index_overlap": 2000})
            self.assertEqual(stats, {
                "exam": {"worker_ms": 3000, "indexed": 2, "nonempty_texts": 0},
                "homework": {"worker_ms": 1000, "indexed": 2, "nonempty_texts": 0},
            })
            check.assert_called_once_with(seal, [job, *indexes])
            stored.payload["downloaded_images"] = 1
            stored.save()
            with pytest.raises(CommandError):
                smoke.verify_exam_indexes(seal, [job], *exams)
            stored.payload["downloaded_images"] = 2
            stored.save()
            rows = MatchupProblem.objects.filter(tenant=tenant, source_exam_id=exam.pk)
            rows.update(text="stale")
            with pytest.raises(CommandError):
                smoke.verify_exam_indexes(seal, [job], *exams)
            rows.update(text="", image_key="stale")
            with pytest.raises(CommandError):
                smoke.verify_exam_indexes(seal, [job], *exams)
