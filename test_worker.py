import unittest
from unittest.mock import patch
import archive


class WorkerTest(unittest.TestCase):
    def test_backup_only(self):
        with patch('archive.backup') as backup, patch('imap_sync.automatic_sync') as sync:
            self.assertFalse(archive.backup_cycle('db',False))
            backup.assert_called_once_with('db')
            sync.assert_not_called()

    def test_sync_and_pause_only_imap(self):
        with patch('archive.backup') as backup, patch('imap_sync.automatic_sync') as sync:
            self.assertTrue(archive.backup_cycle('db',True))
            sync.side_effect=RuntimeError('test error')
            self.assertFalse(archive.backup_cycle('db',True))
            self.assertFalse(archive.backup_cycle('db',False))
            self.assertEqual(backup.call_count,3)
            self.assertEqual(sync.call_count,2)

    def test_api_failure_prevents_append(self):
        with patch('archive.backup',side_effect=RuntimeError), patch('imap_sync.automatic_sync') as sync:
            with self.assertRaises(RuntimeError):
                archive.backup_cycle('db',True)
            sync.assert_not_called()
