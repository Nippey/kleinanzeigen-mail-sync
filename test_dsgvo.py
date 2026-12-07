import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import archive
import dsgvo

SAMPLE = """## Conversation Title: Sample item

Conversation Creation Date: 29 Oct 26 20:15 UTC

- **Your Name**: Example
- **Your Email**: example@example.invalid
- **Your Role in Conversation**: seller

### Messages

| Message Received Date | Message Text |
| --- | --- |
| 29 Oct 26 20:16 UTC | Hello<br>world |
| 29 Oct 26 20:15 UTC | Unknown |
| 29 Oct 26 20:15 UTC | |
---
"""


class TakeoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'takeout.md'
        self.path.write_text(SAMPLE, encoding='utf-8')
        self.db_path = Path(self.tmp.name) / 'archive.sqlite3'
        self.db = archive.db_open(self.db_path)
        self.addCleanup(self.db.close)
        self.meta = {'id': 'chat1', 'ad_title': 'Sample item', 'role': 'SELLER'}
        self.msg = {'date': '2026-10-29T21:16:45.167+0100',
                    'text': 'Hello\nworld', 'direction': 'received',
                    'raw': {'messageId': 'm1'}}
        archive.save(self.db, self.meta, [self.msg])

    def compare(self):
        chats, invalid = dsgvo.load_live(self.db)
        return dsgvo.compare(dsgvo.parse_takeout(self.path), chats, invalid)

    def test_unique_match_and_empty(self):
        r = self.compare()
        self.assertEqual(r['matched_messages'], 1)
        self.assertEqual(r['not_matched_messages'], 1)
        self.assertEqual(r['empty_messages'], 1)
        self.assertEqual(r['direction_received'], 1)
        self.assertEqual(r['partially_matched_chats'], 1)
        self.assertEqual(r['takeout_messages'], 3)

    def test_history_plan_separates_uncertain_rows(self):
        chats, _ = dsgvo.load_live(self.db)
        c=dsgvo.parse_takeout(self.path)[0]
        c.entries.append(dsgvo.Entry(c.entries[0].timestamp,'Different text'))
        plan=dsgvo.history_plan([c],chats)
        self.assertEqual(plan['dsgvo_exact_existing'],1)
        self.assertEqual(plan['dsgvo_candidate_linked_chat'],1)
        self.assertEqual(plan['dsgvo_possible_overlap_same_minute'],1)
        self.assertEqual(plan['dsgvo_empty_rows'],1)
        self.assertEqual(sum(v for k,v in plan.items() if not k.endswith('_chats')),4)
        self.assertEqual(dsgvo.history_plan([c,c],chats)['dsgvo_ambiguous_chat_rows'],6)

    def test_ambiguous_chat(self):
        archive.save(self.db, dict(self.meta, id='chat2'), [self.msg])
        r = self.compare()
        self.assertEqual(r['matched_messages'], 0)
        self.assertEqual(r['ambiguous_chats'], 1)
        self.assertEqual(r['ambiguous_messages'], 2)

    def test_repeated_message(self):
        archive.save(self.db, self.meta, [dict(self.msg, raw={'messageId':'m2'})])
        r = self.compare()
        self.assertEqual(r['ambiguous_messages'], 1)
        self.assertEqual(r['matched_messages'], 0)

    def test_read_only_cli(self):
        before = self.db_path.read_bytes()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(dsgvo.run([str(self.path), '--db', str(self.db_path), '--dry-run']), 0)
        self.assertEqual(before, self.db_path.read_bytes())
        self.assertNotIn('Hello', output.getvalue())
        self.assertEqual(json.loads(output.getvalue().split('\n',1)[1])['matched_messages'],1)

    def test_missing_db_not_created(self):
        missing = self.db_path.with_name('absent.sqlite3')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            dsgvo.run([str(self.path), '--db', str(missing)])
        self.assertFalse(missing.exists())

    def test_unknown_format_fails(self):
        self.path.write_text(SAMPLE + '\nunexpected', encoding='utf-8')
        with self.assertRaises(dsgvo.FormatError):
            dsgvo.parse_takeout(self.path)

    def test_duplicate_takeout_chat(self):
        self.path.write_text(SAMPLE + SAMPLE, encoding='utf-8')
        r = self.compare()
        self.assertEqual(r['ambiguous_chats'], 2)
        self.assertEqual(r['matched_messages'], 0)
