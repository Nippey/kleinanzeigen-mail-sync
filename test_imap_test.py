from datetime import datetime, timezone
from email.headerregistry import Address
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import imap_test
import mail_preview


class ImapTestUpload(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'preview-abc123'
        self.chat='sample-chat'
        self.sub=self.path/mail_preview.digest(self.chat)[:32]
        self.sub.mkdir(parents=True)
        self.date=datetime(2026,1,1,tzinfo=timezone.utc)
        self.mid='id1'
        row={'chat':self.chat,'mid':self.mid,'dt':self.date,'source':'api',
             'msg':{'direction':'received','text':'Hi'}}
        self.raw=mail_preview.render(row,'Sample',
            Address('Peer','1','kleinanzeigen.invalid'),Address(addr_spec='own@example.org'),
            None,None,[],0).as_bytes()
        self.file=self.sub/('00001-'+mail_preview.digest(self.mid)[:24]+'.eml')
        self.file.write_bytes(self.raw)

    def test_prepare(self):
        folder,entries,stats=imap_test.prepare(self.path,self.root)
        self.assertEqual(folder,'INBOX.Kleinanzeigen-Test-abc123')
        self.assertEqual(entries,[(self.raw,self.date)])
        self.assertEqual(stats['messages'],1)
        self.assertEqual(stats['source_api'],1)

    def test_apply_only_to_test_folder(self):
        folder,entries,_=imap_test.prepare(self.path,self.root)
        server=Mock()
        server.list.return_value=('OK',[None])
        server.create.return_value=('OK',[b'created'])
        server.select.side_effect=[('OK',[b'0']),('OK',[b'1'])]
        server.append.return_value=('OK',[b'added'])
        server.subscribe.return_value=('OK',[b'subscribed'])
        stats={'appended':0}
        imap_test.upload(server,folder,entries,stats)
        self.assertEqual(stats['appended'],1)
        self.assertEqual(stats['server_messages'],1)
        server.append.assert_called_once_with('"'+folder+'"',r'(\Seen)',self.date,self.raw)
        for call in server.select.call_args_list:
            self.assertEqual(call.args,('"'+folder+'"',))
            self.assertTrue(call.kwargs['readonly'])
        self.assertEqual([call[0] for call in server.method_calls],
                         ['list','create','select','append','select','subscribe'])

    def test_existing_folder_refused(self):
        server=Mock()
        server.list.return_value=('OK',[b'exists'])
        with self.assertRaises(ValueError):
            imap_test.upload(server,'INBOX.Kleinanzeigen-Test-abc123',[(self.raw,self.date)],{'appended':0})
        server.create.assert_not_called()
        server.append.assert_not_called()

    def test_nonempty_folder_refused(self):
        server=Mock()
        server.list.return_value=('OK',[None])
        server.create.return_value=('OK',[b'created'])
        server.select.return_value=('OK',[b'1'])
        with self.assertRaises(RuntimeError):
            imap_test.upload(server,'INBOX.Kleinanzeigen-Test-abc123',[(self.raw,self.date)],{'appended':0})
        server.append.assert_not_called()

    def test_invalid_preview_and_production_collision(self):
        with patch.dict('os.environ',{'IMAP_FOLDER':'INBOX.Kleinanzeigen-Test-abc123'}):
            with self.assertRaises(ValueError):
                imap_test.prepare(self.path,self.root)
        self.file.write_bytes(self.raw.replace(b'@archive.invalid',b'@example.org'))
        with self.assertRaises(ValueError):
            imap_test.prepare(self.path,self.root)

    def test_append_failure_stops(self):
        server=Mock()
        server.list.return_value=('OK',[None])
        server.create.return_value=('OK',[b'created'])
        server.select.return_value=('OK',[b'0'])
        server.append.side_effect=[('OK',[b'added']),('NO',[b'failed'])]
        stats={'appended':0}
        with self.assertRaises(RuntimeError):
            imap_test.upload(server,'INBOX.Kleinanzeigen-Test-abc123',
                             [(self.raw,self.date)]*3,stats)
        self.assertEqual(stats['appended'],1)
        self.assertEqual(server.append.call_count,2)
        server.subscribe.assert_not_called()
