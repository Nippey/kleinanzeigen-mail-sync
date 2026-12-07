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

    def test_new_inquiry_paragraph(self):
        m=message()
        m.clear_content()
        m.set_content('Fallback')
        m.add_alternative('<p><b>Nachricht von</b> Example<br><br>Hi<br />there</p><p>Footer</p>',subtype='html')
        n=mail_scan.parse_mail(m.as_bytes())
        self.assertEqual((n.text,n.sender_name,n.template),('Hi\nthere','Example','modern'))

    def test_current_relays_and_reply_prefixes(self):
        for wrapped in (False,True):
            m=message(False)
            m.replace_header('From','Example <testalias-'+'a'*39+'-ek-ek@mail.kleinanzeigen.de>')
            m.replace_header('Subject','AW: Re: Nutzer-Anfrage zu deiner Anzeige "Sample item"')
            m.set_content('Antwort von Example\n\nHallo\n\nUm auf diese Nachricht zu antworten, use the app.' if wrapped else 'Hallo')
            n=mail_scan.parse_mail(m.as_bytes())
            self.assertEqual(n.text,'Hallo')
            self.assertEqual(n.template,'modern' if wrapped else 'legacy')

    def test_relay_unicode_and_attachment_only(self):
        m=message(False)
        m.set_content('Gr??e')
        m.add_alternative('<body>Grüße<img src="https://example.invalid/pixel"></body>',subtype='html')
        self.assertEqual(mail_scan.parse_mail(m.as_bytes()).text,'Grüße')
        m.clear_content()
        m.set_content('  ')
        with self.assertRaises(mail_scan.UnrecognizedMail):
            mail_scan.parse_mail(m.as_bytes())
        m.add_attachment(b'fake',maintype='image',subtype='jpeg',filename='example.jpg')
        n=mail_scan.parse_mail(m.as_bytes())
        self.assertEqual((n.text,n.attachments),('',1))

    def historical_mail(self, alias='interessent-example'):
        m=message(False)
        del m['X-Conversation-ID']
        del m['X-Message-ID']
        m['Message-ID']='<historical@example.invalid>'
        m.replace_header('From',f'Example <{alias}@mail.ebay-kleinanzeigen.de>')
        m.replace_header('Date','Thu, 29 Jun 2017 16:48:10 +0100')
        return m

    def test_old_inquiry_and_provisional_ids(self):
        m=self.historical_mail()
        m.set_content('Nachricht von: Example\n\nHello\n\nBeantworten Sie diese Nachricht einfach.')
        n=mail_scan.parse_mail(m.as_bytes())
        self.assertEqual((n.text,n.template,n.native_ids,n.precise_date),('Hello','historical_no_ids',False,False))
        self.assertTrue(n.mid.startswith('mail:'))
        self.assertTrue(n.chat.startswith('mail-chat:'))
        self.assertEqual(n,mail_scan.parse_mail(m.as_bytes()))
        m.replace_header('Message-ID','<second@example.invalid>')
        n2=mail_scan.parse_mail(m.as_bytes())
        self.assertEqual(n.chat,n2.chat)
        self.assertNotEqual(n.mid,n2.mid)
        m.replace_header('Subject','Nutzer-Anfrage zu deiner Anzeige "Another item"')
        self.assertNotEqual(n.chat,mail_scan.parse_mail(m.as_bytes()).chat)

    def test_historical_buyer_and_attachment(self):
        m=self.historical_mail('anbieter-example')
        m.set_content('')
        m.add_attachment(b'fake',maintype='image',subtype='jpeg',filename='example.jpg')
        n=mail_scan.parse_mail(m.as_bytes())
        self.assertEqual((n.role,n.attachments,n.native_ids),('BUYER',1,False))

    def test_missing_ids_not_guessed(self):
        m=self.historical_mail()
        m['X-Message-ID']='some-id'
        with self.assertRaises(mail_scan.UnrecognizedMail):
            mail_scan.parse_mail(m.as_bytes())
        del m['X-Message-ID']
        del m['Message-ID']
        with self.assertRaises(mail_scan.UnrecognizedMail):
            mail_scan.parse_mail(m.as_bytes())
        m['Message-ID']='<historical@example.invalid>'
        m.replace_header('From','Other <random@mail.ebay-kleinanzeigen.de>')
        with self.assertRaises(mail_scan.UnrecognizedMail):
            mail_scan.parse_mail(m.as_bytes())

    def test_historical_excluded_from_native_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            archive.db_open(p/'archive.sqlite3').close()
            (p/'takeout.md').write_text(SAMPLE)
            n=mail_scan.parse_mail(self.historical_mail().as_bytes())
            result=mail_scan.reconcile([n],p/'archive.sqlite3',p/'takeout.md',Counter())
            self.assertEqual(result['mail_scan']['historical_unique_mails'],1)
            self.assertEqual(result['mail_scan']['native_unique_mail_ids'],0)
            self.assertEqual(result['mail_scan']['mail_ids_not_in_live_archive'],0)
            self.assertEqual(result['dsgvo_live_only'],result['dsgvo_live_plus_mail'])

    def test_colon_inquiry_in_current_relay(self):
        m=message(False)
        m.replace_header('From','Example <testalias-'+'a'*39+'-ek-ek@mail.kleinanzeigen.de>')
        m.set_content('Nachricht von: Example\n\nHallo\n\nBeantworte diese Nachricht einfach.')
        self.assertEqual(mail_scan.parse_mail(m.as_bytes()).text,'Hallo')
        m.add_alternative('<p><font><b>Nachricht von:</b> Example<br><br>Hallo<br></font></p>',subtype='html')
        self.assertEqual(mail_scan.parse_mail(m.as_bytes()).text,'Hallo')

    def test_verified_empty_relay(self):
        m=message(False)
        m.replace_header('From','Example <testalias-'+'a'*39+'-ek-ek@mail.ebay-kleinanzeigen.de>')
        m.set_content('')
        n=mail_scan.parse_mail(m.as_bytes())
        self.assertEqual((n.template,n.text,n.attachments),('empty_relay','',0))
        m.replace_header('X-Message-ID','not-a-uuid')
        with self.assertRaises(mail_scan.UnrecognizedMail):
            mail_scan.parse_mail(m.as_bytes())

    def test_stage_preserves_originals_and_no_overwrite(self):
        import contextlib, io, sqlite3, json
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            db=p/'archive.sqlite3'
            archive.db_open(db).close()
            before=db.read_bytes()
            takeout=p/'takeout.md'
            takeout.write_text(SAMPLE)
            raw=message().as_bytes()
            eml=p/'one.eml'
            eml.write_bytes(raw)
            dest=p/'history.sqlite3'
            args=['--db',str(db),'--takeout',str(takeout),'--eml',str(eml),'--stage-history',str(dest)]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mail_scan.run(args),0)
            self.assertEqual(db.read_bytes(),before)
            self.assertEqual(dest.stat().st_mode & 0o777,0o600)
            with sqlite3.connect(dest) as staged:
                self.assertEqual(staged.execute('SELECT raw_eml FROM source_mails').fetchone()[0],raw)
                self.assertEqual(staged.execute("SELECT value FROM metadata WHERE key='takeout.md'").fetchone()[0],takeout.read_bytes())
                self.assertEqual(staged.execute('SELECT status FROM mail_keys').fetchone()[0],'unique')
                plan=json.loads(staged.execute("SELECT value FROM metadata WHERE key='comparison'").fetchone()[0])['history_plan']
                self.assertEqual(plan['dsgvo_exact_existing'],1)
            old=dest.read_bytes()
            with contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
                mail_scan.run(args)
            self.assertEqual(dest.read_bytes(),old)

    def test_stage_failure_no_published_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            takeout=p/'takeout.md'
            takeout.write_text(SAMPLE)
            dest=p/'history.sqlite3'
            with self.assertRaises(RuntimeError):
                with mail_scan.HistoryStage(dest,takeout) as stage:
                    raw=message().as_bytes()
                    stage.add(mail_scan.parse_mail(raw),raw)
                    raise RuntimeError('synthetic failure')
            self.assertFalse(dest.exists())
            self.assertEqual(list(p.iterdir()),[takeout])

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

    def test_diagnostics_private_categories(self):
        m=message()
        m.replace_header('Subject','Antwort zu deiner Anfrage "Secret article"')
        raw=m.as_bytes()
        with self.assertRaises(mail_scan.UnrecognizedMail) as cm:
            mail_scan.parse_mail(raw)
        d=mail_scan.Diagnostics()
        d.add(raw,cm.exception)
        d.add(raw,cm.exception)
        report=d.report()
        self.assertEqual(report['reasons'],{'Unknown subject format':2})
        group=report['groups'][0]
        self.assertEqual(group['subject'],'own_inquiry_variant')
        self.assertEqual(group['ids'],'both')
        self.assertNotIn('Secret article',str(report))
        self.assertNotIn(m['X-Message-ID'],str(report))
        self.assertEqual(report['samples_saved'],0)

    def test_sample_storage_bounded_and_private(self):
        m=message()
        m.replace_header('Subject','Unknown template')
        raw=m.as_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            d=mail_scan.Diagnostics(tmp,limit=1)
            d.add(raw,mail_scan.UnrecognizedMail('Unknown subject format'))
            d.add(raw,mail_scan.UnrecognizedMail('Unknown subject format'))
            other=message()
            other.replace_header('From','external@example.invalid')
            d.add(other.as_bytes(),mail_scan.UnrecognizedMail('Other sender'))
            self.assertEqual(d.report()['samples_saved'],1)
            p=d.directory/'sample-01.eml'
            self.assertEqual(p.read_bytes(),raw)
            self.assertEqual(p.stat().st_mode & 0o777,0o600)
            self.assertEqual(d.directory.stat().st_mode & 0o777,0o700)
