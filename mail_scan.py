"""Read-only IMAP diagnostics and reconciliation. No mail or database writes."""
import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
import hashlib
import imaplib
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import tempfile
import uuid

import dsgvo

DOMAINS = {'mail.kleinanzeigen.de', 'mail.ebay-kleinanzeigen.de'}
MAX_MAIL_BYTES = 25 * 1024 * 1024
SUBJECT = re.compile(r'^(?:(?:Re|AW):\s*)*Nutzer-Anfrage zu deiner Anzeige ["„](.+)["“”]$', re.I)


class UnrecognizedMail(ValueError):
    pass


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks = []

    def handle_data(self, data):
        self.chunks.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ('br', 'p', 'div', 'li'):
            self.chunks.append('\n')

    def handle_endtag(self, tag):
        if tag in ('p', 'div', 'li'):
            self.chunks.append('\n')


def visible(html):
    parser = VisibleText()
    parser.feed(html)
    return ''.join(parser.chunks).strip()


def body_parts(msg):
    return {kind: (part.get_content() if (part := msg.get_body(preferencelist=(kind,))) else '')
            for kind in ('plain', 'html')}


def modern_body(parts):
    # First inquiries use "Nachricht von", replies use "Antwort von".
    # Newer templates omit the font element and close the paragraph instead.
    html = parts['html']
    match = re.search(r'<b>\s*(?:Antwort|Nachricht) von\s*</b>\s*(.*?)<br\s*/?>\s*<br\s*/?>(.*?)</(?:font|p)>',
                      html, flags=re.I | re.S)
    if match:
        return visible(match[1]), visible(match[2])
    plain = parts['plain']
    match = re.search(r'^(?:Antwort|Nachricht) von ([^\r\n]+)\s*\r?\n(.*?)^Um auf diese Nachricht zu antworten,',
                      plain, flags=re.M | re.S)
    if match:
        return match[1].strip(), match[2].strip()
    raise UnrecognizedMail('Unknown notification template')


def old_inquiry(parts):
    match = re.search(r'<b>\s*Nachricht von:\s*</b>\s*(.*?)<br\s*/?>\s*<br\s*/?>(.*?)</(?:font|p)>',
                      parts['html'], flags=re.I | re.S)
    if match:
        return visible(match[1]), visible(match[2])
    match = re.search(r'^Nachricht von:\s*([^\r\n]+)\r?\n(.*?)^Beantworten Sie diese Nachricht',
                      parts['plain'], flags=re.M | re.S)
    if match:
        return match[1].strip(), match[2].strip()
    raise UnrecognizedMail('Unknown old inquiry template')


def relay_body(parts, sender_name, attachments):
    combined = parts['plain'] + ' ' + visible(parts['html'])
    # Detect wrapped notifications before interpreting a relay as a direct reply.
    if re.search(r'\b(?:Antwort|Nachricht) von\s*:', combined, re.I):
        if 'Beantworten Sie diese Nachricht' in combined:
            return (*old_inquiry(parts), 'legacy')
    if re.search(r'Um auf diese Nachricht zu antworten,', dsgvo.normalize(combined), re.I):
        return (*modern_body(parts), 'modern')
    if re.search(r'Ein Interessent hat eine Anfrage|Beantworten Sie diese Nachricht', combined, re.I):
        raise UnrecognizedMail('Unknown notification template')
    plain, html = parts['plain'].strip(), visible(parts['html'])
    # Some relay plain parts replace Unicode with question marks.
    body = html if not plain or (html and plain.count('?') > html.count('?')) else plain
    if not body and not attachments:
        raise UnrecognizedMail('Empty relay without attachment')
    return sender_name, body, 'legacy'


def synthetic_id(prefix, *fields):
    return prefix + ':' + hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def uuid_date(mid, fallback):
    try:
        value = uuid.UUID(mid)
        if value.version != 1:
            return None
        stamp = datetime(1582, 10, 15, tzinfo=timezone.utc) + timedelta(microseconds=value.time // 10)
        # Avoid treating arbitrary identifiers or wildly different times as message dates.
        if abs(stamp - fallback) > timedelta(days=1):
            return None
        return stamp
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class Notification:
    chat: str
    mid: str
    title: str
    role: str
    text: str
    sender_name: str
    sender_address: str
    timestamp: datetime
    precise_date: bool
    attachments: int
    template: str
    native_ids: bool = True


def parse_mail(raw):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    sender_name, sender_address = parseaddr(str(msg.get('From', '')))
    local, _, domain = sender_address.lower().rpartition('@')
    if domain not in DOMAINS or not local:
        raise UnrecognizedMail('Other sender')
    cid_headers = msg.get_all('X-Conversation-ID', [])
    mid_headers = msg.get_all('X-Message-ID', [])
    native = len(cid_headers) == len(mid_headers) == 1
    old_alias = domain == 'mail.ebay-kleinanzeigen.de' and re.fullmatch(r'(?:interessent|anbieter)-[a-z0-9]+', local)
    # The old alias provides a provisional grouping only, not an API chat ID.
    if native:
        chat, mid = str(cid_headers[0]).strip(), str(mid_headers[0]).strip().lower()
        if not chat or not mid or len(chat) > 256 or len(mid) > 256:
            raise UnrecognizedMail('Invalid ID header')
    elif cid_headers or mid_headers or not old_alias:
        raise UnrecognizedMail('Missing or repeated ID header')
    else:
        headers = msg.get_all('Message-ID', [])
        if len(headers) != 1 or not re.fullmatch(r'<[^<>\s]+@[^<>\s]+>', str(headers[0]).strip()):
            raise UnrecognizedMail('Missing or invalid RFC Message-ID')
        mid = synthetic_id('mail', str(headers[0]).strip())
    subject = SUBJECT.fullmatch(str(msg.get('Subject', '')))
    if not subject:
        raise UnrecognizedMail('Unknown subject format')
    try:
        mail_date = parsedate_to_datetime(str(msg['Date']))
        if mail_date.tzinfo is None:
            raise ValueError()
        mail_date = mail_date.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise UnrecognizedMail('Invalid date') from None
    if not native:
        chat = synthetic_id('mail-chat', sender_address.lower(), dsgvo.normalize(subject[1]))
    stamp = uuid_date(mid, mail_date) if native else None
    parts = body_parts(msg)
    attachments = sum(1 for part in msg.walk() if part.get_content_disposition() == 'attachment')
    role = 'BUYER' if old_alias and local.startswith('anbieter-') else 'SELLER'
    if local == 'noreply' and domain == 'mail.kleinanzeigen.de':
        name, body = modern_body(parts)
        template = 'modern'
    elif (domain == 'mail.ebay-kleinanzeigen.de' and local != 'noreply') or (
            domain == 'mail.kleinanzeigen.de' and re.fullmatch(r'[a-z0-9]+-[a-f0-9]{39}-ek-ek', local)):
        name, body, template = relay_body(parts, sender_name, attachments)
    else:
        raise UnrecognizedMail('Unknown sender template')
    if not native:
        template = 'historical_no_ids'
    return Notification(chat, mid, subject[1], role, body.strip(), name,
                        sender_address, stamp or mail_date, stamp is not None,
                        attachments, template, native)


def mailbox_name(name):
    if not name or not name.isascii() or any(ord(c) < 32 for c in name):
        raise ValueError('Use the exact ASCII/modified UTF-7 IMAP folder name')
    return '"' + name.replace('\\', '\\\\').replace('"', '\\"') + '"'


def ok(result):
    status, data = result
    if status != 'OK':
        raise RuntimeError('IMAP operation failed')
    return data


def scan_imap(args, stats):
    host, user, password = (os.environ.get(k, '') for k in ('IMAP_HOST','IMAP_USER','IMAP_PASSWORD'))
    if not all((host,user,password)):
        raise ValueError('IMAP configuration incomplete')
    port = int(os.getenv('IMAP_PORT','993'))
    with imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=60) as server:
        ok(server.login(user,password))
        if args.list_folders:
            for row in ok(server.list()):
                if row:
                    print(row.decode('utf-8', errors='replace'))
            return
        folder = args.folder or os.getenv('IMAP_FOLDER','Kleinanzeigen')
        ok(server.select(mailbox_name(folder), readonly=True))
        # The server filter is only a convenience; the parser verifies exact sender domain.
        data = ok(server.uid('SEARCH', None, 'OR', 'FROM', '"mail.kleinanzeigen.de"',
                             'FROM', '"mail.ebay-kleinanzeigen.de"'))
        uids = b' '.join(row for row in data if isinstance(row, bytes)).split()
        stats['imap_candidates'] = len(uids)
        for i, uid in enumerate(uids, 1):
            records = ok(server.uid('FETCH', uid, '(RFC822.SIZE)'))
            size = next((int(m[1]) for row in records if isinstance(row,bytes)
                         and (m := re.search(rb'RFC822.SIZE (\d+)',row))), None)
            if size is None or size > MAX_MAIL_BYTES:
                stats['oversize_or_unknown_size'] += 1
                continue
            records = ok(server.uid('FETCH', uid, '(BODY.PEEK[])'))
            raw = next((row[1] for row in records if isinstance(row,tuple)
                        and isinstance(row[1],bytes)), None)
            if raw is None:
                stats['fetch_missing'] += 1
                continue
            if len(raw) > MAX_MAIL_BYTES:
                stats['oversize_or_unknown_size'] += 1
                continue
            yield raw
            if i % 100 == 0:
                print(f'Examined {i}/{len(uids)} candidate mails', flush=True)


def reconcile(notifications, db_path, takeout_path, stats):
    with sqlite3.connect(Path(db_path).resolve().as_uri()+'?mode=ro',uri=True,timeout=15) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        chats, invalid = dsgvo.load_live(db)
        live_ids = {(str(c),str(m).lower()) for c,m in db.execute('SELECT chat,id FROM messages')}
        db.rollback()
    takeout = dsgvo.parse_takeout(takeout_path)
    historical = [n for n in notifications if not n.native_ids]
    notifications = [n for n in notifications if n.native_ids]
    stats['historical_unique_mails'] = len(historical)
    stats['historical_provisional_groups'] = len({n.chat for n in historical})
    stats['historical_attachment_references'] = sum(n.attachments for n in historical)
    stats['native_unique_mail_ids'] = len(notifications)
    stats['live_id_matches'] = sum((n.chat,n.mid) in live_ids for n in notifications)
    stats['mail_ids_not_in_live_archive'] = len(notifications)-stats['live_id_matches']
    stats['mail_chats'] = len({n.chat for n in notifications})
    stats['mail_chats_not_in_live_archive'] = len({n.chat for n in notifications} - chats.keys())
    before = dsgvo.compare(takeout,chats,invalid)
    for n in notifications:
        # ID-matched API data stays authoritative; do not create a second record.
        if (n.chat,n.mid) in live_ids or not n.precise_date:
            continue
        chat = chats.setdefault(n.chat,dsgvo.LiveChat())
        chat.labels.add((dsgvo.normalize(n.title),n.role))
        content = dsgvo.text_key(n.text)
        if content:
            minute = n.timestamp.replace(second=0,microsecond=0)
            chat.entries[(minute,content)].append((n.mid,'received'))
    after = dsgvo.compare(takeout,chats,invalid)
    return {'mail_scan':dict(stats),'dsgvo_live_only':before,'dsgvo_live_plus_mail':after}


def diagnostic_profile(raw, error):
    """Return only fixed, privacy-safe categories; never copy message text into logs."""
    reason = str(error) if isinstance(error, UnrecognizedMail) else 'MIME or decoding error'
    profile = {'reason': reason, 'sender': 'other', 'subject': 'other',
               'ids': 'unknown', 'body': 'unknown'}
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        _, addr = parseaddr(str(msg.get('From','')))
        local, _, domain = addr.lower().rpartition('@')
        if domain in DOMAINS:
            profile['sender'] = ('current' if domain == 'mail.kleinanzeigen.de' else 'legacy') + ('_noreply' if local == 'noreply' else '_other')
        subject = str(msg.get('Subject','')).casefold()
        if SUBJECT.fullmatch(subject):
            profile['subject'] = 'known_seller_subject'
        elif 'nutzer-anfrage' in subject or 'nutzeranfrage' in subject:
            profile['subject'] = 'user_inquiry_variant'
        elif 'deiner anzeige' in subject or 'ihre anzeige' in subject:
            profile['subject'] = 'own_ad_variant'
        elif 'deine anfrage' in subject or 'deiner anfrage' in subject or 'ihre anfrage' in subject:
            profile['subject'] = 'own_inquiry_variant'
        elif 'antwort' in subject or 'nachricht' in subject or 'anfrage' in subject:
            profile['subject'] = 'message_variant'
        elif any(k in subject for k in ('bewertung','zahlung','bezahlt','versand','lieferung','erstattung','sicher bezahlen','kauf')):
            profile['subject'] = 'transaction_or_rating'
        elif 'anzeige' in subject:
            profile['subject'] = 'ad_notice'
        cid, mid = [len(msg.get_all(h, [])) for h in ('X-Conversation-ID','X-Message-ID')]
        profile['ids'] = ('repeated' if max(cid,mid)>1 else 'both' if cid and mid else 'conversation_only' if cid else 'message_only' if mid else 'neither')
        try:
            parts = body_parts(msg)
            body = (parts['plain'] + ' ' + visible(parts['html'])).casefold()
            profile['body'] = ('answer_from' if 'antwort von' in body else
                               'message_from' if 'nachricht von' in body else
                               'inquiry_from' if 'anfrage von' in body else
                               'reply_instruction' if 'um auf diese nachricht zu antworten' in body else
                               'other_text' if body.strip() else 'empty')
        except (ValueError, TypeError, LookupError, AttributeError):
            profile['body'] = 'decode_error'
    except (ValueError, TypeError, LookupError, AttributeError):
        pass
    return profile


class Diagnostics:
    """Aggregate rejected templates; optionally save limited private local examples."""
    def __init__(self, directory=None, limit=12):
        self.directory = None
        if directory:
            parent = Path(directory)
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.directory = Path(tempfile.mkdtemp(prefix='scan-', dir=parent))
        self.limit = limit
        self.samples = 0
        self.groups = {}

    def add(self, raw, error):
        profile = diagnostic_profile(raw,error)
        key = tuple(profile.values())
        if key not in self.groups:
            self.groups[key] = dict(profile,count=0,sample=None)
        group = self.groups[key]
        group['count'] += 1
        # Never save mail from other senders, and never overwrite existing files.
        if self.directory and self.samples < self.limit and not group['sample'] and profile['sender'] != 'other':
            filename = f'sample-{self.samples+1:02d}.eml'
            with (self.directory/filename).open('xb') as f:
                os.chmod(f.fileno(),0o600)
                f.write(raw)
            group['sample'] = filename
            self.samples += 1

    def report(self):
        reasons = Counter()
        for group in self.groups.values():
            reasons[group['reason']] += group['count']
        return {'reasons':dict(reasons),
                'groups':sorted(self.groups.values(), key=lambda g:-g['count']),
                'sample_directory':str(self.directory) if self.directory else None,
                'samples_saved':self.samples}


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder',help='Override IMAP_FOLDER')
    parser.add_argument('--list-folders',action='store_true')
    parser.add_argument('--db',default='/data/archive.sqlite3')
    parser.add_argument('--takeout',default='/data/takeout.md')
    parser.add_argument('--eml',nargs='+',help='Offline test with original EML files instead of IMAP')
    parser.add_argument('--diagnose', action='store_true', help='Group unrecognized mail by privacy-safe categories')
    parser.add_argument('--sample-dir', help='Optional local directory for up to 12 original rejected EML samples (implies --diagnose)')
    args = parser.parse_args(argv)
    stats = Counter({k:0 for k in ('parsed_mails','unrecognized_mails','duplicate_mail_ids','conflicting_mail_ids',
                                  'modern','legacy','historical_no_ids','attachment_references','with_uuid_timestamp',
                                  'empty_text','oversize_or_unknown_size','fetch_missing')})
    if args.list_folders and (args.eml or args.diagnose or args.sample_dir):
        parser.error('--list-folders cannot be combined with --eml or diagnostics')
    try:
        diagnostics = Diagnostics(args.sample_dir) if args.diagnose or args.sample_dir else None
        unique = {}
        conflicts = set()
        sources = (Path(p).read_bytes() for p in args.eml) if args.eml else scan_imap(args,stats)
        for raw in sources:
            try:
                n = parse_mail(raw)
            except (UnrecognizedMail, ValueError, TypeError, UnicodeError, LookupError, AttributeError) as error:
                stats['unrecognized_mails'] += 1
                if diagnostics:
                    diagnostics.add(raw,error)
                continue
            stats['parsed_mails'] += 1
            stats[n.template] += 1
            key = n.chat,n.mid
            if key in conflicts:
                continue
            if key in unique:
                old = unique[key]
                if (old.title,old.text,old.timestamp,old.attachments) != (n.title,n.text,n.timestamp,n.attachments):
                    conflicts.add(key)
                    del unique[key]
                    stats['conflicting_mail_ids'] += 1
                else:
                    stats['duplicate_mail_ids'] += 1
                continue
            unique[key] = n
        if args.list_folders:
            return 0
        notifications = list(unique.values())
        stats['unique_mail_ids'] = len(notifications)
        stats['attachment_references'] = sum(n.attachments for n in notifications)
        stats['with_uuid_timestamp'] = sum(n.precise_date for n in notifications)
        stats['empty_text'] = sum(not n.text for n in notifications)
        result = reconcile(notifications,args.db,args.takeout,stats)
        if diagnostics:
            result['unrecognized_diagnostics'] = diagnostics.report()
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, imaplib.IMAP4.error) as error:
        parser.exit(1,f'Mail scan failed ({type(error).__name__}); check local IMAP settings, folder and paths.\n')
    print('IMAP comparison (read-only; no database or mailbox writes)')
    print(json.dumps(result,indent=2))
    return 0
