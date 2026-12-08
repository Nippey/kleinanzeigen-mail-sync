"""Explicit, isolated Outlook test upload. No production mailbox access or SMTP."""
import argparse
from collections import Counter
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
import imaplib
import json
import os
from pathlib import Path
import re
import ssl

from mail_preview import message_id
from mail_scan import mailbox_name, ok

MAX_MESSAGES = 250
MAX_BYTES = 100 * 1024 * 1024


def prepare(path, root=Path('/data/preview')):
    path = Path(path)
    if path.is_symlink() or path.resolve().parent != root.resolve():
        raise ValueError('Use a generated preview directory')
    if not re.fullmatch(r'preview-[A-Za-z0-9_-]+', path.name) or not path.is_dir():
        raise ValueError('Invalid preview directory')
    folder = 'INBOX.Kleinanzeigen-Test-' + path.name.removeprefix('preview-')
    if folder.casefold() == os.getenv('IMAP_FOLDER','INBOX.Kleinanzeigen').casefold():
        raise ValueError('Test folder conflicts with production')
    entries = []
    ids = set()
    chats = set()
    stats = Counter()
    for sub in sorted(path.iterdir()):
        if not re.fullmatch(r'[0-9a-f]{32}',sub.name) or sub.is_symlink() or not sub.is_dir():
            raise ValueError('Unexpected preview directory entry')
        for file in sorted(sub.iterdir()):
            if (not re.fullmatch(r'[0-9]{5}-[0-9a-f]{24}\.eml',file.name)
                    or file.is_symlink() or not file.is_file()):
                raise ValueError('Unexpected preview file')
            size = file.stat().st_size
            if size <= 0 or size > MAX_BYTES or stats['bytes']+size > MAX_BYTES:
                raise ValueError('Test preview exceeds 100 MiB')
            if len(entries) >= MAX_MESSAGES:
                raise ValueError('Test preview exceeds 250 messages')
            raw = file.read_bytes()
            if len(raw) != size:
                raise ValueError('Preview changed while reading')
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            for key in ('Message-ID','X-Kleinanzeigen-Conversation-ID',
                        'X-Kleinanzeigen-Message-ID','X-Kleinanzeigen-Source',
                        'X-Kleinanzeigen-Direction','Thread-Index','Thread-Topic','Date'):
                if len(msg.get_all(key,[]))!=1 or not str(msg[key]):
                    raise ValueError('Missing or repeated generated header')
            chat = str(msg['X-Kleinanzeigen-Conversation-ID'])
            mid = str(msg['X-Kleinanzeigen-Message-ID'])
            ident = str(msg['Message-ID'])
            if ident != message_id(chat,mid) or ident in ids:
                raise ValueError('Invalid or duplicate archive Message-ID')
            if str(msg['X-Kleinanzeigen-Source']) not in ('api','mail','dsgvo'):
                raise ValueError('Unknown preview source')
            if str(msg['X-Kleinanzeigen-Direction']) not in ('sent','received','unknown'):
                raise ValueError('Unknown preview direction')
            date = parsedate_to_datetime(str(msg['Date']))
            if not isinstance(date,datetime) or date.tzinfo is None:
                raise ValueError('Missing original timestamp')
            entries.append((raw,date))
            ids.add(ident)
            chats.add(chat)
            stats['bytes']+=size
            stats['source_'+str(msg['X-Kleinanzeigen-Source'])]+=1
            stats['direction_'+str(msg['X-Kleinanzeigen-Direction'])]+=1
            stats['attachment_references']+=sum(1 for _ in msg.iter_attachments())
    if not entries:
        raise ValueError('Empty preview')
    stats['messages']=len(entries)
    stats['conversations']=len(chats)
    return folder,entries,dict(stats)


def upload(server,folder,entries,stats):
    # CREATE must succeed; an already existing folder is never re-used.
    # This avoids accidental duplicate APPENDs after an interrupted test.
    target=mailbox_name(folder)
    result=server.list('""',target)
    if any(row for row in ok(result)):
        raise ValueError('Test folder already exists; generate a new preview')
    ok(server.create(target))
    stats['folder_created']=True
    count=ok(server.select(target,readonly=True))
    if count != [b'0']:
        raise RuntimeError('Test folder not empty')
    for raw,date in entries:
        # Preserve the original timestamp as both Date and IMAP INTERNALDATE.
        # APPEND only; no SMTP, MOVE, STORE, DELETE or EXPUNGE.
        ok(server.append(target,r'(\Seen)',date,raw))
        stats['appended']+=1
    count=ok(server.select(target,readonly=True))
    stats['server_messages']=int(count[0])
    if stats['server_messages']!=len(entries):
        raise RuntimeError('Unexpected test folder count')
    stats['subscribed']=server.subscribe(target)[0]=='OK'


def run(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview',required=True,help='Exact generated /data/preview/preview-* directory')
    parser.add_argument('--apply',action='store_true',help='Create NEW test folder and append EML copies')
    args=parser.parse_args(argv)
    result={'mode':'apply-test' if args.apply else 'dry-run','appended':0}
    try:
        folder,entries,stats=prepare(args.preview)
        result.update(folder=folder,preview=stats)
        if args.apply:
            host,user,password=(os.environ.get(k,'') for k in ('IMAP_HOST','IMAP_USER','IMAP_PASSWORD'))
            if not all((host,user,password)):
                raise ValueError('IMAP configuration incomplete')
            port=int(os.getenv('IMAP_PORT','993'))
            with imaplib.IMAP4_SSL(host,port,ssl_context=ssl.create_default_context(),timeout=60) as server:
                ok(server.login(user,password))
                upload(server,folder,entries,result)
        print(json.dumps(result,indent=2))
    except (OSError,ValueError,TypeError,RuntimeError,imaplib.IMAP4.error) as error:
        # Do not log sensitive messages, server responses or credentials.
        result.update(error=type(error).__name__)
        print(json.dumps(result,indent=2),flush=True)
        parser.exit(1,'Test import stopped; any acknowledged APPENDs remain in the test folder. '
                    'Production mailbox and database unchanged. If a folder exists, generate a fresh preview.\n')
    return 0
