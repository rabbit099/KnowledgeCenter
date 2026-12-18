"""Command line entry point (`baza-wiedzy`)."""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING

from baza_wiedzy import __version__

if TYPE_CHECKING:
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.runtime import Runtime


def _migrate(_: argparse.Namespace) -> int:
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.migrate import upgrade

    heads = upgrade(Settings())
    print(f"Database schema is up to date (heads: {', '.join(heads)}).")
    return 0


def _schema_compare(args: argparse.Namespace) -> int:
    """Compare schema revisions (from a backup manifest) with the migrations of this code,
    without a database (restore.sh, ADR-041). Prints `same`, `older` or `newer`."""
    from alembic.script import ScriptDirectory

    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.migrate import applied_revisions, expected_heads, make_config

    cfg = make_config(Settings())
    script = ScriptDirectory.from_config(cfg)
    expected = expected_heads(cfg)
    unknown = set()
    for rev in args.revisions:
        try:
            if script.get_revision(rev) is None:
                unknown.add(rev)
        except Exception:
            unknown.add(rev)
    if unknown:
        result = "newer"
    elif expected <= applied_revisions(script, args.revisions):
        result = "same"
    else:
        result = "older"
    print(result)
    print(f"code heads: {' '.join(sorted(expected))}")
    return 0


def _rollback_check(args: argparse.Namespace) -> int:
    """Can the release with these script heads run on the schema of this code? (rollback.sh,
    ADR-043). Run in the current image; no database needed. Exit 0 yes, 3 a contract
    migration is in between (only a restore of the pre-update backup helps)."""
    from alembic.script import ScriptDirectory

    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.migrate import contract_revisions, expected_heads, make_config

    cfg = make_config(Settings())
    script = ScriptDirectory.from_config(cfg)
    try:
        newer, contract = contract_revisions(script, expected_heads(cfg), args.heads)
    except Exception as exc:  # an unknown revision: the target is newer or not a release
        raise _CliError(f"Unknown revision ({type(exc).__name__}): is the target newer?") from exc
    print(f"Revisions newer than the target: {len(newer)}")
    if contract:
        print(f"Contract migrations (the target cannot run on this schema): {' '.join(contract)}")
        return 3
    print("The target runs on this schema (expand-only migrations).")
    return 0


def _search_probe(_: argparse.Namespace) -> int:
    """One search through the whole search path (all three configurations, visibility in SQL)
    as a user who sees every document; prints counts and time only (update.sh, ADR-043)."""
    import time
    import uuid

    from baza_wiedzy.core.permissions.service import CurrentUser
    from baza_wiedzy.modules.search.backend import SearchRequest
    from baza_wiedzy.modules.search.postgres import PostgresBackend

    rt = _search_runtime()
    probe = CurrentUser(
        uuid.uuid4(),
        "search-probe",
        "search-probe",
        "local",
        True,
        frozenset({"documents.read", "documents.read_drafts", "documents.edit_any"}),
    )
    started = time.monotonic()
    try:
        with rt.session_factory() as db:
            page = PostgresBackend(rt.settings).search(
                db,
                probe,
                SearchRequest(query="umowa or dokument or protokół", include_archived=True),
            )
    finally:
        rt.close()
    print(f"Search probe: {page.total} result(s), {(time.monotonic() - started) * 1000:.0f} ms.")
    return 0


def _revision(args: argparse.Namespace) -> int:
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.migrate import new_revision

    path = new_revision(Settings(), args.branch, args.message)
    print(f"Created {path}")
    return 0


def _worker_ping(args: argparse.Namespace) -> int:
    import time
    import uuid

    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.queue import setup_broker
    from baza_wiedzy.core.registry import load_registry
    from baza_wiedzy.core.tasks import PING_PREFIX, ping

    settings = Settings()
    broker = setup_broker(settings, load_registry(settings.enabled_modules))
    token = uuid.uuid4().hex
    started = time.monotonic()
    ping.send(token)
    while time.monotonic() - started < args.timeout:
        if broker.client.get(f"{PING_PREFIX}{token}") is not None:
            print(f"Worker answered in {time.monotonic() - started:.2f} s.")
            return 0
        time.sleep(0.2)
    print(f"No answer from a worker within {args.timeout} s.", file=sys.stderr)
    return 1


def _read_new_password(from_stdin: bool) -> str:
    """Ask twice on the terminal, or read one line from stdin. Never from arguments."""
    if from_stdin:
        line = sys.stdin.readline()
        return line[:-1] if line.endswith("\n") else line
    import getpass

    first = getpass.getpass("New password: ")
    second = getpass.getpass("Repeat the password: ")
    if first != second:
        raise _CliError("The passwords do not match; nothing was changed.")
    return first


class _CliError(Exception):
    pass


def _create_admin(args: argparse.Namespace) -> int:
    from baza_wiedzy.core.auth.accounts import ensure_local_admin
    from baza_wiedzy.core.auth.passwords import PasswordPolicyError, Passwords, check_policy
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.session import make_engine, make_session_factory

    settings = Settings()
    try:
        password = check_policy(
            _read_new_password(args.password_stdin),
            min_length=settings.local_password_min_length,
            max_length=settings.local_password_max_length,
        )
    except PasswordPolicyError as exc:
        raise _CliError(f"{exc} Nothing was changed.") from exc
    passwords = Passwords(
        max_concurrent=settings.argon2_max_concurrent,
        max_length=settings.local_password_max_length,
    )
    engine = make_engine(settings)
    try:
        with make_session_factory(engine).begin() as db:
            result = ensure_local_admin(db, args.username, password, passwords)
    finally:
        engine.dispose()
    if result.created:
        print(f"Created the local admin {result.user.username!r}.")
    else:
        print(
            f"Password reset for the local admin {result.user.username!r}; account active, "
            f"Admin role ensured, {result.revoked_sessions} session(s) revoked."
        )
    return 0


def _users_list(_: argparse.Namespace) -> int:
    """Login, source, active, roles, last login: nothing secret (no hashes, e-mails or DNs)."""
    from zoneinfo import ZoneInfo

    from sqlalchemy import func, select

    from baza_wiedzy.core.admin.users import roles_of
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.models import User
    from baza_wiedzy.core.db.session import make_engine, make_session_factory

    warsaw = ZoneInfo("Europe/Warsaw")
    engine = make_engine(Settings())
    try:
        with make_session_factory(engine)() as db:
            users = list(db.scalars(select(User).order_by(func.lower(User.username))))
            roles = roles_of(db, [u.id for u in users])
    finally:
        engine.dispose()
    rows = [("LOGIN", "SOURCE", "ACTIVE", "ROLES", "LAST LOGIN (Europe/Warsaw)")]
    for user in users:
        names = ", ".join(role.name for role, _ in roles.get(user.id, [])) or "-"
        last = (
            user.last_login_at.astimezone(warsaw).strftime("%Y-%m-%d %H:%M")
            if user.last_login_at
            else "never"
        )
        rows.append((user.username, user.source, "yes" if user.is_active else "no", names, last))
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    for row in rows:
        print("  ".join(value.ljust(widths[i]) for i, value in enumerate(row[:4])) + "  " + row[4])
    print(f"{len(users)} user(s).")
    return 0


def _users_set_password(args: argparse.Namespace) -> int:
    import redis

    from baza_wiedzy.core.auth.accounts import AccountError, find_user, reset_local_password
    from baza_wiedzy.core.auth.passwords import PasswordPolicyError, Passwords, check_policy
    from baza_wiedzy.core.auth.ratelimit import Limits, LoginLimiter
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.models import SOURCE_LOCAL
    from baza_wiedzy.core.db.session import make_engine, make_session_factory

    settings = Settings()
    engine = make_engine(settings)
    try:
        # Refuse an unknown or AD account before asking for a password.
        with make_session_factory(engine)() as db:
            user = find_user(db, args.username)
            if user is None:
                raise AccountError(f"No user {args.username!r}.")
            if user.source != SOURCE_LOCAL:
                raise AccountError(
                    f"{user.username!r} is an Active Directory account: its password is "
                    "managed in Active Directory, not here. Nothing was changed."
                )
        try:
            password = check_policy(
                _read_new_password(args.password_stdin),
                min_length=settings.local_password_min_length,
                max_length=settings.local_password_max_length,
            )
        except PasswordPolicyError as exc:
            raise _CliError(f"{exc} Nothing was changed.") from exc
        passwords = Passwords(
            max_concurrent=settings.argon2_max_concurrent,
            max_length=settings.local_password_max_length,
        )
        with make_session_factory(engine).begin() as db:
            user, revoked = reset_local_password(db, args.username, password, passwords)
    finally:
        engine.dispose()
    try:
        client = redis.Redis.from_url(settings.redis_url, socket_timeout=3)
        removed = LoginLimiter(client, Limits(0, 0, 0, 0, 0)).unlock(username=user.username)
        client.close()
        locks = f"login locks cleared ({removed} key(s))"
    except redis.RedisError:
        locks = "login locks NOT cleared (Redis unreachable; run `baza-wiedzy unlock-login`)"
    print(f"Password changed for {user.username!r}; {revoked} session(s) revoked; {locks}.")
    return 0


def _unlock_login(args: argparse.Namespace) -> int:
    import redis

    from baza_wiedzy.core.audit.service import CLI_ACTOR, record
    from baza_wiedzy.core.auth.accounts import find_user
    from baza_wiedzy.core.auth.ratelimit import Limits, LoginLimiter
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.session import make_engine, make_session_factory

    if not args.user and not args.ip:
        raise _CliError("Give --user and/or --ip.")
    settings = Settings()
    client = redis.Redis.from_url(settings.redis_url)
    limiter = LoginLimiter(client, Limits(0, 0, 0, 0, 0))  # thresholds are not used here
    removed = limiter.unlock(username=args.user, ip=args.ip)
    client.close()
    engine = make_engine(settings)
    try:
        with make_session_factory(engine).begin() as db:
            user = find_user(db, args.user) if args.user else None
            record(
                db,
                "cli.unlock_login",
                CLI_ACTOR,
                entity_type="user" if user else None,
                entity_id=user.id if user else None,
                details={
                    "known_user": user is not None,
                    "ip": args.ip,
                    "removed_keys": removed,
                },
            )
    finally:
        engine.dispose()
    print(f"Login limits cleared ({removed} counter/lock key(s) removed).")
    return 0


def _ad_check(args: argparse.Namespace) -> int:
    """Diagnostics for a real AD: configuration, service bind, user lookup, groups, mapping.

    Changes nothing. With --password it also tries the user bind (password asked, never shown).
    """
    from sqlalchemy import select

    from baza_wiedzy.core.auth.ldap import AdDirectory, AdUnavailable, LdapConfig
    from baza_wiedzy.core.auth.provisioning import mapped_role_ids
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.models import Role
    from baza_wiedzy.core.db.session import make_engine, make_session_factory

    settings = Settings()
    config = LdapConfig.from_settings(settings)
    directory = AdDirectory(config)
    print(f"LDAP_ENABLED={settings.ldap_enabled}  URIs: {', '.join(config.uris)}")
    print(
        f"Base DN: {config.base_dn}  login attribute: {config.login_attribute}  "
        f"nested groups: {config.nested_groups}"
    )
    try:
        if not args.user:
            directory.find("\x00-no-such-user")  # service bind and one search
            print("Service account bind: OK")
            return 0
        login = directory.normalize(args.user)
        print(f"Normalized login: {login}")
        found = directory.find(login)
        print("Service account bind: OK")
        if found is None:
            print("User: NOT FOUND (check LDAP_BASE_DN, LDAP_USER_FILTER, LDAP_LOGIN_ATTRIBUTE)")
            return 1
        entry, groups = found
        attrs = entry["attributes"]
        disabled = directory._disabled(attrs)
        print(f"User DN: {entry['dn']}")
        print(f"Display name: {attrs.get('displayName')}  disabled in AD: {disabled}")
        print(f"Groups ({len(groups)}):")
        for group in groups:
            print(f"  {group}")
        engine = make_engine(settings)
        try:
            with make_session_factory(engine)() as db:
                role_ids = mapped_role_ids(db, groups)
                names = sorted(db.scalars(select(Role.name).where(Role.id.in_(role_ids))))
        finally:
            engine.dispose()
        print(f"Roles from the group mapping: {', '.join(names) or '(none)'}")
        if args.password:
            import getpass

            ok = directory.authenticate(login, getpass.getpass("AD password: ")) is not None
            print(f"User bind with the password: {'OK' if ok else 'REFUSED'}")
            return 0 if ok else 1
        return 0
    except AdUnavailable as exc:
        print(f"Active Directory unavailable: {exc.reason} (details in the error log above)")
        return 2


def _user_active(args: argparse.Namespace) -> int:
    from baza_wiedzy.core.admin.errors import AdminError
    from baza_wiedzy.core.admin.users import set_active
    from baza_wiedzy.core.audit.service import CLI_ACTOR
    from baza_wiedzy.core.auth.accounts import find_user
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.session import make_engine, make_session_factory

    engine = make_engine(Settings())
    try:
        with make_session_factory(engine).begin() as db:
            user = find_user(db, args.username)
            if user is None:
                raise _CliError(f"No user named {args.username!r}.")
            try:
                revoked = set_active(db, CLI_ACTOR, user, args.state == "on", ip=None)
            except AdminError as exc:
                raise _CliError(exc.message) from exc
            name = user.username
    finally:
        engine.dispose()
    state = "active" if args.state == "on" else f"inactive, {revoked} session(s) revoked"
    print(f"User {name!r} is now {state}.")
    return 0


def _storage_cleanup(args: argparse.Namespace) -> int:
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.modules.documents.batches import BatchStore
    from baza_wiedzy.modules.documents.storage import LocalStorage

    settings = Settings()
    if args.dry_run:
        return _storage_preview(settings, args)
    removed = LocalStorage(settings.storage_dir).cleanup_incoming(int(args.older_than * 3600))
    print(f"Removed {removed} orphaned incoming file(s) from {settings.storage_dir}/.incoming.")
    # Upload results and files held as possible duplicates: UPLOAD_BATCH_HOURS (ADR-032).
    batches = BatchStore(settings.storage_dir).cleanup(settings.upload_batch_hours * 3600)
    print(
        f"Removed {batches} expired upload batch(es) from {settings.storage_dir}/.batches "
        f"(older than UPLOAD_BATCH_HOURS={settings.upload_batch_hours})."
    )
    return _deleted_and_orphaned_files(settings, args)


def _storage_preview(settings: Settings, args: argparse.Namespace) -> int:
    """`storage-cleanup --dry-run`: what would be removed, nothing is. Exit 1 when versions
    have no original file (after a restore: the files were not restored, or the wrong volume)
    or when the orphans are more than the brake allows (ADR-038, ADR-041)."""
    from baza_wiedzy.core.db.session import make_engine, make_session_factory
    from baza_wiedzy.modules.documents import deletion
    from baza_wiedzy.modules.documents.storage import LocalStorage

    storage = LocalStorage(settings.storage_dir)
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as db:
            pending = deletion.pending_file_deletions(db)
            orphans, scanned = deletion.unreferenced(
                db, storage, int(max(args.orphans_older_than, 1) * 3600)
            )
            missing, versions = deletion.missing_originals(db, storage)
    finally:
        engine.dispose()
    limit = max(10, scanned // 100)
    print("Dry run: nothing is removed.")
    print(f"Files of deleted versions to remove: {pending}.")
    print(
        f"Originals that no version refers to: {len(orphans)} of {scanned} (brake above {limit})."
    )
    print(f"Versions without their original file: {len(missing)} of {versions}.")
    for version_id in missing[:20]:
        print(f"  {version_id}")
    if missing:
        print("Files are missing: restore them (or check the storage volume) before anything else.")
        return 1
    if len(orphans) > limit:
        print("Too many unreferenced originals: check DATABASE_URL and the last restore.")
        return 1
    return 0


def _deleted_and_orphaned_files(settings: Settings, args: argparse.Namespace) -> int:
    """Files of deleted versions whose removal did not finish (doc_file_deletions), and
    originals no version refers to (ADR-038)."""
    from baza_wiedzy.core.db.session import make_engine, make_session_factory
    from baza_wiedzy.modules.documents import deletion
    from baza_wiedzy.modules.documents.storage import LocalStorage

    if args.orphans_older_than < 1:
        print("--orphans-older-than must be at least 1 hour (uploads in progress).")
        return 2
    storage = LocalStorage(settings.storage_dir)
    engine = make_engine(settings)
    try:
        with make_session_factory(engine)() as db:
            done, failing = deletion.purge_pending(db, storage)
            orphans, scanned = deletion.unreferenced(
                db, storage, int(args.orphans_older_than * 3600)
            )
    finally:
        engine.dispose()
    print(f"Files of deleted versions removed: {done}; still failing: {failing}.")
    # Safety brake: many unreferenced originals usually mean a wrong DATABASE_URL or a restore
    # of the database without the files, not real orphans.
    limit = max(10, scanned // 100)
    if len(orphans) > limit and not args.remove_many_orphans:
        print(
            f"Originals that no version refers to: {len(orphans)} of {scanned}; NOT removed "
            f"(more than {limit}). Check DATABASE_URL and the last restore; to remove them "
            "anyway run again with --remove-many-orphans."
        )
        return 1
    removed = 0
    for key in orphans:
        try:
            removed += storage.remove(key) > 0
        except OSError as exc:
            print(f"Could not remove the orphaned original {key}: {type(exc).__name__}")
    print(f"Originals that no version refers to: {len(orphans)} of {scanned}; removed {removed}.")
    return 1 if failing or removed < len(orphans) else 0


def _categories_list(args: argparse.Namespace) -> int:
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.session import make_engine, make_session_factory
    from baza_wiedzy.modules.documents import categories

    engine = make_engine(Settings())
    try:
        with make_session_factory(engine).begin() as db:
            counts = categories.assignment_counts(db)
            rows = [(c.id, c.name, counts.get(c.id, 0)) for c in categories.all_categories(db)]
    finally:
        engine.dispose()
    for category_id, name, count in rows:
        print(f"{category_id}  {count:>6}  {name}")
    print(f"{len(rows)} category(ies).")
    return 0


def _document_ids(args: argparse.Namespace) -> list[uuid.UUID]:
    values = list(args.document or [])
    if args.ids_file:
        stream = sys.stdin if args.ids_file == "-" else open(args.ids_file, encoding="utf-8")  # noqa: SIM115
        with stream:
            values += [line.split("#", 1)[0].strip() for line in stream]
    ids: list[uuid.UUID] = []
    for value in values:
        if not value:
            continue
        try:
            ids.append(uuid.UUID(value))
        except ValueError:
            raise _CliError(f"Not a document ID: {value!r}.") from None
    if not ids:
        raise _CliError("No document IDs (--document or --ids-file).")
    return ids


def _categories_assign(args: argparse.Namespace) -> int:
    """Bulk assignment (e.g. after an import), audited per document with source cli."""
    from baza_wiedzy.core.audit.service import CLI_ACTOR
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.db.session import make_engine, make_session_factory
    from baza_wiedzy.modules.documents import categories

    document_ids = _document_ids(args)
    engine = make_engine(Settings())
    try:
        with make_session_factory(engine).begin() as db:
            chosen = []
            for raw in args.category:
                category = categories.find_by_name(db, raw)
                if category is None and args.create_missing and not args.remove:
                    try:
                        category = categories.create(db, CLI_ACTOR, raw, ip=None)
                    except categories.CategoryError as exc:
                        raise _CliError(exc.message % exc.params) from exc
                    print(f"Created the category {category.name!r}.")
                if category is None:
                    raise _CliError(
                        f"No category named {raw!r} (see: baza-wiedzy categories list; "
                        "--create-missing creates it)."
                    )
                chosen.append(category.id)
            try:
                changed, unchanged = categories.assign_many(
                    db, CLI_ACTOR, document_ids, chosen, remove=args.remove
                )
            except categories.CategoryError as exc:
                raise _CliError(exc.message % exc.params) from exc
    finally:
        engine.dispose()
    verb = "removed from" if args.remove else "assigned to"
    print(f"Categories {verb} {changed} document(s); {unchanged} already as requested.")
    return 0


def _cli_runtime() -> Runtime:
    from baza_wiedzy.core import runtime
    from baza_wiedzy.core.config import Settings
    from baza_wiedzy.core.queue import setup_broker
    from baza_wiedzy.core.registry import load_registry

    settings = Settings()
    registry = load_registry(settings.enabled_modules)
    if "ingestion" not in registry:
        raise _CliError("The ingestion module is not enabled (ENABLED_MODULES).")
    setup_broker(settings, registry)
    return runtime.build(settings, registry)


def _reprocess(args: argparse.Namespace) -> int:
    import uuid

    from baza_wiedzy.core.audit.service import CLI_ACTOR
    from baza_wiedzy.modules.documents.services import api as documents
    from baza_wiedzy.modules.ingestion import startup
    from baza_wiedzy.modules.ingestion.services import api
    from baza_wiedzy.modules.ingestion.tasks import enqueue

    if not (args.ids or args.failed or args.stuck or args.after_restore):
        raise _CliError("Give document or version IDs, --failed, --stuck or --after-restore.")
    rt = _cli_runtime()
    try:
        if args.stuck or args.after_restore:
            result = startup.recover(rt, after_restore=args.after_restore)
            print(
                f"Stuck versions: {result.requeued_stuck} queued again, {result.failed_stuck} "
                f"failed (no attempts left); waiting versions queued again: "
                f"{result.requeued_pending}; OCR queued again: {result.ocr_requeued}; "
                f"previews queued again: {result.previews_requeued}."
            )
        targets: list[uuid.UUID] = []
        with rt.session_factory() as db:
            if args.failed:
                targets.extend(documents.ids_with_status(db, documents.FAILED))
            for raw in args.ids:
                try:
                    key = uuid.UUID(raw)
                except ValueError as exc:
                    raise _CliError(f"Not an ID: {raw!r}.") from exc
                if db.get(documents.Version, key) is not None:
                    targets.append(key)
                    continue
                document = db.get(documents.Document, key)
                if document is None or document.latest_version_id is None:
                    raise _CliError(f"No document or version with ID {raw}.")
                targets.append(document.latest_version_id)
        queued = busy = 0
        for version_id in dict.fromkeys(targets):
            try:
                with rt.session_factory.begin() as db:
                    api.request_reprocess(db, rt.settings, version_id, actor=CLI_ACTOR, ip=None)
            except api.ReprocessBusy:
                busy += 1
                print(f"  {version_id}: being processed right now, skipped")
                continue
            enqueue(version_id, rt.settings)
            queued += 1
        if targets:
            print(f"Queued for processing again: {queued}; skipped (busy): {busy}.")
    finally:
        rt.close()
    return 0


def _previews(args: argparse.Namespace) -> int:
    """`previews --missing [--failed]` and `previews ID...` (Phase 5 stage D, ADR-039)."""
    import uuid

    from baza_wiedzy.modules.documents.services import api as documents
    from baza_wiedzy.modules.ingestion.tasks import enqueue_preview

    if bool(args.ids) == bool(args.missing):
        raise _CliError("Give document or version IDs, or --missing (not both).")
    rt = _cli_runtime()
    try:
        if args.missing:
            # After a restore the database says "ready" but derived/ is not in the backup.
            with rt.session_factory.begin() as db:
                lost = documents.forget_lost_previews(db, rt.settings.storage_dir)
            if lost:
                print(f"Previews marked ready whose files are missing: {lost} (rendered again).")
        with rt.session_factory() as db:
            if args.missing:
                targets = documents.previews.missing(db, failed_too=args.failed)
            else:
                targets = []
                for raw in args.ids:
                    try:
                        key = uuid.UUID(raw)
                    except ValueError as exc:
                        raise _CliError(f"Not an ID: {raw!r}.") from exc
                    if db.get(documents.Version, key) is not None:
                        targets.append(key)
                        continue
                    document = db.get(documents.Document, key)
                    if document is None or document.latest_version_id is None:
                        raise _CliError(f"No document or version with ID {raw}.")
                    targets += [
                        v
                        for v in (document.latest_version_id, document.published_version_id)
                        if v is not None
                    ]
        targets = list(dict.fromkeys(targets))
        queued: list[uuid.UUID] = []
        for start in range(0, len(targets), 500):
            with rt.session_factory.begin() as db:
                queued += documents.previews.request(
                    db, targets[start : start + 500], failed_too=args.failed or bool(args.ids)
                )
        for version_id in queued:
            enqueue_preview(version_id, rt.settings)
        print(
            f"Queued for preview: {len(queued)}; nothing to do (not a PDF, already done or "
            f"waiting): {len(targets) - len(queued)}."
        )
    finally:
        rt.close()
    return 0


def _ocr(args: argparse.Namespace) -> int:
    """`ocr --pending [--max-pages N]` and `ocr ID...` (Phase 4 stage B, ADR-033)."""
    import uuid

    from baza_wiedzy.core.audit.service import CLI_ACTOR
    from baza_wiedzy.modules.documents.services import api as documents
    from baza_wiedzy.modules.ingestion.services import api
    from baza_wiedzy.modules.ingestion.tasks import enqueue_ocr

    if bool(args.ids) == bool(args.pending):
        raise _CliError("Give document or version IDs, or --pending (not both).")
    if args.max_pages is not None and not args.pending:
        raise _CliError("--max-pages works with --pending only.")
    if args.ignore_page_limit and not args.ids:
        raise _CliError("--ignore-page-limit works with document or version IDs only.")
    rt = _cli_runtime()
    try:
        if not rt.settings.ocr_enabled:
            raise _CliError("OCR is switched off (OCR_ENABLED=false).")
        targets: list[uuid.UUID] = []
        too_large = 0
        with rt.session_factory() as db:
            if args.pending:
                for version_id, pages in documents.ocr_candidates(db):
                    if pages is None:
                        pages = api.count_scanned_pages(db, version_id)
                    if args.max_pages is not None and pages > args.max_pages:
                        too_large += 1
                        continue
                    targets.append(version_id)
            for raw in args.ids:
                try:
                    key = uuid.UUID(raw)
                except ValueError as exc:
                    raise _CliError(f"Not an ID: {raw!r}.") from exc
                if db.get(documents.Version, key) is not None:
                    targets.append(key)
                    continue
                document = db.get(documents.Document, key)
                if document is None or document.latest_version_id is None:
                    raise _CliError(f"No document or version with ID {raw}.")
                targets.append(document.latest_version_id)
        queued = unchanged = 0
        for version_id in dict.fromkeys(targets):
            with rt.session_factory.begin() as db:
                started = api.request_ocr(
                    db,
                    version_id,
                    actor=CLI_ACTOR,
                    ip=None,
                    source="cli_override" if args.ignore_page_limit else "cli",
                    ignore_page_limit=args.ignore_page_limit,
                )
            if started:
                queued += 1
            else:
                unchanged += 1
                hint = "" if args.ignore_page_limit else "; skipped ones need --ignore-page-limit"
                print(f"  {version_id}: no scanned pages waiting for OCR (or already queued){hint}")
        if queued:
            enqueue_ocr(rt.settings, count=queued)
        print(f"Queued for OCR: {queued}; nothing to do: {unchanged}.")
        if too_large:
            print(f"Left out (more scanned pages than --max-pages {args.max_pages}): {too_large}.")
    finally:
        rt.close()
    return 0


def _events_redeliver(_: argparse.Namespace) -> int:
    from baza_wiedzy.modules.ingestion import outbox

    rt = _cli_runtime()
    try:
        delivery = outbox.deliver(rt.session_factory, rt.events)
        pruned = outbox.prune(rt.session_factory, older_than_days=rt.settings.outbox_retention_days)
        with rt.session_factory() as db:
            left = outbox.undelivered(db)
    finally:
        rt.close()
    print(
        f"Events delivered: {delivery.delivered}, failed: {delivery.failed}, still undelivered: "
        f"{left}; old delivered entries removed: {pruned}."
    )
    return 0 if delivery.failed == 0 else 1


def _search_runtime() -> Runtime:
    rt = _cli_runtime()
    if "search" not in rt.registry:
        rt.close()
        raise _CliError("The search module is not enabled (ENABLED_MODULES).")
    return rt


def _reindex_search(args: argparse.Namespace) -> int:
    import time
    import uuid

    from baza_wiedzy.modules.documents.services import api as documents
    from baza_wiedzy.modules.search import indexer

    if not (args.all or args.missing or args.document or args.version):
        raise _CliError("Give --all, --missing, --document ID or --version ID.")
    rt = _search_runtime()
    started = time.monotonic()
    try:
        with rt.session_factory() as db:
            result = indexer.check(db)
            targets: list[uuid.UUID] = []
            if args.all:
                targets = [*result.missing, *indexer.indexed_counts(db), *result.different]
                targets = [v for v in dict.fromkeys(targets) if v not in result.orphaned]
            elif args.missing:
                targets = [*result.missing, *result.different, *result.stale]
            for raw in args.version or []:
                targets.append(uuid.UUID(raw))
            for raw in args.document or []:
                document = db.get(documents.Document, uuid.UUID(raw))
                if document is None:
                    raise _CliError(f"No document with ID {raw}.")
                targets.extend(v.id for v in documents.versions_of(db, document))
        indexed = indexer.index_many(rt.session_factory, list(dict.fromkeys(targets)))
        if (args.all or args.missing) and result.orphaned:
            indexer.remove_orphans(rt.session_factory, result.orphaned)
        if args.all:
            with rt.engine.connect() as conn:  # rebuild the GIN indexes after a full rewrite
                conn.exec_driver_sql("REINDEX TABLE srch_parts")
                conn.exec_driver_sql("REINDEX TABLE srch_documents")
                conn.commit()
    except ValueError as exc:
        raise _CliError(f"Not an ID: {exc}.") from exc
    finally:
        rt.close()
    removed = len(result.orphaned) if args.all or args.missing else 0
    took = time.monotonic() - started
    print(f"Indexed {indexed} version(s); removed {removed} orphaned; took {took:.1f} s.")
    return 0


def _search_check(_: argparse.Namespace) -> int:
    from baza_wiedzy.modules.search import indexer

    rt = _search_runtime()
    try:
        with rt.session_factory() as db:
            result = indexer.check(db)
    finally:
        rt.close()
    print(f"Extracted versions: {result.versions}")
    for label, ids in (
        ("not indexed", result.missing),
        ("different number of parts", result.different),
        ("indexed but no longer extracted or an older version", result.orphaned),
        ("title or description changed after indexing", result.stale),
    ):
        print(f"  {label}: {len(ids)}")
        for version_id in ids[:20]:
            print(f"    {version_id}")
        if len(ids) > 20:
            print(f"    ... and {len(ids) - 20} more")
    if result.ok:
        print("Search index OK.")
        return 0
    print(
        "Search index differs from the extracted text: run `baza-wiedzy reindex-search --missing`."
    )
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="baza-wiedzy")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    migrate = commands.add_parser(
        "migrate", help="apply all database migrations (core and every module)"
    )
    migrate.set_defaults(handler=_migrate)

    schema_compare = commands.add_parser(
        "schema-compare",
        help="compare schema revisions of a backup with this code: same, older or newer "
        "(no database needed)",
    )
    schema_compare.add_argument("revisions", nargs="+", metavar="REVISION")
    schema_compare.set_defaults(handler=_schema_compare)

    rollback_check = commands.add_parser(
        "rollback-check",
        help="can the release with these script heads run on this schema? exit 3: a contract "
        "migration is in between (rollback.sh; no database needed)",
    )
    rollback_check.add_argument("heads", nargs="+", metavar="HEAD")
    rollback_check.set_defaults(handler=_rollback_check)

    search_probe = commands.add_parser(
        "search-probe",
        help="one search over every document; prints the count and time only (update.sh)",
    )
    search_probe.set_defaults(handler=_search_probe)

    revision = commands.add_parser(
        "revision", help="create an empty migration in the branch of a module (development)"
    )
    revision.add_argument("--branch", required=True, help="core or a module name, e.g. search")
    revision.add_argument("-m", "--message", required=True, help="short description")
    revision.set_defaults(handler=_revision)

    create_admin = commands.add_parser(
        "create-admin",
        help="create the local break-glass admin, or reset its password (asks for the password)",
    )
    create_admin.add_argument("username", help="local user name, for example bw-admin")
    create_admin.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the password from standard input (one line) instead of asking twice",
    )
    create_admin.set_defaults(handler=_create_admin)

    unlock = commands.add_parser(
        "unlock-login", help="clear failed-login counters and locks for a user name and/or address"
    )
    unlock.add_argument("--user", help="user name (all addresses)")
    unlock.add_argument("--ip", help="client address (all user names)")
    unlock.set_defaults(handler=_unlock_login)

    ad_check = commands.add_parser(
        "ad-check", help="test the Active Directory configuration (read-only diagnostics)"
    )
    ad_check.add_argument("--user", help="AD login to look up, e.g. jan or FIRMA\\jan")
    ad_check.add_argument(
        "--password", action="store_true", help="also test the user's password (asked)"
    )
    ad_check.set_defaults(handler=_ad_check)

    users_cmd = commands.add_parser("users", help="list users; set the password of a local account")
    users_actions = users_cmd.add_subparsers(dest="users_command", metavar="ACTION", required=True)
    users_list = users_actions.add_parser(
        "list", help="login, source (local/ad), active, roles, last login"
    )
    users_list.set_defaults(handler=_users_list)
    set_password = users_actions.add_parser(
        "set-password",
        help="new password for a LOCAL account (asked twice; never an argument); revokes sessions",
    )
    set_password.add_argument("username")
    set_password.add_argument(
        "--password-stdin", action="store_true", help="read the password from one line of stdin"
    )
    set_password.set_defaults(handler=_users_set_password)

    user_active = commands.add_parser(
        "user-active", help="activate or deactivate a user (the last active admin is protected)"
    )
    user_active.add_argument("username")
    user_active.add_argument("state", choices=["on", "off"])
    user_active.set_defaults(handler=_user_active)

    categories_cmd = commands.add_parser(
        "categories", help="list categories; assign them to many documents (e.g. an import)"
    )
    categories_actions = categories_cmd.add_subparsers(
        dest="categories_command", metavar="ACTION", required=True
    )
    categories_list = categories_actions.add_parser(
        "list", help="ID, number of documents, name (Polish order)"
    )
    categories_list.set_defaults(handler=_categories_list)
    assign = categories_actions.add_parser(
        "assign",
        help="add (or --remove) categories to documents given by ID; audited per document",
    )
    assign.add_argument(
        "--category", action="append", required=True, metavar="NAME",
        help="category name (letter case and Polish characters do not matter); repeatable",
    )  # fmt: skip
    assign.add_argument("--document", action="append", metavar="ID", help="document ID; repeatable")
    assign.add_argument(
        "--ids-file", metavar="FILE", help="file with one document ID per line ('-': stdin)"
    )
    assign.add_argument(
        "--create-missing", action="store_true", help="create categories that do not exist"
    )
    assign.add_argument("--remove", action="store_true", help="remove instead of adding")
    assign.set_defaults(handler=_categories_assign)

    cleanup = commands.add_parser(
        "storage-cleanup",
        help="remove orphaned files of interrupted uploads (.incoming/), expired upload "
        "batches with their undecided duplicates (.batches/), files of deleted versions not "
        "removed yet and originals no version refers to",
    )
    cleanup.add_argument(
        "--older-than",
        type=float,
        default=1.0,
        metavar="HOURS",
        help="age limit for .incoming/ (default 1; .batches/ uses UPLOAD_BATCH_HOURS)",
    )
    cleanup.add_argument(
        "--orphans-older-than",
        type=float,
        default=24.0,
        metavar="HOURS",
        help="age limit for originals no version refers to (default 24, at least 1): a file "
        "stored by an upload whose database transaction has not committed yet is younger",
    )
    cleanup.add_argument(
        "--remove-many-orphans",
        action="store_true",
        help="remove unreferenced originals even when there are more than max(10, 1%%)",
    )
    cleanup.add_argument(
        "--dry-run",
        action="store_true",
        help="only report; exit 1 when versions have no original file (after a restore)",
    )
    cleanup.set_defaults(handler=_storage_cleanup)

    reprocess = commands.add_parser(
        "reprocess",
        help="process documents again (audited), or recover versions stuck in processing",
    )
    reprocess.add_argument(
        "ids", nargs="*", metavar="ID", help="document ID (its latest version) or version ID"
    )
    reprocess.add_argument("--failed", action="store_true", help="every version that failed")
    reprocess.add_argument(
        "--stuck",
        action="store_true",
        help="versions processing longer than INGEST_STALE_MINUTES, and waiting ones (no audit)",
    )
    reprocess.add_argument(
        "--after-restore",
        action="store_true",
        help="like --stuck, but every version in processing and every running OCR counts as "
        "stuck at once; only while no worker runs (restore.sh, ADR-041)",
    )
    reprocess.set_defaults(handler=_reprocess)

    ocr = commands.add_parser(
        "ocr",
        help="start OCR of scanned pages (audited): documents by ID, or every one still waiting",
    )
    ocr.add_argument(
        "ids", nargs="*", metavar="ID", help="document ID (its latest version) or version ID"
    )
    ocr.add_argument(
        "--pending",
        action="store_true",
        help='every version "wymaga OCR" never started or on hold (none, on_hold)',
    )
    ocr.add_argument(
        "--max-pages",
        type=int,
        metavar="N",
        help="with --pending: only versions with at most N scanned pages",
    )
    ocr.add_argument(
        "--ignore-page-limit",
        action="store_true",
        help='with IDs: also documents "OCR pominięty" (more than OCR_MAX_PAGES scanned pages); '
        "that attempt ignores the limit (audited, source cli_override)",
    )
    ocr.set_defaults(handler=_ocr)

    previews = commands.add_parser(
        "previews",
        help="render page previews of PDF versions in the worker (queue preview)",
    )
    previews.add_argument(
        "ids",
        nargs="*",
        metavar="ID",
        help="document ID (its latest and published version) or version ID; failed ones again",
    )
    previews.add_argument(
        "--missing",
        action="store_true",
        help="the latest and published PDF version of every document without a preview "
        "(after an import, or after switching PREVIEW_AUTO on)",
    )
    previews.add_argument(
        "--failed", action="store_true", help="with --missing: also failed and skipped ones"
    )
    previews.set_defaults(handler=_previews)

    events = commands.add_parser("events", help="event outbox of the ingestion module")
    events_commands = events.add_subparsers(dest="events_command", metavar="ACTION", required=True)
    redeliver = events_commands.add_parser(
        "redeliver", help="deliver events that were not delivered yet; remove old delivered ones"
    )
    redeliver.set_defaults(handler=_events_redeliver)

    reindex = commands.add_parser(
        "reindex-search",
        help="rebuild the search index from the extracted text (after a dictionary change: --all)",
    )
    reindex.add_argument("--all", action="store_true", help="every extracted version")
    reindex.add_argument(
        "--missing", action="store_true", help="only what search-check reports (and orphans)"
    )
    reindex.add_argument("--document", action="append", metavar="ID", help="a document")
    reindex.add_argument("--version", action="append", metavar="ID", help="a version")
    reindex.set_defaults(handler=_reindex_search)

    search_check = commands.add_parser(
        "search-check",
        help="compare the search index with the extracted text (exit 1 if different)",
    )
    search_check.set_defaults(handler=_search_check)

    worker_ping = commands.add_parser(
        "worker-ping", help="send a test job and wait until a worker has processed it"
    )
    worker_ping.add_argument("--timeout", type=float, default=10.0, help="seconds to wait")
    worker_ping.set_defaults(handler=_worker_ping)

    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        return int(args.handler(args))
    except Exception as exc:  # readable message for operators; details with --traceback later
        from baza_wiedzy.core.auth.accounts import AccountError
        from baza_wiedzy.core.auth.ldap import LdapConfigError
        from baza_wiedzy.core.db.migrate import MigrationError
        from baza_wiedzy.core.registry import ModuleError

        if isinstance(
            exc, MigrationError | ModuleError | AccountError | _CliError | LdapConfigError
        ):
            print(f"error: {exc}", file=sys.stderr)
            return 1
        raise


if __name__ == "__main__":
    sys.exit(main())
