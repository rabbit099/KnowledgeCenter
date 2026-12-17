# Pierwsza instalacja na serwerze (runbook)

> Dotyczy: v0.7.0 · Ostatnia aktualizacja: 2026-12-17

Od pustej maszyny wirtualnej do monitorowanej instalacji z kopiami, krok po kroku. Każdy krok jest oznaczony **[człowiek]** (decyzja, sekret albo sprawdzenie, które może wykonać tylko osoba) albo **[skrypt]** (pracę wykonuje polecenie z tego repozytorium; osoba je uruchamia i czyta wynik). Szczegóły każdego ustawienia są w [deployment-operations.md](deployment-operations.md); ta strona podaje kolejność. Nazwy w nawiasach ostrych to symbole zastępcze: prawdziwe nazwy hostów, adresy i hasła nie mają miejsca w tym repozytorium.

Czas: około pół dnia, większość to czekanie na administratora AD i certyfikat.

## Zanim zaczniesz

**[człowiek]** Zbierz przed pierwszym poleceniem:

| Co | Od kogo | Używane w kroku |
|---|---|---|
| VM: 4 vCPU, 8 GB RAM, Ubuntu Server 24.04 LTS; dysk na dane (oryginały + około 30 %), osobny dysk lub montowanie dla `BACKUP_DIR` (17 kopii, zobacz Backup) | administrator wirtualizacji | 1 |
| Nazwa DNS aplikacji (`PUBLIC_HOSTNAME`), np. `<baza.example.org>` | administrator DNS | 4, 5 |
| Certyfikat TLS i klucz dla tej nazwy z wewnętrznego CA (PEM; łańcuch w `cert.pem`) | administrator CA / domeny | 5 |
| Dane AD: hosty LDAPS, certyfikat CA, konto serwisowe, base DN, DN trzech grup, konta testowe | administrator AD (lista w auth-and-permissions.md) | 9 |
| Host kopii dostępny przez SSH, katalog na kopie | administrator kopii | 10 |
| Dwie pary kluczy age (administratora i zapasowa), wykonane na komputerze administratora, nie na serwerze | ty | 10 |
| Token GitHub wyłącznie z `read:packages` (albo paczka offline wydania) | konto GitHub z dostępem do odczytu | 3 |
| Serwer lub proxy Zabbixa, który widzi VM | administrator monitoringu | 13 |

## 1. System operacyjny i Docker

**[człowiek]** Zainstaluj Ubuntu Server 24.04 LTS (minimalny, OpenSSH), ustaw strefę czasową (`timedatectl set-timezone Europe/Warsaw`; aplikacja i tak zapisuje UTC) i aktualizacje (`unattended-upgrades`). Zainstaluj Docker Engine 29 lub nowszy z wtyczką compose z repozytorium apt Dockera (docs.docker.com, „Install Docker Engine on Ubuntu”) oraz narzędzia potrzebne skryptom:

```
sudo apt-get install -y git age util-linux curl logrotate
docker version --format '{{.Server.Version}}'            # 29.x lub nowszy
docker info -f '{{.DriverStatus}}'                       # io.containerd.snapshotter.v1 (magazyn obrazów containerd)
docker compose version
```

Polecenia poniżej uruchamia tylko administrator z `sudo`; członkostwo w grupie `docker` jest równoważne rootowi.

## 2. Katalog instalacji: checkout git na tagu wydania

**[człowiek]** Katalog instalacji to checkout publicznego repozytorium **na tagu wydania** (ADR-043; `update.sh` odmawia czegokolwiek innego):

```
sudo git clone --branch v0.7.0 https://github.com/<właściciel>/baza-wiedzy.git /srv/baza-wiedzy
cd /srv/baza-wiedzy && git describe --tags              # v0.7.0
```

Serwer offline: zamiast tego rozpakuj `baza-wiedzy-release-0.7.0.tar.gz` z paczki offline (deployment-operations.md, Serwer offline).

## 3. Dostęp do obrazów

**[człowiek]** Albo zaloguj się do GHCR tokenem z `read:packages` (`echo "<token>" | sudo docker login ghcr.io -u <użytkownik-github> --password-stdin` → `Login Succeeded`; dane logowania zostają w `/root/.docker/config.json`), albo wczytaj paczkę offline (`sha256sum -c` i `docker load`, deployment-operations.md, Serwer offline). Odnów token przed wygaśnięciem.

## 4. `.env` i sekrety

**[człowiek]** `sudo cp .env.example .env && sudo chmod 600 .env`, potem edytuj `.env`:

- `APP_VERSION=0.7.0`, `IMAGE_PREFIX=ghcr.io/<właściciel>/baza-wiedzy`, `PUBLIC_HOSTNAME`, `APP_NAME`.
- Sekrety, każdy wygenerowany od nowa (nigdy powtórnie używany, nigdzie niezapisany poza `.env` i sejfem haseł): `SECRET_KEY`, `POSTGRES_PASSWORD`, `APP_DB_PASSWORD`, `REDIS_PASSWORD`, np. `openssl rand -base64 36`.
- `DOCKER_SUBNET`, `BACKEND_SUBNET`, `PROXY_IP` tylko wtedy, gdy wartości domyślne kolidują z sieciami firmy.
- `BACKUP_DIR` (poza `/srv/baza-wiedzy`), `BACKUP_AGE_RECIPIENTS`, `BACKUP_REMOTE_CMD` (krok 10).

**[człowiek]** Przechowuj kopię `.env` w firmowym sejfie haseł: nie ma jej w żadnej kopii zapasowej (deployment-operations.md, Odtwarzanie: lista sekretów i skutki ich utraty).

## 5. TLS z wewnętrznym CA

**[człowiek]** `TLS_MODE=files` w `.env`, potem:

```
sudo mkdir -p secrets/tls
sudo cp <certyfikat z łańcuchem>.pem secrets/tls/cert.pem && sudo cp <klucz>.pem secrets/tls/key.pem
sudo chown -R 10002:10002 secrets/tls && sudo chmod 400 secrets/tls/*.pem   # proxy działa jako uid 10002
openssl x509 -in secrets/tls/cert.pem -noout -subject -enddate              # nazwa i data wygaśnięcia
```

Wpisz datę wygaśnięcia do kalendarza. Let's Encrypt (`TLS_MODE=acme`) to alternatywa, gdy nazwa jest publiczna (otwarte pytanie 3 w decisions.md).

## 6. Uruchomienie i migracja

**[skrypt]** Obrazy, start, schemat:

```
sudo docker compose pull                          # offline: pomiń (obrazy wczytane w kroku 3)
sudo docker compose up -d                         # offline: dodaj --pull never
sudo docker compose run --rm app baza-wiedzy migrate
curl -sk https://<PUBLIC_HOSTNAME>/ready          # {"status":"ok", ... 5 sprawdzeń "ok"}
```

Worker czeka na migrację i do tego czasu loguje `waiting for database migrations`. `/ready` z 503: tabela w Monitoring w deployment-operations.md podaje działanie dla każdego sprawdzenia.

## 7. Administrator awaryjny

**[człowiek]** `sudo docker compose exec app baza-wiedzy create-admin <bw-admin>` (pyta dwa razy; 14–256 znaków). Zapisz hasło w sejfie; to lokalne konto służy do sytuacji awaryjnych (AD nie działa), nie do codziennej pracy. Zaloguj się na `https://<PUBLIC_HOSTNAME>/login` i otwórz panel administracyjny.

## 8. Ustawienia w panelu administracyjnym

**[człowiek]** Kategorie, role (Admin, Publisher, Reader już istnieją), ustawienia. Nic tutaj nie wymaga polecenia.

## 9. Active Directory przez LDAPS

**[człowiek]** Wykonaj auth-and-permissions.md, „Test na prawdziwym Active Directory”, kroki 1–11 (pliki w `secrets/ldap/`, `.env`, `baza-wiedzy ad-check`, mapowanie grup w panelu, logowania kont testowych, grupy zagnieżdżone, przypadki błędów, audyt). Na końcu konta testowe są usuwane.

## 10. Kopie: klucze, miejsce docelowe, pierwsza kopia

1. **[człowiek]** Na komputerze administratora: `age-keygen -o admin.key`, `age-keygen -o spare.key` (zapasowy idzie offline, np. do sejfu na papierze lub pendrivie). Na serwer trafiają tylko klucze publiczne: `/etc/baza-wiedzy/backup-recipients.txt` (root, 644), po jednym `age1…` w wierszu.
2. **[człowiek]** Kopia poza maszynę: klucz SSH roota, który może pisać tylko do katalogu kopii na hoście kopii, oraz `BACKUP_REMOTE_CMD` w `.env` (przykład w deployment-operations.md, Backup).
3. **[skrypt]** `sudo scripts/backup.sh --dry-run`, potem `sudo scripts/backup.sh` → `backup … done`, `status.json` z `"last_exit_code": 0` i `"remote": "ok"`.
4. **[człowiek]** Na komputerze administratora, z kopią kopii: `scripts/backup.sh verify <katalog> --identity admin.key` → OK.

## 11. Pierwszy test odtwarzania

**[skrypt]** Udowodnij, że kopia się odtwarza, zanim ktokolwiek będzie na niej polegał. Z okresowym testem odtwarzania (zalecane, gdy maszyna ma na to dysk): utwórz klucz testu i uruchom test jak w deployment-operations.md, „Okresowy test odtwarzania” — `scripts/restore_drill.sh` odtwarza najnowszą kopię do `baza-wiedzy-drill` obok instalacji, sprawdza `/ready` i liczby, po czym ją usuwa. Bez niego: raz odtwórz kopię na drugiej, pustej VM (deployment-operations.md, „Odtworzenie na pustej maszynie (runbook)”) i powtarzaj to co kwartał.

## 12. Harmonogram i rotacja logów

**[skrypt]** `sudo scripts/install_schedule.sh --dry-run`, potem bez `--dry-run` (dodaj `--with-restore-drill`, jeśli krok 11 użył klucza testu). `systemctl list-timers 'baza-wiedzy-*'` pokazuje kopię o 02:15, sprzątanie w niedzielę i metryki co 5 minut. Szczegóły: deployment-operations.md, „Harmonogram i rotacja logów”.

## 13. Zabbix

**[człowiek]** Zainstaluj agenta Zabbix 2, dodaj `/etc/zabbix/zabbix_agent2.d/baza-wiedzy.conf` z wierszem `UserParameter`, utwórz pozycje HTTP agent dla `/ready` i wyzwalacze z deployment-operations.md, „Monitoring” → „Zabbix”. Sprawdzenie: `sudo -u zabbix /srv/baza-wiedzy/scripts/monitor.sh get ready_ok_checks` → `5` oraz jeden celowy alarm (np. `sudo docker compose stop ocr-worker` na 5 minut, potem `start`).

## Lista kontrolna po instalacji

**[człowiek]** Odhacz każdy wiersz, zanim użytkownicy dostaną adres:

| ✓ | Sprawdzenie | Jak |
|---|---|---|
| ☐ | Wydanie i checkout się zgadzają | `git describe --tags` = `v<APP_VERSION>`, `git status` czysty |
| ☐ | `/ready` 5 × `ok` przez proxy, certyfikat zaufany przez przeglądarki | `curl https://<PUBLIC_HOSTNAME>/ready` bez `-k` |
| ☐ | Hasło administratora awaryjnego w sejfie, kopia `.env` w sejfie | — |
| ☐ | Logowania AD trzech ról działają; konta testowe usunięte | auth-and-permissions.md, „Test na prawdziwym Active Directory”, krok 11 |
| ☐ | Kopia wykonana z `remote: ok`; zweryfikowana kluczem administratora | `scripts/backup.sh status` |
| ☐ | Odtwarzanie przetestowane (test okresowy albo druga VM) | `logs/restore-drill.json` albo notatki |
| ☐ | Timery aktywne, widać następne uruchomienie | `systemctl list-timers 'baza-wiedzy-*'` |
| ☐ | Reguła rotacji logów jest na miejscu | `sudo logrotate -d /etc/logrotate.d/baza-wiedzy` |
| ☐ | Zabbix odbiera `/ready` i metryki; testowy alarm dotarł | Zabbix „Latest data” |
| ☐ | Nic nie nasłuchuje poza 80/443 (i SSH) | `sudo ss -tlnp` |
| ☐ | Wgranie, OCR skanu, wyszukiwanie i pobranie działają jako Publisher i Reader | user-guide.md |
| ☐ | Daty wygaśnięcia certyfikatu, tokenu i hasła konta serwisowego w kalendarzu | — |
