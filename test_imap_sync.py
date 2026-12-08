from datetime import datetime, timezone, timedelta
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import archive
import history_merge
import imap_sync
import mail_preview
import mail_scan


class ImapSyncTest(unittest.TestCase):
    def header(self,**kwargs):
        msg=EmailMessage()
        for key,value in kwargs.items():
            msg[key.replace('_','-')]=value
        return BytesParser(policy=policy.default).parsebytes(msg.as_bytes())

    def test_native_legacy_generated(self):
        msg=self.header(From='Name <noreply@mail.kleinanzeigen.de>',X_Conversation_ID='chat',
                        X_Message_ID='ABC',Message_ID='<original@example.com>')
        self.assertEqual(imap_sync.key_for(msg)[:3],('native',('chat','abc'),'<original@example.com>'))
        msg=self.header(From='Name <interessent-abc@mail.ebay-kleinanzeigen.de>',
                        Subject='Nutzer-Anfrage zu deiner Anzeige "Artikel"',Message_ID='<legacy@example.com>')
        self.assertEqual(imap_sync.key_for(msg)[0],'legacy')
        ident=mail_preview.message_id('chat','ABC')
        msg=self.header(Message_ID=ident,X_Kleinanzeigen_Conversation_ID='chat',
                        X_Kleinanzeigen_Message_ID='ABC')
        self.assertEqual(imap_sync.key_for(msg)[:3],('generated',('chat','abc'),ident))
        msg=self.header(Message_ID=ident,X_Kleinanzeigen_Conversation_ID='other',
                        X_Kleinanzeigen_Message_ID='ABC')
        self.assertEqual(imap_sync.key_for(msg)[0],'invalid_generated')
        msg=self.header(From='other@example.com',X_Conversation_ID='chat',X_Message_ID='ABC')
        self.assertEqual(imap_sync.key_for(msg)[0],'other')

    def test_read_only_snapshot(self):
        server=Mock()
        server.select.return_value=('OK',[b'2'])
        h=self.header(From='noreply@mail.kleinanzeigen.de',X_Conversation_ID='chat',
                      X_Message_ID='ABC',Message_ID='<original@example.com>').as_bytes()
        server.uid.side_effect=[('OK',[b'1 2']),('OK',[(b'1 (UID 1 BODY[HEADER.FIELDS] {1}',h),
                       b')',(b'2 (UID 2 BODY[HEADER.FIELDS] {1}',h),b')'])]
        found,_,stats=imap_sync.mailbox_snapshot(server,'INBOX.Kleinanzeigen')
        self.assertEqual(stats['duplicate_keys'],1)
        self.assertEqual(stats['native'],2)
        self.assertEqual(len(found[('chat','abc')]),2)
        server.select.assert_called_once_with('"INBOX.Kleinanzeigen"',readonly=True)
        self.assertIn('BODY.PEEK',server.uid.call_args.args[2])
        server.append.assert_not_called()

    def test_missing_fetch_fails_closed(self):
        server=Mock()
        server.select.return_value=('OK',[b'1'])
        server.uid.side_effect=[('OK',[b'1']),('OK',[None])]
        with self.assertRaises(RuntimeError):
            imap_sync.mailbox_snapshot(server,'INBOX.Kleinanzeigen')

    def test_plan_and_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            db=archive.db_open(root/'archive.sqlite3')
            for stmt in history_merge.SCHEMA:
                db.execute(stmt)
            chat='chat'
            now=datetime(2026,1,5,tzinfo=timezone.utc)
            old=(now-timedelta(days=2)).isoformat()
            meta={'id':chat,'ad_title':'Item','role':'SELLER','raw':{'userIdBuyer':123}}
            archive.save(db,meta,[
                {'raw':{'messageId':'M1'},'date':old,'direction':'received','text':'Hi'},
                {'raw':{'messageId':'M2'},'date':old,'direction':'sent','text':'Answer'},
                {'raw':{'messageId':'M3'},'date':now.isoformat(),'direction':'received','text':'New'}])
            db.execute('INSERT INTO history_mail VALUES (?,?,?,?,?,?)',
                       (chat,'old-mail',archive.dump(meta),
                        archive.dump({'date':old,'direction':'received','text':'Old'}),1,'sha'))
            db.commit()
            found={(chat,'m1'):[('native','<original@example.com>')]}
            candidates,counts=imap_sync.plan(db,found,{},now,86400,'INBOX.Kleinanzeigen')
            pending=imap_sync.build_messages(db,candidates,root,'own@example.org',counts)
            self.assertEqual(counts['already_original'],1)
            self.assertEqual(counts['missing_history_mail'],1)
            self.assertEqual(counts['deferred_recent'],1)
            self.assertEqual(counts['to_append'],1)
            row,msg=pending[0]
            self.assertEqual(row['mid'],'M2')
            self.assertEqual(msg['In-Reply-To'],'<original@example.com>')
            server=Mock()
            server.uid.return_value=('OK',[b''])
            server.append.return_value=('OK',[b'added'])
            stats={'appended':0,'skipped_recheck':0}
            imap_sync.append_pending(server,'INBOX.Kleinanzeigen',pending,stats)
            self.assertEqual(stats['appended'],1)
            self.assertEqual(server.append.call_args.args[:3],
                             ('"INBOX.Kleinanzeigen"',r'(\Seen)',row['dt']))
            server.uid.return_value=('OK',[b'123'])
            imap_sync.append_pending(server,'INBOX.Kleinanzeigen',pending,stats)
            self.assertEqual(stats['skipped_recheck'],1)
            self.assertEqual(server.append.call_count,1)
            db.close()
