# Authentication, permissions and audit

> Applies to: v0.6.0 · Last reviewed: 2026-12-16

## Authentication

### Sessions

- Login page: `/login`. Every page except `/login`, `/health`, `/ready` and `/static/` needs a session; without one the browser is redirected to `/login?next=<page>` (HTMX requests get `401` with `HX-Redirect`). After login the user returns to `next` (only local paths are accepted).
- After a successful login the server creates a row in `sessions` and sets the cookie `__Host-bw_session` with a random token (256 bits); only its SHA-256 is stored. Cookie flags: `HttpOnly`, `Secure`, `SameSite=Lax`, `Path=/`, no `Domain` (the `__Host-` prefix enforces this).
- **Every login creates a new session** and deletes the session the browser had before (if any), so a session id planted before login is never used (session fixation).
- Idle limit `SESSION_IDLE_MINUTES` (default 120) and absolute lifetime `SESSION_ABSOLUTE_HOURS` (default 12). An expired session is deleted at its next use; expired rows are also purged at every login. Logout (`POST /logout`) deletes the session. Admins can revoke all sessions of a user (admin panel, user page); `create-admin` revokes them on a password reset.
- Deactivating a user (or a failed AD check at the next login) ends access at the next request: every request checks that the user is active. **A user disabled in AD keeps an already open session until it expires** (at most `SESSION_ABSOLUTE_HOURS`): the application asks AD only at login. To cut access at once, deactivate the user or revoke their sessions in the admin panel.
- **CSRF**: every state-changing request (POST, PUT, PATCH, DELETE, including HTMX) must carry a token: `HMAC-SHA256(SECRET_KEY, session)` (before login: bound to the cookie `__Host-bw_pre`). Forms send it in the hidden field `csrf_token`; HTMX sends the header `X-CSRF-Token` (set once on `<body>`). Requests with another site's `Origin` or `Sec-Fetch-Site: cross-site` are refused as well. Refusal: `403` page in the application layout, "Żądanie odrzucone", with the links "Wróć na stronę główną" and "Zaloguj ponownie"; nothing is changed. Each refusal is logged as `CSRF check refused a request: reason=<reason> method=<method> path=<path>` (never token values or user data), reasons: `no_session` (no session and no pre-session cookie), `cross_site`, `missing_token`, `mismatch` (token of another session, for example a page open across a login), `session_mismatch` (same, the request has no session any more). A multipart form (file upload) without the header must have `csrf_token` as its **first** field: only the beginning of the body (at most 64 KB) is read, the files stream on untouched; a token placed after the files is refused (ADR-032). Templates: the admin macro `csrf()` must be imported `with context` (`{% from "admin/_macros.html" import csrf with context %}`); an empty token fails the page instead of rendering a field that would always be refused, and `tests/integration/test_form_csrf.py` submits every POST form with the token it renders.
- **Failed logins** are counted in Redis in a window of `LOGIN_WINDOW_MINUTES` (15) for three scopes: the user name (`LOGIN_MAX_FAILURES_ACCOUNT`, 30), the pair user name + address (`LOGIN_MAX_FAILURES_ACCOUNT_IP`, 5) and the address (`LOGIN_MAX_FAILURES_IP`, 20). Reaching a threshold locks that scope for `LOGIN_LOCKOUT_MINUTES` (15); the lock expires by itself. The high account threshold keeps an attacker from locking a colleague out from another address. Locks are counted for every typed name, existing or not, so "too many attempts" (HTTP 429) says nothing about whether an account exists. Unlock earlier: `docker compose exec app baza-wiedzy unlock-login --user <name>` and/or `--ip <address>` (audited as `cli.unlock_login`). If Redis is down, logins still work without limits and the error is logged (`login limiter: Redis unavailable`).
- **One answer for every failure**: wrong password, unknown user, inactive account all give `401` and "Nieprawidłowa nazwa użytkownika lub hasło." For unknown names the server still computes an Argon2 hash, so the response time is similar. The audit log stores the typed name only if the account exists (`known_user: false` otherwise), because people sometimes type a password into the name field.
- **Client address**: the app is reached only through Caddy. Caddy replaces any client-supplied `X-Forwarded-For`; uvicorn accepts that header only from the proxy's fixed address (`FORWARDED_ALLOW_IPS` = `PROXY_IP`, see [deployment-operations.md](deployment-operations.md#configuration)). The address is used for limits and the audit log. The chain: Caddy takes the address of the TCP connection it receives (`remote_ip` in its JSON log), ignores any `X-Forwarded-For` sent by the client (no `trusted_proxies` configured) and passes its own; uvicorn (`--proxy-headers`) uses it only for connections from `PROXY_IP`. Checked on 2026-11-17: a login with a forged `X-Forwarded-For: 203.0.113.99` is audited with the real connection address. The application can only be as precise as what Caddy sees: in development (Docker Engine in WSL2, browser on Windows) every request reaches Caddy through the port forwarding of WSL and Docker's userland proxy, so Caddy, the limits and the audit log see the Docker gateway (`172.30.70.1`). On a Linux server, connections from other hosts are forwarded by iptables/nftables DNAT, which keeps the client address; check it after installation (Phase 7): `docker compose logs proxy | grep -o '"remote_ip":"[^"]*"' | sort | uniq -c` must show the workstations' addresses. If it shows the gateway, the Docker daemon is using its userland proxy for these connections: set `"userland-proxy": false` in `/etc/docker/daemon.json` and restart Docker. A load balancer or another proxy in front of Caddy would need `trusted_proxies` in the Caddyfile (not configured).
- **Security headers** (set by the application on every response): `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin` and `Cache-Control: no-store` for pages (not for `/static/`). HTMX runs with `allowEval: false`, `includeIndicatorStyles: false`, `selfRequestsOnly: true`. Caddy adds HSTS.
- `SECRET_KEY` (at least 32 characters) signs the CSRF tokens; the application refuses to start with a weak value. Changing it invalidates open forms (users reload the page), not sessions.

### Active Directory (LDAP over TLS)

Enabled with `LDAP_ENABLED=true`. When it is `false` (default), only local accounts can log in, the application logs `Active Directory login disabled (LDAP_ENABLED=false): local accounts only` at start, and an AD name gets the usual "Nieprawidłowa nazwa użytkownika lub hasło.".

Flow of an AD login:
1. The user types a name and password on `/login`. If a **local** account has that name, only the local password is checked (the break-glass admin always works). Otherwise:
2. The name is **normalized** (next paragraph). The failed-login limits use the normalized name, so all spellings share the counters.
3. A blank password (empty or only spaces) is refused **before** any LDAP request: an LDAP simple bind with an empty password can succeed as an anonymous bind.
4. The application connects over LDAPS (`LDAP_URI`; several URIs are tried in order when one is unreachable), binds with the read-only service account and searches `(&LDAP_USER_FILTER(LDAP_LOGIN_ATTRIBUTE=<name>))` under `LDAP_BASE_DN`; the name is escaped (`*`, `(`, `)`, `\`, NUL). Exactly one entry must match.
5. Accounts disabled in AD (`userAccountControl` bit `ACCOUNTDISABLE`) are refused.
6. The application binds as the user (DN + typed password). Success = password verified; AD passwords are never stored or logged.
7. Groups are read with a paged search (`LDAP_PAGE_SIZE`): direct membership, or with `LDAP_NESTED_GROUPS=true` all groups reached through nested groups (`member:1.2.840.113556.1.4.1941:`).
8. The user row is created or updated just in time, identified by `objectGUID` (a renamed AD account stays the same user). An account created in advance by an admin (same name, no GUID yet) is linked at the first login. A local account is never taken over: an AD login whose name equals a local account's name is refused and logged as an error for the administrator.
9. Roles with `source = ad` are recalculated from `ad_group_role_map` (group DNs compared ignoring case); roles with `source = manual` are kept. A user without any mapped group and without a manual role logs in but has no permissions (the start page says so); an admin sees them in the user list.

Every failure (wrong password, unknown name, disabled in AD, blank password) gives the same answer as a local failure (`401`, same message) and counts towards the same limits.

**Name normalization.** With `LDAP_LOGIN_ATTRIBUTE=sAMAccountName` (default): the domain prefix `FIRMA\` and any `@suffix` are removed and the rest is lower-cased: `FIRMA\Jan`, `jan@firma.local` and `JAN` all mean `jan`, the application user name. With `userPrincipalName`: the domain prefix is removed, a bare name gets `@LDAP_UPN_SUFFIX`, everything is lower-cased: `FIRMA\jan`, `jan` and `Jan@Firma.Local` all mean `jan@firma.local`. Assumption: **one AD domain** (confirmed, ADR-019), so the domain part of `FIRMA\` is not checked against anything and users of other trusted domains are not supported.

**Security of the connection.** Only `ldaps://` URIs are accepted. The server certificate is always verified against `LDAP_CA_FILE` (CA certificate in PEM) and the host name in `LDAP_URI` must match the certificate; there is no option to turn verification off. TLS 1.2 or newer. Referrals are not followed. Explicit timeouts: `LDAP_CONNECT_TIMEOUT_SECONDS` (5) and `LDAP_RECEIVE_TIMEOUT_SECONDS` (10).

**When AD cannot be asked** (no domain controller reachable, certificate problem, service account refused): AD users see "Logowanie kontem firmowym jest chwilowo niedostępne…" (HTTP 503), the audit log gets `auth.ad_unavailable` with `reason` (`unreachable`, `tls`, `service_bind`, `error`) and no other details, the application log gets an error with the technical cause (for a certificate problem: `TLS/certificate verification failed … Check LDAP_CA_FILE …`). These attempts do not count towards the limits. The local break-glass admin keeps working.

**AD and open sessions.** AD is asked only at login. A user disabled in AD, or removed from a mapped group, keeps an open session and its permissions until the session ends (at most `SESSION_ABSOLUTE_HOURS`, default 12 h) or an admin deactivates the user or revokes their sessions.

Settings (environment, all listed in `.env.example`): `LDAP_ENABLED`, `LDAP_URI`, `LDAP_BIND_DN`, `LDAP_BIND_PASSWORD` or `LDAP_BIND_PASSWORD_FILE`, `LDAP_BASE_DN`, `LDAP_LOGIN_ATTRIBUTE`, `LDAP_UPN_SUFFIX`, `LDAP_USER_FILTER`, `LDAP_CA_FILE`, `LDAP_NESTED_GROUPS`, `LDAP_CONNECT_TIMEOUT_SECONDS`, `LDAP_RECEIVE_TIMEOUT_SECONDS`, `LDAP_PAGE_SIZE`. With `LDAP_ENABLED=true` the application refuses to start when the configuration is incomplete (for example `LDAP_URI 'ldap://…' must start with ldaps://`, `LDAP_CA_FILE … does not exist`).

Recommended AD groups (names are examples; the mapping is edited in the admin panel): `BazaWiedzy-Admins`, `BazaWiedzy-Publishers`, `BazaWiedzy-Readers`.

Audit actions of AD logins: `auth.login`, `auth.login_failed`, `auth.ad_unavailable`, `user.create` (first login, `source: ad_jit`), `user.ad_link` (account created in advance linked), `user.rename`, `user.roles_sync` (roles added/removed by group changes).

### Testing with a real Active Directory

Automated tests use a mock directory (ldap3 `MOCK_SYNC`), which cannot evaluate nested-group searches or check real certificates. Before the first production use, test against the real AD once, and again after changes of domain controllers, certificates or the group structure.

**Data needed from the AD administrator:**

| Item | Example | Goes to |
|---|---|---|
| Host names of 1-2 domain controllers with LDAPS (port 636) | `dc1.firma.local`, `dc2.firma.local` | `LDAP_URI=ldaps://dc1.firma.local:636,ldaps://dc2.firma.local:636` |
| CA certificate (PEM) that signed the DC certificates (root, plus intermediate if any, in one file) | `firma-root-ca.pem` | `./secrets/ldap/ca.pem` |
| Read-only service account: DN and password; password that does not expire (or a reminder) | `CN=svc-bazawiedzy,OU=Service Accounts,DC=firma,DC=local` | `LDAP_BIND_DN`, `./secrets/ldap/bind_password` |
| Base DN covering all users who should log in | `DC=firma,DC=local` or `OU=Staff,DC=firma,DC=local` | `LDAP_BASE_DN` |
| Login form users know: `sAMAccountName` or UPN, and the UPN suffix | `sAMAccountName`, `firma.local` | `LDAP_LOGIN_ATTRIBUTE`, `LDAP_UPN_SUFFIX` |
| DNs of the three application groups | `CN=BazaWiedzy-Readers,OU=Groups,DC=firma,DC=local` | admin panel, AD group mapping |
| Test accounts (with passwords, for the test only): **A** direct member of BazaWiedzy-Admins; **B** member of group X, where X is a member of BazaWiedzy-Readers (nested); **C** disabled account; **D** enabled account in no application group; **E** account with an expired or must-change password | `test-bw-a` … `test-bw-e` | the steps below |

**Steps** (on the server, in /srv/baza-wiedzy):
1. Files: `mkdir -p secrets/ldap && cp firma-root-ca.pem secrets/ldap/ca.pem && printf '%s' '<password>' > secrets/ldap/bind_password && sudo chown -R 10001:10001 secrets/ldap && chmod 400 secrets/ldap/*`. Check the certificate: `openssl s_client -connect dc1.firma.local:636 -CAfile secrets/ldap/ca.pem </dev/null | grep 'Verify return code'` → `Verify return code: 0 (ok)`.
2. `.env`: `LDAP_ENABLED=true`, the values from the table, `LDAP_BIND_PASSWORD_FILE=/run/secrets/ldap/bind_password`, `LDAP_NESTED_GROUPS=false` for now; `docker compose up -d app`. `docker compose logs app | grep 'Active Directory'` → `Active Directory login enabled (...)`.
3. Service account: `docker compose exec app baza-wiedzy ad-check` → `Service account bind: OK`.
4. User lookup: `docker compose exec app baza-wiedzy ad-check --user test-bw-a` → DN, `disabled in AD: False`, the groups including BazaWiedzy-Admins. Repeat with `FIRMA\test-bw-a` and `test-bw-a@firma.local`: the same `Normalized login`. Add `--password` to test the password (`User bind with the password: OK`).
5. Admin panel → AD groups: map the three group DNs to Admin, Publisher, Reader. `docker compose exec app baza-wiedzy ad-check --user test-bw-a` now prints `Roles from the group mapping: Admin`.
6. Browser logins: **A** logs in and sees the admin panel; log out. **D** logs in and sees "Twoje konto nie ma jeszcze żadnych uprawnień"; **C** and **E** get "Nieprawidłowa nazwa użytkownika lub hasło."; a wrong password for **A** gives the same message.
7. Nested groups: `ad-check --user test-bw-b` with `LDAP_NESTED_GROUPS=false` lists only group X (B has no role); set `LDAP_NESTED_GROUPS=true`, `docker compose up -d app`, `ad-check --user test-bw-b` now also lists BazaWiedzy-Readers and `Roles from the group mapping: Reader`; B logs in with the Reader role. Keep `true` if the company uses nested groups; note the login time (nested searches are slower on large directories).
8. Group change: remove **A** from BazaWiedzy-Admins in AD, wait for AD replication, log in again as A: the admin panel is gone; the audit log shows `user.roles_sync` with `removed: ["Admin"]`.
9. Failure cases: stop routing to the DCs or set a wrong host name in `LDAP_URI` → login of A shows "chwilowo niedostępne", audit `auth.ad_unavailable` (`unreachable`); put a wrong CA in `ca.pem` → the same with `reason: tls` and in `docker compose logs app` the message `TLS/certificate verification failed`; in both cases the break-glass admin can still log in. Restore the configuration.
10. Audit check: `docker compose exec db psql -U postgres -d <APP_DB_NAME> -c "SELECT at, action, actor_label, details FROM audit_log ORDER BY id DESC LIMIT 20"`. No passwords may appear anywhere (also `docker compose logs app | grep -i '<test password>'` must find nothing).
11. Delete or disable the test accounts **C**, **D**, **E** in AD and deactivate them in the admin panel.

Record the date, the result of each step and the values used (without passwords) in the operations log.

### Local break-glass admin

- Created with `docker compose exec app baza-wiedzy create-admin <username>`; the command asks for the password twice (never in arguments, never logged). Expected output: `Created the local admin 'bw-admin'.` For automation: `--password-stdin` reads one line from standard input, for example `docker compose exec -T app baza-wiedzy create-admin bw-admin --password-stdin < pw.txt`.
- The **same command resets the password** of an existing local admin: it also reactivates the account, restores the Admin role and revokes all its sessions (`Password reset for the local admin 'bw-admin'; account active, Admin role ensured, 2 session(s) revoked.`).
- Choose a name that does not exist in AD (for example `bw-admin`). User names are unique ignoring case across local and AD accounts; the command refuses the name of an AD account. A local account always logs in with its local password, also when AD is enabled.
- Password policy: 14 to 256 characters (`LOCAL_PASSWORD_MIN_LENGTH`, `LOCAL_PASSWORD_MAX_LENGTH`), no composition rules, no leading or trailing spaces; Unicode is normalized (NFKC). Store it in the company password manager.
- Hashed with Argon2id (argon2-cffi defaults: 3 iterations, 64 MiB, 4 lanes). At most `ARGON2_MAX_CONCURRENT` (default 3) hashes run at the same time per process, which caps the memory used by bursts of login attempts.
- Intended for emergencies and first setup. Audit actions: `cli.create_admin`, `cli.reset_password` (actor `cli`).
- **Other local accounts** (access recovery, ADR-029): `docker compose exec app baza-wiedzy users list` prints login, source (`local`/`ad`), active, roles and last login (Europe/Warsaw) — no hashes, e-mails or DNs. `docker compose exec app baza-wiedzy users set-password <login>` sets a new password for a **local** account: asked twice (or `--password-stdin`), never an argument, same policy as above; it revokes all sessions of the account, clears its login locks and records `user.password_reset_cli` (no password or hash). Expected: `Password changed for 'jan'; 2 session(s) revoked; login locks cleared (3 key(s)).` It does not reactivate the account or change roles (that is `user-active` and the admin panel; the break-glass admin keeps using `create-admin`). For an AD account it refuses: `error: 'jkowalski' is an Active Directory account: its password is managed in Active Directory, not here. Nothing was changed.`
- There is deliberately **no password reset by e-mail**: company accounts live in Active Directory (its own password processes), the few local accounts are reset by the operator on the server.

## Permission model

Permissions are fixed codes defined in the application. Roles are sets of permissions. A user's effective permissions are the union of all their roles. Admins can create new roles and choose their permissions in the UI; they cannot invent new permission codes.

### Permission catalog

| Code | Allows |
|---|---|
| `documents.read` | Search, view and download published documents |
| `documents.upload` | Upload documents (they start as drafts); new versions, title, description and categories of own documents |
| `documents.publish` | Publish and unpublish own documents |
| `documents.publish_any` | Publish and unpublish documents uploaded by others |
| `documents.read_drafts` | See and find all drafts |
| `documents.edit_any` | New versions, title, description, categories, archive and restore documents of others |
| `documents.delete` | Delete versions and documents permanently (duplicates, GDPR/RODO erasure); requires `documents.read_drafts` |
| `categories.manage` | Create, rename, delete categories ("Administracja → Kategorie"; assigning them to documents is editing a document, see below) |
| `users.manage` | Manage users, assign roles, revoke sessions |
| `roles.manage` | Create and edit roles, map AD groups to roles |
| `audit.view` | View the audit log |
| `settings.manage` | Change application settings (limits, AD settings that are not secret) |
| `system.view` | See version, queue and health status |

The catalog is assembled from the manifests of the enabled modules: the core provides `users.manage`, `roles.manage`, `audit.view`, `settings.manage` and `system.view`; the `documents` module provides `documents.*` and `categories.manage`. Permissions of a disabled module are absent from the catalog and ignored in roles (stored role assignments are kept, not deleted). Codes stay fixed in code: a module adds codes in its manifest, admins never invent them.

**Required permissions** (ADR-025): a manifest may declare that a code needs another one in the same role. `documents.publish_any`, `documents.edit_any` and `documents.delete` require `documents.read_drafts` (publishing or archiving other people's drafts is impossible without seeing them, and neither code shows drafts by itself). The role editor shows "wymaga: …" next to such a code and refuses to save a role that lacks a requirement ("Uprawnienie X wymaga też Y."). Roles saved before the rule existed are not changed automatically: the role list marks them "niespójna" and the role page names the missing codes; until fixed, their holders simply do not see other people's drafts. The default roles satisfy every requirement (test).

### Default roles

| Role | Permissions |
|---|---|
| Reader (UI: Czytelnik) | `documents.read` |
| Publisher (UI: Publikujący) | `documents.read`, `documents.upload`, `documents.publish` |
| Admin (UI: Administrator) | all permissions (immutable system role) |

All three are system roles: they cannot be deleted or renamed (the UI shows their names translated). The permissions of Reader and Publisher can be adjusted by an admin. Admin always holds the full catalog, including codes of modules added later, and is read-only in the permission matrix.

Rules enforced on the server (admin panel and CLI alike), each with a readable message:
- an admin cannot deactivate their own account or remove the Admin role from it;
- the last active user with the Admin role (from any source) cannot be deactivated and cannot lose the Admin role;
- deleting a custom role that users hold shows the affected users and needs an explicit confirmation;
- deactivating a user revokes all their sessions at once; changes of roles and permissions apply from the user's next request (permissions are read from the database on every request).

### Admin panel

`/admin` (link "Administracja" in the header, shown only to users with at least one admin permission; the server checks the permission on every route anyway). The navigation is built from the module manifests (`MenuItem` with `section="admin"`), so modules can add pages; an item is shown only to users who hold its permission.

| Page | Permission | What it does |
|---|---|---|
| Users `/admin/users` | `users.manage` | List with search (name, display name, e-mail), filters (source, active) and pages of 25. **Add an AD user in advance**: name and roles; the name is normalized like an AD login (`FIRMA\Nowak` → `nowak`) and linked to the AD account at its first login; local accounts are created only by `create-admin`. User page: roles given in the application (roles from AD groups are shown read-only), activate/deactivate, revoke all sessions. Data from AD (name, e-mail, DN) is read-only |
| Roles `/admin/roles` | `roles.manage` | List with user counts; new role; edit name, description and the permission matrix (codes grouped by module); delete with the list of affected users |
| AD groups `/admin/ad-groups` | `roles.manage` | Map a group DN to a role. The DN must be valid (`CN=…` or `OU=…` with `DC=` parts). Mapping to Admin requires ticking a confirmation after a warning. With AD enabled, the box "Check that the group exists in Active Directory" looks the group up first: not found → refused; AD unreachable → saved without the check, and the page says so |
| System `/admin/system` | `system.view` | Version, modules, user and session counts, `/ready` checks, AD settings (no secrets) |

Forms are plain HTML forms posted with the CSRF field, so every action works without JavaScript; HTMX only refreshes the tables while typing in a filter. Values from AD (names, DNs) are always HTML-escaped. Times are shown in Europe/Warsaw.

Audit actions written in the same transaction as the change: `user.create` (`source: ad_planned`), `user.activate`, `user.deactivate` (`revoked_sessions`), `user.roles_change` (`before`/`after` role names), `session.revoke`, `role.create`, `role.update` (`before`/`after` name and description), `role.permissions_change` (`before`, `after`, `added`, `removed` codes), `role.delete` (permissions and `affected_users`), `ad_map.create` (DN, role, `verification`: `found`/`not_checked`/`unavailable`), `ad_map.delete`.

Command line (`docker compose exec app baza-wiedzy …`):

| Command | Purpose |
|---|---|
| `create-admin <name> [--password-stdin]` | Create the local break-glass admin or reset its password |
| `users list` | Login, source, active, roles, last login of every account |
| `users set-password <name> [--password-stdin]` | New password of a local account; revokes sessions, clears login locks |
| `user-active <name> on\|off` | Activate or deactivate a user (same rules as the panel; `off` revokes sessions). Example: `User 'jan' is now inactive, 2 session(s) revoked.` |
| `unlock-login [--user <name>] [--ip <address>]` | Clear failed-login locks |
| `ad-check [--user <name>] [--password]` | Read-only test of the AD configuration |

If every admin account is unusable, `create-admin` restores access (it reactivates the local account and gives it the Admin role).

### Document visibility

| Document state | Who sees it |
|---|---|
| Draft | its owner, holders of `documents.read_drafts`, Admin |
| Published | its owner, everyone with `documents.read` |
| Archived | its owner, holders of `documents.edit_any`, Admin; never Readers |

The owner sees their own documents in every state. **Authors** of other people's documents (the "Autor" column of "Moje dokumenty", the author in search results, the author filter) are shown only to holders of `documents.read_drafts`, `documents.publish_any` or `documents.edit_any` (ADR-030); for everyone else the author is not even read from the database and an `author` parameter in the address is ignored, so nobody can probe for accounts. `documents.publish_any` and `documents.edit_any` do not show other people's drafts by themselves (they require `documents.read_drafts`, see above). This is enforced in SQL for lists, the document page, search and downloads (`documents/visibility.py`). Tests cover the role × action matrix.

"Przetwórz ponownie" (process a document again) and the OCR buttons "Uruchom OCR", "Uruchom OCR ponownie" and "Anuluj OCR": the owner with `documents.upload` for own documents, holders of `documents.edit_any` for any document they can see; others get 404 (document not visible) or 403. A document "OCR pominięty (za dużo stron)" has no button for anyone: only the operator starts it (`baza-wiedzy ocr <ID> --ignore-page-limit`). Upload of several files: "Wgraj mimo to" / "Pomiń" for a possible duplicate only by the user who uploaded it (`documents.upload`; another user's batch answers 404); "Wgraj mimo to" is audited as `document.upload`, "Pomiń" uploads nothing and is not audited. A possible duplicate is computed only against documents the uploader can see, so it never reveals another user's draft. The extracted text and e-mail headers are shown to everyone who can see the document.

### Publishing, archiving and download

Buttons on the document page (ordinary forms with the CSRF field; they work without JavaScript). A user acts only on documents they can see (otherwise 404):

| Action | From → to | Own document | Other people's document |
|---|---|---|---|
| Publikuj | draft → published | `documents.publish` | `documents.publish_any` |
| Cofnij publikację | published → draft | `documents.publish` | `documents.publish_any` |
| Archiwizuj | draft or published → archived | `documents.publish` | `documents.edit_any` |
| Przywróć | archived → draft | `documents.publish` | `documents.edit_any` |

Allowed but not permitted: 403 with a message. If the status changed after the page was shown (someone else acted), the action is refused with 409 "Stan dokumentu zmienił się w międzyczasie". Publication does not depend on processing: the page warns when the content cannot be found by search, or only partly (processing waiting, failed or "wymaga OCR"). Publishing sets the published version (the current one), the time and the person; unpublishing and restoring clear them; archiving keeps the published version. Default roles: a Publisher publishes, unpublishes, archives and restores own documents; Admin all documents; a Reader none.

**Download** ("Pobierz oryginał", `/documents/<id>/download`): everyone who can see the document; the published version of published and archived documents, the latest of drafts. The response is always `application/octet-stream` with `Content-Disposition: attachment` (the browser saves the file and never shows it inside the application), `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; sandbox` and `Cache-Control: private, no-store`; no partial downloads (Range). The file name is the sanitised name from the upload (with the extension of the detected type if it was different), sent as an ASCII fallback (`Łódź` → `Lodz`) and as the exact UTF-8 name. **Preview** ("Podgląd", `/documents/<id>/versions/<vid>/preview`, PDF only, ADR-039): the same rule as the download — everyone who can see the document gets the current version, the other versions only people who see the version history; everyone else 404. The page images (`…/preview/<n>`) are WebP with `Cache-Control: private, no-store`, `nosniff` and `CSP sandbox`. Opening the preview is audited once (`document.preview`); the pages are not.

**Versions, title and description** (Phase 5, ADR-036):

| Action | Own document | Other people's document |
|---|---|---|
| Wgraj nową wersję, Edytuj tytuł, opis i kategorie | `documents.upload` | `documents.edit_any` |
| Opublikuj tę wersję (also restoring an older version) | `documents.publish` | `documents.publish_any` |
| Version history, download of any version | the owner | `documents.read_drafts` |

Everyone else sees only the published version (number and publication date); another version's download or extracted text answers 404 for them.

**Hard deletion and duplicates** (Phase 5 stage C, ADR-038):

| Action | Reader | Publisher | Admin | Needed code |
|---|---|---|---|---|
| "Usuń trwale…" (whole document), "Usuń…" (one version) | no (403) | no (403), not even own documents | yes | `documents.delete`, document visible |
| … of the published version of a published document | — | — | with "Opublikuj w jej miejsce" or after unpublishing | in addition the right to publish that document |
| "Administracja → Duplikaty", "Zostaw zaznaczony, pozostałe zarchiwizuj" | no (403) | no (403) | yes | `documents.edit_any`; only documents the viewer can see |
| Link "Usuń trwale…" in the duplicate report | — | — | yes | `documents.delete` |

A document the deleter cannot see answers exactly like a deleted one ("Dokument nie istnieje (mógł zostać już usunięty)"), so the pages reveal nothing. The duplicate report never lists documents outside the viewer's visibility (a group whose other members are invisible is not shown).

Categories (ADR-037): everyone who sees a document sees its categories. The admin page "Kategorie" needs `categories.manage` only (a role with just that code sees "Administracja" with that one page); it does not allow assigning categories to documents. The search facet counts only documents the user can find, so it never reveals other people's drafts.

**Summary: default roles × actions** (0.6.0, after Phase 5 stages A–D; the codes decide, so a custom role behaves by its codes; "no" means 403, or 404 where the document or version is not visible):

| Action | Reader | Publisher, own document | Publisher, other people's | Admin | Code |
|---|---|---|---|---|---|
| Search, open, download, preview a published document (published version) | yes | yes | yes | yes | `documents.read` |
| See and find drafts of others | no (404) | — | no (404) | yes | `documents.read_drafts` |
| See archived documents | no (404) | yes | no (404) | yes | owner or `documents.edit_any` |
| Upload a document | no | yes | — | yes | `documents.upload` |
| New version; title, description, categories | no | yes | no | yes | `documents.upload` / `documents.edit_any` |
| Publish, unpublish, publish a chosen version | no | yes | no | yes | `documents.publish` / `documents.publish_any` |
| Archive, restore | no | yes | no | yes | `documents.publish` / `documents.edit_any` |
| Version history; download and preview of other versions | no | yes | no | yes | owner / `documents.read_drafts` |
| Process again, start or cancel OCR | no | yes | no | yes | `documents.upload` / `documents.edit_any` |
| See the author of other people's documents | no | — | no | yes | `documents.read_drafts`, `publish_any` or `edit_any` |
| Delete permanently (version, document) | no | no | no | yes | `documents.delete` |
| Duplicate report, archive the other copies | no | no | no | yes | `documents.edit_any` |
| Manage categories | no | no | no | yes | `categories.manage` |
| Users, roles, AD groups, audit log, system | no | no | no | yes | `users.manage`, `roles.manage`, `audit.view`, `system.view` |

Covered by `tests/integration/test_permission_matrix.py` and the stage tests (`test_versions.py`, `test_categories.py`, `test_deletion.py`, `test_previews.py`).

## Audit log

Append-only table `audit_log` (a trigger rejects `UPDATE`, `DELETE` and `TRUNCATE`; see [data-model.md](data-model.md)). Each entry: time (UTC), actor (`actor_user_id` and `actor_label`: user name at that moment, `cli` or `anonymous`), action, object (`entity_type`, `entity_id`), client IP address and a small `details` object. Entries are written in the same transaction as the change they describe. `details` never contains passwords, tokens, CSRF values or document content: the writer refuses such keys.

Actions recorded since Phase 1:

| Area | Actions |
|---|---|
| Login | `auth.login`, `auth.login_failed` (`reason`: `bad_credentials`, `inactive`, `locked`, `local_name_conflict`, ...; `known_user`), `auth.lockout` (`scope`), `auth.logout`, `auth.ad_unavailable` (`reason`) |
| Users | `user.create` (`source`: `ad_jit` or `ad_planned`), `user.ad_link`, `user.rename`, `user.activate`, `user.deactivate` (`revoked_sessions`), `user.roles_change` (`before`/`after`), `user.roles_sync` (AD groups: `added`/`removed`), `session.revoke` |
| Roles | `role.create`, `role.update` (`before`/`after`), `role.permissions_change` (`before`, `after`, `added`, `removed`), `role.delete` (`affected_users`) |
| AD mapping | `ad_map.create` (`verification`), `ad_map.delete` |
| Audit | `audit.export` (`filters`, `rows`, `truncated`) |
| Documents | `document.upload` (`version_id`, `sha256`, `size_bytes`, `kind`, for a new version also `version_no`; no file name, no note, no content), `document.reprocess` (`version_id`, `sha256`; actor `cli` from the command line), `document.ocr_request` (`version_id`, `pages`, `source`: `button`, `cli`, `cli_override` for `--ignore-page-limit`, or `relevance` from `make relevance OCR=1` on a development stack; the automatic start is not audited), `document.ocr_cancel` (`version_id`, `pages`), `document.publish`, `document.publish_version` (`version_id`, `previous_version_id`), `document.unpublish`, `document.archive`, `document.restore` (`version_id`, `from`, `to`), `document.metadata_change` (`fields`: `title`, `description`; never the values), `document.download` (`version_id`, `version_no`; only completed checks, a refused download is not recorded), `document.preview` (`version_id`, `version_no`; once per opening of the preview, not per page), `document.version_delete` (`version_id`, `version_no`, `reason`: `duplicate` or `erasure`, `files`, `latest_version_id`, `published_version_id`), `document.delete` (`version_ids`, `version_nos`, `status`, `reason`, `files`); deletions never record a title, file name or note, and the entries stay after the document is gone |
| Categories | `category.create` (`name`), `category.rename` (`before`, `after`), `category.delete` (`name`, `assignments`); `document.categories_change` (`added`, `removed`: category IDs; `source`: `page` or `cli`, actor `cli` from the command line), no category names and no titles |
| Command line | `cli.create_admin`, `cli.reset_password`, `cli.unlock_login` (actor `cli`) |

Password resets from the command line: `user.password_reset_cli` (`username`, `revoked_sessions`). Searches are not audited and search phrases are never stored (ADR-025). Archiving from the duplicate report is recorded as `document.archive`, like the button on the document page.

**Viewer** `/admin/audit` (permission `audit.view`, menu "Dziennik audytu"): newest first, 50 per page, filters by date range (local days, Europe/Warsaw), actor (contains), action (exact name, or a prefix ending with a dot such as `role.`), object (type or id, contains). `details` is shown as escaped key–value pairs (nested keys as `before.name`, lists comma-separated), never as raw JSON.

**CSV export**: button "Eksportuj CSV (bieżące filtry)" posts the current filters (with CSRF). The file `audit-YYYYMMDD-HHMM.csv` is UTF-8 with BOM, separator `;` (opens directly in a spreadsheet set to Polish), newest first, columns `id;time_utc;time_local;actor;actor_user_id;action;entity_type;entity_id;ip;details`. Cells starting with `=`, `+`, `-`, `@`, tab or carriage return are prefixed with `'` so spreadsheets do not run them as formulas (CSV injection). At most `AUDIT_EXPORT_MAX_ROWS` (default 10,000) rows: the viewer warns before exporting when the filtered result is larger, and a cut file ends with a line `TRUNCATED: only the newest N entries; narrow the filters for the rest` (response header `X-Export-Truncated: true`). Every export is itself recorded as `audit.export` with the filters, the number of rows and whether it was cut. An exported file contains personal data (next section): store it accordingly and delete it when no longer needed.

### GDPR/RODO

Personal data processed by Phase 1 (no document content yet):

| Where | Data | Purpose | Kept |
|---|---|---|---|
| `users` | user name, display name, e-mail, AD DN and objectGUID, active flag, time of last login | identifying users, permissions | while the account exists (accounts are deactivated, not deleted) |
| `sessions` | session token hash, IP address, browser user agent, times | keeping users logged in, revoking sessions | until logout, revocation or expiry (at most `SESSION_ABSOLUTE_HOURS`); expired rows are deleted |
| `audit_log` | actor user name and id, IP address, action, object, details (role names, permission codes, typed user name only for existing accounts) | security, accountability (who changed permissions, who logged in), GDPR/RODO evidence | **retention not decided yet** (open question 2 in [decisions.md](decisions.md)); nothing is deleted today |
| Redis | hashed user name and IP address in failed-login counters | brute-force protection | at most `LOGIN_WINDOW_MINUTES` + `LOGIN_LOCKOUT_MINUTES` |
| Container logs | `app`: IP address and requested path (access log). `proxy` (Caddy, JSON access log): IP address, path and request headers including the user agent; Caddy masks cookies and `Authorization` | troubleshooting | Docker log rotation (5 × 10 MB per container) |
| CSV exports | as `audit_log` | investigations | outside the application: the person who exported is responsible |

Who has access: holders of `audit.view` (viewer and export, both audited) and `users.manage` (user list); people with shell access to the server (database, logs, backups). Passwords are never stored for AD users; the break-glass password is stored only as an Argon2id hash.

A hard deletion (ADR-038) removes the document data from the database and the disk at once, but not from backups (they keep it until rotated, see [deployment-operations.md](deployment-operations.md#backup)) and not from the audit log (identifiers, version numbers and the reason only).

Retention proposal to confirm with the legal department / data protection officer (IOD): **audit log 24 months**, then deleted by a maintenance command (Phase 6, together with backups; the command will disable the append-only trigger only for that deletion and record it). Sessions and Redis counters already expire as described. The legal basis and the information clause for employees are for the IOD to decide.

## Security checklist for new features

- Which permission does it need? Is it in the catalog and in the tests? Every route has `require_user` or `require_permission` (also HTMX fragments); `tests/unit/test_route_inventory.py` fails for any route that is not on its explicit public list (`/health`, `/ready`, `/login`, `/static`, and `GET /logout`, which only redirects to `/login` with 303: logging out stays a POST with the CSRF token, so a link or a typed address cannot log anybody out).
- Is the visibility rule in the SQL?
- Does it write an audit entry?
- Is every state-changing request CSRF-protected?
- Are user-supplied values escaped (HTML, LDAP filters, file paths)?
