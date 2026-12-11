"""Small, opt-in queue for explicitly confirmed single-ad renewal requests."""
from contextlib import closing
import logging
from pathlib import Path
import re
import sqlite3
import time

import ads_archive

ROOT=Path('/data/ads-actions')
TTL=900
COOLDOWN=86400


def connect(root,create=False):
    root=Path(root)
    if create:
        root.mkdir(parents=True,exist_ok=True)
    path=root/'actions.sqlite3'
    if path.is_symlink(): raise ValueError('Invalid actions database')
    db=sqlite3.connect(path.resolve().as_uri()+('?mode=rwc' if create else '?mode=rw'),uri=True,timeout=5)
    db.row_factory=sqlite3.Row
    if create:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS renewals (
                id TEXT PRIMARY KEY, ad_id TEXT NOT NULL, version TEXT NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL, updated REAL NOT NULL,
                status TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS public_sources (
                kind TEXT NOT NULL, source TEXT NOT NULL, label TEXT NOT NULL,
                next_scan REAL NOT NULL, last_scan REAL NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY(kind,source))""")
            db.execute("""CREATE TABLE IF NOT EXISTS public_refresh (
                ad_id TEXT PRIMARY KEY, due REAL NOT NULL, last_scan REAL NOT NULL,
                status TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS public_deletions (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, source TEXT NOT NULL,
                requested REAL NOT NULL, status TEXT NOT NULL,
                images TEXT NOT NULL DEFAULT '[]')""")
            db.execute("UPDATE public_deletions SET status='queued' WHERE status='running'")
            db.execute("UPDATE public_refresh SET status='queued' WHERE status='running'")
            db.execute("UPDATE public_sources SET status='error' WHERE status='running'")
            # An interrupted POST may already have reached the remote service.
            db.execute("UPDATE renewals SET status='uncertain',updated=? WHERE status='running'",(time.time(),))
    return db


def last(db,aid):
    return db.execute('SELECT * FROM renewals WHERE ad_id=? ORDER BY created DESC LIMIT 1',(aid,)).fetchone()


def expire(db,now):
    db.execute("UPDATE renewals SET status='expired',updated=? WHERE status='queued' AND expires<?",(now,now))


def blocked(row,now):
    return row and (row['status'] in ('queued','running') or
        row['status'] in ('success','uncertain') and now-row['updated']<COOLDOWN)


def enqueue(db,request_id,aid,version,expires):
    now=time.time()
    if not (re.fullmatch(r'[0-9a-f]{64}',request_id) and re.fullmatch(r'[0-9]+',aid)
            and re.fullmatch(r'[0-9a-f]{64}',version) and now<expires<=now+TTL):
        raise ValueError('Invalid renewal request')
    with db:
        db.execute('BEGIN IMMEDIATE')
        expire(db,now)
        if db.execute('SELECT 1 FROM renewals WHERE id=?',(request_id,)).fetchone():
            return False
        if blocked(last(db,aid),now):
            return False
        db.execute('INSERT INTO renewals VALUES (?,?,?,?,?,?,?)',
                   (request_id,aid,version,now,expires,now,'queued'))
        return True


def process_one(root=ROOT,archive_root=ads_archive.ROOT,api=None):
    """Claim once before network I/O; never retry a potentially submitted POST."""
    with closing(connect(root)) as db:
        now=time.time()
        with db:
            db.execute('BEGIN IMMEDIATE')
            expire(db,now)
            row=db.execute("SELECT * FROM renewals WHERE status='queued' ORDER BY created LIMIT 1").fetchone()
            if row is None:return False
            db.execute("UPDATE renewals SET status='running',updated=? WHERE id=?",(now,row['id']))
        status='failed'
        try:
            aid=ads_archive.id_field(row['ad_id'])
            # Check archive/version/owner before using a live account.
            with closing(sqlite3.connect((Path(archive_root)/'ads.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as archive:
                entry=archive.execute('SELECT present,latest FROM ads WHERE id=?',(aid,)).fetchone()
                owner=archive.execute("SELECT value FROM state WHERE key='owner'").fetchone()
            if not entry or not entry[0] or entry[1]!=row['version'] or not owner:
                raise ValueError('Listing no longer current')
            if api is None:
                from kleinanzeigen_api import KleinanzeigenAPI,Authenticator
                auth=Authenticator()
                if not auth.logged_in: raise RuntimeError('Login required')
                api=KleinanzeigenAPI(authenticator=auth,max_retries=1)
            uid=ads_archive.id_field(api.user_id)
            if uid!=owner[0]:raise ValueError('Archive owner mismatch')
            ads_archive.own_detail(api,uid,aid)
            if time.time()>row['expires']:raise ValueError('Confirmation expired')
            # Upstream retries POST on temporary errors by default. Disable those.
            api.max_retries=1
            status='uncertain'
            api.extend_ad(aid)
            status='success'
            logging.info('Manual ad renewal accepted for ad %s',aid)
        except Exception as e:
            logging.warning('Manual ad renewal %s (%s); no automatic retry',status,type(e).__name__)
        finally:
            with db:
                db.execute('UPDATE renewals SET status=?,updated=? WHERE id=?',(status,time.time(),row['id']))
        if status=='success':
            try: ads_archive.backup(Path(archive_root),api,force=True)
            except Exception as e:
                logging.warning('Renewal accepted; archive refresh failed (%s)',type(e).__name__)
        return True
