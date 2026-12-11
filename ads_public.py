"""Public listing subscriptions. No user login and no remote mutations."""
from contextlib import closing
from html.parser import HTMLParser
import logging
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit, parse_qs, urlencode
from urllib.request import Request, build_opener
from urllib.error import HTTPError

import ads_archive
import ads_actions

ROOT=ads_archive.ROOT/'public'
HOSTS={'www.kleinanzeigen.de','kleinanzeigen.de'}
MAX_SOURCES=100
MAX_PAGES=20
MAX_ADS=500


def numeric(value):
    value=str(value)
    if not re.fullmatch(r'[0-9]{1,20}',value) or int(value)==0:
        raise ValueError('Invalid ID')
    return value


def source_from_url(url):
    """Only parse known public URLs; never fetch arbitrary input URLs."""
    p=urlsplit(url.strip())
    if p.scheme!='https' or p.hostname not in HOSTS or p.username or p.password or p.port not in (None,443):
        raise ValueError('Expected Kleinanzeigen HTTPS link')
    if p.path=='/s-bestandsliste.html':
        ids=parse_qs(p.query).get('userId',[])
        if len(ids)==1:return 'seller',numeric(ids[0])
    match=re.fullmatch(r'/s-anzeige/[^/]+/([0-9]+)-[0-9]+-[0-9]+/?',p.path)
    if match:return 'ad',numeric(match[1])
    raise ValueError('Unsupported Kleinanzeigen link')


def add_source(db,url,label):
    kind,source=source_from_url(url)
    label=label.strip()
    if len(label)>80:raise ValueError('Label too long')
    with db:
        db.execute('BEGIN IMMEDIATE')
        existing=db.execute('SELECT 1 FROM public_sources WHERE kind=? AND source=?',(kind,source)).fetchone()
        if not existing and db.execute('SELECT count(*) FROM public_sources').fetchone()[0]>=MAX_SOURCES:
            raise ValueError('Source limit reached')
        db.execute("""INSERT INTO public_sources(kind,source,label,next_scan,last_scan,status) VALUES (?,?,?,0,0,'pending')
            ON CONFLICT(kind,source) DO UPDATE SET label=CASE WHEN excluded.label<>'' THEN excluded.label ELSE public_sources.label END,
            next_scan=min(public_sources.next_scan, max(public_sources.last_scan+60,?))""",
            (kind,source,label,time.time()))
    return kind,source


def queue_refresh(db,ids,now=None):
    """Deduplicate one-shot refreshes, keep subscriptions unchanged."""
    now=time.time() if now is None else now
    ids={numeric(aid) for aid in ids}
    with db:
        db.execute('BEGIN IMMEDIATE')
        for aid in ids:
            db.execute("""INSERT INTO public_refresh VALUES (?,?,0,'queued')
                ON CONFLICT(ad_id) DO UPDATE SET due=max(public_refresh.last_scan+60,excluded.due),
                status='queued' WHERE public_refresh.status NOT IN ('queued','running')""",(aid,now))
    return len(ids)


def refresh_sources(db,now=None):
    now=time.time() if now is None else now
    with db:
        db.execute("""UPDATE public_sources SET next_scan=min(next_scan,max(last_scan+60,?))
            WHERE status<>'running'""",(now,))



def queue_delete(db,request_id,kind,source):
    source=numeric(source)
    if kind not in ('ad','seller') or not re.fullmatch('[a-f0-9]{64}',request_id):
        raise ValueError('Invalid deletion')
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM public_deletions WHERE kind=? AND source=? AND status IN ('queued','running')",(kind,source)).fetchone():
            return False
        return bool(db.execute("""INSERT OR IGNORE INTO public_deletions(id,kind,source,requested,status)
            VALUES (?,?,?,?,'queued')""",(request_id,kind,source,time.time())).rowcount)


def deletion_jobs(db):
    return {(r['kind'],r['source']):r['status'] for r in db.execute(
        'SELECT kind,source,status FROM public_deletions ORDER BY requested,id')}


def process_deletion(queue,root):
    """Only the public worker deletes local data, serially with public scans."""
    with queue:
        queue.execute('BEGIN IMMEDIATE')
        row=queue.execute("SELECT * FROM public_deletions WHERE status='queued' ORDER BY requested,id LIMIT 1").fetchone()
        if row is None:return False
        queue.execute("UPDATE public_deletions SET status='running' WHERE id=?",(row['id'],))
    status='error'
    try:
        kind,source=row['kind'],numeric(row['source'])
        if kind not in ('seller','ad'):raise ValueError('Invalid deletion kind')
        if kind=='ad' and (root/'ads.sqlite3').exists():
            with closing(connect_archive(root)) as db:
                # Persist candidates before deleting rows so interrupted cleanup
                # can resume without forgetting unreferenced image files.
                candidates=set(json.loads(row['images']))
                candidates.update(r[0] for r in db.execute(
                    'SELECT DISTINCT hash FROM ad_images WHERE ad_id=? AND hash IS NOT NULL',(source,)))
                candidates={h for h in candidates if isinstance(h,str) and re.fullmatch('[a-f0-9]{64}',h)}
                with queue:queue.execute('UPDATE public_deletions SET images=? WHERE id=?',(json.dumps(sorted(candidates)),row['id']))
                with db:
                    for table,column in (('ad_images','ad_id'),('ad_versions','ad_id'),('public_sellers','ad_id'),('ads','id')):
                        db.execute(f'DELETE FROM {table} WHERE {column}=?',(source,))
                for key in candidates:
                    if not db.execute('SELECT 1 FROM ad_images WHERE hash=? LIMIT 1',(key,)).fetchone():
                        (root/'images'/key).unlink(missing_ok=True)
        with queue:
            queue.execute('DELETE FROM public_sources WHERE kind=? AND source=?',(kind,source))
            if kind=='ad':queue.execute('DELETE FROM public_refresh WHERE ad_id=?',(source,))
            queue.execute("UPDATE public_deletions SET status='ok',images='[]' WHERE id=?",(row['id'],))
        status='ok'
        logging.info('Local public archive deletion completed (%s)',kind)
    except Exception as e:
        logging.warning('Local public archive deletion failed (%s)',type(e).__name__)
        with queue:queue.execute("UPDATE public_deletions SET status=? WHERE id=?",(status,row['id']))
    return True



class SellerPage(HTMLParser):
    """Accept only listing cards in the named result list and a matching profile."""
    def __init__(self,uid):
        super().__init__(convert_charrefs=True)
        self.uid=uid
        self.profile=False
        self.result_list=False
        self.list_depth=0
        self.ids=set()
        self.pages=set()
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if a.get('data-followed-user')==self.uid:self.profile=True
        if tag=='ul':
            if a.get('id')=='page-searchresults-adtable':
                self.result_list=True
                self.list_depth=1
            elif self.list_depth:self.list_depth+=1
        if self.list_depth and tag=='article' and 'aditem' in (a.get('class') or '').split():
            self.ids.add(numeric(a.get('data-adid','')))
        if tag=='a' and 'pagination-page' in (a.get('class') or '').split():
            p=urlsplit(a.get('href') or '')
            q=parse_qs(p.query)
            if p.path=='/s-bestandsliste.html' and q.get('userId')==[self.uid] and len(q.get('pageNum',[]))==1:
                self.pages.add(int(numeric(q['pageNum'][0])))
    def handle_endtag(self,tag):
        if tag=='ul' and self.list_depth:self.list_depth-=1


def fetch_profile(uid,page):
    params={'userId':numeric(uid)}
    if page>1:params['pageNum']=page
    url='https://www.kleinanzeigen.de/s-bestandsliste.html?'+urlencode(params)
    opener=build_opener(ads_archive.NoRedirect())
    with opener.open(Request(url,headers={'User-Agent':'Kleinanzeigen-Archive/1.0','Accept':'text/html'}),timeout=25) as resp:
        if resp.headers.get_content_type()!='text/html':raise ValueError('Expected profile HTML')
        raw=resp.read(4*1024*1024+1)
        if len(raw)>4*1024*1024:raise ValueError('Profile too large')
        return raw.decode(resp.headers.get_content_charset() or 'utf-8',errors='replace')


def seller_inventory(uid,fetch=None):
    if fetch is None:fetch=fetch_profile
    pages={1}
    visited=set()
    result=set()
    while pages-visited:
        page=min(pages-visited)
        if page>MAX_PAGES or len(visited)>=MAX_PAGES:raise ValueError('Profile page limit')
        parser=SellerPage(uid)
        parser.feed(fetch(uid,page))
        parser.close()
        if not parser.profile or not parser.result_list:raise ValueError('Unrecognized public profile')
        if result & parser.ids:raise ValueError('Profile inventory changed during scan')
        result.update(parser.ids)
        if len(result)>MAX_ADS:raise ValueError('Profile listing limit')
        visited.add(page); pages.update(parser.pages)
        if pages-visited:time.sleep(1)
    return result


def detail(api,aid):
    data=api._fetch_ad_json(numeric(aid))
    if data is None:return None
    raw=ads_archive.unwrap(data,ads_archive.AD_NS)
    if ads_archive.id_field(raw.get('id'))!=aid:raise ValueError('Unexpected public ad ID')
    return raw


def seller_id(raw):
    return numeric(ads_archive.value(raw.get('user-id')))


def save_public(db,root,api,aid,raw):
    uid=seller_id(raw)
    listing=api._parse_ad(raw).to_dict()
    listing['seller_id']=uid
    # Prefer the largest advertised version and retain original response.
    pics=(raw.get('pictures') or {}).get('picture') or []
    if isinstance(pics,dict):pics=[pics]
    urls=[]
    for pic in pics:
        links=pic.get('link') or []
        if isinstance(links,dict):links=[links]
        ranked=sorted((x for x in links if x.get('href')),key=lambda x:{'XXL':0,'large':1,'L':2,'teaser':3}.get(x.get('rel'),4))
        if ranked:urls.append(ranked[0]['href'])
    if urls:listing['images']=urls
    saved,pending=ads_archive.save_listing(db,aid,raw,listing,root/'images',ads_archive.stamp())
    with db:db.execute('INSERT OR REPLACE INTO public_sellers VALUES (?,?)',(aid,uid))
    return saved,pending


def connect_archive(root):
    db=ads_archive.connect(root)
    with db:db.execute('CREATE TABLE IF NOT EXISTS public_sellers(ad_id TEXT PRIMARY KEY,seller_id TEXT NOT NULL)')
    return db


def scan_source(db,root,api,kind,source,own_ids=(),owner=None):
    source=numeric(source)
    partial=False
    if kind=='seller':
        known={r[0] for r in db.execute('SELECT s.ad_id FROM public_sellers s JOIN ads a ON a.id=s.ad_id WHERE s.seller_id=? AND a.present=1',(source,))}
        try:
            discovered=seller_inventory(source)
        except (OSError,ValueError) as e:
            if isinstance(e,HTTPError):
                logging.warning('Public seller page unavailable (HTTP %d)',e.code)
            else:
                logging.warning('Public seller page unavailable (%s)',type(e).__name__)
            # Public API fallback: other ads for a known, currently public ad.
            # This endpoint is not proven complete, so report partial results.
            seeds=db.execute('SELECT a.id FROM ads a JOIN public_sellers s ON a.id=s.ad_id WHERE s.seller_id=? AND a.present=1 ORDER BY a.last_seen DESC LIMIT 1',(source,)).fetchone()
            if not seeds:raise
            seed=numeric(seeds[0])
            data=api._get(f'https://api.kleinanzeigen.de/api/ads/seller-other-ads/{seed}.json').json()
            block=ads_archive.unwrap(data,ads_archive.ADS_NS)
            items=block.get('ad',[])
            if isinstance(items,dict):items=[items]
            if not isinstance(items,list):raise ValueError('Unexpected public seller results')
            discovered={ads_archive.id_field(item.get('id')) for item in items}
            partial=True
        ids=discovered|known
    elif kind=='ad':ids={source}
    else:raise ValueError('Unknown source kind')
    if len(ids)>MAX_ADS:raise ValueError('Listing limit')
    saved=pending=archived=missing=0
    for aid in sorted(ids):
        if aid in own_ids:continue
        raw=detail(api,aid)
        if raw is None:
            # Only a direct 404 marks a known ad unavailable, never a partial list.
            with db:db.execute('UPDATE ads SET present=0 WHERE id=?',(aid,))
            missing+=1
            continue
        uid=seller_id(raw)
        if kind=='seller' and uid!=source:raise ValueError('Listing seller mismatch')
        if owner and uid==owner:continue
        a,b=save_public(db,root,api,aid,raw)
        saved+=a;pending+=b;archived+=1
    return {'archived':archived,'unavailable':missing,'images_saved':saved,'images_pending':pending,'partial':partial}


def process_one(actions_root=ads_actions.ROOT,root=ROOT,api=None):
    """Scan at most one due public source per idle worker iteration."""
    import sqlite3
    root=Path(root)
    now=time.time()
    interval=max(3600,int(os.getenv('ADS_PUBLIC_SCAN_SECONDS','21600')))
    with closing(ads_actions.connect(actions_root)) as queue:
        if process_deletion(queue,root):return True
        with queue:
            queue.execute('BEGIN IMMEDIATE')
            manual=queue.execute("SELECT * FROM public_refresh WHERE status='queued' AND due<=? ORDER BY due,ad_id LIMIT 1",(now,)).fetchone()
            if manual:
                queue.execute("UPDATE public_refresh SET last_scan=?,status='running' WHERE ad_id=?",(now,manual['ad_id']))
                kind,source='ad',manual['ad_id']
            else:
                row=queue.execute('SELECT * FROM public_sources WHERE next_scan<=? ORDER BY next_scan,kind,source LIMIT 1',(now,)).fetchone()
                if row is None:return False
                kind,source=row['kind'],row['source']
                queue.execute("UPDATE public_sources SET next_scan=?,last_scan=?,status='running' WHERE kind=? AND source=?",(now+interval,now,kind,source))
        status='error'
        try:
            own_ids=set();owner=None
            own=root.parent/'ads.sqlite3'
            if own.exists():
                with closing(sqlite3.connect(own.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                    own_ids={r[0] for r in db.execute('SELECT id FROM ads')}
                    rec=db.execute("SELECT value FROM state WHERE key='owner'").fetchone()
                    owner=rec[0] if rec else None
            if api is None:
                from kleinanzeigen_api import KleinanzeigenAPI
                api=KleinanzeigenAPI(max_retries=1)
            with closing(connect_archive(root)) as db:
                if manual and not db.execute('SELECT 1 FROM ads WHERE id=?',(source,)).fetchone():
                    raise ValueError('Unknown archived public ad')
                result=scan_source(db,root,api,kind,source,own_ids,owner)
                with db:db.execute("INSERT OR REPLACE INTO state VALUES ('last_scan',?)",(str(time.time()),))
            status='partial' if result['partial'] else ('unavailable' if kind=='ad' and result['unavailable'] else 'ok')
            logging.info('Public ad scan result: %s',ads_archive.encode(result))
        except Exception as e:
            logging.warning('Public ad scan failed (%s); existing data retained',type(e).__name__)
        finally:
            with queue:
                if manual:queue.execute('UPDATE public_refresh SET status=? WHERE ad_id=?',(status,source))
                else:queue.execute('UPDATE public_sources SET status=? WHERE kind=? AND source=?',(status,kind,source))
        return True
