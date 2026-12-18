"""Backup and restore measurement (make perf-backup, manual; Phase 6 stage B, ADR-041).

Runs in the test image on the backend network of the measured Compose project, with its
storage volume at /data/storage, as the app user (scripts/perf_backup.sh starts it):

    perf_backup.py generate --docs N --file-kb K   the synthetic corpus of make perf (documents,
                                                   versions, text, categories), indexed, plus a
                                                   file of random bytes for every version (sizes
                                                   around K KB, log-normal)
    perf_backup.py search --seconds S --out FILE   searches of 4 threads (the queries of make
                                                   perf, reader and admin), one line per search:
                                                   start time and duration

Synthetic data only; the random file content does not compress, like PDF and DOCX files.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import threading
import time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).parent))
import perf_search
from baza_wiedzy.core.config import Settings
from baza_wiedzy.core.db.session import make_engine, make_session_factory
from baza_wiedzy.modules.documents.storage import LocalStorage
from baza_wiedzy.modules.search import indexer
from baza_wiedzy.modules.search.backend import SearchRequest
from baza_wiedzy.modules.search.postgres import PostgresBackend

SAMPLES = Path("/work/samples.json")


def generate(docs: int, file_kb: int) -> None:
    settings = Settings()
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    started = time.perf_counter()
    with psycopg.connect(dsn) as conn:
        corpus = perf_search.generate(conn, docs)
    SAMPLES.write_text(json.dumps(corpus.samples))
    engine = make_engine(settings)
    factory = make_session_factory(engine)
    with factory() as db:
        versions = indexer.check(db).missing
    indexer.index_many(factory, versions)
    print(f"corpus: {docs} documents, {corpus.versions} versions, indexed "
          f"{len(versions)}, {time.perf_counter() - started:.0f} s", flush=True)  # fmt: skip
    storage = LocalStorage(settings.storage_dir)
    rng = random.Random(20261216)
    total = 0
    with psycopg.connect(dsn) as conn:
        keys = [k for (k,) in conn.execute("SELECT storage_key FROM doc_versions")]
    for key in keys:
        size = int(min(max(rng.lognormvariate(math.log(file_kb * 1024), 0.9), 2048), 20 << 20))
        path = storage.original_path(key)
        if path.exists():  # an uploaded original (make perf-update seeds first): never touched
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(os.urandom(size))
        total += size
    engine.dispose()
    print(f"files: {len(keys)}, {total / 1048576:.0f} MB", flush=True)


def search(seconds: int, out: Path) -> None:
    settings = Settings()
    engine = make_engine(settings)
    factory = make_session_factory(engine)
    backend = PostgresBackend(settings)
    cases = [p for _, p in perf_search.queries(json.loads(SAMPLES.read_text()))]
    lock = threading.Lock()
    deadline = time.time() + seconds
    with out.open("w") as sink:

        def worker(k: int) -> None:
            rng = random.Random(k)
            while time.time() < deadline:
                params = rng.choice(cases)
                user = rng.choice((perf_search.READER, perf_search.ADMIN))
                with factory() as db:
                    began = time.time()
                    backend.search(db, user, SearchRequest(**params))
                    took = time.time() - began
                with lock:
                    sink.write(f"{began:.3f} {took * 1000:.1f}\n")
                    sink.flush()
                time.sleep(rng.uniform(0.05, 0.3))  # people, not a load generator

        pool = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
        for t in pool:
            t.start()
        for t in pool:
            t.join()
    engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("generate", "search"))
    parser.add_argument("--docs", type=int, default=20000)
    parser.add_argument("--file-kb", type=int, default=150)
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--out", type=Path, default=Path("/work/searches.txt"))
    args = parser.parse_args()
    if args.mode == "generate":
        generate(args.docs, args.file_kb)
    else:
        search(args.seconds, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
