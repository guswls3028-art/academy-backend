"""Check what the isolated HWPX worker smoke actually proves."""
from io import BytesIO

from django.core.management.base import CommandError
from PIL import Image
import pytest

from academy.adapters.tools.hwp_endnote_images import extract_document_endnotes
from apps.core.services.wrong_note_development_scenario import synthetic_hwpx_paper, verify_hwpx_tiles


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    path = tmp_path_factory.mktemp("paper") / "synthetic.hwpx"
    path.write_bytes(synthetic_hwpx_paper())
    result = extract_document_endnotes(
        str(path), path.name, include_paired_reconstruction=True, include_problem_reconstruction=True,
    )
    return {"problem": [v.png_bytes for v in result.problem_visuals],
            "explanation": [v.png_bytes for v in result.paired_visuals]}


def png(image):
    data = BytesIO()
    image.save(data, "PNG")
    return data.getvalue()


@pytest.mark.parametrize("kind", ["problem", "explanation"])
def test_distinguishes_body_from_number_banner(rendered, kind):
    first, second = rendered[kind]
    verify_hwpx_tiles(kind, [first, second])
    with pytest.raises(CommandError):
        verify_hwpx_tiles(kind, [second, first])
    with Image.open(BytesIO(first)) as source, Image.open(BytesIO(second)) as target:
        # Leave the number banner unique but duplicate all the content.
        target.paste(source.crop((0, 136, source.width, source.height)), (0, 136))
        replaced = png(target)
    assert replaced != first
    with pytest.raises(CommandError):
        verify_hwpx_tiles(kind, [first, replaced])


def test_detects_missing_choices_and_response_sheet(rendered):
    first, second = rendered["problem"]
    with Image.open(BytesIO(second)) as image:
        with Image.new("RGB", (image.width, image.height + 420), "gray") as leaked:
            leaked.paste(image)
            with pytest.raises(CommandError):
                verify_hwpx_tiles("problem", [first, png(leaked)])
        with pytest.raises(CommandError):
            verify_hwpx_tiles("problem", [first, png(image.crop((0, 0, image.width, 204)))])
