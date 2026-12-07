from collections import Counter
from datetime import datetime,timezone
from email.message import EmailMessage
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock,patch
import archive
import mail_scan
from test_dsgvo import SAMPLE

# Synthetic fixture: fixed UUIDv1 at 2026-10-29 20:16 UTC.
def mid_for(dt):
    import uuid
    ticks=int((dt-datetime(1582,10,15,tzinfo=timezone.utc)).total_seconds()*10_000_000)
    return str(uuid.UUID(fields=(ticks&0xffffffff,(ticks>>32)&0xffff,((ticks>>48)&0xfff)|0x1000,0x80,0,1)))

def message(modern=True):
    m=EmailMessage()
    m['From']='Platform <noreply@mail.kleinanzeigen.de>' if modern else 'Buyer <example@mail.ebay-kleinanzeigen.de>'
    m['Subject']='Re: Nutzer-Anfrage zu deiner Anzeige "Sample item"'
    m['Date']='Thu, 29 Oct 2026 21:16:40 +0100'
    m['X-Conversation-ID']='chat1'
    m['X-Message-ID']=mid_for(datetime(2026,10,29,20,16,2,tzinfo=timezone.utc))
    m.set_content('Hello\nworld' if not modern else 'Fallback')
    if modern:
        m.add_alternative('<p><font><b>Antwort von</b> Example <br><br>Hello<br>world</font></p>',subtype='html')
        m.add_attachment(b'fake image',maintype='image',subtype='jpeg',filename='example.jpg')
    return m

class MailTest(unittest.TestCase):
    def test_templates(self):
        for modern in (True,False):
            n=mail_scan.parse_mail(message(modern).as_bytes())
            self.assertEqual(n.text,'Hello\nworld')
            self.assertEqual(n.timestamp.minute,16)
            self.assertTrue(n.precise_date)
            self.assertEqual(n.attachments,int(modern))

    def test_unknown_sender(self):
        m=message()
        m.replace_header('From','fake@example.invalid')
        with self.assertRaises(mail_scan.UnrecognizedMail):
            mail_scan.parse_mail(m.as_bytes())

    def test_combined_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            db=archive.db_open(p/'archive.sqlite3')
            db.close()
            (p/'takeout.md').write_text(SAMPLE)
            n=mail_scan.parse_mail(message().as_bytes())
            result=mail_scan.reconcile([n],p/'archive.sqlite3',p/'takeout.md',Counter())
            self.assertEqual(result['dsgvo_live_only']['matched_messages'],0)
            self.assertEqual(result['dsgvo_live_plus_mail']['matched_messages'],1)
            self.assertEqual(result['mail_scan']['mail_ids_not_in_live_archive'],1)

    def test_readonly_scan(self):
        raw=message().as_bytes()
        client=MagicMock()
        server=client.return_value.__enter__.return_value
        server.login.return_value=('OK',[])
        server.select.return_value=('OK',[])
        server.uid.side_effect=[('OK',[b'1']),('OK',[b'1 (RFC822.SIZE '+str(len(raw)).encode()+b')']),('OK',[(b'1 (BODY[]',raw),b')'])]
        args=MagicMock(folder='Kleinanzeigen',list_folders=False)
        with patch.dict('os.environ',{'IMAP_HOST':'example.invalid','IMAP_USER':'example','IMAP_PASSWORD':'example'}),patch('mail_scan.imaplib.IMAP4_SSL',client):
            self.assertEqual(list(mail_scan.scan_imap(args,Counter())),[raw])
        server.select.assert_called_once_with('"Kleinanzeigen"',readonly=True)
        server.uid.assert_any_call('FETCH',b'1','(BODY.PEEK[])')
