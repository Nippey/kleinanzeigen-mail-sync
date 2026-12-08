"""Generate consolidated EML files locally; never contact IMAP or Kleinanzeigen."""
import argparse
import base64
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import uuid

from history_merge import ro


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def clean(value):
    return ' '.join(str(value or '').split())


def timestamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('Missing timezone')
    return dt.astimezone(timezone.utc)


def message_id(chat, mid):
    return '<ka-' + digest(chat + '\0' + mid.lower()) + '@archive.invalid>'


def thread_index(chat, dt=None, mid=None):
    # Stable 22-byte root even when older history is discovered later.
    # A v1 conversation UUID provides the original creation timestamp;
    # all provisional groups use a fixed reference epoch, not an invented Date.
    try:
        ident = uuid.UUID(chat)
        if ident.version != 1:
            raise ValueError()
        ticks = ident.time - 5748192000000000  # Gregorian UUID epoch to FILETIME
    except ValueError:
        ticks = 125911584000000000  # 2000-01-01 UTC
    root = b'\x01' + (ticks >> 24).to_bytes(5, 'big') + bytes.fromhex(digest(chat)[:32])
    if dt is not None and mid is not None:
        delta = dt - datetime(1601,1,1,tzinfo=timezone.utc)
        now_ticks = (delta.days*86400+delta.seconds)*10000000+delta.microseconds*10
        diff = max(0, now_ticks - ((ticks >> 24) << 24))
        long_delta = diff >= 2**49
        encoded = ((diff >> (23 if long_delta else 18)) & 0x7fffffff) | (0x80000000 if long_delta else 0)
        root += encoded.to_bytes(4,'big') + bytes.fromhex(digest(mid.lower())[:2])
    return base64.b64encode(root).decode()


def load_groups(db):
    groups = defaultdict(list)
    stats = Counter()
    for chat, mid, meta, payload, source in db.execute(
            'SELECT chat,id,meta,payload,source FROM archive_messages'):
        c, m = json.loads(meta), json.loads(payload)
        if m.get('direction') not in ('received', 'sent'):
            stats['unsupported_direction'] += 1
        groups[chat].append(dict(chat=chat, mid=mid, meta=c, msg=m, source=source,
                                 dt=timestamp(m['date'])))
    # Re-check candidate overlaps against the current live archive, which can
    # grow after historical import. Do not duplicate a newly observed minute.
    minutes = {chat: {r['dt'].replace(second=0, microsecond=0) for r in rows}
               for chat, rows in groups.items()}
    for sid, ci, ri, title, role, date, body, status, chat in db.execute(
            'SELECT source_id,conversation_no,row_no,title,role,timestamp,text,status,chat FROM history_dsgvo'):
        if status not in ('candidate_linked_chat', 'unlinked_chat'):
            stats['dsgvo_excluded_' + status] += 1
            continue
        dt = timestamp(date)
        if status == 'candidate_linked_chat' and dt.replace(second=0,microsecond=0) in minutes.get(chat,set()):
            stats['dsgvo_excluded_new_overlap'] += 1
            continue
        mid = 'dsgvo:' + digest(f'{sid}:{ci}:{ri}')
        groups[chat].append(dict(chat=chat, mid=mid,
            meta={'ad_title':title,'role':role}, source='dsgvo', dt=dt,
            msg={'text':body,'direction':'unknown','timestamp_precision':'minute',
                 'match_status':status}))
    for rows in groups.values():
        rows.sort(key=lambda r: (r['dt'],r['mid'].lower()))
        if len({r['mid'].lower() for r in rows}) != len(rows):
            raise ValueError('Conflicting message keys')
    return groups, stats


def group_identity(chat, rows):
    # First prefer API metadata, then mail, then GDPR. Never turn display names
    # or unverified relay addresses into a claimed Kleinanzeigen user ID.
    ordered = sorted(rows, key=lambda r: ({'api':0,'mail':1,'dsgvo':2}[r['source']],r['dt']))
    title = next((clean(r['meta'].get('ad_title')) for r in ordered if clean(r['meta'].get('ad_title'))),'Kleinanzeigen')
    name = next((clean(r['meta'].get('counterparty')) for r in ordered if clean(r['meta'].get('counterparty'))),'Kleinanzeigen-Kontakt')
    ids = set()
    for r in ordered:
        if r['source'] != 'api':
            continue
        c = r['meta']
        key = {'SELLER':'userIdBuyer','BUYER':'userIdSeller'}.get(c.get('role'))
        uid = str((c.get('raw') or {}).get(key) or '')
        if re.fullmatch(r'[0-9]+',uid):
            ids.add(uid)
    local = next(iter(ids)) if len(ids)==1 else 'chat-' + digest(chat)[:24]
    return title, Address(name,local,'kleinanzeigen.invalid'), len(ids)==1


def attachments(db, row, folder):
    chat, mid = row['chat'],row['mid']
    seen = set()
    missing = 0
    files = []
    if row['source'] == 'dsgvo':
        return files, missing
    for key, name, mime, content in db.execute(
            '''SELECT a.hash,a.filename,a.content_type,b.content
               FROM history_mail_attachments a LEFT JOIN history_blobs b ON a.hash=b.hash
               WHERE a.chat=? AND lower(a.message)=lower(?) ORDER BY a.position''',(chat,mid)):
        if content is None or hashlib.sha256(content).hexdigest()!=key:
            raise ValueError('History attachment checksum mismatch')
        if key not in seen:
            files.append((content,name,mime,key))
            seen.add(key)
    for key, meta in db.execute('SELECT hash,metadata FROM attachments WHERE chat=? AND lower(message)=lower(?) ORDER BY position',(chat,mid)):
        if key in seen:
            continue
        if not key or not re.fullmatch('[a-f0-9]{64}',key) or not (folder/key).is_file():
            missing += 1
            continue
        content=(folder/key).read_bytes()
        if hashlib.sha256(content).hexdigest()!=key:
            raise ValueError('API attachment checksum mismatch')
        item=json.loads(meta)
        name=item.get('title') or item.get('filename')
        fmt=clean(item.get('format')).lower()
        mime=mimetypes.guess_type(str(name or ''))[0] or mimetypes.guess_type('file.'+fmt)[0]
        if not mime and fmt in ('image/jpeg','image/png','image/gif','image/webp','application/pdf'):
            mime=fmt
        if not mime:
            if content.startswith(b'\xff\xd8\xff'):
                mime='image/jpeg'
            elif content.startswith(b'\x89PNG\r\n\x1a\n'):
                mime='image/png'
            elif content.startswith((b'GIF87a',b'GIF89a')):
                mime='image/gif'
            elif content.startswith(b'RIFF') and content[8:12]==b'WEBP':
                mime='image/webp'
            elif content.startswith(b'%PDF-'):
                mime='application/pdf'
        files.append((content,name,mime or 'application/octet-stream',key))
        seen.add(key)
    return files,missing


def render(row, title, peer, own, root_id, previous, files, missing):
    e=EmailMessage(policy=SMTP)
    direction=row['msg'].get('direction')
    if direction=='sent':
        e['From'],e['To']=own,peer
    elif direction=='received':
        e['From'],e['To']=peer,own
    else:
        direction='unknown'
        e['From'],e['To']=Address('Archiv – Absender unbekannt','unknown','kleinanzeigen.invalid'),own
    e['Subject']=title
    e['Thread-Topic']=title
    e['Thread-Index']=thread_index(row['chat'],row['dt'] if previous else None,row['mid'] if previous else None)
    e['Date']=format_datetime(row['dt'])
    e['Message-ID']=message_id(row['chat'],row['mid'])
    if previous:
        e['In-Reply-To']=previous
        e['References']=' '.join(dict.fromkeys([root_id,previous]))
    e['X-Kleinanzeigen-Conversation-ID']=clean(row['chat'])
    e['X-Kleinanzeigen-Message-ID']=clean(row['mid'])
    e['X-Kleinanzeigen-Source']=row['source']
    e['X-Kleinanzeigen-Direction']=direction
    if row['msg'].get('timestamp_precision'):
        e['X-Kleinanzeigen-Timestamp-Precision']=clean(row['msg']['timestamp_precision'])
    note=[]
    if direction=='unknown':
        note.append('[Archiv: Absender und Empfänger nicht sicher bekannt.]')
    if row['source']=='dsgvo':
        e['X-Kleinanzeigen-Match-Status']=row['msg']['match_status']
        note.append('[Quelle: DSGVO-Auskunft; Zeitangabe minutengenau.]')
    if missing:
        e['X-Kleinanzeigen-Missing-Attachments']=str(missing)
        note.append(f'[Archiv: {missing} Anhang/Anhänge nicht verfügbar.]')
    body=str(row['msg'].get('text') or '')
    if not body and not files:
        note.append('[Archiv: Kein Nachrichtentext oder verfügbarer Anhang.]')
    e.set_content(body + ('\n\n' if body and note else '') + '\n'.join(note))
    for content,name,mime,key in files:
        # Never use an attachment filename as a filesystem path.
        name=clean(name).replace('\\','/').rsplit('/',1)[-1]
        if not name or name in ('.','..'):
            name='attachment-'+key[:12]+(mimetypes.guess_extension(mime) or '.bin')
        if not re.fullmatch(r'[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+',mime or ''):
            mime='application/octet-stream'
        main,sub=mime.split('/',1)
        if main in ('multipart','message'):
            main,sub='application','octet-stream'
        e.add_attachment(content,maintype=main,subtype=sub,filename=name)
    return e


def export(db, own, folder, output, limit=0):
    groups,stats=load_groups(db)
    stats['available_conversations']=len(groups)
    stats['available_messages']=sum(map(len,groups.values()))
    # Prefer representative mixed-direction, mixed-source threads for a small test.
    ranked=sorted(groups,key=lambda c:(
        -int({'sent','received'} <= {r['msg'].get('direction') for r in groups[c]}),
        -len({r['source'] for r in groups[c]}),
        -len(groups[c]),c))
    if limit:
        ranked=ranked[:limit]
    output=Path(output)
    output.mkdir(parents=True,exist_ok=True)
    dest=Path(tempfile.mkdtemp(prefix='preview-',dir=output))
    try:
        ownaddr=Address(addr_spec=own)
        if not ownaddr.username or not ownaddr.domain:
            raise ValueError('OWN_EMAIL required')
        for chat in ranked:
            rows=groups[chat]
            title,peer,known=group_identity(chat,rows)
            stats['conversations_with_user_id' if known else 'conversations_with_pseudo_id']+=1
            stats['exported_conversations']+=1
            chatdir=dest/digest(chat)[:32]
            chatdir.mkdir()
            root=message_id(chat,rows[0]['mid'])
            previous=None
            for i,row in enumerate(rows):
                files,missing=attachments(db,row,folder)
                e=render(row,title,peer,ownaddr,root,previous,files,missing)
                filename=f'{i+1:05d}-'+digest(row['mid'].lower())[:24]+'.eml'
                (chatdir/filename).write_bytes(e.as_bytes())
                previous=str(e['Message-ID'])
                stats['exported_messages']+=1
                stats['source_'+row['source']]+=1
                stats['direction_'+str(e['X-Kleinanzeigen-Direction'])]+=1
                stats['attachment_references']+=len(files)
                stats['missing_attachments']+=missing
        return dest,dict(stats)
    except BaseException:
        shutil.rmtree(dest)
        raise


def run(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',default='/data/archive.sqlite3')
    parser.add_argument('--attachments',default='/data/attachments')
    parser.add_argument('--output',default='/data/preview')
    parser.add_argument('--limit-chats',type=int,default=0,help='Export representative subset (0 = all)')
    args=parser.parse_args(argv)
    if args.limit_chats<0:
        parser.error('Invalid chat limit')
    try:
        with closing(ro(args.db)) as db:
            db.execute('BEGIN')
            dest,stats=export(db,os.environ['OWN_EMAIL'],Path(args.attachments),args.output,args.limit_chats)
        print(json.dumps({'mode':'local-preview','output':str(dest),'preview':stats},indent=2))
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,AttributeError) as error:
        parser.exit(1,f'Preview failed ({type(error).__name__}); archive and IMAP unchanged. Check OWN_EMAIL and local files.\n')
    return 0
