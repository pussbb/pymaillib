# -*- coding: utf-8 -*-
"""
    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import imaplib
from email.headerregistry import Address

from pymaillib.imap.entity.email_message import EmailMessage
from pymaillib.imap.query.builders.search import SearchQueryBuilder
from pymaillib.imap.query.builders.fetch import FetchQueryBuilder
from pymaillib.imap.query.builders.store import StoreQueryBuilder
from pymaillib.imap.client import ImapClient
from pymaillib.imap.commands import ImapBaseCommand
from pymaillib.imap.entity.folder import ImapFolder
from pymaillib.imap.entity.server import Namespaces
from pymaillib.imap.exceptions.base import ImapIllegalStateException, \
    ImapObjectNotFound, ImapClientError, ImapRuntimeError, \
    ImapAuthorizationException, ImapReferralsException, ImapInvalidArgument
from pymaillib.imap.exceptions.rfc5530 import ImapAlreadyExists, \
    ImapNoneExistent
from pymaillib.user import UserCredentials
from tests.base import BaseTestCase, MockServerTestCase, make_message, \
    MULTIPART

imaplib.Debug = 0


class ImapUnit(BaseTestCase):
    """Tests which do not need a server"""

    def test_init_imap_client(self):
        with self.assertRaises(TypeError):
            ImapClient()

    def test_parse_folder(self):
        #  I have not seen such response and it not by rfc
        #  (b'  "/" "Other Users"', '/', 'Other Users'),
        lines = [
            (b'(\\X-SpecialFolder=SentItems \\X-DirectRef=00011a035dc33e08 '
             b'\\X-ModDate=20151029071158 \\X-Total-Msgs=2 \\X-Unseen-Msgs=0) '
             b'"/" "Sent Items"', '/', 'Sent Items'),
            (b'(\\X-DirectRef=00011a0054a8e393 \\X-ModDate=20151029140200 '
             b'\\X-Total-Msgs=0 \\X-Unseen-Msgs=0) "/" INBOX', '/', 'INBOX'),
            (b'(\\NoSelect) "/rrer/ere" "Other Users"', '/rrer/ere', 'Other Users'),
            (b'(\\NoSelect) \'/\' "Other Users"', '/', 'Other Users'),
            (b'() "/" "Other Users"', '/', 'Other Users'),
            (b'(\\NoSelect) "/" 17.03.2002', '/', '17.03.2002'),
            (b'(\\NoInferiors \\Marked) "/" in', '/', 'in'),
            (b'(\\NoInferiors \\UnMarked) "/" todays-junk', '/', 'todays-junk'),
            (b'(\\HasNoChildren) "/" "Travel"', '/', 'Travel'),
            (b'(\\Noselect \\HasChildren) "/" "[Gmail]"', '/', '[Gmail]'),
            (b'(\\Noinferiors \\HasNoChildren) "." INBOX', '.', 'INBOX'),
            (b'(\\HasNoChildren \\Archive) "." Archive', '.', 'Archive'),
            (b'(\\HasNoChildren \\Drafts) "." Drafts', '.', 'Drafts'),
            (b'(\\HasNoChildren \\Junk) "." "Junk Mail"', '.', 'Junk Mail'),
            (b'(\\HasNoChildren \\Sent) "." "Sent Items"', '.', 'Sent Items'),
            (b'(\\HasNoChildren \\Trash) "." Trash', '.', 'Trash'),
        ]

        for line in lines:
            raw, path, name = line
            folder = ImapFolder.build(raw)
            self.assertEqual(folder.name, name)
            self.assertEqual(folder.delimiter, path)
            self.assertIsNotNone(folder.direct_ref)

        with self.assertRaises(ImapRuntimeError) as exp:
            ImapFolder.build(b'  "/" "Other Users"')

        self.assertIn('not enough values to unpack', str(exp.exception))

    def test_check_response(self):
        imap_cmd = ImapBaseCommand()
        with self.assertRaises(ImapAlreadyExists):
            imap_cmd.check_response(
                    'NO',
                    ['NO [ALREADYEXISTS] Mailbox "that" already exists',
                     b'[ALREADYEXISTS] Mailbox "that" already exists']
            )

        with self.assertRaises(ImapClientError):
            imap_cmd.check_response(
                    'NO',
                    ['NO FETCH invalid message set',
                     b'FETCH invalid message set']
            )



class Imap(MockServerTestCase):
    """ImapClient against pymaillib/testing/imap_server.py"""

    def setUp(self):
        super().setUp()
        self.server.add_message('INBOX', make_message('first'))
        self.server.add_message('INBOX', make_message('second'),
                                flags=['\\Seen'])
        self.server.add_message('INBOX', MULTIPART)
        self.server.mailbox('Archive')
        self.imap = self.connect()

    def inbox(self, client):
        folder = client.folder_by_name('INBOX')
        client.select_folder(folder)
        return folder

    def test_imap_connection_opened(self):
        self.assertTrue(self.imap.opened)

    def test_capabilities(self):
        self.assertIn('IMAP4REV1', self.imap.capabilities)
        self.assertTrue(self.imap.supports('NooP'))
        self.assertTrue(self.imap.supports('unselect'))
        self.assertFalse(self.imap.supports('SomeOtherThing'))

    def test_server_info(self):
        info = self.imap.server_info
        self.assertEqual(info.imap_name, 'MockIMAP')
        self.assertEqual(info.host, self.server.host)
        self.assertIn('MockIMAP', repr(self.imap))

    def test_settings_properties(self):
        self.assertEqual(self.imap.host, self.server.host)
        self.assertEqual(self.imap.port, self.server.port)
        self.assertFalse(self.imap.secure)
        self.assertIsNone(self.imap.keyfile)
        self.assertIsNone(self.imap.certfile)
        self.assertEqual(self.imap.timeout, 5)

    def test_bad_credentials(self):
        with self.assertRaises(ImapAuthorizationException):
            self.connect(password='wrong')

    def test_referral(self):
        with self.assertRaises(ImapReferralsException) as exp:
            self.connect(user='referral')
        self.assertIn('other.example.com', exp.exception.imap_url)

    def test_empty_host(self):
        with self.assertRaises(ImapInvalidArgument):
            ImapClient({'host': ''}, UserCredentials('a', 'b'))

    def test_connection_refused(self):
        self.server.stop()
        with self.assertRaises(ImapRuntimeError):
            self.connect()
        self.server = type(self.server)().start()  # for tearDown

    def test_imap_context(self):
        with self.assertRaises(ImapIllegalStateException):
            list(self.imap.folders())

    def test_nested_context(self):
        with self.imap as client:
            with client as same:
                self.assertIs(client, same)
                self.assertTrue(list(same.folders()))
            self.assertTrue(list(client.folders()))
        with self.assertRaises(ImapIllegalStateException):
            list(self.imap.folders())

    def test_close(self):
        self.imap.close()
        self.assertFalse(self.imap.opened)
        self.imap.close()  # second close is a noop

    def test_folder_list(self):
        with self.imap as client:
            folders = list(client.folders())
            self.assertEqual({f.name for f in folders}, {'INBOX', 'Archive'})
            for folder in client.folders():
                self.assertIsNotNone(folder.direct_ref)
                self.assertEqual(folder.delimiter, '/')

    def test_folder_list_pattern(self):
        self.server.mailbox('Archive/2015')
        with self.imap as client:
            names = {f.name for f in client.folders(pattern='Archive/*')}
            self.assertEqual(names, {'Archive/2015'})

    def test_imap_folder_by_name(self):
        with self.imap as client:
            self.assertRaises(ImapObjectNotFound, client.folder_by_name,
                              'non existing folder')

        with self.imap as client:
            self.assertIsNotNone(client.folder_by_name('INBOX'))
            self.assertRaises(ImapRuntimeError, client.folder_by_name, '')

    def test_folder_exists(self):
        with self.imap as client:
            self.assertTrue(client.folder_exists('INBOX'))
            self.assertTrue(client.folder_exists(client.folder_by_name(
                'Archive')))
            self.assertFalse(client.folder_exists('nope'))

    def test_imap_folder_manipulations(self):
        folder_name = 'test ывавы & &  " '
        renamed_folder_name = 'INBOX/renamed'
        with self.imap as client:
            if client.folder_exists(folder_name):
                client.delete_folder(client.folder_by_name(folder_name))

            folder = client.create_folder(folder_name)
            self.assertEqual(folder.name, folder_name)
            if client.folder_exists(renamed_folder_name):
                client.delete_folder(client.folder_by_name(renamed_folder_name))

            renamed = client.rename_folder(
                folder,
                'renamed',
                client.folder_by_name('INBOX')
            )
            self.assertEqual(renamed.name, renamed_folder_name)
            self.assertFalse(client.folder_exists(folder_name))
            client.delete_folder(renamed)
            self.assertFalse(client.folder_exists(renamed_folder_name))

    def test_create_existing_folder(self):
        with self.imap as client:
            client.create_folder('twice')
            with self.assertRaises(ImapAlreadyExists):
                client.create_folder('twice')

    def test_create_folder_with_parent(self):
        with self.imap as client:
            parent = client.folder_by_name('Archive')
            folder = client.create_folder('sub', parent)
            self.assertEqual(folder.name, 'Archive/sub')

    def test_delete_missing_folder(self):
        with self.imap as client:
            folder = client.create_folder('tmp')
            client.delete_folder(folder)
            with self.assertRaises(ImapNoneExistent):
                client.delete_folder(folder)

    def test_folder_stats(self):
        with self.imap as client:
            folder = client.folder_by_name('INBOX')
            stats = client.folder_stats(folder)
            self.assertEqual(stats['EXISTS'], 3)
            self.assertEqual(stats['UNSEEN'], 1)
            self.assertEqual(stats['UIDNEXT'], 4)
            self.assertIn(b'\\Seen', stats['FLAGS'])
            self.assertIs(client.update_folder_info(folder), folder)
            self.assertEqual(folder.stats['EXISTS'], 3)

    def test_select_missing_folder(self):
        with self.imap as client:
            with self.assertRaises(ImapNoneExistent):
                client.select_folder(ImapFolder(b'Missing', b'/', {}))

    def test_check_response(self):
        imap_cmd = ImapBaseCommand()
        with self.assertRaises(ImapAlreadyExists):
            imap_cmd.check_response(
                    'NO',
                    ['NO [ALREADYEXISTS] Mailbox "that" already exists',
                     b'[ALREADYEXISTS] Mailbox "that" already exists']
            )

        with self.assertRaises(ImapClientError):
            imap_cmd.check_response(
                    'NO',
                    ['NO FETCH invalid message set',
                     b'FETCH invalid message set']
            )

    def test_fetch(self):
        with self.imap as client:
            self.inbox(client)
            msgs = list(client.fetch(FetchQueryBuilder.all('1:*')))
            self.assertEqual(len(msgs), 3)

    def test_fetch_items(self):
        with self.imap as client:
            self.inbox(client)
            query = FetchQueryBuilder(uids='1:*')
            query.fetch_flags().fetch_envelope().fetch_rfc822_size()
            query.fetch_internal_date().fetch_body_structure()
            msgs = list(client.fetch(query))
            self.assertEqual([m.uid for m in msgs], [1, 2, 3])

    def test_proxy_function(self):
        with self.imap as client:
            self.assertIsNotNone(client.recent())

    def test_namespaces(self):
        with self.imap as client:
            namespaces = client.namespace()
            self.assertIsNotNone(namespaces)
            self.assertIsInstance(namespaces, Namespaces)

    def test_unselect(self):
        with self.imap as client:
            self.inbox(client)
            client.un_select_folder()
            self.inbox(client)
            client.release_current_folder()
        self.assertIn('UNSELECT', self.server.commands)

    def test_store(self):
        folder = ImapFolder(b'INBOX', b'/', {})
        query = StoreQueryBuilder(2)
        query.remove(r'\SEEN')
        with self.imap as client:
            client.select_folder(folder)
            res = list(client.store(query))
            self.assertIsNotNone(res)
            self.assertEqual(len(res), 1)
        self.assertNotIn('\\Seen', self.server.mailbox('INBOX').messages[1].flags)

    def test_search(self):
        folder = ImapFolder(b'INBOX', b'/', {})
        query = SearchQueryBuilder()
        query.seen()
        with self.imap as client:
            client.select_folder(folder)
            res = list(client.search(query))
            self.assertEqual(res, [2])

    def test_message_manipulation(self):
        msg = EmailMessage()
        msg['Subject'] = "Ayons asperges pour le déjeuner"
        msg['From'] = Address("Pepé Le Pew", "pepe", "example.com")
        msg['To'] = (Address("Penelope Pussycat", "penelope", "example.com"),
                     Address("Fabrette Pussycat", "fabrette", "example.com"))
        msg.set_content("""\
        Salut!

        Cela ressemble à un excellent recipie[1] déjeuner.

        [1] http://www.yummly.com/recipe/Roasted-Asparagus-Epicurious-203718

        --Pepé
        """)
        folder = ImapFolder(b'Inbox', b'/', {})
        with self.imap as client:
            client.select_folder(folder)
            msg = client.append_message(msg, folder)
            self.assertIsNotNone(msg)
            self.assertIsInstance(msg, EmailMessage)
            self.assertIsNotNone(msg.uid)
            # update message
            msg.replace_header('Subject', 'Renamed')
            old_uid = msg.uid
            client.update_message(msg, folder)
            self.assertIsNotNone(msg)
            self.assertIsInstance(msg, EmailMessage)
            self.assertIsNotNone(msg.uid)
            self.assertNotEqual(old_uid, msg.uid)
            client.delete_message(msg)
