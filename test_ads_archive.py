from contextlib import closing
import hashlib
import time
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch,Mock
from types import SimpleNamespace
import ads_archive
import ads_web


class AdArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.api=Mock()
        self.api.user_id='123'
        self.raw={'id':'42','title':{'value':'<Laptop>'},'ad-status':{'value':'ACTIVE'}}
        self.api._parse_ad.side_effect=lambda raw:SimpleNamespace(to_dict=lambda:{
            'title':raw['title']['value'],'description':'Text <script>','price':15,
            'price_type':'FIXED','images':[]})
    def test_schedule_uses_real_interval(self):
        now=time.time()
        with closing(ads_archive.connect(self.root)) as db:
            with db:db.execute("INSERT INTO state VALUES ('last_scan',?)",(str(now),))
            with patch.dict('os.environ',{'ADS_SCAN_SECONDS':'7200'}):
                self.assertEqual(ads_archive.scan_due(db,now),now+7200)
                ads_archive.write_sync_status(self.root,'idle',now+3600,3600,True,True,True)
            status=json.loads((self.root/'sync-status.json').read_text())
            self.assertEqual(status['own_next'],now+7200)
            self.assertEqual(status['next_cycle'],now+3600)
            self.assertIn('Nächster Nachrichten-Sync',ads_web.schedule_panel(self.root))
            ads_archive.write_sync_status(self.root,'paused',None,3600,True,True,False)
            self.assertIn('Pausiert',ads_web.schedule_panel(self.root))

    def test_versions_preserved_and_absence(self):
        with patch.object(ads_archive,'inventory',return_value={'42':self.raw}),patch.object(ads_archive,'own_detail',return_value=self.raw):
            self.assertEqual(ads_archive.backup(self.root,self.api,True)['versions'],1)
            self.assertEqual(ads_archive.backup(self.root,self.api,True)['versions'],1)
            self.raw={**self.raw,'title':{'value':'Updated'}}
            with patch.object(ads_archive,'own_detail',return_value=self.raw):
                self.assertEqual(ads_archive.backup(self.root,self.api,True)['versions'],2)
        with patch.object(ads_archive,'inventory',return_value={}):
            self.assertEqual(ads_archive.backup(self.root,self.api,True)['archived'],1)
        with closing(ads_web.db_open(self.root)) as db:
            self.assertEqual(db.execute('SELECT present FROM ads').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM ad_versions').fetchone()[0],2)
            self.assertIn(b'Updated',ads_web.listing_page(db,{'status':['absent']}))
            self.assertNotIn(b'&lt;script&gt;',ads_web.details(db,'42',{}))
            with self.assertRaises(Exception):
                db.execute('DELETE FROM ads')
    def test_failed_inventory_does_not_mark_absence(self):
        with patch.object(ads_archive,'inventory',return_value={'42':self.raw}),patch.object(ads_archive,'own_detail',return_value=self.raw):
            ads_archive.backup(self.root,self.api,True)
        with patch.object(ads_archive,'inventory',side_effect=ValueError):
            with self.assertRaises(ValueError): ads_archive.backup(self.root,self.api,True)
        with closing(ads_web.db_open(self.root)) as db:
            self.assertEqual(db.execute('SELECT present FROM ads').fetchone()[0],1)
        self.api.user_id='999'
        with self.assertRaises(ValueError): ads_archive.backup(self.root,self.api,True)
    def test_image_dedup_and_pending(self):
        data=b'\xff\xd8\xfffake'
        key=hashlib.sha256(data).hexdigest()
        folder=self.root/'images';folder.mkdir()
        (folder/key).write_bytes(data)
        url='https://img.kleinanzeigen.de/a'
        def fetch(url,folder):return key,'image/jpeg'
        with closing(ads_archive.connect(self.root)) as db:
            with patch.object(ads_archive,'get_image') as mock:
                ads_archive.save_listing(db,'42',self.raw,{'images':[url]},folder,'test',fetch)
                self.assertEqual(ads_archive.save_listing(db,'42',{**self.raw,'x':1},{'images':[url]},folder,'test',mock),(1,0))
                mock.assert_not_called()
            self.assertEqual(db.execute('SELECT count(DISTINCT hash) FROM ad_images').fetchone()[0],1)
            (folder/key).unlink()
            def fail(*args):raise ValueError()
            self.assertEqual(ads_archive.save_listing(db,'42',self.raw,{'images':[url]},folder,'test',fail),(0,1))
    def test_image_and_owner_validation(self):
        with self.assertRaises(ValueError): ads_archive.get_image('https://example.org/a',self.root)
        with self.assertRaises(ValueError): ads_archive.image_type(b'<svg>')
        self.api._request.return_value.json.return_value={'id':'42','user-id':{'value':'999'}}
        with self.assertRaises(ValueError): ads_archive.own_detail(self.api,'123','42')
    def test_paging(self):
        # The installed upstream dependency is not needed for this offline fixture.
        import sys
        fake=SimpleNamespace(ADS_FIELD_SELECTOR='selector')
        with patch.dict(sys.modules,{'kleinanzeigen_api.client':fake}):
            self.api._request.side_effect=[
                SimpleNamespace(json=lambda:{ads_archive.ADS_NS:{'value':{'paging':{'numFound':2},'ad':[{'id':'1'}]}}}),
                SimpleNamespace(json=lambda:{ads_archive.ADS_NS:{'value':{'paging':{'numFound':2},'ad':[{'id':'2'}]}}})]
            self.assertEqual(set(ads_archive.inventory(self.api,'123')),{'1','2'})
            self.assertEqual(self.api._request.call_args.kwargs['params']['page'],1)
