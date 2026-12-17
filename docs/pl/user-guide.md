# Przewodnik użytkownika — wgrywanie i wyszukiwanie

> Dotyczy: v0.7.0 · Ostatnia aktualizacja: 2026-12-17

Jak wgrywać dokumenty, jak je znajdować, co wyszukiwanie potrafi, a czego nie, kto widzi co i co uruchamia administrator. Szczegóły techniczne (indeksy, ranking, pomiary): [search.md](search.md).

## Dla użytkowników

### Wgrywanie dokumentów

„Moje dokumenty” → „Wgraj dokumenty” (wymaga uprawnienia do wgrywania; mają je Publikujący i Administrator).

1. Wybierz jeden albo kilka plików (PDF, DOCX, DOC, TXT, EML, MSG) w polu plików albo przeciągnij je na pole „…albo przeciągnij pliki tutaj”. Strona pokazuje listę wybranych plików i ostrzega przed wysłaniem, gdy jest ich za dużo (naraz najwyżej 50), gdy są razem za duże (najwyżej 500 MB) albo gdy któryś plik ma ponad 50 MB (ten zostanie odrzucony). To wartości domyślne; administrator może ustawić inne, a formularz pokazuje obowiązujące.
2. „Tytuł” działa tylko przy wgrywaniu jednego pliku; przy kilku plikach tytułem jest nazwa pliku (mail: jego temat).
3. Kliknij „Wgraj”. Jeden plik: przechodzisz na jego stronę („Plik został wgrany…”). Kilka plików: przechodzisz do „Moje dokumenty” z tabelą „Wynik wgrywania”: przy każdym pliku „wgrano” (odnośnik do dokumentu), „możliwy duplikat” albo „odrzucono” z powodem (za duży, zły typ, pusty, więcej plików niż dozwolone) oraz podsumowanie, np. „Wgrano: 10 · pominięto: 1”.
4. Możliwy duplikat to plik o treści identycznej z dokumentem, który już widzisz. Nie jest wgrywany, dopóki nie zdecydujesz: „Wgraj mimo to” go wgrywa, „Pomiń” go odrzuca. Decydujesz dla każdego pliku osobno; pozostałe pliki są już wgrane i nic nie trzeba wybierać ponownie. Pliki bez decyzji są usuwane po 24 godzinach.
5. Odrzucony plik nigdy nie zatrzymuje pozostałych. Wgraj go ponownie po usunięciu przyczyny.
6. Każdy nowy dokument jest szkicem, który widzisz tylko Ty i administratorzy; przetwarzanie (wyciąganie tekstu, OCR skanów) odbywa się w tle.
7. Skany: strony z tekstem są wyszukiwalne zaraz po przetworzeniu; zeskanowane strony czekają na OCR, co widać obok „wymaga OCR”: „OCR w kolejce” (dokumenty z mniejszą liczbą stron idą pierwsze), „OCR w toku”, potem „gotowe” z „tekst z OCR”. Dokument z więcej niż 30 zeskanowanymi stronami czeka jako „OCR wstrzymany (duży dokument)”: kliknij „Uruchom OCR”, kiedy Ci pasuje. „Anuluj OCR” go zatrzymuje; „OCR nieudany” pokazuje przyczynę i „Uruchom OCR ponownie”. „OCR pominięty (za dużo stron)” (ponad 200 zeskanowanych stron) nie ma przycisku: poproś administratora. „OCR nieuruchomiony” oznacza skany wgrane przed wersją 0.5.0, których administrator jeszcze nie uruchomił. Numery odczytane ze skanu sprawdzaj w oryginale.

Wgrywanie działa także z wyłączonym JavaScriptem (bez przeciągania i bez sprawdzania przed wysłaniem).

**Nowa wersja** („Wgraj nową wersję” na stronie dokumentu; właściciel albo administrator): wybierz plik i opcjonalnie wpisz, co się zmieniło (notatkę widzą tylko osoby z dostępem do historii wersji). Dokument zachowuje tytuł, adres i stan. Jeśli jest opublikowany, czytelnicy widzą i znajdują opublikowaną wersję, dopóki nie opublikujesz nowej: strona pokazuje „Nowsza wersja (N) czeka na publikację”, a „Moje dokumenty” – „nowsza wersja czeka na publikację”. Dokument zarchiwizowany nie dostaje nowych wersji (najpierw go przywróć); plik identyczny z wersją tego samego dokumentu jest odrzucany; plik identyczny z innym dokumentem czeka na „Wgraj mimo to” / „Pomiń”.

**Wersje** (tabela „Wersje”, dla właściciela i administratorów): każda wersja z numerem, datą, osobą, która ją wgrała, plikiem, przetwarzaniem i notatką; „Pobierz” pobiera tę wersję; „Opublikuj tę wersję” sprawia, że czytelnicy widzą właśnie ją. Żeby wrócić do starszej wersji, opublikuj ją ponownie: nic nie jest kopiowane, numery zostają. Wyszukiwanie pokazuje opublikowaną wersję w ciągu kilku sekund (zwykle poniżej sekundy). W tym krótkim czasie przywróconej starszej wersji może brakować w wynikach wyszukiwania; strona dokumentu i pobieranie działają od razu.

**Tytuł i opis** („Edytuj tytuł i opis”): te same osoby co przy nowych wersjach. Opis jest widoczny na stronie dokumentu; wyszukiwanie go nie przeszukuje. Nowy tytuł wyszukiwanie znajduje kilka sekund później.

**Kategorie** (w tym samym formularzu, „Edytuj tytuł, opis i kategorie”; te same osoby): zaznacz dowolnie wiele kategorii z listy prowadzonej przez administratorów. Każdy, kto widzi dokument, widzi jego kategorie: na stronie dokumentu i jako etykiety w wynikach wyszukiwania. Zmiana działa w wyszukiwaniu od razu (bez ponownego indeksowania).

**Podgląd plików PDF**: na stronie dokumentu PDF przycisk „Podgląd” pokazuje jego strony jako obrazy w przeglądarce (pierwsze 30 stron; dłuższy plik to zaznacza, a resztę zawiera pobranie). Zaraz po wgraniu strona przez kilka sekund mówi „Podgląd jest przygotowywany”. „Podgląd niedostępny” oznacza plik chroniony hasłem, uszkodzony albo zbyt wymagający; pobierz go zamiast tego. Inne formaty (Word, e-mail, tekst) nie mają podglądu. Kto może pobrać wersję, może ją podejrzeć; otwarcie podglądu trafia do dziennika audytu tak jak pobranie.

### Wyszukiwanie

Pole wyszukiwania jest na stronie głównej i pod „Szukaj”. Wpisz co najmniej 2 i najwyżej 200 znaków i naciśnij Enter.

| Wpisz | Znajduje |
|---|---|
| `umowa serwisowa` | dokumenty zawierające **wszystkie** słowa, w dowolnej formie („umowy serwisowej”, „umowie”) |
| `"zasady bezpieczeństwa"` | dokładną frazę: słowa obok siebie w tej kolejności |
| `faktura -korekta` | dokumenty z „faktura” i **bez** „korekta” w całym dokumencie |
| `faktura or rachunek` | dokumenty z jednym z tych słów (`or` po angielsku, małymi literami) |

Wielkość liter nie ma znaczenia. Bardzo częste słowa („i”, „w”, „the”) nie pomagają: są w prawie każdym dokumencie, więc zapytanie złożone tylko z nich znajduje niemal wszystko; dodaj konkretne słowo.

### Odmiana i języki

Polskie i angielskie słowa są znajdowane w każdej formie: `umowa` znajduje „umowy”, „umowie”, „umów”; `invoice` znajduje „invoices”; `Łódź` znajduje „w Łodzi”. Dokument może być w obu językach; każdy fragment jest przeszukiwany w obu. Nazwiska i słowa spoza słownika są znajdowane w formie zapisanej w tekście.

### Numery, kody i adresy

Numery i kody są znajdowane z separatorami i bez:

| Wpisz | Znajduje też |
|---|---|
| `7251801126` albo `725-18-01-126` | NIP zapisany w dowolny z tych sposobów |
| `17/2026` | „UM/17/2026” (fragment między separatorami) |
| `600 100 200`, `600100200`, `+48 600 100 200` | ten sam numer telefonu zapisany w dowolny z tych sposobów |
| `IT002` albo `IT-002`, `EX-PVE0` | kody i nazwy serwerów |
| `example.com`, `ksiegowosc@example.com` | adresy w tej domenie, dokładny adres |
| `192.168.10.25`, `192.168.10` | adres, adresy w tej sieci |

Numery muszą być dokładne: `FV/2026/11/0042` nigdy nie znajdzie `…0043`.

### Wyniki

Wyniki są grupowane po dokumencie, od najlepszego (trafienie w tytule albo temacie maila jest wyżej niż w nazwie pliku albo nadawcy, a to wyżej niż w treści). Każdy wynik pokazuje:
- tytuł (link do strony dokumentu, gdzie można pobrać plik);
- typ, nazwę pliku, datę (mail: data wysłania, pozostałe: data wgrania) oraz, dla użytkowników pracujących z cudzymi dokumentami, autora;
- gdzie jest najlepsze trafienie („strona 7”, „załącznik: umowa.pdf › strona 2”) i fragment z podświetlonymi słowami; „Dopasowanie w tytule, nazwie pliku albo nagłówkach maila”, gdy pasowały tylko one;
- „tekst z OCR”, gdy trafienie jest w tekście odczytanym ze skanu: słowa, a zwłaszcza numery, mogą tam zawierać błędy rozpoznania, więc sprawdzaj je w oryginale (przy tych samych słowach dokument z prawdziwym tekstem jest wyżej niż skan);
- „szkic” albo „zarchiwizowany”, gdy dokument nie jest opublikowany;
- kategorie dokumentu jako etykiety.

Strona podaje, ile dokumentów znaleziono; 20 na stronę, linki do stron na dole, najwyżej 50 stron (aby zobaczyć dalej, doprecyzuj zapytanie).

### Filtry i sortowanie

Pod „Filtry i sortowanie”: typ pliku (PDF, Word, e-mail, tekst), język tekstu, data od/do, „Pokaż zarchiwizowane” (tylko dla osób, które mogą widzieć zarchiwizowane), sortowanie według trafności albo daty (od najnowszych). Filtr autora widzą tylko użytkownicy pracujący z cudzymi dokumentami (Admin i role publikujące albo edytujące cudze dokumenty). Kategoria („Kategoria (dowolna z wybranych)”): dokumenty z dowolną z zaznaczonych kategorii; „bez kategorii” znajduje dokumenty bez kategorii i działa tylko wtedy, gdy nie zaznaczono żadnej kategorii. Nad wynikami „Kategorie w wynikach” liczy znalezione dokumenty w każdej kategorii, ze wszystkich stron wyników (tylko dokumenty, które możesz widzieć); kliknięcie zawęża wyniki do tej kategorii, „wszystkie kategorie” usuwa filtr. Każdy filtr jest częścią adresu strony, więc wyszukiwanie można zapisać w zakładkach albo wysłać koledze (który zobaczy tylko to, do czego ma prawo).

### Czego wyszukiwanie nie potrafi

- **Brak synonimów**: „kopia zapasowa” nie znajdzie „backup”, „umowa” nie znajdzie „kontrakt”. Wpisz drugie słowo albo oba: `"kopia zapasowa" or backup`.
- **Bez polskich liter tylko dokładna forma**: `lodz` znajduje „Łódź”, ale nie „w Łodzi” (`lodzi` znajduje). Wpisz polskie litery, aby znaleźć każdą formę.
- **Brak fragmentów słów i numerów**: `faktu` nie znajdzie „faktura” w treści; `7251` nie znajdzie „7251801126”; `1002` nie znajdzie „600 100 200”. Drobne literówki i niepełne słowa są wybaczane tylko w tytułach, nazwach plików, tematach i nadawcach maili (nigdy w numerach).
- **Zeskanowane strony** są znajdowane dopiero po OCR (do tego czasu strona dokumentu pokazuje „wymaga OCR” ze stanem OCR). Dokumenty, których przetwarzanie zakończyło się błędem, i dokumenty bez tekstu są znajdowane tylko po tytule i nazwie pliku.
- **OCR ma ograniczenia**: pismo odręczne nie jest rozpoznawane (strona dostaje adnotację „OCR nie znalazł żadnego tekstu…” albo „…bardzo mało tekstu…”); numery (NIP, numery kont i telefonów) mogą zostać źle odczytane, więc numer może nie znaleźć skanu: szukaj raczej słowa z dokumentu, a numer sprawdź w oryginale; bardzo słabe, ciemne lub zaszumione skany i strony przekrzywione o więcej niż około 5° tracą słowa (zeskanuj ponownie, prosto, w 200–300 dpi); obrazy w plikach DOCX i osobne pliki graficzne nie są odczytywane.
- **Limity**: od 2 do 200 znaków; 20 wyników na stronę; najwyżej 50 stron; wyszukiwanie trwające dłużej niż 3 sekundy jest pokazywane według daty zamiast trafności z adnotacją („Zapytanie jest bardzo ogólne…”); jeśli i to jest zbyt wolne, strona prosi o zawężenie zapytania.

### Kto widzi co

| Dokument | Znajdują go |
|---|---|
| Opublikowany | wszyscy z uprawnieniem do czytania dokumentów (każda rola domyślna) |
| Szkic | jego autor i posiadacze `documents.read_drafts` (domyślnie Admin); oznaczony „szkic” |
| Zarchiwizowany | jego autor i posiadacze `documents.edit_any` (Admin), tylko z „Pokaż zarchiwizowane”; nigdy Czytelnicy |

Wyszukiwanie stosuje te same zasady co strony dokumentów: dokument, którego nie możesz otworzyć, nigdy nie pojawia się w wynikach, także w ich liczbie.

Czytelnicy widzą tylko opublikowaną wersję dokumentu, z jej numerem i datą publikacji („Wersja 2 (opublikowana …)”); historia, inne wersje i ich notatki są tylko dla właściciela i osób z `documents.read_drafts`.

### Prywatność wyszukiwań

To, co wpisujesz, nie jest zapisywane, nie trafia do żadnego logu serwera ani do dziennika audytu. Serwer zapisuje tylko linię z liczbami (ile wyników, ile to trwało). Przeglądarka zapamiętuje wyszukiwania we własnej historii, jak każdą odwiedzoną stronę.

## Dla administratorów

### Obsługa wyszukiwania

Polecenia w kontenerze aplikacji (`docker compose exec app baza-wiedzy …`):

| Polecenie | Kiedy | Oczekiwany wynik |
|---|---|---|
| `search-check` | po aktualizacji albo gdy dokument nie jest znajdowany | `Search index OK.` (kod 0) albo liczby wersji niezaindeksowanych / różnych / osieroconych (tylko identyfikatory) i podpowiedź (kod 1) |
| `reindex-search --missing` | `search-check` zgłosił różnice | `Indexed N version(s); removed M orphaned; took T s.` |
| `reindex-search --all` | po zmianie słownika, konfiguracji albo reguł identyfikatorów (dziennik zmian o tym mówi) | ta sama linia; około 5 minut na 20 000 dokumentów |
| `reindex-search --document ID` | jeden dokument | ta sama linia |

Nowe dokumenty są indeksowane zaraz po przetworzeniu; publikacja, archiwizacja i przywrócenie nie wymagają reindeksu. Po aktualizacji jeden proces workera indeksuje przy starcie to, czego brakuje (`search: indexed N version(s) missing from the index`); pozostałe procesy pomijają ten krok (`…runs in another worker process; skipped here`).

### Narzędzia lokalne (tylko komputer deweloperski)

- `make relevance DIR=<dokumenty> QUERIES=<plik> AS=<użytkownik> [ONLY=1] [OCR=1]` wgrywa własne dokumenty jako szkice do **lokalnego stosu deweloperskiego** i drukuje pierwsze wyniki każdego zapytania do ręcznej oceny. **Wynik zawiera tekst dokumentów**: nigdy go nie commituj, nie załączaj do zgłoszeń i nie wklejaj w publiczne miejsca. Repozytorium jest publiczne: trzymaj dokumenty i plik zapytań poza nim (polecenie odmawia ścieżek wewnątrz). Czeka, aż skończy się OCR skanów, oznacza trafienia w tekście z OCR dopiskiem „(OCR)”, a `OCR=1` uruchamia także skany wstrzymane. Szczegóły: [search.md](search.md#testy-wzorcowe-golden).
- `make perf N=20000` mierzy wyszukiwanie na syntetycznych dokumentach (bez prawdziwych danych); wyniki w [search.md](search.md#cel-wydajnościowy).
- `make perf-ocr PAGES=50 [BEST=1]` mierzy szybkość i pamięć OCR na syntetycznych skanach; wyniki w [ingestion-and-ocr.md](ingestion-and-ocr.md#ocr).

### Obsługa OCR

Polecenia w kontenerze aplikacji (`docker compose exec app baza-wiedzy …`); każde uruchomienie jest audytowane jako `document.ocr_request`:

| Polecenie | Kiedy | Oczekiwany wynik |
|---|---|---|
| `ocr --pending [--max-pages N]` | raz po aktualizacji do 0.5.0: skany wgrane wcześniej („OCR nieuruchomiony”) nie startują same; z `--max-pages 30` tylko mniejsze, resztę później, gdy serwer jest mniej obciążony | `Queued for OCR: N; nothing to do: 0.` |
| `ocr <ID dokumentu>` | jeden dokument wstrzymany albo nieudany | `Queued for OCR: 1; nothing to do: 0.` |
| `ocr <ID dokumentu> --ignore-page-limit` | dokument „OCR pominięty (za dużo stron)”, którego użytkownik naprawdę potrzebuje (jeden długi OCR; przy kilkuset stronach podnieś `OCR_TIMEOUT_SECONDS`) | ten sam wiersz |

OCR działa w usłudze `ocr-worker`, jeden dokument naraz, najkrótszy najpierw; w tym czasie wgrywanie i wyszukiwanie nie zwalniają. Jeśli dokumenty stoją w „OCR w kolejce”, sprawdź `docker compose ps ocr-worker` i `/ready` (`"ocr-worker":"ok"`). Szczegóły: [deployment-operations.md](deployment-operations.md#przetwarzanie-dokumentów-przewodnik-operatora).

### Użytkownicy i dostęp

- Kto widzi autorów: posiadacze `documents.read_drafts`, `documents.publish_any` albo `documents.edit_any` (ADR-030). Edytor ról przy dwóch ostatnich wymaga też `documents.read_drafts`.
- Duplikaty: „Administracja → Duplikaty” (`documents.edit_any`, domyślnie Admin) pokazuje grupy dokumentów, których najnowsze wersje mają identyczną zawartość, tylko spośród dokumentów, które widzisz (zarchiwizowane po zaznaczeniu „Pokaż także zarchiwizowane”). Wybierz dokument, który zostaje (proponowany: najstarszy opublikowany), i naciśnij „Zostaw zaznaczony, pozostałe zarchiwizuj”: pozostałe zostaną zarchiwizowane, od razu znikną z wyszukiwania czytelników i można je przywrócić przyciskiem „Przywróć” na ich stronie. Jeśli ktoś w międzyczasie zmienił grupę, strona poprosi o ponowne sprawdzenie.
- Trwałe usuwanie (`documents.delete`, domyślnie tylko Admin): „Usuń trwale…” na stronie dokumentu usuwa cały dokument, „Usuń…” w historii wersji jedną wersję. Wybierz powód („Duplikat” albo „Usunięcie danych”, np. żądanie RODO) i wpisz numer wersji, a dla dokumentu początek jego identyfikatora podany na stronie. Opublikowaną wersję opublikowanego dokumentu można usunąć tylko, wskazując inną wersję do publikacji, albo po cofnięciu publikacji; jedyną wersję tylko razem z dokumentem. Usuniętych danych nie da się przywrócić w aplikacji; zostają w kopiach zapasowych do ich rotacji, a dziennik audytu zachowuje identyfikatory, numery wersji i powód (nigdy tytuł ani nazwę pliku). Jeśli dokument ma tylko zniknąć z wyszukiwania, lepiej go zarchiwizować.
- Kategorie: „Administracja → Kategorie” (`categories.manage`, domyślnie Admin): dodawanie, zmiana nazwy, usuwanie. Nazwy są unikalne bez względu na wielkość liter i polskie znaki („Umowy” = „umowy”, „Łódź” = „Lodz”), najwyżej 60 znaków. Usunięcie kategorii używanej przez dokumenty wymaga potwierdzenia i zdejmuje ją z tych dokumentów (dokumenty zostają). Zbiorcze przypisanie, np. po imporcie: `baza-wiedzy categories assign` ([deployment-operations.md](deployment-operations.md#przetwarzanie-dokumentów-przewodnik-operatora)).
- Konta: `baza-wiedzy users list` i `baza-wiedzy users set-password <login>` (tylko konta lokalne); zobacz [auth-and-permissions.md](auth-and-permissions.md#lokalny-administrator-awaryjny).

### Kontrola prywatności

Wyszukiwane frazy, nazwy plików i tematy maili nigdy nie trafiają do logów, dziennika audytu ani komunikatów błędów (ADR-025). `make smoke` sprawdza to przy każdym wydaniu; na serwerze: wyszukaj unikalne słowo, potem `docker compose logs proxy app worker ocr-worker db | grep -c <słowo>` musi wypisać `0`. Tekst rozpoznany przez OCR też nigdy nie trafia do logu.
