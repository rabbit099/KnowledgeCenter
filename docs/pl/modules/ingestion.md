# Moduł: ingestion

> Dotyczy: v0.5.1 · Ostatnia aktualizacja: 2026-12-10

## Zakres

Zamienia zapisany plik na części tekstu w `worker`: uruchamia ekstraktor dla typu wersji (TXT, EML, DOCX, PDF, DOC, MSG; kod natywny w procesach potomnych; OCR zeskanowanych stron w usłudze `ocr-worker`), przetwarza załączniki maili, dzieli długi tekst, wykrywa język każdej części, pilnuje limitów bezpieczeństwa, prowadzi status przetwarzania (ponawianie, odzyskiwanie zawieszonych) i publikuje `document.version.extracted` przez swój outbox. Szczegóły: [ingestion-and-ocr.md](../ingestion-and-ocr.md).

## Zależności

Wymaga [documents](documents.md) (status, metadane maila, widoczność, nazwy plików i sprawdzanie typu przez `documents.services.api`). Biblioteki parserów (`python-docx`, `pypdfium2`, `extract-msg`, `lingua-language-detector`, OCRmyPDF) i LibreOffice należą do dodatku `worker` i są tylko w obrazie workera; aplikacja webowa importuje wyłącznie lekkie części (trasy, `tasks.enqueue`, `services/api.py`), co sprawdza test jednostkowy.

## Uprawnienia

Brak własnych. „Przetwórz ponownie” (`POST /ingestion/versions/<id>/reprocess`) może wykonać właściciel z `documents.upload` (własne dokumenty) i posiadacz `documents.edit_any` (dowolne), i tylko dla dokumentów, które użytkownik widzi (w przeciwnym razie 404, a 403, gdy widzi, ale nie ma prawa). Strona części: `GET /ingestion/versions/<id>/parts` (fragment HTMX na stronie dokumentu), każdy, kto widzi dokument. Audyt: `document.reprocess` (identyfikator dokumentu, `version_id`, `sha256`).

„Uruchom OCR” (`POST /ingestion/versions/<id>/ocr`) i „Anuluj OCR” (`POST /ingestion/versions/<id>/ocr/cancel`, Faza 4 etap B) podlegają tej samej regule co „Przetwórz ponownie” (właściciel z `documents.upload` albo `documents.edit_any`; 404 dla niewidocznych dokumentów, 403 bez uprawnienia). Audyt: `document.ocr_request`, `document.ocr_cancel`.

## Tabele

Gałąź `ingestion` (`ingestion_0001`, `depends_on` `documents_0002`; `ingestion_0002`: `ing_parts.ocr_applied`):
- `ing_parts`: wyciągnięty tekst, jeden wiersz na kawałek (ADR-020); `version_id` → `doc_versions` z `ON DELETE CASCADE`.
- `ing_results`: dla każdej wersji adnotacje (wykryte kodowanie, pominięte załączniki, odczyt zapasowy), liczba części i znaków.
- `ing_outbox`: trwałe zdarzenia `document.version.extracted`.

Kolumny: [data-model.md](../data-model.md#ingestion).

## Zdarzenia

- Subskrybuje `document.version.uploaded` (w `app`): kolejkuje `ingestion.process_version`, a przy `PREVIEW_AUTO` także `ingestion.render_preview` (kolejka `preview`, ADR-039: `preview.py` renderuje strony w `preview_child.py`; wersja, która nie jest PDF albo nie jest „pending”, jest pomijana). Gdy Redis jest niedostępny, wersja zostaje w stanie oczekiwania i kolejkuje ją start workera.
- Publikuje `document.version.extracted` (`document_id`, `version_id`; bez tekstu) przez outbox, co najmniej raz, po zatwierdzeniu części. Subskrybenci czytają części przez `parts_of` i muszą być idempotentni.
- Wersja trwale usunięta w trakcie przetwarzania (ADR-038): przebieg tekstowy albo OCR kończy się jako „pominięty” (log `version deleted meanwhile`), także gdy jej pliku już nie ma; nic nie jest zapisywane i żadne zdarzenie nie jest publikowane.

## Interfejs publiczny

`modules/ingestion/services/api.py`:
- `parts_of(db, version_id)` → lista `PartView` (kolejność, typ części, pochodzenie, strona, numer kawałka, język, tekst, rozmiar, flaga OCR) — źródło dla indeksu wyszukiwania (Faza 3).
- `notes_of(db, version_id)`, `extracted_version_ids(db)` (pełna reindeksacja), `text_part_counts(db, version_ids=None)` (wyodrębnione wersje → liczba części z tekstem; `search-check`).
- `request_reprocess(db, settings, version_id, actor=…, ip=…)`: powrót do oczekiwania z wyzerowanym licznikiem prób i audytem; wywołujący sprawdza uprawnienia, zatwierdza i kolejkuje; zgłasza `ReprocessBusy`, gdy trwa próba.

Hook startu workera (manifest `worker_startup`): `startup.on_worker_start` (pliki tymczasowe, zawieszone i oczekujące wersje, outbox). CLI: `baza-wiedzy reprocess`, `baza-wiedzy events redeliver` ([deployment-operations.md](../deployment-operations.md)).

Faza 4 etap B: `request_ocr` (kolejkuje wersję do OCR, z audytem), `cancel_ocr`, `count_scanned_pages`. Aktorzy: `ingestion.process_version` (kolejka `ingestion`, usługa `worker`) i `ingestion.ocr_next` (kolejka `ocr`, usługa `ocr-worker`; bierze wersję w kolejce z najmniejszą liczbą zeskanowanych stron, ADR-033). CLI: `baza-wiedzy ocr --pending [--max-pages N]`, `baza-wiedzy ocr <ID> [--ignore-page-limit]`.

## Punkty rozszerzeń

- Rejestr ekstraktorów (`extractors/__init__.py`): nowy format to nowy plik z `extract(path, ctx)` i jeden wiersz w rejestrze. `ctx.add_text()`, `ctx.note()` i `ctx.attachment()` dają za darmo limity, pochodzenie i rekurencję.
- Hook skanowania antywirusowego (`scanning.py`, `SCAN_HOOK`).

## Status

Faza 2, etapy B i C: pipeline (przejęcie, hook skanowania, ekstrakcja, podział, język, zapis w jednej transakcji, outbox), statusy z ponawianiem błędów przejściowych i odzyskiwaniem zawieszonych, ekstraktory TXT, EML, DOCX, PDF (proces potomny, zeskanowane strony oznaczane „wymaga OCR”), DOC (LibreOffice w procesie potomnym) i MSG, limity przeciw bombom ZIP i XML, strona części i „Przetwórz ponownie” (UI i CLI), temat maila jako domyślny tytuł. Worker nie ma dostępu do internetu (ADR-024). Faza 3: wyszukiwarka czyta części. Faza 4 (0.5.0): OCR przez OCRmyPDF + Tesseract we własnej kolejce i usłudze (ADR-031, ADR-033), automatycznie do `OCR_AUTO_MAX_PAGES`, powyżej wstrzymany, anulowanie, limity czasu na dokument, odzyskiwanie przerwanego OCR, `ocr_applied` na część dla etykiety i rankingu wyszukiwania (ADR-034).
