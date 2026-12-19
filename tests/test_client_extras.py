# -*- coding: utf-8 -*-
"""
    Less common paths of the client: servers without optional extensions,
    vendor commands, debug output, every search criteria.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import contextlib
import imaplib
import io
import warnings

from pymaillib.imap.entity.folder import ImapFolder
from pymaillib.imap.exceptions.base import ImapUnsupportedCommand, \
    ImapObjectNotFound
from pymaillib.imap.query.builders.search import SearchQueryBuilder
from tests.base import MockServerTestCase, make_message

INBOX = ImapFolder(b'INBOX', b'/', {})


class ExtensionsTest(MockServerTestCase):

    def setUp(self):
        super().setUp()
        self.server.add_message('INBOX', make_message('first'))

    def test_server_without_unselect(self):
        self.server.capabilities = ('IMAP4rev1',)
        client = self.connect()
        self.assertFalse(client.supports('UNSELECT'))
        with client:
            client.select_folder(INBOX)
            with self.assertRaises(ImapUnsupportedCommand):
                client.un_select_folder()
            # falls back to CLOSE
            client.release_current_folder()
        self.assertIn('CLOSE', self.server.commands)

    def test_server_without_namespace_and_id(self):
        self.server.capabilities = ('IMAP4rev1',)
        client = self.connect()  # must not fail because of the ID command
        self.assertIsNone(client.server_info)
        self.assertNotIn('ID', self.server.commands)
        with client:
            self.assertEqual([f.name for f in client.folders()], ['INBOX'])

    def test_scalix_id(self):
        self.server.capabilities = ('IMAP4rev1', 'X-SCALIX-1')
        self.server.hooks['X-SCALIX-ID'] = lambda s, tag, args: (
            b'* X-SCALIX-ID ("name" "Scalix" "version" "11.4")\r\n' +
            tag.encode() + b' OK done\r\n')
        client = self.connect()
        self.assertTrue(client.supports('X-SCALIX-ID'))
        with client:
            info = client.scalix_id()
        self.assertEqual(info[b'name'], b'Scalix')
        self.assertEqual(info[b'version'], b'11.4')

    def test_scalix_id_not_supported(self):
        client = self.connect()
        with client:
            with self.assertRaises(ImapUnsupportedCommand):
                client.scalix_id()

    def test_capability_in_login_response_is_used(self):
        self.server.capabilities = ('IMAP4rev1', 'MYEXTENSION')
        client = self.connect()
        self.assertTrue(client.supports('MYEXTENSION'))

    def test_proxy_noop_and_check(self):
        client = self.connect()
        with client:
            client.select_folder(INBOX)
            client.noop()
            client.check()

    def test_failing_id_command_does_not_break_connection(self):
        self.server.hooks['ID'] = lambda s, tag, args: (
            tag + ' NO not today\r\n').encode()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            client = self.connect()
        self.assertTrue(client.opened)
        self.assertIsNone(client.server_info)
        self.assertTrue([w for w in caught if 'server info' in str(w.message)])

    def test_proxy_unknown_attribute(self):
        client = self.connect()
        with self.assertRaises(AttributeError):
            client.no_such_method
        with self.assertRaises(AttributeError):
            client._private

    def test_debug_output_does_not_break_anything(self):
        buffer = io.StringIO()
        old = imaplib.Debug
        imaplib.Debug = 6
        self.addCleanup(setattr, imaplib, 'Debug', old)
        with contextlib.redirect_stdout(buffer), \
                contextlib.redirect_stderr(buffer), \
                warnings.catch_warnings():
            warnings.simplefilter('ignore')
            client = self.connect()
            with client:
                client.select_folder(INBOX)
                self.assertEqual(len(list(client.folders())), 1)
        self.assertIn('done in', buffer.getvalue())
        self.assertIn('Lock acquired', buffer.getvalue())

    def test_exception_inside_context_is_reported(self):
        client = self.connect()
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            with self.assertRaises(ValueError):
                with client:
                    raise ValueError('boom')
        self.assertIn('boom', buffer.getvalue())
        # lock is released
        with client:
            self.assertTrue(list(client.folders()))

    def test_folder_by_name_for_missing_folder_with_special_chars(self):
        client = self.connect()
        with client:
            with self.assertRaises(ImapObjectNotFound):
                client.folder_by_name('no "such" \\ folder')


class EverySearchCriteriaTest(MockServerTestCase):
    """The mock server rejects unknown keys, so every builder method must
    produce a valid IMAP search key"""

    NO_ARGUMENTS = ['all', 'answered', 'deleted', 'draft', 'flagged', 'new',
                    'old', 'recent', 'seen', 'unanswered', 'undeleted',
                    'undrfat', 'unflagged', 'unseen']
    WITH_ARGUMENT = {
        'bcc': 'x', 'before': '01-Jan-2020', 'body': 'x', 'cc': 'x',
        'from_': 'x', 'keyword': 'x', 'larger': 10, 'on': '01-Jan-2020',
        'sent_before': '01-Jan-2020', 'sent_on': '01-Jan-2020',
        'sent_since': '01-Jan-2020', 'since': '01-Jan-2020', 'smaller': 10,
        'subject': 'x', 'text': 'x', 'to': 'x', 'uid': '1:*',
        'unkeyword': 'x', 'not_': 'SEEN',
    }

    def setUp(self):
        super().setUp()
        self.server.add_message('INBOX', make_message('first'))
        self.client = self.connect()

    def search(self, query):
        with self.client as client:
            client.select_folder(INBOX)
            return list(client.search(query))

    def test_no_argument_criteria(self):
        for name in self.NO_ARGUMENTS:
            with self.subTest(name):
                query = SearchQueryBuilder()
                getattr(query, name)()
                self.assertIsInstance(self.search(query), list)

    def test_criteria_with_an_argument(self):
        for name, value in self.WITH_ARGUMENT.items():
            with self.subTest(name):
                query = SearchQueryBuilder()
                getattr(query, name)(value)
                self.assertIsInstance(self.search(query), list)

    def test_header_criteria(self):
        query = SearchQueryBuilder().header('Subject', 'first')
        self.assertEqual(self.search(query), [1])

    def test_or_criteria(self):
        query = SearchQueryBuilder().or_('SEEN', 'UNSEEN')
        self.assertEqual(self.search(query), [1])

    def test_values_with_quotes(self):
        query = SearchQueryBuilder().subject('say "hi" \\ there')
        self.assertEqual(self.search(query), [])
