"""Exercise the exam indexer's text batches offline, including workers without the SDK."""
import importlib.util
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest


def text(value):
    return SimpleNamespace(text_annotations=[SimpleNamespace(description=value)])


def error(code):
    return SimpleNamespace(error=SimpleNamespace(code=code, message="failed"), text_annotations=[])


def recognize(module, *images):
    reader = module.ExamTextOCR(len(images))
    for i, image in enumerate(images):
        if image is not None:
            reader.add(i, image)
    return reader.finish()


@pytest.fixture
def adapter(monkeypatch):
    class Feature(SimpleNamespace):
        Type = SimpleNamespace(TEXT_DETECTION=object())

    vision = SimpleNamespace(Feature=Feature, Image=SimpleNamespace, AnnotateImageRequest=SimpleNamespace)
    spec = importlib.util.find_spec("academy.adapters.ai.ocr.google")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    with patch.dict(sys.modules, {"google.cloud": SimpleNamespace(vision=vision)}):
        spec.loader.exec_module(module)

    def batch(*, requests):
        assert 1 < len(requests) <= 5
        assert sum(len(r.image.content) for r in requests) <= module._EXAM_BATCH_BYTES
        assert all(r.features == [Feature(type_=Feature.Type.TEXT_DETECTION)] for r in requests)
        return SimpleNamespace(responses=[text(r.image.content.decode()) for r in requests])

    client = Mock()
    client.batch_annotate_images.side_effect = batch
    client.text_detection.side_effect = lambda *, image: text(image.content.decode())
    module._get_vision_client = Mock(return_value=client)
    module._prepare_image_for_vision = Mock(side_effect=lambda image: image)
    module._ocr_cache_get = Mock(return_value=None)
    module._ocr_cache_put = Mock()
    module._track_ocr_usage = Mock()
    module._get_cw_client = Mock(return_value=Mock())
    module._emit_vision_metric = Mock(wraps=module._emit_vision_metric)
    return module, client


def test_25_questions_use_five_calls_and_keep_original_text_and_per_image_usage(adapter, monkeypatch):
    module, client = adapter
    monkeypatch.setattr("apps.core.tenant.context.get_current_tenant", lambda: SimpleNamespace(id=9))
    labels = [f"문항 {i}\n① x² + 1" for i in range(25)]
    images = [s.encode() for s in labels]
    assert recognize(module, *images) == labels
    assert client.batch_annotate_images.call_count == 5
    client.text_detection.assert_not_called()
    assert module._prepare_image_for_vision.call_count == module._track_ocr_usage.call_count == 25
    assert module._emit_vision_metric.call_args_list == [call(module._CW_METRIC_CALLS, units=5)] * 5
    assert module._ocr_cache_put.call_args_list == [
        call(data, kind="text", payload={"text": label}) for data, label in zip(images, labels, strict=True)
    ]
    assert module.google_ocr(images[0]).text == labels[0]
    client.text_detection.assert_called_once_with(image=SimpleNamespace(content=images[0]))
    metrics = module._get_cw_client.return_value.put_metric_data.call_args_list
    assert len(metrics) == 6
    for item, units in zip(metrics, [5, 5, 5, 5, 5, 1], strict=True):
        total = {"MetricName": "VisionOCRCalls", "Unit": "Count", "Value": units}
        assert item.kwargs["MetricData"] == [
            total, {**total, "Dimensions": [{"Name": "TenantId", "Value": "9"}]},
        ]


def test_prepared_miss_cannot_rebill_bytes_already_confirmed_in_this_job(adapter):
    module, client = adapter
    batch = module.ExamTextOCR(7)
    ahead = batch.prepare(b"a")
    for position, data in enumerate([b"a", b"b", b"c", b"d", b"e"]):
        batch.add(position, data)
    batch.add_prepared(5, ahead)
    batch.add_prepared(6, (b"x", None))
    assert batch.finish() == ["a", "b", "c", "d", "e", "a", "x"]
    assert module._track_ocr_usage.call_count == module._ocr_cache_put.call_count == 6
    assert client.batch_annotate_images.call_count == client.text_detection.call_count == 1


def test_cache_gaps_duplicate_bytes_and_oversized_single_do_not_shift_numbers(adapter):
    module, client = adapter
    module._EXAM_BATCH_BYTES = 6
    module._ocr_cache_get.side_effect = lambda image, **kw: {
        b"hit": {"text": "cache"}, b"blank": {"text": ""}, b"xy": {"text": []},
    }.get(image)
    images = (b"xy", b"hit", None, b"xy", b"blank", b"abcd", b"bigimage", b"x", b"y")
    assert recognize(module, *images) == ["xy", "cache", "", "xy", "", "abcd", "bigimage", "x", "y"]
    assert client.batch_annotate_images.call_count == 2
    client.text_detection.assert_called_once_with(image=SimpleNamespace(content=b"bigimage"))
    assert module._track_ocr_usage.call_count == module._ocr_cache_put.call_count == 5
    module._emit_vision_metric.assert_called_with(module._CW_METRIC_CACHE_HITS, units=2)


def test_row_errors_are_isolated_with_one_retry_and_no_negative_cache(adapter):
    module, client = adapter
    client.batch_annotate_images.side_effect = [SimpleNamespace(responses=[
        text("first"), error(14), text(42), SimpleNamespace(text_annotations=[]), error(3),
    ])]
    client.text_detection.side_effect = [text("recovered"), TimeoutError()]
    assert recognize(module, b"a", b"b", b"c", b"d", b"e") == ["first", "recovered", "", "", ""]
    assert [c.kwargs["image"].content for c in client.text_detection.call_args_list] == [b"b", b"c"]
    assert module._ocr_cache_put.call_args_list == [
        call(b"a", kind="text", payload={"text": "first"}),
        call(b"d", kind="text", payload={"text": ""}),
        call(b"b", kind="text", payload={"text": "recovered"}),
    ]
    assert module._track_ocr_usage.call_count == 7
    errors = [c.kwargs["units"] for c in module._emit_vision_metric.call_args_list
              if c.args == (module._CW_METRIC_ERRORS,)]
    assert errors == [3, 1]


@pytest.mark.parametrize("response", [
    SimpleNamespace(responses=[text("wrong")]),
    SimpleNamespace(responses=[text("wrong")] * 3),
    SimpleNamespace(responses=[None, SimpleNamespace(text_annotations={})]),
    TimeoutError(),
])
def test_unalignable_results_are_never_shared_or_cached(adapter, response):
    module, client = adapter
    client.batch_annotate_images.side_effect = [response]
    assert recognize(module, b"a", b"b") == ["a", "b"]
    assert client.text_detection.call_count == 2
    assert module._track_ocr_usage.call_count == 4
    assert module._ocr_cache_put.call_args_list == [
        call(data, kind="text", payload={"text": data.decode()}) for data in (b"a", b"b")
    ]


@pytest.mark.parametrize("code", [7, 8, 16, 429])
def test_provider_brake_keeps_successes_and_stops_retry_and_next_batch(adapter, code):
    module, client = adapter
    client.batch_annotate_images.side_effect = [SimpleNamespace(responses=[
        text("one"), error(14), error(code), text("four"), text("five"),
    ])]
    assert recognize(module, b"a", b"b", b"c", b"d", b"e", b"f") == ["one", "", "", "four", "five", ""]
    client.text_detection.assert_not_called()
    assert module._track_ocr_usage.call_count == 5 and module._ocr_cache_put.call_count == 3
    assert module._is_auth_disabled_now() is (code in (7, 16))


def test_quota_enforced_per_image_and_cached_answers_still_available(adapter):
    module, client = adapter
    module._track_ocr_usage.side_effect = [None, None, RuntimeError("quota limit")]
    module._ocr_cache_get.side_effect = lambda image, **kw: {"text": "hit"} if image == b"g" else None
    assert recognize(module, b"a", b"b", b"c", b"d", b"e", b"f", b"g") == ["a", "b", "", "", "", "", "hit"]
    assert module._track_ocr_usage.call_count == 3 and module._ocr_cache_put.call_count == 2
    assert [r.image.content for r in client.batch_annotate_images.call_args.kwargs["requests"]] == [b"a", b"b"]
    client.text_detection.assert_not_called()


def test_missing_credentials_probe_once_per_job_and_preserve_cache(adapter):
    module, client = adapter
    missing = type("DefaultCredentialsError", (Exception,), {})
    module._get_vision_client.side_effect = [missing(), client]
    module._ocr_cache_get.side_effect = lambda data, **kw: {"text": "cached"} if data == b"g" else None
    assert recognize(module, b"a", b"b", b"c", b"d", b"e", b"f", b"g") == [""] * 6 + ["cached"]
    assert module._get_vision_client.call_count == 1
    assert recognize(module, b"a", b"b") == ["a", "b"]


def test_batch_transport_rejection_does_not_lose_valid_neighbors(adapter):
    module, client = adapter
    invalid = type("InvalidArgument", (Exception,), {"code": 400})
    client.batch_annotate_images.side_effect = invalid()
    client.text_detection.side_effect = [text("one"), invalid(), text("three")]
    assert recognize(module, b"a", b"b", b"c") == ["one", "", "three"]
    assert module._track_ocr_usage.call_count == 6
    assert module._ocr_cache_put.call_count == 2


def test_open_breaker_allows_only_exam_cache_reads_and_counts_misses(adapter):
    module, client = adapter
    module._trip_auth_breaker("synthetic")
    module._emit_vision_metric.reset_mock()
    module._ocr_cache_get.side_effect = lambda data, **kw: {"text": "cached"} if data == b"a" else None
    assert recognize(module, b"a", b"b", b"c", b"a") == ["cached", "", "", "cached"]
    assert module._emit_vision_metric.call_args_list == [
        call(module._CW_METRIC_AUTH_FAILS, units=2), call(module._CW_METRIC_CACHE_HITS, units=2),
    ]
    assert module.google_ocr(b"a").raw == {"error": "circuit_open"}
    assert module._ocr_cache_get.call_count == 4
    module._get_vision_client.assert_not_called()
    module._track_ocr_usage.assert_not_called()
    module._ocr_cache_put.assert_not_called()
