# Kleinanzeigen Mail Sync

**Current application version: 0.14.0.** A self-hosted, append-only archive
for Kleinanzeigen conversations, including sent and received messages and
available attachments. Designed for Docker Compose on Unraid and an existing
IMAP mailbox (including Outlook conversation view).

- Regularly archive API messages, conversation metadata, raw snapshots and
  attachments in local SQLite/storage.
- Recover older conversations from existing mail notifications and a
  Kleinanzeigen GDPR (DSGVO) Markdown export.
- Generate standard EML messages with original dates, attachment files,
  stable message IDs and Outlook conversation headers.
- Append only missing messages to an existing IMAP folder; preserve original
  emails, avoid duplicates where identities can be established, and never
  send emails via SMTP or propagate deletions.
- Optionally perform the API backup and IMAP reconciliation automatically.
- Optionally archive your own listings, including images and historical versions, and browse them in a private read-only web interface.

> **Account and privacy warning:** This uses the unofficial
> [kleinanzeigen-api](https://github.com/monkrel/kleinanzeigen-api).
> Automated access may violate the service terms and result in account
> restrictions or suspension. Reading conversations may affect read status.
> Complete API pagination, all message types, and all historical formats
> cannot be guaranteed. The service is not affiliated with Kleinanzeigen.
> Keep credentials, personal messages and backups outside GitHub.

## Deployment sequence

1. [Start local API backup](#unraid) with `MODE=backup`.
2. [Configure a server-side mail filter](#server-side-mail-filter-recommended)
   so original incoming notifications already land in the archive folder.
3. [Compare and stage historical data](#dsgvo-comparison-v050), then
   [apply the historical import](#offline-historical-import-v060).
4. [Generate a small EML preview](#consolidated-eml-preview-v070) and
   [test in a separate IMAP folder](#isolated-outlook--imap-test-v071).
5. [Review and apply the production IMAP plan](#production-mailbox-reconciliation-v080).
6. [Enable automatic synchronization](#automatic-periodic-imap-synchronization-v090).

The current full synchronization workflow expects the historical schema
created by `import-history --apply`; staging currently requires a supported
GDPR Markdown export. If you do not have one yet, run API backup in the
meantime. Existing installations which already finished the import do not
need another staging run. Only enable IMAP writes after the dry-run and
test import have been reviewed.

## Unraid
Create a GitHub repository named `kleinanzeigen-mail-sync` and upload the project files (including hidden directories). Set the default branch to `main`. The workflow in `.github/workflows/docker-build.yml` builds and tests the image and publishes it to GHCR on pushes to main or version tags. No personal credentials are required in GitHub Actions. Check the Actions tab for success. GHCR packages may initially be private even when the repository is public: explicitly change package visibility to public for anonymous pulls, or authenticate on Unraid with a read:packages token using `docker login ghcr.io`. Never put the token in Compose or GitHub.

In Unraid Compose Manager create a stack and paste `compose.yaml`, replacing `DEIN-GITHUB-NAME` with the lowercase GitHub owner (and repository name if different). No checkout is needed. The commands below are run from the Compose stack directory. Copy only the example configuration to Unraid or create it manually from its contents.

```sh
mkdir -p /mnt/user/appdata/kleinanzeigen-mail-sync/data/auth
cp config.example.env /mnt/user/appdata/kleinanzeigen-mail-sync/config.env  # downloaded example; do not overwrite existing config
chmod 600 /mnt/user/appdata/kleinanzeigen-mail-sync/config.env
chown -R 99:100 /mnt/user/appdata/kleinanzeigen-mail-sync/data
chmod 700 /mnt/user/appdata/kleinanzeigen-mail-sync/data /mnt/user/appdata/kleinanzeigen-mail-sync/data/auth
docker compose pull
docker compose run --rm --no-deps archive kleinanzeigen-api login
```
Open the printed URL in your browser and paste the resulting redirect URL into the local terminal, never GitHub or chat. Edit the external config.env locally: set ENABLE_LIVE_API=yes only if you accept the risk. Then `docker compose up -d` or start the stack in Compose Manager. `docker compose logs --tail=50 archive` shows counts, not messages. An API failure stops further API access attempts until a manual restart. An IMAP failure in sync mode pauses only IMAP writes; API backup continues. To stop: `docker compose down`.

Data are stored outside the checkout in SQLite. Back up appdata securely; it contains private messages and authentication tokens. Restrict access to the Unraid share. Never commit the database, configuration or tokens. No ports are exposed. The container runs as UID 99/GID 100. The upstream version is pinned; transitive packages and base image are not digest-locked.

## Configuration

Set these variables in the private `config.env` mounted by Compose. See
[`config.example.env`](config.example.env) for the initial template.

| Variable | Default / example | Purpose |
| --- | --- | --- |
| `MODE` | `backup` | Local backup only; `sync` enables the combined worker |
| `ENABLE_LIVE_API` | `no` | Explicit opt-in to unofficial API access |
| `INTERVAL_SECONDS` | `3600` | Worker cycle interval (minimum 900 seconds) |
| `FULL_SCAN_SECONDS` | `86400` | Refresh unchanged conversations (minimum 3600 seconds) |
| `DOWNLOAD_ATTACHMENTS` | `yes` | Download supported API attachments |
| `IMAP_HOST` | your IMAP server | TLS IMAP host |
| `IMAP_PORT` | `993` | TLS IMAP port |
| `IMAP_USER`, `IMAP_PASSWORD` | private credentials | Mailbox login |
| `IMAP_FOLDER` | e.g. `INBOX.Kleinanzeigen` | Exact existing archive mailbox name from IMAP LIST |
| `OWN_EMAIL` | your email address | From/To identity in generated archive messages |
| `ENABLE_IMAP_SYNC` | `no` | Explicit opt-in to automatic IMAP APPEND |
| `IMAP_RECEIVED_DELAY_SECONDS` | `86400` | Wait for original incoming notifications (minimum 3600 seconds) |
| `IMAP_MAX_AUTO_APPEND` | `50` | Maximum eligible API candidates per automatic cycle (1–500) |
| `ADS_ARCHIVE_ENABLED` | `no` | Optional read-only own-listing backup in backup or sync mode |
| `ADS_EXTEND_ENABLED` | `no` | Opt-in manual ad renewal (also enable in ads-web and mount the action queue) |
| `ADS_PUBLIC_ENABLED` | `no` | Opt-in public ad imports and seller monitoring (also enable in ads-web) |
| `ADS_PUBLIC_SCAN_SECONDS` | `21600` | Public-source refresh interval (minimum 3600 seconds) |
| `ADS_SCAN_SECONDS` | `21600` | Own-listing scan interval (minimum 3600 seconds) |

The IMAP folder must already exist. Never use INBOX itself or the temporary
test folder as the production target. Use `scan-imap --list-folders` to
find the exact server-side mailbox name. The display name in Outlook or
Roundcube may be just "Kleinanzeigen".

## Server-side mail filter (recommended)

Route **all incoming Kleinanzeigen emails** to the same folder that
`IMAP_FOLDER` points to. This includes chat notifications as well as
system messages. A server-side delivery filter is preferable to an Outlook
desktop rule: it runs even when Outlook, Roundcube, and your PC are closed.

If your provider exposes the **Sieve / ManageSieve** plugin in Roundcube,
open **Settings → Filters** (German: Einstellungen → Filter), make sure the
filter set is active, and create:

| Setting | Value |
| --- | --- |
| Filter name | Kleinanzeigen |
| Match | From contains `kleinanzeigen.de` |
| Action | Move message to the Kleinanzeigen folder |

This also matches historical `ebay-kleinanzeigen.de` sender domains and
addresses on Kleinanzeigen subdomains. A broad substring filter is a
routing convenience, not proof of sender authenticity. If your provider
supports a domain-aware rule, matching the relevant sender domains is
more precise. Use **move**, not **copy**, to avoid leaving an extra copy in
the inbox. Do not mark the original mails read unless that is your preference.

Roundcube is the configuration UI; the actual Sieve filter runs on the mail
server on delivery. Availability depends on your mail provider. If the
Filters menu is absent, look for mailbox filters / Sieve in the hosting
administration panel or ask the provider. See the
[Roundcube ManageSieve documentation](https://github.com/roundcube/roundcubemail/blob/master/plugins/managesieve/helpdocs/en_US/settings-filters.rst).

Move existing notifications to the target folder before the first history
scan. Delivery filters normally affect future arrivals only. Verify a new
notification arrives directly in the target folder, then run
`sync-imap --dry-run` after the historical import.

The production scanner ignores unrelated mail (reported as `other`),
including ordinary system notifications from other sender domains. A mail
from the recognized notification domains (`mail.kleinanzeigen.de` or
`mail.ebay-kleinanzeigen.de`) with unrecognized identity headers, or malformed
generated archive headers, blocks IMAP writes rather than risking duplicates.
System messages do not need to be removed from the folder. The receiving
delay is additional protection against late notifications, not a guarantee
of atomic deduplication.

## Update
After a successful GitHub Actions run: `docker compose pull` then `docker compose up -d --force-recreate`. For reproducible deployments, replace `latest` with a published commit/tag or image digest. Inspect changes before deploying. Do not enable an unattended update mechanism for this service.

## v0.4 incremental backup
Existing database is migrated additively. The first run scans all chats. Later runs skip chats with unchanged latest-message fingerprints until FULL_SCAN_SECONDS (default 86400) has elapsed since their last fetch. Missing fingerprints trigger full fetches. No remote deletes are propagated. Existing configs require no changes. DOWNLOAD_ATTACHMENTS defaults to yes; set no to disable binary downloads. Files are stored by SHA-256 under data/attachments; metadata and links reside in SQLite. Only direct HTTPS kleinanzeigen.de URLs are accepted; redirects, HTML and files over 50 MiB are rejected. Authenticated requests use the library headers only for the exact api.kleinanzeigen.de and gateway.kleinanzeigen.de hosts; redirects are refused. gatewayUrl is preferred, with url as fallback for HTTP errors other than transient server/rate-limit errors. Pending attachments in visible chats are retried on subsequent runs using fresh chat metadata. Both authenticated endpoints and the integrated downloader were successfully tested with live attachments. API-only backup never writes to IMAP.

## Startup diagnostics

Each startup logs the application version, Git commit (injected by CI at build time), mode, effective scan intervals and attachment download setting. Local builds without the build argument show `unknown`. No credentials are logged. Compare the commit with the GitHub Actions run after pulling and recreating the container.

## DSGVO comparison (v0.5.0)

Place the private Markdown export next to archive.sqlite3 at /data/takeout.md.
Make it readable by the container user (UID 99/GID 100 on Unraid) and restrict access to the file.
Never add this export to GitHub or the Docker build context. No API or IMAP access is performed by this command.

```sh
docker compose run --rm --no-deps archive python /app/archive.py import-dsgvo /data/takeout.md --dry-run
```

If your database has a different filename, pass `--db /data/your-filename.sqlite`.
This comparison command is read-only; use import-history for the actual historical import. The database is opened read-only; no tables are created or modified.
The worker continues to archive live messages independently.

The output contains aggregate counts only. Matching uses exact normalized ad title, role, text and UTC minute, with at least one shared message to link a conversation. Only unique reciprocal conversation matches and unique message keys are counted as matched. Duplicate keys, competing chat matches and empty texts are kept unresolved. No direction is guessed. `not_matched_messages` means nonempty rows without a verified match, not necessarily records missing from the archive; changed titles or text may prevent matching. `direction_*` refers only to matched rows. System events are counted as rows, not necessarily human messages. Empty rows may represent attachments or system events and are not automatically paired. No data is uploaded to an AI provider or external service. Continue with historical staging and import below before enabling IMAP writes.

## Read-only IMAP comparison (v0.5.1)

Set IMAP_HOST, IMAP_PORT (993 default), IMAP_USER, IMAP_PASSWORD and IMAP_FOLDER in the private Unraid config.env. TLS certificate verification is mandatory. Never commit credentials or original EML exports.

```sh
docker compose run --rm --no-deps archive python /app/archive.py scan-imap --list-folders
docker compose run --rm --no-deps archive python /app/archive.py scan-imap
```

Use the exact IMAP folder name (ASCII or modified UTF-7 as returned by LIST); optionally override with --folder. The scanner selects one folder read-only and fetches matching sender domains with BODY.PEEK[] (does not mark messages read). It scans candidates up to 25 MiB each and prints counts only, except explicit folder listing. No links are opened, no attachments or messages are saved, and no IMAP or database writes are performed. Offline testing: scan-imap --eml file1.eml file2.eml --db /data/archive.sqlite3 --takeout /data/takeout.md.

Recognizes the supplied legacy and current Kleinanzeigen direct-body and wrapped notification templates. Unknown subjects, unsupported templates and other sender domains remain unrecognized. Since v0.5.3, specific historical relay messages with neither custom ID are counted separately (see below). Header IDs identify notifications, exact UUIDv1 timestamps close to the mail date are used for strict text/minute matching. Existing API records take precedence. Empty messages are not paired by text. The combined comparison is in memory only. Mail subject truncation, other templates, changed titles, system messages or missing IDs may prevent matches. The scan is diagnostic; the separate import-history command applies staged historical data.

### Unrecognized notification diagnostics (v0.5.2)

```sh
docker compose run --rm --no-deps archive python /app/archive.py scan-imap --diagnose
```

Adds categorized reasons and template profiles. No names, mail addresses, actual subjects, messages, IDs or attachment contents are printed. Diagnostics alone do not change the matching rules.
Optionally save up to 12 representative unrecognized original EML files, one per profile, locally:

```sh
docker compose run --rm --no-deps archive python /app/archive.py scan-imap --sample-dir /data/mail-diagnostics
```

The sample directory is a new private subdirectory on each run, with filenames and groups reported in JSON. These are private original messages and may contain personal data and attachments; never add them to Git or share without review. Only messages from the two recognized sender domains qualify for sample copies. This option writes only the explicitly requested local sample files; IMAP and SQLite remain read-only.


### Extended notification parsing (v0.5.3)

Supports initial inquiries ("Nachricht von"), replies ("Antwort von"), old inquiry wrappers, current-domain relay addresses, nested AW:/Re: prefixes and image-only relay messages. HTML can recover Unicode lost in the plain-text alternative; tracking images are never loaded.

Older eBay Kleinanzeigen relay emails with neither custom ID and a valid RFC Message-ID are recognized only for the observed interessent-/anbieter- alias formats. They receive a deterministic local mail key derived from the RFC Message-ID and a **provisional** group key derived from the full relay address and normalized article title. Neither key is a native Kleinanzeigen ID. The email Date is used, not an assumed exact chat timestamp. These records are not matched to live or GDPR conversations automatically. Partial or repeated custom IDs remain rejected.

`historical_unique_mails`, `historical_provisional_groups` and `historical_attachment_references` report these separately. `native_unique_mail_ids`, `mail_ids_not_in_live_archive` and `mail_chats` cover only native ID records, while `unique_mail_ids` includes both local and native keys. Historic group counts are not verified conversation counts. Still read-only; no mail, attachment or database import is performed.


### Historical staging (v0.5.4)

Recognizes the additional colon inquiry wrapper with informal reply instructions.
Verified empty relay messages with native IDs, a plausible UUIDv1 timestamp and the
observed relay-address format are counted as `empty_relay`; their content stays empty.

The `history_plan` in every scan separates native mail IDs absent from the live
archive, older mail-only records, empty mails, exact existing GDPR rows, unmatched
rows in a uniquely linked chat, same-minute potential overlaps, repeated keys,
unlinked/ambiguous chats and empty GDPR rows. Candidate rows are not proof of missing
messages or of their direction.

To avoid re-fetching all source emails during later import steps, optionally stage
them locally:

```sh
docker compose run --rm --no-deps archive python /app/archive.py scan-imap --diagnose --stage-history /data/history.sqlite3
```

This creates a NEW private SQLite database containing recognized original EML
messages (including MIME attachments), parsed metadata, unique/conflicting key
statuses, the original GDPR Markdown and the comparison summary. Conflicting
source variants are kept, not automatically merged. Unrecognized messages remain
in IMAP and are counted. The file is published atomically only on successful
completion and an existing destination is never overwritten. It needs space for
the source emails and SQLite overhead. Keep this file private; it contains personal
data and original email headers. The live archive and IMAP folder are still
read-only; no actual merger or mailbox export occurs. The regular scan without
`--stage-history` does not create a database.


## Offline historical import (v0.6.0)

Requires the v0.5.4 staging database. No further Kleinanzeigen or IMAP access
is necessary. The default run is read-only and recomputes the plan against
the current live archive:

```sh
docker compose run --rm --no-deps archive python /app/archive.py import-history --dry-run
```

To apply after reviewing the counts, stop the worker briefly and import:

```sh
docker compose stop archive
docker compose run --rm --no-deps archive python /app/archive.py import-history --apply
docker compose start archive
```

The command creates a timestamped SQLite backup alongside archive.sqlite3,
validates source EML checksums and stages the following tables transactionally:

- `history_mail`: all unique recognized email messages, retaining original or
  provisional IDs, timestamps, provenance, and sender metadata.
- `history_blobs` and `history_mail_attachments`: original MIME attachments,
  content-addressed within the historical archive, independent of API attachments.
- `history_dsgvo`: every takeout row with match status, linked or provisional
  conversation group, and direction (unknown unless independently verified).
- `archive_messages`: deduplicated API + mail view (native API rows take precedence
  even if new API messages arrive later).
- `archive_dsgvo_unresolved`: all non-exact takeout rows, including candidate
  messages, overlaps, repeated keys and empty rows. These are kept separately
  pending final export reconciliation; no direction is guessed.

No original API row, snapshot or attachment is modified. All original EML
variants and the source takeout stay in history.sqlite3; keep this file and
the backup private. The same stage can be applied again without creating
duplicate rows; a different stage is rejected to avoid mixing snapshots.
Future API changes can be reflected in takeout match statuses by re-running
the same stage. Empty API or mail rows are also included when checking
possible same-minute overlaps, so the candidate counts may differ slightly
from the earlier v0.5.4 comparison. This import itself does not write to IMAP; continue with the EML preview and production reconciliation below.

## Consolidated EML preview (v0.7.0)

After applying the history import, create a local preview using the configured
`OWN_EMAIL` (your own mail address). This command reads the archive in a
consistent read-only transaction and does not connect to Kleinanzeigen or IMAP.

```sh
docker compose run --rm --no-deps archive python /app/archive.py preview-mail --limit-chats 3
```

Omit `--limit-chats 3` to export the complete preview. Each run creates a
new private directory under `/data/preview`, with one hashed subdirectory
per conversation and chronological EML files. The JSON report identifies the
directory and reports counts without exposing message contents.

The preview combines native API and historical mail rows, includes original
available attachments from both stores (deduplicated per message by SHA256),
and includes unmatched GDPR candidates in linked or provisional conversations.
It excludes exact matches, possible overlaps, repeated keys, ambiguous and
empty GDPR rows; none are deleted. Newly observed API messages in a candidate's
minute also suppress that candidate until reconciliation is refreshed.
Unknown directions and minute-precision timestamps are marked explicitly.

Each conversation has a consistent title, a deterministic Thread-Index root,
Message-ID, In-Reply-To and References headers. Native counterpart IDs are
used when available and unambiguous; otherwise a chat-specific synthetic
address is used. All synthetic addresses use the reserved .invalid domain
to avoid accidental delivery. Actual Outlook grouping must be verified in
a test folder before enabling production import. Existing notifications are
not altered. No IMAP write is enabled by this command.

## Isolated Outlook / IMAP test (v0.7.1)

Use the exact output directory of a small consolidated preview (maximum
250 messages and 100 MiB). Validate it locally first:

```sh
docker compose run --rm --no-deps archive python /app/archive.py test-imap --preview /data/preview/preview-EXAMPLE
```

With the same directory and an explicit `--apply`, the command creates a new
`INBOX.Kleinanzeigen-Test-EXAMPLE` folder, appends the preview EMLs as read,
preserves their original internal dates and subscribes the folder if supported.

```sh
docker compose run --rm --no-deps archive python /app/archive.py test-imap --preview /data/preview/preview-EXAMPLE --apply
```

TLS is verified; the existing IMAP credentials are read from config.env.
The production folder is not selected or modified. The command refuses an
existing test folder instead of risking duplicate messages. A stopped
upload may leave a partially populated test folder; create a fresh preview
for another attempt. The test only uses IMAP APPEND, never sends email,
deletes messages, changes existing flags or modifies archive.sqlite3.
In Outlook, enable conversation view and inspect the new folder, checking
thread separation, chronological order, sender/recipient and attachments.
After verifying the test in your mail client, continue with the production reconciliation below. The test folder contains copies only and may be deleted after verification.

## Production mailbox reconciliation (v0.8.0)

The successful Outlook test can be followed by a production dry-run. Set
`IMAP_FOLDER` to the exact existing archive folder, e.g.
`INBOX.Kleinanzeigen` (never INBOX or the test folder). No folder is created.
The dry-run opens the folder read-only, scans only relevant headers using
UID FETCH BODY.PEEK, and compares native Kleinanzeigen IDs, historical
synthetic IDs and already generated archive Message-IDs.

```sh
docker compose run --rm --no-deps archive python /app/archive.py sync-imap --dry-run
```

The report contains aggregate counts and a plan ID only. Existing original
notifications are preserved unchanged; references to them use their actual
RFC Message-ID. Their original subject and threading headers may differ
from generated copies, so Outlook may not group every original notification
with the generated thread.

Only missing API messages and eligible GDPR candidates are planned for
APPEND. Mail-only historical records absent from the folder are deferred for
review (they may have been intentionally moved). Incoming and unknown-direction
recent messages are delayed by 24 hours by default to allow notifications to
arrive. `IMAP_RECEIVED_DELAY_SECONDS` can change this (minimum 3600 seconds).
Missing attachments, potential overlaps and unrecognized notifications are
handled conservatively; the latter block apply. A live mailbox scan and
local backup can advance between runs.

Once the plan has been reviewed, use the actual `plan_id` from your own dry-run:

```sh
docker compose run --rm --no-deps archive python /app/archive.py sync-imap --apply --plan-id YOUR_PLAN_ID
```

The command re-scans the mailbox
and refuses a changed plan, an unrecognized notification, or invalid generated
headers. A local lock excludes simultaneous apply processes. Before each
APPEND, generated Message-ID and native message ID are rechecked with IMAP
SEARCH. Messages are appended as read with original INTERNALDATE. No SMTP,
deletion, move, modification of original mail or archive DB write is used.
There is no atomic deduplication guarantee for a notification arriving
between the final check and APPEND, or after APPEND; the delay minimizes this.
A failed run can leave acknowledged APPENDs; re-run dry-run before applying.

Run another dry-run after applying. Ideally `to_append` is zero,
`apply_blocked` is false, and the original and generated counts account for
all eligible archive messages. A few rows may remain deliberately deferred.
Only then enable the automatic worker.

## Automatic periodic IMAP synchronization (v0.9.0)

After a successful manual production import and a clean dry-run, update the
private Unraid config.env (replace the existing MODE setting):

```dotenv
MODE=sync
ENABLE_LIVE_API=yes
ENABLE_IMAP_SYNC=yes
IMAP_FOLDER=INBOX.Kleinanzeigen
INTERVAL_SECONDS=3600
IMAP_RECEIVED_DELAY_SECONDS=86400
IMAP_MAX_AUTO_APPEND=50
```

Keep your existing IMAP credentials, OWN_EMAIL and other settings. Recreate
the container to load the updated env file. The worker first completes its
normal API backup, then reconciles the IMAP folder and appends missing API
messages only. Historical GDPR candidates and missing mail-only history
are not automatically re-imported; use the manual reviewed plan if needed.
Old API messages removed from the target folder may be restored by automatic
sync, because the archive is the source of truth. No original mail is
modified or deleted. New incoming/unknown messages have the configured delay
(24 hours by default); sent messages are eligible immediately.

The automatic cycle fails closed if unrecognized notifications or invalid
generated headers occur, or if more than IMAP_MAX_AUTO_APPEND candidates
(default 50, valid range 1–500) are eligible. The same lock and final duplicate
checks as manual apply are used. Any IMAP error pauses automatic IMAP writes
until a container restart; the API backup continues. Inspect logs and use a
manual dry-run to investigate or apply a reviewed larger backlog.

```sh
docker compose pull
docker compose up -d --force-recreate
docker compose logs -f archive
```

Look for `Automatic IMAP sync: enabled` and `IMAP automatic result:` in logs.
To disable IMAP writing, change MODE back to backup and recreate the container.
No SMTP connection is used.

## Data retention, cleanup and backups

After successful historical import, production reconciliation, and Outlook
test, temporary diagnostics and previews can be removed. The production worker
does not require them or the standalone GDPR Markdown file.

| Path under `data/` | Retention | Purpose |
| --- | --- | --- |
| `archive.sqlite3` | **Keep** | Main archive, API snapshots, history tables, attachment metadata |
| `attachments/` | **Keep** | API attachment binaries, named by SHA-256 |
| `auth/` | **Keep private** | Kleinanzeigen login/token storage |
| `ads/` | **Keep if enabled** | Own-listing archive database, scan lock and image files |
| `history.sqlite3` | **Keep as original source archive** | Staged EMLs with original headers, MIME attachments and original GDPR Markdown; not required for ongoing sync but needed to re-run historical reconciliation |
| `archive.sqlite3.before-history-*.bak` | Keep at least until verified; optionally move to secure backup storage | SQLite backup taken before history import |
| `imap-sync.lock` | **Keep** | Shared lock for manual and automatic IMAP writes; never remove during operation |
| `mail-diagnostics/` | Optional cleanup | Private diagnostic EML samples |
| `preview/` | Optional cleanup | Generated local EML previews |
| `takeout.md` | Optional cleanup **after verifying history.sqlite3 contains the original export** | Standalone GDPR source; needed for a new staging/diagnostic run |

The isolated IMAP test folder (`INBOX.Kleinanzeigen-Test-*`) may also be
deleted manually after testing. Do not delete the production folder.
Keep a secure regular backup of the remaining persistent data and private
config.env. For a file-level copy of SQLite databases, stop the worker and
ensure no manual import or sync command is running, or use SQLite's backup
API. Resume the worker after the backup. Do not store these files in GitHub:
they contain private conversations and possibly credentials.

## Troubleshooting

- **Update not visible:** compare the startup version and Git commit to the
  successful Actions build; pull and recreate, rather than only restarting
  the old container.
- **IMAP sync paused:** read the aggregate `IMAP automatic result`, use
  `sync-imap --dry-run` to inspect the plan; resolve unknown headers or a
  large backlog before restarting. API backup continues in the meantime.
- **Duplicates or delayed notifications:** check server-side routing first;
  original mails should land directly in the target folder. Do not manually
  edit identity headers or delete underlying SQLite records.
- **Missing attachment:** pending API downloads are retried on later scans;
  messages whose attachments are missing are deferred from IMAP append.
- **Disable automatic IMAP writes:** set `MODE=backup` and
  `ENABLE_IMAP_SYNC=no`, then recreate the container. Existing IMAP mails
  remain unchanged.

The old `MODE=preview` is an API-only legacy exporter without history or
embedded attachments. Use `preview-mail` for current consolidated previews.

## Development

Run the offline unit tests from a repository checkout:

```sh
python3 -m unittest -v
```

Tests use synthetic data, not a live Kleinanzeigen account or IMAP mailbox.
GitHub Actions also builds the container and runs an offline smoke test
before publishing its image.

## Own listing archive and web UI (v0.10.0)

The ad backup remains read-only against Kleinanzeigen. Since v0.11.0,
manual renewal of an existing listing is separately opt-in. There is no
automatic renewal, publishing, pausing, activation or deletion. Existing
message backup and IMAP sync modes continue as before.

### Enable on Unraid

Add to the existing private config.env (leave MODE, IMAP settings and auth
unchanged):

```dotenv
ADS_ARCHIVE_ENABLED=yes
ADS_SCAN_SECONDS=21600
```

Pull the updated image and recreate the existing archive worker:

```sh
docker compose pull
docker compose up -d --force-recreate
docker compose logs -f archive
```

The first listing scan runs after the usual message cycle. Later scans run
at the configured interval, with pending image downloads retried no sooner
than one hour. Look for `Ad archive result:` and the counts `present`,
`archived`, `versions`, `image_refs_saved`, `image_refs_pending`.
An ad-specific error pauses only ad backup until restart; message backup
and IMAP sync continue. A manual backup can also be run with the worker
stopped to avoid concurrent access to the account credentials:

```sh
docker compose stop archive
docker compose run --rm --no-deps archive python /app/archive.py backup-ads
docker compose start archive
```

The worker creates `/data/ads/ads.sqlite3` and `/data/ads/images/`. A
complete paginated own-ad inventory is verified before marking unseen
listings as historical. An absent listing might have expired, been deleted,
or otherwise become unavailable; the archive does not guess which.
Metadata and raw API fields are retained in distinct snapshots, including
status, price, category, location and category attributes where returned.
Images are downloaded separately from supported HTTPS image hosts without
account credentials or redirects, validated and stored by SHA-256. Missing
images are reported; image formats and hosts have not yet been verified
against all live ads. Already archived data is never removed automatically.

### Start the web interface

Use the separate [compose.ads.yaml](compose.ads.yaml) as an independent
Compose Manager stack (or run `docker compose -f compose.ads.yaml up -d`
from a directory containing that file). Wait until the worker has created
the ads directory before starting the web service. If using a fork, change
the image owner as appropriate.

Create a separate private file
`/mnt/user/appdata/kleinanzeigen-mail-sync/ads-web.env` based on
[`ads-web.example.env`](ads-web.example.env):

```dotenv
ADS_WEB_USER=your-local-user
ADS_WEB_PASSWORD=replace-with-a-long-unique-password
ADS_WEB_UNSAFE=no
```

Use a unique password of at least 12 characters and restrict file access
(`chmod 600`). This is not your Kleinanzeigen or mail password. The web
container receives only these credentials and a **read-only mount of the ad
archive directory**, not the message database, IMAP credentials or login
tokens. The UI offers a searchable listing grid, present/historical filters,
photos, description, details, selectable historical versions and raw JSON
download. Descriptions are displayed as safe plain text with HTML line breaks
and paragraphs preserved; raw data stays unchanged in the archive. No remote
write operation is exposed by default.

#### External authentication (e.g. authentik, v0.10.1)

If the reverse proxy already authenticates every request, you may explicitly
opt out of the web service's own password requirements:

```dotenv
ADS_WEB_UNSAFE=yes
ADS_WEB_USER=
ADS_WEB_PASSWORD=
```

With both credentials empty or omitted, the web service does not require Basic
authentication. If both are nonempty, Basic authentication remains enabled but
short passwords are allowed. Setting only one credential is a configuration
error. Usernames must not contain a colon. The default (`ADS_WEB_UNSAFE=no` or
unset) still requires a username and password of at least 12 characters.

In unsafe mode, ensure that every route (including images and JSON downloads)
is protected by your reverse proxy. Do not publish a directly accessible host
port; if the proxy is a container, prefer a shared private Docker network and
remove the web service's `ports` mapping. A proxy on the Docker host can use
the default loopback-only mapping. The application logs a warning on startup.
Recreate the web container after changing its environment. This option affects
only the web interface, not the archive worker or Kleinanzeigen/IMAP login.

The Compose file binds port 8089 to localhost by default. For direct use on
your trusted LAN, change the host side of the port mapping to your Unraid LAN
IP, e.g. `YOUR_UNRAID_IP:8089:8080`, then open
`http://YOUR_UNRAID_IP:8089`. For access beyond localhost use a TLS reverse
proxy (recommended), or an SSH tunnel. Plain HTTP Basic authentication does
not encrypt credentials or archive contents. Do not expose this port to the
internet; use HTTPS and suitable access controls. The web service has no
Kleinanzeigen publishing functionality. Back up the entire `data/ads`
directory alongside the existing data. If manual renewal is enabled, include
`data/ads-actions` in backups as well.

An older listing that disappeared before the first backup cannot be fetched
by this feature. The initial scan, image downloads and exact live status
fields need verification on a real account. Re-publication from a saved
listing is a separate future feature, particularly image upload and shipping /
payment options.

### Manually renew existing listings (v0.11.0)

This is optional and disabled by default. Enable `ADS_EXTEND_ENABLED=yes` in
the worker's private `config.env` (with `ADS_ARCHIVE_ENABLED=yes` and
`ENABLE_LIVE_API=yes` already set). Update/recreate the archive worker
first; it initializes `/data/ads-actions/actions.sqlite3`.

Then add to the existing ads-web service (in either the same Compose file
or the separate stack):

```yaml
    environment:
      ADS_EXTEND_ENABLED: "yes"
    volumes:
      - /mnt/user/appdata/kleinanzeigen-mail-sync/data/ads:/ads:ro
      - /mnt/user/appdata/kleinanzeigen-mail-sync/data/ads-actions:/actions
```

Merge these with any existing environment settings (e.g. `ADS_WEB_UNSAFE`).
Instead of the environment mapping, the flag can be put in `ads-web.env`.
The web service can write only to the separate action queue; it still has
no access to the worker's account tokens, messages or IMAP credentials.
Recreate ads-web after the worker has initialized the directory. A manually
prepared directory must be owned by the configured container UID/GID (99:100
in the examples).

On the latest snapshot of a listing still visible in the account, select
**Verlängern** and confirm the named ad. The worker checks the local version,
account owner and fresh authenticated ad detail, then invokes the upstream
`extend_ad` method exactly once. The request is queued until the worker is
idle (normally within five seconds), expires after 15 minutes, and is never
retried automatically. Refresh the detail page to see the result. An accepted
extension triggers a fresh listing backup. A success or ambiguous result
blocks another request for the same listing for 24 hours. An interrupted or
ambiguous POST must be checked directly on Kleinanzeigen before retrying.
The local queue does not change original listing snapshots.

Kleinanzeigen controls eligibility and fees. The exact live extension status
response has not been verified, so the button does not claim an ad is
currently eligible or free; verify the terms in the Kleinanzeigen account
before confirming. The web action does not call a payment or purchase
endpoint. Live extension has not yet been tested (offline tests use mocks).
With the unsafe mode, protect every route, especially POST, behind authentik
or another authenticated reverse proxy; do not allow direct access.

### Public listings and seller monitoring (v0.12.0)

The web interface has separate **Eigene Anzeigen** and **Fremde Anzeigen**
tabs. Public listings are stored independently at `data/ads/public/ads.sqlite3`
and `data/ads/public/images/`. Their detail pages, images and raw JSON
downloads are separate, and no renewal or other remote write operation is
available on the public tab. Public sources and local labels are stored in
the existing `data/ads-actions/actions.sqlite3` queue (included in backups).
Nothing is published to GitHub or sent to Kleinanzeigen beyond public GET
requests; no additional account login is needed.

Add to the worker's existing private config.env:

```dotenv
ADS_PUBLIC_ENABLED=yes
ADS_PUBLIC_SCAN_SECONDS=21600
```

Add the same enable flag to ads-web's existing environment (or ads-web.env).
Reuse the existing actions mount if manual renewal is already enabled:

```yaml
    environment:
      ADS_PUBLIC_ENABLED: "yes"
    volumes:
      - /mnt/user/appdata/kleinanzeigen-mail-sync/data/ads:/ads:ro
      - /mnt/user/appdata/kleinanzeigen-mail-sync/data/ads-actions:/actions
```

Keep any existing settings such as `ADS_WEB_UNSAFE` and
`ADS_EXTEND_ENABLED`. Pull/recreate the archive worker first so it
initializes the queue schema, then recreate ads-web. Do not mount the full
data directory or account tokens into the web container.

Open **Fremde Anzeigen** and use **Hinzufügen** with either a public
`https://www.kleinanzeigen.de/s-anzeige/.../ID-category-location` link
or a seller's `https://www.kleinanzeigen.de/s-bestandsliste.html?userId=ID`
link. Give seller profiles an optional local label. For example, add a known
individual listing first, then the seller's list. The seller filter
groups by the user ID returned by the public ad detail, not by the label.
Search and current/historical filters work as on the own-ad tab.

The worker scans new sources when idle (typically within a few seconds),
refreshes them at the configured interval, and preserves distinct snapshots
and local images. Re-add the same URL to request an earlier refresh
(minimum 60 seconds between scans of the same source). The public profile
page is parsed conservatively, with bounded pagination; the details are
retrieved from the unauthenticated public API. If the profile page cannot
be read, a known public ad by that seller can provide a fallback through
the public seller-other-ads endpoint. This fallback is explicitly marked
partial, because completeness is not verified. Add an individual listing
first if a profile cannot be loaded. A direct 404 marks a previously known
listing as no longer publicly accessible; incomplete lists or failed
requests do not delete stored ads. Own listings are excluded from the
public import when recognized by archived ID or account owner. The two
databases remain separate. Only public ads are included, never private
messages, drafts or nonpublic account data.

The new profile HTML parser and fallback have been tested offline, but
not against the live account/profile. If unexpected errors occur, review
the source status and worker logs (no private response bodies are logged).

### Sync schedule and manual public refresh (v0.13.0)

The overview shows the next estimated regular message sync and own-ad
backup cycle, plus the time of the next scheduled public source, number
of queued one-shot refreshes, and last/next times for individual sources.
The worker atomically publishes a small non-sensitive scheduling status
file at `data/ads/sync-status.json`. The schedule is based on the actual
worker configuration (including shorter retries for missing own-ad
images), not duplicated web settings. Long-running jobs can delay the
estimated times. A paused or overdue worker is indicated accordingly.
Dates are rendered in `TZ` (defaults to Europe/Berlin; UTC if tzdata is
unavailable).

Public sources are recurring, not one-time imports. By default the worker
checks each source every six hours (`ADS_PUBLIC_SCAN_SECONDS`).
Use **Aktualisieren** on a public card or detail page to queue an immediate
one-shot GET for that archived listing, including historical listings.
**Alle Anzeigen aktualisieren** queues every archived public ad, regardless
of UI filters. **Alle Quellen aktualisieren** moves existing seller and
individual-ad subscriptions forward, allowing discovery of new listings.
One-shot requests are deduplicated and subject to a 60-second cooldown
between manual attempts for the same ad; they do not create subscriptions
or affect the regular source schedule. The worker processes requests
serially when idle and records the result. Refresh the browser to see
status changes. These operations do not renew or write to Kleinanzeigen.

No new mounts or flags are required. Recreate both worker and web service
after pulling the updated image; the worker creates the new local queue
table automatically while preserving the previous schema and data.

### Delete public listings and seller subscriptions (v0.14.0)

On **Fremde Anzeigen**, use **Verkäufer löschen** to stop monitoring a
seller. Previously archived listings and independently subscribed individual
listings are retained. **Anzeige löschen** removes that listing's local
snapshots, its image references, its individual subscription (if any), and
pending manual refresh requests. Image files are removed only if no other
public listing or version references them.

Both actions require explicit confirmation and are processed by the archive
worker when idle, before further public scans. The web service retains its
read-only archive mount. Refresh the browser to see the result. If a seller
is still monitored, their currently available deleted listing can be
rediscovered on the next scan. There is no permanent exclusion list.

These actions are explicit exceptions to the normal archival retention
policy and cannot be undone locally without a backup or a new import.
They do not delete anything on Kleinanzeigen or affect the own-ad or
message archive. Back up the public archive and actions database before
deleting important historical data.

No additional configuration is needed. Pull and recreate both the archive
and ads-web services; the worker initializes the deletion queue automatically.
