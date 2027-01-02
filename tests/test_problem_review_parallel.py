"""Provider contract, deterministic merge and failure boundaries of the review worker."""
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import pytest

from academy.adapters.ai.problem import reviewer
from apps.domains.ai.services.quota import AIQuotaExceeded
from apps.domains.tools.problem_review.schema import build_source_draft


def _source(n=2):
    questions = [
        {"number": ix, "prompt": f"{ix} + 2. 010-1234-5678", "answer": "A" if ix == 2 else ""}
        for ix in range(2, n + 2)
    ]
    return dict(
        source_questions=questions,
        source_draft=build_source_draft(metadata={"title": "합성 자료"}, questions=questions, warnings=["전사 확인"]),
    )


def _sample(numbers=(2, 3)):
    return {
        "summary": dict(one_line="요약", character="구성", student_burden="가능성", total_points="99"),
        "assessment_axes": [dict(title=str(i), description="연산") for i in range(3)],
        "domains": [dict(name="계산", question_numbers=["2"], points="99", ratio="100%")],
        "difficulty": dict(distribution=[dict(label="중", question_numbers=["2"], note="wrong IDs", points="99")]),
        "questions": [dict(number=i, source_number=9, unit="덧셈", answer="invented", points="9",
                           difficulty="중", key_point=f"근거 {i}", trap="기호", validity="표현 검토", source_excerpt="invented",
                           review_status="verified") for i in numbers],
        "key_items": [dict(title="덧셈", reason="합", prescription="연습", question_numbers=["2"],
                           evidence="덧셈", collapse_branches=["a", "b", "c"],
                           recovery_steps=["a", "b", "c", "d"])],
        "failure_patterns": [],
        "recovery_protocol": dict(within_72_hours=["1"], within_two_weeks=["2"], next_exam=["3"]),
        "achievement_bands": [dict(label="연습", signal="오류", prescription="계산")],
        "parent_guidance": dict(avoid=["비난"], recommended=["조언"]),
        "conclusion": dict(headline="요약", actions=["복습"]),
        "warnings": ["분석 확인"],
    }


@pytest.fixture
def quota():
    with (
        patch.object(reviewer.AIConfig, "load", return_value=SimpleNamespace(OPENAI_API_KEY=True)),
        patch("apps.domains.ai.services.quota.consume_ai_quota") as reserve,
    ):
        yield reserve


def test_independent_sections_keep_context_and_protected_answers(quota):
    rendezvous = threading.Barrier(4)
    owner = threading.get_ident()

    def analyze(*, cfg, system_prompt, user_prompt):
        assert "010-1234-5678" not in user_prompt
        assert all(f"{n} + 2." in user_prompt for n in (2, 3))
        assert "17. 72시간" in user_prompt and "검수" in system_prompt
        assert quota.call_count == 1 and threading.get_ident() != owner
        rendezvous.wait(timeout=5)
        requested = json.loads(user_prompt.rsplit("\n", 1)[1])
        return json.dumps({**{k: _sample()[k] for k in requested}, "metadata": {"title": "injected"}})

    with patch.object(reviewer, "_openai_content", side_effect=analyze) as remote:
        report = reviewer.generate_problem_review_report(**_source())
    assert remote.call_count == 4
    quota.assert_called_once_with(kind="problem_review_analysis", cost=4)
    assert report["metadata"]["title"] == "합성 자료"
    assert report["warnings"] == ["전사 확인", "분석 확인"]
    assert not report["summary"]["total_points"] and not report["domains"][0]["ratio"]
    assert report["difficulty"]["distribution"] == [
        dict(label="중", question_numbers=["2", "3"], points="", note="")
    ]
    for i, q in enumerate(report["questions"], 2):
        assert q["number"] == q["source_number"] == i
        assert q["source_excerpt"].startswith(f"{i} +") and q["key_point"] == f"근거 {i}"
        assert q["answer"] == ("A" if i == 2 else "") and q["points"] == ""
        assert q["review_status"] == "unverified"


@pytest.mark.parametrize("n", [1, 12, 13, 25, 80])
def test_questions_have_one_owner_even_at_limit(n):
    numbers = tuple(range(2, n + 2))
    tasks = reviewer._sections(numbers)
    assert [i for _, ids in tasks for i in ids] == list(numbers)
    assert all(len(ids) <= 12 for _, ids in tasks)
    assert len(tasks) <= 10
    assert sorted(k for keys, _ in tasks for k in keys if k != "questions") == sorted(set(reviewer._TEMPLATE) - {"questions"})
    pieces = [(task, json.dumps({key: _sample(task[1])[key] for key in task[0]})) for task in tasks]
    inputs = _source(n)
    result = reviewer._assemble(pieces, inputs["source_draft"], inputs["source_questions"])
    assert [q["key_point"] for q in result["questions"]] == [f"근거 {i}" for i in numbers]


@pytest.mark.parametrize("bad", ["missing", "duplicate", "reference", "incomplete", "invalid", "malformed"])
def test_unreliable_sections_require_complete_independent_recovery(quota, bad):
    def analyze(*, user_prompt, **kwargs):
        sample = _sample()
        if "함께 작성" in user_prompt:
            if bad == "missing":
                sample["questions"].pop()
            elif bad == "duplicate":
                sample["questions"][1]["number"] = 2
            elif bad == "reference":
                sample["key_items"][0]["question_numbers"] = ["4"]
            elif bad == "incomplete":
                sample["key_items"][0]["recovery_steps"].pop()
            elif bad == "invalid":
                return "{"
            else:
                sample["conclusion"] = []
        return json.dumps(sample)

    with patch.object(reviewer, "_openai_content", side_effect=analyze) as remote:
        result = reviewer.generate_problem_review_report(**_source())
    assert len(result["questions"]) == 2 and remote.call_count == 5
    assert quota.call_args_list == [
        call(kind="problem_review_analysis", cost=4), call(kind="problem_review_analysis"),
    ]


@pytest.mark.parametrize(("second", "entered", "total", "ratio"), [
    ("4점 뒤져 있다", "", "", ""),
    ("[점수 없음]", "", "", ""),
    ("[2점]", "", "5", "60.0%"),
    ("(2 pts)", "100", "100", ""),
    ("(2점)", "5점", "5점", "60.0%"),
])
def test_scoring_can_only_use_complete_source_evidence(quota, second, entered, total, ratio):
    source = _source()
    source["source_questions"][0]["prompt"] += " [3점]"
    source["source_questions"][1]["prompt"] += second
    source["source_draft"]["metadata"]["total_score"] = entered
    with patch.object(reviewer, "_openai_content", return_value=json.dumps(_sample())):
        report = reviewer.generate_problem_review_report(**source)
    assert report["questions"][0]["points"] == "3"
    assert report["summary"]["total_points"] == total
    assert report["domains"][0]["ratio"] == ratio
    assert report["difficulty"]["distribution"][0]["points"] == ("5" if ratio else "")


def test_review_truncation_is_visible_even_with_many_source_warnings():
    from apps.domains.tools.problem_review.worker import _review_warnings

    structure = SimpleNamespace(
        structure_limit_reached=False, structured_problem_count=81,
        review_actions=["01_자체양식_문제검수본.doc에서 검수하세요."],
    )
    warnings = _review_warnings(SimpleNamespace(warnings=["확인"] * 24), structure)
    assert "80문항" in warnings[0] and ".doc" not in warnings[-1]


def test_provider_refusal_is_not_retried_as_a_new_request(quota):
    with patch.object(reviewer, "_openai_content", side_effect=RuntimeError("refused")):
        with pytest.raises(RuntimeError, match="refused"):
            reviewer.generate_problem_review_report(**_source())
    quota.assert_called_once_with(kind="problem_review_analysis", cost=4)


def test_invalid_full_report_must_not_look_successful(quota):
    with patch.object(reviewer, "_openai_content", return_value="{}"):
        with pytest.raises(reviewer._InvalidAnalysis):
            reviewer.generate_problem_review_report(**_source())


def test_reserve_single_when_only_one_call_remains_and_stop_at_limit(quota):
    denied = AIQuotaExceeded(1, "problem_review_analysis", "daily", 79, 80)
    quota.side_effect = [denied, None, denied, denied]
    with patch.object(reviewer, "_openai_content", return_value=json.dumps(_sample())) as remote:
        report = reviewer.generate_problem_review_report(**_source())
        assert len(report["questions"]) == 2
        with pytest.raises(AIQuotaExceeded):
            reviewer.generate_problem_review_report(**_source())
        remote.assert_called_once()


def test_bedrock_remains_a_single_request(quota):
    with (patch.object(reviewer.AIConfig, "load", return_value=SimpleNamespace(OPENAI_API_KEY="")),
          patch.object(reviewer, "_bedrock_content", return_value=json.dumps(_sample())) as remote):
        reviewer.generate_problem_review_report(**_source())
    remote.assert_called_once()
    quota.assert_called_once_with(kind="problem_review_analysis")


def test_sdk_request_preserves_model_reasoning_storage_and_closes_client():
    cfg = SimpleNamespace(OPENAI_API_KEY="unused", PROBLEM_STUDIO_EXPLANATION_MODEL="gpt-6.1-sol")
    factory = MagicMock()
    client = factory.return_value.__enter__.return_value = Mock()
    client.responses.create.return_value = SimpleNamespace(status="completed", output=[], output_text="{}")
    with patch.dict("sys.modules", {"openai": SimpleNamespace(OpenAI=factory)}):
        reviewer._openai_content(cfg=cfg, system_prompt="rules", user_prompt="source")
    options = client.responses.create.call_args.kwargs
    assert options["model"] == cfg.PROBLEM_STUDIO_EXPLANATION_MODEL
    assert options["reasoning"] == {"effort": "medium"}
    assert not options["store"] and options["max_output_tokens"] == 14000
    factory.return_value.__exit__.assert_called_once()
