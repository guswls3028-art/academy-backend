"""Provider timing must not collect user content or change provider semantics."""
import importlib.util
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from academy.adapters.ai import provider_timing


def test_timing_only_records_fixed_labels_and_duration():
    request = {"model": "gpt-6.1-terra", "input": ["private document"]}
    response = SimpleNamespace(status_code=429, body="private response")
    send = Mock(return_value=response)
    with patch.object(provider_timing.logger, "info") as log, patch.object(
        provider_timing, "perf_counter", side_effect=[10.0, 10.25]
    ):
        assert provider_timing.timed_call("openai.vlm", send, "url", json=request) is response
    send.assert_called_once_with("url", json=request)
    assert log.call_args.args[1:] == ("openai.vlm", "gpt-6.1-terra", "http_error", 250.0)
    assert "private" not in str(log.call_args)


def test_failed_requests_keep_original_exception_and_redact_custom_model():
    error = TimeoutError("private detail")
    with patch.object(provider_timing.logger, "info") as log, pytest.raises(TimeoutError) as exc:
        provider_timing.timed_call("openai.review", Mock(side_effect=error), model="private model")
    assert exc.value is error
    assert log.call_args.args[1:4] == ("openai.review", "other", "exception")
    assert "private" not in str(log.call_args)


@pytest.fixture
def vision_module(monkeypatch):
    # Load an isolated adapter even on test images without the Google SDK.
    spec = importlib.util.find_spec("academy.adapters.ai.ocr.google")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        spec.name: module, "google.cloud": SimpleNamespace(vision=SimpleNamespace(Image=SimpleNamespace)),
    }):
        spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_emit_vision_metric", Mock())
    monkeypatch.setattr(module, "_track_ocr_usage", Mock())
    monkeypatch.setattr(module, "_ocr_cache_put", Mock())
    monkeypatch.setattr(module, "_prepare_image_for_vision", lambda path: path.read_bytes())
    return module


def test_page_overwrite_same_second_and_length_does_not_reuse_old_ocr(tmp_path, vision_module, monkeypatch):
    page = tmp_path / "page.png"
    lookup = Mock(side_effect=lambda data, **kw: {"blocks": [{"text": data.decode()}]})
    monkeypatch.setattr(vision_module, "_ocr_cache_get", lookup)
    for offset, text in enumerate(("123", "456")):
        page.write_bytes(text.encode())
        stamp = 1_800_000_000_000_000_000 + offset * 100_000_000
        os.utime(page, ns=(stamp, stamp))
        assert vision_module.google_ocr_blocks(page)[0].text == text
        assert vision_module.google_ocr_blocks(page)[0].text == text
    assert lookup.call_count == 2


def test_provider_error_is_recoverable_but_valid_blank_page_stays_cached(tmp_path, vision_module, monkeypatch):
    page = tmp_path / "page.png"
    page.write_bytes(b"synthetic")
    monkeypatch.setattr(vision_module, "_ocr_cache_get", Mock(return_value=None))
    call = Mock(side_effect=[SimpleNamespace(error=SimpleNamespace(message="temporary")), SimpleNamespace(error=None)])
    monkeypatch.setattr(vision_module, "_get_vision_client", lambda: SimpleNamespace(document_text_detection=call))
    assert vision_module.google_ocr_blocks(page) == []
    vision_module._ocr_cache_put.assert_not_called()
    assert vision_module.google_ocr_blocks(page) == []
    assert vision_module.google_ocr_blocks(page) == []
    assert call.call_count == vision_module._track_ocr_usage.call_count == 2
    vision_module._ocr_cache_put.assert_called_once_with(b"synthetic", kind="blocks", payload={"blocks": []})
