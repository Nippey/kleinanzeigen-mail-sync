# Kleinanzeigen Mail Sync — v0.5.2
Initial local archive, no IMAP writes. Unofficial API; automated account access may violate terms and lead to suspension. Reading chats may alter read status. Review upstream https://github.com/monkrel/kleinanzeigen-api before enabling. Authentication and sample payload fields were verified on a live account; full backup remains untested. API pagination and actual payload fields need validation; completeness is not guaranteed. Raw snapshots contain the library-returned data, not necessarily full server responses or attachment binaries.

## Unraid
Create a GitHub repository named `kleinanzeigen-mail-sync` and upload the project files (including hidden directories). Set the default branch to `main`. The workflow in `.github/workflows/docker-build.yml` builds and tests the image and publishes it to GHCR on pushes to main or version tags. No personal credentials are required in GitHub Actions. Check the Actions tab for success. GHCR packages may initially be private even when the repository is public: explicitly change package visibility to public for anonymous pulls, or authenticate on Unraid with a read:packages token using `docker login ghcr.io`. Never put the token in Compose or GitHub.

In Unraid Compose Manager create a stack and paste `compose.yaml`, replacing `DEIN-GITHUB-NAME` with the lowercase GitHub owner (and repository name if different). No checkout is needed. The commands below are run from the Compose stack directory. Copy only the example configuration to Unraid or create it manually from its contents.

```sh
mkdir -p /mnt/user/appdata/kleinanzeigen-mail-sync/data/auth
cp config.example.env /mnt/user/appdata/kleinanzeigen-mail-sync/config.env
chmod 600 /mnt/user/appdata/kleinanzeigen-mail-sync/config.env
chown -R 99:100 /mnt/user/appdata/kleinanzeigen-mail-sync/data
chmod 700 /mnt/user/appdata/kleinanzeigen-mail-sync/data /mnt/user/appdata/kleinanzeigen-mail-sync/data/auth
docker compose pull
docker compose run --rm archive kleinanzeigen-api login
```
Open the printed URL in your browser and paste the resulting redirect URL into the local terminal, never GitHub or chat. Edit the external config.env locally: set ENABLE_LIVE_API=yes only if you accept the risk. Then `docker compose up -d` or start the stack in Compose Manager. `docker compose logs --tail=50 archive` shows counts, not messages. If an error occurs the worker waits for a manual restart. To stop: `docker compose down`.

Data are stored outside the checkout in SQLite. Back up appdata securely; it contains private messages and authentication tokens. Restrict access to the Unraid share. Never commit the database, configuration or tokens. No ports are exposed. The container runs as UID 99/GID 100. The upstream version is pinned; transitive packages and base image are not digest-locked.

## Legacy API-only preview

For the merged archive, use the consolidated EML preview described below instead.

Stop the stack, set OWN_EMAIL in external config, then `docker compose run --rm -e MODE=preview archive`. Generated EML files are under data/preview. This is NOT an IMAP comparison. Message IDs are read from raw.messageId; records without IDs remain in snapshots. Attachment metadata is saved; supported HTTPS attachment URLs are downloaded in backup mode. Pseudo-addresses use .invalid to prevent accidental sending. Outlook thread grouping is experimental. Preview EML does not yet embed attachments. IMAP writes and historical deduplication are intentionally disabled pending the GDPR export and real sample data. No messages are sent or deleted by this code.

## Update
After a successful GitHub Actions run: `docker compose pull` then `docker compose up -d`. For reproducible deployments, replace `latest` with a published version tag or image digest. Inspect changes before deploying. Do not enable an unattended update mechanism for this service.

## v0.4 incremental backup
Existing database is migrated additively. The first run scans all chats. Later runs skip chats with unchanged latest-message fingerprints until FULL_SCAN_SECONDS (default 86400) has elapsed since their last fetch. Missing fingerprints trigger full fetches. No remote deletes are propagated. Existing configs require no changes. DOWNLOAD_ATTACHMENTS defaults to yes; set no to disable binary downloads. Files are stored by SHA-256 under data/attachments; metadata and links reside in SQLite. Only direct HTTPS kleinanzeigen.de URLs are accepted; redirects, HTML and files over 50 MiB are rejected. Authenticated requests use the library headers only for the exact api.kleinanzeigen.de and gateway.kleinanzeigen.de hosts; redirects are refused. gatewayUrl is preferred, with url as fallback for HTTP errors other than transient server/rate-limit errors. Pending attachments in visible chats are retried on subsequent runs using fresh chat metadata. The two authenticated endpoints were verified on one live JPEG; the integrated downloader has only been tested offline. No IMAP writes.

## Startup diagnostics

Each startup logs the application version, Git commit (injected by CI at build time), mode, effective scan intervals and attachment download setting. Local builds without the build argument show `unknown`. No credentials are logged. Compare the commit with the GitHub Actions run after pulling and recreating the container.

## DSGVO comparison (v0.5.0)

Place the private Markdown export next to archive.sqlite3 at /data/takeout.md.
Never add this export to GitHub or the Docker build context. No API or IMAP access is performed by this command.

```sh
docker compose run --rm --no-deps archive python /app/archive.py import-dsgvo /data/takeout.md --dry-run
```

If your database has a different filename, pass `--db /data/your-filename.sqlite`.
Dry-run is the only supported mode in this release. The database is opened read-only; no tables are created or modified.
The worker continues to archive live messages independently.

The output contains aggregate counts only. Matching uses exact normalized ad title, role, text and UTC minute, with at least one shared message to link a conversation. Only unique reciprocal conversation matches and unique message keys are counted as matched. Duplicate keys, competing chat matches and empty texts are kept unresolved. No direction is guessed. `not_matched_messages` means nonempty rows without a verified match, not necessarily records missing from the archive; changed titles or text may prevent matching. `direction_*` refers only to matched rows. System events are counted as rows, not necessarily human messages. Empty rows may represent attachments or system events and are not automatically paired. No data is uploaded to an AI provider or external service. A later release will stage historical records and reconcile existing mail before IMAP writing is enabled.

## Read-only IMAP comparison (v0.5.1)

Set IMAP_HOST, IMAP_PORT (993 default), IMAP_USER, IMAP_PASSWORD and IMAP_FOLDER in the private Unraid config.env. TLS certificate verification is mandatory. Never commit credentials or original EML exports.

```sh
docker compose run --rm --no-deps archive python /app/archive.py scan-imap --list-folders
docker compose run --rm --no-deps archive python /app/archive.py scan-imap
```

Use the exact IMAP folder name (ASCII or modified UTF-7 as returned by LIST); optionally override with --folder. The scanner selects one folder read-only and fetches matching sender domains with BODY.PEEK[] (does not mark messages read). It scans candidates up to 25 MiB each and prints counts only, except explicit folder listing. No links are opened, no attachments or messages are saved, and no IMAP or database writes are performed. Offline testing: scan-imap --eml file1.eml file2.eml --db /data/archive.sqlite3 --takeout /data/takeout.md.

Recognizes the supplied legacy and current Kleinanzeigen direct-body and wrapped notification templates. Unknown subjects, unsupported templates and other sender domains remain unrecognized. Since v0.5.3, specific historical relay messages with neither custom ID are counted separately (see below). Header IDs identify notifications, exact UUIDv1 timestamps close to the mail date are used for strict text/minute matching. Existing API records take precedence. Empty messages are not paired by text. The combined comparison is in memory only. Mail subject truncation, other templates, changed titles, system messages or missing IDs may prevent matches. The scan is diagnostic; actual historical import remains disabled.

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
from the earlier v0.5.4 comparison. IMAP writes and consolidated EML export
are not enabled in this version.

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
Production synchronization is still locked until the test has been verified.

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

Once the plan has been reviewed, `--apply --plan-id <ID>` re-scans the mailbox
and refuses a changed plan, an unrecognized notification, or invalid generated
headers. A local lock excludes simultaneous apply processes. Before each
APPEND, generated Message-ID and native message ID are rechecked with IMAP
SEARCH. Messages are appended as read with original INTERNALDATE. No SMTP,
deletion, move, modification of original mail or archive DB write is used.
There is no atomic deduplication guarantee for a notification arriving
between the final check and APPEND, or after APPEND; the delay minimizes this.
A failed run can leave acknowledged APPENDs; re-run dry-run before applying.

Automatic background IMAP writing is not yet enabled; MODE=backup remains
unchanged.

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
