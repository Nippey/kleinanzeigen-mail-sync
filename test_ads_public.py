from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
from types import SimpleNamespace
import ads_public
import ads_archive
import ads_actions
import ads_web
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import threading
import re
from urllib.parse import urlencode


def profile(uid,ids,pages=()):
    cards=''.join(f'<li><article class="aditem" data-adid="{aid}"></article></li>' for aid in ids)
    links=''.join(f'<a class="pagination-page" href="/s-bestandsliste.html?userId={uid}&amp;pageNum={page}">Page</a>' for page in pages)
    return f'<section data-followed-user="{uid}"></section><ul id="page-searchresults-adtable">{cards}</ul>{links}<article class="aditem" data-adid="999"></article>'


class PublicTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/'ads'
        self.public=self.root/'public'
        self.queue=Path(tmp.name)/'actions'
        with closing(ads_actions.connect(self.queue,True)):pass
        self.api=Mock()
        self.api._parse_ad.side_effect=lambda raw:SimpleNamespace(to_dict=lambda:{'title':raw['title'],'images':[]})
    def raw(self,aid,uid='123',title='Public'):
        return {'id':aid,'user-id':{'value':uid},'title':title}

    def test_links_and_profile_pagination(self):
        self.assertEqual(ads_public.source_from_url('https://www.kleinanzeigen.de/s-bestandsliste.html?userId=123'),('seller','123'))
        self.assertEqual(ads_public.source_from_url('https://www.kleinanzeigen.de/s-anzeige/test/42-86-1854?utm_source=share'),('ad','42'))
        for url in ('https://example.com/s-bestandsliste.html?userId=123','https://www.kleinanzeigen.de@evil.com/s-bestandsliste.html?userId=123','https://www.kleinanzeigen.de/s-bestandsliste.html?userId=12&userId=13'):
            with self.assertRaises(ValueError):ads_public.source_from_url(url)
        with patch('ads_public.time.sleep'):
            self.assertEqual(ads_public.seller_inventory('123',lambda uid,page:profile(uid,['42'] if page==1 else ['43'],[2])),{'42','43'})
        with self.assertRaises(ValueError):ads_public.seller_inventory('123',lambda *_:profile('321',['42']))
        with self.assertRaises(ValueError):ads_public.seller_inventory('123',lambda *_:'<html>Access denied</html>')

    def test_public_versions_and_disappearance(self):
        with closing(ads_public.connect_archive(self.public)) as db:
            self.api._fetch_ad_json.return_value=self.raw('42')
            with patch.object(ads_public,'seller_inventory',return_value={'42'}):
                self.assertEqual(ads_public.scan_source(db,self.public,self.api,'seller','123')['archived'],1)
                self.api._fetch_ad_json.return_value=self.raw('42',title='Changed')
                ads_public.scan_source(db,self.public,self.api,'seller','123')
            with patch.object(ads_public,'seller_inventory',return_value=set()):
                self.api._fetch_ad_json.return_value=None
                ads_public.scan_source(db,self.public,self.api,'seller','123')
            self.assertEqual(db.execute('SELECT present FROM ads').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM ad_versions').fetchone()[0],2)
            self.api.extend_ad.assert_not_called()
            self.assertFalse((self.root/'ads.sqlite3').exists())

    def test_owner_exclusion_and_wrong_seller(self):
        with closing(ads_public.connect_archive(self.public)) as db:
            self.api._fetch_ad_json.return_value=self.raw('42')
            self.assertEqual(ads_public.scan_source(db,self.public,self.api,'ad','42',owner='123')['archived'],0)
            with patch.object(ads_public,'seller_inventory',return_value={'42'}):
                with self.assertRaises(ValueError):ads_public.scan_source(db,self.public,self.api,'seller','999')
            self.assertEqual(db.execute('SELECT count(*) FROM ads').fetchone()[0],0)

    def test_fallback_is_partial(self):
        with closing(ads_public.connect_archive(self.public)) as db:
            self.api._fetch_ad_json.return_value=self.raw('42')
            ads_public.scan_source(db,self.public,self.api,'ad','42')
            self.api._get.return_value.json.return_value={ads_archive.ADS_NS:{'value':{'ad':[{'id':'43'}]}}}
            self.api._fetch_ad_json.side_effect=lambda aid:self.raw(aid)
            with patch.object(ads_public,'seller_inventory',side_effect=ValueError):
                result=ads_public.scan_source(db,self.public,self.api,'seller','123')
            self.assertTrue(result['partial'])
            self.assertEqual(result['archived'],2)
            self.api._get.assert_called_once_with('https://api.kleinanzeigen.de/api/ads/seller-other-ads/42.json')

    def test_manual_refresh_dedup_and_no_new_subscription(self):
        with closing(ads_public.connect_archive(self.public)) as db:
            ads_public.save_public(db,self.public,self.api,'42',self.raw('42'))
            ads_public.save_public(db,self.public,self.api,'43',self.raw('43'))
        with closing(ads_actions.connect(self.queue)) as db:
            ads_public.queue_refresh(db,['42','42','43'],now=100)
            ads_public.queue_refresh(db,['42'],now=101)
            self.assertEqual(db.execute('SELECT count(*) FROM public_refresh').fetchone()[0],2)
            self.assertEqual(db.execute("SELECT due FROM public_refresh WHERE ad_id='42'").fetchone()[0],100)
        self.api._fetch_ad_json.side_effect=lambda aid:self.raw(aid,title='Refreshed')
        self.assertTrue(ads_public.process_one(self.queue,self.public,self.api))
        self.assertTrue(ads_public.process_one(self.queue,self.public,self.api))
        self.assertFalse(ads_public.process_one(self.queue,self.public,self.api))
        with closing(ads_actions.connect(self.queue)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM public_refresh WHERE status='ok'").fetchone()[0],2)
            self.assertEqual(db.execute('SELECT count(*) FROM public_sources').fetchone()[0],0)
            last=db.execute("SELECT last_scan FROM public_refresh WHERE ad_id='42'").fetchone()[0]
            ads_public.queue_refresh(db,['42'],now=last+1)
            self.assertEqual(db.execute("SELECT due FROM public_refresh WHERE ad_id='42'").fetchone()[0],last+60)
        self.api.extend_ad.assert_not_called()

    def test_refresh_sources_preserves_running_and_cooldown(self):
        with closing(ads_actions.connect(self.queue)) as db:
            ads_public.add_source(db,'https://www.kleinanzeigen.de/s-bestandsliste.html?userId=123','Test')
            with db:db.execute("UPDATE public_sources SET next_scan=10000,last_scan=100,status='ok'")
            ads_public.refresh_sources(db,now=110)
            self.assertEqual(db.execute('SELECT next_scan FROM public_sources').fetchone()[0],160)
            with db:db.execute("UPDATE public_sources SET next_scan=10000,status='running'")
            ads_public.refresh_sources(db,now=500)
            self.assertEqual(db.execute('SELECT next_scan FROM public_sources').fetchone()[0],10000)

    def test_local_deletion_preserves_other_ads_and_seller_subscription(self):
        with closing(ads_public.connect_archive(self.public)) as db:
            ads_public.save_public(db,self.public,self.api,'42',self.raw('42'))
            ads_public.save_public(db,self.public,self.api,'43',self.raw('43'))
            self.public.joinpath('images').mkdir(exist_ok=True)
            shared='a'*64;unique='b'*64
            for key in (shared,unique):(self.public/'images'/key).write_bytes(b'image')
            with db:
                for aid,key,pos in [('42',shared,0),('42',unique,1),('43',shared,0)]:
                    version=db.execute('SELECT latest FROM ads WHERE id=?',(aid,)).fetchone()[0]
                    db.execute('INSERT INTO ad_images VALUES (?,?,?,?,?,?)',(aid,version,pos,'https://img.kleinanzeigen.de/a',key,'image/jpeg'))
        with closing(ads_actions.connect(self.queue)) as db:
            ads_public.add_source(db,'https://www.kleinanzeigen.de/s-bestandsliste.html?userId=123','Family')
            ads_public.add_source(db,'https://www.kleinanzeigen.de/s-anzeige/test/42-86-01','')
            ads_public.queue_refresh(db,['42'])
            self.assertTrue(ads_public.queue_delete(db,'1'*64,'ad','42'))
            self.assertFalse(ads_public.queue_delete(db,'2'*64,'ad','42'))
        self.assertTrue(ads_public.process_one(self.queue,self.public,self.api))
        self.api._fetch_ad_json.assert_not_called()
        self.api.extend_ad.assert_not_called()
        with closing(ads_public.connect_archive(self.public)) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT id FROM ads')],['43'])
            for table in ('ad_versions','ad_images','public_sellers'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table} WHERE ad_id=?',('42',)).fetchone()[0],0)
        self.assertTrue((self.public/'images'/shared).exists())
        self.assertFalse((self.public/'images'/unique).exists())
        with closing(ads_actions.connect(self.queue)) as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT kind,source FROM public_sources')],[('seller','123')])
            self.assertEqual(db.execute('SELECT count(*) FROM public_refresh').fetchone()[0],0)
            self.assertFalse(ads_public.queue_delete(db,'1'*64,'ad','42'))
        # The seller scan may rediscover deleted public ads.
        self.api._fetch_ad_json.side_effect=lambda aid:self.raw(aid)
        with patch.object(ads_public,'seller_inventory',return_value={'42','43'}):
            self.assertTrue(ads_public.process_one(self.queue,self.public,self.api))
        with closing(ads_public.connect_archive(self.public)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM ads').fetchone()[0],2)
        with closing(ads_actions.connect(self.queue)) as db:
            ads_public.queue_delete(db,'3'*64,'seller','123')
        self.assertTrue(ads_public.process_one(self.queue,self.public,self.api))
        with closing(ads_actions.connect(self.queue)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM public_sources').fetchone()[0],0)
        with closing(ads_public.connect_archive(self.public)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM ads').fetchone()[0],2)

    def test_delete_unimported_source(self):
        with closing(ads_actions.connect(self.queue)) as db:
            ads_public.add_source(db,'https://www.kleinanzeigen.de/s-anzeige/test/42-86-01','')
            ads_public.queue_delete(db,'1'*64,'ad','42')
        self.assertTrue(ads_public.process_one(self.queue,self.public,self.api))
        self.assertFalse(self.public.exists())
        with closing(ads_actions.connect(self.queue)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM public_sources').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT status FROM public_deletions').fetchone()[0],'ok')
        self.api._fetch_ad_json.assert_not_called()

    def test_worker_source_and_web_isolation(self):
        with closing(ads_archive.connect(self.root)) as db:
            ads_archive.save_listing(db,'11',{'id':'11'},{'title':'Private own'},self.root/'images','today')
        with closing(ads_actions.connect(self.queue)) as db:
            ads_public.add_source(db,'https://www.kleinanzeigen.de/s-anzeige/test/42-86-01','')
            ads_public.add_source(db,'https://www.kleinanzeigen.de/s-bestandsliste.html?userId=123','Family')
        self.api._fetch_ad_json.return_value=self.raw('42',title='Public table')
        self.assertTrue(ads_public.process_one(self.queue,self.public,self.api))
        with closing(ads_public.connect_archive(self.public)) as db:
            ads_public.save_public(db,self.public,self.api,'43',self.raw('43','321','Another seller'))
        server=ThreadingHTTPServer(('127.0.0.1',0),ads_web.Handler)
        server.root=self.root
        server.authorization=None
        server.actions_root=self.queue
        server.public_root=self.queue
        server.csrf_secret=b'test'
        t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            def request(path,form=None):
                c=HTTPConnection('127.0.0.1',server.server_port,timeout=5)
                try:
                    c.request('POST' if form else 'GET',path,body=urlencode(form) if form else None,headers={'Content-Type':'application/x-www-form-urlencoded'} if form else {})
                    r=c.getresponse()
                    return r.status,r.read()
                finally:c.close()
            self.assertIn(b'Private own',request('/')[1])
            self.assertNotIn(b'Public table',request('/')[1])
            body=request('/public?seller=123')[1]
            self.assertIn(b'Public table',body)
            self.assertIn(b'Family',body)
            self.assertNotIn(b'Private own',body)
            self.assertNotIn(b'Another seller',body)
            self.assertIn(b'Another seller',request('/public')[1])
            self.assertNotIn('/extend'.encode(),request('/public/ad/42')[1])
            self.assertEqual(request('/public/ad/42/extend')[0],404)
            self.assertEqual(request('/ad/42')[0],404)
            self.assertEqual(request('/public/ad/11')[0],404)
            self.assertEqual(request('/public/ad/42/extend',{'confirm':'yes'})[0],404)
            self.assertIn(b'/public/delete/ad/42',body)
            self.assertIn(b'/public/delete/seller/123',body)
            self.assertNotIn(b'/public/delete/',request('/')[1])
            self.assertEqual(request('/public/delete/ad/11')[0],404)
            status,confirm=request('/public/delete/ad/42')
            self.assertEqual(status,200)
            delete_token=re.search(rb'name="token" value="([^"]+)"',confirm)[1].decode()
            self.assertEqual(request('/public/delete/ad/43',{'token':delete_token,'confirm':'yes'})[0],400)
            self.assertEqual(request('/public/delete/ad/42',{'token':delete_token,'confirm':'no'})[0],400)
            self.assertEqual(request('/public/delete/ad/42',{'token':delete_token,'confirm':'yes'})[0],303)
            self.assertEqual(request('/public/delete/ad/42',{'token':delete_token,'confirm':'yes'})[0],303)
            with closing(ads_actions.connect(self.queue)) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM public_deletions').fetchone()[0],1)
            self.assertIn('Löschung vorgemerkt'.encode(),request('/public/ad/42')[1])

            token=re.search(rb'name="token" value="([^"]+)"',body)[1].decode()
            form={'url':'https://www.kleinanzeigen.de/s-anzeige/test/44-86-01','label':'','token':'bad'}
            self.assertEqual(request('/public/sources',form)[0],400)
            form['token']=token
            self.assertEqual(request('/public/sources',form)[0],303)
            refresh_token=ads_web.confirmation_token(server.csrf_secret,'public','refresh')
            self.assertIn('Alle Anzeigen aktualisieren'.encode(),body)
            self.assertIn('Nächster geplanter Abruf'.encode(),body)
            self.assertEqual(request('/public/refresh',{'target':'ad:11','token':refresh_token})[0],400)
            self.assertEqual(request('/public/refresh',{'target':'ad:42','token':'bad'})[0],400)
            self.assertEqual(request('/public/refresh',{'target':'ad:42','token':refresh_token})[0],303)
            self.assertEqual(request('/public/refresh',{'target':'all','token':refresh_token})[0],303)
            self.assertIn('Vorgemerkt'.encode(),request('/public/ad/42')[1])
            with closing(ads_actions.connect(self.queue)) as db:
                self.assertEqual({r[0] for r in db.execute('SELECT ad_id FROM public_refresh')},{'42','43'})

            with closing(ads_actions.connect(self.queue)) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM public_sources').fetchone()[0],3)
        finally:server.shutdown();server.server_close();t.join()
