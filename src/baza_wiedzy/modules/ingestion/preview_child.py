"""Child process for page previews:
`python -m baza_wiedzy.modules.ingestion.preview_child IN OUTDIR MAX_PAGES` (ADR-039).

Runs pdfium (native code) and the WebP encoder outside the worker, under the time and memory
limits of sandbox.py. Renders the first MAX_PAGES pages of the PDF IN to OUTDIR/page-NNNN.webp
and writes OUTDIR/result.json {"total": pages of the file, "rendered": n}. Nothing on stdout or
stderr (they go to files anyway).

Limits per page, whatever the file claims: at most MAX_WIDTH x MAX_HEIGHT pixels (a page is
scaled down to fit, never up by more than MAX_SCALE), so a huge MediaBox cannot ask for a
gigantic bitmap; a page so thin or so long that it would be less than a pixel wide is refused;
an encoded page above MAX_PAGE_BYTES is encoded again at a lower quality, then refused.

Exit codes: 0 ok, 3 password protected, 4 damaged, 6 out of memory, 7 page of unusable size,
8 page too large after encoding.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

OK, ENCRYPTED, DAMAGED, NO_MEMORY, BAD_PAGE, PAGE_TOO_LARGE = 0, 3, 4, 6, 7, 8
MAX_WIDTH = 1240  # A4 at about 150 dpi: readable, about 50-150 KB per page as WebP
MAX_HEIGHT = 3508
MAX_SCALE = 4.0
MAX_PAGE_BYTES = 2_000_000
QUALITY, LOW_QUALITY = 70, 40
PAGE_NAME = "page-{:04d}.webp"  # the same as storage.PAGE_NAME (no import: a light child)


def scale_for(width: float, height: float) -> float | None:
    """Scale from PDF points to pixels within the limits; None for an unusable page size."""
    if not (math.isfinite(width) and math.isfinite(height)) or width <= 0 or height <= 0:
        return None
    scale = min(MAX_WIDTH / width, MAX_HEIGHT / height, MAX_SCALE)
    if width * scale < 1 or height * scale < 1:
        return None
    return scale


def main(source: str, outdir: str, max_pages: int) -> int:
    import pypdfium2 as pdfium

    target = Path(outdir)
    try:
        document = pdfium.PdfDocument(source)
    except pdfium.PdfiumError as exc:
        return ENCRYPTED if "password" in str(exc).lower() else DAMAGED
    try:
        total = len(document)
        rendered = min(total, max_pages)
        for index in range(rendered):
            page = document[index]
            try:
                width, height = page.get_size()
                scale = scale_for(width, height)
                if scale is None:
                    return BAD_PAGE
                image = page.render(scale=scale).to_pil()
                path = target / PAGE_NAME.format(index + 1)
                image.save(path, format="WEBP", quality=QUALITY, method=4)
                if path.stat().st_size > MAX_PAGE_BYTES:
                    image.save(path, format="WEBP", quality=LOW_QUALITY, method=4)
                    if path.stat().st_size > MAX_PAGE_BYTES:
                        return PAGE_TOO_LARGE
                image.close()
            finally:
                page.close()
    except pdfium.PdfiumError:
        return DAMAGED
    finally:
        document.close()
    (target / "result.json").write_text(json.dumps({"total": total, "rendered": rendered}))
    return OK


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1], sys.argv[2], int(sys.argv[3])))
    except MemoryError:
        sys.exit(NO_MEMORY)
