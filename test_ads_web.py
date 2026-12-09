from contextlib import closing
import base64
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import tempfile
import threading
from pathlib import Path
import unittest
from unittest.mock import patch
import ads_archive
import ads_web


class WebTest(unittest.TestCase):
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
