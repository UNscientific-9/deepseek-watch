import json
import os
import unittest

from pipeline import evidence
from pipeline.tests.support import cleanup, temp_dir


class EventArchiveLogicalTotals(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir('archive-physical-accounting-')
        self.addCleanup(cleanup, self.root)
        old = evidence.root()
        self.addCleanup(setattr, evidence, 'ROOT', old)
        evidence.configure(self.root)
        self.archive = evidence.bundle_path('archive-test')
        self.archive.mkdir(parents=True)
        self.meta = self.archive / 'bundle.json'
        self.meta.write_text(json.dumps({'hardlinked': 2, 'copied': 1}))
        self.source = self.archive / '原件.txt'
        self.source.write_bytes(b'1234567')
        self.sub = self.archive / 'sub'
        self.sub.mkdir()
        (self.sub / 'data').write_bytes(b'abc')

    def check(self, files, size):
        info = evidence.bundle_info('archive-test')
        self.assertEqual((info['files'], info['bytes']), (files, size))
        self.assertEqual(evidence._dir_bytes(self.archive), size)
        self.assertEqual(evidence._bundle_bytes(self.archive), size)
        self.assertEqual((info['hardlinked'], info['copied']), (2, 1))
        self.assertFalse(evidence.bundle_info('missing')['exists'])

    def test_root_counts_and_recounts_content(self):
        self.check(3, self.meta.stat().st_size + 10)
        self.source.write_bytes(b'new')
        self.check(3, self.meta.stat().st_size + 6)
        self.source.unlink()
        self.check(2, self.meta.stat().st_size + 3)

    @unittest.skipUnless(os.name == 'posix', 'POSIX links and named pipes')
    def test_per_path_hardlink_but_not_links_or_pipe(self):
        os.link(self.source, self.sub / 'copy')
        for name, target in [('file-link', self.source), ('dir-link', self.sub),
                             ('dangling', self.archive / 'absent')]:
            (self.archive / name).symlink_to(target)
        os.mkfifo(self.archive / 'local-fifo')
        self.check(4, self.meta.stat().st_size + 17)

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() != 0, 'requires unprivileged POSIX')
    def test_unreadable_subtree_is_not_counted(self):
        self.sub.chmod(0)
        self.addCleanup(self.sub.chmod, 0o700)
        self.check(2, self.meta.stat().st_size + 7)

    def test_disposable_retention_uses_logical_size(self):
        old = evidence.bundles_root() / 'older.json.gz'
        old.write_bytes(b'old')
        os.utime(old, (1_000_000_000, 1_000_000_000))
        size = self.meta.stat().st_size + 10
        self.assertEqual(evidence.prune_bundles(max_bytes=size, max_age_days=0),
                         {'removed': 1, 'bytes': 3, 'kept': 1})
        self.check(3, size)
