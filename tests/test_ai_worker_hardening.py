"""Queue latency and authoritative execution contracts, without external services."""
from unittest.mock import MagicMock, Mock, patch

import pytest

from academy.framework.workers import ai_sqs_worker
from academy.application.use_cases.ai.process_ai_job_from_sqs import PreparedJob, prepare_ai_job
from academy.domain.ai.entities import AIJob, AIJobStatus
from apps.shared.contracts.ai_result import AIResult


def test_claim_executes_the_committed_payload_and_identity_not_a_stale_envelope():
    saved = AIJob(
        job_id="saved", job_type="matchup_analysis", status=AIJobStatus.PENDING,
        payload={"tenant_id": "1", "document_id": 7}, tenant_id="1",
        source_domain="matchup", source_id="7", tier="premium",
    )
    uow = MagicMock()
    uow.ai_jobs.get_for_update.return_value = saved
    uow.ai_jobs.mark_running.return_value = True
    prepared = prepare_ai_job(
        uow, job_id="saved", receipt_handle="receipt", tenant_id="1",
        job_type="ppt_generation", tier="lite", source_domain="tools", source_id="99",
        payload={"tenant_id": "1", "document_id": 99},
    )
    assert prepared is not None
    assert prepared.job_type == saved.job_type
    assert prepared.payload == saved.payload
    assert (prepared.source_domain, prepared.source_id, prepared.tier) == ("matchup", "7", "premium")


def test_inconsistent_stored_tenant_payload_never_reaches_inference():
    saved = AIJob(
        job_id="saved", job_type="ppt_generation", status=AIJobStatus.PENDING,
        payload={"tenant_id": "2"}, tenant_id="1",
    )
    uow = MagicMock()
    uow.ai_jobs.get_for_update.return_value = saved
    assert prepare_ai_job(
        uow, job_id="saved", receipt_handle="receipt", tenant_id="1",
        job_type=saved.job_type, tier="basic", payload={"tenant_id": "1"},
    ) is None
    uow.ai_jobs.mark_running.assert_not_called()


@pytest.mark.parametrize("preferred,other,draw", [("basic", "lite", 1), ("lite", "basic", 4)])
def test_busy_other_queue_is_received_without_waiting_on_empty_preferred(preferred, other, draw):
    queue = Mock()
    queue.queue_name.side_effect = lambda tier: tier
    message = {"job_id": "ready"}
    queue.receive.side_effect = lambda *, tier, wait_time_seconds: message if tier == other else None
    with patch.dict("os.environ", {"AI_WORKER_PREMIUM_ONLY": "0"}), patch.object(
        ai_sqs_worker.random, "randint", return_value=draw
    ):
        assert ai_sqs_worker._weighted_poll(queue) == (message, other)
    assert [(c.kwargs["tier"], c.kwargs["wait_time_seconds"]) for c in queue.receive.call_args_list] == [
        (preferred, 0), (other, 0)
    ]


def test_empty_queues_still_long_poll_instead_of_spinning():
    queue = Mock()
    queue.queue_name.side_effect = lambda tier: tier
    queue.receive.return_value = None
    with patch.dict("os.environ", {"AI_WORKER_PREMIUM_ONLY": "0"}), patch.object(
        ai_sqs_worker.random, "randint", return_value=1
    ):
        assert ai_sqs_worker._weighted_poll(queue) == (None, "basic")
    assert [c.kwargs["wait_time_seconds"] for c in queue.receive.call_args_list] == [0, 0, 20]


def test_tiers_on_one_physical_queue_do_not_add_redundant_probes():
    from academy.adapters.queue.sqs.ai_queue import SQSAIQueueAdapter

    queue = SQSAIQueueAdapter()
    queue._impl = Mock()
    queue._impl._get_queue_name.return_value = "academy-v1-ai-queue"
    queue._impl.receive_message.return_value = None
    with patch.dict("os.environ", {"AI_WORKER_PREMIUM_ONLY": "0"}), patch.object(
        ai_sqs_worker.random, "randint", return_value=1
    ):
        assert ai_sqs_worker._weighted_poll(queue) == (None, "basic")
    queue._impl.receive_message.assert_called_once_with(tier="basic", wait_time_seconds=20)


@pytest.mark.parametrize("tools_only,premium,tier", [(True, "0", "tools"), (False, "1", "premium")])
def test_dedicated_worker_keeps_its_single_queue(tools_only, premium, tier):
    queue = Mock()
    queue.receive.return_value = None
    with patch.dict("os.environ", {"AI_WORKER_PREMIUM_ONLY": premium}):
        assert ai_sqs_worker._weighted_poll(queue, tools_only=tools_only) == (None, tier)
    queue.receive.assert_called_once_with(tier=tier, wait_time_seconds=20)


@pytest.mark.parametrize("success", [True, False])
def test_tools_worker_acks_delivery_queue_and_uses_stored_execution_tier(monkeypatch, success):
    prepared = PreparedJob("job", "ppt_generation", "premium", {}, "receipt", tenant_id="1")
    message = {"job_id": "job", "job_type": "old-envelope-type", "tier": "basic", "receipt_handle": "receipt"}
    queue = Mock()

    def delete(*args):
        ai_sqs_worker._shutdown = True
        return True

    queue.delete.side_effect = delete
    monkeypatch.setattr(ai_sqs_worker, "_shutdown", False)
    monkeypatch.setattr(ai_sqs_worker, "_current_receipt_handle", None)
    monkeypatch.setattr(ai_sqs_worker.signal, "signal", Mock())
    monkeypatch.setattr(ai_sqs_worker, "close_old_connections", Mock())
    monkeypatch.setattr(ai_sqs_worker, "_release_db_connections", Mock())
    monkeypatch.setattr("apps.shared.utils.heartbeat.beat", Mock())
    monkeypatch.setattr(ai_sqs_worker, "_weighted_poll", lambda *a, **k: (message, "tools"))
    monkeypatch.setattr(ai_sqs_worker, "prepare_ai_job", lambda *a, **k: prepared)
    extender = Mock()
    monkeypatch.setattr(ai_sqs_worker, "SQSVisibilityExtender", lambda *a: extender)
    inference = Mock(return_value=AIResult.done("job", {}) if success else AIResult.failed("job", "failed"))
    monkeypatch.setattr(ai_sqs_worker, "_run_inference", inference)
    monkeypatch.setattr(ai_sqs_worker, "complete_ai_job", Mock(return_value=True))
    failed = Mock(return_value=True)
    monkeypatch.setattr(ai_sqs_worker, "fail_ai_job", failed)
    monkeypatch.setattr(ai_sqs_worker, "_dispatch_terminal_callback_from_message", Mock(return_value=True))
    assert ai_sqs_worker.run_ai_sqs_worker(queue=queue, worker_kind="tools", supported_job_types={"ppt_generation"}) == 0
    inference.assert_called_once()
    queue.delete.assert_called_once_with("receipt", "tools")
    assert extender.start.call_args.kwargs["tier"] == "tools"
    if success:
        failed.assert_not_called()
    else:
        assert failed.call_args.args[3] == "premium"


@pytest.fixture
def paced_worker(monkeypatch):
    worker = ai_sqs_worker
    clock = Mock()
    clock.now = 0.0
    clock.monotonic.side_effect = lambda: clock.now
    clock.sleep.side_effect = lambda seconds: setattr(clock, "now", clock.now + seconds)
    monkeypatch.setattr(worker, "time", clock)
    monkeypatch.setattr(worker, "MIN_JOB_INTERVAL_SECONDS", 1.0)
    monkeypatch.setattr(worker, "_shutdown", False)
    monkeypatch.setattr(worker, "_current_receipt_handle", None)
    monkeypatch.setattr(worker.signal, "signal", Mock())
    monkeypatch.setattr(worker, "close_old_connections", Mock())
    monkeypatch.setattr(worker, "_release_db_connections", Mock())
    monkeypatch.setattr("apps.shared.utils.heartbeat.beat", Mock())
    monkeypatch.setattr(worker, "SQSVisibilityExtender", Mock())
    monkeypatch.setattr(worker, "complete_ai_job", Mock(return_value=True))
    monkeypatch.setattr(worker, "_dispatch_terminal_callback_from_message", Mock(return_value=True))
    monkeypatch.setattr(worker, "prepare_ai_job", Mock(return_value=None))
    monkeypatch.setattr(worker, "_run_inference", Mock())
    messages = iter(range(12))

    def poll(*args, **kwargs):
        number = next(messages, None)
        if number is None:
            worker._shutdown = True
            return None, "tools"
        return {"job_id": str(number), "job_type": "ppt_generation", "receipt_handle": f"r{number}"}, "tools"

    monkeypatch.setattr(worker, "_weighted_poll", poll)
    return worker, Mock(), clock


@pytest.mark.parametrize("kind", ["ai", "tools"])
def test_worker_only_waits_for_remaining_start_interval(paced_worker, kind):
    worker, queue, clock = paced_worker
    starts = []
    durations = iter([2.5, .25, 1.0, .01])

    def prepare(*args, job_id, receipt_handle, **kwargs):
        starts.append(clock.now)
        return PreparedJob(job_id, "ppt_generation", "basic", {}, receipt_handle, tenant_id="1")

    def run(prepared, **kwargs):
        clock.now += next(durations)
        if len(starts) == 4:
            worker._shutdown = True
        return AIResult.done(prepared.job_id, {})

    worker.prepare_ai_job.side_effect = prepare
    worker._run_inference.side_effect = run
    assert worker.run_ai_sqs_worker(queue=queue, worker_kind=kind) == 0
    assert starts == [0.0, 2.5, 3.5, 4.5]
    clock.sleep.assert_called_once_with(.75)
    clock.time.assert_not_called()
    assert queue.delete.call_count == 4
    assert worker.complete_ai_job.call_count == 4


def test_shutdown_during_remaining_interval_returns_unclaimed_message(paced_worker):
    worker, queue, clock = paced_worker
    clock.sleep.side_effect = lambda _: setattr(worker, "_shutdown", True)
    assert worker.run_ai_sqs_worker(queue=queue, worker_kind="tools") == 0
    worker.prepare_ai_job.assert_called_once()
    queue.delete.assert_called_once_with("r0", "tools")
    queue.extend_visibility.assert_called_once_with("r1", "tools", 0)


def test_failed_callbacks_signal_after_ten_deliveries_without_repeating_inference(paced_worker):
    worker, queue, _ = paced_worker
    worker._dispatch_terminal_callback_from_message.return_value = False
    with patch.object(worker.logger, "error") as error:
        assert worker.run_ai_sqs_worker(queue=queue) == 1
    error.assert_called_once_with("Too many consecutive errors (%s), exit", 10)
    assert worker.prepare_ai_job.call_count == 10
    worker._run_inference.assert_not_called()
    queue.delete.assert_not_called()


def test_recovered_redelivery_breaks_the_failure_streak(paced_worker):
    worker, queue, _ = paced_worker
    worker._dispatch_terminal_callback_from_message.side_effect = [False] * 9 + [True, False, False]
    assert worker.run_ai_sqs_worker(queue=queue) == 0
    worker._run_inference.assert_not_called()
    queue.delete.assert_called_once_with("r9", "tools")


def test_active_claim_redeliveries_do_not_exit_or_ack(paced_worker):
    worker, queue, _ = paced_worker
    worker._dispatch_terminal_callback_from_message.return_value = None
    assert worker.run_ai_sqs_worker(queue=queue) == 0
    assert worker.prepare_ai_job.call_count == 12
    worker._run_inference.assert_not_called()
    queue.delete.assert_not_called()


def test_first_delivery_ack_failures_reach_error_limit(paced_worker):
    worker, queue, _ = paced_worker
    worker.prepare_ai_job.side_effect = lambda *a, **kw: PreparedJob(
        kw["job_id"], "ppt_generation", "basic", {}, kw["receipt_handle"], tenant_id="1",
    )
    worker._run_inference.side_effect = lambda job, **kw: AIResult.done(job.job_id, {})
    queue.delete.return_value = False
    assert worker.run_ai_sqs_worker(queue=queue) == 1
    assert worker.complete_ai_job.call_count == queue.delete.call_count == 10
