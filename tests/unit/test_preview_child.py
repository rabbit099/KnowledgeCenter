"""The preview child process (ADR-039): pages to WebP within fixed limits, and readable exit codes
for protected, damaged and hostile files. Runs the child exactly like the worker does (sandbox.py:
own process group, time and memory limit). Synthetic PDFs only."""

from __future__ import annotations

import json
import zlib
from pathlib import Path

import pytest

pytest.importorskip("pypdfium2")
pytest.importorskip("PIL")
pytest.importorskip("fpdf")

from PIL import Image

from baza_wiedzy.modules.ingestion import preview_child, sandbox
from fixtures import samples

pytestmark = pytest.mark.skipif(
    not Path(samples.DEJAVU).is_file(), reason="fonts-dejavu-core missing (runs in make test-db)"
)


def run(
    tmp_path: Path, data: bytes, max_pages: int = 30, memory_mb: int = 1024
) -> tuple[int, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "in.pdf"
    source.write_bytes(data)
    out = tmp_path / "pages"
    out.mkdir()
    finished = sandbox.run(
        sandbox.python_child(
            "baza_wiedzy.modules.ingestion.preview_child", str(source), str(out), str(max_pages)
        ),
        workdir=tmp_path,
        timeout=60,
        memory_mb=memory_mb,
    )
    code = finished.returncode if finished.killed_by_signal is None else -1
    return code, out


def raw_pdf(media_box: str, content: bytes = b"", extra: list[bytes] | None = None) -> bytes:
    """One page, given MediaBox and content stream; `extra` objects start at number 5."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [" + media_box.encode() + b"] /Contents 4 0 R "
        b"/Resources << /XObject << /Im1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        *(extra or [b"<< >>"]),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def test_pages_become_webp_within_the_limits(tmp_path: Path) -> None:
    code, out = run(tmp_path, samples.text_pdf(["Strona pierwsza", "Strona druga", "Trzecia"]))
    assert code == preview_child.OK
    assert json.loads((out / "result.json").read_text()) == {"total": 3, "rendered": 3}
    for n in (1, 2, 3):
        page = out / preview_child.PAGE_NAME.format(n)
        with Image.open(page) as image:
            assert image.format == "WEBP"
            assert (
                image.width <= preview_child.MAX_WIDTH and image.height <= preview_child.MAX_HEIGHT
            )
        assert page.stat().st_size < preview_child.MAX_PAGE_BYTES


def test_only_the_first_pages_of_a_long_file(tmp_path: Path) -> None:
    code, out = run(tmp_path, samples.text_pdf([f"Strona {n}" for n in range(5)]), max_pages=2)
    assert code == preview_child.OK
    assert json.loads((out / "result.json").read_text()) == {"total": 5, "rendered": 2}
    assert sorted(p.name for p in out.glob("*.webp")) == ["page-0001.webp", "page-0002.webp"]


def test_a_huge_media_box_is_scaled_down(tmp_path: Path) -> None:
    code, out = run(tmp_path, raw_pdf("0 0 14400 14400"))  # 200 x 200 inches, the PDF maximum
    assert code == preview_child.OK
    with Image.open(out / "page-0001.webp") as image:
        assert (
            image.size[0] <= preview_child.MAX_WIDTH and image.size[1] <= preview_child.MAX_HEIGHT
        )


def test_a_page_too_thin_to_render_is_refused(tmp_path: Path) -> None:
    assert run(tmp_path, raw_pdf("0 0 0.001 14400"))[0] == preview_child.BAD_PAGE


@pytest.mark.parametrize("box", ["0 0 0 0", "0 0 -10 100"])
def test_an_invalid_media_box_never_exceeds_the_limits(tmp_path: Path, box: str) -> None:
    """pdfium replaces an empty or inverted box with a usable one, or the page is refused."""
    code, out = run(tmp_path, raw_pdf(box))
    assert code in (preview_child.OK, preview_child.BAD_PAGE, preview_child.DAMAGED)
    if code == preview_child.OK:
        with Image.open(out / "page-0001.webp") as image:
            assert image.size[0] <= preview_child.MAX_WIDTH
            assert image.size[1] <= preview_child.MAX_HEIGHT


def test_password_protected_and_damaged(tmp_path: Path) -> None:
    assert run(tmp_path / "a", samples.encrypted_pdf())[0] == preview_child.ENCRYPTED
    damaged = samples.text_pdf()[:200]
    assert run(tmp_path / "b", damaged)[0] == preview_child.DAMAGED


def test_a_pdf_bomb_hits_the_memory_limit_not_the_worker(tmp_path: Path) -> None:
    """An image that claims 20000 x 20000 pixels (1.2 GB decoded) from a few kilobytes."""
    pixels = zlib.compress(b"\0" * (64 * 1024 * 1024), 9)  # the start of the stream only
    image = (
        b"<< /Type /XObject /Subtype /Image /Width 20000 /Height 20000 /ColorSpace /DeviceRGB "
        b"/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n"
        % len(pixels)
        + pixels
        + b"\nendstream"
    )
    data = raw_pdf("0 0 612 792", b"q 612 0 0 792 0 0 cm /Im1 Do Q", [image])
    code, out = run(tmp_path, data, memory_mb=256)
    # Either pdfium gives up on the image (a blank page within the limits) or the child dies at
    # the memory limit; both end the child, never the caller, and never exceed the page limit.
    assert code in (preview_child.OK, preview_child.NO_MEMORY, preview_child.DAMAGED, -1)
    if code == preview_child.OK:
        assert (out / "page-0001.webp").stat().st_size < preview_child.MAX_PAGE_BYTES


def test_scale_rules() -> None:
    assert preview_child.scale_for(595, 842) == pytest.approx(1240 / 595)
    assert preview_child.scale_for(10, 10) == preview_child.MAX_SCALE
    assert preview_child.scale_for(float("nan"), 10) is None
    assert preview_child.scale_for(1, 1e9) is None
