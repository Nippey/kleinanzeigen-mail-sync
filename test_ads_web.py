from contextlib import closing
import base64
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import tempfile
import re
from urllib.parse import urlencode
import threading
from pathlib import Path
import unittest
from unittest.mock import patch
import ads_archive
import ads_actions
import ads_web


class WebTest(unittest.TestCase):
    def test_description_text(self):
        self.assertEqual(ads_web.description_text('<p>Hallo &amp; Welt<br>Zeile 2</p><p><strong>Ende</strong></p>'),'Hallo & Welt\nZeile 2\nEnde')
        self.assertEqual(ads_web.description_text('<div>Text<script>alert(1)</script><img src=x onerror=alert(1)>Ende</div>'),'TextEnde')
        self.assertEqual(ads_web.description_text('&lt;p&gt;Hallo&lt;br&gt;Welt&lt;/p&gt;'),'Hallo\nWelt')
        self.assertEqual(ads_web.description_text('1 < 2\nA > B'),'1 < 2\nA > B')

    def test_confirmation_and_csrf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with closing(ads_archive.connect(root)) as db:
                ads_archive.save_listing(db,'42',{'id':'42'},{'title':'Test'},root/'images','today')
                version=db.execute('SELECT latest FROM ads').fetchone()[0]
            actions=root/'actions'
            with closing(ads_actions.connect(actions,True)):pass
            server=ThreadingHTTPServer(('127.0.0.1',0),ads_web.Handler)
            server.root=root
            server.authorization=None
            server.actions_root=actions
            server.csrf_secret=b'test-secret'
            t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
            try:
                def request(method,path,form=None):
                    c=HTTPConnection('127.0.0.1',server.server_port,timeout=5)
                    try:
                        c.request(method,path,body=urlencode(form) if form else None,headers={'Content-Type':'application/x-www-form-urlencoded'} if form else {})
                        r=c.getresponse()
                        return r.status,r.read()
                    finally:c.close()
                self.assertIn('Verlängern'.encode(),request('GET','/ad/42')[1])
                code,body=request('GET','/ad/42/extend')
                self.assertEqual(code,200)
                token=re.search(rb'name="token" value="([^"]+)"',body)[1].decode()
                with closing(ads_actions.connect(actions)) as db:
                    self.assertIsNone(ads_actions.last(db,'42'))
                form={'version':version,'token':token,'confirm':'yes'}
                self.assertEqual(request('POST','/ad/42/extend',dict(form,token='bad'))[0],400)
                self.assertEqual(request('POST','/ad/43/extend',form)[0],400)
                self.assertEqual(request('POST','/ad/42/extend',dict(form,confirm='no'))[0],400)
                self.assertEqual(request('POST','/ad/42/extend',form)[0],303)
                self.assertEqual(request('POST','/ad/42/extend',form)[0],303)
                with closing(ads_actions.connect(actions)) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM renewals').fetchone()[0],1)
                    self.assertEqual(ads_actions.last(db,'42')['status'],'queued')
                server.authorization=b'Basic test'
                self.assertEqual(request('POST','/ad/42/extend',form)[0],401)
                server.authorization=None
                server.actions_root=None
                self.assertEqual(request('POST','/ad/42/extend',form)[0],404)
            finally:server.shutdown();server.server_close();t.join()

    def test_authentication_configuration(self):
        for values in ({}, {'ADS_WEB_USER':'u','ADS_WEB_PASSWORD':'p'},
                       {'ADS_WEB_UNSAFE':'no'}, {'ADS_WEB_UNSAFE':'typo'},
                       {'ADS_WEB_UNSAFE':'yes','ADS_WEB_USER':'u'},
                       {'ADS_WEB_UNSAFE':'yes','ADS_WEB_PASSWORD':'p'},
                       {'ADS_WEB_UNSAFE':'yes','ADS_WEB_USER':'a:b','ADS_WEB_PASSWORD':'p'}):
            with self.subTest(values=values), patch.dict('os.environ',values,clear=True):
                with self.assertRaises(SystemExit):ads_web.authorization_from_env()
        for values, expected in (
            ({'ADS_WEB_USER':'u','ADS_WEB_PASSWORD':'long-password'},b'Basic '+base64.b64encode(b'u:long-password')),
            ({'ADS_WEB_UNSAFE':'yes','ADS_WEB_USER':'u','ADS_WEB_PASSWORD':'p'},b'Basic '+base64.b64encode(b'u:p')),
            ({'ADS_WEB_UNSAFE':'yes'},None),
            ({'ADS_WEB_UNSAFE':'true','ADS_WEB_USER':'','ADS_WEB_PASSWORD':''},None),
        ):
            with self.subTest(values=values), patch.dict('os.environ',values,clear=True):
                self.assertEqual(ads_web.authorization_from_env(),expected)

    def test_authenticated_readonly_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with closing(ads_archive.connect(root)) as db:
                ads_archive.save_listing(db,'42',{'id':'42'},{'title':'Test <x>','description':'hello','images':[]},
                                         root/'images','2026-01-01')
                key=db.execute('SELECT latest FROM ads').fetchone()[0]
            server=ThreadingHTTPServer(('127.0.0.1',0),ads_web.Handler)
            server.root=root
            server.authorization=b'Basic '+base64.b64encode(b'user:long-password')
            t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
            try:
                def get(path,auth=True):
                    c=HTTPConnection('127.0.0.1',server.server_port,timeout=5)
                    try:
                        c.request('GET',path,headers={'Authorization':server.authorization.decode()} if auth and server.authorization is not None else {})
                        r=c.getresponse()
                        return r.status,r.read()
                    finally:c.close()
                self.assertEqual(get('/',False)[0],401)
                self.assertIn(b'Test &lt;x&gt;',get('/')[1])
                self.assertEqual(get('/ad/42')[0],200)
                self.assertEqual(get('/ad/42/json?version='+key)[0],200)
                self.assertEqual(get('/../archive.sqlite3')[0],404)
                self.assertEqual(get('/image/../../auth')[0],404)
                # Short credentials still require authentication.
                server.authorization=b'Basic '+base64.b64encode(b'u:p')
                self.assertEqual(get('/',False)[0],401)
                self.assertEqual(get('/')[0],200)
                # Explicit opt-out affects all existing routes, not file isolation.
                server.authorization=None
                self.assertIn(b'Test &lt;x&gt;',get('/',False)[1])
                self.assertEqual(get('/ad/42',False)[0],200)
                self.assertEqual(get('/ad/42/json?version='+key,False)[0],200)
                self.assertEqual(get('/../archive.sqlite3',False)[0],404)
                self.assertEqual(get('/image/../../auth',False)[0],404)
            finally:server.shutdown();server.server_close();t.join()
