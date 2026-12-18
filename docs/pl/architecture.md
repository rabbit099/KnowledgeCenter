# Architektura

> Dotyczy: v0.7.0 · Ostatnia aktualizacja: 2026-12-17

## Przegląd

Aplikacja renderowana po stronie serwera. Przeglądarka rozmawia wyłącznie z reverse proxy. Ciężka praca odbywa się w osobnych workerach, dzięki czemu upload wraca natychmiast: wyciąganie tekstu w `worker`, OCR zeskanowanych stron w `ocr-worker` (ADR-033).

```
Przeglądarka ──HTTPS──► Caddy ──► app (FastAPI + Jinja2 + HTMX)
                                   │        │
                                   │        └──► Redis ─┬─ kolejka ingestion ──► worker (Dramatiq)
                                   │                    │                          pypdfium2, LibreOffice, extract-msg
                                   │                    └─ kolejka ocr ────────► ocr-worker (Dramatiq)
                                   │                                               OCRmyPDF + Tesseract
                                   ▼
                               PostgreSQL ◄── worker, ocr-worker (tekst, stan, outbox)
                          (dane + indeks pełnotekstowy)

                 Wspólny wolumen: /data/storage (pliki oryginalne; app, worker, ocr-worker)
                 App ──LDAPS──► Active Directory
```

## Usługi (Docker Compose)

| Usługa | Obraz | Rola | Port wystawiony |
|---|---|---|---|
| `proxy` | `baza-wiedzy-proxy` (Caddy, z `docker/caddy`) | Terminacja TLS, reverse proxy, limit rozmiaru żądania; działa bez roota na portach 8080/8443 wewnątrz kontenera | 80, 443 |
| `app` | `baza-wiedzy-app` | Interfejs WWW, API, uprawnienia, zapytania wyszukiwania | wewnętrzny |
| `worker` | `baza-wiedzy-worker` | Wyciąganie tekstu (kolejka `ingestion`; LibreOffice i pdfium w procesach potomnych), odświeżanie indeksu (kolejka `search`, ADR-036), podglądy stron (kolejka `preview`, ADR-039); nigdy nie uruchamia OCR | brak |
| `ocr-worker` | `baza-wiedzy-worker` | OCR zeskanowanych stron (kolejka `ocr`, jeden dokument naraz, własne limity pamięci i CPU; ADR-033) | brak |
| `db` | `baza-wiedzy-db` | PostgreSQL 16 + słownik Hunspell dla polskiego | brak |
| `redis` | `redis` 8.10 | Tylko kolejka zadań (bez danych biznesowych); włączony plik append-only, więc zadania w kolejce przetrwają restart; wymagane hasło | brak |
| `clamav` | `clamav` | Opcjonalne skanowanie antywirusowe, profil compose `antivirus`, domyślnie wyłączone | brak |

Sieci (ADR-024):

| Sieć | Członkowie | Internet |
|---|---|---|
| `default` (`DOCKER_SUBNET`, domyślnie `172.30.70.0/24`; proxy pod `PROXY_IP`) | `proxy`, `app` (`clamav` z profilem `antivirus`, do aktualizacji sygnatur) | tak: ruch przychodzący tylko przez porty wystawione przez proxy; wychodzący dla `app` (Active Directory przez LDAPS) |
| `backend` (`internal: true`, `BACKEND_SUBNET`, domyślnie `172.30.72.0/24`) | `app`, `worker`, `ocr-worker`, `db`, `redis` (`clamav`) | brak: Docker nie tworzy bramy; publiczne nazwy nawet się nie rozwiązują |

Worker, który parsuje niezaufane pliki kodem natywnym, sięga tylko do bazy, Redisa i aplikacji; proxy jest jedynym punktem wejścia. Sprawdza to `make smoke`: z workera i z `ocr-worker` odpowiadają `db` i `redis`, a `1.1.1.1:443`, `8.8.8.8:53` i nazwa `example.com` nie.

Licencja Redisa: Redis 8 jest dostępny m.in. na AGPLv3, co jest akceptowalne przy użyciu wewnętrznym bez modyfikacji. Gdyby to kiedyś budziło wątpliwości, zamiennikiem 1:1 jest [Valkey](https://valkey.io) (BSD-3-Clause): zmień obraz `redis` na `valkey/valkey` z przypiętym tagiem; nic więcej się nie zmienia.

`app`, `worker` i `ocr-worker` mają wspólny kod Pythona i modele bazy; różnią się zawartością obrazu (obraz workera ma Tesseract i LibreOffice; `ocr-worker` używa tego samego obrazu) oraz poleceniem startowym (`--queues ingestion search preview` / `--queues ocr`).

Na hoście, poza kontenerami, na projekcie Compose działają skrypty operacyjne ze `scripts/`: `backup.sh`, `restore.sh`, `update.sh`, `rollback.sh` (jedna blokada operacji na projekt, ADR-041 do ADR-043) oraz timery systemd z `install_schedule.sh` dla nocnej kopii, sprzątania magazynu, metryk dla Zabbixa i opcjonalnego testu odtwarzania (ADR-044; deployment-operations.md, Harmonogram i rotacja logów).

## Struktura modularna

Aplikacja to modularny monolit: jedna baza kodu i jeden obraz na rolę (`app`, `worker`), złożone z zawsze włączonego **rdzenia** i opcjonalnych **modułów**. Moduły wybiera się zmienną `ENABLED_MODULES` w `.env`; `app`, `worker` i `ocr-worker` muszą mieć tę samą wartość.

| Część | Wymaga | Jest właścicielem tabel | Publikuje zdarzenia | Subskrybuje |
|---|---|---|---|---|
| rdzeń | nic | `users`, `roles`, `sessions`, `audit_log`, `app_settings` | nic | nic |
| `documents` | nic | `doc_*` | `document.version.uploaded`, `document.published` | nic |
| `ingestion` | `documents` | `ing_*` (wyciągnięty tekst, adnotacje, outbox) | `document.version.extracted` (outbox, tylko identyfikatory) | `document.version.uploaded` |
| `search` | `documents`, `ingestion` (ADR-020) | `srch_*` | nic | `document.version.extracted` |

Zasady (egzekwowane w CI przez import-linter, zobacz ADR-014):
- Moduł nigdy nie importuje wnętrza innego modułu. Może importować `baza_wiedzy.core` oraz `services/api.py` modułu, którego wymaga. Wszystko inne idzie przez zdarzenia.
- Zdarzenia są synchroniczne i działają w obrębie procesu: handler wykonuje się w procesie, który publikuje zdarzenie. Dlatego `worker` ładuje także `search` i indeksuje wyciągnięty tekst wewnątrz workera; w `app` handler `ingestion` tylko kolejkuje zadanie. Magistrala niczego nie utrwala: `document.version.extracted` idzie przez outbox modułu ingestion (`ing_outbox`, zapisywany w tej samej transakcji co części, dostarczany co najmniej raz), a ładunki niosą tylko identyfikatory (ADR-020).
- Przy starcie rejestr sprawdza `requires` i zatrzymuje się z czytelnym komunikatem, gdy wymagany moduł nie jest włączony.
- Uprawnienia, pozycje menu, routery, zadania w tle, polecenia CLI i gałęzie migracji są zbierane z manifestów modułów (`module.py`). `MenuItem` ma `section` (`main` albo `admin`, nawigacja panelu admina), uprawnienie, które go pokazuje, oraz `available` (false, dopóki jego strony nie istnieją); etykiety i opisy uprawnień są oznaczone `N_()`, żeby `make messages` wyciągnęło je do tłumaczenia.
- Nie ma wtyczek spoza repozytorium.

Dokumentacja poszczególnych modułów: [documents](modules/documents.md), [ingestion](modules/ingestion.md), [search](modules/search.md).

## Stack technologiczny

Obowiązująca tabela jest w `CLAUDE.md`, sekcja 3. W skrócie: Python 3.12, FastAPI, Jinja2 + HTMX, SQLAlchemy 2 (sync) + psycopg 3, Alembic, wyszukiwanie pełnotekstowe PostgreSQL z `pg_trgm` i `unaccent`, Dramatiq + Redis, pypdfium2, OCRmyPDF + Tesseract, ldap3, Caddy.

## Główne przepływy

### Upload
1. Użytkownik z uprawnieniem `documents.upload` wysyła jeden lub więcej plików (jeden formularz, najwyżej `UPLOAD_MAX_FILES`; każdy plik jest obsługiwany osobno, plik identyczny z widocznym dokumentem czeka na decyzję użytkownika, ADR-032).
2. `app` waliduje go (rozmiar, typ według zawartości), zapisuje pod kluczem UUID, tworzy wiersze `doc_documents` i `doc_versions` ze statusem `processing_status = pending`, publikuje zdarzenie `document.version.uploaded` (moduł `ingestion` kolejkuje `process_version(version_id)`) i zapisuje wpis audytowy.
3. Przeglądarka odpytuje o status wersji (HTMX) i pokazuje postęp.
4. `worker` wyciąga tekst (zeskanowane strony są oznaczane i, do `OCR_AUTO_MAX_PAGES`, kolejkowane dla `ocr-worker`, który je rozpoznaje i tak samo zapisuje części ponownie; ADR-033), wykrywa język, zapisuje części w `ing_parts`, ustawia status `done` lub `failed` przez `documents.services.api` i zapisuje `document.version.extracted` w outboxie, wszystko w jednej transakcji; potem dostarcza zdarzenie: moduł `search` kopiuje części do `srch_parts` przez `ingestion.services.api` (worker potrzebuje do tego dwóch połączeń z bazą na proces, zobacz deployment-operations.md). Błędy przejściowe są ponawiane z opóźnieniem; start workera odzyskuje zawieszone i oczekujące wersje. Szczegóły: [ingestion-and-ocr.md](ingestion-and-ocr.md).

### Publikacja
Użytkownik z `documents.publish` (własne dokumenty) lub `documents.publish_any` publikuje wersję: ustawiane jest `doc_documents.published_version_id`, a status zmienia się na `published`. Dopiero wtedy czytelnicy widzą dokument i mogą go znaleźć.

### Wyszukiwanie
Użytkownik wpisuje frazę; `app` buduje zapytania dla każdej konfiguracji wyszukiwania, stosuje reguły widoczności wewnątrz SQL, szereguje wyniki, a fragmenty (snippety) dodaje tylko dla widocznej strony wyników. Szczegóły: [search.md](search.md).

### Logowanie
Active Directory przez LDAPS (konto serwisowe znajduje użytkownika, potem bind z jego własnymi poświadczeniami weryfikuje hasło), grupy mapują się na role. Na wypadek awarii istnieje lokalny administrator awaryjny. Szczegóły: [auth-and-permissions.md](auth-and-permissions.md).

## Przechowywanie plików

```
/data/storage/originals/<aa>/<bb>/<klucz>  plik oryginalny (niezmienny, tylko do odczytu, klucz = losowy UUID)
/data/storage/derived/<aa>/<bb>/<klucz>/   podgląd stron wersji PDF (page-NNNN.webp, ADR-039)
/data/storage/.incoming/<uuid>.part        wgrywanie w toku (ten sam wolumen, potem atomowa zmiana nazwy)
/data/storage/.batches/<id>.json, <id>/    wynik wgrywania wielu plików, możliwe duplikaty
                                           czekające na decyzję (UPLOAD_BATCH_HOURS, ADR-032)
/data/storage/.work/<próba>/               katalog tymczasowy jednej próby przetwarzania lub OCR
                                           (usuwany potem, pozostałości przy starcie workera)
```

`<aa>/<bb>` to pierwsze znaki klucza, żeby nie tworzyć ogromnych katalogów. Nazwa pliku użytkownika nigdy nie jest częścią ścieżki. `.incoming/` leży na tym samym wolumenie co `originals/`, więc ostatnie przeniesienie to atomowa zmiana nazwy; pliki starsze niż godzina to pozostałości przerwanych wgrań i są usuwane (przy każdym wgraniu i poleceniem `baza-wiedzy storage-cleanup`, które usuwa też wygasłe `.batches/`). Plików pochodnych nie ma: OCR zapisuje w bazie tylko rozpoznany tekst (ADR-031), „Pobierz oryginał” zawsze zwraca wgrany plik. Magazyn plików należy do modułu `documents` (`modules/documents/storage.py`).

## Zasady przekrojowe

- Widoczność jest wymuszana w SQL. Sprawdzanie uprawnień jest w serwisach i zależnościach.
- Kod wyszukiwania jest izolowany za interfejsem `SearchBackend`.
- Moduły rozmawiają ze sobą wyłącznie przez `services/api.py` i zdarzenia.
- Konfiguracja wyłącznie przez zmienne środowiskowe.
- Teksty interfejsu: identyfikatory komunikatów są po angielsku i opakowane w `_()` w szablonach i kodzie; katalog polski to `src/baza_wiedzy/core/web/locale/pl/LC_MESSAGES/messages.po`. Jest kompilowany w pamięci przy starcie (bez plików `.mo` w repozytorium i obrazie). Po zmianie tekstów uruchom `make messages` i przetłumacz nowe pozycje `msgstr`; test jednostkowy nie przejdzie, dopóki jakikolwiek tekst jest nieprzetłumaczony. `APP_NAME` pochodzi z konfiguracji i nigdy nie jest wpisany na sztywno.
- Pliki statyczne (CSS, HTMX) serwuje `app` z `src/baza_wiedzy/core/web/static/`; nic nie jest ładowane z CDN. HTMX 2.0.11 jest dołączony w `static/vendor/` razem z licencją (0BSD). Szablony linkują tylko do ścieżek, nigdy do adresów bezwzględnych.
- Zadania w tle: Dramatiq na Redisie. Actory są deklarowane w module i wymienione w jego manifeście (`tasks`); przy starcie `baza_wiedzy.worker` wiąże actory włączonych modułów z brokerem. Każdy proces workera co 15 s zapisuje w Redisie klucz heartbeatu (wygasa po 60 s), którego wartość wymienia obsługiwane kolejki; `/ready` sprawdza, czy jest taki dla kolejki `ingestion` (`worker`) i dla `ocr` (`ocr-worker`), a healthcheck Dockera każdego kontenera workera sprawdza własny (`python -m baza_wiedzy.core.queue`). Zadanie testowe: `core.ping` (`baza-wiedzy worker-ping`).
- Logi: linie JSON (`baza_wiedzy.core.logs`) na stdout (`app`) i stderr (procesy workera), zbierane przez Dockera z rotacją; poziom z `LOG_LEVEL`.
- Zdrowie: `/health` (proces żyje), `/ready` (baza, Redis, heartbeaty `worker` i `ocr-worker`, wersja schematu).
