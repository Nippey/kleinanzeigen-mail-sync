"""Read-only backup of the authenticated user's own Kleinanzeigen listings."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError

ROOT=Path('/data/ads')
ADS_NS='{http://www.ebayclassifiedsgroup.com/schema/ad/v1}ads'
AD_NS='{http://www.ebayclassifiedsgroup.com/schema/ad/v1}ad'
IMAGE_HOSTS={'img.kleinanzeigen.de','img.ebay-kleinanzeigen.de','i.ebayimg.com','images.kleinanzeigen.de'}
MAX_IMAGE=20*1024*1024


def stamp():
    return datetime.now(timezone.utc).isoformat()


def encode(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def value(obj):
    return obj.get('value') if isinstance(obj,dict) else obj


def id_field(obj):
    result=str(value(obj) or '')
    if not re.fullmatch(r'[0-9]+',result):
        raise ValueError('Invalid numeric identifier')
    return result


def connect(root):
    root.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(root/'ads.sqlite3',timeout=30)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS ads (
            id TEXT PRIMARY KEY, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
            present INTEGER NOT NULL, latest TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS ad_versions (
            ad_id TEXT NOT NULL, hash TEXT NOT NULL, first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL, metadata TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(ad_id,hash));
        CREATE TABLE IF NOT EXISTS ad_images (
            ad_id TEXT NOT NULL, version TEXT NOT NULL, position INTEGER NOT NULL,
            url TEXT NOT NULL, hash TEXT, mime TEXT,
            PRIMARY KEY(ad_id,version,position));
        CREATE INDEX IF NOT EXISTS images_url ON ad_images(url);
        CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY,value TEXT NOT NULL);
    """)
    return db


def unwrap(data,namespace):
    if not isinstance(data,dict):
        raise ValueError('Unexpected listing response')
    obj=data.get(namespace,data)
    if not isinstance(obj,dict):
        raise ValueError('Unexpected listing wrapper')
    result=value(obj) if 'value' in obj else obj
    if not isinstance(result,dict):
        raise ValueError('Unexpected listing object')
    return result


def inventory(api,uid):
    # Inspect the original paging metadata rather than guessing that page one is all.
    from kleinanzeigen_api.client import ADS_FIELD_SELECTOR
    base=f'https://api.kleinanzeigen.de/api/users/{uid}/ads.json'
    seen={}
    expected=None
    for page in range(100):
        data=api._request('GET',base,params={'_in':ADS_FIELD_SELECTOR,'page':page,'size':25},authed=True).json()
        block=unwrap(data,ADS_NS)
        raw_total=value(block.get('paging',{}).get('numFound'))
        if raw_total is None or not str(raw_total).isdigit():
            raise ValueError('Missing paging total')
        total=int(raw_total)
        if expected is None:
            expected=total
        if total!=expected:
            raise ValueError('Inventory changed during paging')
        ads=block.get('ad',[])
        if isinstance(ads,dict):
            ads=[ads]
        if not isinstance(ads,list):
            raise ValueError('Unexpected page')
        for ad in ads:
            aid=id_field(ad.get('id'))
            if aid in seen:
                raise ValueError('Duplicate listing in inventory')
            seen[aid]=ad
        if len(seen)==total:
            return seen
        if not ads or len(seen)>total:
            raise ValueError('Incomplete inventory')
    raise ValueError('Inventory page limit reached')


def own_detail(api,uid,aid):
    data=api._request('GET',f'https://api.kleinanzeigen.de/api/users/{uid}/ads/{aid}.json',authed=True).json()
    raw=unwrap(data,AD_NS)
    if id_field(raw.get('id'))!=aid:
        raise ValueError('Unexpected listing ID')
    owner=value(raw.get('user-id'))
    if owner is not None and str(owner)!=uid:
        raise ValueError('Unexpected listing owner')
    return raw


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def image_type(data):
    if data.startswith(b'\xff\xd8\xff'): return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'): return 'image/png'
    if data.startswith((b'GIF87a',b'GIF89a')): return 'image/gif'
    if data[:4]==b'RIFF' and data[8:12]==b'WEBP': return 'image/webp'
    raise ValueError('Unsupported image bytes')


def get_image(url,folder):
    p=urlsplit(url)
    if (p.scheme!='https' or p.hostname not in IMAGE_HOSTS or p.username is not None
            or p.password is not None or p.port not in (None,443)):
        raise ValueError('Unsupported image URL')
    folder.mkdir(parents=True,exist_ok=True)
    opener=build_opener(NoRedirect())
    # Public CDN only; no auth token, cookies, or redirects.
    with opener.open(Request(url,headers={'Accept':'image/*','User-Agent':'Kleinanzeigen-Archive/1.0'}),timeout=30) as resp:
        length=resp.headers.get('Content-Length')
        if length is not None and int(length)>MAX_IMAGE:
            raise ValueError('Image too large')
        data=resp.read(MAX_IMAGE+1)
        if not data or len(data)>MAX_IMAGE or (length is not None and len(data)!=int(length)):
            raise ValueError('Incomplete or oversized image')
    mime=image_type(data)
    key=hashlib.sha256(data).hexdigest()
    dest=folder/key
    if not dest.is_file() or hashlib.sha256(dest.read_bytes()).hexdigest()!=key:
        with tempfile.NamedTemporaryFile(dir=folder,delete=False) as temp:
            path=Path(temp.name)
            try:
                temp.write(data); temp.flush()
                path.replace(dest)
            finally:
                path.unlink(missing_ok=True)
    return key,mime


def save_listing(db,aid,raw,listing,folder,now,fetch=get_image):
    """Make metadata durable before downloading images; retain every distinct version."""
    meta=dict(listing)
    meta['status']=value(raw.get('ad-status')) or ''
    meta['expires']=value(raw.get('end-date-time')) or value(raw.get('expiration-date-time')) or ''
    key=hashlib.sha256(encode(raw).encode()).hexdigest()
    with db:
        db.execute("""INSERT INTO ads VALUES (?,?,?,1,?) ON CONFLICT(id) DO UPDATE SET
                   last_seen=excluded.last_seen,present=1,latest=excluded.latest""",(aid,now,now,key))
        db.execute("""INSERT INTO ad_versions VALUES (?,?,?,?,?,?) ON CONFLICT(ad_id,hash)
                   DO UPDATE SET last_seen=excluded.last_seen""",(aid,key,now,now,encode(meta),encode(raw)))
    saved=pending=0
    urls=meta.get('images') or []
    # Record all references first, even if a download is interrupted.
    with db:
        for pos,url in enumerate(urls):
            if not isinstance(url,str):
                raise ValueError('Invalid image reference')
            db.execute('INSERT OR IGNORE INTO ad_images VALUES (?,?,?,?,NULL,NULL)',(aid,key,pos,url))
    for pos,url in enumerate(urls):
        if not isinstance(url,str):
            raise ValueError('Invalid image reference')
        old=db.execute("""SELECT hash,mime FROM ad_images WHERE url=? AND hash IS NOT NULL
                          ORDER BY rowid DESC LIMIT 1""",(url,)).fetchone()
        h=mime=None
        if old and re.fullmatch('[a-f0-9]{64}',old[0]) and (folder/old[0]).is_file():
            h,mime=old
        else:
            try:
                h,mime=fetch(url,folder)
            except HTTPError as e:
                logging.warning('Ad image not saved (HTTP %d)',e.code)
                if e.code==429:
                    raise
            except (OSError,ValueError) as e:
                logging.warning('Ad image not saved (%s)',type(e).__name__)
        with db:
            db.execute("""INSERT INTO ad_images VALUES (?,?,?,?,?,?) ON CONFLICT(ad_id,version,position)
                       DO UPDATE SET hash=excluded.hash,mime=excluded.mime""",(aid,key,pos,url,h,mime))
        saved+=int(bool(h)); pending+=int(not h)
    return saved,pending


def scan_due(db,now=None):
    """Earliest next own-ad scan, including the pending-image retry rule."""
    now=time.time() if now is None else now
    prior=db.execute("SELECT value FROM state WHERE key='last_scan'").fetchone()
    seconds=max(3600,int(os.getenv('ADS_SCAN_SECONDS','21600')))
    pending=db.execute('SELECT 1 FROM ad_images i JOIN ads a ON a.id=i.ad_id AND a.latest=i.version WHERE a.present=1 AND i.hash IS NULL LIMIT 1').fetchone()
    if pending:seconds=min(seconds,3600)
    if not prior or float(prior[0])>now:return now
    return float(prior[0])+seconds


def write_sync_status(root,phase,next_cycle,interval,own_enabled,public_enabled,imap_enabled):
    """Publish scheduling information only; failure must not stop backups."""
    import math
    root=Path(root)
    try:
        root.mkdir(parents=True,exist_ok=True)
        now=time.time()
        own_next=None
        if own_enabled and next_cycle is not None:
            due=now
            if (root/'ads.sqlite3').exists():
                with closing(sqlite3.connect((root/'ads.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
                    due=scan_due(db,now)
            # The worker checks own ads once per normal cycle. Actual execution
            # can be later because message and other jobs take time.
            own_next=next_cycle+max(0,math.ceil((due-next_cycle)/interval))*interval
        data={'phase':phase,'updated':now,'next_cycle':next_cycle,
              'own_enabled':own_enabled,'own_next':own_next,
              'public_enabled':public_enabled,'imap_enabled':imap_enabled}
        with tempfile.NamedTemporaryFile(dir=root,delete=False) as temp:
            path=Path(temp.name)
            try:
                temp.write(encode(data).encode());temp.flush()
                path.replace(root/'sync-status.json')
            finally:path.unlink(missing_ok=True)
    except (OSError,ValueError,sqlite3.Error):
        logging.warning('Cannot publish worker scheduling status')



def backup(root=ROOT,api=None,force=False):
    import fcntl
    root=Path(root)
    root.mkdir(parents=True,exist_ok=True)
    with (root/'scan.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with closing(connect(root)) as db:
            now=time.time()
            if not force and now<scan_due(db,now):
                return {'skipped':True}
            if api is None:
                from kleinanzeigen_api import KleinanzeigenAPI,Authenticator
                auth=Authenticator()
                if not auth.logged_in: raise RuntimeError('Login required')
                api=KleinanzeigenAPI(authenticator=auth)
            uid=id_field(api.user_id)
            owner=db.execute("SELECT value FROM state WHERE key='owner'").fetchone()
            if owner and owner[0]!=uid:
                raise ValueError('Archive belongs to a different account')
            with db:
                db.execute("INSERT OR IGNORE INTO state VALUES ('owner',?)",(uid,))
            items=inventory(api,uid)
            now=stamp()
            saved=pending=0
            for aid in items:
                raw=own_detail(api,uid,aid)
                # Retain list-only fields (e.g. current status) separately,
                # while the original detail wins for fields it contains.
                merged={**items[aid],**raw}
                listing=api._parse_ad(merged).to_dict()
                # Prefer the highest available image size rather than a thumbnail.
                pics=(merged.get('pictures') or {}).get('picture') or []
                if isinstance(pics,dict): pics=[pics]
                urls=[]
                for pic in pics:
                    links=pic.get('link') or []
                    if isinstance(links,dict): links=[links]
                    ranked=sorted((ln for ln in links if ln.get('href')),key=lambda ln:
                                  {'XXL':0,'large':1,'L':2,'teaser':3}.get(ln.get('rel'),4))
                    if ranked: urls.append(ranked[0]['href'])
                if urls: listing['images']=urls
                a,b=save_listing(db,aid,merged,listing,root/'images',now)
                saved+=a; pending+=b
            # Only a complete successful scan can mark previously seen ads absent.
            with db:
                db.execute('UPDATE ads SET present=0 WHERE last_seen<>?',(now,))
                db.execute("INSERT OR REPLACE INTO state VALUES ('last_scan',?)",(str(time.time()),))
            total,versions=db.execute('SELECT (SELECT count(*) FROM ads),(SELECT count(*) FROM ad_versions)').fetchone()
            result={'present':len(items),'archived':total,'versions':versions,'image_refs_saved':saved,'image_refs_pending':pending}
            logging.info('Ad archive result: %s',encode(result))
            return result


def run(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',default=str(ROOT))
    args=parser.parse_args(argv)
    if os.getenv('ENABLE_LIVE_API')!='yes':
        parser.error('ENABLE_LIVE_API=yes required')
    try:
        print(encode(backup(Path(args.root),force=True)))
    except Exception as e:
        logging.error('Ad archive failed (%s); no remote changes',type(e).__name__)
        return 1
    return 0
