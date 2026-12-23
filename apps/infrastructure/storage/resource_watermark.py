"""In-memory PDF adapter. The caller owns access checks and recipient identity."""


def open_document(data: bytes | None = None):
    import fitz

    return fitz.open(stream=data, filetype="pdf") if data is not None else fitz.open()


def watermark_pdf(source: bytes, code: str, *, opacity: float, max_bytes: int) -> bytes:
    import fitz

    with open_document(source) as doc:
        if not doc.is_pdf or doc.needs_pass or doc.is_encrypted or not 1 <= doc.page_count <= 200:
            raise ValueError("Cannot mark PDF within its limits.")
        label = f"ACADEMY {code}"
        for page in doc:
            box = page.rect * page.derotation_matrix
            if not (96 <= min(box.width, box.height) and max(box.width, box.height) <= 14400):
                raise ValueError("Cannot mark PDF within its limits.")
            size = min(26.0, box.width * 0.8 / fitz.get_text_length(label, fontsize=1))
            left = (box.width - fitz.get_text_length(label, fontsize=size)) / 2
            for fraction in (0.2, 0.5, 0.8):
                if not page.insert_text(
                    (left, box.height * fraction), label, fontsize=size, fontname="helv",
                    color=(0.25, 0.25, 0.25), fill_opacity=opacity, overlay=True,
                ):
                    raise ValueError("Cannot mark PDF within its limits.")
        result = doc.tobytes(garbage=1, deflate=True)
        if not result or len(result) > max_bytes:
            raise ValueError("Cannot mark PDF within its limits.")
        return result
