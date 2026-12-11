"""Private listing archive browser; no access to account credentials."""
import base64
from contextlib import closing
from datetime import datetime,timezone
from zoneinfo import ZoneInfo,ZoneInfoNotFoundError
from html import escape,unescape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import hmac
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import secrets
import time

import ads_actions
import ads_public
from urllib.parse import urlsplit,parse_qs,urlencode

STYLE="""
:root{color-scheme:light dark;font:16px system-ui;--accent:#27834e}
body{max-width:1150px;margin:auto;padding:20px;line-height:1.55}
header{display:flex;align-items:center;justify-content:space-between;gap:12px;border-bottom:1px solid #8885;margin-bottom:20px}
h1,h2,h3{line-height:1.25}a{color:inherit;text-decoration:none}a.link{text-decoration:underline}.delete-link{display:inline-block;font-size:.85rem;padding:6px 10px;border:1px solid #b66;border-radius:8px}.delete-link:hover{background:#b662}
small,.muted{opacity:.72}input,select,button{font:inherit;padding:9px;border:1px solid #8888;border-radius:8px;background:Canvas;color:CanvasText}
button{background:var(--accent);color:white;cursor:pointer}form{display:flex;gap:8px;flex-wrap:wrap;margin:20px 0}
input{flex:1;min-width:140px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:16px}
.card{border:1px solid #8885;border-radius:12px;overflow:hidden;padding:0;display:block;background:Canvas}
.card:hover{border-color:var(--accent)}.card>a{display:block}.card img,.placeholder{width:100%;height:174px;object-fit:contain;background:#8881;display:grid;place-items:center}
.pad{padding:14px}.badge{display:inline-block;font-size:12px;border:1px solid #8887;border-radius:16px;padding:2px 8px;margin-right:5px}
.present{color:var(--accent)}.price{font-weight:700;font-size:1.2em}.gallery{display:grid;grid-template-columns:repeat(auto-fill,minmax(145px,1fr));gap:10px}
.gallery img{width:100%;height:170px;object-fit:contain;border:1px solid #8885;border-radius:8px}
.description{white-space:pre-wrap;overflow-wrap:anywhere;border:1px solid #8884;border-radius:10px;padding:16px}
dl{display:grid;grid-template-columns:minmax(90px,1fr) 2fr;gap:8px;overflow-wrap:anywhere}dt{opacity:.7}dd{margin:0}
.tabs{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:24px}.tabs a{padding:10px 14px;border:1px solid #8886;border-radius:8px}.tabs a[aria-current="page"]{background:var(--accent);color:white}.refresh{margin:8px 0}.refresh button{font-size:.85rem;padding:6px 10px}.schedule{border:1px solid #8885;border-radius:10px;padding:12px;margin:12px 0}.sources{border:1px solid #8885;border-radius:10px;padding:14px;margin-bottom:20px}.actions{display:flex;gap:12px;flex-wrap:wrap}.item{margin-top:12px}.versions{display:flex;gap:8px;flex-wrap:wrap}
@media(max-width:480px){body{padding:12px}header{align-items:flex-start}h1{font-size:1.45rem}.grid{grid-template-columns:1fr}}
"""


def esc(x):
    return escape(str(x if x is not None else ''),quote=True)


class DescriptionText(HTMLParser):
    """Render only text, preserving common HTML paragraphs and list breaks."""
    blocks={'p','div','section','article','h1','h2','h3','h4','h5','h6','blockquote','ul','ol','table','tr','hr'}
    hidden={'script','style','template','iframe','object','svg'}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts=[]
        self.skip=[]
    def newline(self):
        if self.parts and not self.parts[-1].endswith('\n'):self.parts.append('\n')
    def handle_starttag(self,tag,attrs):
        if tag in self.hidden:self.skip.append(tag)
        if self.skip:return
        if tag=='br':self.parts.append('\n')
        elif tag in self.blocks:self.newline()
        elif tag=='li':self.newline();self.parts.append('• ')
    def handle_endtag(self,tag):
        if self.skip:
            if tag==self.skip[-1]:self.skip.pop()
            return
        if tag in self.blocks or tag=='li':self.newline()
    def handle_data(self,data):
        if not self.skip:self.parts.append(data)


def description_text(value):
    text=str(value or '')
    # Plain descriptions may include literal angle brackets: only parse when
    # actual markup is indicated. Never insert remote HTML into the DOM.
    tags=r'</?(?:br|p|div|span|b|strong|i|em|u|ul|ol|li|a|html|body|h[1-6]|script|style|template|iframe|object|svg|table|blockquote|font|hr|img)(?=[\s/>])'
    if not re.search(tags,text,re.I):
        text=unescape(text)
        if not re.search(tags,text,re.I):return text
    parser=DescriptionText()
    parser.feed(text)
    parser.close()
    return ''.join(parser.parts).strip()


def page(title,body,public=False):
    return ('<!doctype html><html lang="de"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)} – Anzeigenarchiv</title><style>{STYLE}</style></head>'
            '<body><header><a href="/"><h1>Anzeigenarchiv</h1></a><small>Lokal · Anzeigenarchiv</small></header>'
            '<nav class="tabs" aria-label="Anzeigenbereiche">'
            f'<a href="/"{" aria-current=page" if not public else ""}>Eigene Anzeigen</a>'
            f'<a href="/public"{" aria-current=page" if public else ""}>Fremde Anzeigen</a></nav>'
            f'<main>{body}</main></body></html>').encode()


def price(meta):
    p=meta.get('price')
    t=meta.get('price_type','')
    if t in ('FREE','GIVE_AWAY'): return 'Zu verschenken'
    if p is None: return 'Preis nicht angegeben'
    try: number=f'{float(p):,.2f}'.replace(',','_').replace('.',',').replace('_','.')
    except (ValueError,TypeError): number=str(p)
    return number+' €'+(' VB' if t in ('PLEASE_CONTACT','NEGOTIABLE','VB') else '')


def badge(present,meta,public=False):
    label=('Öffentlich abrufbar' if present else 'Nicht öffentlich abrufbar') if public else ('Im Konto sichtbar' if present else 'Nicht mehr im Konto sichtbar')
    return (f'<span class="badge{" present" if present else ""}">{label}</span>')+(
            f'<span class="badge">{esc(meta["status"])}</span>' if meta.get('status') else '')


def db_open(root):
    db=sqlite3.connect((root/'ads.sqlite3').resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
    db.row_factory=sqlite3.Row
    return db


def date_label(timestamp):
    if not timestamp:return 'Noch nicht gelaufen'
    try:
        try:zone=ZoneInfo(os.getenv('TZ','Europe/Berlin'))
        except (ZoneInfoNotFoundError,ValueError):zone=timezone.utc
        return datetime.fromtimestamp(float(timestamp),zone).strftime('%d.%m.%Y %H:%M %Z')
    except (ValueError,TypeError,OverflowError,OSError):return 'Unbekannt'


def due_label(timestamp):
    if timestamp is None:return 'Nicht geplant'
    if float(timestamp)<=time.time():return 'Fällig – wartet auf Worker'
    return date_label(timestamp)


def schedule_panel(root):
    try:
        state=json.loads((root/'sync-status.json').read_text())
        phase=state['phase']
        if phase=='paused':cycle='Pausiert – Worker neu starten'
        elif phase=='running':cycle='Läuft / nächster Termin nach Abschluss'
        else:cycle=due_label(state.get('next_cycle'))
        if not state['own_enabled']:own='Deaktiviert / pausiert'
        elif phase=='running':own='Wird im laufenden Zyklus geprüft'
        elif phase=='paused':own='Pausiert'
        else:own=due_label(state.get('own_next'))
        imap=' · IMAP-Sync aktiv' if state.get('imap_enabled') else ''
        public='Aktiv – siehe Quellen und Warteschlange' if state.get('public_enabled') and phase!='paused' else 'Deaktiviert / pausiert'
        return f'<section class="schedule"><b>Geplanter Sync</b><p>Nächster Nachrichten-Sync: {esc(cycle)}{imap}<br>Eigene Anzeigen: {esc(own)}<br>Fremde Anzeigen: {esc(public)}</p><small>Worker-Stand: {esc(date_label(state["updated"]))}. Termine sind Schätzungen; laufende Aufgaben können den Start verschieben.</small></section>'
    except (OSError,ValueError,TypeError,KeyError):
        return '<p class="muted">Sync-Zeitplan noch nicht verfügbar – Archiv-Worker muss aktualisiert und gestartet sein.</p>'


def refresh_button(secret,target,label):
    token=confirmation_token(secret,'public','refresh')
    return f'<form class="refresh" method="post" action="/public/refresh"><input type="hidden" name="token" value="{esc(token)}"><input type="hidden" name="target" value="{esc(target)}"><button>{esc(label)}</button></form>'


def delete_link(kind,source):
    return f'<p><a class="delete-link" href="/public/delete/{esc(kind)}/{esc(source)}">{"Verkäufer löschen" if kind=="seller" else "Anzeige löschen"}</a></p>'


def delete_status(status):
    if status in ('queued','running'):return '<p class="muted">Löschung vorgemerkt / läuft</p>'
    if status=='error':return '<p class="muted">Löschung fehlgeschlagen</p>'
    return ''


def delete_target(root,queue,kind,source):
    source=ads_public.numeric(source)
    if kind not in ('ad','seller'):raise ValueError('Invalid target')
    rec=queue.execute('SELECT label FROM public_sources WHERE kind=? AND source=?',(kind,source)).fetchone()
    if kind=='ad' and (root/'ads.sqlite3').exists():
        with closing(db_open(root)) as archive:
            row=archive.execute('SELECT v.metadata FROM ads a JOIN ad_versions v ON v.ad_id=a.id AND v.hash=a.latest WHERE a.id=?',(source,)).fetchone()
        if row:return json.loads(row['metadata']).get('title') or source
    return (rec['label'] or source) if rec else None


def delete_confirmation(root,queue,secret,kind,source):
    label=delete_target(root,queue,kind,source)
    if label is None:return None
    token=confirmation_token(secret,source,'delete:'+kind)
    if kind=='seller':
        title='Verkäufer löschen'
        note='Die Beobachtung dieses Verkäuferprofils wird beendet. Bereits archivierte Anzeigen und separat hinzugefügte Einzelanzeigen bleiben erhalten.'
    else:
        title='Anzeige löschen'
        note='Alle lokal gespeicherten Versionen dieser Anzeige werden gelöscht. Bilder werden entfernt, sofern keine andere Anzeige darauf verweist. Eine Einzelanzeigen-Beobachtung wird beendet. Ist der Verkäufer weiterhin abonniert, kann die Anzeige erneut importiert werden.'
    body=f'<a class="link" href="/public">← Abbrechen</a><h2>{title}</h2><p><b>{esc(label)}</b> · ID {esc(source)}</p><p>{note}</p><p>Auf Kleinanzeigen selbst wird nichts gelöscht.</p>'
    body+=f'<form method="post" action="/public/delete/{esc(kind)}/{esc(source)}"><input type="hidden" name="token" value="{esc(token)}"><label><input type="checkbox" name="confirm" value="yes" required> Ich möchte lokal löschen.</label><button type="submit">Löschen bestätigen</button></form>'
    return page(title,body,True)



def refresh_status(record):
    if not record:return ''
    status=record['status']
    if status=='queued':return f'Vorgemerkt: {due_label(record["due"])}'
    if status=='running':return 'Wird aktualisiert'
    return f'{PUBLIC_STATUS.get(status,status)} · {date_label(record["last_scan"])}'


def ad_schedule(aid,uid,sources,record):
    times=[r['next_scan'] for r in sources if (r['kind']=='ad' and r['source']==aid) or (r['kind']=='seller' and r['source']==uid)]
    if record and record['status']=='queued':times.append(record['due'])
    return due_label(min(times)) if times else 'Kein automatischer Abruf geplant'


def refresh_control(root):
    if not root:return {}
    try:
        with closing(ads_actions.connect(root)) as db:
            return {r['ad_id']:r for r in db.execute('SELECT * FROM public_refresh')}
    except (sqlite3.Error,OSError,ValueError):return {}



def listing_page(db,query,public=False,sources=(),controls="",refresh=None,secret=None,schedule="",deletions=None):
    deletions=deletions or {}
    refresh=refresh or {}
    prefix="/public" if public else ""
    seller=query.get("seller",["all"])[0]
    labels={r["source"]:r["label"] or "Verkäufer "+r["source"] for r in sources if r["kind"]=="seller"}
    q=query.get('q',[''])[0][:200].strip()
    status=query.get('status',['all'])[0]
    if status not in ('all','present','absent'): status='all'
    last=db.execute("SELECT value FROM state WHERE key='last_scan'").fetchone() if db else None
    rows=db.execute("""SELECT a.*,v.metadata,
          (SELECT hash FROM ad_images i WHERE i.ad_id=a.id AND i.version=a.latest AND i.hash IS NOT NULL ORDER BY position LIMIT 1) AS thumb,
          (SELECT count(*) FROM ad_versions vv WHERE vv.ad_id=a.id) AS versions
          FROM ads a JOIN ad_versions v ON v.ad_id=a.id AND v.hash=a.latest
          ORDER BY a.last_seen DESC,a.id DESC""").fetchall() if db else []
    total=len(rows)
    present=sum(r['present'] for r in rows)
    cards=[]
    sellers=set()
    for r in rows:
        meta=json.loads(r['metadata'])
        uid=str(meta.get('seller_id') or '')
        if public:
            sellers.add(uid)
            if seller!='all' and seller!=uid:continue
        if status=='present' and not r['present'] or status=='absent' and r['present']: continue
        if q.casefold() not in (' '.join(str(meta.get(k) or '') for k in ('title','description','city','zip_code'))+' '+r['id']).casefold(): continue
        thumb=r['thumb']
        image=f'<img src="{prefix}/image/{esc(thumb)}" alt="" loading="lazy">' if thumb and re.fullmatch('[a-f0-9]{64}',thumb) else '<div class="placeholder">Kein Bild gespeichert</div>'
        card=(f'<a href="{prefix}/ad/{esc(r["id"])}">{image}<div class="pad">{badge(r["present"],meta,public)}'
                     f'<h3>{esc(meta.get("title") or "Ohne Titel")}</h3><div class="price">{esc(price(meta))}</div>'
                     f'<small>{esc(labels.get(uid,"Verkäufer "+uid))+" · " if public else ""}{esc(meta.get("zip_code"))} {esc(meta.get("city"))} · {r["versions"]} Version(en)</small>'
                     f'<p class="muted"><small>Zuletzt gesehen: {esc(r["last_seen"][:10])}</small></p></div></a>')
        if public:
            rec=refresh.get(r['id'])
            card+=f'<div class="pad"><small>Nächster geplanter Abruf: {esc(ad_schedule(r["id"],uid,sources,rec))}</small>'
            if rec:card+=f'<p class="muted"><small>{esc(refresh_status(rec))}</small></p>'
            if secret and (not rec or rec['status'] not in ('queued','running')):
                card+=refresh_button(secret,'ad:'+r['id'],'Aktualisieren')
            job=deletions.get(('ad',r['id']))
            card+=delete_status(job)
            if secret and job not in ('queued','running'):card+=delete_link('ad',r['id'])
            card+='</div>'
        cards.append('<div class="card">'+card+'</div>')
    options=''.join(f'<option value="{v}"'+(' selected' if status==v else '')+f'>{label}</option>' for v,label in [('all','Alle'),('present','Öffentlich abrufbar' if public else 'Im Konto sichtbar'),('absent','Historisch / nicht sichtbar')])
    body=f'<h2>{"Fremde Anzeigen" if public else "Eigene Anzeigen"}</h2><p><b>{total}</b> Anzeigen im Archiv · <b>{present}</b> {"öffentlich abrufbar" if public else "im Konto sichtbar"} · <b>{total-present}</b> historisch</p>'
    body+=schedule+controls
    if public:
        due=[row['next_scan'] for row in sources]+[row['due'] for row in refresh.values() if row['status']=='queued']
        waiting=sum(r['status']=='queued' for r in refresh.values())
        running=sum(r['status']=='running' for r in refresh.values())
        body+=f'<p><b>Nächster fremder Sync:</b> {esc(due_label(min(due) if due else None))} · {waiting} vorgemerkt · {running} in Bearbeitung</p>'
        if secret and total:body+=refresh_button(secret,'all','Alle Anzeigen aktualisieren')
        deleting=sum(v in ('queued','running') for v in deletions.values())
        errors=sum(v=='error' for v in deletions.values())
        if deleting or errors:body+=f'<p class="muted">Löschaufträge: {deleting} vorgemerkt / laufend · {errors} fehlgeschlagen</p>'
    seller_filter=''
    if public:
        seller_filter='<select name="seller" aria-label="Verkäufer"><option value="all">Alle Verkäufer</option>'+''.join(
            f'<option value="{esc(uid)}"'+(' selected' if seller==uid else '')+f'>{esc(labels.get(uid,"Verkäufer "+uid))}</option>' for uid in sorted(sellers))+'</select>'
    if not last: body+='<p class="muted">Noch kein Abruf abgeschlossen.</p>'
    body+=f'<form method="get" action="{prefix or "/"}"><input name="q" value="{esc(q)}" placeholder="Titel, Beschreibung, Ort oder ID" aria-label="Suche"><select name="status" aria-label="Status">{options}</select>{seller_filter}<button>Filtern</button></form>'
    body+=f'<p class="muted">{len(cards)} Treffer</p><div class="grid">'+(''.join(cards) or '<p>Keine passenden Anzeigen.</p>')+'</div>'
    return page('Übersicht',body,public)


def details(db,aid,query,actions_root=None,public=False,sources=(),refresh=None,secret=None,deletions=None):
    prefix="/public" if public else ""
    ad=db.execute('SELECT * FROM ads WHERE id=?',(aid,)).fetchone()
    if not ad: return None
    versions=db.execute('SELECT * FROM ad_versions WHERE ad_id=? ORDER BY last_seen DESC,first_seen DESC',(aid,)).fetchall()
    key=query.get('version',[ad['latest']])[0]
    v=next((x for x in versions if x['hash']==key),None)
    if v is None:return None
    meta=json.loads(v['metadata'])
    images=db.execute('SELECT hash,mime FROM ad_images WHERE ad_id=? AND version=? ORDER BY position',(aid,key)).fetchall()
    gallery=''.join(f'<a href="{prefix}/image/{esc(x["hash"])}"><img src="{prefix}/image/{esc(x["hash"])}" alt="Anzeigenbild" loading="lazy"></a>'
                    if x['hash'] and re.fullmatch('[a-f0-9]{64}',x['hash']) else '<div class="placeholder">Bild ausstehend</div>' for x in images)
    body=f'<a class="link" href="{prefix or "/"}">← Übersicht</a><h2>{esc(meta.get("title") or "Ohne Titel")}</h2>{badge(ad["present"],meta,public)}<p class="price">{esc(price(meta))}</p>'
    body+=f'<div class="gallery">{gallery}</div><h3>Beschreibung</h3><div class="description">{esc(description_text(meta.get("description")))}</div>'
    fields=[('Anzeigen-ID',aid),('Kategorie-ID',meta.get('category_id')),('Ort',str(meta.get('zip_code') or '')+' '+str(meta.get('city') or '')),('Erstellt',meta.get('posted')),('Ablaufdatum',meta.get('expires')),('Erstmals gesichert',v['first_seen']),('Zuletzt gesehen',ad['last_seen'])]
    if public:
        uid=str(meta.get('seller_id') or '')
        label=next((r['label'] for r in sources if r['kind']=='seller' and r['source']==uid and r['label']),uid)
        fields.insert(0,('Verkäufer',label))
        rec=(refresh or {}).get(aid)
        fields.append(('Nächster Abruf',ad_schedule(aid,uid,sources,rec)))
        if rec:fields.append(('Manueller Abruf',refresh_status(rec)))
        if secret and (not rec or rec['status'] not in ('queued','running')):
            body+=refresh_button(secret,'ad:'+aid,'Anzeige aktualisieren')
        job=(deletions or {}).get(('ad',aid))
        body+=delete_status(job)
        if secret and job not in ('queued','running'):body+=delete_link('ad',aid)
    fields.extend((str(k),val) for k,val in (meta.get('attributes') or {}).items())
    body+='<h3>Details</h3><dl>'+''.join(f'<dt>{esc(k)}</dt><dd>{esc(val or "–")}</dd>' for k,val in fields)+'</dl>'
    body+='<h3>Versionshistorie</h3><p class="muted">Unterschiedliche gespeicherte API-Datenstände; Änderungen können auch technische Metadaten betreffen.</p><div class="versions">'
    for x in versions:
        body+=f'<a class="badge" href="{prefix}/ad/{esc(aid)}?{esc(urlencode({"version":x["hash"]}))}">{esc(x["first_seen"][:19])} {"(ausgewählt)" if x["hash"]==key else ""}</a>'
    body+=f'</div><p class="actions"><a class="link" href="{prefix}/ad/{esc(aid)}/json?{esc(urlencode({"version":key}))}">Rohdaten als JSON herunterladen</a></p>'
    if not public and actions_root and ad['present'] and key==ad['latest']:
        body+=renewal_controls(actions_root,aid)
    return page('Anzeige',body,public)


STATUS_LABELS={
    'queued':'Verlängerung vorgemerkt – bitte aktualisieren.',
    'running':'Verlängerung wird bearbeitet.',
    'success':'Kleinanzeigen hat die Verlängerung angenommen.',
    'failed':'Vorprüfung fehlgeschlagen; keine Verlängerung gesendet.',
    'uncertain':'Ergebnis unklar. Bitte direkt bei Kleinanzeigen prüfen; keine automatische Wiederholung.',
    'expired':'Auftrag abgelaufen, ohne ausgeführt zu werden.'
}


def renewal_controls(root,aid):
    body='<h3>Anzeige verlängern</h3>'
    try:
        with closing(ads_actions.connect(root)) as db:
            row=ads_actions.last(db,aid)
            if row:
                status=row['status']
                if status=='queued' and row['expires']<time.time():status='expired'
                body+=f'<p class="muted">{esc(STATUS_LABELS.get(status,status))}</p>'
                if status!='expired' and ads_actions.blocked(row,time.time()):
                    return body+f'<a class="link" href="/ad/{esc(aid)}">Status aktualisieren</a>'
        return body+f'<a class="badge" href="/ad/{esc(aid)}/extend">Verlängern</a>'
    except (sqlite3.Error,OSError,ValueError):
        return body+'<p class="muted">Verlängerungsdienst nicht verfügbar.</p>'


def confirmation_token(secret,aid,version):
    data=f'{int(time.time())+ads_actions.TTL-1}.{secrets.token_hex(16)}'
    sig=hmac.new(secret,f'{aid}:{version}:{data}'.encode(),hashlib.sha256).hexdigest()
    return data+'.'+sig


def verify_token(secret,aid,version,token):
    try:
        expiry,nonce,sig=token.split('.')
        expiry_int=int(expiry)
        if not re.fullmatch('[a-f0-9]{32}',nonce) or not time.time()<expiry_int<=time.time()+ads_actions.TTL:return None
        expected=hmac.new(secret,f'{aid}:{version}:{expiry}.{nonce}'.encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig,expected):return None
        return hashlib.sha256(token.encode()).hexdigest(),expiry_int
    except (ValueError,TypeError):
        return None


def confirmation_page(db,aid,secret):
    row=db.execute('SELECT a.latest,v.metadata FROM ads a JOIN ad_versions v ON v.ad_id=a.id AND v.hash=a.latest WHERE a.id=? AND a.present=1',(aid,)).fetchone()
    if not row:return None
    key=row['latest']
    meta=json.loads(row['metadata'])
    token=confirmation_token(secret,aid,key)
    body=f'<a class="link" href="/ad/{esc(aid)}">← Zurück</a><h2>Anzeige verlängern</h2><p><b>{esc(meta.get("title"))}</b> · ID {esc(aid)}</p>'
    body+=f'<p>Gespeichertes Ablaufdatum: {esc(meta.get("expires") or "unbekannt")}</p>'
    body+='<p>Die Verlängerung wird bei Kleinanzeigen angefragt. Ob die Anzeige bereits verlängerbar ist und ob Gebühren anfallen, entscheidet Kleinanzeigen. Bitte prüfe die Konditionen vor der Bestätigung in deinem Konto.</p>'
    body+=f'<form method="post" action="/ad/{esc(aid)}/extend"><input type="hidden" name="version" value="{esc(key)}"><input type="hidden" name="token" value="{esc(token)}"><label><input type="checkbox" name="confirm" value="yes" required> Ich habe die Konditionen geprüft und möchte diese Anzeige verlängern.</label><button type="submit">Verlängerung bestätigen</button></form>'
    return page('Verlängerung bestätigen',body)


PUBLIC_STATUS={'pending':'Vorgemerkt','running':'Wird archiviert','ok':'Letzter Abruf erfolgreich',
               'partial':'Teilabruf über bekannte Anzeige – Vollständigkeit nicht bestätigt',
               'error':'Abruf fehlgeschlagen – vorhandenes Archiv bleibt erhalten',
               'unavailable':'Anzeige nicht öffentlich abrufbar'}


def public_sources(root,secret,enabled,deletions=None):
    if not root:return [],'<p class="muted">Öffentliche Importe sind nicht aktiviert.</p>'
    try:
        with closing(ads_actions.connect(root)) as db:
            rows=db.execute('SELECT * FROM public_sources ORDER BY kind,label,source').fetchall()
    except (sqlite3.Error,OSError,ValueError):
        return [],'<p class="muted">Importdienst noch nicht verfügbar. Bitte Worker-Version, ADS_PUBLIC_ENABLED und /actions-Mount prüfen (Datenbank bzw. Schema fehlt oder ist nicht zugreifbar).</p>'
    body='<section class="sources"><h3>Beobachtete Quellen</h3>'
    if enabled:
        token=confirmation_token(secret,'public','sources')
        body+='<p>Eine öffentliche Anzeige oder Verkäufer-Bestandsliste per Link hinzufügen. Optional einen Namen vergeben. Die Quelle wird regelmäßig aktualisiert.</p>'
        body+=f'<form method="post" action="/public/sources"><input type="hidden" name="token" value="{esc(token)}"><input name="url" type="url" required maxlength="2000" placeholder="Kleinanzeigen-Link" aria-label="Kleinanzeigen-Link"><input name="label" maxlength="80" placeholder="Name (optional)" aria-label="Name"><button>Hinzufügen</button></form>'
    for row in rows:
        kind='Verkäufer' if row['kind']=='seller' else 'Einzelanzeige'
        label=row['label'] or row['source']
        state=PUBLIC_STATUS.get(row['status'],row['status'])
        body+=f'<p><b>{esc(label)}</b> <small>{kind} · {esc(row["source"])} · {esc(state)}<br>Letzter Abruf: {esc(date_label(row["last_scan"]))} · Nächster Abruf: {esc(due_label(row["next_scan"]))}</small></p>'
        job=(deletions or {}).get((row['kind'],row['source']))
        body+=delete_status(job)
        if enabled and deletions is not None and job not in ('queued','running'):body+=delete_link(row['kind'],row['source'])
    if not rows:body+='<p class="muted">Noch keine Quellen hinterlegt.</p>'
    if enabled and rows:body+=refresh_button(secret,'sources','Alle Quellen aktualisieren')
    if enabled:body+='<p class="muted">Quellen werden regelmäßig geprüft. Falls die Bestandsliste nicht erreichbar ist, zunächst eine bekannte Anzeige desselben Verkäufers hinzufügen.</p>'
    return rows,body+'</section>'


class Handler(BaseHTTPRequestHandler):
    server_version='AdsArchive'
    sys_version=''
    def log_message(self,*args): pass
    def reply(self,status,body,mime='text/html; charset=utf-8',extra=None):
        self.send_response(status)
        self.send_header('Content-Type',mime)
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Content-Security-Policy',"default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        for k,v in (extra or {}).items():self.send_header(k,v)
        self.end_headers()
        self.wfile.write(body)
    def authenticated(self):
        actual=self.headers.get('Authorization','')
        if self.server.authorization is not None and not hmac.compare_digest(actual.encode(),self.server.authorization):
            self.reply(401,b'Authentication required','text/plain; charset=utf-8',{'WWW-Authenticate':'Basic realm="Anzeigenarchiv", charset="UTF-8"'})
            return False
        return True
    def do_GET(self):
        if not self.authenticated():return
        root=self.server.root
        public=False
        try:
            path=urlsplit(self.path)
            query=parse_qs(path.query,max_num_fields=20)
            route=path.path
            public=route=='/public' or route.startswith('/public/')
            sources=[];controls='';refresh={};secret=None;deletions=None
            schedule=schedule_panel(root) if route in ('/','/public','/public/') else ''
            if public:
                root=root/'public'
                route=route[len('/public'):] or '/'
                public_root=getattr(self.server,'public_root',None)
                if public_root:
                    refresh=refresh_control(public_root)
                    # Forms are enabled only once the worker has initialized the schema.
                    try:
                        with closing(ads_actions.connect(public_root)) as queue:
                            queue.execute('SELECT 1 FROM public_refresh LIMIT 1')
                            deletions=ads_public.deletion_jobs(queue)
                        secret=self.server.csrf_secret
                    except (sqlite3.Error,OSError,ValueError):pass
                sources,controls=public_sources(public_root,getattr(self.server,'csrf_secret',b''),bool(public_root),deletions)
                deletion=re.fullmatch(r'/delete/(ad|seller)/([0-9]+)',route)
                if deletion and secret:
                    with closing(ads_actions.connect(public_root)) as queue:
                        body=delete_confirmation(root,queue,secret,*deletion.groups())
                    if body:return self.reply(200,body)
                    return self.reply(404,page('Nicht gefunden','<p>Quelle oder Anzeige nicht gefunden.</p>',True))
                if route=='/' and not (root/'ads.sqlite3').exists():
                    return self.reply(200,listing_page(None,query,True,sources,controls,refresh,secret,schedule,deletions))
            with closing(db_open(root)) as db:
                if route=='/':
                    return self.reply(200,listing_page(db,query,public,sources,controls,refresh,secret,schedule,deletions))
                action=re.fullmatch(r'/ad/([0-9]+)/extend',route)
                actions_root=None if public else getattr(self.server,'actions_root',None)
                if action and actions_root:
                    body=confirmation_page(db,action[1],self.server.csrf_secret)
                    if body:return self.reply(200,body)
                match=re.fullmatch(r'/ad/([0-9]+)(/json)?',route)
                if match:
                    aid=match[1]
                    if match[2]:
                        key=query.get('version',[''])[0]
                        v=db.execute('SELECT payload FROM ad_versions WHERE ad_id=? AND hash=?',(aid,key)).fetchone()
                        if v:return self.reply(200,v[0].encode(),'application/json',{'Content-Disposition':f'attachment; filename="ad-{aid}.json"'})
                    else:
                        body=details(db,aid,query,actions_root,public,sources,refresh,secret,deletions)
                        if body:return self.reply(200,body)
                match=re.fullmatch(r'/image/([0-9a-f]{64})',route)
                if match:
                    key=match[1]
                    v=db.execute('SELECT mime FROM ad_images WHERE hash=? LIMIT 1',(key,)).fetchone()
                    f=root/'images'/key
                    if v and v[0] in ('image/jpeg','image/png','image/gif','image/webp') and f.is_file() and not f.is_symlink():
                        return self.reply(200,f.read_bytes(),v[0])
            return self.reply(404,page('Nicht gefunden','<p>Nicht gefunden.</p>',public))
        except (sqlite3.Error,OSError,ValueError,TypeError,KeyError):
            return self.reply(503,page('Archiv nicht verfügbar','<p>Archiv noch nicht verfügbar. Zunächst Anzeigensicherung ausführen.</p>',public))


    def post_public(self):
        root=getattr(self.server,'public_root',None)
        if not root:return self.reply(404,page('Nicht gefunden','<p>Nicht gefunden.</p>',True))
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=8192 or self.headers.get_content_type()!='application/x-www-form-urlencoded':
                raise ValueError('Bad form')
            self.connection.settimeout(10)
            fields=parse_qs(self.rfile.read(length).decode(),strict_parsing=True,max_num_fields=3,keep_blank_values=True)
            if set(fields)!= {'url','label','token'} or any(len(v)!=1 for v in fields.values()):
                raise ValueError('Bad form')
            if not verify_token(self.server.csrf_secret,'public','sources',fields['token'][0]):
                raise ValueError('Invalid token')
            with closing(ads_actions.connect(root)) as db:
                ads_public.add_source(db,fields['url'][0],fields['label'][0])
            return self.reply(303,b'',extra={'Location':'/public'})
        except (ValueError,TypeError):
            return self.reply(400,page('Ungültiger Link','<p>Bitte einen gültigen öffentlichen Kleinanzeigen-Link oder eine Bestandsliste angeben und ggf. das Formular neu öffnen.</p><a class="link" href="/public">Zurück</a>',True))
        except (sqlite3.Error,OSError):
            return self.reply(503,page('Nicht verfügbar','<p>Importdienst nicht verfügbar.</p>',True))

    def post_refresh(self):
        root=getattr(self.server,'public_root',None)
        if not root:return self.reply(404,page('Nicht gefunden','<p>Nicht gefunden.</p>',True))
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=4096 or self.headers.get_content_type()!='application/x-www-form-urlencoded':
                raise ValueError('Bad form')
            self.connection.settimeout(10)
            fields=parse_qs(self.rfile.read(length).decode(),strict_parsing=True,max_num_fields=2)
            if set(fields)!= {'target','token'} or any(len(v)!=1 for v in fields.values()):
                raise ValueError('Bad form')
            if not verify_token(self.server.csrf_secret,'public','refresh',fields['token'][0]):
                raise ValueError('Invalid token')
            target=fields['target'][0]
            location='/public'
            if target=='sources':
                with closing(ads_actions.connect(root)) as db:ads_public.refresh_sources(db)
            else:
                with closing(db_open(self.server.root/'public')) as archive:
                    if target=='all':ids=[r[0] for r in archive.execute('SELECT id FROM ads')]
                    elif target.startswith('ad:'):
                        aid=ads_public.numeric(target[3:])
                        if not archive.execute('SELECT 1 FROM ads WHERE id=?',(aid,)).fetchone():raise ValueError('Unknown public ad')
                        ids=[aid];location='/public/ad/'+aid
                    else:raise ValueError('Invalid target')
                with closing(ads_actions.connect(root)) as db:ads_public.queue_refresh(db,ids)
            return self.reply(303,b'',extra={'Location':location})
        except (ValueError,TypeError):
            return self.reply(400,page('Ungültige Anfrage','<p>Aktualisierung nicht vorgemerkt. Bitte Formular neu öffnen.</p>',True))
        except (sqlite3.Error,OSError):
            return self.reply(503,page('Nicht verfügbar','<p>Importdienst nicht verfügbar.</p>',True))


    def post_delete(self,kind,source):
        root=getattr(self.server,'public_root',None)
        if not root:return self.reply(404,page('Nicht gefunden','<p>Nicht gefunden.</p>',True))
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=4096 or self.headers.get_content_type()!='application/x-www-form-urlencoded':
                raise ValueError('Bad form')
            self.connection.settimeout(10)
            fields=parse_qs(self.rfile.read(length).decode(),strict_parsing=True,max_num_fields=2)
            if set(fields)!= {'token','confirm'} or any(len(v)!=1 for v in fields.values()) or fields['confirm']!=['yes']:
                raise ValueError('Confirmation required')
            verified=verify_token(self.server.csrf_secret,source,'delete:'+kind,fields['token'][0])
            if not verified:raise ValueError('Invalid token')
            with closing(ads_actions.connect(root)) as queue:
                if delete_target(self.server.root/'public',queue,kind,source) is None:
                    raise ValueError('Unknown target')
                ads_public.queue_delete(queue,verified[0],kind,source)
            return self.reply(303,b'',extra={'Location':'/public'})
        except (ValueError,TypeError):
            return self.reply(400,page('Ungültige Anfrage','<p>Löschung nicht vorgemerkt. Bitte Bestätigung neu öffnen.</p>',True))
        except (sqlite3.Error,OSError):
            return self.reply(503,page('Nicht verfügbar','<p>Importdienst nicht verfügbar.</p>',True))


    def do_POST(self):
        if not self.authenticated():return
        if self.path=='/public/sources':return self.post_public()
        if self.path=='/public/refresh':return self.post_refresh()
        deletion=re.fullmatch(r'/public/delete/(ad|seller)/([0-9]+)',self.path)
        if deletion:return self.post_delete(*deletion.groups())
        root=getattr(self.server,'actions_root',None)
        match=re.fullmatch(r'/ad/([0-9]+)/extend',self.path)
        if not root or not match:return self.reply(404,page('Nicht gefunden','<p>Nicht gefunden.</p>'))
        aid=match[1]
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=4096 or self.headers.get_content_type()!='application/x-www-form-urlencoded':
                raise ValueError('Bad form')
            self.connection.settimeout(10)
            fields=parse_qs(self.rfile.read(length).decode(),strict_parsing=True,max_num_fields=3)
            if set(fields)!= {'version','token','confirm'} or any(len(v)!=1 for v in fields.values()) or fields['confirm']!=['yes']:
                raise ValueError('Bad form')
            key=fields['version'][0]
            verified=verify_token(self.server.csrf_secret,aid,key,fields['token'][0])
            if not verified:raise ValueError('Bad token')
            with closing(db_open(self.server.root)) as archive:
                if not archive.execute('SELECT 1 FROM ads WHERE id=? AND present=1 AND latest=?',(aid,key)).fetchone():
                    raise ValueError('Listing not current')
            with closing(ads_actions.connect(root)) as db:
                ads_actions.enqueue(db,verified[0],aid,key,verified[1])
            return self.reply(303,b'',extra={'Location':f'/ad/{aid}'})
        except (ValueError,TypeError):
            return self.reply(400,page('Ungültige Anfrage','<p>Bestätigung ungültig oder abgelaufen. Bitte erneut öffnen.</p>'))
        except (sqlite3.Error,OSError):
            return self.reply(503,page('Nicht verfügbar','<p>Verlängerungsdienst nicht verfügbar.</p>'))


def authorization_from_env():
    unsafe=os.getenv('ADS_WEB_UNSAFE','').strip().lower() in ('yes','true','1','on')
    user=os.getenv('ADS_WEB_USER','')
    password=os.getenv('ADS_WEB_PASSWORD','')
    if unsafe:
        if not user and not password:
            logging.warning('ADS_WEB_UNSAFE enabled: web authentication disabled; restrict access to an authenticated reverse proxy')
            return None
        if not user or not password or ':' in user:
            raise SystemExit('ADS_WEB_UNSAFE requires both ADS_WEB_USER and ADS_WEB_PASSWORD, or neither; username must not contain a colon')
        logging.warning('ADS_WEB_UNSAFE enabled: Basic authentication without minimum password length')
    elif not user or ':' in user or len(password)<12:
        raise SystemExit('Set ADS_WEB_USER and ADS_WEB_PASSWORD (at least 12 characters)')
    return b'Basic '+base64.b64encode(f'{user}:{password}'.encode())


def run():
    authorization=authorization_from_env()
    server=ThreadingHTTPServer(('0.0.0.0',8080),Handler)
    server.authorization=authorization
    server.root=Path(os.getenv('ADS_WEB_ROOT','/ads'))
    server.actions_root=Path(os.getenv('ADS_ACTIONS_ROOT','/actions')) if os.getenv('ADS_EXTEND_ENABLED')=='yes' else None
    server.public_root=Path(os.getenv('ADS_ACTIONS_ROOT','/actions')) if os.getenv('ADS_PUBLIC_ENABLED')=='yes' else None
    server.csrf_secret=secrets.token_bytes(32)
    logging.warning('Ads web service on port 8080; use TLS proxy or private local access')
    server.serve_forever()


if __name__=='__main__':run()
