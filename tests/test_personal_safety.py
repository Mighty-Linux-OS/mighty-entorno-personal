# SPDX-License-Identifier: GPL-3.0-or-later
"""Failure and recovery regressions, using disposable homes and invented files."""
import ctypes
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/personal'))
import backup
import operations


def fixture_crypt(source, output, password, decrypt=False):
    if password != 'invented':
        raise ValueError('Wrong fixture password')
    shutil.copyfile(source, output)


class PersonalSafety(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / 'source'
        self.dest = self.root / 'destination'
        self.home.mkdir()
        self.dest.mkdir()
        (self.home / '.bashrc').write_text('invented new bash')
        (self.home / '.gitconfig').write_text('invented new git')
        self.archive = self.root / 'settings.gpg'
        self.crypt = patch.object(backup, 'crypt', side_effect=fixture_crypt)
        self.crypt.start()
        self.addCleanup(self.crypt.stop)

    def export(self, categories=('config',)):
        backup.export_backup(self.home, self.archive, 'invented', categories)

    def test_export_without_hard_links_and_exclusive_fallback(self):
        with patch.object(os, 'link', side_effect=OSError(errno.EOPNOTSUPP, 'fixture')):
            self.export()
        self.assertTrue(self.archive.is_file())
        existing = self.archive.read_bytes()
        with patch.object(operations.ctypes, 'CDLL', return_value=object()):
            with self.assertRaises(FileExistsError):
                operations.publish(self.home / '.bashrc', self.archive)
        self.assertEqual(existing, self.archive.read_bytes())
        copied = self.root / 'fallback.gpg'
        with patch.object(operations.ctypes, 'CDLL', return_value=object()):
            operations.publish(self.archive, copied)
        self.assertEqual(existing, copied.read_bytes())

    def test_fallback_failure_removes_only_its_own_partial_file(self):
        output = self.root / 'failed.gpg'
        with patch.object(operations.ctypes, 'CDLL', return_value=object()), \
             patch.object(operations, 'checkpoint', side_effect=OSError(errno.ENOSPC, 'fixture disk full')):
            with self.assertRaises(OSError):
                operations.publish(self.home / '.bashrc', output)
        self.assertFalse(output.exists())

    def test_interrupted_restore_has_whole_files_and_can_be_undone(self):
        self.export()
        (self.dest / '.bashrc').write_text('invented old bash')
        original_write = backup.atomic_write
        def fail_second(path, data, mode=0o600):
            if Path(path) == self.dest / '.gitconfig':
                raise OSError(errno.ENOSPC, 'fixture disk full')
            return original_write(path, data, mode)
        with patch.object(backup, 'atomic_write', side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, 'recovery record'):
                backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True, True)
        self.assertEqual((self.dest / '.bashrc').read_text(), 'invented new bash')
        self.assertFalse((self.dest / '.gitconfig').exists())
        record = next((self.dest / '.mighty-personal-recovery').glob('*/record.json'))
        review = backup.undo_restore(self.dest, record)
        self.assertEqual(review['files'], 1)
        backup.undo_restore(self.dest, record, True, review['review_token'])
        self.assertEqual((self.dest / '.bashrc').read_text(), 'invented old bash')
        self.assertFalse((self.dest / '.gitconfig').exists())

    def test_atomic_replacement_failure_preserves_previous_file(self):
        path = self.dest / '.bashrc'
        path.write_text('whole original')
        with patch.object(operations.os, 'replace', side_effect=OSError(errno.ENOSPC, 'fixture')):
            with self.assertRaises(OSError):
                operations.atomic_write(path, b'whole replacement')
        self.assertEqual(path.read_text(), 'whole original')
        self.assertFalse(list(self.dest.glob('.mighty-write-*')))

    def test_repeated_restore_keeps_independent_recovery_copies(self):
        self.export()
        (self.dest / '.bashrc').write_text('first old file')
        first = backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True, True)
        (self.dest / '.bashrc').write_text('second old file')
        second = backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True, True)
        self.assertNotEqual(first['recovery_record'], second['recovery_record'])
        backup.undo_restore(self.dest, second['recovery_record'], True)
        self.assertEqual((self.dest / '.bashrc').read_text(), 'second old file')
        self.assertEqual((self.dest / '.bashrc.before-mighty-restore').read_text(), 'first old file')

    def test_later_edits_block_undo_before_any_mutation(self):
        self.export()
        result = backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True)
        (self.dest / '.gitconfig').write_text('later user edit')
        with self.assertRaisesRegex(ValueError, 'changed afterwards'):
            backup.undo_restore(self.dest, result['recovery_record'], True)
        self.assertTrue((self.dest / '.bashrc').exists())
        self.assertEqual((self.dest / '.gitconfig').read_text(), 'later user edit')

    def test_cooperative_lock_and_cancellation_leave_source_untouched(self):
        with operations.home_lock(self.home):
            with self.assertRaisesRegex(RuntimeError, 'Another'):
                self.export()
        cancel = threading.Event()
        cancel.set()
        with operations.job(cancel):
            with self.assertRaises(operations.Cancelled):
                self.export()
        self.assertFalse(self.archive.exists())
        self.assertEqual((self.home / '.bashrc').read_text(), 'invented new bash')

    def test_hidden_merge_and_explicit_undo(self):
        (self.home / '.hidden').write_text('R\nZotero\n')
        (self.dest / '.hidden').write_text('Other\nR\n')
        self.export()
        result = backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True, True)
        self.assertEqual((self.dest / '.hidden').read_text(), 'Other\nR\nZotero\n')
        backup.undo_restore(self.dest, result['recovery_record'], True)
        self.assertEqual((self.dest / '.hidden').read_text(), 'Other\nR\n')

    def test_xdg_settings_are_exported_under_portable_names(self):
        config = self.home / 'preferences'
        config.mkdir()
        (config / 'starship.toml').write_text('invented setting')
        with patch.object(Path, 'home', return_value=self.home), \
             patch.dict(os.environ, {'XDG_CONFIG_HOME': str(config)}):
            self.export()
        result = backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True)
        self.assertTrue(result['applied'])
        self.assertEqual((self.dest / '.config/starship.toml').read_text(), 'invented setting')

    def test_wrong_password_or_truncation_does_not_write_destination(self):
        self.export()
        with self.assertRaises(ValueError):
            backup.restore_backup(self.archive, self.dest, 'wrong', ['config'], True)
        self.archive.write_bytes(b'truncated invented archive')
        import tarfile
        with self.assertRaises(tarfile.ReadError):
            backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True)
        self.assertFalse(list(self.dest.iterdir()))

    def test_open_reports_unreadable_file_and_gpg_failure_separately(self):
        with self.assertRaises(backup.BackupReadError):
            backup.open_backup(self.archive, 'invented', self.dest)
        self.archive.write_bytes(b'invented ciphertext fixture')
        with patch.object(backup, 'crypt', side_effect=backup.CommandError('gpg failed')):
            with self.assertRaises(backup.BackupDecryptError):
                backup.open_backup(self.archive, 'invented', self.dest)
        self.assertFalse(list(self.dest.iterdir()))

    def test_repeated_gnome_dumps_use_new_destination(self):
        def metadata(home, categories, dest, conda_envs=None, pin_folders=()):
            path = dest / 'gnome/0.ini'
            path.parent.mkdir(parents=True)
            path.write_bytes(b'[interface]\nclock-show-seconds=true\n')
            return {'gnome/0.ini': path.read_bytes()}
        with patch.object(backup, 'export_metadata', side_effect=metadata):
            self.export(['gnome'])
        first = backup.restore_backup(self.archive, self.dest, 'invented', ['gnome'], True)
        second = backup.restore_backup(self.archive, self.dest, 'invented', ['gnome'], True)
        self.assertNotEqual(first['gnome_dump'], second['gnome_dump'])
        self.assertTrue((Path(first['gnome_dump']) / '0.ini').is_file())
        self.assertTrue((Path(second['gnome_dump']) / '0.ini').is_file())

    def test_abrupt_process_exit_keeps_a_durable_recovery_record(self):
        self.export()
        (self.dest / '.bashrc').write_text('before abrupt exit')
        program = """
import os, shutil, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import backup
root, archive, destination = map(Path, sys.argv[2:])
tempfile.tempdir = str(root)
backup.crypt = lambda source, output, password, decrypt=False: shutil.copyfile(source, output)
original = backup.atomic_write
def exit_after_first(path, data, mode=0o600):
    original(path, data, mode)
    if Path(path) == destination / '.bashrc':
        os._exit(99)
backup.atomic_write = exit_after_first
backup.restore_backup(archive, destination, 'invented', ['config'], True, True)
"""
        process = subprocess.run([sys.executable, '-c', program, str(Path(backup.__file__).parent),
                                  str(self.root), str(self.archive), str(self.dest)], capture_output=True)
        self.assertEqual(process.returncode, 99, process.stderr.decode())
        record = next((self.dest / '.mighty-personal-recovery').glob('*/record.json'))
        self.assertEqual(json.loads(record.read_text())['status'], 'running')
        backup.undo_restore(self.dest, record, True)
        self.assertEqual((self.dest / '.bashrc').read_text(), 'before abrupt exit')
        self.assertFalse((self.dest / '.gitconfig').exists())

    def test_bookmarks_remap_home_and_preserve_current_labels(self):
        source_bookmarks = self.home / '.config/gtk-3.0/bookmarks'
        source_bookmarks.parent.mkdir(parents=True)
        source_bookmarks.write_text((self.home / 'Documents').as_uri() + ' Source label\n')
        target_bookmarks = self.dest / '.config/gtk-3.0/bookmarks'
        target_bookmarks.parent.mkdir(parents=True)
        target_bookmarks.write_text((self.dest / 'Documents').as_uri() + ' Current label\n')
        self.export()
        backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True, True)
        self.assertEqual(target_bookmarks.read_text(), (self.dest / 'Documents').as_uri() + ' Current label\n')

    def test_pin_restore_is_explicit_and_skips_missing_folders(self):
        (self.home / 'Pinned').mkdir()
        calls = []
        def gio(argv, **kwargs):
            calls.append(argv)
            return b'  metadata::mighty-pinned: true\n' if 'info' in argv else b''
        with patch.object(backup, 'run', side_effect=gio):
            backup.export_backup(self.home, self.archive, 'invented', ['config'], pin_folders=['Pinned'])
            backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True)
            self.assertFalse(any('set' in call for call in calls))
            result = backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True, apply_pins=True)
            self.assertEqual(result['skipped'], ['Pinned'])
            (self.dest / 'Pinned').mkdir()
            backup.restore_backup(self.archive, self.dest, 'invented', ['config'], True, apply_pins=True)
        self.assertTrue(any('set' in call and 'metadata::mighty-pinned' in call for call in calls))

    def test_custom_pass_store_is_normalized_for_the_new_home(self):
        store = self.home / 'vault'
        store.mkdir()
        (store / '.gpg-id').write_text('INVENTED-FINGERPRINT')
        # Inventory covers the store. Key export itself is tested with real disposable GPG keys.
        with patch.object(Path, 'home', return_value=self.home), \
             patch.dict(os.environ, {'PASSWORD_STORE_DIR': str(store)}):
            result = backup.inventory(self.home, ['gpg-pass'])
        self.assertEqual(result['files']['.password-store/.gpg-id']['source'], 'vault/.gpg-id')


if __name__ == '__main__':
    unittest.main()
