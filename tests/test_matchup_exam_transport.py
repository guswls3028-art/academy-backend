"""The indexer keeps question positions, never image data, across downloads."""
import sys
from contextvars import Context, ContextVar
from datetime import timedelta
from pathlib import Path
from threading import Barrier, Event, Thread, get_ident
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


def stub_ocr(monkeypatch, recognize, read=None):
    class Reader:
        def __init__(self, count):
            self.texts = [""] * count

        @staticmethod
        def prepare(path):
            return read(path) if read else Path(path).read_bytes()

        def add_prepared(self, position, prepared):
            self.texts[position] = recognize(prepared).text

        def finish(self):
            return self.texts

    monkeypatch.setitem(sys.modules, "academy.adapters.ai.ocr.google", SimpleNamespace(ExamTextOCR=Reader))


def session_pool(monkeypatch, fetch):
    sessions = []

    def make():
        session = MagicMock()
        session.__enter__.return_value = session
        session.close.return_value = None
        session.__exit__.side_effect = lambda *args: session.close()
        owners = set()

        def get(url, **kwargs):
            owners.add(get_ident())
            return fetch(url.rsplit("/", 1)[1])

        session.get.side_effect = get
        sessions.append((session, owners))
        return session

    monkeypatch.setattr("requests.Session", make)
    return sessions


def check_sessions(sessions, expected):
    assert sum(session.get.call_count for session, _ in sessions) == expected
    for session, owners in sessions:
        assert len(owners) <= 1
        session.close.assert_called_once_with()
        assert session.cookies.clear.call_count == session.get.call_count
        assert all(c.kwargs == {"stream": True, "timeout": 60} for c in session.get.call_args_list)


def test_connections_are_job_local_and_each_image_has_its_own_scope(monkeypatch, tmp_path):
    images = {name: response(data) for name, data in {
        "a": b"first", "b": b"", "c": b"third", "d": b"last", "e": b"bad-cache", "f": b"next",
    }.items()}
    clients = [MagicMock(), MagicMock()]
    for client in clients:
        client.generate_presigned_url.side_effect = lambda **kw: "https://test.invalid/" + kw["Params"]["Key"]

    def fetch(key):
        if key == "failed.png":
            raise TimeoutError("download")
        return images[key[0]]

    sessions = session_pool(monkeypatch, fetch)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr(r2.boto3, "client", Mock(side_effect=clients))
    monkeypatch.setattr(r2, "_storage_bucket", lambda: "test")
    seen = []

    def prepare(path):
        data = Path(path).read_bytes()
        if data == b"bad-cache":
            raise TimeoutError("prepare")
        return data

    def recognize(data):
        seen.append(data)
        if data == b"third":
            raise TimeoutError("OCR unavailable")
        return SimpleNamespace(text=data.decode())

    stub_ocr(monkeypatch, recognize, prepare)
    keys = ("a.png", "", "b.png", "c.png", "e.png", "failed.png", "d.png")
    rows = [{"number": i, "image_key": key} for i, key in enumerate(keys, 1)]
    assert _ocr_exam_questions(rows, "first") == (["first", "", "", "", "", "", "last"], 4)
    check_sessions(sessions, 6)
    previous = len(sessions)
    assert not list(tmp_path.iterdir())
    assert _ocr_exam_questions([{"number": 1, "image_key": "f.png"}], "next") == (["next"], 1)
    check_sessions(sessions[previous:], 1)
    assert seen == [b"first", b"third", b"last", b"next"]
    assert not list(tmp_path.iterdir())
    assert [c.generate_presigned_url.call_count for c in clients] == [6, 1]
    for client in clients:
        client.close.assert_called_once_with()
    for image in images.values():
        image.__exit__.assert_called_once()


@pytest.mark.parametrize("interrupt", [None, "prepare", "recognize"])
def test_four_downloads_overlap_but_results_stay_ordered_and_cleanup_on_interrupt(monkeypatch, tmp_path, interrupt):
    caller = get_ident()
    marker = ContextVar("job-only", default=None)
    signed, prepared, seen, opened, closed, window = [], [], [], [], [], []
    client = Mock()
    rows = [{"number": i, "image_key": f"{i}.png"} for i in range(1, 13)]
    downloads = Barrier(4, timeout=5)
    # The first four files must be present together before any one can be retired.
    preps = Barrier(4, timeout=5, action=lambda: window.append((len(signed), len(list(tmp_path.iterdir())))))
    fourth_done = Event()

    class Interrupted(BaseException):
        pass

    def sign(*, Params, **kwargs):
        key = Params["Key"]
        signed.append((key, get_ident(), len(seen)))
        return "https://test.invalid/" + key

    def fetch(key):
        number = int(key.split(".")[0])
        if number <= 4:
            downloads.wait()
        return response(bytes([number]))

    def prepare(path):
        data = Path(path).read_bytes()
        # Only the signing client is borrowed. No other job context enters the pool.
        cache = r2._get_s3_client()
        if data[0] <= 4:
            preps.wait()
        if data[0] == 1 and not fourth_done.wait(5):
            raise AssertionError("No out-of-order preparation")
        prepared.append((data[0], get_ident(), cache, marker.get()))
        if data[0] == 4:
            fourth_done.set()
        if interrupt == "prepare" and data[0] == 1:
            raise Interrupted
        return data

    def recognize(data):
        seen.append((data[0], get_ident(), marker.get()))
        if interrupt == "recognize":
            raise Interrupted
        return SimpleNamespace(text=str(data[0]))

    def run():
        marker.set("present")
        return _ocr_exam_questions(rows, "synthetic")

    client.generate_presigned_url.side_effect = sign
    client.close.side_effect = lambda: closed.append((get_ident(), len(prepared)))
    def create(*args, **kwargs):
        opened.append(get_ident())
        return client

    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr(r2.boto3, "client", create)
    monkeypatch.setattr(r2, "_storage_bucket", lambda: "test")
    sessions = session_pool(monkeypatch, fetch)
    stub_ocr(monkeypatch, recognize, prepare)
    if interrupt:
        with pytest.raises(Interrupted):
            Context().run(run)
        assert seen == ([] if interrupt == "prepare" else [(1, caller, "present")])
        assert len(signed) == 4
    else:
        assert Context().run(run) == ([str(n) for n in range(1, 13)], 12)
        assert seen == [(n, caller, "present") for n in range(1, 13)]
    assert window == [(4, 4)]
    order = [r[0] for r in prepared]
    assert order.index(4) < order.index(1)
    assert [(key, owner) for key, owner, _ in signed] == [(r["image_key"], caller) for r in rows[:len(signed)]]
    assert all(i - completed <= 4 for i, (_, _, completed) in enumerate(signed, 1))
    workers = {thread for _, thread, _, _ in prepared}
    assert caller not in workers and len(workers) == len(sessions) == 4
    assert all(cache is client and other is None for _, _, cache, other in prepared)
    assert opened == [caller]
    assert closed == [(caller, len(signed))]
    check_sessions(sessions, len(prepared))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("available", [0, 1])
def test_failed_signing_and_thread_start_keep_current_and_later_images(monkeypatch, tmp_path, available):
    real_start = Thread.start
    exhausted = Event()
    fetched = []

    def start(thread):
        nonlocal available
        if available:
            available -= 1
            return real_start(thread)
        exhausted.set()
        raise RuntimeError("thread limit")

    def fetch(key):
        if key == "first.png" and get_ident() != caller:
            exhausted.wait(5)
        fetched.append(key)
        return response(key.split(".")[0].encode())

    caller = get_ident()
    sessions = session_pool(monkeypatch, fetch)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr(Thread, "start", start)
    client = Mock()
    client.generate_presigned_url.side_effect = [
        "https://test.invalid/first.png", ValueError("cannot sign"), "https://test.invalid/third.png",
        "https://test.invalid/fifth.png", "https://test.invalid/seventh.png",
    ]
    monkeypatch.setattr(r2.boto3, "client", Mock(return_value=client))
    monkeypatch.setattr(r2, "_storage_bucket", lambda: "test")
    stub_ocr(monkeypatch, lambda data: SimpleNamespace(text=data.decode()))
    rows = [{"number": i, "image_key": "" if i in (4, 6) else f"{i}.png"} for i in range(1, 8)]
    assert _ocr_exam_questions(rows, "fallback") == (["first", "", "third", "", "fifth", "", "seventh"], 4)
    assert exhausted.is_set()
    assert sorted(fetched) == ["fifth.png", "first.png", "seventh.png", "third.png"]
    assert len(sessions) == 2 and any(owners == {caller} for _, owners in sessions)
    client.close.assert_called_once_with()
    check_sessions(sessions, 4)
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
            if name == "exam":
                from academy.application.use_cases.ai.pipelines import matchup_index_exam as pipeline

                with (
                    patch("django.setup", side_effect=AssertionError("worker is already ready")) as setup,
                    patch.object(pipeline, "_ocr_exam_questions", return_value=(["one", "two"], 2)),
                    patch.object(pipeline, "_generate_embeddings_for_texts", return_value=[None, None]) as embed,
                    patch.object(pipeline, "perf_counter", side_effect=[1.0, 1.5, 2.0, 2.125]),
                ):
                    outcome = pipeline.run_matchup_index_exam(
                        job=SimpleNamespace(id=name), payload={"exam_id": exam.pk},
                        tenant_id=str(tenant.pk), record_progress=Mock(),
                    )
                setup.assert_not_called()
                embed.assert_called_once_with(["one", "two"], name)
                self.assertEqual(outcome.status, "DONE")
                result = outcome.result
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
                "exam": {"worker_ms": 3000, "indexed": 2, "nonempty_texts": 2,
                         "read_ocr_ms": 500, "embedding_ms": 125},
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
