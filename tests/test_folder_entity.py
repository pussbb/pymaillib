# -*- coding: utf-8 -*-
"""
    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import unittest

from pymaillib.imap.entity.folder import ImapFolder
from pymaillib.imap.exceptions import ImapRuntimeError


class FolderTest(unittest.TestCase):

    def test_build_with_attributes(self):
        folder = ImapFolder.build(
            b'(\\HasChildren \\X-DirectRef=0001 \\X-Total-Msgs=5 '
            b'\\X-Unseen-Msgs=2 \\X-ModDate=20151029) "/" "Sent Items"')
        self.assertEqual(folder.name, 'Sent Items')
        self.assertEqual(folder.delimiter, '/')
        self.assertEqual(folder.total, 5)
        self.assertEqual(folder.unseen, 2)
        self.assertEqual(folder.modified, b'20151029')
        self.assertEqual(folder.direct_ref, b'0001')
        self.assertTrue(folder.selectable)
        self.assertTrue(folder.editable)

    def test_noselect(self):
        folder = ImapFolder.build(b'(\\NoSelect) "/" "Other Users"')
        self.assertFalse(folder.selectable)
        self.assertFalse(folder.editable)

    def test_inbox_is_special(self):
        folder = ImapFolder.build(b'() "/" INBOX')
        self.assertTrue(folder.special_folder)
        self.assertFalse(folder.editable)

    def test_stats_override_attributes(self):
        folder = ImapFolder.build(b'(\\X-Total-Msgs=1 \\X-Unseen-Msgs=1) '
                                  b'"/" f')
        folder.stats = {'EXISTS': 10, 'UNSEEN': 4}
        self.assertEqual((folder.total, folder.unseen), (10, 4))

    def test_direct_ref_is_stable(self):
        a = ImapFolder.build(b'() "/" f')
        b = ImapFolder.build(b'() "/" f')
        self.assertEqual(a.direct_ref, b.direct_ref)
        self.assertNotEqual(a.direct_ref,
                            ImapFolder.build(b'() "/" g').direct_ref)

    def test_parent(self):
        self.assertEqual(ImapFolder('a/b', '/', {}).parent().name, 'a')
        self.assertIsNone(ImapFolder('a', '/', {}).parent())

    def test_name_with_utf7(self):
        folder = ImapFolder.build('() "/" "Entw&APw-rfe"'.encode())
        self.assertEqual(folder.name, 'Entwürfe')
        self.assertEqual(folder.imap_name(), b'Entw&APw-rfe')

    def test_quoted_name_with_escapes(self):
        folder = ImapFolder.build(b'() "/" "say \\"hi\\" \\\\ ok"')
        self.assertEqual(folder.name, 'say "hi" \\ ok')

    def test_escape_name(self):
        self.assertEqual(ImapFolder.escape_name('INBOX'), b'INBOX')
        self.assertEqual(ImapFolder.escape_name('Sent Items'),
                         b'"Sent Items"')
        self.assertEqual(ImapFolder.escape_name('a"b'), b'"a\\"b"')
        self.assertEqual(ImapFolder.escape_name('a\\b/c'), b'"a\\\\b/c"')

    def test_build_folder_name(self):
        parent = ImapFolder('INBOX', '/', {})
        self.assertEqual(ImapFolder.build_folder_name('sub', parent),
                         b'"INBOX/sub"')
        self.assertEqual(ImapFolder.build_folder_name('a b'), b'"a b"')
        self.assertEqual(ImapFolder.build_folder_name(b'bytes'), b'bytes')

    def test_empty_name_is_not_allowed(self):
        with self.assertRaises(AssertionError):
            ImapFolder('', '/', {})
        with self.assertRaises(AssertionError):
            ImapFolder('a', '', {})

    def test_build_garbage(self):
        with self.assertRaises(ImapRuntimeError):
            ImapFolder.build(b'garbage')

    def test_dump(self):
        dump = ImapFolder.build(b'() "/" INBOX').dump()
        self.assertEqual(dump['name'], 'INBOX')
        self.assertFalse(dump['editable'])
        self.assertIn('INBOX', repr(ImapFolder.build(b'() "/" INBOX')))
