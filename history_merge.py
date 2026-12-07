"""Offline historical import. API records and IMAP mailbox are never modified."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

import dsgvo
import mail_scan


def ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=30)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS history_mail (
        chat TEXT NOT NULL, id TEXT NOT NULL, meta TEXT NOT NULL, payload TEXT NOT NULL,
        native_ids INTEGER NOT NULL, source_sha TEXT NOT NULL, PRIMARY KEY(chat,id))""",
    """CREATE TABLE IF NOT EXISTS history_blobs (
        hash TEXT PRIMARY KEY, content BLOB NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS history_mail_attachments (
        chat TEXT NOT NULL, message TEXT NOT NULL, position INTEGER NOT NULL,
        hash TEXT NOT NULL, filename TEXT, content_type TEXT NOT NULL,
        PRIMARY KEY(chat,message,position), FOREIGN KEY(hash) REFERENCES history_blobs(hash))""",
    """CREATE TABLE IF NOT EXISTS history_dsgvo (
        source_id TEXT NOT NULL, conversation_no INTEGER NOT NULL, row_no INTEGER NOT NULL,
        title TEXT NOT NULL, role TEXT NOT NULL, created TEXT NOT NULL, timestamp TEXT NOT NULL,
        text TEXT NOT NULL, status TEXT NOT NULL, chat TEXT, message TEXT, direction TEXT NOT NULL,
        PRIMARY KEY(source_id,conversation_no,row_no))""",
    """CREATE TABLE IF NOT EXISTS history_import_state (
        key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE VIEW IF NOT EXISTS archive_messages AS
        SELECT chat,id,meta,payload,'api' AS source FROM messages
        UNION ALL
        SELECT h.chat,h.id,h.meta,h.payload,'mail' FROM history_mail h
        WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.chat=h.chat AND lower(m.id)=lower(h.id))""",
    """CREATE VIEW IF NOT EXISTS archive_dsgvo_unresolved AS
        SELECT * FROM history_dsgvo WHERE status <> 'exact_existing'""",
)


def attachment_parts(raw):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    for part in msg.walk():
        if part.get_content_disposition() != 'attachment':
            continue
        content = part.get_payload(decode=True)
        if content is None:
            content = part.as_bytes()
        yield hashlib.sha256(content).hexdigest(), content, part.get_filename(), part.get_content_type()


def staged_mails(stage):
    # Deterministic selection among equivalent mail variants. Conflicts are retained
    # in the original stage but never imported automatically.
    for chat, mid, sha, raw, saved in stage.execute("""
        SELECT k.chat,k.mid,s.sha256,s.raw_eml,s.notification
        FROM mail_keys k JOIN source_mails s
        ON s.sha256=(SELECT min(x.sha256) FROM source_mails x WHERE x.chat=k.chat AND x.mid=k.mid)
        WHERE k.status='unique' ORDER BY k.chat,k.mid
    """):
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError('Staged EML checksum mismatch')
        n = mail_scan.parse_mail(raw)
        if (n.chat,n.mid) != (chat,mid):
            raise ValueError('Staged EML ID mismatch')
        saved=json.loads(saved)
        if (saved['text'], saved['timestamp'], saved['native_ids'], saved['attachment_hashes']) != (
                n.text,n.timestamp.isoformat(),n.native_ids,list(n.attachment_hashes)):
            raise ValueError('Staged parser metadata mismatch')
        yield n, sha, raw


def backup_db(path):
    p = Path(path).resolve()
    with tempfile.TemporaryDirectory(prefix='.archive-backup-', dir=p.parent) as tmp:
        temp = Path(tmp)/'backup.sqlite3'
        with closing(ro(p)) as original, closing(sqlite3.connect(temp)) as target:
            original.backup(target)
        os.chmod(temp,0o600)
        stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        dest=p.with_name(p.name+'.before-history-'+stamp+'.bak')
        os.link(temp,dest)
    return dest


def parse_staged_takeout(stage):
    raw=stage.execute("SELECT value FROM metadata WHERE key='takeout.md'").fetchone()[0]
    if not isinstance(raw,bytes):
        raise ValueError('Invalid staged takeout')
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'takeout.md'
        path.write_bytes(raw)
        conversations=dsgvo.parse_takeout(path)
    return hashlib.sha256(raw).hexdigest(),conversations


def takeout_rows(source, conversations, chats, known_minutes):
    candidates, reverse = dsgvo.chat_candidates(conversations,chats)
    for ci,(c,hits) in enumerate(zip(conversations,candidates)):
        linked=len(hits)==1 and reverse[hits[0]]==1
        cid=hits[0] if linked else None
        entries=chats[cid].entries if linked else {}
        minutes=known_minutes.get(cid,set()) if linked else set()
        counts=Counter(e.key() for e in c.entries)
        for ri,e in enumerate(c.entries):
            key=e.key()
            mid=None
            direction='unknown'
            if key is None:
                status='empty'
            elif not linked:
                status='ambiguous_chat' if hits else 'unlinked_chat'
            elif counts[key]!=1 or len(entries.get(key,[]))>1:
                status='repeated_key'
            elif key in entries:
                status='exact_existing'
                mid,d=entries[key][0]
                direction=d if d in ('sent','received') else 'unknown'
            elif key[0] in minutes:
                status='possible_overlap'
            else:
                status='candidate_linked_chat'
            # Unlinked conversations receive a separate, provisional local group.
            group=cid if linked else 'dsgvo:'+hashlib.sha256(f'{source}:{ci}'.encode()).hexdigest()
            yield (source,ci,ri,c.title,c.role,c.created.isoformat(),e.timestamp.isoformat(),
                   e.text,status,group,mid,direction)


def merge(db, stage, apply=False):
    version=stage.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
    if version != ('1',):
        raise ValueError('Unsupported history stage')
    source,conversations=parse_staged_takeout(stage)
    # Identify the exact input snapshot without loading all original EMLs into memory.
    hash_state=hashlib.sha256(source.encode())
    for row in stage.execute('SELECT sha256 FROM source_mails ORDER BY sha256'):
        hash_state.update(row[0].encode())
    for row in stage.execute('SELECT chat,mid,status FROM mail_keys ORDER BY chat,mid'):
        hash_state.update(canonical_json(row).encode())
    stage_id=hash_state.hexdigest()
    old_table=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_import_state'").fetchone()
    if old_table:
        old=db.execute("SELECT value FROM history_import_state WHERE key='stage_id'").fetchone()
        if old and old[0]!=stage_id:
            raise ValueError('Different staging snapshot; refusing to mix imports')
    if apply:
        for stmt in SCHEMA:
            db.execute(stmt)
        db.execute("INSERT OR IGNORE INTO history_import_state VALUES ('stage_id',?)",(stage_id,))
    chats,invalid=dsgvo.load_live(db)
    if invalid:
        raise ValueError('Invalid live records prevent safe reconciliation')
    existing={(str(c),str(m).lower()) for c,m in db.execute('SELECT chat,id FROM messages')}
    known_minutes={}
    for cid, payload in db.execute('SELECT chat,payload FROM messages'):
        dt=datetime.fromisoformat(json.loads(payload)['date'].replace('Z','+00:00'))
        known_minutes.setdefault(cid,set()).add(dt.astimezone(timezone.utc).replace(second=0,microsecond=0))
    stats=Counter({k:0 for k in ('mail_native_new_ids','mail_native_existing_ids','mail_historical_separate',
        'mail_empty_without_attachment','mail_attachment_references','mail_conflicting_keys',
        'dsgvo_exact_existing','dsgvo_candidate_linked_chat','dsgvo_possible_overlap',
        'dsgvo_repeated_key','dsgvo_unlinked_chat','dsgvo_ambiguous_chat','dsgvo_empty')})
    if stage.execute("SELECT count(*) FROM mail_keys WHERE status NOT IN ('unique','conflict')").fetchone()[0]:
        raise ValueError('Unknown staged key status')
    stats['mail_conflicting_keys']=stage.execute("SELECT count(*) FROM mail_keys WHERE status='conflict'").fetchone()[0]
    expected=stage.execute("SELECT count(*) FROM mail_keys WHERE status='unique'").fetchone()[0]
    seen=0
    for n,sha,raw in staged_mails(stage):
        seen+=1
        in_live=(n.chat,n.mid.lower()) in existing
        stats['mail_native_existing_ids' if in_live else 'mail_native_new_ids' if n.native_ids else 'mail_historical_separate']+=1
        stats['mail_empty_without_attachment']+=int(not n.text and not n.attachments)
        stats['mail_attachment_references']+=n.attachments
        meta={'id':n.chat,'ad_title':n.title,'role':n.role,'counterparty':n.sender_name,
              'raw':{},'peer_relay_address':n.sender_address}
        payload={'date':n.timestamp.isoformat(),'text':n.text,'direction':'received',
                 'raw':{'messageId':n.mid},'source':'mail','native_ids':n.native_ids,
                 'timestamp_precision':'uuid' if n.precise_date else 'email_date',
                 'empty_without_attachment':not n.text and not n.attachments}
        if apply:
            db.execute('INSERT OR IGNORE INTO history_mail VALUES (?,?,?,?,?,?)',
                (n.chat,n.mid,canonical_json(meta),canonical_json(payload),int(n.native_ids),sha))
        if n.native_ids and n.precise_date and not in_live:
            chat=chats.setdefault(n.chat,dsgvo.LiveChat())
            chat.labels.add((dsgvo.normalize(n.title),n.role))
            minute=n.timestamp.replace(second=0,microsecond=0)
            known_minutes.setdefault(n.chat,set()).add(minute)
            if n.text.strip():
                chat.entries[(minute,dsgvo.text_key(n.text))].append((n.mid,'received'))
        attachment_count=0
        for pos,(key,content,name,mime) in enumerate(attachment_parts(raw)):
            attachment_count+=1
            if pos>=len(n.attachment_hashes) or key!=n.attachment_hashes[pos]:
                raise ValueError('Attachment checksum mismatch')
            if apply:
                db.execute('INSERT OR IGNORE INTO history_blobs VALUES (?,?)',(key,content))
                db.execute('INSERT OR IGNORE INTO history_mail_attachments VALUES (?,?,?,?,?,?)',
                    (n.chat,n.mid,pos,key,name,mime))
        if attachment_count!=n.attachments:
            raise ValueError('Attachment count mismatch')
    if seen!=expected:
        raise ValueError('Missing staged mail records')
    for row in takeout_rows(source,conversations,chats,known_minutes):
        stats['dsgvo_'+row[8]]+=1
        if apply:
            db.execute('''INSERT INTO history_dsgvo VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source_id,conversation_no,row_no) DO UPDATE SET
                    status=excluded.status,chat=excluded.chat,message=excluded.message,direction=excluded.direction''',row)
    stats['dsgvo_rows']=sum(len(c.entries) for c in conversations)
    stats['live_api_rows']=len(existing)
    stats['combined_mail_and_api_rows']=len(existing)+stats['mail_native_new_ids']+stats['mail_historical_separate']
    if apply:
        stats['stored_mail_rows']=db.execute('SELECT count(*) FROM history_mail').fetchone()[0]
        stats['stored_dsgvo_rows']=db.execute('SELECT count(*) FROM history_dsgvo').fetchone()[0]
        stats['stored_unique_attachment_blobs']=db.execute('SELECT count(*) FROM history_blobs').fetchone()[0]
        stats['combined_view_rows']=db.execute('SELECT count(*) FROM archive_messages').fetchone()[0]
    return dict(stats)


def run(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',default='/data/archive.sqlite3')
    parser.add_argument('--history',default='/data/history.sqlite3')
    parser.add_argument('--apply',action='store_true',help='Write history tables only after making an SQLite backup')
    parser.add_argument('--dry-run',action='store_true',help='Read-only (default)')
    args=parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error('Choose either --apply or --dry-run')
    if Path(args.db).resolve()==Path(args.history).resolve():
        parser.error('Archive and stage must be different files')
    backup=None
    try:
        with closing(ro(args.history)) as stage:
            stage.execute('BEGIN')
            if args.apply:
                # First verify the source and plan without writes.
                with closing(ro(args.db)) as check:
                    check.execute('BEGIN')
                    merge(check,stage)
                backup=backup_db(args.db)
                with closing(sqlite3.connect(Path(args.db).resolve().as_uri()+'?mode=rw',uri=True,timeout=60)) as db:
                    db.execute('PRAGMA foreign_keys=ON')
                    db.execute('BEGIN IMMEDIATE')
                    with db:
                        result=merge(db,stage,apply=True)
            else:
                with closing(ro(args.db)) as db:
                    db.execute('BEGIN')
                    result=merge(db,stage)
        print(json.dumps({'mode':'apply' if args.apply else 'dry-run',
                          'backup':str(backup) if backup else None,
                          'history_import':result},indent=2))
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,AttributeError,IndexError) as error:
        parser.exit(1,f'History import failed ({type(error).__name__}); live API records and IMAP unchanged. Check local files and logs.\n')
    return 0
