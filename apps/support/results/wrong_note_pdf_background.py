"""One-page PDF background adapter for printable review documents."""

from contextlib import contextmanager

INVALID_PDF = "암호·회전·주석이 없는 한 쪽짜리 PDF로 저장한 후 다시 선택하세요."


@contextmanager
def open_background(raw):
    import fitz

    try:
        doc = fitz.open(stream=raw, filetype="pdf")
    except Exception:
        raise ValueError(INVALID_PDF) from None
    with doc:
        try:
            ok = (doc.is_pdf and not doc.needs_pass and len(doc) == 1 and not doc.is_form_pdf
                  and not doc[0].rotation and doc[0].first_annot is None
                  and all(100 <= n <= 2400 for n in doc[0].rect.br))
        except Exception:
            ok = False
        if not ok:
            raise ValueError(INVALID_PDF)
        yield doc


def merge_background(source, layer_bytes):
    """Import vector content only. Do not copy actions, attachments or links."""
    import fitz

    with fitz.open() as dest, fitz.open(stream=layer_bytes, filetype="pdf") as layers:
        for i in range(len(layers)):
            page = dest.new_page(width=source[0].rect.width, height=source[0].rect.height)
            if source[0].get_contents():
                page.show_pdf_page(page.rect, source, 0)
            page.show_pdf_page(page.rect, layers, i)
        return dest.tobytes(garbage=3, deflate=True)
