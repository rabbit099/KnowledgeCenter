"""Page preview cost on synthetic PDFs: `make perf-preview DOCS=40` (Phase 5 stage D, ADR-039).

Runs in the worker test image with the memory limit of the worker service and renders every
file with the production child process (preview_child.py through sandbox.run, the default
PREVIEW_MAX_PAGES, PREVIEW_TIMEOUT_SECONDS and PREVIEW_MEMORY_MB). The corpus is synthetic:
text PDFs of 1-60 pages (fixed Polish and English sentences, numbers from 600 100 xxx) and
image-only scans of 1-8 pages (tests/fixtures/scans.py). Measures:

- time per document (p50, p95, max) and per rendered page, text and scans separately;
- bytes per page (WebP) and the disk a preview of a document takes;
- an estimate for 1,000 and 20,000 documents with the same mix.

Nothing is logged; results go to stdout only.
"""

from __future__ import annotations

import argparse
import random
import statistics
import tempfile
import time
from pathlib import Path

from baza_wiedzy.core.config import Settings
from baza_wiedzy.modules.ingestion import preview_child, sandbox
from fixtures import samples
from fixtures.scans import page_image, scan_pdf

SENTENCES = [
    "Protokół odbioru urządzeń chłodniczych w budynku przy ulicy Zielonej.",
    "Komisja stwierdziła usterki instalacji elektrycznej oraz wentylacji.",
    "Kontakt w sprawie zgłoszenia: telefon 600 100 123, biuro@example.com.",
    "The contractor will deliver the as-built documentation and certificates.",
    "Termin usunięcia usterek ustalono na koniec bieżącego miesiąca.",
]


def text_document(rng: random.Random, pages: int) -> bytes:
    body = [" ".join(rng.choices(SENTENCES, k=rng.randint(12, 30))) for _ in range(pages)]
    return samples.text_pdf(body)


def scan_document(rng: random.Random, pages: int) -> bytes:
    images = [
        page_image(rng.sample(SENTENCES, 4), skew=rng.uniform(-1.5, 1.5), noise=0.02)
        for _ in range(pages)
    ]
    return scan_pdf(*images)


def pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1)))]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--docs", type=int, default=40)
    args = parser.parse_args()
    settings = Settings(_env_file=None, secret_key="perf-secret-key-0123456789abcdef0123")  # type: ignore[call-arg]
    rng = random.Random(20261210)
    results: dict[str, list[tuple[float, int, int, int]]] = {"text": [], "scan": []}
    with tempfile.TemporaryDirectory() as root:
        for index in range(args.docs):
            kind = "scan" if index % 4 == 3 else "text"  # about a quarter scans
            pages = (
                rng.randint(1, 8) if kind == "scan" else min(60, 1 + int(rng.expovariate(1 / 6)))
            )
            data = scan_document(rng, pages) if kind == "scan" else text_document(rng, pages)
            work = Path(root) / f"d{index}"
            out = work / "pages"
            out.mkdir(parents=True)
            source = work / "in.pdf"
            source.write_bytes(data)
            started = time.perf_counter()
            finished = sandbox.run(
                sandbox.python_child(
                    "baza_wiedzy.modules.ingestion.preview_child",
                    str(source),
                    str(out),
                    str(settings.preview_max_pages),
                ),
                workdir=work,
                timeout=settings.preview_timeout_seconds,
                memory_mb=settings.preview_memory_mb,
            )
            seconds = time.perf_counter() - started
            if finished.returncode != preview_child.OK:
                print(f"document {index}: exit {finished.returncode}")
                continue
            files = list(out.glob("*.webp"))
            size = sum(f.stat().st_size for f in files)
            results[kind].append((seconds, pages, len(files), size))
    print(
        f"# Page previews, {args.docs} synthetic PDFs "
        f"(PREVIEW_MAX_PAGES={settings.preview_max_pages})"
    )
    total_docs = total_bytes = 0
    for kind, rows in results.items():
        if not rows:
            continue
        times = [r[0] for r in rows]
        rendered = sum(r[2] for r in rows)
        size = sum(r[3] for r in rows)
        total_docs += len(rows)
        total_bytes += size
        print(
            f"{kind}: {len(rows)} documents, {sum(r[1] for r in rows)} pages, {rendered} rendered; "
            f"seconds per document p50 {statistics.median(times):.2f}, p95 {pct(times, 95):.2f}, "
            f"max {max(times):.2f}; per rendered page {sum(times) / rendered:.3f} s; "
            f"{size / rendered / 1024:.0f} KB per page, "
            f"{size / len(rows) / 1024:.0f} KB per document"
        )
    if total_docs:
        per_doc = total_bytes / total_docs
        print(
            f"all: {per_doc / 1024:.0f} KB per document; estimate with this mix (PDFs only): "
            f"1,000 documents {per_doc * 1000 / 2**20:.0f} MB, "
            f"20,000 documents {per_doc * 20000 / 2**30:.1f} GB"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
