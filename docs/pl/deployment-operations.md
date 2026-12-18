# Wdrożenie i utrzymanie

> Dotyczy: v0.7.0 · Ostatnia aktualizacja: 2026-12-18

Wszystko, czego potrzebuje operator: instalacja, konfiguracja, aktualizacje, rollback, backup, odtwarzanie, monitoring.

## Wymagania

- Serwer z Linuksem (Ubuntu 24.04 LTS testowane w CI) z Docker Engine 29+ (magazyn obrazów containerd) i wtyczką Docker Compose; na hoście `git`, `age`, `flock` (util-linux), `curl`, `logrotate` i systemd dla timerów. Krok po kroku: [installation.md](installation.md).
- Dostęp do `ghcr.io` (albo procedura offline opisana niżej).
- Nazwa DNS aplikacji i certyfikat TLS (wewnętrzne CA lub Let's Encrypt — do ustalenia).
- Osiągalność kontrolera domeny przez LDAPS (port 636) i konto serwisowe do odczytu LDAP.
- Zalecany rozmiar: 4 vCPU i 8 GB pamięci; pod niego dobrane są wartości domyślne ([Budżet pamięci i rdzeni](#budżet-pamięci-i-rdzeni-8-gb--4-vcpu)). Najwięcej zużywa OCR: przy mniejszej liczbie rdzeni obniż `OCR_CPUS` i `OCR_JOBS`.
- Miejsce na dysku na dokumenty (oryginały + kopie pochodne + baza). Na start zaplanuj 3× rozmiar wgrywanych plików; kopie potrzebują własnego miejsca (`BACKUP_DIR`, Backup), opcjonalny test odtwarzania na czas trwania dwa razy tyle, ile zajmuje kopia, w katalogu Dockera. Podgląd stron plików PDF (ADR-039) dokłada około 110 KB na stronę tekstową i 200 KB na stronę skanu (najwyżej 30 stron na wersję), średnio około 0,6 MB na wersję PDF: zaplanuj 0,6 GB na 1000 wersji PDF (`make perf-preview`; ADR-039).

## Układ na serwerze

```
/srv/baza-wiedzy/       # checkout git tagu vX.Y.Z (serwer offline: pliki wydania z paczki)
├── docker-compose.yml
├── .env                 # konfiguracja i sekrety (chmod 600)
├── scripts/             # update.sh, rollback.sh, backup.sh, restore.sh (lib/ops.sh: wspólna blokada)
├── secrets/tls/         # cert.pem i key.pem, tylko przy TLS_MODE=files
├── secrets/ldap/        # ca.pem i bind_password dla Active Directory (właściciel 10001, tryb 400)
└── logs/                # update.log, backup.log; update.previous i releases/<wersja>/ dla rollback.sh
```

Dane są w nazwanych wolumenach Dockera projektu Compose `baza-wiedzy`: `pgdata` (baza), `storage` (pliki wgrane i pochodne, zamontowany w `/data/storage` w `app`, `worker` i `ocr-worker`), `redis-data` (kolejka), `caddy-data` i `caddy-config` (certyfikaty, w tym wewnętrzne CA Caddy), `clamav-db` (tylko z profilem `antivirus`). Lista: `docker volume ls --filter name=baza-wiedzy`. `docker compose down` je zachowuje; `docker compose down -v` **usuwa wszystkie dane**.

## Konfiguracja

Wszystkie ustawienia to zmienne środowiskowe w `.env`; `.env.example` w repozytorium opisuje każdą zmienną i jest źródłem prawdy. Kluczowe zmienne:

| Zmienna | Znaczenie |
|---|---|
| `APP_NAME` | Wyświetlana nazwa (domyślnie „Baza Wiedzy”) |
| `APP_VERSION` | Tag obrazów projektu do uruchomienia, na przykład `0.1.0` (wymagany przez `docker-compose.yml`). Wybiera wyłącznie obrazy: aplikacja podaje własną wersję z zainstalowanego pakietu (`version` w `pyproject.toml`), widoczną w `/health`, `/ready` i w stopce strony |
| `LOG_LEVEL` | `DEBUG`, `INFO` (domyślnie), `WARNING`, `ERROR`; logi to linie JSON (zob. Monitoring) |
| `ENABLED_MODULES` | Opcjonalne moduły do uruchomienia, oddzielone przecinkami (domyślnie `documents,ingestion,search`); rdzeń jest zawsze włączony |
| `PUBLIC_HOSTNAME` | Nazwa DNS używana przez Caddy |
| `TLS_MODE` | `internal`, `files` lub `acme` |
| `SECRET_KEY` | Podpisuje tokeny CSRF; co najmniej 32 znaki, inaczej aplikacja odmawia startu. Generowanie: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `SESSION_IDLE_MINUTES`, `SESSION_ABSOLUTE_HOURS` | Limit bezczynności sesji (120) i bezwzględny czas życia (12) |
| `LOGIN_WINDOW_MINUTES`, `LOGIN_LOCKOUT_MINUTES`, `LOGIN_MAX_FAILURES_ACCOUNT`, `LOGIN_MAX_FAILURES_ACCOUNT_IP`, `LOGIN_MAX_FAILURES_IP` | Limity nieudanych logowań ([auth-and-permissions.md](auth-and-permissions.md)) |
| `DOCKER_SUBNET`, `PROXY_IP` | Stała sieć Dockera stosu (domyślnie `172.30.70.0/24`) i adres proxy w niej (`172.30.70.10`); aplikacja ufa `X-Forwarded-For` tylko od `PROXY_IP` |
| `HTTP_PORT`, `HTTPS_PORT` | Porty hosta dla proxy (domyślnie 80, 443) |
| `IMAGE_PREFIX` | Rejestr i prefiks nazw obrazów, na przykład `ghcr.io/rabbit099/baza-wiedzy` |
| `BACKEND_SUBNET` | Wewnętrzna sieć `app`, `worker`, `ocr-worker`, `db`, `redis` bez dostępu do internetu (domyślnie `172.30.72.0/24`; zmień, jeśli koliduje z siecią firmy, ADR-024) |
| `ACME_EMAIL`, `MAX_REQUEST_MB` | Kontakt dla Let's Encrypt (`TLS_MODE=acme`); największe ciało żądania przyjmowane przez proxy w MiB, tak jak limity aplikacji (domyślnie 501, trzymaj `UPLOAD_MAX_TOTAL_MB` + 1; żądanie zapowiadające więcej w `Content-Length` dostaje od razu stronę proxy „Za duże żądanie” (413), zanim trafi do aplikacji, ciało bez `Content-Length` po przekroczeniu limitu; mniejsza wartość obniża łączny limit aplikacji do `MAX_REQUEST_MB` − 1, wartość nie większa od `MAX_UPLOAD_MB` zatrzymuje aplikację przy starcie) |
| `MAX_UPLOAD_MB`, `STORAGE_DIR` | Największy wgrywany plik (domyślnie 50 MB); ścieżka wolumenu plików w kontenerach (domyślnie `/data/storage`) |
| `UPLOAD_MAX_FILES`, `UPLOAD_MAX_TOTAL_MB`, `UPLOAD_BATCH_HOURS` | Pliki w jednym formularzu (50), ich łączny rozmiar (500 MB; kontener app potrzebuje tyle wolnego miejsca tymczasowego), godziny oczekiwania możliwego duplikatu na decyzję (24) |
| `INGEST_MAX_ATTEMPTS`, `INGEST_RETRY_MIN_SECONDS`, `INGEST_RETRY_MAX_SECONDS`, `INGEST_TIME_LIMIT_SECONDS`, `INGEST_STALE_MINUTES` | Przetwarzanie w workerze: liczba prób przy błędach przejściowych (3), opóźnienie między nimi (30 s, podwajane do 600 s), limit czasu jednej próby (900 s), wiek, po którym wersja wciąż „przetwarzana” uchodzi za przerwaną (30 min, trzymaj powyżej limitu czasu) |
| `INGEST_MAX_DEPTH`, `INGEST_MAX_PARTS`, `INGEST_MAX_TEXT_MB`, `LANGUAGE_MIN_LETTERS` | Limity ekstrakcji na plik: głębokość załączników maila (3), liczba części (2000), tekst (50 MB); liczba liter potrzebna do wykrycia języka (40) |
| `OUTBOX_RETENTION_DAYS`, `SCAN_HOOK` | Liczba dni, przez które dostarczone zdarzenie zostaje w `ing_outbox` (7); krok skanowania antywirusowego przed ekstrakcją (`none`, na razie jedyna wartość) |
| `POSTGRES_PASSWORD` | Hasło superużytkownika PostgreSQL; używane tylko wewnątrz kontenera `db` |
| `APP_DB_USER` / `APP_DB_PASSWORD` / `APP_DB_NAME` | Zwykły użytkownik (nie superużytkownik), właściciel bazy aplikacji; używają go aplikacja i migracje. `DATABASE_URL` jest z nich składany w `docker-compose.yml` |
| `POSTGRES_MAX_CONNECTIONS`, `POSTGRES_SHARED_BUFFERS` | Jawny limit połączeń i bufory współdzielone (zob. niżej) |
| `DB_MEMORY_LIMIT`, `APP_MEMORY_LIMIT`, `WORKER_MEMORY_LIMIT`, `REDIS_MEMORY_LIMIT`, `CLAMAV_MEMORY_LIMIT` | Limity pamięci kontenerów |
| `WORKER_PROCESSES` | Liczba procesów workera (domyślnie 2; każdy ma jeden wątek i jedno połączenie z bazą; nie więcej niż rdzeni CPU). Pamięć zmierzona przy 2 procesach: 173 MiB w spoczynku, poniżej 0,5 GB pod obciążeniem; trzymaj `WORKER_MEMORY_LIMIT` (domyślnie 2g) na co najmniej 1,4 GB + 0,6 GB na proces ([ingestion-and-ocr.md](ingestion-and-ocr.md#kod-natywny-w-procesach-potomnych)) |
| `OCR_MEMORY_LIMIT`, `OCR_CPUS` | Limity pamięci (domyślnie 2g) i CPU (domyślnie 2) usługi `ocr-worker` (jeden dokument OCR naraz, w środku `OCR_JOBS` procesów Tesseracta). Rdzenie serwera ≈ `WORKER_PROCESSES` + `OCR_CPUS` to dobry punkt wyjścia |
| `INGEST_MAX_PAGES`, `OCR_MIN_CHARS`, `INGEST_CHILD_MEMORY_MB`, `INGEST_CHILD_TIMEOUT_SECONDS`, `LIBREOFFICE_MEMORY_MB`, `LIBREOFFICE_TIMEOUT_SECONDS` | Limit stron PDF (2000) i próg stron „wymaga OCR” (25 znaków); limity pamięci i czasu procesu potomnego PDF (1024 MB, 300 s) i LibreOffice (1024 MB, 120 s) |
| `OCR_ENABLED`, `OCR_LANGUAGES`, `OCR_AUTO_MAX_PAGES`, `OCR_MAX_PAGES`, `OCR_TIMEOUT_SECONDS`, `OCR_PAGE_TIMEOUT_SECONDS`, `OCR_JOBS`, `OCR_MEMORY_MB`, `OCR_MAX_IMAGE_MPIXELS`, `OCR_ROTATE_THRESHOLD` | OCR zeskanowanych stron (true, `pol+eng`, automatycznie do 30 zeskanowanych stron, najwyżej 200, 1800 s na dokument, 120 s na stronę, 2 procesy Tesseracta, po 2048 MB, 200 megapikseli, pewność obrotu 5); zobacz ingestion-and-ocr.md |
| `PREVIEW_AUTO`, `PREVIEW_MAX_PAGES`, `PREVIEW_TIMEOUT_SECONDS`, `PREVIEW_MEMORY_MB` | Podgląd stron plików PDF (ADR-039): automatyczne renderowanie każdej wgranej wersji PDF (true), liczba stron na wersję (30), czas na cały plik (120 s) i pamięć procesu renderującego (1024 MB); zobacz ingestion-and-ocr.md. Po późniejszym włączeniu `PREVIEW_AUTO`: uruchom `baza-wiedzy previews --missing` |
| `REDIS_PASSWORD` | Hasło wymagane przez Redis (`requirepass`); tylko znaki bezpieczne w URL. `REDIS_URL` jest z niego składany w `docker-compose.yml` |
| `MAX_UPLOAD_MB` i inne limity | Zobacz [ingestion-and-ocr.md](ingestion-and-ocr.md) |
| `LDAP_*` | Logowanie przez Active Directory, domyślnie wyłączone (`LDAP_ENABLED=false`). `./secrets/ldap/` jest montowany tylko do odczytu w `/run/secrets/ldap/` w `app` dla certyfikatu CA i pliku z hasłem konta serwisowego. Szczegóły, normalizacja nazw i procedura testu na prawdziwym AD: [auth-and-permissions.md](auth-and-permissions.md#active-directory-ldap-przez-tls) |

`ENABLED_MODULES` musi mieć tę samą wartość dla `app`, `worker` i `ocr-worker` (wszystkie czytają ten sam `.env`). Przy starcie aplikacja sprawdza zależności modułów i odmawia uruchomienia z komunikatem w rodzaju `module 'search' requires 'documents', which is not enabled`. `baza-wiedzy migrate` stosuje migracje rdzenia i **wszystkich** modułów, niezależnie od `ENABLED_MODULES`: schemat jest zawsze kompletny, więc późniejsze włączenie modułu nie wymaga migracji, a `/ready` porównuje bazę ze wszystkimi głowami migracji. Wyłączenie modułu nie usuwa jego tabel ani danych.

Użytkownik bazy i uprawnienia: aplikacja i `baza-wiedzy migrate` łączą się jako jeden użytkownik bazy, który **nie** jest superużytkownikiem, ale **jest właścicielem bazy aplikacji**. To wystarcza do wszystkiego, co robią migracje: `CREATE EXTENSION pg_trgm` i `CREATE EXTENSION unaccent` (oba rozszerzenia są „zaufane” od PostgreSQL 13, więc właściciel bazy może je utworzyć; pliki rozszerzeń są już w obrazie `db`) oraz `CREATE TEXT SEARCH DICTIONARY` / `CREATE TEXT SEARCH CONFIGURATION` (wymagają `CREATE` na schemacie `public`, które właściciel bazy ma od PostgreSQL 15). Jeśli bazę zakłada ktoś inny, nadaj: `GRANT CREATE ON DATABASE <baza> TO <użytkownik>; GRANT CREATE ON SCHEMA public TO <użytkownik>;`. `make test-db` tworzy obiekty wyszukiwania właśnie jako taki zwykły użytkownik, więc regresja wyjdzie w testach. Przy pierwszym starcie z pustym wolumenem `pgdata` obraz `db` tworzy tego użytkownika i bazę z `APP_DB_USER`, `APP_DB_PASSWORD` i `APP_DB_NAME` (`docker/db/initdb/10-app-role.sh`). Późniejsza zmiana tych zmiennych **nie** zmienia istniejącej bazy; hasło zmień przez `ALTER ROLE` jako `postgres` i jednocześnie zaktualizuj `.env`.

**Kolizje sieci:** stos używa stałej podsieci `DOCKER_SUBNET` (domyślnie `172.30.70.0/24`). Jeśli sieć firmowa albo trasa VPN używa tego samego zakresu, hosty z niej staną się nieosiągalne z serwera (ruch trafi do mostka Dockera), a `docker compose up` może zakończyć się błędem `Pool overlaps with other one on this address space`. Przed pierwszą instalacją sprawdź to z administratorem sieci i porównaj z `ip route` na serwerze. Aby zmienić, ustaw w `.env` zarówno `DOCKER_SUBNET`, jak i `PROXY_IP` (w nowej podsieci), potem `docker compose down && docker compose up -d` (sieć jest tworzona od nowa; wolumeny zostają).

### Połączenia z bazą i pamięć

Każde połączenie z PostgreSQL ładuje polski słownik przy pierwszym użyciu i trzyma go w pamięci: około 27–30 MB na połączenie (zmierzone w spike'u, zob. [search.md](search.md)). Dlatego limit połączeń jest ustawiony jawnie, a limit pamięci `db` z niego wynika:

- Budżet połączeń: app 5 + 5 nadmiarowych na proces aplikacji, worker 2 na proces workera (zadanie oraz indeksowanie wyszukiwania, które działa, gdy dostarczanie z outboxu trzyma swój wiersz; przy 1 indeksowanie czekałoby na połączenie, które się nie zwolni), `ocr-worker` 2 (jeden proces), plus kilka na migracje, backupy i ręczny `psql`. Przy 2 procesach app i 2 procesach workera: 2 × 10 + 2 × 2 + 2 + 6 = 32, więc domyślne `POSTGRES_MAX_CONNECTIONS=40` zostawia zapas.
- Pamięć: `DB_MEMORY_LIMIT` ≥ `POSTGRES_SHARED_BUFFERS` + `POSTGRES_MAX_CONNECTIONS` × 35 MB + 300 MB. Domyślnie: 256 MB + 40 × 35 MB + 300 MB ≈ 1,95 GB → `DB_MEMORY_LIMIT=2g`.
- Jeśli zwiększasz `POSTGRES_MAX_CONNECTIONS`, zwiększ `DB_MEMORY_LIMIT` o 35 MB na każde dodatkowe połączenie. Inaczej jądro może zabić PostgreSQL (`docker compose ps` pokazuje restartujący się `db`; `docker inspect baza-wiedzy-db-1 --format '{{.State.OOMKilled}}'` wypisuje `true`).
- Sprawdzenie aktualnych wartości: `docker compose exec db psql -U postgres -c 'SHOW max_connections' -c 'SELECT count(*) FROM pg_stat_activity'`.

### Budżet pamięci i rdzeni (8 GB / 4 vCPU)

Wartości domyślne dobrane do serwera z 8 GB pamięci i 4 vCPU. Kolumna pamięci to limit Dockera każdego kontenera (`*_MEMORY_LIMIT`), czyli najwięcej, ile może zająć; typowe zużycie jest dużo niższe i nie wszystkie usługi mają szczyt jednocześnie. `OCR_CPUS` to jedyny limit CPU: OCR nigdy nie zajmie więcej niż 2 rdzenie, więc aplikacji, bazie i zwykłemu przetwarzaniu zostają co najmniej 2.

| Usługa | Limit pamięci | Typowo | CPU | Od czego zależy |
|---|---|---|---|---|
| `db` | 2 GB (`DB_MEMORY_LIMIT`) | 0,5–1,2 GB | wspólne | `POSTGRES_SHARED_BUFFERS` 256 MB + `POSTGRES_MAX_CONNECTIONS` 40 × 35 MB (polski słownik na połączenie) + 300 MB |
| `app` | 1 GB (`APP_MEMORY_LIMIT`) | 0,2–0,4 GB | wspólne | 2 procesy Uvicorn; wgrywane pliki są buforowane na dysku, nie w pamięci: jeden formularz potrzebuje do `UPLOAD_MAX_TOTAL_MB` (500 MB) wolnego miejsca tymczasowego w kontenerze |
| `worker` | 2 GB (`WORKER_MEMORY_LIMIT`) | < 0,5 GB | wspólne, 2 procesy | `WORKER_PROCESSES` 2; w środku LibreOffice (jeden DOC naraz, `LIBREOFFICE_MEMORY_MB` 1 GB przestrzeni adresowej) i proces potomny PDF (`INGEST_CHILD_MEMORY_MB` 1 GB) |
| `ocr-worker` | 2 GB (`OCR_MEMORY_LIMIT`) | do około 0,5 GB w trakcie OCR (zmierzone: 468 MB przy 2 procesach Tesseracta, [ingestion-and-ocr.md](ingestion-and-ocr.md#ocr)) | najwyżej 2 (`OCR_CPUS`) | jeden dokument naraz, `OCR_JOBS` 2 procesy Tesseracta (`OCR_MEMORY_MB` 2 GB przestrzeni adresowej każdy: sufit pamięci wirtualnej, nie faktyczne zużycie) |
| `redis` | 256 MB (`REDIS_MEMORY_LIMIT`) | < 50 MB | wspólne | tylko kolejka zadań i heartbeaty |
| `proxy` | bez limitu | < 50 MB | wspólne | Caddy |
| **Suma limitów** | **7,25 GB** | około 2–3 GB | 4 vCPU | zostaje około 0,75 GB dla systemu i proxy |

Na serwerze z większą pamięcią podnieś najpierw `OCR_MEMORY_LIMIT` (duże skany), potem `DB_MEMORY_LIMIT` razem z `POSTGRES_MAX_CONNECTIONS`. Przy większej liczbie rdzeni podnieś razem `OCR_CPUS` i `OCR_JOBS` (jeden proces Tesseracta na rdzeń).

## Pierwsza instalacja

Pełny runbook, od pustej VM do monitorowanej instalacji z kopiami i przetestowanym odtwarzaniem, to [installation.md](installation.md) (każdy krok oznaczony: człowiek albo skrypt). W skrócie:

1. Ubuntu 24.04, Docker Engine 29+ (magazyn obrazów containerd), `git`, `age`, `logrotate`.
2. `git clone --branch vX.Y.Z` repozytorium do `/srv/baza-wiedzy` (offline: pliki wydania z paczki).
3. `docker login ghcr.io` tokenem wyłącznie z `read:packages` (pakiety GHCR są domyślnie prywatne; bez tego `docker compose pull` kończy się błędem `denied` albo `unauthorized`) albo `docker load` paczki offline.
4. `.env` z `.env.example` (`chmod 600`), nowe sekrety; pliki TLS; `docker compose pull && docker compose up -d`; `docker compose run --rm app baza-wiedzy migrate` (worker na to czeka i do tego czasu raz na minutę loguje `worker startup: waiting for database migrations (schema: not migrated); run baza-wiedzy migrate`; to samo dotyczy środowiska deweloperskiego: `make up`, a potem `make migrate`); `/ready` 5 × `ok`.
5. `docker compose exec app baza-wiedzy create-admin bw-admin` (konto awaryjne), AD (auth-and-permissions.md), pierwsza kopia i test odtwarzania, `sudo scripts/install_schedule.sh`, Zabbix.

## Wydania

- Wersjonowanie: SemVer. Tag Gita `vX.Y.Z` na `main` uruchamia `.github/workflows/release.yml`. Pierwsze wydanie: `v0.1.0` (2026-11-12).
- Przed otagowaniem: ustaw `version = "X.Y.Z"` w `pyproject.toml` (aplikacja czyta stamtąd swoją wersję), przenieś `[Unreleased]` w obu dziennikach zmian pod `## [X.Y.Z] - RRRR-MM-DD`, dodaj nową pustą sekcję `[Unreleased]`, zatwierdź, potem `git tag vX.Y.Z && git push origin vX.Y.Z`. Najpierw sprawdź lokalnie: `uv run python scripts/check_release.py vX.Y.Z` musi wypisać `Release vX.Y.Z matches pyproject.toml and both changelogs.`
- Workflow (1) odmawia wydania, jeśli otagowany commit nie należy do `main` (`git merge-base --is-ancestor`; taguj commit `main` po scaleniu PR wydania, a nie commit gałęzi roboczej), jeśli tag różni się od `pyproject.toml` albo jeśli dziennik zmian nie ma sekcji `## [X.Y.Z]`, (2) uruchamia pełne CI (łącznie z testem dymnym) oraz testy odtwarzania i aktualizacji (`make restore-test`, ADR-042; `make update-test`, ADR-043), (3) buduje i wypycha cztery obrazy dla `linux/amd64`: `ghcr.io/rabbit099/baza-wiedzy-app`, `-worker`, `-db`, `-proxy`, wszystkie z tagiem `X.Y.Z` (bez `latest`). Każdy obraz ma etykiety `org.opencontainers.image.version`, `.revision` (SHA commita), `.source` i `.created`. Podsumowanie przebiegu wypisuje każdy obraz z digestem; zapisz je w informacji o wydaniu.
- Co działa na serwerze: `docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' <obraz>`.
- Bezpieczeństwo workflow: akcje są przypięte do SHA commitów; domyślny token ma tylko odczyt (`contents: read`), wyłącznie zadanie publikacji w `release.yml` dostaje `packages: write`; CI nie używa sekretów, więc pull requesty z forków nie mają czego wykraść.

CI (`.github/workflows/ci.yml`, przy pushu na `main` i przy pull requestach) uruchamia trzy zadania: `quality` (`make lint`: ruff, mypy, import-linter; `make test`; `make docs-check`), `integration` (`make test-db`: PostgreSQL z obrazu projektu i Redis) oraz `images` (`make smoke`: buduje cztery obrazy dla `linux/amd64`, uruchamia `docker-compose.yml`, migruje, wymaga, żeby `/ready` zwrócił 5 × `ok`, potem tworzy admina awaryjnego i sprawdza przez proxy: złe hasło 401, logowanie, panel admina i dziennik audytu 200, wylogowanie; oraz wykonuje, weryfikuje i celowo psuje kopię swoich syntetycznych danych, ADR-041). `quality` i `images` najpierw instalują `age` z pakietu Ubuntu; `make test` uruchamia testy skryptu kopii w `tests/ops` (pomijane bez `age`). Test odtwarzania i równolegle test aktualizacji (`.github/workflows/restore-test.yml`; także przy zmianach `.env.example` i migracji) działają przy pushu na `main` i pull requestach zmieniających `scripts/`, `docker/`, `docker-compose*.yml` lub `tests/ops/` oraz przy każdym tagu (Test odtwarzania). Przed pushem uruchom to samo lokalnie.

## Aktualizacja

`scripts/update.sh` (Faza 6 etap C, ADR-043) aktualizuje działającą instalację do innego wydania. Katalog instalacji to **checkout git na tagu wydania** (decyzja z 2026-12-17); `update.sh` działa z plików wydania **docelowego** (jego `docker-compose.yml`, `.env.example` i `scripts/`) i odmawia (kod 18), gdy checkout nie jest na tagu `vX.Y.Z` albo ma lokalne zmiany poza `.env` i `logs/` (oba ignorowane przez git, tak jak `secrets/`). Serwer offline używa zamiast tego plików wydania z paczki offline, z tą samą zasadą (Serwer offline).

```
cd /srv/baza-wiedzy
git fetch --tags && git checkout v1.2.0         # serwer offline: rozpakuj pliki wydania (Serwer offline)
./scripts/update.sh 1.2.0 --dry-run              # wszystkie sprawdzenia i plan; nic nie jest zmieniane
./scripts/update.sh 1.2.0 --backup               # --backup: najpierw kopia, chyba że jest świeża
```

Co robi `update.sh`, w tej kolejności (zatrzymuje się na pierwszym problemie i mówi, co zrobić):
1. **Sprawdzenia, które niczego nie zmieniają**: nie trwa kopia, odtwarzanie, aktualizacja ani wycofanie tego projektu (jedna blokada dla wszystkich czterech); pliki są wydaniem `X.Y.Z` (powyżej); Docker odpowiada; `.env` ma każdą zmienną ustawioną w `.env.example` wydania (porównanie wyłącznie po **nazwach**, wartości nigdy nie są czytane ani wypisywane; zmienne tylko zakomentowane w `.env.example` są opcjonalne); `docker compose config` akceptuje plik Compose z nową wersją; instalacja działa; co najmniej `UPDATE_MIN_FREE_MB` (3072) wolnego miejsca dla Dockera; cztery obrazy wydania są dostępne — pobrane albo wczytane z paczki offline przy `SKIP_PULL=1` — **zanim cokolwiek zostanie zatrzymane**; schemat bazy nie jest nowszy niż wydanie (to byłoby wycofanie).
2. **Świeża kopia**: najnowsza udana kopia tego projektu (`backup.sh status --latest`) jest młodsza niż `UPDATE_BACKUP_MAX_AGE_HOURS` (24). W przeciwnym razie przerywa (kod 13); z `--backup` najpierw uruchamia `scripts/backup.sh`.
3. Zatrzymuje `worker` i `ocr-worker`; użytkownicy pracują na starej wersji w trakcie migracji.
4. `baza-wiedzy migrate` w jednorazowym kontenerze nowego wydania.
5. Zapisuje `APP_VERSION` w `.env` (ten sam plik, uprawnienia i właściciel) i uruchamia wszystko z nowymi obrazami (`docker compose up -d`, które odtwarza `app`, `worker` i `ocr-worker` razem).
6. Czeka, aż `/ready` zgłosi 5 × `ok` (baza, Redis, schemat, `worker` z kolejką `preview`, `ocr-worker`), najwyżej `UPDATE_READY_TIMEOUT` (180 s).
7. **Sprawdzenia po aktualizacji**: strona logowania odpowiada, `baza-wiedzy search-probe` (jedno wyszukiwanie przez całą ścieżkę wyszukiwania; wypisuje tylko liczbę i czas), `baza-wiedzy search-check`. Prawdziwe logowanie własnym kontem pozostaje sprawdzeniem ręcznym (skrypt nie ma danych logowania).

Każdy wiersz trafia na wyjście i do `logs/update.log` (wersje, liczby, czasy; nigdy sekrety, nazwy plików ani tytuły), także odmowy. `update.sh` zachowuje też plik Compose zastępowanego wydania w `logs/releases/<wersja>/`, a jego numer w `logs/update.previous`, dla `rollback.sh`. Ponowne uruchomienie dla tej samej wersji dokańcza przerwaną aktualizację, a w przeciwnym razie wypisuje `already at <wersja> and ready: nothing to do`.

Oczekiwany koniec: `updated 1.1.0 -> 1.2.0 in N s (unavailable about N s); login page, search probe and search-check OK`.

**Niedostępność** (zmierzona przez `make update-test` na maszynie deweloperskiej, dane syntetyczne, bez migracji): około 9 s, przez które strona logowania przez proxy nie odpowiada, 12 s do zgłoszenia 5 × `ok` przez `/ready` (łącznie z workerami); cała aktualizacja 26 s, 29 s z kopią małej instalacji. Na 20 000 syntetycznych dokumentów (`make perf-update N=20000`): aktualizacja z `--backup` trwała 144 s (sama kopia około 110 s, w trakcie której użytkownicy pracują), aktualizacja ze świeżą kopią 33 s, wycofanie 25 s; strona logowania była niedostępna około 9 s, a `/ready` zgłaszał 5 × `ok` po 12 s za każdym razem, więc przerwa nie rośnie z liczbą dokumentów. Migracje dodają swój czas, ale w trakcie ich trwania użytkownicy pracują na starej wersji (przerwą jest tylko restart). Uprzedź użytkowników przed aktualizacją; przyjazna strona „trwa aktualizacja” z proxy jest w backlogu (ADR-043).

| Kod wyjścia | Znaczenie | Co zrobić |
|---|---|---|
| 0 | Zaktualizowano albo wersja już jest docelowa | — |
| 1 | Nieoczekiwany błąd (komunikat podaje wiersz) | Przeczytaj wyjście; uruchom ponownie po usunięciu przyczyny |
| 2 | Błędne użycie lub konfiguracja; Docker albo baza nie działa | Popraw zgodnie z komunikatem |
| 5 | Trwa kopia, odtwarzanie, aktualizacja lub wycofanie tego projektu | Poczekaj, potem uruchom ponownie |
| 6 | Za mało miejsca na obrazy | Zwolnij miejsce; zachowaj obrazy wydań, z których są kopie (ADR-042) |
| 10 | Baza jest nowsza niż to wydanie | To jest wycofanie: `scripts/rollback.sh <wersja>` |
| 11 | W `.env` brakuje zmiennych wydania (lista nazw) albo plik Compose jest błędny | Dopisz je (znaczenie i wartości domyślne w `.env.example`), uruchom ponownie |
| 12 | Obrazy wydania niedostępne | Sprawdź wersję, sieć i `docker login ghcr.io`; offline: `docker load` paczki |
| 13 | Brak świeżej kopii albo kopia wykonana przez `--backup` się nie udała | `--backup` albo `scripts/backup.sh` (Backup, Rozwiązywanie problemów) |
| 14 | Migracja się nie udała; stara wersja nadal obsługuje użytkowników, workery zatrzymane | Przeczytaj błąd, popraw, uruchom ponownie; w międzyczasie `docker compose up -d worker ocr-worker`; uszkodzona baza: odtwórz kopię sprzed aktualizacji |
| 15 | Nowa wersja nie osiąga gotowości | `docker compose logs app worker ocr-worker`; wycofaj przez `scripts/rollback.sh` |
| 16 | Zaktualizowano i działa, ale sprawdzenie po aktualizacji nie przeszło | Strona logowania lub search probe: `docker compose logs app`; `search-check`: `reindex-search --missing` (`--all`, gdy changelog tak mówi) |
| 18 | Pliki nie są wydaniem `X.Y.Z`: checkout nie jest na tagu `vX.Y.Z`, ma lokalne zmiany (`git status` je pokazuje) albo pliki wydania offline różnią się od `RELEASE.sha256` | `git fetch --tags && git checkout vX.Y.Z`; lokalne zmiany: obejrzyj je, potem `git stash` albo `git checkout -- .` (odrzuca je); offline: rozpakuj ponownie pliki wydania (Serwer offline) |

Migracje są wyłącznie typu expand (`expand/contract`), więc poprzednie wydanie nadal działa na nowym schemacie; wydanie z migracją niezgodną wstecz oznacza ją (`contract = True`, ADR-043), pisze o tym w changelogu, a wtedy wycofanie jest odrzucane (pomaga tylko odtworzenie kopii sprzed aktualizacji).

### Wycofanie

```
./scripts/rollback.sh --dry-run        # powrót do wydania zastąpionego przez update.sh (logs/update.previous)
./scripts/rollback.sh                  # albo: ./scripts/rollback.sh 1.1.0
```

`rollback.sh` używa obrazów i pliku Compose starszego wydania (zachowanego przez `update.sh` w `logs/releases/<wersja>/`, w przeciwnym razie z tagu git; poza tym `--compose-file`). Sprawdza obrazy (pobierane, zanim cokolwiek zostanie zatrzymane), czy baza nie jest starsza niż to wydanie (kod 10: to jest aktualizacja) i pyta **bieżące** wydanie, czy migracja pomiędzy jest oznaczona jako contract (kod 17: zamiast tego odtwórz kopię sprzed aktualizacji, zobacz Odtwarzanie). Potem zatrzymuje workery, zapisuje `APP_VERSION`, uruchamia wszystko, czeka na `/ready` (sprawdzenie schematu mówi `ok (schema newer than application)`), uruchamia `search-check` (i `reindex-search --missing` dla tego, co się różni) oraz `previews --missing`. Kody wyjścia: 0, 1, 2, 5, 10, 12, 15, 16 jak w `update.sh`, 17 migracja contract. Zmierzone: 22 s, strona logowania niedostępna około 9 s.

**Granice, uczciwie**: baza zachowuje nowszy schemat i wszystko, co zapisało nowsze wydanie. Starsze wydanie pomija kolumny i tabele, których nie zna; dokumenty przetworzone przez nowsze wydanie zachowują jego wyniki (np. tekst wyodrębniony nowszym ekstraktorem); dokument wymagający funkcji nowszego wydania zachowuje się jak przed tym wydaniem. Wycofanie służy do sytuacji „nowa wersja nie działa”, nie do cofania danych: aby wrócić do stanu sprzed aktualizacji, odtwórz kopię, której wymagał `update.sh`. Wycofanie działa do wydań od 0.6.0 (porównanie schematu korzysta z funkcji, które ma każde wydanie od 0.6.0); dla starszych wykonaj kroki ręcznie: zatrzymaj `worker` i `ocr-worker`, ustaw `APP_VERSION`, `docker compose -f <plik compose tego wydania> --project-directory /srv/baza-wiedzy up -d`.

### Serwer offline

Na maszynie z dostępem do internetu i po `docker login ghcr.io` (token z `read:packages`, zob. Pierwsza instalacja), z kopii repozytorium na tagu wydania:

```
git checkout v1.2.0
./scripts/offline_bundle.sh 1.2.0 ghcr.io/rabbit099/baza-wiedzy /tmp/bundle
```

Skrypt bierze listę obrazów z `docker-compose.yml` (z profilem `antivirus`; `worker` i `ocr-worker` mają wspólny obraz, wypisany raz), pobiera wszystko dla `linux/amd64` i zapisuje do jednego pliku. Dla wersji `X.Y.Z` pakiet zawiera **wszystkie** obrazy potrzebne na serwerze:

| Obraz | Odwołanie |
|---|---|
| app | `ghcr.io/rabbit099/baza-wiedzy-app:X.Y.Z` (digest w podsumowaniu wydania) |
| worker | `ghcr.io/rabbit099/baza-wiedzy-worker:X.Y.Z` |
| db | `ghcr.io/rabbit099/baza-wiedzy-db:X.Y.Z` |
| proxy | `ghcr.io/rabbit099/baza-wiedzy-proxy:X.Y.Z` |
| redis | `redis:8.10.3-alpine@sha256:7958cfbb9d152f87dadfbc89f1b0b15938f0b81ff8982feb327476f4911935c3` |
| clamav (profil opcjonalny) | `clamav/clamav:1.5.4@sha256:7054e3f34308c384ea43cd786ea17abf899bd44af40af9f1b099853d7a5c214e` |

Wynik: `baza-wiedzy-images-X.Y.Z.tar` (około 0,7 GB), `.tar.sha256` i `baza-wiedzy-images-X.Y.Z.txt` (każde odwołanie z identyfikatorem obrazu), a także **pliki wydania** `baza-wiedzy-release-X.Y.Z.tar.gz` z jego `.sha256`: pliki tagu `vX.Y.Z` (`git archive`, więc dokładnie wydanie) z `RELEASE` (wersja i commit) i `RELEASE.sha256` (suma kontrolna każdego pliku). Na serwerze offline zastępują checkout git: `update.sh` odmawia (kod 18) plików wydania innej wersji, plików zmienionych lub brakujących oraz plików spoza wydania; dodane mogą być tylko `.env`, `logs/` i `secrets/`. `scripts/offline_bundle.sh --files-only X.Y.Z <katalog>` zapisuje tylko pliki wydania (bez Dockera).

Pierwsza instalacja na serwerze offline (skopiuj pięć plików np. do `/media/bundle`):

```
sha256sum -c /media/bundle/*.sha256                  # oczekiwane: OK dla obu archiwów
docker load -i /media/bundle/baza-wiedzy-images-X.Y.Z.tar   # 6 linii "Loaded image"
mkdir -p /srv/baza-wiedzy && cd /srv/baza-wiedzy
tar -xzf /media/bundle/baza-wiedzy-release-X.Y.Z.tar.gz --strip-components=1
cp .env.example .env && chmod 600 .env               # dalej jak w Pierwsza instalacja, z --pull never
```

Aktualizacja na serwerze offline (stare pliki wydania są zastępowane; `.env`, `logs/` i `secrets/` zostają):

```
cd /srv/baza-wiedzy
sha256sum -c /media/bundle/*.sha256 && docker load -i /media/bundle/baza-wiedzy-images-X.Y.Z.tar
old="$(awk 'NR == 1 { print $1 }' RELEASE)"           # zachowaj plik Compose działającego wydania dla rollback.sh
mkdir -p "logs/releases/$old" && cp docker-compose.yml "logs/releases/$old/"
sed 's/^[0-9a-f]*  //' RELEASE.sha256 | xargs -d '\n' rm -f -- && rm -f RELEASE RELEASE.sha256 && find . -type d -empty -delete
tar -xzf /media/bundle/baza-wiedzy-release-X.Y.Z.tar.gz --strip-components=1
SKIP_PULL=1 ./scripts/update.sh X.Y.Z --dry-run      # potem bez --dry-run (Aktualizacja)
```

`SKIP_PULL=1` (albo wiersz `SKIP_PULL=1` w `.env`) sprawia, że `update.sh` i `rollback.sh` odmawiają zamiast pobierać, gdy obraz nie jest wczytany. Wymaganie: Docker Engine z magazynem obrazów containerd (domyślny w nowych instalacjach Docker Engine 29+; sprawdzenie: `docker info -f '{{.DriverStatus}}'` pokazuje `io.containerd.snapshotter.v1`). Odwołania `redis` i `clamav` przypięte digestem są rozwiązywane z załadowanych obrazów tylko przy tym magazynie; przy starszym `up --pull never` kończy się dla nich błędem `No such image`.

### Po zmianie konfiguracji wyszukiwania

Uruchom `docker compose exec app baza-wiedzy reindex-search --all` (zobacz [search.md](search.md#reindeksacja)); wypisuje `Indexed N version(s); removed 0 orphaned; took T s.`, potem sprawdź `docker compose exec app baza-wiedzy search-check` (`Search index OK.`).

Dotyczy to każdej zmiany polskiego słownika, listy stop words, konfiguracji wyszukiwania tekstowego lub reguł identyfikatorów w `search/identifiers.py`, także nowego obrazu `db` z inną wersją `hunspell-pl` albo `polish.stop` (dziennik zmian wtedy o tym informuje). Istniejące wartości `tsv_*` zostały wyliczone starym słownikiem i nie będą pasować do zapytań przetworzonych nowym, dopóki nie przebudujesz indeksu. Restart `db` zrywa też wszystkie połączenia, więc każde połączenie załaduje nowy słownik przy pierwszym użyciu.

## Backup

`scripts/backup.sh` (Faza 6 etap A, ADR-041) działa na hoście, obok `docker-compose.yml`, w czasie normalnej pracy aplikacji. Każde uruchomienie tworzy `BACKUP_DIR/RRRR-MM-DD_GGMMSS/` (UTC):
- `db.dump.age` — `pg_dump -Fc` bazy aplikacji (jedna spójna migawka), szyfrowany przez age w locie: niezaszyfrowany dump nigdy nie trafia na dysk.
- `files.tar.age` — plik oryginału każdej wersji **z tego dumpa** oraz `/data/storage/.batches/` (wyniki wgrywania i pliki wstrzymane jako możliwe duplikaty przez najwyżej `UPLOAD_BATCH_HOURS`), szyfrowane tak samo. Lista plików jest czytana z samego dumpa, więc archiwum dokładnie odpowiada bazie. Bez: `derived/` (podglądy stron: `baza-wiedzy previews --missing` renderuje je ponownie po odtworzeniu), `.incoming/` i `.work/` (praca niedokończona).
- `manifest.json` — wersja aplikacji (`APP_VERSION`), rewizje schematu w bazie, obraz db (nazwa, ID, digest: indeksy pełnotekstowe zależą od polskiego słownika w tym obrazie), liczby dokumentów, wersji i plików oraz klucze plików (losowe identyfikatory; bez nazw plików i tytułów).
- `SHA256SUMS` — trzech powyższych plików.

Katalog powstaje jako `.partial-<znacznik>/` i dostaje nazwę z datą dopiero, gdy jest kompletny i zweryfikowany; katalog z datą w nazwie to zawsze cała kopia. Pliki mają `0600`, katalogi `0700`. Oczekiwany wynik (uruchomienie na syntetycznych danych `make smoke`):

```
2026-12-16T19:32:05Z plan: backup 2026-12-16_193205, database about 8 MB, files 0 MB, free 7235 MB, 2 recipients, remote: not configured
2026-12-16T19:32:05Z database dump
2026-12-16T19:32:05Z database dump: 6 documents, 7 versions
2026-12-16T19:32:06Z file archive
2026-12-16T19:32:07Z backup 2026-12-16_193205 done: 6 documents, 7 versions, 7 files, 0 MB, 2 s
2026-12-16T19:32:07Z prune: kept 1, removed 0 (daily 7, weekly 4, monthly 6)
2026-12-16T19:32:07Z status written (/var/backups/baza-wiedzy/status.json): exit 0, remote not configured
```

| Polecenie | Cel |
|---|---|
| `scripts/backup.sh` | Wykonaj kopię, zastosuj retencję, uruchom kopię zdalną, zapisz `status.json` |
| `scripts/backup.sh --dry-run` | Tylko plan: rozmiary, wolne miejsce, odbiorcy, co usunęłaby retencja; niczego nie zapisuje |
| `scripts/backup.sh verify <katalog> [--identity <plik klucza>]` | Sumy kontrolne i format age; z kluczem prywatnym także odszyfrowuje oba pliki i je czyta (`pg_restore --list`, `tar -t`, liczba oryginałów wobec manifestu) |
| `scripts/backup.sh prune [--dry-run]` | Sama retencja |
| `scripts/backup.sh status [--age-seconds \| --latest]` | Pokaż `status.json`; `--age-seconds` wypisuje sekundy od ostatniego sukcesu (monitoring); `--latest` katalog ostatniej udanej kopii (używa go `update.sh`) |

Opcje wszystkich poleceń: `--env-file <plik>` (domyślnie `./.env`), `--project <nazwa>` (domyślnie `baza-wiedzy`), `--compose-file <plik>`. Kody wyjścia: `0` gotowe, `1` kopia nieudana, `2` błędne użycie lub konfiguracja, `3` kopia gotowa, ale kopia zdalna się nie udała, `4` weryfikacja nieudana, `5` działa już inna kopia albo odtwarzanie, aktualizacja lub wycofanie tego samego projektu (jedna blokada, ADR-043), `6` za mało miejsca na dysku, `7` dwa razy niespójna (wersje usunięte w trakcie obu prób; uruchom ponownie później). Wyjście zawiera tylko liczby, rozmiary i czasy — nigdy nazw plików, tytułów ani sekretów.

**Spójność w czasie pracy systemu.** Dump jest migawką; oryginały po wgraniu się nie zmieniają, a każda wersja z dumpa musi mieć swój plik w archiwum. Wersja wgrana w trakcie kopii po prostu w niej nie jest. Wersja trwale usunięta w trakcie kopii (po dumpie, zanim jej plik trafił do archiwum) sprawiłaby, że kopia odtworzy wersję bez pliku: taka kopia jest **niespójna** i odrzucana, a cała kopia jest od razu wykonywana ponownie (`retrying once: a new dump without the deleted versions`); jeśli także w drugiej próbie zostaną usunięte wersje, uruchomienie kończy się kodem 7, a `status.json` mówi `"last_message": "inconsistent: N versions deleted during the backup"` — uruchom ponownie później. Brak oryginału wersji, która **nadal istnieje**, to coś innego: uszkodzony magazyn plików, kod 1 z identyfikatorami dokumentów i wersji (zobacz Rozwiązywanie problemów).

**Istniejące kopie nigdy nie są zagrożone.** Uruchomienie pisze obok istniejących kopii (`.partial-<znacznik>/`), weryfikuje wynik i dopiero wtedy zmienia nazwę; retencja działa dopiero potem. Nieudane, niespójne albo przerwane uruchomienie (nawet `kill -9` czy zanik zasilania) zostawia wszystkie istniejące kopie bez zmian; jego katalog `.partial-*` nie jest kopią i retencja usuwa go po dobie. Dlatego druga kopia z tego samego dnia zastępuje pierwszą dopiero, gdy jest kompletna i zweryfikowana.

### Klucze i szyfrowanie

Kopie są szyfrowane przez [age](https://age-encryption.org/) (pakiet Debiana/Ubuntu `age`, ADR-015, ADR-041) dla **dwóch odbiorców**: klucza administratora i klucza zapasowego przechowywanego osobno (na przykład wydruk albo pendrive w sejfie, w innym budynku). Każdy z kluczy prywatnych sam odszyfrowuje każdą kopię. Klucze prywatne **nigdy** nie leżą na serwerze; serwer ma tylko klucze publiczne.

```
sudo apt-get install age                          # na serwerze (trafiają tam tylko klucze publiczne)
age-keygen -o admin.key                           # na komputerze administratora; wypisuje "Public key: age1..."
age-keygen -o spare.key                           # klucz zapasowy, potem przechowuj go offline
sudo install -d -m 700 /etc/baza-wiedzy
age-keygen -y admin.key  | sudo tee    /etc/baza-wiedzy/backup-recipients.txt
age-keygen -y spare.key  | sudo tee -a /etc/baza-wiedzy/backup-recipients.txt
sudo chmod 600 /etc/baza-wiedzy/backup-recipients.txt
```

`backup.sh` odmawia pliku odbiorców z mniej niż dwoma różnymi kluczami. Sprawdź oba klucze prywatne raz po konfiguracji i po każdej zmianie klucza: `scripts/backup.sh verify <najnowsza kopia> --identity admin.key`, potem to samo ze `spare.key`.

**Utrata klucza.** Jeden klucz zgubiony albo ujawniony: (1) utwórz nową parę kluczy, (2) zastąp stary klucz publiczny w `backup-recipients.txt`, (3) od razu uruchom `scripts/backup.sh` i zweryfikuj nową kopię oboma kluczami prywatnymi, (4) jeśli klucz został **ujawniony** (nie tylko zgubiony), traktuj zaszyfrowane dla niego kopie jako czytelne dla innych: usuń je (lokalnie i w kopii zdalnej), gdy istnieją już nowe, i poinformuj IOD. Utracone **oba** klucze: żadnej istniejącej kopii nikt nie odczyta — utwórz nową parę (dwa klucze), od razu nową kopię, a starsze kopie są od tej chwili bezużyteczne.

**Sekretów nie ma w kopii.** `.env` zawiera sekrety instalacji; jest przechowywany osobno (menedżer haseł albo zaszyfrowana kopia offline, aktualizowana po każdej zmianie). Nazwy i skutki ich utraty:

| Nazwa w `.env` | Gdy zostanie utracona |
|---|---|
| `SECRET_KEY` | Podpisuje tylko tokeny CSRF (sesje są przechowywane na serwerze): ustaw nowy (co najmniej 32 znaki, zobacz komentarz w `.env.example`) i uruchom ponownie `app`; otwarte formularze trzeba raz przeładować. |
| `POSTGRES_PASSWORD`, `APP_DB_PASSWORD` | Ustaw nowe w `.env` i w bazie (`ALTER ROLE … PASSWORD`, przez `docker compose exec db psql -U postgres`); odtworzenie na nowej maszynie używa nowych. |
| `REDIS_PASSWORD` | Ustaw nowe i `docker compose up -d redis app worker ocr-worker` (Redis trzyma tylko kolejkę). |
| `LDAP_BIND_PASSWORD` (albo plik z `LDAP_BIND_PASSWORD_FILE`), `LDAP_CA_FILE` | Poproś administratora AD o nowe hasło konta serwisowego / certyfikat CA; do tego czasu logować się może tylko lokalny administrator awaryjny. |
| Hasło lokalnego administratora awaryjnego (nie w `.env`) | `docker compose exec app baza-wiedzy create-admin <nazwa>` ustawia nowe (pyta dwa razy). |
| Klucze prywatne age (nie w `.env`) | Zobacz „Utrata klucza” wyżej. |

### Konfiguracja i harmonogram

Skrypt czyta z `.env` tylko te wiersze (nigdy nie wykonuje pliku; zmienne środowiska mają pierwszeństwo): `BACKUP_DIR` (domyślnie `/var/backups/baza-wiedzy`; nigdy wewnątrz katalogu projektu), `BACKUP_AGE_RECIPIENTS` (domyślnie `/etc/baza-wiedzy/backup-recipients.txt`), `BACKUP_REMOTE_CMD`, `BACKUP_KEEP_DAILY` / `_WEEKLY` / `_MONTHLY` (7 / 4 / 6), `BACKUP_MIN_FREE_MB` (1024), `BACKUP_NICE` (10) oraz `APP_VERSION` do manifestu.

**Retencja**: zostaje najnowsza kopia z każdego z ostatnich 7 dni, z każdego z ostatnich 4 tygodni ISO i z każdego z ostatnich 6 miesięcy (jedna kopia może liczyć się do wszystkich trzech), czyli najwyżej 17 kopii i kopie sprzed najwyżej około 6 miesięcy. Druga kopia z tego samego dnia zastępuje pierwszą, gdy jest kompletna i zweryfikowana (zobacz wyżej). Przerwane uruchomienia (`.partial-*` starsze niż doba) też są usuwane.

**Kopia poza maszyną** (`BACKUP_REMOTE_CMD`): po udanej kopii i retencji polecenie działa przez `sh -c` z `$1` = katalog nowej kopii i `$2` = `BACKUP_DIR`. Zalecany hak odbija `BACKUP_DIR` przez SSH za pomocą `rsync`, więc kopia zdalna ma tę samą retencję:

```
BACKUP_REMOTE_CMD='rsync -a --delete --exclude ".*" -e "ssh -i /root/.ssh/backup_ed25519" "$2"/ backup@backup-host.example.org:baza-wiedzy/'
```

Użyj osobnego klucza SSH, który może pisać tylko do tego katalogu na serwerze kopii. Bez `BACKUP_REMOTE_CMD` kopie leżą tylko na tym samym serwerze — to **nie** jest wystarczająca kopia, a `status.json` mówi `"remote": "not configured"`. Nieudany hak daje kod wyjścia 3 (kopia lokalna zostaje); jego komunikaty błędów są w `BACKUP_DIR/.remote.err`.

**Miejsce na dysku**: jedna kopia ma mniej więcej rozmiar oryginałów plus skompresowany dump (mniejszy niż baza: indeksy są odbudowywane przy odtwarzaniu, nie zapisywane). Przed startem skrypt sprawdza, czy wolne jest szacowane miejsce plus `BACKUP_MIN_FREE_MB` (inaczej kod 6, nic nie jest zapisane). Przy domyślnej retencji lokalny `BACKUP_DIR` mieści do 17 kopii: zaplanuj 17 × (oryginały + dump) albo trzymaj `BACKUP_DIR` na osobnym dysku.

**Obciążenie**: `pg_dump` i `tar` działają z priorytetem `BACKUP_NICE` i klasą I/O „idle”, `pg_dump` jednym procesem; na syntetycznych danych `make smoke` kopia trwa 2–3 sekundy.

**Okno nocne (zalecane).** Kopia nie blokuje wyszukiwania, ale spowalnia je w czasie trwania. Pomiar `make perf-backup N=20000` (2026-12-16; syntetyczny korpus, 25 532 wersji, 5,7 GB plików; maszyna deweloperska z dyskiem NVMe; cztery osoby szukające jednocześnie, 800 wyszukiwań bez kopii i 1105 w jej trakcie): kopia trwała 125 s; p50 wyszukiwania 211 ms → 235 ms, a **p95 479 ms → 579 ms** w trakcie kopii, powyżej celu 500 ms (CLAUDE.md sekcja 10). Planuj kopię poza godzinami pracy (przykład niżej: 02:15). Kopia ręczna w ciągu dnia (np. przed aktualizacją) jest w porządku: wyszukiwania zwalniają o około 100 ms na dwie minuty jej trwania. Powtórz pomiar na serwerze produkcyjnym przed startem: `make perf-backup N=20000` uruchamia własne syntetyczne projekty obok instalacji i nigdy nie dotyka jej danych (potrzebuje około 3 × 6 GB wolnego miejsca i spokojnej godziny); czas rośnie z objętością plików. Uruchamia ją o tej porze timer harmonogramu (Harmonogram i rotacja logów); alternatywą jest cron.

### Sprawdzanie kopii i monitoring

`BACKUP_DIR/status.json` jest nadpisywany atomowo po każdym uruchomieniu (także nieudanym):

```
{
  "last_run_at": "2026-12-16T02:21:50Z",
  "last_exit_code": 0,
  "last_message": "ok",
  "last_success_at": "2026-12-16T02:21:50Z",
  "last_success_epoch": 1797387710,
  "last_success_dir": "2026-12-16_021500",
  "last_success_size_bytes": 247836,
  "remote": "ok",
  "app_version": "0.7.0"
}
```

Dla Zabbixa (Monitoring, Zabbix): `backup_age_seconds` ze `scripts/monitor.sh` (to samo co `scripts/backup.sh status --age-seconds`; alarm powyżej 93600 s = 26 godzin) i `backup_last_exit_code` ≠ 0 (3: `remote` ≠ `ok`). Raz w miesiącu zweryfikuj najnowszą kopię kluczem prywatnym na komputerze administratora (`verify … --identity`); `make restore-test` (CI przy każdym tagu) automatycznie odtwarza syntetyczną instalację (Odtwarzanie).

**Usunięte dokumenty w kopiach** (ADR-038): trwałe usunięcie od razu kasuje dane z bazy i wolumenu `storage`, ale każda kopia wykonana wcześniej nadal zawiera dokument, dopóki nie zostanie zrotowana (przy domyślnej retencji do 6 miesięcy, w kopii zdalnej tak długo, jak jej własna retencja). Przy żądaniu usunięcia danych (RODO) podaj wnioskodawcy (albo IOD) ten okres; usuwanie pojedynczych dokumentów z kopii nie jest obsługiwane. Po odtworzeniu starszej kopii usuń takie dokumenty ponownie (log audytowy wymienia `document.delete` i `document.version_delete` z identyfikatorami). Wpisy audytu zostają; ich retencja to otwarte pytanie 2 w decisions.md.

Celowo poza kopią: Redis (tylko kolejka zadań; po odtworzeniu niedokończona praca jest odnajdywana ponownie, zobacz Odtwarzanie), podglądy stron, `.env` i klucze prywatne age (wyżej), certyfikaty Caddy (`caddy-data`, wystawiane ponownie albo kopiowane z wewnętrznego CA), baza ClamAV.

## Odtwarzanie

`scripts/restore.sh` (Faza 6 etap B, ADR-042) odtwarza kopię z `backup.sh` na **pustą** instalację: nową maszynę albo osobny projekt Compose na tej samej maszynie (`--project`, z własnym plikiem env: inne `DOCKER_SUBNET`, `BACKEND_SUBNET`, `PROXY_IP` i porty). Nigdy nie nadpisuje działającej instalacji.

```
scripts/restore.sh <katalog kopii> --dry-run [--env-file F] [--project P]          # plan i wszystkie sprawdzenia, bez zmian
scripts/restore.sh <katalog kopii> --identity <klucz prywatny age> [--env-file F] [--project P]
```

Opcje: `--env-file` (domyślnie `./.env`, plik env **celu**), `--project` (domyślnie `baza-wiedzy`), `--compose-file`, `--force-overwrite` (cel ma dane: najpierw są usuwane jego wolumeny bazy, plików i kolejki; tylko gdy żadna z jego usług nie działa), `--any-db-image` (zobacz niżej).

Co robi, w tej kolejności (zatrzymuje się na pierwszym błędzie):
1. **Kopia**: sumy kontrolne i szyfrowanie (`backup.sh verify`); czyta `manifest.json`.
2. **Cel**: odmawia, gdy kopia nie pasuje do wydania z `APP_VERSION` celu — inny schemat (rewizje z manifestu wobec migracji w **obrazie app** tego wydania; nie potrzeba gita ani `logs/releases/`) albo inny obraz db (ID lub digest z manifestu: indeks pełnotekstowy zależy od polskiego słownika w obrazie). Odmawia przy celu z danymi (kod 8), chyba że `--force-overwrite`, a przy celu z danymi, którego `app`, `worker`, `ocr-worker` lub `proxy` działa, **zawsze** (kod 9) — dzięki temu stos dev ani produkcyjny nigdy nie zostanie nadpisany przez pomyłkę w `--project`.
3. **Baza**: `pg_restore` w jednej transakcji, obiekty należą do `APP_DB_USER` celu (cel może mieć inne hasła i sekrety niż źródło).
4. **Pliki**: archiwum do wolumenu `storage`.
5. `baza-wiedzy migrate` (oczekiwane: nic do zrobienia).
6. `baza-wiedzy storage-cleanup --dry-run` — hamulec: wersja bez pliku oryginału zatrzymuje odtwarzanie (pliki nie zostały odtworzone); potem `storage-cleanup`, które ponownie usuwa plik wersji usuniętej przed kopią, jeśli archiwum go przywróciło.
7. **Uzgadnianie** (kolejki Redis nie ma w kopii): `baza-wiedzy reprocess --after-restore` kolejkuje każdą wersję, która w chwili kopii czekała albo była przetwarzana, oraz każde przerwane OCR (żaden worker jeszcze nie działa, więc nic nie jest już „w trakcie”); `search-check` i `reindex-search --missing` dla tego, co się różni (odświeżenia indeksu, które były tylko w kolejce, np. tytuł zmieniony tuż przed kopią); `previews --missing` (podglądów nie ma w kopii).
8. Uruchamia wszystkie usługi, czeka na `/ready` (najwyżej 3 minuty) i porównuje liczby dokumentów, wersji i plików z manifestem.

Oczekiwany koniec wyjścia: `restored into project <P>: N documents, N versions, N files, /ready ok, N s`. Kody wyjścia: `0` odtworzono, `1` błąd (usuń przyczynę, potem uruchom ponownie z `--force-overwrite`), `2` błędne użycie, `4` kopia nie przechodzi weryfikacji, `5` trwa kopia, odtwarzanie, aktualizacja lub wycofanie tego projektu (jedna blokada, ADR-043), `8` cel ma dane, `9` cel działa i ma dane (nigdy nie jest nadpisywany), `10` kopia jest z innego wydania. Wyjście zawiera tylko liczby, czasy i losowe identyfikatory.

**Kopia z innego wydania** (kod 10): odtwórz ją wydaniem z manifestu (`"app_version"`: ustaw na nie `APP_VERSION` w `.env` celu), potem zaktualizuj do bieżącego wydania przez `scripts/update.sh`. `--any-db-image` odtwarza mimo innego obrazu db (schemat nadal musi być ten sam) i przebudowuje cały indeks wyszukiwania (`reindex-search --all`); używaj tylko, gdy obrazu tego wydania już nie ma. Skrypty mogą być nowsze niż wydanie kopii: 0.6.0 nie ma poleceń do odtwarzania (doszły w 0.7.0), więc `restore.sh` wykonuje te kroki sam i mówi o tym w wyjściu; wydań sprzed 0.6.0 nie da się nim odtworzyć. Żeby do tego nie doszło: nie usuwaj obrazów (GHCR, `docker image prune`) ani paczek offline wydania, z którego może pochodzić przechowywana kopia — do 6 miesięcy wstecz przy domyślnej retencji (ADR-042).

**RTO** (czas od startu `restore.sh` do działającej instalacji, zmierzony na 20 000 syntetycznych dokumentów, zobacz Test odtwarzania): **około 3 minuty** dla 20 000 dokumentów z 25 532 plikami o łącznym rozmiarze 5,7 GB (183 s na maszynie deweloperskiej z dyskiem NVMe: baza 76 s, pliki 68 s, reszta poniżej 40 s; rośnie głównie z objętością plików). Podglądy stron są kolejkowane i renderowane po `/ready`, w tle (`make perf-preview`: około 0,3 s na stronę przy jednym CPU, więc godziny dla 20 000 wielostronicowych PDF); system działa wcześniej, podglądy pojawiają się stopniowo. Na tych samych danych kopia trwała 125 s i miała 5,8 GB (dump 38 MB); p95 wyszukiwania przy czterech osobach szukających jednocześnie wynosiło 479 ms bez kopii i 579 ms w jej trakcie (p50 211 → 235 ms). Do tego dolicz czas na przygotowanie maszyny, Dockera i skopiowanie samej kopii.

### Odtworzenie na pustej maszynie (runbook)

1. Serwer Linux z Docker Engine i wtyczką Compose (jak w „Pierwsza instalacja”), `age` (`sudo apt-get install age`) i `util-linux` (`flock`).
2. Repozytorium na tagu wydania kopii (`git clone … && git checkout v<app_version>`; `app_version` jest w `manifest.json`, czytelnym bez klucza). Dla kopii z **0.6.0** przejdź zamiast tego na `v0.7.0`: na tagu v0.6.0 nie ma `scripts/restore.sh`; `APP_VERSION` zostaje `0.6.0`. Nie jest potrzebne wcześniejsze uruchomienie `update.sh` ani `logs/` ze starej maszyny.
3. `.env` z osobnej bezpiecznej kopii (deployment-operations.md, Backup: sekretów nie ma w kopii). Nowa maszyna może dostać nowe hasła; `APP_VERSION` musi być wydaniem kopii. Certyfikaty TLS (`TLS_MODE=files`) i `secrets/ldap/` jak przy pierwszej instalacji.
4. Katalog kopii, skopiowany z kopii zdalnej (np. `rsync -a backup@backup-host.example.org:baza-wiedzy/<znacznik>/ /var/backups/baza-wiedzy/<znacznik>/`).
5. Klucz prywatny (`admin.key` albo klucz zapasowy z jego osobnego miejsca), tylko na tę chwilę: `scripts/restore.sh /var/backups/baza-wiedzy/<znacznik> --dry-run`, potem `scripts/restore.sh /var/backups/baza-wiedzy/<znacznik> --identity /root/admin.key`.
6. Usuń klucz prywatny z maszyny (`shred -u /root/admin.key`), zaloguj się, wyszukaj kilka znanych dokumentów, otwórz podgląd strony, sprawdź „Administracja → Dziennik zdarzeń”.
7. Zaplanuj kopie na nowej maszynie (Backup) i od razu wykonaj pierwszą kopię.
8. Po odtworzeniu starszej kopii: usuń ponownie dokumenty usunięte po tej kopii (log audytowy starej maszyny wymienia `document.delete` i `document.version_delete`, jeśli jest jeszcze czytelny).

### Test odtwarzania

`make restore-test` (także w CI: przy każdym tagu przed publikacją obrazów i przy zmianach w `scripts/`, `docker/`, `docker-compose*.yml`, `tests/ops/`): buduje obrazy, uruchamia projekt źródłowy i wypełnia go przez aplikację syntetycznymi dokumentami (wersje, usunięta wersja, kategorie, skan PDF z OCR, podglądy PDF, duplikaty, wstrzymany możliwy duplikat, trzy role), zatrzymuje jego workery i zostawia pracę istniejącą tylko w Redis (czekające wgranie, wgranie „w trakcie przetwarzania”, zmiana tytułu jeszcze niezaindeksowana), wykonuje kopię z wygenerowanymi kluczami age, sprawdza odmowy (dry run, działające źródło, inny schemat, brak sum kontrolnych, inny obraz db, cel z danymi), odtwarza do drugiego projektu z innymi sekretami i porównuje: wyniki wyszukiwania trzech ról (te same dokumenty, ta sama kolejność), wersje, kategorie, podglądy, wyodrębniony tekst i log audytowy; uzgadnianie (czekająca praca przetworzona i znajdowana, indeks odświeżony, podglądy wyrenderowane ponownie, usunięty plik usunięty ponownie); oraz `--force-overwrite` na zatrzymanym celu. Potem to samo ze stosem wydania 0.6.0 uruchomionym ręcznie z worktree gita (bez `update.sh`, bez `logs/releases/`): kopia i okresowy test odtwarzania nowszymi skryptami, ten sam test tak, jakby instalację w międzyczasie zaktualizowano, odtworzenie wydaniem 0.6.0 i bieżącym, oba porównane. Wymaga tagu git v0.6.0. Oczekiwany ostatni wiersz: `Restore test passed: backup N s, restore N s, drill N s, whole test N s`. Lokalnie około 9 minut bez budowania obrazów.

`make perf-backup N=20000` (ręcznie) mierzy czas i rozmiar kopii, czasy wyszukiwania w trakcie kopii i czas odtworzenia (RTO) na syntetycznym korpusie `make perf` z plikiem losowych bajtów dla każdej wersji; wyniki w `perf-results/` (nie trafiają do repozytorium).

## Harmonogram i rotacja logów

Faza 6 etap E. Regularne prace uruchamiają **timery systemd** instalowane przez `scripts/install_schedule.sh` (alternatywa: cron, poniżej). Każde zadanie korzysta z blokady operacji, więc kopia, sprzątanie, aktualizacja i odtwarzanie tej samej instalacji nigdy się nie nakładają; zadanie, które zastanie blokadę zajętą, kończy się kodem 5 i rusza ponownie o swojej następnej porze.

| Timer (`<projekt>-…`) | Domyślna pora (ustawienie w `.env`, `OnCalendar` systemd) | Uruchamia | Wynik |
|---|---|---|---|
| `backup` | `SCHEDULE_BACKUP="*-*-* 02:15:00"` | `scripts/backup.sh` | `logs/backup.log`, `BACKUP_DIR/status.json` |
| `storage-cleanup` | `SCHEDULE_STORAGE_CLEANUP="Sun *-*-* 03:30:00"` | `scripts/storage_cleanup.sh` (`baza-wiedzy storage-cleanup` w `app`) | `logs/storage-cleanup.log` |
| `metrics` | `SCHEDULE_METRICS="*:0/5"` | `scripts/monitor.sh collect` (wartości dla Zabbixa, Monitoring) | `logs/metrics.json` |
| `restore-drill` (opcjonalny, wyłączony) | `SCHEDULE_RESTORE_DRILL="Sun *-*-01..07 04:30:00"` (pierwsza niedziela miesiąca) | `scripts/restore_drill.sh` | `logs/restore-drill.log`, `logs/restore-drill.json` |

**Okno nocne**: 02:15 wynika z pomiaru w Backup (wyszukiwanie zwalnia w trakcie kopii); sprzątanie w niedzielę o 03:30 idzie po niej. Pory ustawia się w `.env` (albo w środowisku), a zaczynają obowiązywać po ponownym uruchomieniu `install_schedule.sh`. `backup` i `storage-cleanup` nadrabiają pominięte uruchomienie, gdy serwer był wtedy wyłączony (`Persistent=true`); metryki i test odtwarzania nie.

### Instalacja timerów

```
cd /srv/baza-wiedzy
sudo scripts/install_schedule.sh --dry-run        # renderuje i sprawdza jednostki, wypisuje, co by zainstalował
sudo scripts/install_schedule.sh                  # instaluje i uruchamia timery (oraz regułę logrotate)
systemctl list-timers 'baza-wiedzy-*'             # NEXT pokazuje następne uruchomienie każdego timera
```

Jednostki trafiają do `/etc/systemd/system/<projekt>-<zadanie>.service|.timer` (renderowane z `scripts/systemd/*.in` z katalogiem instalacji, plikiem env i projektem), reguła logrotate do `/etc/logrotate.d/<projekt>`. Zanim cokolwiek zostanie zapisane, pory są sprawdzane przez `systemd-analyze calendar`, a jednostki przez `systemd-analyze verify` (kod 3, nic nie jest instalowane). Ponowne uruchomienie zmienia tylko to, co się różni (`0 change(s)`, gdy nic), i tak stosuje się nową porę albo jednostki nowego wydania; `update.sh` nie rusza harmonogramu. `--uninstall` zatrzymuje i usuwa timery, jednostki i regułę logrotate (logi zostają). Kody wyjścia: 0 gotowe, 1 błąd (systemctl, plik niezapisywalny), 2 błąd użycia lub konfiguracji (także: nie root), 3 jednostki lub pory nie przechodzą sprawdzenia.

Uruchomienie zadania teraz: `sudo systemctl start baza-wiedzy-backup.service` (czeka do końca; `systemctl status baza-wiedzy-backup.service` pokazuje kod wyjścia; wyjście jest w pliku logu z tabeli). `storage_cleanup.sh` przyjmuje `--dry-run` (tylko liczby); kody wyjścia 0 gotowe, 1 sprzątanie zgłosiło problem (hamulec, pliki nadal nieusuwalne; zobacz jego wyjście i Rozwiązywanie problemów), 2 błąd konfiguracji albo aplikacja nie działa, 5 blokada zajęta.

### Okresowy test odtwarzania (opcjonalny)

`scripts/restore_drill.sh` odtwarza najnowszą kopię do **osobnego** projektu Compose (`<projekt>-drill`) przez `restore.sh`, który sprawdza `/ready` i liczby wobec manifestu, potem usuwa ten projekt i zapisuje `logs/restore-drill.json` (`last_exit_code`, `last_success_epoch`, `duration_seconds`; monitorowane w Zabbixie). Co miesiąc, bez udziału człowieka, dowodzi, że kopie się odtwarzają. Test uruchamia wydanie kopii (`app_version` w jej manifeście): zaraz po aktualizacji to wciąż poprzednie wydanie, więc zachowaj jego obrazy. Domyślnie wyłączony ze względu na koszt i potrzebny klucz:

- **Koszt**: na czas testu działa druga instalacja (20 000 dokumentów: około 3 minut, RTO zmierzone w Odtwarzanie) z własnym CPU i pamięcią; na maszynie z 8 GB uruchamiaj go tylko w nocy (domyślna pora) i nie razem z importem z OCR. Dysk: w katalogu Dockera musi być wolne dwa razy tyle, ile zajmuje kopia, plus `RESTORE_DRILL_MIN_FREE_MB` (2048), sprawdzane na początku (kod 6).
- **Klucz**: odszyfrowanie wymaga prywatnego klucza age na serwerze. Utwórz **osobny klucz testu** (nigdy klucz administratora), dopisz jego klucz publiczny jako kolejny wiersz pliku odbiorców, a klucz prywatny trzymaj w `/etc/baza-wiedzy/restore-drill.key` (root, tryb 400; nigdy w `BACKUP_DIR`, nigdy na hoście kopii). Każdy, kto jest rootem na serwerze, może wtedy odszyfrować kopie, ale root i tak czyta dane na żywo; kopie na hoście kopii pozostają chronione.
- **Bezpieczeństwo**: projekt testu musi nazywać się `<nazwa>-drill` i różnić się od instalacji (inaczej kod 2 przed jakąkolwiek zmianą); dostaje własne podsieci (`RESTORE_DRILL_DOCKER_SUBNET`, `_BACKEND_SUBNET`, `_PROXY_IP`), porty związane tylko z `127.0.0.1` (`RESTORE_DRILL_HTTP_PORT`, `_HTTPS_PORT`), `TLS_MODE=internal` i wyłączony LDAP; usuwane są tylko kontenery i wolumeny z etykietą projektu testu. Trzyma blokadę instalacji (w tym czasie bez kopii i aktualizacji).

```
age-keygen -o /etc/baza-wiedzy/restore-drill.key && chmod 400 /etc/baza-wiedzy/restore-drill.key   # jako root
age-keygen -y /etc/baza-wiedzy/restore-drill.key >> /etc/baza-wiedzy/backup-recipients.txt
scripts/backup.sh                                    # kolejne kopie są szyfrowane także dla klucza testu
scripts/restore_drill.sh --dry-run                   # sprawdzenia i plan
scripts/restore_drill.sh                             # oczekiwane: restored into project baza-wiedzy-drill ... drill passed in N s
sudo scripts/install_schedule.sh --with-restore-drill
```

Kody wyjścia: 0 odtworzono i sprawdzono, 1 odtworzenie się nie udało (projekt testu jest usuwany, chyba że `--keep`; przeczytaj `logs/restore-drill.log` i traktuj to jak nieudaną kopię), 2 błąd użycia lub konfiguracji, 3 brak udanej kopii, 5 blokada zajęta, 6 za mało miejsca. `make restore-test` wykonuje ten sam test na syntetycznej instalacji w CI.

### Cron zamiast systemd

`scripts/systemd/cron.example` zawiera te same zadania dla `/etc/cron.d/baza-wiedzy` (root, tryb 644; dostosuj katalog). Cron nie nadrabia nocy, gdy serwer był wyłączony, i nie ma sprawdzenia `systemd-analyze`; zalecane są timery.

### Rotacja logów

- **Kontenery**: Docker sam rotuje log każdej usługi (`docker-compose.yml`: `json-file`, `max-size 10m`, `max-file 5`, więc najwyżej 50 MB na usługę; test sprawdza, że żadnej usłudze tego nie brakuje).
- **Skrypty**: `logs/*.log` (`update.log`, `backup.log`, `storage-cleanup.log`, `restore-drill.log`) rotuje logrotate według reguły instalowanej przez `install_schedule.sh`: co tydzień albo powyżej 20 MB, 12 skompresowanych pokoleń, bez `copytruncate` (skrypty otwierają plik dla każdego wiersza lub uruchomienia). Sprawdzenie: `sudo logrotate -d /etc/logrotate.d/baza-wiedzy` (próba; wypisuje pliki, które by rotował). Katalogiem jest zawsze `logs/` instalacji; opcja `--log-dir` skryptu `install_schedule.sh` służy tylko testom (`update.sh` i `monitor.sh` też piszą do `logs/`).
- Te logi zawierają tylko wersje, liczby, czasy i losowe identyfikatory; nigdy sekrety, nazwy plików, tytuły ani frazy wyszukiwania (CLAUDE.md sekcja 8; `make smoke` i `make update-test` to sprawdzają).

## Monitoring

| Endpoint | Znaczenie |
|---|---|
| `/health` | Proces żyje (bez sprawdzania zależności) |
| `/ready` | Baza osiągalna, Redis osiągalny, świeży heartbeat workera (`worker`: procesy obsługujące kolejki `ingestion` i `search`, inaczej `no heartbeat for queue search`; `ocr-worker`: proces obsługujący `ocr`, tylko przy `OCR_ENABLED=true`), schemat zmigrowany dla włączonych modułów. JSON; HTTP 200, gdy każde sprawdzenie ma wartość `ok`, w przeciwnym razie 503 |

Przykład poprawnej odpowiedzi (`curl -k https://<PUBLIC_HOSTNAME>/ready`):

```
{"status":"ok","version":"1.0.0","checks":{"database":"ok","redis":"ok","schema":"ok","worker":"ok","ocr-worker":"ok"}}
```

| Sprawdzenie | Wartość inna niż `ok` | Znaczenie i co zrobić |
|---|---|---|
| `database` | `unreachable` | `docker compose ps db`, `docker compose logs db`; sprawdź `APP_DB_PASSWORD` |
| `redis` | `unreachable` / `authentication failed` | `docker compose ps redis`; `REDIS_PASSWORD` w `.env` różni się od tego, z którym wystartował Redis: `docker compose up -d redis app worker` |
| `schema` | `not migrated` / `outdated` / `unknown` | Uruchom `docker compose run --rm app baza-wiedzy migrate`. `ok (schema newer than application)` jest normalne przez chwilę podczas rollbacku |
| `worker` | `no heartbeat` | Żaden proces `worker` nie zapisał heartbeatu w ostatnich 60 s: `docker compose ps worker`, `docker compose logs worker`. Wgrane pliki zostają „oczekuje”. `no heartbeat for queue search` albo `… preview`: worker działa z komendą starszego `docker-compose.yml` (0.6.0 obsługuje `ingestion search preview`); weź `docker-compose.yml` wydania i `docker compose up -d worker` |
| `ocr-worker` | `no heartbeat` | `ocr-worker` nie działa: `docker compose ps ocr-worker`, `docker compose logs ocr-worker`, `docker compose up -d ocr-worker`. Wgrywanie działa dalej; skany czekają „OCR w kolejce”. Podczas aktualizacji z 0.4.x stary worker liczy się dla każdej kolejki |

`docker compose ps` pokazuje też `worker` i `ocr-worker` jako `healthy` albo `unhealthy`: ich healthcheck Dockera (`python -m baza_wiedzy.core.queue`, co 30 s) sprawdza, czy proces workera w tym kontenerze utrzymuje heartbeat (zapisuje go osobny wątek, więc długi OCR nie robi z kontenera `unhealthy`). Docker sam nie restartuje kontenera `unhealthy`; kontener, który się wywrócił, jest uruchamiany ponownie (`restart: unless-stopped`). Powód ostatnich sprawdzeń: `docker inspect --format '{{json .State.Health}}' <kontener>`.

Sprawdzenie kolejki od początku do końca: `docker compose exec worker baza-wiedzy worker-ping` wysyła zadanie testowe i wypisuje `Worker answered in 0.6 s.` (kod wyjścia 0) albo `No answer from a worker within 10.0 s.` (kod wyjścia 1).

Zabbix: zobacz Zabbix poniżej (pozycje, progi i konfiguracja agenta).

Logi to linie JSON, jeden obiekt na linię: `{"ts": "2026-11-12T11:10:39.174+00:00", "level": "INFO", "logger": "uvicorn.access", "message": "10.0.0.5:0 - \"GET /ready HTTP/1.1\" 200", "process": 8}`; błędy mają dodatkowo `exc` ze śladem stosu. `app` pisze na stdout, procesy workera na stderr. Wyjątek: proces główny Dramatiq w `worker` wypisuje swoje nieliczne linie startu i zatrzymania we własnym formacie tekstowym Dramatiq (`[2026-11-12 11:10:33,910] [PID 1] [MainThread] [dramatiq.MainProcess] [INFO] ...`). `LOG_LEVEL` ustawia poziom (domyślnie `INFO`). Compose ustawia rotację logów Dockera (`max-size 10m`, `max-file 5`). Czytaj je przez `docker compose logs -f app worker ocr-worker`; filtruj przez `jq`, na przykład `docker compose logs --no-log-prefix app | jq -R 'fromjson? | select(.level=="ERROR")'`.

### Zabbix

Dwa źródła, więc agent Zabbixa nie potrzebuje ani Dockera, ani roota: `/ready` jest odpytywane przez HTTPS przez proxy (tą drogą, którą idą użytkownicy), wszystko inne jest czytane z `logs/metrics.json`, zapisywanego co 5 minut przez timer `metrics` (`scripts/monitor.sh collect`, root; tylko liczby, tryb 644). Wartości, które przestają przychodzić, są osobnym alarmem (wiek metryk). Nazwy hostów, adresy i hasła poniżej to symbole zastępcze.

**1. `/ready` (pozycja HTTP agent na serwerze lub proxy Zabbixa).** URL `https://<PUBLIC_HOSTNAME>/ready`, „Retrieve mode: Body”, „Required status codes: 200,503” (503 to odpowiedź z treścią, a nie błąd pozycji), z wewnętrznym CA w magazynie zaufania Zabbixa. Sam **kod HTTP** mówi „gotowe albo nie”; **treść** mówi, które sprawdzenie zawiodło. Pozycje zależne z przetwarzaniem wstępnym „JSONPath”: `$.status` oraz `$.checks.database`, `$.checks.redis`, `$.checks.schema`, `$.checks.worker`, `$.checks["ocr-worker"]`. Druga pozycja HTTP agent z „Retrieve mode: Headers” albo samym kodem (`ready.http`) zasila główny wyzwalacz.

**2. Pozycje agenta** z `/etc/zabbix/zabbix_agent2.d/baza-wiedzy.conf` (agent 2; te same wiersze działają dla klasycznego agenta w `zabbix_agentd.d/`):

```
# Baza Wiedzy: values of scripts/monitor.sh (logs/metrics.json, written by the metrics timer)
UserParameter=bazawiedzy.metric[*],/srv/baza-wiedzy/scripts/monitor.sh get "$1"
```

Użytkownik agenta musi tylko czytać `/srv/baza-wiedzy/logs/metrics.json` i uruchamiać skrypt (domyślnie oba są czytelne dla wszystkich). Test na serwerze: `sudo -u zabbix /srv/baza-wiedzy/scripts/monitor.sh get ready_ok_checks` → `5`; `zabbix_agent2 -t 'bazawiedzy.metric[backup_age_seconds]'`. `monitor.sh get` odrzuca wartości starsze niż 15 minut (pozycja przechodzi w „not supported”, więc zatrzymany timer jest widoczny); `scripts/monitor.sh keys` wypisuje każdy klucz z wartością.

**3. Pozycje i wyzwalacze** (proponowane progi; dostosuj po kilku tygodniach prawdziwych wartości):

| Pozycja (klucz) | Co | Wyzwalacz (ważność) |
|---|---|---|
| `ready.http` (HTTP agent) | kod HTTP `/ready` przez proxy | ≠ 200 trzy razy z rzędu, odstęp 1 minuta (High); brak danych 5 minut (High: proxy lub serwer nie działa) |
| `ready.checks.*` (zależne, JSONPath) | tekst każdego z 5 sprawdzeń | dowolna wartość niezaczynająca się od `ok` (widoczna w nazwie problemu; postępuj według tabeli powyżej) |
| `bazawiedzy.metric[ready_ok_checks]` | to samo od środka (kontener `app`) | < 5 przez 10 minut (High), gdy `ready.http` działa: droga przez proxy jest w porządku, zawodzi sprawdzenie |
| `bazawiedzy.metric[metrics_age_seconds]` | wiek `metrics.json` | > 900 (Warning: timer metryk nie działa, `systemctl status baza-wiedzy-metrics.timer`) |
| `bazawiedzy.metric[backup_age_seconds]` | sekundy od ostatniej udanej kopii | > 93600 = 26 h (High); -1 = jeszcze żadnej |
| `bazawiedzy.metric[backup_last_exit_code]` | kod wyjścia ostatniego uruchomienia | ≠ 0 (High; 3 = nie udała się tylko kopia poza maszynę: Warning) |
| `bazawiedzy.metric[restore_drill_age_seconds]` | tylko z testem odtwarzania | > 3110400 = 36 dni (Warning); `restore_drill_last_exit_code` ≠ 0 (High) |
| `bazawiedzy.metric[disk_docker_free_percent]` | wolne miejsce tam, gdzie są wolumeny (baza, pliki, kolejka) | < 20 % (Warning), < 10 % (High) |
| `bazawiedzy.metric[disk_backup_free_percent]` | wolne miejsce w `BACKUP_DIR` | < 15 % (Warning: następna kopia może skończyć się kodem 6) |
| `bazawiedzy.metric[disk_logs_free_percent]` | wolne miejsce dla `logs/` | < 10 % (Warning) |
| `bazawiedzy.metric[size_derived_bytes]` | podglądy stron w `derived/` | bez wyzwalacza; wykres (rośnie z wersjami PDF i `PREVIEW_MAX_PAGES`, usuwane razem z wersją; ADR-039) |
| `bazawiedzy.metric[size_originals_bytes]`, `[size_database_bytes]`, `[size_logs_bytes]` | przyrost | bez wyzwalacza; wykres, do planowania pojemności |
| `bazawiedzy.metric[queue_ocr_waiting]` | skany czekające na OCR | > 50 przez 2 h (Warning: OCR wolniejszy niż wgrywanie; normalne w trakcie importu) |
| `bazawiedzy.metric[queue_preview_waiting]` | czekające podglądy | > 500 przez 2 h (Warning) |
| `bazawiedzy.metric[queue_search_waiting]`, `[queue_ingestion_waiting]` | odświeżanie indeksu, parsowanie | > 100 przez 30 minut (Warning: `worker` zawieszony lub zatrzymany) |
| `bazawiedzy.metric[queue_<q>_dead]` (każda kolejka) | komunikaty, z których Dramatiq zrezygnował | > 0 (Warning: `docker compose logs worker ocr-worker`; wersje pokazują błąd w interfejsie) |
| `bazawiedzy.metric[queue_<q>_unfinished]`, `[queue_<q>_retrying]` | czekające + w toku; opóźnione ponowienia | bez wyzwalacza; wykres |

Wyszukiwania, frazy, nazwy plików i nazwy użytkowników nigdy nie są częścią tych wartości (CLAUDE.md sekcja 8).

## Przetwarzanie dokumentów (przewodnik operatora)

Co działa gdzie: aplikacja webowa (`app`) zapisuje wgrane pliki i je kolejkuje; `worker` wyciąga tekst w tle; `ocr-worker` rozpoznaje zeskanowane strony. Szczegóły i reguły: [ingestion-and-ocr.md](ingestion-and-ocr.md).

**Start i migracje.** Kolejność na nowym serwerze i w środowisku deweloperskim: uruchom stos (`docker compose up -d` / `make up`), potem migruj (`docker compose run --rm app baza-wiedzy migrate` / `make migrate`). Worker uruchomiony przed migracją raz na minutę loguje `worker startup: waiting for database migrations`, a zadania startowe wykonuje potem: usuwa pozostałe katalogi tymczasowe, kolejkuje oczekujące wersje, odzyskuje zawieszone, dostarcza niedostarczone zdarzenia.

**Statusy** widoczne w „Moje dokumenty” i na stronie dokumentu:

| Status | Znaczenie | Co zrobić |
|---|---|---|
| oczekuje | w kolejce | nic; jeśli trwa: czy worker działa (`docker compose ps`)? |
| przetwarzanie | trwa próba | nic; po `INGEST_STALE_MINUTES` (30) bez postępu wersja jest odzyskiwana przy najbliższym starcie workera albo przez `baza-wiedzy reprocess --stuck` |
| gotowe | tekst wyciągnięty | — |
| wymaga OCR | strony z tekstem wyciągnięte i wyszukiwalne, co najmniej jedna zeskanowana strona czeka na OCR; druga etykieta mówi, gdzie: „OCR w kolejce”, „OCR w toku”, „OCR wstrzymany (duży dokument)”, „OCR nieudany”, „OCR pominięty (za dużo stron)”, „OCR nieuruchomiony” | w kolejce / w toku: nic (czy `ocr-worker` działa?); wstrzymany: „Uruchom OCR”, gdy serwer nie jest zajęty; nieudany: przeczytaj komunikat, „Uruchom OCR ponownie”; nieuruchomiony (dokumenty sprzed 0.5): `baza-wiedzy ocr --pending` |
| błąd | błąd trwały (uszkodzony, zabezpieczony hasłem, nieznane kodowanie, limit) albo błędy przejściowe we wszystkich próbach | komunikat na stronie mówi, który; popraw plik i wgraj go ponownie albo po usunięciu przyczyny „Przetwórz ponownie” |

**Ponawianie**: tylko błędy przejściowe (baza, Redis, limity czasu), do `INGEST_MAX_ATTEMPTS` (3) razy, po 30 s, 60 s, 120 s… (najwyżej 600 s). Błędy trwałe nie są ponawiane.

**LibreOffice (DOC)**: jedna konwersja naraz na kontener workera, każda najwyżej `LIBREOFFICE_TIMEOUT_SECONDS` (120 s) i `LIBREOFFICE_MEMORY_MB` (1 GB); parsowanie PDF też działa w procesie potomnym (`INGEST_CHILD_*`). Ani worker, ani te procesy nie mają dostępu do internetu (ADR-024).

**Pamięć workera**: zmierzona przy 2 procesach 173 MiB w spoczynku, poniżej 0,5 GB pod obciążeniem. Reguła: `WORKER_MEMORY_LIMIT` ≥ 1,4 GB + 0,6 GB × `WORKER_PROCESSES` (domyślnie 2 procesy, 2 GB). Więcej procesów niż rdzeni CPU nie pomaga.

**OCR** działa w usłudze `ocr-worker` (ten sam obraz co `worker`, `dramatiq … --queues ocr --processes 1 --threads 1`), zwykły `worker` obsługuje tylko kolejki `ingestion` i `search`: wgranie jest przetwarzane od razu nawet w trakcie długiego OCR. **Odświeżenie indeksu** (ADR-036): po „Opublikuj tę wersję” albo edycji tytułu worker indeksuje dokument ponownie z kolejki `search`, którą bierze przed każdą czekającą ekstrakcją. Odświeżenie zwykle kończy się w ciągu sekundy; gdy worker jest zajęty (masowe wgrywanie), czeka tylko na ekstrakcję, którą właśnie wykonuje każdy proces workera, więc kilka sekund (pomiar 2026-12-10, 2 procesy workera i około 150 czekających plików DOC: mediana około 1 s, najwyżej 4,2 s). Do tego czasu przywrócona starsza wersja nie jest znajdowana przez wyszukiwarkę (nowo opublikowana najnowsza wersja jest znajdowana od razu). Jeśli nie pojawia się dłużej, komunikat odświeżenia zginął: `docker compose exec app baza-wiedzy search-check`, potem `reindex-search --missing`. Jeden dokument OCR naraz, w środku `OCR_JOBS` procesów Tesseracta, limity kontenera `OCR_MEMORY_LIMIT` (2g) i `OCR_CPUS` (2); tylko sieć wewnętrzna. Małe skany (do `OCR_AUTO_MAX_PAGES`, 30 stron) startują same, najkrótsze najpierw; większe czekają na „Uruchom OCR”. Jego wiersze logu: `ocr: start version=… pages=…`, `ocr: done version=… pages=… recognised=… left=… seconds=…`, `ocr: failed version=… reason=timeout`; nigdy tekst. Zatrzymanie `ocr-worker` (`docker compose stop ocr-worker`) tylko wstrzymuje OCR: dokumenty w kolejce czekają, wgrywanie działa; przy następnym starcie wiadomości utracone w międzyczasie są wysyłane ponownie.

**Polecenia** (w kontenerze `app`: `docker compose exec app baza-wiedzy …`):

| Polecenie | Działanie | Oczekiwany wynik |
|---|---|---|
| `reprocess <ID dokumentu lub wersji> …` | przetwórz ponownie (audyt `document.reprocess`) | `Queued for processing again: 1; skipped (busy): 0.` |
| `reprocess --failed` | każda wersja ze statusem „błąd” | jak wyżej, z liczbą |
| `reprocess --stuck` | zawieszone i oczekujące wersje z powrotem do kolejki (bez audytu) | `Stuck versions: 0 queued again, 0 failed (no attempts left); waiting versions queued again: 0.` |
| `reprocess --after-restore` | po odtworzeniu (`restore.sh` uruchamia je przed startem workerów): każda czekająca, przerwana lub zakolejkowana próba od razu z powrotem do kolejki, łącznie z OCR (bez audytu) | wiersz jak przy `--stuck`, potem `OCR: 0 queued again, 0 failed …; previews queued again: 0.` |
| `events redeliver` | dostarcz niedostarczone zdarzenia, usuń stare dostarczone | `Events delivered: 0, failed: 0, still undelivered: 0; old delivered entries removed: 0.` |
| `ocr --pending [--max-pages N]` | uruchom OCR każdej wersji „wymaga OCR” nigdy nieuruchomionej albo wstrzymanej (na przykład dokumentów sprzed 0.5), z `--max-pages` tylko do N zeskanowanych stron; audyt `document.ocr_request` (`source: cli`); po aktualizacji nie ma automatycznej fali | `Queued for OCR: 3; nothing to do: 0.` oraz `Left out (more scanned pages than --max-pages 30): 1.` |
| `ocr <ID dokumentu lub wersji> …` | uruchom OCR tych dokumentów (wstrzymanych, nieudanych, nieuruchomionych) | `Queued for OCR: 1; nothing to do: 0.` |
| `ocr <ID> … --ignore-page-limit` | uruchom OCR dokumentów „OCR pominięty (za dużo stron)” (więcej niż `OCR_MAX_PAGES` zeskanowanych stron); ta próba ignoruje limit (nadal obowiązuje `OCR_TIMEOUT_SECONDS`: zwiększ go dla bardzo długich dokumentów). Celowo bez przycisku w UI; audyt `document.ocr_request` z `source: cli_override` | `Queued for OCR: 1; nothing to do: 0.` |
| `previews --missing [--failed]` / `previews <ID dokumentu lub wersji> …` | wyrenderuj w workerze podgląd stron wersji PDF: każdej najnowszej i opublikowanej wersji PDF bez podglądu (po imporcie, po odtworzeniu kopii — podglądy oznaczone jako gotowe, ale bez plików, liczą się jako brakujące — albo po włączeniu `PREVIEW_AUTO`; `--failed` także nieudane i pominięte) albo podanych dokumentów i wersji (także ponownie) | `Queued for preview: 12; nothing to do (not a PDF, already done or waiting): 3.` |
| `storage-cleanup [--older-than HOURS] [--orphans-older-than HOURS] [--remove-many-orphans]` | usuń pliki przerwanych wgrań (`.incoming/`, starsze niż HOURS, domyślnie 1), przeterminowane partie wgrań z możliwymi duplikatami bez decyzji (`.batches/`, starsze niż `UPLOAD_BATCH_HOURS`, 24), pliki usuniętych wersji, których usunięcie się nie udało (`doc_file_deletions`, ADR-038), oraz oryginały, do których nie odwołuje się żadna wersja (starsze niż `--orphans-older-than`, domyślnie 24 godziny, co najmniej 1; plik właśnie zapisany przez wgranie, którego transakcja nie jest jeszcze zatwierdzona, jest zawsze młodszy). Więcej niż max(10, 1% wszystkich oryginałów) osieroconych oryginałów **nie** jest usuwanych (zwykle zły `DATABASE_URL` albo baza odtworzona bez plików): sprawdź, potem powtórz z `--remove-many-orphans`. Kod wyjścia 1, gdy czegoś nie udało się usunąć albo zadziałał hamulec | `Removed 0 orphaned incoming file(s) from /data/storage/.incoming.`, `Removed 0 expired upload batch(es) from /data/storage/.batches (older than UPLOAD_BATCH_HOURS=24).`, `Files of deleted versions removed: 0; still failing: 0.`, `Originals that no version refers to: 0 of N; removed 0.` |
| `storage-cleanup --dry-run` | co zostałoby usunięte, bez usuwania; liczy też wersje bez pliku oryginału (kod 1, gdy takie są albo sierot jest za dużo) | `Dry run: nothing is removed.` … `Versions without their original file: 0 of 11.` |
| `schema-compare REVISION …` | porównaj rewizje migracji (np. `schema_revisions` z manifestu kopii) z migracjami tego wydania; bez bazy (`restore.sh` robi to samo porównanie) | `same` (albo `older`, `newer`), `code heads: …` |
| `rollback-check HEAD …` | czy wydanie z tymi głowami skryptów działa na tym schemacie? Uruchamiane w bieżącym obrazie przez `rollback.sh`; bez bazy; kod 3, gdy migracja pomiędzy jest oznaczona `contract = True` | `Revisions newer than the target: 0` … `The target runs on this schema (expand-only migrations).` |
| `search-probe` | jedno wyszukiwanie po wszystkich dokumentach przez całą ścieżkę wyszukiwania (`update.sh` po aktualizacji); wypisuje liczbę i czas, nigdy zapytania | `Search probe: 12 result(s), 85 ms.` |
| `search-check` | porównaj indeks wyszukiwania z wyodrębnionym tekstem (tylko identyfikatory; kod 1 przy różnicy) | `Extracted versions: 26` … `Search index OK.` |
| `reindex-search --missing` | zaindeksuj to, co zgłasza `search-check`, usuń osierocone wiersze | `Indexed 1 version(s); removed 0 orphaned; took 0.2 s.` |
| `reindex-search --all` | przebuduj cały indeks (po zmianie słownika albo konfiguracji) | ta sama linia z sumą |
| `reindex-search --document ID` | jeden dokument ponownie | ta sama linia |
| `categories list` | kategorie z liczbą dokumentów, w polskiej kolejności | `<ID>      12  Umowy` … `12 category(ies).` |
| `categories assign --category NAZWA [--category …] (--document ID … \| --ids-file PLIK)` | dodaje kategorie wielu dokumentom (np. po imporcie; `--ids-file -` czyta stdin, jeden identyfikator w linii, komentarze `#`); `--create-missing` tworzy nieznane kategorie, `--remove` usuwa zamiast dodawać; nieznany dokument zatrzymuje całość przed zmianą; audyt `document.categories_change` dla każdego zmienionego dokumentu (aktor `cli`) | `Categories assigned to 120 document(s); 0 already as requested.` |

**Wyszukiwanie.** Po aktualizacji do 0.4.0 jeden proces workera przy pierwszym starcie indeksuje wszystkie wcześniej przetworzone dokumenty (linia logu `search: indexed N version(s) missing from the index`; pozostałe procesy logują `search: startup indexing runs in another worker process; skipped here`; dla 200 dokumentów kilka sekund); `search-check` musi potem wypisać `Search index OK.`. Nowe dokumenty są indeksowane zaraz po przetworzeniu. Publikacja, cofnięcie publikacji, archiwizacja i przywrócenie nie wymagają reindeksu. Każde wyszukiwanie zapisuje w logu jedną linię z samymi licznikami (`search: results=… duration_ms=…`), nigdy frazy. Wyszukiwanie wolniejsze niż `SEARCH_TIMEOUT_MS` jest pokazywane według daty zamiast trafności (`fallback=yes` w logu); jeśli zdarza się często, zobacz uwagi o wydajności w [search.md](search.md#cel-wydajnościowy).

Próbki do ręcznego sprawdzenia serwera albo nowej wersji: `make probki DIR=<katalog>` na komputerze deweloperskim (oczekiwane wyniki w `OCZEKIWANE.txt`; próbki wyszukiwania w `wyszukiwanie/` z `OCZEKIWANE-wyszukiwanie.txt`).

## Polecenia dla programisty

Wszystko idzie przez `Makefile` (z Git Basha na Windows lub z powłoki Linuksa). Python 3.12 i środowisko wirtualne zarządza `uv`; uruchom raz `uv sync --all-extras` (dodatek `worker` zawiera parsery dokumentów potrzebne testom i sprawdzaniu typów; `make lint` i `make test` dodają go same).

**Dane testowe.** Dane w repozytorium są wyłącznie syntetyczne. Numery telefonów z puli 600 100 xxx, adresy e-mail i hosty w domenach zarezerwowanych (example.com, example.org), NIP-y i numery umów wymyślone. Żadnych nazw firm, numerów ani fragmentów z prawdziwych dokumentów. Prawdziwe dokumenty i zapytania do testu trafności zostają poza repozytorium (`make relevance DIR=… QUERIES=…` poza drzewem repo).

| Polecenie | Co robi |
|---|---|
| `make help` | Wypisuje wszystkie polecenia |
| `make lint` | `ruff`, `mypy`, kontrola granic modułów (`lint-imports`), `make lint-shell` i `make lint-workflows`: actionlint (ze shellcheck dla skryptów `run:`) na `.github/workflows/*.yml`, z obrazu Dockera przypiętego do digestu, więc Docker jest wymagany. Strukturę workflowów i `dependabot.yml` sprawdza też bez Dockera `tests/unit/test_github_config.py` (`make test`). Błąd YAML w workflow sprawia, że GitHub odrzuca cały plik i nie uruchamia żadnego zadania („Invalid workflow file”), więc nazwę kroku zawierającą `: ` albo ` #` ujmuj w cudzysłów |
| `make lint-workflows` | Tylko sprawdzenie workflowów przez actionlint |
| `make lint-shell` | Tylko shellcheck na `scripts/*.sh` (z tego samego przypiętego obrazu actionlint) |
| `make fmt` | Formatuje i naprawia automatycznie przez `ruff` |
| `make test` | Uruchamia testy `pytest` (testy integracyjne i wzorcowe wyszukiwania są pomijane) |
| `make test-clean` | `make test` ostatniego commita w czystym worktree gita (bez `.env`, `logs/` i plików lokalnych), jak w CI; uruchamiaj przed każdym pushem; oczekiwany koniec: `==> clean worktree: passed, nothing written into it` |
| `make smoke` | Test dymny produkcyjnego pliku Compose: buduje cztery obrazy (`linux/amd64`), uruchamia `docker-compose.yml` jako projekt `baza-wiedzy-smoke` na portach 18080/18443 z wygenerowanymi sekretami, migruje, wymaga `/ready` = 5 × `ok` oraz `worker` i `ocr-worker` w stanie `healthy` (i `/ready` 503 przy zatrzymanym `ocr-worker`), sprawdza izolację sieci (`worker` i `ocr-worker` sięgają do db i redis, do niczego poza nimi), sprawdza, że obraz app nie zawiera bs4 ani soupsieve, a worker ma soupsieve >= 4.0, potem tworzy admina awaryjnego `smoke-admin` z wygenerowanym hasłem i sprawdza przez proxy: panel admina bez sesji 303, złe hasło 401, logowanie 303, `/admin/users` i `/admin/audit` 200, wgranie małego PDF z tekstem i pliku TXT o nazwie `smoke Łódź.txt` (po 204) i oczekiwanie, aż worker przetworzy oba („gotowe”, najwyżej 2 minuty każdy), strony części 200, publikację TXT 303, jego pobranie (te same bajty; `application/octet-stream`, `nosniff`, `attachment` z nazwą ASCII i UTF-8, `CSP sandbox`), potem unikalną frazę w parametrach zapytania, `Referer` i `HX-Current-URL`, która nie może się pojawić w żadnym logu proxy, app, worker i db (a log proxy nie może zawierać nazwy pliku ani tokenu CSRF), wylogowanie 303. Na koniec sprząta wszystko. Dalej: skan rozpoznany w `ocr-worker` (znajdowany, z etykietą „tekst z OCR”, bez tekstu w logach), skan wstrzymany i „Uruchom OCR”, formularz wielu plików bez JavaScriptu i limity wgrywania, nowa wersja i jej publikacja, kategoria przypisana do TXT i znaleziona filtrem kategorii i fasetą, podgląd PDF (wyrenderowany przez workera w ciągu 2 minut, strona podglądu 200, obraz strony `image/webp` z `private, no-store` i `nosniff`, strona 99 404, jeden wpis audytu `document.preview`, nazwa pliku w żadnym logu), wersja 3 TXT trwale usunięta (błędne potwierdzenie 422, usunięcie 303, drugie kliknięcie 303, jej pobranie 404, plik zniknął z dysku, brak oczekującego usunięcia pliku, jeden wpis audytu `document.version_delete` bez tytułu i nazwy pliku, czysty `search-check`, nazwa pliku w żadnym logu kontenera). Oczekiwany koniec: `==> Smoke test passed: /ready 5 x ok, worker healthchecks, network isolation, login, admin panel, TXT, PDF and scan (OCR in ocr-worker; on hold + "Uruchom OCR") processed to "ready", multi-file form without JavaScript and upload limits, publish, search and download, new version and its publication, category filter and facet, hard deletion of a version, PDF preview, no search phrase in logs, logout` (około 2 minut przy zbuforowanych warstwach) |
| `make test-db` | Uruchamia testy integracyjne i wzorcowe wyszukiwania w Dockerze: jednorazowy PostgreSQL z `docker/db` na tmpfs i jednorazowy kontener testowy w prywatnej sieci Compose (`docker-compose.test.yml`); żaden port nie jest publikowany. Kontener testowy to etap `test` obrazu workera (LibreOffice, Tesseract; ADR-023) i uruchamia znaczniki `integration` i `tools`. Oczekiwany koniec (0.5.0): `326 passed` (nic pominiętego: Tesseract i LibreOffice są w obrazie; około 4 minut). Pierwsze uruchomienie buduje obraz testowy (około 2 minut) i pobiera pakiety Pythona do wolumenu Dockera |
| `make docs-check` | Sprawdza spójność dokumentacji angielskiej i polskiej |
| `make messages` | Wyciąga teksty interfejsu do `messages.pot` i aktualizuje polski katalog `messages.po`; potem uzupełnij nowe pozycje `msgstr` |
| `make up` / `make down` / `make logs` / `make build` | Uruchamia, zatrzymuje, pokazuje logi i buduje stos Dockera (wymaga Dockera) |
| `make migrate` | Stosuje migracje bazy w stosie dev (`baza-wiedzy migrate` w jednorazowym kontenerze `app`). Oczekiwany wynik: `Database schema is up to date (heads: core_0003, documents_0010, ingestion_0002, search_0003).` |
| `make revision branch=<gałąź> m="tekst"` | Tworzy pusty plik migracji w gałęzi rdzenia lub modułu (`core`, `search`, ...), na hoście, bez bazy |
| `make shell` | Powłoka w kontenerze `app` (wymaga Dockera) |
| `make probki DIR=<katalog>` | Zapisuje do katalogu syntetyczne pliki do ręcznego testu każdego formatu i przypadku błędu (TXT cp1250 i cp852, DOCX, DOC, PDF z tekstem, PDF skan, PDF zaszyfrowany, EML i MSG z załącznikami, pliki uszkodzone) z plikiem `OCZEKIWANE.txt` opisującym oczekiwany wynik każdego; podkatalog `wyszukiwanie/` zawiera korpus wyszukiwania (26 dokumentów polskich i angielskich, tych samych co w testach golden wyszukiwania, `tests/fixtures/search_corpus.py`), a `OCZEKIWANE-wyszukiwanie.txt` podaje ich docelowy stan (publikacja, szkic, archiwum) i zapytania z oczekiwanymi dokumentami; działa w obrazie testowym (LibreOffice dla DOC) |
| `make perf N=20000` | Wydajność wyszukiwania na N syntetycznych dokumentach (ręcznie, nigdy w CI; około 10 minut dla 20 000, godzina dla 100 000): jednorazowy PostgreSQL z ustawieniami produkcyjnymi (`docker-compose.perf.yml`), pełne indeksowanie prawdziwym indekserem, rozmiary, p50/p95 zapytań, `EXPLAIN (ANALYZE, BUFFERS)`, 10 równoczesnych wyszukiwań, ocena słownika bez polskich znaków. Wyniki w `perf-results/perf-N.md` i `.json` (ignorowane przez git); aktualne liczby są w [search.md](search.md#cel-wydajnościowy) |
| `make perf-ocr PAGES=50 [BEST=1]` | Szybkość, pamięć i jakość OCR na syntetycznych skanach (ręcznie, nigdy w CI; około 2 minut na wariant dla 50 stron): obraz testowy workera z limitami `ocr-worker` (`OCR_CPUS`, `OCR_MEMORY_LIMIT`, `OCR_JOBS`; można je nadpisać w wierszu polecenia), produkcyjne polecenie OCR; wypisuje strony na minutę dla jednego długiego dokumentu, p50/p95 na dokument 1–5 stron, trafność słów dla każdej wady, największy proces i szczyt pamięci wszystkich procesów OCR. `BEST=1` pobiera też modele tessdata_best 4.1.0 (pol, eng, osd) do `.perf-tessdata/` (ignorowany przez git, wypisuje ich SHA-256) i uruchamia to samo z nimi; obraz zostaje przy modelach Debiana „fast”. Wyniki: `perf-results/ocr-<data>.txt` (ignorowany przez git) |
| `make perf-preview DOCS=40` | Koszt podglądu stron na syntetycznych PDF (ręcznie, nigdy w CI; kilka minut): renderuje tekstowe PDF z 1–60 stronami i skany z 1–8 stronami produkcyjnym procesem potomnym, jeden procesor i 2 GB; wypisuje sekundy na dokument i stronę, KB na stronę i dokument oraz szacunek miejsca dla 1000 i 20 000 dokumentów. Wynik także w `perf-results/preview-*.txt` (nie jest commitowany) |
| `make restore-test` | Test odtwarzania (Test odtwarzania wyżej; także w CI): kopia syntetycznego projektu źródłowego, odmowy, odtworzenie do drugiego projektu, porównanie; to samo z wydaniem 0.6.0 (około 9 minut bez budowania obrazów) | `Restore test passed: backup N s, restore N s, whole test N s` |
| `make perf-backup N=20000` | Kopia i odtworzenie na N syntetycznych dokumentach (ręcznie, nigdy w CI; około 15 minut dla 20 000): czas i rozmiar kopii, czasy wyszukiwania w trakcie kopii, czas odtworzenia (RTO); wyniki w `perf-results/` | `# Backup and restore, 20000 synthetic documents` i cztery wiersze |
| `make update-test` | Test aktualizacji (także w CI): poprzednie wydanie (najnowszy tag przed HEAD, budowane z worktree git) wypełnione przez własny kod, odmowy `update.sh` (brak świeżej kopii 13, blokada zajęta 5), dry run, aktualizacja z `--backup` przy sondowaniu strony logowania, ta sama wersja ponownie (nic do zrobienia), `rollback.sh`, ponowna aktualizacja; dane, wyszukiwania trzech ról, wersje i podglądy porównywane po każdym kroku (około 3 minut bez budowania) | `Update test passed: update X -> Y took N s (with the backup), login page unavailable about N s; whole test N s` |
| `make perf-update N=20000` | Aktualizacja, wycofanie i ponowna aktualizacja na N syntetycznych dokumentach, z pomiarem czasu (ręcznie; podaj `UPDATE_TEST_WORK_DIR` na dysku z około 15 GB wolnego miejsca, tam trafia kopia) | trzy wiersze `…: N s; login page through the proxy unavailable N s; until /ready 5 x ok N s` |
| `make relevance DIR=<dokumenty> QUERIES=<plik> AS=<użytkownik> [TOP=5] [ONLY=1] [OCR=1]` | Ocena trafności na własnych dokumentach i zapytaniach na **lokalnym stosie deweloperskim** (najpierw `make up`; użytkownik musi istnieć i móc wgrywać). Wgrywa każdy plik z DIR jako szkic tego użytkownika (ponownie tylko nowe), czeka na przetworzenie, wykonuje każde zapytanie z pliku jako ten użytkownik i drukuje pierwsze TOP wyników z wynikiem, tytułem, nazwą pliku, miejscem trafienia i fragmentem; `ONLY=1` ukrywa inne dokumenty widoczne dla użytkownika. Plik zapytań: UTF-8, jedno zapytanie w linii, komentarze `#`, opcjonalnie `zapytanie => fragment oczekiwanego tytułu albo nazwy pliku` (OK/MISSING). **Repozytorium jest publiczne: DIR i QUERIES muszą być poza nim** (inaczej odmowa; typowe nazwy są w `.gitignore`); nigdy nie commituj, nie wklejaj ani nie załączaj wyniku. Szczegóły: [search.md](search.md#testy-wzorcowe-golden); czeka na OCR skanów, oznacza trafienia w tekście z OCR „(OCR)”, a `OCR=1` uruchamia duże skany wstrzymane |
| `make seed-samples` | Zarezerwowane na ładowanie syntetycznych dokumentów przykładowych (jeszcze niedostępne) |

Jeśli `make` jest niedostępny, uruchom te same narzędzia przez `uv run`, na przykład `uv run pytest`.

Znane ostrzeżenia (nieszkodliwe, sprawdzane przy miesięcznym przeglądzie zależności):
- `pytest`: `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated; install httpx2 instead.` Starlette 1.10 zapowiada zmianę klienta HTTP używanego przez `TestClient` FastAPI. Testy nie są dotknięte; wrócimy do tego, gdy FastAPI/Starlette opiszą zamiennik.
- `pytest`: `DeprecationWarning: tagMap is deprecated` / `typeMap is deprecated` z `ldap3/utils/asn1.py`: ldap3 2.9.1 używa starych nazw z `pyasn1`. Nieszkodliwe; wrócimy do tego, gdy ldap3 wyda poprawkę.
- `make up`: Caddy loguje `admin endpoint disabled`, `HTTP/2 skipped because it requires TLS` (dla serwera przekierowania na porcie 80) i `stapling OCSP` (certyfikat wewnętrzny). Wszystko oczekiwane.

Zależności: wersje są przypięte w `uv.lock`, a rozwiązywane są tylko wydania starsze niż `exclude-newer` (w `pyproject.toml`). Aktualizacje odbywają się w miesięcznym przeglądzie zależności albo, dla poprawek bezpieczeństwa, jako wyjątek; procedura jest w ADR-015 ([decisions.md](decisions.md)). Dependabot (`.github/dependabot.yml`) co miesiąc otwiera pull requesty dla SHA akcji GitHub, obrazów bazowych w Dockerfile'ach i obrazów w `docker-compose.yml` (tylko wydania starsze niż 14 dni) oraz pull requesty bezpieczeństwa dla paczek Pythona. Obrazy bazowe dostają tylko poprawki w ramach PostgreSQL 16.x i Python 3.12.x: przejście na nową wersję główną PostgreSQL (na przykład 18) albo pomocniczą Pythona (na przykład 3.13) to zaplanowana migracja z własnym ADR i procedurą (zrzut i odtworzenie bazy, ponowny spike słownika z testami wzorcowymi wyszukiwania, `reindex-search`, przegląd zależności), nigdy rutynowa aktualizacja. Dwutygodniowy cooldown Dependabota nie działa dla obrazów Dockera (rejestr nie podaje dat publikacji): w przeglądzie miesięcznym sprawdź każdy PR dla Dockera ręcznie (informacje o wydaniu nowego tagu, co najmniej dwa tygodnie od publikacji, zielone CI) przed scaleniem.

Alert bezpieczeństwa dla paczki Pythona, której Dependabot nie może podnieść z powodu `exclude-newer`: (1) oceń ekspozycję (czy podatny kod jest osiągalny w tej aplikacji? zapisz wniosek, najlepiej jako test); (2) odblokuj tylko tę paczkę: dodaj ją do `exclude-newer-package` w `[tool.uv]` w `pyproject.toml` z datą tuż po wydaniu z poprawką, potem `uv lock --upgrade-package <nazwa>`; (3) sprawdź `git diff uv.lock`: zmienić się może tylko ta paczka (i, jeśli nie da się inaczej, jej bezpośrednie zależności); (4) wpis w `### Security` w `[Unreleased]` obu dzienników zmian i linia w ADR-015; (5) `make lint test test-db docs-check smoke`; (6) usuń wyjątek przy najbliższym przeglądzie miesięcznym. Przykład: alert Dependabota #1 (`opentelemetry-api` 1.45.2) w ADR-015.

Lokalny stos: raz `cp .env.example .env` i ustaw `SECRET_KEY` na wygenerowaną wartość (aplikacja odrzuca wartość zastępczą); pozostałe wartości domyślne wystarczą do rozwoju. Potem `make build` i `make up`. `make up` buduje obrazy lokalnie (`docker-compose.dev.yml`), montuje `src/` w `app`, `worker` i `ocr-worker` i przeładowuje serwer WWW po zmianie. Otwórz `https://localhost`: certyfikat pochodzi z wewnętrznego CA Caddy, więc **przeglądarka pokaże ostrzeżenie o certyfikacie**; zaakceptuj je dla `localhost` (albo zaimportuj certyfikat główny: `docker compose cp proxy:/data/caddy/pki/authorities/local/root.crt .`). Z wiersza poleceń użyj `curl -k https://localhost/`. `http://localhost` odpowiada `301` na `https://localhost/`. Na maszynie z małą ilością pamięci (na przykład WSL2, które domyślnie dostaje połowę RAM-u hosta) obniż limity w deweloperskim `.env`: `POSTGRES_MAX_CONNECTIONS=20`, `DB_MEMORY_LIMIT=1g`, `WORKER_MEMORY_LIMIT=1536m`, `APP_MEMORY_LIMIT=512m`; pamięć dostępną dla Dockera sprawdzisz przez `docker info --format '{{.MemTotal}}'`. Wartości domyślne są dobrane pod serwer. Po pierwszym `make up` uruchom `make migrate`; potem `curl -k https://localhost/ready` zwraca `"status":"ok"` ze wszystkimi pięcioma sprawdzeniami `ok`. Utwórz lokalnego admina poleceniem `docker compose -f docker-compose.yml -f docker-compose.dev.yml exec app baza-wiedzy create-admin bw-admin` i zaloguj się na `https://localhost/login`. W dev `app`, `worker` i `ocr-worker` poddają się po 3 nieudanych startach (`restart: on-failure:3`) zamiast restartować się w nieskończoność; `make logs` pokazuje przyczynę. Serwer WWW przeładowuje się po zmianie kodu, worker nie: po zmianie kodu zadań uruchom `docker compose -f docker-compose.yml -f docker-compose.dev.yml restart worker ocr-worker`.

## Rozwiązywanie problemów

| Objaw | Prawdopodobna przyczyna | Co sprawdzić |
|---|---|---|
| `backup.sh` kończy się kodem 1, „original files are missing for versions that still exist” | Oryginał zniknął lub jest uszkodzony na wolumenie `storage` (błąd dysku, ręczne usunięcie) | Wyjście podaje identyfikatory dokumentów i wersji. Otwórz każdy dokument w aplikacji (`/documents/<ID dokumentu>`): jeśli istnieje nowsza wersja, usuń uszkodzoną; inaczej odtwórz jej plik z ostatniej dobrej kopii (`age -d … files.tar.age \| tar -x` tej jednej ścieżki do katalogu tymczasowego, skopiuj z powrotem pod tym samym kluczem). Do tego czasu każda kopia się nie udaje: poprzednia dobra zostaje najnowszą i nie jest rotowana |
| `backup.sh` kod 6, „not enough disk space” | Na dysku `BACKUP_DIR` brakuje miejsca na kolejną kopię | `df -h` dla `BACKUP_DIR`; `scripts/backup.sh prune --dry-run`; zmniejsz `BACKUP_KEEP_*` albo przenieś `BACKUP_DIR` na większy dysk |
| `backup.sh` kod 3, `"remote": "failed"` | Hak kopii zdalnej się nie udał (sieć, klucz SSH, pełny dysk zdalny) | `cat BACKUP_DIR/.remote.err`; uruchom hak ręcznie; kopia lokalna jest kompletna, następne uruchomienie skopiuje wszystko ponownie (rsync odbija `BACKUP_DIR`) |
| `backup.sh` kod 7, `"last_message": "inconsistent: …"` | Wersje były trwale usuwane w trakcie kopii i jej automatycznej drugiej próby (duże porządki, wycofywanie importu) | Nic nie jest uszkodzone i żadna kopia nie została zmieniona; uruchom `scripts/backup.sh` ponownie, gdy usuwanie się skończy |
| `restore.sh` kod 9 lub 8 | Projekt docelowy ma dane (9: i działa) — zwykle błędne `--project` albo `--env-file` | Sprawdź oba: odtworzenie obok działającej instalacji wymaga własnej nazwy projektu i pliku env. Na istniejącą instalację tylko po jej zatrzymaniu, z `--force-overwrite` (jej dane przepadają) |
| `restore.sh` kod 10 | Kopia pochodzi z innego wydania (schemat albo obraz db) | Ustaw `APP_VERSION` celu na `app_version` z `manifest.json`, odtwórz, potem zaktualizuj (Odtwarzanie) |
| `restore.sh` kod 1, `image … is not on this machine and cannot be pulled` | Brakuje obrazów wydania z `APP_VERSION` (usunięte, brak logowania do rejestru, serwer offline) | Sprawdź `IMAGE_PREFIX`, `APP_VERSION` i `docker login ghcr.io` albo wczytaj paczkę offline tego wydania; obrazu nie ma już nigdzie: `--any-db-image` z wydaniem o tym samym schemacie |
| `restore.sh` kod 1, `cannot read the migrations of release … from image …` | Obraz app się nie uruchamia albo jest starszy niż 0.6.0; przyczyna jest na końcu komunikatu | Uruchom polecenie podane w komunikacie; pobierz lub wczytaj obraz ponownie |
| `update.sh` lub `rollback.sh` kończy się kodem wyjścia | Sprawdzenie nie przeszło albo krok się nie zakończył (wyjście mówi który i co zrobić) | Tabela kodów wyjścia w Aktualizacja; przebieg jest w `logs/update.log`. Ponowne uruchomienie `update.sh` dla tej samej wersji jest bezpieczne |
| Po aktualizacji `/ready` mówi `no heartbeat for queue preview` | Nadal działa worker starego wydania (uruchomiony ręcznie ze starym plikiem Compose) | `docker compose up -d` z plikami wydania; `update.sh` odtwarza workery razem z `app` |
| Timer się nie uruchomił (rano brak nowej kopii) | Timer niezainstalowany lub niewłączony; serwer był wyłączony (`backup` nadrabia przy starcie) | `systemctl list-timers 'baza-wiedzy-*'` (LAST, NEXT), `systemctl status baza-wiedzy-backup.service` (kod wyjścia), `logs/backup.log`; ponownie `sudo scripts/install_schedule.sh` |
| `install_schedule.sh` kod 3 | Pora `SCHEDULE_*` nie jest poprawną składnią OnCalendar albo jednostka nie przechodzi sprawdzenia | Komunikat ją wskazuje; `systemd-analyze calendar '<wyrażenie>'` pokazuje, jak systemd czyta porę |
| Zabbix: pozycje `bazawiedzy.metric[…]` są „not supported” | `metrics.json` starszy niż 15 minut (timer metryk nie działa) albo go brak | `systemctl status baza-wiedzy-metrics.service`; uruchom ręcznie `sudo scripts/monitor.sh collect` (kod 1 wskazuje wartość, której nie odczytał, np. `could not read queue_ocr_waiting`, gdy Redis nie działa) |
| `restore_drill.sh` kod 1 | Najnowsza kopia nie odtworzyła się w projekcie testu | Najpierw przeczytaj wiersz ERROR z `restore.sh` w `logs/restore-drill.log`: brak obrazu to nie uszkodzona kopia (wiersze wyżej). W innym przypadku traktuj to jak uszkodzoną kopię, `scripts/backup.sh verify` tej kopii kluczem administratora, wykonaj nową kopię; samej instalacji to nie dotyczy |
| `restore_drill.sh` kod 6 | Za mało miejsca w katalogu Dockera na drugą instalację | Zwolnij miejsce; `logs/restore-drill.json` zachowuje ostatni sukces dla Zabbixa |
| `storage_cleanup.sh` kod 1 | `storage-cleanup` zgłosił hamulec (za dużo osieroconych plików) albo pliki, których nie da się usunąć | Zobacz jego wyjście w `logs/storage-cleanup.log` i wiersze o `storage-cleanup` powyżej |
| `restore.sh` zatrzymuje się na `storage-cleanup --dry-run` z `Versions without their original file: N` | Archiwum plików nie zostało odtworzone w całości (pełny dysk, uszkodzone archiwum) | Zwolnij miejsce albo weź inną kopię, potem uruchom ponownie z `--force-overwrite` |
| `backup.sh` kod 5 | Nadal działa inna kopia albo odtwarzanie, aktualizacja lub wycofanie projektu (albo wisi) | `ps aux \| grep -E 'backup\|restore\|update\|rollback'`; przerwane uruchomienie samo zwalnia blokadę (plik `/run/lock/baza-wiedzy-ops-<projekt>.lock` może zostać; to nie on jest blokadą) |
| Dokument jest „gotowe”, ale nie jest znajdowany | Niezaindeksowany (zdarzenie nie zostało dostarczone) albo użytkownik nie może go widzieć (cudzy szkic, zarchiwizowany, przetwarzanie zakończone błędem) | `docker compose exec app baza-wiedzy search-check`; potem `reindex-search --missing`; niedostarczone zdarzenia: `docker compose exec app baza-wiedzy events redeliver`, `docker compose logs worker \| grep outbox` |
| Wyszukiwanie pokazuje „Wyszukiwanie trwało zbyt długo” albo „posortowane według daty” | Bardzo ogólne zapytanie przekroczyło `SEARCH_TIMEOUT_MS` | Normalne dla pojedynczych bardzo częstych słów; częste przy zwykłych zapytaniach: obciążenie bazy (`docker compose exec db psql -U postgres -c 'SELECT count(*) FROM pg_stat_activity'`), pamięć `db`; zobacz [search.md](search.md#cel-wydajnościowy) |
| Wgrane pliki zostają w stanie „oczekuje” (`pending`) | Worker lub Redis nie działa albo zadanie przepadło, gdy Redis był niedostępny | `docker compose ps`, `docker compose logs worker redis`; gdy oba działają, restart workera (`docker compose restart worker`) albo `docker compose exec app baza-wiedzy reprocess --stuck` kolejkuje oczekujące wersje ponownie |
| Dokument wisi w stanie „przetwarzanie” | Worker został zabity w trakcie próby (limit pamięci, restart) | Odczekaj `INGEST_STALE_MINUTES` i zrestartuj workera albo `docker compose exec app baza-wiedzy reprocess --stuck`; w logu workera jest identyfikator wersji (`docker compose logs worker \| grep <id wersji>`) |
| „błąd”: „Nie rozpoznano kodowania tekstu…” | TXT w stronie kodowej innej niż UTF-8, Windows-1250, ISO-8859-2 (na przykład DOS CP852) | Zapisz plik w UTF-8 i wgraj go ponownie (ADR-022) |
| „błąd”: powtarzany „Chwilowy problem…”, potem „Przetwarzanie kilka razy nie powiodło się…” | Baza lub Redis niedostępne dłużej niż trwają ponowienia albo próby dłuższe niż `INGEST_TIME_LIMIT_SECONDS` | Usuń przyczynę (`docker compose logs worker`: klasa wyjątku dla wersji), potem „Przetwórz ponownie” albo `baza-wiedzy reprocess --failed` |
| „błąd”: „Przetwarzanie trwało dłużej niż limit czasu.” dla DOC lub PDF | LibreOffice albo proces potomny PDF przekroczył `LIBREOFFICE_TIMEOUT_SECONDS` / `INGEST_CHILD_TIMEOUT_SECONDS` w każdej próbie (bardzo duży lub uszkodzony plik, przeciążony serwer) | `docker compose logs worker \| grep <id wersji>` (`IsolationTimeout`); jeśli plik jest prawidłowy, zwiększ limit w `.env`, `docker compose up -d worker`, potem „Przetwórz ponownie” |
| „błąd”: „…zabezpieczony hasłem…” | PDF, DOC albo DOCX zabezpieczony hasłem | Wgraj kopię bez hasła; aplikacja nigdy nie pyta o hasła |
| `baza-wiedzy events redeliver` zgłasza nieudane dostarczenia | Handler zdarzenia zgłasza wyjątek (klasa wyjątku w logu) | Popraw handler (błąd w kodzie: zgłoś go), uruchom polecenie ponownie; wpisy czekają do skutecznego dostarczenia |
| „OCR nieudany”: „OCR trwał dłużej niż limit czasu…” | Bardzo duży lub słabej jakości skan, wolny serwer | `docker compose logs ocr-worker` (`ocr: failed … reason=timeout`); zwiększ `OCR_TIMEOUT_SECONDS`, `docker compose up -d ocr-worker`, potem „Uruchom OCR ponownie” |
| „OCR w kolejce” nie rusza dalej | `ocr-worker` nie działa albo Redis zgubił wiadomość | `docker compose ps ocr-worker`, `docker compose logs ocr-worker`; `docker compose restart ocr-worker` wysyła utracone wiadomości ponownie |
| „OCR nieudany”: „OCR został przerwany…” | `ocr-worker` zabity w trakcie OCR (brak pamięci: `docker inspect <kontener ocr-worker> --format '{{.State.OOMKilled}}'`) | Zwiększ `OCR_MEMORY_LIMIT` albo zmniejsz `OCR_JOBS`, potem „Uruchom OCR ponownie” |
| Użytkownicy AD widzą „Logowanie kontem firmowym jest chwilowo niedostępne” | Kontrolery domeny nieosiągalne, problem z certyfikatem albo odrzucone konto serwisowe (audyt `auth.ad_unavailable`, `reason`) | `docker compose logs app \| grep 'Active Directory'`; `docker compose exec app baza-wiedzy ad-check`; przy `tls`: `openssl s_client -connect <dc>:636 -CAfile secrets/ldap/ca.pem` i nazwa hosta w `LDAP_URI`. Admin awaryjny dalej działa |
| `app` kończy się komunikatem `Active Directory configuration: ...` | `LDAP_ENABLED=true` przy niepełnej konfiguracji (brak pliku CA, adres `ldap://`, pusty bind DN) | Popraw zmienną wskazaną w komunikacie albo ustaw `LDAP_ENABLED=false` |
| Jeden użytkownik AD nie może się zalogować, inni mogą | Złe hasło, konto wyłączone lub wygasłe w AD, nazwa zajęta przez konto lokalne, nazwa poza `LDAP_BASE_DN` | `docker compose exec app baza-wiedzy ad-check --user <nazwa> --password`; audyt `auth.login_failed` `reason`; `docker compose logs app` pod kątem `AD login refused` |
| Odmienione słowa nie są znajdowane | Słownik niezaładowany lub indeks nieprzebudowany | `SELECT ts_lexize('pl_hunspell','faktury');`, uruchom `reindex-search` |
| `/ready` nie działa po aktualizacji | Migracja nie została zastosowana | `docker compose run --rm app baza-wiedzy migrate`, potem sprawdź `update.log` |
| Pełny dysk | Backupy lub pliki pochodne | Sprawdź `backups/`, ustawienia retencji |
| `could not open dictionary file ".../pl_pl.dict"` | Baza działa na zwykłym obrazie `postgres` zamiast obrazu `db` projektu | `docker compose images db`; przebuduj lub pobierz obraz `db` |
| `app` kończy się komunikatem `SECRET_KEY is missing or too weak` | `SECRET_KEY` krótszy niż 32 znaki albo wartość zastępcza | Wygeneruj klucz (zob. Konfiguracja), wpisz do `.env`, `docker compose up -d app` |
| „Zbyt wiele nieudanych prób” (HTTP 429) przy logowaniu | Blokada po nieudanych logowaniach dla nazwy i/lub adresu | Odczekaj `LOGIN_LOCKOUT_MINUTES` albo `docker compose exec app baza-wiedzy unlock-login --user <nazwa>` / `--ip <adres>` |
| `docker compose up`: `Pool overlaps with other one on this address space` | `DOCKER_SUBNET` koliduje z inną siecią Dockera albo trasą | Wybierz inne `DOCKER_SUBNET` i `PROXY_IP` (Konfiguracja) |
| Strona 403 „Żądanie odrzucone” | Strona otwarta długo, w międzyczasie zmiana `SECRET_KEY` albo nowa sesja, albo zablokowane żądanie z innej witryny | Odśwież stronę i powtórz czynność; powód jest w logu: `docker compose logs app \| grep 'CSRF check refused'` (`missing_token` przy każdym wysłaniu jednego formularza = błąd szablonu, zgłoś go) |
| Wgranie kończy się komunikatem „Plik jest większy niż dozwolony rozmiar” albo „Pliki są razem większe…” (413) albo stroną proxy „Za duże żądanie” | Plik większy niż `MAX_UPLOAD_MB`, pliki razem większe niż `UPLOAD_MAX_TOTAL_MB` albo `MAX_REQUEST_MB` (proxy) mniejszy | Wgraj w częściach albo zwiększ limity w `.env` (`MAX_REQUEST_MB` = `UPLOAD_MAX_TOTAL_MB` + 1), `docker compose up -d proxy app`. Log proxy ma odmowę jako `"status":413` dla `/documents/upload`. Klient, który wysyła dalej po odmowie, może zobaczyć zamknięte połączenie zamiast strony (curl: kod 92, 55 albo 56); przeglądarka ze sprawdzeniem w formularzu (JavaScript) w ogóle nie wysyła takiego formularza |
| `storage-cleanup` zgłasza `still failing: N` | Pliku usuniętej wersji nie udało się usunąć (uprawnienia na wolumenie `storage`, błędy dysku); log aplikacji pokazuje `storage: file not removed, kept for storage-cleanup: key=… error=…` | Usuń przyczynę (`docker compose exec app ls -l /data/storage/originals`), potem ponownie `docker compose exec app baza-wiedzy storage-cleanup`; wiersze zostają w `doc_file_deletions`, dopóki plik nie zniknie |
| W `/data/storage/.incoming` gromadzą się pliki | Przerwane wgrania (zamknięta przeglądarka, restart aplikacji) | Nieszkodliwe; usuwane po godzinie przy następnym wgraniu albo od razu: `docker compose exec app baza-wiedzy storage-cleanup` (oczekiwane: `Removed N orphaned incoming file(s) ...`) |
| Aplikacja nie startuje: `module ... requires ...` | `ENABLED_MODULES` zawiera moduł bez modułu, od którego zależy | Dodaj wymagany moduł do `ENABLED_MODULES` w `.env` albo usuń moduł zależny |

## Uwagi bezpieczeństwa dla operatorów

- Wystawione są tylko porty 80/443. Baza i Redis nie są osiągalne z sieci; Redis wymaga też hasła (`REDIS_PASSWORD`).
- `worker`, `ocr-worker`, `db` i `redis` są wyłącznie w wewnętrznej sieci Dockera `backend` (bez drogi do internetu, bez rozwiązywania publicznych nazw); `app` jest w niej i w `default` (dostęp z proxy, wychodzące LDAPS do Active Directory). Healthchecki działają wewnątrz kontenerów i zmiana ich nie dotyczy; `scripts/offline_bundle.sh` wymienia tylko obrazy i nie wymaga zmian; przyszły `update.sh` (Faza 6) uruchamia `docker compose`, który tworzy albo aktualizuje obie sieci. Sprawdzenie: `make smoke` („Network isolation”) albo na serwerze `docker compose exec worker python -c "import socket; socket.create_connection(('1.1.1.1', 443), 3)"` musi się skończyć `OSError` (sieć nieosiągalna).
- Kontenery działają bez roota: `app`, `worker` i `ocr-worker` jako uid 10001, `proxy` jako uid 10002 (nasłuch 8080/8443 wewnątrz, bez capabilities), `db` i `redis` przechodzą na własnych użytkowników po starcie. `app`, `worker`, `ocr-worker` i `proxy` odrzucają wszystkie capabilities Linuksa; wszystkie usługi mają `no-new-privileges`.
- Logi Dockera są rotowane: najwyżej 5 plików × 10 MB na kontener.
- Logi nigdy nie zawierają wyszukiwanych fraz, treści dokumentów, nazw plików ani tematów maili (ADR-025): log proxy usuwa parametry zapytania, `Referer`, `HX-Current-URL`, cele przekierowań, `Content-Disposition` i `X-CSRF-Token`; log dostępu aplikacji usuwa parametry zapytania; błędy bazy są logowane tylko z typem i SQLSTATE. Żądanie wygląda więc w logu proxy jak `"uri":"/documents?[removed]"`. Jeśli dodajesz własne zbieranie logów (na przykład kolejne proxy przed tym), skonfiguruj to samo; `make smoke` to sprawdza. Przeglądarki zapisują adresy wyszukiwań we własnej historii; to jest poza serwerem.
- `.env` i backupy zawierają sekrety i dane osobowe; ogranicz uprawnienia.
- Regularnie aktualizuj obrazy bazowe (nowe wydanie je przebudowuje).
- Nie dawaj aplikacji dostępu do `docker.sock`; aktualizacje robi się z hosta.
