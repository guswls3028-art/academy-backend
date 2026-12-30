"""Read-only BGR page reuse within a single pass over a document."""

from collections import OrderedDict


def page_reader(*, allowed_paths=None, capacity=1):
    """Keep successful decodes only. Never share a cache across calls or jobs."""
    import cv2

    pages = OrderedDict()

    def read(path):
        if allowed_paths is not None and path not in allowed_paths:
            return None
        if path in pages:
            pages.move_to_end(path)
            return pages[path]
        image = cv2.imread(path)
        if image is not None:
            if len(pages) >= capacity:
                pages.popitem(last=False)
            pages[path] = image
        return image

    return read
