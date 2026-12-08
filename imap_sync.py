"""Plan or explicitly append missing messages to an existing IMAP archive folder."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from email import policy
from email.headerregistry import Address
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
import fcntl
import hashlib
import imaplib
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl

import dsgvo
import mail_preview as preview
import mail_scan
from history_merge import ro

HEADERS = ('FROM SUBJECT DATE MESSAGE-ID X-CONVERSATION-ID X-MESSAGE-ID '
           'X-KLEINANZEIGEN-CONVERSATION-ID X-KLEINANZEIGEN-MESSAGE-ID')
RFC_ID = re.compile(r'<[^<>\s]+@[^<>\s]+>')
GENERATED_ID = re.compile(r'<ka-[a-f0-9]{64}@archive\.invalid>')


def single(msg, key):
    values=msg.get_all(key,[])
    return str(values[0]).strip() if len(values)==1 else None


def key_for(msg):
    """Recognize original and generated identities without downloading bodies."""
    ident=single(msg,'Message-ID')
    chat=single(msg,'X-Kleinanzeigen-Conversation-ID')
    mid=single(msg,'X-Kleinanzeigen-Message-ID')
    if chat or mid or (ident and GENERATED_ID.fullmatch(ident)):
        if not ident or not chat or not mid or preview.message_id(chat,mid)!=ident:
            return 'invalid_generated',None,ident,None
        return 'generated',(chat,mid.lower()),ident,None
    _,sender=parseaddr(single(msg,'From') or '')
    local,_,domain=sender.lower().rpartition('@')
    if domain not in mail_scan.DOMAINS or not local:
        return 'other',None,None,None
    cid=single(msg,'X-Conversation-ID')
    mid=single(msg,'X-Message-ID')
    if cid and mid and len(cid)<=256 and len(mid)<=256:
        stamp=None
        try:
            date=parsedate_to_datetime(single(msg,'Date'))
            if date.tzinfo is not None:
                stamp=mail_scan.uuid_date(mid,date.astimezone(timezone.utc))
        except (ValueError,TypeError,AttributeError,OverflowError):
            pass
        return 'native',(cid,mid.lower()),ident,stamp
    subject=mail_scan.SUBJECT.fullmatch(single(msg,'Subject') or '')
    old_alias=domain=='mail.ebay-kleinanzeigen.de' and re.fullmatch(r'(?:interessent|anbieter)-[a-z0-9]+',local)
    if (not msg.get_all('X-Conversation-ID') and not msg.get_all('X-Message-ID')
            and old_alias and subject and ident and RFC_ID.fullmatch(ident)):
        cid=mail_scan.synthetic_id('mail-chat',sender.lower(),dsgvo.normalize(subject[1]))
        mid=mail_scan.synthetic_id('mail',ident)
        return 'legacy',(cid,mid),ident,None
    return 'unrecognized_notification',None,ident,None


def mailbox_snapshot(server,folder):
    """Read only: all messages, only selected header fields, batched UID fetch."""
    target=mail_scan.mailbox_name(folder)
    mail_scan.ok(server.select(target,readonly=True))
    data=mail_scan.ok(server.uid('SEARCH',None,'ALL'))
    uids=b' '.join(x for x in data if isinstance(x,bytes)).split()
    if any(not uid.isdigit() for uid in uids) or len(set(uids))!=len(uids):
        raise RuntimeError('Invalid UID list')
    stats=Counter({'mailbox_messages':len(uids),'native':0,'legacy':0,'generated':0,
                   'other':0,'unrecognized_notification':0,'invalid_generated':0,
                   'duplicate_keys':0,'missing_rfc_id':0})
    found=defaultdict(list)
    minutes=defaultdict(set)
    for i in range(0,len(uids),100):
        batch=uids[i:i+100]
        records=mail_scan.ok(server.uid('FETCH',b','.join(batch),
                    '(UID BODY.PEEK[HEADER.FIELDS ('+HEADERS+')])'))
        returned=set()
        for item in records:
            if not isinstance(item,tuple):
                continue
            match=re.search(rb'\bUID (\d+)\b',item[0])
            if not match or match[1] not in batch or match[1] in returned or not isinstance(item[1],bytes):
                raise RuntimeError('Invalid UID FETCH response')
            returned.add(match[1])
            msg=BytesParser(policy=policy.default).parsebytes(item[1])
            kind,key,ident,stamp=key_for(msg)
            stats[kind]+=1
            if key:
                if not ident or not RFC_ID.fullmatch(ident):
                    ident=None
                    stats['missing_rfc_id']+=1
                if found[key]:
                    stats['duplicate_keys']+=1
                found[key].append((kind,ident))
                if stamp:
                    minutes[key[0]].add(stamp.replace(second=0,microsecond=0))
        if returned!=set(batch):
            raise RuntimeError('Mailbox changed during scan; retry')
    return found,minutes,dict(stats)


def existing_id(items):
    # Prefer the original notification's RFC message-ID for References.
    for kind,ident in sorted(items,key=lambda item:item[0]=='generated'):
        if ident:
            return ident
    return None


def plan(db,found,minutes,now,delay_seconds,folder,automatic=False):
    groups,stats=preview.load_groups(db)
    counts=Counter({'available_messages':sum(map(len,groups.values())),
                    'available_conversations':len(groups),'already_original':0,
                    'already_generated':0,'deferred_recent':0,'deferred_possible_overlap':0,
                    'missing_history_mail':0,'missing_attachments_deferred':0,
                    'to_append':0})
    counts.update(stats)
    rows=[]
    for chat,group in sorted(groups.items()):
        title,peer,_=preview.group_identity(chat,group)
        previous=root=None
        for row in group:
            key=(chat,row['mid'].lower())
            items=found.get(key,[])
            if items:
                counts['already_original' if any(k!='generated' for k,_ in items) else 'already_generated']+=1
                current=existing_id(items)
            elif automatic and row['source']=='dsgvo':
                counts['historical_dsgvo_deferred']+=1
                continue
            elif row['source']=='dsgvo' and row['dt'].replace(second=0,microsecond=0) in minutes.get(chat,set()):
                counts['deferred_possible_overlap']+=1
                continue
            elif row['source']=='mail':
                # Historical originals deleted/moved since staging are held for explicit review.
                counts['missing_history_mail']+=1
                continue
            elif row['dt']>now-timedelta(seconds=delay_seconds) and row['msg'].get('direction')!='sent':
                counts['deferred_recent']+=1
                continue
            else:
                current=preview.message_id(chat,row['mid'])
                rows.append((row,title,peer,root,previous))
            if current:
                root=root or current
                previous=current
    return rows,counts


def build_messages(db,rows,folder,own,counts):
    own=Address(addr_spec=own)
    if not own.username or not own.domain:
        raise ValueError('OWN_EMAIL required')
    pending=[]
    for row,title,peer,root,previous in rows:
        files,missing=preview.attachments(db,row,folder)
        if missing:
            counts['missing_attachments_deferred']+=1
            continue
        msg=preview.render(row,title,peer,own,root,previous,files,missing)
        counts['to_append']+=1
        counts['append_source_'+row['source']]+=1
        counts['append_direction_'+str(msg['X-Kleinanzeigen-Direction'])]+=1
        if row['source']=='dsgvo':
            counts['append_dsgvo_'+row['msg']['match_status']]+=1
        counts['append_attachment_references']+=len(files)
        pending.append((row,msg))
    return pending


def plan_id(folder,pending):
    keys=[(r['chat'],r['mid'].lower()) for r,_ in pending]
    return hashlib.sha256(json.dumps([folder,keys],ensure_ascii=False).encode()).hexdigest()


def search_header(server,header,value):
    # IMAP SEARCH HEADER is substring-based; any match causes a conservative skip.
    return bool(b' '.join(x for x in mail_scan.ok(server.uid('SEARCH',None,'HEADER',header,
                mail_scan.mailbox_name(value))) if isinstance(x,bytes)).strip())


def append_pending(server,folder,pending,counts):
    target=mail_scan.mailbox_name(folder)
    for row,msg in pending:
        if search_header(server,'Message-ID',str(msg['Message-ID'])):
            counts['skipped_recheck']+=1
            continue
        if row['source']=='api' and search_header(server,'X-Message-ID',row['mid']):
            counts['skipped_recheck']+=1
            continue
        mail_scan.ok(server.append(target,r'(\Seen)',row['dt'],msg.as_bytes()))
        counts['appended']+=1


def execute_sync(db_path,attachment_folder,result,*,apply=False,expected_plan=None,automatic=False):
    """One reconciliation cycle. The same lock protects manual and automatic append."""
    if automatic and (not apply or os.getenv('ENABLE_IMAP_SYNC')!='yes'):
        raise ValueError('Automatic IMAP writes not enabled')
    # Mandatory explicit folder setting, never default to INBOX.
    folder=os.environ['IMAP_FOLDER']
    if folder.casefold() in ('inbox','') or 'kleinanzeigen-test-' in folder.casefold():
        raise ValueError('Specify the production archive folder')
    host,user,password=(os.environ.get(k,'') for k in ('IMAP_HOST','IMAP_USER','IMAP_PASSWORD'))
    if not all((host,user,password)):
        raise ValueError('Incomplete IMAP settings')
    delay=max(3600,int(os.getenv('IMAP_RECEIVED_DELAY_SECONDS','86400')))
    max_auto=int(os.getenv('IMAP_MAX_AUTO_APPEND','50')) if automatic else None
    if automatic and not 1<=max_auto<=500:
        raise ValueError('Invalid automatic append limit')
    lock_path=Path(db_path).with_name('imap-sync.lock')
    with (lock_path.open('a') if apply else nullcontext()) as lock:
        if lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with imaplib.IMAP4_SSL(host,int(os.getenv('IMAP_PORT','993')),
                ssl_context=ssl.create_default_context(),timeout=60) as server:
            mail_scan.ok(server.login(user,password))
            found,minutes,scan=mailbox_snapshot(server,folder)
            result['mailbox']=scan
            with closing(ro(db_path)) as db:
                db.execute('BEGIN')
                candidates,counts=plan(db,found,minutes,datetime.now(timezone.utc),delay,folder,
                                       automatic=automatic)
                # Refuse a large automatic backlog before holding many attachments in memory.
                if automatic and len(candidates)>max_auto:
                    result['plan']=dict(counts)
                    result['automatic_candidates']=len(candidates)
                    result['apply_blocked']=True
                    result['block_reason']='automatic_batch_limit'
                    raise ValueError('Automatic batch limit exceeded; review manual dry-run')
                pending=build_messages(db,candidates,Path(attachment_folder),os.environ['OWN_EMAIL'],counts)
            result['plan']=dict(counts)
            result['plan_id']=plan_id(folder,pending)
            result['received_delay_seconds']=delay
            blocked=bool(scan['unrecognized_notification'] or scan['invalid_generated'])
            result['apply_blocked']=blocked
            if blocked:
                result['block_reason']='unrecognized_or_invalid_mail'
            if apply:
                if blocked or (not automatic and expected_plan!=result['plan_id']):
                    raise ValueError('Plan changed or unrecognized mail; run dry-run again')
                result['skipped_recheck']=0
                append_pending(server,folder,pending,result)


def automatic_sync(db_path='/data/archive.sqlite3',attachment_folder='/data/attachments'):
    """Print counts only, and propagate errors so the worker pauses IMAP writes."""
    import logging
    result={'mode':'automatic','appended':0}
    try:
        execute_sync(db_path,attachment_folder,result,apply=True,automatic=True)
    finally:
        logging.info('IMAP automatic result: %s',json.dumps(result,ensure_ascii=True))
    return result


def run(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',default='/data/archive.sqlite3')
    parser.add_argument('--attachments',default='/data/attachments')
    parser.add_argument('--dry-run',action='store_true',help='Read-only; default')
    parser.add_argument('--apply',action='store_true',help='Append only after reviewing a matching plan ID')
    parser.add_argument('--plan-id',help='Exact plan_id from dry-run')
    args=parser.parse_args(argv)
    if (args.apply and (args.dry_run or not args.plan_id)) or (args.plan_id and not args.apply):
        parser.error('--apply requires --plan-id from the dry-run')
    result={'mode':'apply' if args.apply else 'dry-run','appended':0}
    try:
        execute_sync(args.db,args.attachments,result,apply=args.apply,expected_plan=args.plan_id)
        print(json.dumps(result,indent=2))
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError,sqlite3.Error,imaplib.IMAP4.error) as error:
        result['error']=type(error).__name__
        print(json.dumps(result,indent=2),flush=True)
        parser.exit(1,'Sync stopped. No messages deleted or sent. Run dry-run again before applying.\n')
    return 0
