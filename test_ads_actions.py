from contextlib import closing
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock,patch

import ads_actions
import ads_archive


class RenewalTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/'actions'
        self.archive=Path(tmp.name)/'ads'
        with closing(ads_actions.connect(self.root,True)):pass
        with closing(ads_archive.connect(self.archive)) as db:
            ads_archive.save_listing(db,'42',{'id':'42'},{'title':'Test'},self.archive/'images','now')
            self.version=db.execute('SELECT latest FROM ads').fetchone()[0]
            with db:db.execute("INSERT INTO state VALUES ('owner','123')")
        self.api=Mock(user_id='123')

    def enqueue(self,key='a'*64,version=None):
        with closing(ads_actions.connect(self.root)) as db:
            return ads_actions.enqueue(db,key,'42',version or self.version,time.time()+60)

    def state(self):
        with closing(ads_actions.connect(self.root)) as db:
            return ads_actions.last(db,'42')['status']

    def test_confirmed_renewal_once(self):
        self.assertTrue(self.enqueue())
        self.assertFalse(self.enqueue())
        self.assertFalse(self.enqueue('b'*64))
        with patch.object(ads_archive,'own_detail') as detail,patch.object(ads_archive,'backup') as backup:
            self.assertTrue(ads_actions.process_one(self.root,self.archive,self.api))
            self.assertFalse(ads_actions.process_one(self.root,self.archive,self.api))
            detail.assert_called_once_with(self.api,'123','42')
            self.api.extend_ad.assert_called_once_with('42')
            backup.assert_called_once_with(self.archive,self.api,force=True)
        self.assertEqual(self.api.max_retries,1)
        self.assertEqual(self.state(),'success')
        self.assertFalse(self.enqueue('c'*64))

    def test_stale_version_and_other_owner(self):
        for version,uid in [('b'*64,'123'),(self.version,'999')]:
            self.api.user_id=uid
            self.assertTrue(self.enqueue(str(uid[0])*64,version))
            ads_actions.process_one(self.root,self.archive,self.api)
            self.assertEqual(self.state(),'failed')
        self.api.extend_ad.assert_not_called()

    def test_ambiguous_result_never_retried(self):
        self.enqueue()
        self.api.extend_ad.side_effect=TimeoutError
        with patch.object(ads_archive,'own_detail'),patch.object(ads_archive,'backup') as backup:
            ads_actions.process_one(self.root,self.archive,self.api)
            self.assertFalse(ads_actions.process_one(self.root,self.archive,self.api))
            self.api.extend_ad.assert_called_once()
            backup.assert_not_called()
        self.assertEqual(self.state(),'uncertain')
        self.assertFalse(self.enqueue('b'*64))

    def test_expired_and_interrupted_requests(self):
        self.enqueue()
        with closing(ads_actions.connect(self.root)) as db,db:
            db.execute("UPDATE renewals SET expires=0")
        self.assertFalse(ads_actions.process_one(self.root,self.archive,self.api))
        self.assertEqual(self.state(),'expired')
        self.enqueue('b'*64)
        with closing(ads_actions.connect(self.root)) as db,db:
            db.execute("UPDATE renewals SET status='running' WHERE id=?",('b'*64,))
        with closing(ads_actions.connect(self.root,True)):pass
        self.assertEqual(self.state(),'uncertain')
        self.api.extend_ad.assert_not_called()
