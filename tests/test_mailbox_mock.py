# -*- coding: utf-8 -*-
"""
    UserMailbox against the mock IMAP server

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
from pymaillib.imap.exceptions.base import ImapAuthorizationException
from pymaillib.mailbox import UserMailbox
from pymaillib.settings import Config
from tests.base import MockServerTestCase, make_message


class UserMailboxMockTest(MockServerTestCase):

    def setUp(self):
        super().setUp()
        self.config = Config()
        self.config['imap'].update(host=self.server.host,
                                   port=self.server.port, timeout=5)
        self.server.add_message('INBOX', make_message('hi'))
        self.server.mailbox('Archive')

    def mailbox(self, password='secret'):
        box = UserMailbox('user', password, self.config)
        self.addCleanup(box.close)
        return box

    def test_mailboxes(self):
        folders = self.mailbox().mailboxes()
        self.assertEqual({f.name for f in folders.values()},
                         {'INBOX', 'Archive'})
        for dref, folder in folders.items():
            self.assertEqual(dref, folder.direct_ref)

    def test_imap_client_is_cached(self):
        box = self.mailbox()
        self.assertIs(box.imap(), box.imap())

    def test_imap_client_is_recreated_after_close(self):
        box = self.mailbox()
        first = box.imap()
        box.close_imap()
        self.assertFalse(first.opened)
        self.assertIsNot(box.imap(), first)

    def test_unselect(self):
        box = self.mailbox()
        with box.imap() as client:
            client.select_folder(client.folder_by_name('INBOX'))
        box.imap(unselect=True)
        self.assertIn('UNSELECT', self.server.commands)

    def test_wrong_password(self):
        with self.assertRaises(ImapAuthorizationException):
            self.mailbox('bad').imap()

    def test_clone(self):
        box = self.mailbox()
        clone = box.clone()
        self.assertTrue(box.check(clone.auth_data))
        self.assertIsNot(box.imap(), clone.imap())
        clone.close()

    def test_smtp_client(self):
        from pymaillib.smtp import SmtpClient
        mailbox = self.mailbox()
        self.assertIsInstance(mailbox.smtp(), SmtpClient)
        self.assertIs(mailbox.smtp(), mailbox.smtp())
        mailbox.close_smtp()

    def test_repr(self):
        self.assertIn('user', repr(self.mailbox()))
        self.assertEqual(str(self.mailbox()), repr(self.mailbox()))

    def test_referral_is_followed(self):
        """First server answers with a referral to the host which works"""
        calls = []

        def referral(session, tag, args):
            calls.append(args)
            if len(calls) == 1:
                return (tag + ' NO [REFERRAL imap://user;AUTH=PLAIN@'
                        '127.0.0.1/] Try the other server\r\n').encode()

        self.server.hooks['LOGIN'] = referral
        self.config['imap']['host'] = 'localhost'
        folders = self.mailbox().mailboxes()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.config['imap']['host'], '127.0.0.1')
        self.assertEqual(len(folders), 2)

    def test_referral_loop_gives_up(self):
        self.server.hooks['LOGIN'] = lambda session, tag, args: (
            tag + ' NO [REFERRAL imap://user;AUTH=PLAIN@127.0.0.1/] again\r\n'
        ).encode()
        with self.assertRaises(RecursionError):
            self.mailbox().imap()
