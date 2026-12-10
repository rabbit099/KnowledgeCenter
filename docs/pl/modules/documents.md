# Moduł: documents

> Dotyczy: v0.5.1 · Ostatnia aktualizacja: 2026-12-10

## Zakres

Jest właścicielem dokumentów, ich wersji, kategorii i cyklu życia (szkic → opublikowany → zarchiwizowany), przechowywania plików oryginalnych i pochodnych, pobierania oraz reguły widoczności dokumentów. Walidacja uploadu należy tutaj; wyciąganie tekstu nie (zobacz [ingestion](ingestion.md)).

## Zależności

Nie wymaga żadnego innego modułu. Wymagany przez [ingestion](ingestion.md) i [search](search.md).

## Uprawnienia

`documents.read`, `documents.upload`, `documents.publish`, `documents.publish_any`, `documents.read_drafts`, `documents.edit_any`, `documents.delete`, `categories.manage`. Znaczenie każdego kodu: [auth-and-permissions.md](../auth-and-permissions.md).

## Tabele

`doc_categories`, `doc_document_categories`, `doc_documents`, `doc_versions` (w tym `processing_status` i metadane przetwarzania), `doc_email_metadata`. Zobacz [data-model.md](../data-model.md).

## Zdarzenia

- Publikuje `document.version.uploaded` (`document_id`, `version_id`) po zapisaniu nowej wersji.
- Publikuje `document.published` (`document_id`, `version_id`) po publikacji dokumentu albo wybranej wersji (Faza 3; Faza 5 także dla `publish_version`, po zatwierdzeniu transakcji). Wyszukiwanie subskrybuje, żeby ponownie zaindeksować dokument (ADR-036); samą widoczność nadal czyta na bieżąco, więc cofnięcie publikacji, archiwizacja i przywrócenie nie wymagają reindeksu.
- Publikuje `document.metadata.changed` (`document_id`) po edycji tytułu albo opisu (Faza 5, po zatwierdzeniu transakcji). Wyszukiwanie subskrybuje.
- Publikuje `document.version.deleted` (`document_id`, `version_id`) po trwałym usunięciu wersji (Faza 5 etap C, po zatwierdzeniu transakcji; wiersze wersji już nie istnieją). Wyszukiwanie subskrybuje, żeby ponownie zaindeksować pozostałe wersje. Usunięcie całego dokumentu niczego nie publikuje (jego wiersze indeksu znikają kaskadowo).
- Niczego nie subskrybuje.

## Interfejs publiczny

`modules/documents/services/api.py`, jedyna część, którą mogą importować inne moduły. Zaimplementowane (Faza 2, etap A; Faza 3): `visibility_clause(user)` (warunek SQL do każdego zapytania, `visibility.py`: własne dokumenty we wszystkich stanach dla właściciela, szkice dla `documents.read_drafts`, opublikowane dla `documents.read`, zarchiwizowane dla `documents.edit_any`), `can_see_authors(user)` (kto widzi autorów cudzych dokumentów, ADR-030), `list_documents(..., owner_id=)` (filtr autora dla nich), `Document.current_version_id()` (opublikowana wersja dokumentów opublikowanych i zarchiwizowanych, najnowsza wersja szkiców), stałe stanów `STATUS_DRAFT`, `STATUS_PUBLISHED`, `STATUS_ARCHIVED`, `get_visible_document`, `versions_of`, `list_documents`, `visible_duplicates` (tylko dokumenty widoczne dla użytkownika). Dla `ingestion` (etap B): `claim`, `finish`, `fail`, `retry_later`, `reset_for_reprocess`, `recover_stuck`, `ids_with_status` (status przetwarzania, każde przejście pod blokadą wiersza i tylko dla próby, która przejęła wersję, zobacz `processing.py`), `save_email_metadata`, `apply_subject_title` (temat maila jako domyślny tytuł), `email_metadata_of`, `get_visible_version`, `can_reprocess(user, document)`, `original_path(storage_dir, key)` oraz kontrole z wgrywania `sanitize_filename` i `detect_kind` (używane też dla załączników maili). Plików pochodnych nie ma: OCR zachowuje tylko tekst (ADR-031).

Faza 4 etap B: stan OCR wersji (`doc_versions.ocr_status`, `documents_0005`) i jego przejścia `request_ocr`, `claim_ocr` (najmniej zeskanowanych stron najpierw, `SKIP LOCKED`), `finish_ocr`, `fail_ocr`, `cancel_ocr`, `ocr_still_running`, `recover_ocr`, `ocr_candidates`, `set_ocr_pages`; `finish` przyjmuje decyzję przebiegu tekstowego (`ocr_status`, `ocr_pages`). `ocr_override` (`documents_0006`): ustawiane przez `request_ocr(..., override=True)` (`baza-wiedzy ocr <ID> --ignore-page-limit`), czyszczone po zakończeniu próby. Wgrywanie kilku plików: `batches.py` (ADR-032; JSON w `/data/storage/.batches/`, usuwany po `UPLOAD_BATCH_HOURS` przy następnym wgrywaniu i przez `storage-cleanup`); możliwy duplikat czeka na „Wgraj mimo to” / „Pomiń”.

Faza 5 etap A (ADR-036): `versions.py` (nowe wersje, tytuł i opis, kto widzi historię), `can_edit(user, document)` (nowa wersja, tytuł, opis; także za `can_reprocess`), `get_visible_version` odmawia czytelnikom wersji spoza historii (tylko opublikowana), `indexable_version_ids()` (SQL: najnowsza i opublikowana wersja każdego dokumentu, liczone w instrukcji, która go używa), `indexable_versions(db)` (z `metadata_changed_at`, dla `search-check`), `indexable_versions_of(db, document_id)` oraz `IndexMetadata.indexable`. `ocr_candidates` zwraca tylko wersje indeksowalne.

## Punkty rozszerzeń

Magazyn plików: pliki oryginalne i pochodne są dostępne przez interfejs magazynu (najpierw dysk lokalny), więc można dodać inny backend bez zmian u wywołujących.

## Status

Faza 2, etap A: tabele `doc_documents`, `doc_versions`, `doc_email_metadata` (`documents_0002`); magazyn plików na wolumenie `storage`; wgrywanie z rozpoznawaniem typu po zawartości (ADR-021), limitem rozmiaru, oczyszczonymi nazwami plików i SHA-256; szkice z widocznością w SQL; strony „Moje dokumenty” (`/documents`, uprawnienie `documents.upload` albo `documents.read_drafts`), „Wgraj dokument” i strona dokumentu; ostrzeżenie o duplikacie; audyt `document.upload`; polecenie `baza-wiedzy storage-cleanup`. Etap B: przejścia statusu przetwarzania i metadane maila dla `ingestion`; strona dokumentu wczytuje wyodrębnione części z `ingestion`, gdy ten moduł jest włączony. Faza 3, etap A (ADR-025): akcje cyklu życia na stronie dokumentu — Publikuj, Cofnij publikację, Archiwizuj, Przywróć (`lifecycle.py`, `POST /documents/<id>/lifecycle`, audyt `document.publish|unpublish|archive|restore`), kolumny `published_at`, `published_by`, `archived_at` i warunek „opublikowany wymaga opublikowanej wersji” (`documents_0004`), właściciel widzi swoje dokumenty we wszystkich stanach, kolumna stanu w „Moich dokumentach”, ostrzeżenie, gdy treści nie można (w pełni) wyszukać; pobieranie oryginału (`download.py`, `GET /documents/<id>/download`, audyt `document.download`); `documents.publish_any` i `documents.edit_any` wymagają w roli `documents.read_drafts`. Wersje użytkownika, kategorie, obsługa duplikatów i podgląd w Fazie 5.

Faza 5 etap A (ADR-036): „Wgraj nową wersję” (`POST /documents/<id>/versions`, jeden plik i opcjonalna notatka, `documents_0007`), historia wersji z „Pobierz” (`GET /documents/<id>/versions/<vid>/download`) i „Opublikuj tę wersję” (akcja cyklu życia `publish_version` albo `publish` z wybraną wersją dla szkicu), przywrócenie starszej wersji przez jej ponowną publikację, tytuł i opis (`POST /documents/<id>/metadata`), czytelnicy widzą numer i datę publikacji opublikowanej wersji, znacznik „nowsza wersja czeka na publikację” w „Moich dokumentach”. Kategorie, obsługa duplikatów, trwałe usuwanie i podgląd: kolejne etapy Fazy 5.

Faza 5 etap D (ADR-039): podgląd stron wersji PDF (`previews.py`, `documents_0010`): strona podglądu `GET /documents/<id>/versions/<vid>/preview` (audyt `document.preview` raz na otwarcie) i obrazy stron `…/preview/<n>` (WebP, reguła pobrania, prywatne nagłówki), stan wersji (`preview_status`, „pending” przy wgraniu, gdy `PREVIEW_AUTO`), pliki w `derived/` (`LocalStorage.derived_dir`, `install_preview`; usuwane razem z oryginałem). Interfejs publiczny: `previews` (`claim`, `fail`, `request`, `missing`, `pending`) i `finish_preview` (instaluje strony pod blokadą wersji) dla renderera w `ingestion`.

Faza 5 etap C (ADR-038): trwałe usuwanie (`deletion.py`, `documents_0009`): `GET|POST /documents/<id>/delete` i `GET|POST /documents/<id>/versions/<vid>/delete` (`documents.delete`; potwierdzenie numerem wersji albo początkiem identyfikatora, powód `duplicate` albo `erasure`, działa bez JavaScriptu), pliki usuwane po zatwierdzeniu z nagrobkami w `doc_file_deletions` i ponawiane przez `storage-cleanup`, które usuwa też osierocone oryginały (z hamulcem); `last_version_no` sprawia, że numery nie są nadawane ponownie. Raport duplikatów (`duplicates.py`, `/admin/duplicates`, `documents.edit_any`; pozycja menu administracji „Duplikaty”): grupy według SHA-256 najnowszej wersji w zakresie widoczności oglądającego, „zostaw zaznaczony, pozostałe zarchiwizuj” przez cykl życia. Interfejs publiczny: `version_exists` (worker porzuca wynik usuniętej wersji). Audyt `document.delete`, `document.version_delete`.

Faza 5 etap B (ADR-037): płaskie kategorie (`categories.py`, `documents_0008`): strona administracyjna „Kategorie” (`admin_routes.py`, `/admin/categories`, `categories.manage`; pozycja menu administracji z manifestu), przypisywanie na stronie dokumentu w formularzu metadanych (`can_edit`), etykiety na stronie dokumentu, polecenie `baza-wiedzy categories list | assign`. Interfejs publiczny: `all_categories`, `categories_of(identyfikatory dokumentów)` (wywołujący sprawdził widoczność), `category_links()` (SQL dla fasety wyszukiwania), `sorted_categories`, `NO_CATEGORY`; `ScopeFilters.categories` / `uncategorised` filtrują `search_scope` przez `EXISTS`. Audyt `category.create|rename|delete`, `document.categories_change`.
