from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from academy.adapters.ai.detection import segment_dispatcher as dispatcher


@pytest.fixture
def paper(tmp_path, monkeypatch):
    # Exercise the Windows path branch on CI too, without changing pathlib's OS.
    monkeypatch.setattr(dispatcher, "platform", "win32")
    monkeypatch.setattr(dispatcher.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(dispatcher.AIConfig, "load", lambda: SimpleNamespace(QUESTION_SEGMENTATION_ENGINE="opencv"))
    image = np.full((880, 680, 3), 255, np.uint8)
    for number, top in enumerate((75, 485), 1):
        for i in range(7):
            cv2.putText(image, f"{number}. Solve x + {i} = 100. Select the answer.", (32, top + 27 * i),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 2)
    ok, data = cv2.imencode(".jpg", image)
    assert ok
    path = tmp_path / "시험지" / "수학 1회.jpg"
    path.parent.mkdir()
    path.write_bytes(data.tobytes())
    yield path
    assert path.read_bytes() == data.tobytes()
    assert not list(tmp_path.glob("pdf-seg-*"))


@pytest.mark.parametrize("scope", [True, False])
def test_both_apis_keep_original_image_and_release_staged_bytes(paper, tmp_path, scope):
    reference = tmp_path / "reference.jpg"
    reference.write_bytes(paper.read_bytes())
    expected = dispatcher.segment_questions(str(reference))
    assert len(expected) == 2
    if scope:
        dispatcher.begin_pdf_seg_scope()
    result = None
    try:
        assert dispatcher.segment_questions(str(paper)) == expected
        assert not list(tmp_path.glob("pdf-seg-*"))
        result = dispatcher.segment_questions_multipage(str(paper))
        assert not result["is_pdf"] and result["total_boxes"] == 2
        page = result["pages"][0]
        staged = Path(page["image_path"])
        assert staged.samefile(Path(result["tmp_dirs"][0]) / "page_000.jpg")
        assert str(staged).isascii() and staged.read_bytes() == paper.read_bytes()
        assert page["boxes"] == expected and page["numbers"] == [None, None]
        # A downstream consumer opens the returned path only after the API has returned.
        image = cv2.imread(str(staged))
        original = cv2.imdecode(np.frombuffer(paper.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
        for x, y, w, h in expected:
            assert np.array_equal(image[y:y + h, x:x + w], original[y:y + h, x:x + w])
    finally:
        if scope:
            dispatcher.cleanup_registered_pdf_seg_tmp_dirs()
        elif result:
            dispatcher.cleanup_pdf_seg_tmp_dirs(result["tmp_dirs"])


@pytest.mark.parametrize("api", [dispatcher.segment_questions, dispatcher.segment_questions_multipage])
@pytest.mark.parametrize("step", ["copy", "segment"])
def test_interruption_releases_staging_even_without_worker_scope(paper, monkeypatch, api, step):
    def interrupt(path, **kwargs):
        assert Path(path).read_bytes() == paper.read_bytes()
        raise OSError("synthetic failure")

    if step == "copy":
        def interrupted_copy(source, staged):
            Path(staged).write_bytes(b"partial")
            interrupt(source)

        monkeypatch.setattr(dispatcher.shutil, "copyfile", interrupted_copy)
    else:
        monkeypatch.setattr(dispatcher, "_segment_single_image", interrupt)
    with pytest.raises(OSError, match="synthetic failure"):
        api(str(paper))


@pytest.mark.parametrize("platform,path", [("linux", "시험지/수학.jpg"), ("win32", "paper.jpg")])
def test_unchanged_native_paths_do_not_allocate_temporary_files(monkeypatch, platform, path):
    monkeypatch.setattr(dispatcher, "platform", platform)
    monkeypatch.setattr(dispatcher, "_is_pdf", lambda _: False)
    monkeypatch.setattr(dispatcher, "_classify_and_record_paper_type", lambda *a, **kw: None)
    monkeypatch.setattr(dispatcher.tempfile, "mkdtemp", lambda **kw: pytest.fail("unexpected staging"))
    seen = []
    monkeypatch.setattr(dispatcher, "_segment_single_image", lambda source, **kw: seen.append(source) or [])
    assert dispatcher.segment_questions(path) == []
    result = dispatcher.segment_questions_multipage(path, prefer_exam_raster=True)
    assert seen == [path, path]
    assert result["tmp_dirs"] == [] and result["pages"][0]["image_path"] == path
