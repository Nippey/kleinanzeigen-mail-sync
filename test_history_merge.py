import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import archive
import history_merge
import mail_scan
from test_dsgvo import SAMPLE
from test_mail_scan import message


class HistoryMergeTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        self.dbpath=self.path/'archive.sqlite3'
        archive.db_open(self.dbpath).close()
        self.takeout=self.path/'takeout.md'
        self.takeout.write_text(SAMPLE)
        self.stagepath=self.path/'history.sqlite3'
        m=message()
        self.raw=m.as_bytes()
        self.n=mail_scan.parse_mail(self.raw)
        with mail_scan.HistoryStage(self.stagepath,self.takeout) as stage:
            stage.add(self.n,self.raw)
            stage.finish({(self.n.chat,self.n.mid):self.n},set(),{})
        self.args=['--db',str(self.dbpath),'--history',str(self.stagepath)]

    def run_import(self,*extra):
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(history_merge.run(self.args+list(extra)),0)
        return json.loads(out.getvalue())

    def test_dry_run_and_apply(self):
        before=self.dbpath.read_bytes()
        staged=self.stagepath.read_bytes()
        report=self.run_import()['history_import']
        self.assertEqual(report['mail_native_new_ids'],1)
        self.assertEqual(report['dsgvo_exact_existing'],1)
        self.assertEqual(report['dsgvo_candidate_linked_chat'],1)
        self.assertEqual(report['dsgvo_empty'],1)
        self.assertEqual(before,self.dbpath.read_bytes())
        self.assertEqual(staged,self.stagepath.read_bytes())
        result=self.run_import('--apply')
        self.assertTrue(Path(result['backup']).is_file())
        with sqlite3.connect(result['backup']) as backup:
            self.assertEqual(backup.execute("SELECT count(*) FROM sqlite_master WHERE name='history_mail'").fetchone()[0],0)
        with sqlite3.connect(self.dbpath) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM history_mail').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT content FROM history_blobs').fetchone()[0],b'fake image')
            self.assertEqual(db.execute('SELECT count(*) FROM history_dsgvo').fetchone()[0],3)
            self.assertEqual(db.execute('SELECT count(*) FROM archive_dsgvo_unresolved').fetchone()[0],2)
            self.assertEqual(db.execute("SELECT direction FROM history_dsgvo WHERE status='candidate_linked_chat'").fetchone()[0],'unknown')
            self.assertEqual(db.execute('SELECT source FROM archive_messages').fetchone()[0],'mail')
        self.assertEqual(staged,self.stagepath.read_bytes())
        second=self.run_import('--apply')['history_import']
        self.assertEqual(second['stored_mail_rows'],1)
        self.assertEqual(second['stored_dsgvo_rows'],3)

    def test_live_supersedes_mail_without_overwriting(self):
        self.run_import('--apply')
        with archive.db_open(self.dbpath) as db:
            archive.save(db,{'id':self.n.chat,'role':'SELLER','ad_title':'Sample item'},
                [{'raw':{'messageId':self.n.mid.upper()},'date':self.n.timestamp.isoformat(),
                  'text':'Hello\nworld','direction':'received'}])
            self.assertEqual(db.execute("SELECT source FROM archive_messages").fetchall(),[('api',)])
            original=db.execute('SELECT * FROM messages').fetchall()
        result=self.run_import('--apply')
        self.assertEqual(result['history_import']['mail_native_existing_ids'],1)
        with sqlite3.connect(self.dbpath) as db:
            self.assertEqual(db.execute('SELECT * FROM messages').fetchall(),original)
            self.assertEqual(db.execute('SELECT count(*) FROM history_mail_attachments').fetchone()[0],1)

    def test_checksum_failure_no_changes(self):
        with sqlite3.connect(self.stagepath) as db:
            db.execute("UPDATE source_mails SET raw_eml=?", (b'corrupt',))
        original=self.dbpath.read_bytes()
        with contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
            self.run_import('--apply')
        self.assertEqual(self.dbpath.read_bytes(),original)

    def test_new_stage_refused(self):
        self.run_import('--apply')
        with sqlite3.connect(self.stagepath) as db:
            db.execute("UPDATE metadata SET value=? WHERE key='takeout.md'", ((SAMPLE+'\n').encode(),))
        with contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
            self.run_import()

    def test_missing_stage_does_not_create_database(self):
        missing=self.path/'missing.sqlite3'
        with contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
            history_merge.run(['--db',str(self.dbpath),'--history',str(missing)])
        self.assertFalse(missing.exists())

    def test_unlinked_and_ambiguous_rows(self):
        chats={}
        conversations=dsgvo_parse(self.takeout)
        rows=list(history_merge.takeout_rows('source',conversations,chats,{}))
        self.assertEqual([r[8] for r in rows],['unlinked_chat','unlinked_chat','empty'])
        self.assertEqual(len({r[9] for r in rows}),1)
        self.assertTrue(all(r[11]=='unknown' for r in rows))


def dsgvo_parse(path):
    import dsgvo
    return dsgvo.parse_takeout(path)
