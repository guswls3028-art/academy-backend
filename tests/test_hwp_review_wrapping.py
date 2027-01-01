"""Synthetic Hangul review text, style runs, narrow cells and inline objects."""

from PIL import Image, ImageChops, ImageDraw
import pytest

from academy.adapters.tools import hwp_endnote_images as hwp


@pytest.fixture(scope="module")
def font():
    return hwp._load_review_font(34)


def wrap(text, width, font):
    with Image.new("RGB", (1, 1)) as scratch:
        return hwp._wrap_review_text(ImageDraw.Draw(scratch), text, font=font, max_width=width)


@pytest.mark.parametrize("word", ["didn't", "didn’t", "well-known.", "① Choice", "② “Yes!”", "(A) Plan"])
def test_keep_a_word_or_choice_together_when_it_fits_on_the_next_line(font, word):
    prefix = "Earlier"
    width = max(font.getbbox(prefix)[2], font.getbbox(word)[2]) + 10
    assert wrap(f"{prefix} {word}", width, font) == [prefix, word]


def test_long_korean_sentence_preserves_quotes_and_explicit_lines(font):
    sentence = "가나다라마바사“아자차카타파하.”이어서문장을씁니다."
    lines = wrap(sentence, 142, font)
    assert len(lines) > 3 and "".join(lines) == sentence
    assert all(not line.startswith((".", "”")) and not line.endswith("“") for line in lines)
    assert all(font.getbbox(line)[2] <= 142 for line in lines)
    assert wrap("첫째\r\n\r\n둘째", 400, font) == ["첫째", "", "둘째"]


def test_styles_share_line_width_and_do_not_insert_spaces_inside_a_word(font):
    styled = "did" + hwp._styled_text("n't", 4) + "."
    mixed = "A " + styled + " read " + hwp._styled_text("the first word", 2)
    expected = "A " + styled + " read\n" + hwp._styled_text("the first word", 2)
    width = int(font.getlength("A didn't read.")) + 25
    with hwp._render_paragraph_flow(mixed, font=font, max_width=width) as actual:
        with hwp._render_paragraph_flow(expected, font=font, max_width=width) as forced:
            assert actual.size == forced.size
            assert not ImageChops.difference(actual, forced).getbbox()
    with hwp._render_paragraph_flow(styled, font=font, max_width=400) as actual:
        with hwp._render_paragraph_flow("didn't.", font=font, max_width=400) as plain:
            assert abs(ImageChops.invert(actual).getbbox()[2] - ImageChops.invert(plain).getbbox()[2]) <= 2


def test_underlined_answer_blank_retains_width_and_arrow_is_supported(font):
    blank = hwp._styled_text(" " * 8, 5)
    with hwp._render_paragraph_flow(blank, font=font, max_width=400) as image:
        left, _, right, _ = ImageChops.invert(image).getbbox()
        assert right - left == pytest.approx(font.getlength(" " * 8), abs=1)
    with hwp._render_paragraph_flow("⬇ ⬇️", font=font, max_width=400) as image:
        with hwp._render_paragraph_flow("↓ ↓", font=font, max_width=400) as expected:
            assert image.size == expected.size
            assert not ImageChops.difference(image, expected).getbbox()


def test_oversize_word_and_italic_runs_leave_both_cell_margins(font):
    text = "jjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjjj!"
    lines = wrap(text, 75, font)
    assert "".join(lines) == text and lines[-1] != "!"
    with hwp._render_paragraph_flow(hwp._styled_text(text, 7), font=font, max_width=75) as image:
        left, _, right, _ = ImageChops.invert(image).getbbox()
        assert left >= 3 and right <= 72
        assert image.height > 2 * font.size


def test_equation_punctuation_and_three_inline_table_cells_fit(font, monkeypatch):
    monkeypatch.setattr(hwp, "_render_equation_image", lambda _: Image.new("RGB", (512, 80), "blue"))
    with hwp._render_paragraph_flow("① \ufff2x\ufff3.", font=font, max_width=220) as image:
        assert image.height < 2 * font.size
        assert image.getpixel((110, image.height - 4)) == (0, 0, 255)
        assert ImageChops.invert(image).getbbox()[2] > 3 + font.getlength("① ") + 110
    with Image.new("RGB", (300, 100), "red") as picture:
        row = " | ".join(["\ufff4sample\ufff5"] * 3)
        with hwp._render_paragraph_flow(row, font=font, max_width=600,
                                        inline_pictures={"sample": picture}) as image:
            assert image.height < 2 * font.size
            for x in (100, 300, 500):
                assert image.getpixel((x, image.height - 4)) == (255, 0, 0)
            assert picture.size == (300, 100) and picture.getpixel((0, 0)) == (255, 0, 0)


def test_long_paragraph_probes_lines_instead_of_every_prefix(font):
    probes = []

    def width(start, stop):
        probes.append(stop - start)
        return (stop - start) * 17

    text = "word " * 1100 + "end"
    lines = hwp._wrap_review_text(None, text, font=font, max_width=1450, span_width=width)
    assert " ".join(lines) == text
    assert len(probes) < len(text) // 4
    assert max(probes) <= 180
