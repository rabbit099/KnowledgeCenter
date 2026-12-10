"""Application settings read from environment variables (pydantic-settings)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEFAULT_MODULES = ("documents", "ingestion", "search")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Baza Wiedzy"
    # DEBUG, INFO, WARNING, ERROR. Logs are JSON lines (baza_wiedzy.core.logs).
    log_level: str = "INFO"
    # postgresql+psycopg://user:password@db:5432/name (built in docker-compose.yml).
    database_url: str = "postgresql+psycopg://baza_wiedzy@localhost:5432/baza_wiedzy"
    # Small fixed pool: every connection holds the Polish dictionary (~27 MB, ADR-016).
    # app: 5 + 5 overflow per process; worker: 1 + 0 per process (set in docker-compose.yml).
    db_pool_size: int = 5
    db_max_overflow: int = 5
    # Alembic configuration file; relative paths are resolved from the working directory
    # (/opt/app in the images, the repository root in development).
    alembic_ini: str = "alembic.ini"
    # redis://:password@redis:6379/0 (built in docker-compose.yml).
    redis_url: str = "redis://localhost:6379/0"
    # Signs CSRF tokens. The web application refuses to start with fewer than 32 characters.
    secret_key: str = ""
    # Sessions (ADR-007): idle limit and absolute lifetime.
    session_idle_minutes: int = 120
    session_absolute_hours: int = 12
    # Only for local experiments without TLS; production always uses Secure cookies.
    session_cookie_secure: bool = True
    # Failed logins (counted in Redis, fixed window). Locks expire by themselves.
    login_window_minutes: int = 15
    login_lockout_minutes: int = 15
    login_max_failures_account: int = 30
    login_max_failures_account_ip: int = 5
    login_max_failures_ip: int = 20
    # Active Directory (LDAPS only; certificate verification cannot be turned off).
    ldap_enabled: bool = False
    # One or more ldaps:// URIs, comma-separated; tried in order when one is unreachable.
    ldap_uri: str = ""
    ldap_bind_dn: str = ""
    ldap_bind_password: str = ""
    # Alternative to LDAP_BIND_PASSWORD: path of a file holding it (Docker secrets).
    ldap_bind_password_file: str = ""
    ldap_base_dn: str = ""
    # sAMAccountName (log in as "jan") or userPrincipalName (log in as "jan@firma.local").
    ldap_login_attribute: str = "sAMAccountName"
    # UPN suffix added to bare names when LDAP_LOGIN_ATTRIBUTE=userPrincipalName.
    ldap_upn_suffix: str = ""
    # Extra filter AND-ed to the user search.
    ldap_user_filter: str = "(objectClass=user)"
    ldap_ca_file: str = ""
    ldap_nested_groups: bool = False
    ldap_connect_timeout_seconds: int = 5
    ldap_receive_timeout_seconds: int = 10
    ldap_page_size: int = 500
    # Documents: largest accepted file, files and total size of one upload form (several files
    # at once; capped at MAX_REQUEST_MB - 1), the proxy's request limit (must exceed the file
    # limit: checked at start), how long files waiting for a duplicate decision are kept, and the
    # storage volume (originals, .incoming/ uploads in progress, .batches/ upload results).
    max_upload_mb: int = 50
    upload_max_files: int = 50
    upload_max_total_mb: int = 500
    max_request_mb: int = 501
    upload_batch_hours: int = 24
    storage_dir: str = "/data/storage"
    # Ingestion (worker): attempts per version (transient errors only: database, Redis, time
    # limit), exponential delay between attempts, time limit of one attempt, and the age after
    # which a version still "processing" counts as interrupted (must exceed the time limit).
    ingest_max_attempts: int = 3
    ingest_retry_min_seconds: int = 30
    ingest_retry_max_seconds: int = 600
    ingest_time_limit_seconds: int = 900
    ingest_stale_minutes: int = 30
    # Extraction limits: nesting of e-mail attachments, parts per version, text per version.
    ingest_max_depth: int = 3
    ingest_max_parts: int = 2000
    ingest_max_text_mb: int = 50
    # PDF: largest number of pages; a page with fewer non-space characters than OCR_MIN_CHARS
    # that contains an image is marked "needs OCR" (OCR itself: Phase 4).
    ingest_max_pages: int = 2000
    ocr_min_chars: int = 25
    # Native-code steps run in a child process: PDF (memory limit as address space in MB, time
    # limit in seconds) and LibreOffice for DOC (same; one conversion at a time per worker
    # container). The worker container's memory limit (WORKER_MEMORY_LIMIT) applies on top.
    ingest_child_memory_mb: int = 1024
    ingest_child_timeout_seconds: int = 300
    libreoffice_timeout_seconds: int = 120
    libreoffice_memory_mb: int = 1024
    # OCR of scanned PDF pages (Phase 4, ADR-031): OCRmyPDF + Tesseract in a child process,
    # only for pages marked "needs OCR", text only (no derived file). Languages as Tesseract
    # names; scanned pages per version started automatically (more: "OCR wstrzymany" until
    # "Uruchom OCR") and at most (more: skipped); time limit for one document (all its PDFs) and
    # for one page; Tesseract processes at the same time; address space of each OCR process
    # (MB); larger page images (megapixels) are refused.
    ocr_enabled: bool = True
    ocr_languages: str = "pol+eng"
    ocr_auto_max_pages: int = 30
    ocr_max_pages: int = 200
    ocr_timeout_seconds: int = 1800
    ocr_page_timeout_seconds: int = 120
    ocr_jobs: int = 2
    ocr_memory_mb: int = 2048
    ocr_max_image_mpixels: int = 200
    # Confidence above which a sideways or upside-down page is turned before OCR.
    ocr_rotate_threshold: float = 5.0
    # Page previews of PDF versions (Phase 5 stage D, ADR-039), rendered in the worker (queue
    # "preview"): automatically after an upload, or with `baza-wiedzy previews --missing`.
    preview_auto: bool = True
    preview_max_pages: int = Field(default=30, ge=1, le=200)
    preview_timeout_seconds: int = Field(default=120, ge=10)
    preview_memory_mb: int = Field(default=1024, ge=256)
    # Parts with fewer letters than this get language "unknown" instead of a guess.
    language_min_letters: int = 40
    # Delivered events are kept this long in ing_outbox (diagnostics), then removed.
    outbox_retention_days: int = 7
    # Search (Phase 3, ADR-027): query length in characters, results per page and the last
    # page shown, time limit of one search statement in the database (an over-long ranked
    # search falls back to results by date, see docs/en/search.md), and the word similarity
    # (pg_trgm, 0-1) above which a title, file name, subject or sender counts as a near match.
    search_min_query_chars: int = 2
    search_max_query_chars: int = 200
    search_page_size: int = 20
    search_max_pages: int = 50
    search_timeout_ms: int = 3000
    search_trigram_threshold: float = 0.6
    # Virus scan step before extraction. Only "none" exists for now; the step is the place for
    # ClamAV (docs: ingestion-and-ocr.md, "Virus scan hook").
    scan_hook: Literal["none"] = "none"
    # Largest number of audit entries in one CSV export (the export says when it was cut).
    audit_export_max_rows: int = 10000
    # Local (break-glass) passwords: length limits in characters, and at most this many Argon2id
    # hashes computed at the same time per process (each one uses 64 MiB of memory).
    local_password_min_length: int = 14
    local_password_max_length: int = 256
    argon2_max_concurrent: int = 3
    # Each worker process writes a heartbeat key this often; the key expires after 4 intervals,
    # so /ready reports "no heartbeat" about a minute after the last worker stopped.
    worker_heartbeat_seconds: int = 15
    # Comma-separated in the environment: ENABLED_MODULES=documents,ingestion,search
    enabled_modules: Annotated[tuple[str, ...], NoDecode] = DEFAULT_MODULES

    @model_validator(mode="after")
    def _upload_limits(self) -> Settings:
        if self.upload_max_files < 1:
            raise ValueError("UPLOAD_MAX_FILES must be at least 1")
        if self.upload_max_total_mb < self.max_upload_mb:
            raise ValueError("UPLOAD_MAX_TOTAL_MB must be at least MAX_UPLOAD_MB")
        if self.max_request_mb <= self.max_upload_mb:
            raise ValueError("MAX_REQUEST_MB (proxy) must be larger than MAX_UPLOAD_MB")
        return self

    @property
    def upload_total_mb(self) -> int:
        """Total size of one upload form actually accepted: UPLOAD_MAX_TOTAL_MB, but never more
        than the proxy lets through (an older .env with MAX_REQUEST_MB=51 keeps working)."""
        return min(self.upload_max_total_mb, self.max_request_mb - 1)

    @field_validator("enabled_modules", mode="before")
    @classmethod
    def _split_modules(cls, value: object) -> object:
        if isinstance(value, str):
            names: list[str] = []
            for part in value.split(","):
                name = part.strip().lower()
                # The core is always enabled; listing it is harmless.
                if name and name != "core" and name not in names:
                    names.append(name)
            return tuple(names)
        return value
