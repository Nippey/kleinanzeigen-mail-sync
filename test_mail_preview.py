import base64
from email import policy
from email.parser import BytesParser
import hashlib
from pathlib import Path
import tempfile
import unittest

import archive
import history_merge
import mail_preview


class PreviewTest(unittest.TestCase):
    def test_consolidated_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            db=archive.db_open(root/'archive.sqlite3')
            for stmt in history_merge.SCHEMA:
                db.execute(stmt)
            chat='test-chat'
            meta={'id':chat,'ad_title':'Artikel ä','role':'SELLER','counterparty':'Test',
                  'raw':{'userIdBuyer':123}}
            archive.save(db,meta,[{'raw':{'messageId':'M1'},'date':'2026-01-02T10:00:00+00:00',
                                  'direction':'sent','text':'Antwort'}])
            mailmeta={'id':chat,'ad_title':'Other title','counterparty':'Test'}
            payload={'date':'2026-01-02T09:00:00+00:00','text':'Anfrage','direction':'received'}
            db.execute('INSERT INTO history_mail VALUES (?,?,?,?,?,?)',
                       (chat,'m2',archive.dump(mailmeta),archive.dump(payload),1,'sha'))
            content=b'abc'; key=hashlib.sha256(content).hexdigest()
            db.execute('INSERT INTO history_blobs VALUES (?,?)',(key,content))
            db.execute('INSERT INTO history_mail_attachments VALUES (?,?,?,?,?,?)',
                       (chat,'m2',0,key,'test.jpg','image/jpeg'))
            for ri,dt,status in [(0,'2026-01-02T11:00:00+00:00','candidate_linked_chat'),
                                (1,'2026-01-02T10:00:00+00:00','candidate_linked_chat'),
                                (2,'2026-01-02T12:00:00+00:00','possible_overlap')]:
                db.execute('INSERT INTO history_dsgvo VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                           ('sid',0,ri,'Artikel ä','SELLER',dt,dt,'Text',status,chat,None,'unknown'))
            db.commit()
            before=(root/'archive.sqlite3').read_bytes()
            dest,stats=mail_preview.export(db,'own@example.org',root,root/'preview')
            self.assertEqual(stats['exported_messages'],3)
            self.assertEqual(stats['dsgvo_excluded_new_overlap'],1)
            self.assertEqual(stats['dsgvo_excluded_possible_overlap'],1)
            self.assertEqual(stats['attachment_references'],1)
            msgs=[BytesParser(policy=policy.default).parsebytes(p.read_bytes()) for p in sorted(dest.rglob('*.eml'))]
            self.assertEqual([m['Subject'] for m in msgs],['Artikel ä']*3)
            self.assertEqual(msgs[0]['From'].addresses[0].addr_spec,'123@kleinanzeigen.invalid')
            self.assertEqual(msgs[1]['From'].addresses[0].addr_spec,'own@example.org')
            self.assertEqual(msgs[2]['From'].addresses[0].addr_spec,'unknown@kleinanzeigen.invalid')
            self.assertEqual(msgs[2]['X-Kleinanzeigen-Direction'],'unknown')
            self.assertEqual(msgs[1]['In-Reply-To'],msgs[0]['Message-ID'])
            self.assertEqual(next(msgs[0].iter_attachments()).get_payload(decode=True),content)
            indexes=[base64.b64decode(m['Thread-Index']) for m in msgs]
            self.assertEqual([len(x) for x in indexes],[22,27,27])
            self.assertTrue(all(x[:22]==indexes[0] for x in indexes))
            self.assertEqual((root/'archive.sqlite3').read_bytes(),before)
            db.close()

    def test_stable_thread_and_message_ids(self):
        self.assertEqual(mail_preview.message_id('chat','ABC'),mail_preview.message_id('chat','abc'))
        self.assertNotEqual(mail_preview.thread_index('chat'),mail_preview.thread_index('other'))
        self.assertEqual(len(base64.b64decode(mail_preview.thread_index('abc'))),22)
