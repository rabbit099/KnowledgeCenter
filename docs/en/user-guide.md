# User guide — uploading and searching

> Applies to: v0.7.0 · Last reviewed: 2026-12-17

How to upload documents, how to find them, what search can and cannot do, who sees what, and what the administrator runs. Technical details (indexes, ranking, measurements): [search.md](search.md).

## For users

### Uploading documents

"Moje dokumenty" → "Wgraj dokumenty" (needs the permission to upload; Publisher and Admin have it).

1. Choose one or more files (PDF, DOCX, DOC, TXT, EML, MSG) in the file field, or drag them onto the field "…albo przeciągnij pliki tutaj". The page lists the chosen files and warns before sending when there are too many (at most 50 at once), when they are together too large (at most 500 MB), or when a file is above 50 MB (that one will be refused). The numbers are the defaults; the administrator may set others, and the form shows the current ones.
2. "Tytuł" applies only when you upload one file; several files get their file names as titles (an e-mail: its subject).
3. Click "Wgraj". One file: you land on its page ("Plik został wgrany…"). Several files: you land on "Moje dokumenty" with the table "Wynik wgrywania": for each file "wgrano" (link to the document), "możliwy duplikat" or "odrzucono" with the reason (too large, wrong type, empty, more files than allowed), and a summary like "Wgrano: 10 · pominięto: 1".
4. A possible duplicate is a file whose content is identical to a document you can already see. It is not uploaded until you decide: "Wgraj mimo to" uploads it, "Pomiń" drops it. You decide per file; the other files are already uploaded and nothing has to be chosen again. Undecided files are removed after 24 hours.
5. A refused file never stops the others. Upload it again after fixing the reason.
6. Every new document is a draft that only you and administrators see; processing (text extraction, OCR of scans) runs in the background.
7. Scans: the text pages are searchable right after processing; the scanned pages wait for OCR, shown next to "wymaga OCR": "OCR w kolejce" (documents with fewer pages go first), "OCR w toku", then "gotowe" with "tekst z OCR". A document with more than 30 scanned pages waits as "OCR wstrzymany (duży dokument)": click "Uruchom OCR" when it suits you. "Anuluj OCR" stops it; "OCR nieudany" shows the reason and "Uruchom OCR ponownie". "OCR pominięty (za dużo stron)" (more than 200 scanned pages) has no button: ask the administrator. "OCR nieuruchomiony" marks scans uploaded before version 0.5.0 that the administrator has not started yet. Check numbers read from a scan in the original.

Uploading also works with JavaScript switched off (without dragging and without the checks before sending).

**New version** ("Wgraj nową wersję" on the document page; the owner, or an administrator): choose the file and optionally write what changed (the note is seen only by people who see the version history). The document keeps its title, its address and its state. If it is published, readers keep seeing and finding the published version until you publish the new one: the page shows "Nowsza wersja (N) czeka na publikację" and "Moje dokumenty" shows "nowsza wersja czeka na publikację". An archived document gets no new versions (restore it first); a file identical to a version of the same document is refused; a file identical to another document waits for "Wgraj mimo to" / "Pomiń".

**Versions** (table "Wersje", for the owner and administrators): every version with its number, date, who uploaded it, file, processing and note; "Pobierz" downloads that version; "Opublikuj tę wersję" makes it the version readers see. To go back to an older version, publish it again: nothing is copied, the numbers stay. Search shows the published version within a few seconds (usually under a second). In that short time a restored older version may be missing from the search results; the document page and the download work at once.

**Title and description** ("Edytuj tytuł i opis"): the same people as for new versions. The description is shown on the document page; search does not look into it. A new title is found by search a few seconds later.

**Categories** (in the same form, "Edytuj tytuł, opis i kategorie"; the same people): tick any number of categories from the list the administrators keep. Everyone who sees the document sees its categories, on the document page and as labels in search results. A change takes effect in search at once (no re-indexing).

**Preview of PDF files**: on the page of a PDF document, "Podgląd" shows its pages as images in the browser (the first 30 pages; a longer file says so, and the rest is in the download). Right after an upload the page says "Podgląd jest przygotowywany" for a few seconds. "Podgląd niedostępny" means the file is password protected, damaged or too demanding; download it instead. Other formats (Word, e-mail, text) have no preview. Who may download a version may preview it; opening a preview is recorded in the audit log like a download.

### Searching

The search field is on the start page and under "Szukaj". Type at least 2 and at most 200 characters and press Enter.

| Type | Finds |
|---|---|
| `umowa serwisowa` | documents containing **all** the words, in any form ("umowy serwisowej", "umowie") |
| `"zasady bezpieczeństwa"` | the exact phrase: the words next to each other in this order |
| `faktura -korekta` | documents with "faktura" and **without** "korekta" anywhere in the document |
| `faktura or rachunek` | documents with either word (`or` in English, lower case) |

Upper and lower case do not matter. Very common words ("i", "w", "the") do not help: they are in almost every document, so a query made only of them finds nearly everything; add a specific word.

### Inflection and languages

Polish and English words are found in every form: `umowa` finds "umowy", "umowie", "umów"; `invoice` finds "invoices"; `Łódź` finds "w Łodzi". A document may be in both languages; each fragment is searched in both. Names and words missing from the dictionary are found in the form written in the text.

### Numbers, codes and addresses

Numbers and codes are found with or without separators:

| Type | Also finds |
|---|---|
| `7251801126` or `725-18-01-126` | the tax number written either way |
| `17/2026` | "UM/17/2026" (a part between separators) |
| `600 100 200`, `600100200`, `+48 600 100 200` | the same phone number written any of these ways |
| `IT002` or `IT-002`, `EX-PVE0` | codes and server names |
| `example.com`, `ksiegowosc@example.com` | addresses in that domain, the exact address |
| `192.168.10.25`, `192.168.10` | the address, addresses in that network |

Numbers must be exact: `FV/2026/11/0042` never finds `…0043`.

### Results

Results are grouped by document, best first (a match in the title or e-mail subject ranks above one in the file name or sender, which ranks above one in the text). Each result shows:
- the title (a link to the document page, where the file can be downloaded);
- type, file name, date (e-mail: the sending date, otherwise the upload date) and, for users who work with other people's documents, the author;
- where the best match is ("strona 7", "załącznik: umowa.pdf › strona 2") and a fragment with the matching words highlighted; "Dopasowanie w tytule, nazwie pliku albo nagłówkach maila" when only those matched;
- "tekst z OCR" when the match is in text read from a scan: words and especially numbers there may contain recognition errors, so check them in the original (with the same words, a document with real text ranks above a scan);
- "szkic" or "zarchiwizowany" when the document is not published;
- the categories of the document as labels.

The page says how many documents were found; 20 per page, page links at the bottom, at most 50 pages (make the query more specific to see beyond).

### Filters and sorting

Under "Filtry i sortowanie": file type (PDF, Word, e-mail, text), language of the text, date from/to, "Pokaż zarchiwizowane" (only for those who may see archived documents), sorting by relevance or by date (newest first). The author filter is shown only to users who work with other people's documents (Admin and roles that publish or edit other people's documents). Category ("Kategoria (dowolna z wybranych)"): documents with any of the ticked categories; "bez kategorii" finds documents without one and is used only when no category is ticked. Above the results, "Kategorie w wynikach" counts the documents found per category over all pages of the results (only documents you may see); a click narrows the results to that category, "wszystkie kategorie" removes the filter. Every filter is part of the page address, so a search can be bookmarked or sent to a colleague (who sees only what they are allowed to see).

### What search cannot do

- **No synonyms**: "kopia zapasowa" does not find "backup", "umowa" does not find "kontrakt". Try the other word, or both: `"kopia zapasowa" or backup`.
- **Without Polish letters only the exact form**: `lodz` finds "Łódź" but not "w Łodzi" (`lodzi` does). Type Polish letters to find every form.
- **No partial words or numbers**: `faktu` does not find "faktura" in the text; `7251` does not find "7251801126"; `1002` does not find "600 100 200". Small typos and incomplete words are forgiven only in titles, file names, e-mail subjects and senders (never in numbers).
- **Scanned pages** are found only after OCR (until then the document page says "wymaga OCR" with the OCR state). Documents whose processing failed and documents without text are found only by title and file name.
- **OCR has limits**: handwriting is not recognised (the page gets the note "OCR nie znalazł żadnego tekstu…" or "…bardzo mało tekstu…"); numbers (tax, account, phone numbers) may be misread, so a number may not find a scan: search for a word from it instead and check the number in the original; very poor, dark or noisy scans and pages skewed by more than about 5° lose words (scan them again, straight, at 200–300 dpi); images inside DOCX files and standalone image files are not read.
- **Limits**: 2 to 200 characters; 20 results per page; at most 50 pages; a search that takes longer than 3 seconds is shown by date instead of relevance with a note ("Zapytanie jest bardzo ogólne…"); if even that is too slow, the page asks to narrow the query.

### Who sees what

| Document | Found by |
|---|---|
| Published | everyone with the permission to read documents (every default role) |
| Draft | its author and holders of `documents.read_drafts` (Admin by default); marked "szkic" |
| Archived | its author and holders of `documents.edit_any` (Admin), only with "Pokaż zarchiwizowane"; never Readers |

Search applies the same rules as the document pages: a document you cannot open never appears in results, also not in the number of results.

Readers see only the published version of a document, with its number and publication date ("Wersja 2 (opublikowana …)"); the history, other versions and their notes are only for the owner and holders of `documents.read_drafts`.

### Privacy of your searches

What you type is not stored, not written to any server log and not recorded in the audit log. The server writes only a line with numbers (how many results, how long it took). Your browser keeps searches in its own history, like any visited page.

## For administrators

### Search operations

Commands in the application container (`docker compose exec app baza-wiedzy …`):

| Command | When | Expected output |
|---|---|---|
| `search-check` | after an update, or when a document is not found | `Search index OK.` (exit 0), or the numbers of versions not indexed / different / orphaned (identifiers only) and a hint (exit 1) |
| `reindex-search --missing` | `search-check` reported differences | `Indexed N version(s); removed M orphaned; took T s.` |
| `reindex-search --all` | after a dictionary, configuration or identifier-rule change (the changelog says so) | the same line; about 5 minutes per 20,000 documents |
| `reindex-search --document ID` | one document | the same line |

New documents are indexed right after processing; publishing, archiving and restoring need no reindex. After an update, one worker process indexes what is missing at its start (`search: indexed N version(s) missing from the index`); the other processes skip (`…runs in another worker process; skipped here`).

### Local tools (development machine only)

- `make relevance DIR=<documents> QUERIES=<file> AS=<user> [ONLY=1] [OCR=1]` uploads your own documents as drafts to the **local development stack** and prints the first results of each query for a manual rating. **The output contains document text**: never commit it, attach it to tickets or paste it anywhere public. The repository is public: keep the documents and the query file outside it (the command refuses paths inside it). It waits until OCR of scans has finished, marks hits in OCR text "(OCR)", and `OCR=1` also starts scans on hold. Details: [search.md](search.md#golden-tests).
- `make perf-ocr PAGES=50 [BEST=1]` measures OCR speed and memory on synthetic scans; results in [ingestion-and-ocr.md](ingestion-and-ocr.md#ocr).
- `make perf N=20000` measures search on synthetic documents (no real data); results in [search.md](search.md#performance-target).

### OCR operations

Commands in the application container (`docker compose exec app baza-wiedzy …`); each start is audited as `document.ocr_request`:

| Command | When | Expected output |
|---|---|---|
| `ocr --pending [--max-pages N]` | once after the update to 0.5.0: scans uploaded earlier ("OCR nieuruchomiony") are not started by themselves; with `--max-pages 30` only the smaller ones, the rest later when the server is quiet | `Queued for OCR: N; nothing to do: 0.` |
| `ocr <document ID>` | one document on hold or failed | `Queued for OCR: 1; nothing to do: 0.` |
| `ocr <document ID> --ignore-page-limit` | a document "OCR pominięty (za dużo stron)" that a user really needs (one long OCR; raise `OCR_TIMEOUT_SECONDS` for several hundred pages) | the same line |

OCR runs in the service `ocr-worker`, one document at a time, shortest first; while it runs, uploads and search are not slowed down. If documents stay "OCR w kolejce", check `docker compose ps ocr-worker` and `/ready` (`"ocr-worker":"ok"`). Details: [deployment-operations.md](deployment-operations.md#document-processing-operator-guide).

### Users and access

- Who sees authors: holders of `documents.read_drafts`, `documents.publish_any` or `documents.edit_any` (ADR-030). A role editor that gives one of the latter two also requires `documents.read_drafts`.
- Duplicates: "Administracja → Duplikaty" (`documents.edit_any`, Admin by default) lists groups of documents whose latest versions have identical content, only among documents you can see (archived ones with "Pokaż także zarchiwizowane"). Choose the one to keep (suggested: the oldest published) and press "Zostaw zaznaczony, pozostałe zarchiwizuj": the others are archived, vanish from search for readers at once and can be restored with "Przywróć" on their page. If someone changed the group meanwhile, the page asks you to check it again.
- Permanent deletion (`documents.delete`, Admin only by default): "Usuń trwale…" on the document page deletes the whole document, "Usuń…" in the version history one version. Choose the reason ("Duplikat" or "Usunięcie danych", e.g. a GDPR/RODO request) and type the version number, or for a document the beginning of its ID shown on the page. The published version of a published document can be deleted only by choosing another version to publish instead, or after unpublishing; the only version only by deleting the document. Deleted data cannot be restored in the application; it stays in backups until they are rotated, and the audit log keeps the identifiers, version numbers and the reason (never the title or file name). Prefer archiving when the document only has to disappear from search.
- Categories: "Administracja → Kategorie" (`categories.manage`, Admin by default): add, rename, delete. Names are unique without regard to letter case and Polish characters ("Umowy" = "umowy", "Łódź" = "Lodz"), at most 60 characters. Deleting a category that documents use asks for a confirmation and removes it from those documents (the documents stay). Bulk assignment, e.g. after an import: `baza-wiedzy categories assign` ([deployment-operations.md](deployment-operations.md#document-processing-operator-guide)).
- Accounts: `baza-wiedzy users list` and `baza-wiedzy users set-password <login>` (local accounts only); see [auth-and-permissions.md](auth-and-permissions.md#local-break-glass-admin).

### Privacy checks

Search phrases, file names and e-mail subjects never reach logs, the audit log or error messages (ADR-025). `make smoke` checks it on every release; on a server: search for a unique word, then `docker compose logs proxy app worker ocr-worker db | grep -c <word>` must print `0`. The text recognised by OCR never reaches a log either.
