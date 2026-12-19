# -*- coding: utf-8 -*-
"""
    AUTHENTICATE (PLAIN, XOAUTH2, OAUTHBEARER), STARTTLS and reconnect of the
    blocking and the asyncio IMAP clients

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio
import shutil
import ssl
import tempfile
import unittest

from pymaillib.auth import oauthbearer_string, plain_string, xoauth2_string
from pymaillib.imap.aio import AsyncImapClient
from pymaillib.imap.client import ImapClient
from pymaillib.imap.entity.folder import ImapFolder
from pymaillib.imap.exceptions import ImapRuntimeError
from pymaillib.imap.exceptions.base import ImapAuthorizationException, \
    ImapConnectionLost, ImapUidValidityChanged, ImapClientAbort
from pymaillib.testing import MockImapServer
from pymaillib.user import OAuth2Credentials, UserCredentials
from tests.base import MockServerTestCase, make_message
from tests.test_transports import make_certificate

INBOX = ImapFolder(b'INBOX', b'/', {})
ARCHIVE = ImapFolder(b'Archive', b'/', {})


class SaslStringsTest(unittest.TestCase):

    def test_strings(self):
        self.assertEqual(plain_string('u', 'p'), b'\0u\0p')
        self.assertEqual(xoauth2_string('u@x', 't'),
                         b'user=u@x\x01auth=Bearer t\x01\x01')
        self.assertEqual(
            oauthbearer_string('u@x', 't', 'imap.x', 993),
            b'n,a=u@x,\x01host=imap.x\x01port=993\x01auth=Bearer t\x01\x01')
        self.assertIn(b'a=a=3Db=2Cc,', oauthbearer_string('a=b,c', 't'))

    def test_oauth_credentials(self):
        self.assertEqual(OAuth2Credentials('u', 'tok').token(), 'tok')
        counter = iter(range(10))
        credentials = OAuth2Credentials('u', lambda: 'tok%d' % next(counter))
        self.assertEqual(credentials.token(), 'tok0')
        self.assertEqual(credentials.password, 'tok1')


class AuthCase(MockServerTestCase):

    def setUp(self):
        super().setUp()
        self.server.tokens['user'] = 'tok3n'
        self.server.add_message('INBOX', make_message('one'))

    def client(self, credentials, **extra):
        client = ImapClient({**self.settings, **extra}, credentials)
        self.addCleanup(client.close)
        return client


class SyncAuthTest(AuthCase):

    def test_xoauth2(self):
        client = self.client(OAuth2Credentials('user', 'tok3n'))
        with client:
            self.assertEqual(len(client.messages(INBOX)), 1)
        self.assertEqual(self.server.sessions[0].user, 'user')
        self.assertIn('AUTHENTICATE', self.server.commands)
        self.assertNotIn('LOGIN', self.server.commands)

    def test_oauthbearer(self):
        client = self.client(OAuth2Credentials('user', 'tok3n'),
                             auth='OAUTHBEARER')
        with client:
            self.assertEqual(len(client.messages(INBOX)), 1)

    def test_token_is_asked_for_at_login(self):
        calls = []

        def token():
            calls.append(1)
            return 'tok3n'
        client = self.client(OAuth2Credentials('user', token))
        with client:
            client.noop()
        self.assertEqual(len(calls), 1)

    def test_wrong_token(self):
        for mechanism in ('XOAUTH2', 'OAUTHBEARER'):
            with self.assertRaises(ImapAuthorizationException):
                ImapClient({**self.settings, 'auth': mechanism},
                           OAuth2Credentials('user', 'wrong'))

    def test_plain(self):
        client = self.client(UserCredentials('user', 'secret'), auth='PLAIN')
        with client:
            client.noop()
        self.assertIn('AUTHENTICATE', self.server.commands)

    def test_wrong_plain_password(self):
        with self.assertRaises(ImapAuthorizationException):
            ImapClient({**self.settings, 'auth': 'PLAIN'},
                       UserCredentials('user', 'bad'))

    def test_mechanism_not_offered(self):
        self.server.auth_mechanisms = ('PLAIN',)
        with self.assertRaises(ImapAuthorizationException) as caught:
            ImapClient(self.settings,
                       OAuth2Credentials('user', 'tok3n'))
        self.assertIn('XOAUTH2', str(caught.exception))
        self.assertNotIn('AUTHENTICATE', self.server.commands)

    def test_wrong_combinations(self):
        with self.assertRaises(ImapAuthorizationException):
            ImapClient({**self.settings, 'auth': 'XOAUTH2'},
                       UserCredentials('user', 'secret'))
        with self.assertRaises(ImapAuthorizationException):
            ImapClient({**self.settings, 'auth': 'PLAIN'},
                       OAuth2Credentials('user', 'tok3n'))


class TlsCase(unittest.TestCase):

    def setUp(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, True)
        pair = make_certificate(directory)
        if not pair:
            self.skipTest('openssl is not available')
        self.cert, key = pair
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(self.cert, key)

    def start(self, **kwargs):
        server = MockImapServer(self.context, starttls=True, **kwargs).start()
        self.addCleanup(server.stop)
        server.add_message('INBOX', make_message('secret mail'))
        return server

    def settings(self, server, **extra):
        return {'host': server.host, 'port': server.port, 'timeout': 5,
                'cafile': self.cert, 'starttls': True, **extra}


class SyncStarttlsTest(TlsCase):

    def test_starttls_then_login(self):
        server = self.start(login_requires_tls=True)
        client = ImapClient(self.settings(server),
                            UserCredentials('user', 'secret'))
        self.addCleanup(client.close)
        with client:
            self.assertEqual(client.messages(INBOX)[0].subject,
                             'secret mail')
        # old imaplib asks CAPABILITY in its constructor
        commands = [c for c in server.sessions[0].commands
                    if c != 'CAPABILITY']
        self.assertEqual(commands[0], 'STARTTLS')
        self.assertLess(server.commands.index('STARTTLS'),
                        server.commands.index('LOGIN'))
        self.assertTrue(server.sessions[0].tls)

    def test_oauth_over_starttls(self):
        server = self.start(login_requires_tls=True,
                            tokens={'user': 'tok3n'})
        client = ImapClient(self.settings(server),
                            OAuth2Credentials('user', 'tok3n'))
        self.addCleanup(client.close)
        with client:
            self.assertEqual(len(client.messages(INBOX)), 1)

    def test_login_disabled_without_starttls(self):
        server = self.start(login_requires_tls=True)
        with self.assertRaises(ImapAuthorizationException) as caught:
            ImapClient(self.settings(server, starttls=False),
                       UserCredentials('user', 'secret'))
        self.assertIn('encrypted', str(caught.exception))
        # the password was not even sent
        self.assertNotIn('LOGIN', server.commands)

    def test_untrusted_certificate_stops_before_login(self):
        server = self.start()
        settings = self.settings(server)
        del settings['cafile']
        with self.assertRaises(ImapRuntimeError):
            ImapClient(settings, UserCredentials('user', 'secret'))
        self.assertNotIn('LOGIN', server.commands)

    def test_server_without_starttls_is_never_used_in_plain(self):
        server = MockImapServer().start()
        self.addCleanup(server.stop)
        with self.assertRaises(ImapRuntimeError) as caught:
            ImapClient({'host': server.host, 'port': server.port,
                        'starttls': True, 'timeout': 5},
                       UserCredentials('user', 'secret'))
        self.assertIn('STARTTLS', str(caught.exception))
        self.assertNotIn('LOGIN', server.commands)


class AsyncAuthTest(AuthCase):

    def run_async(self, coroutine):
        return asyncio.run(coroutine)

    def connect(self, credentials, **kwargs):
        return AsyncImapClient.open(self.server.host, self.server.port,
                                    credentials, **kwargs)

    def test_xoauth2_and_oauthbearer(self):
        async def scenario():
            for auth in (None, 'OAUTHBEARER'):
                client = await self.connect(
                    OAuth2Credentials('user', 'tok3n'), auth=auth)
                async with client:
                    self.assertTrue(client.authenticated)
                    self.assertEqual(len(await client.messages(INBOX)), 1)
        self.run_async(scenario())

    def test_plain(self):
        async def scenario():
            client = await self.connect(UserCredentials('user', 'secret'),
                                        auth='PLAIN')
            async with client:
                await client.noop()
        self.run_async(scenario())
        self.assertIn('AUTHENTICATE', self.server.commands)

    def test_failures(self):
        async def scenario():
            for credentials, auth in (
                    (OAuth2Credentials('user', 'wrong'), None),
                    (OAuth2Credentials('user', 'wrong'), 'OAUTHBEARER'),
                    (UserCredentials('user', 'bad'), 'PLAIN'),
                    (UserCredentials('user', 'bad'), None)):
                with self.assertRaises(ImapAuthorizationException):
                    await self.connect(credentials, auth=auth)
            self.server.auth_mechanisms = ('PLAIN',)
            with self.assertRaises(ImapAuthorizationException):
                await self.connect(OAuth2Credentials('user', 'tok3n'))
        self.run_async(scenario())

    def test_without_sasl_ir(self):
        async def scenario():
            client = await AsyncImapClient.connect(self.server.host,
                                                   self.server.port)
            async with client:
                client.capabilities.discard('SASL-IR')
                await client.authenticate('XOAUTH2', xoauth2_string(
                    'user', 'tok3n'))
                self.assertTrue(client.authenticated)
            client = await AsyncImapClient.connect(self.server.host,
                                                   self.server.port)
            async with client:
                client.capabilities.discard('SASL-IR')
                with self.assertRaises(ImapAuthorizationException):
                    await client.authenticate('XOAUTH2', xoauth2_string(
                        'user', 'wrong'))
                await client.noop()   # the exchange was finished properly
        self.run_async(scenario())


class AsyncStarttlsTest(TlsCase):

    def test_starttls(self):
        server = self.start(login_requires_tls=True)

        async def scenario():
            context = ssl.create_default_context(cafile=self.cert)
            client = await AsyncImapClient.open(
                server.host, server.port, UserCredentials('user', 'secret'),
                starttls=context)
            async with client:
                self.assertEqual(
                    (await client.messages(INBOX))[0].subject, 'secret mail')
        asyncio.run(scenario())
        self.assertLess(server.commands.index('STARTTLS'),
                        server.commands.index('LOGIN'))

    def test_login_is_refused_in_plain(self):
        server = self.start(login_requires_tls=True)

        async def scenario():
            client = await AsyncImapClient.connect(server.host, server.port)
            async with client:
                with self.assertRaises(ImapAuthorizationException):
                    await client.login('user', 'secret')
        asyncio.run(scenario())
        self.assertNotIn('LOGIN', server.commands)

    def test_untrusted_certificate(self):
        server = self.start()

        async def scenario():
            with self.assertRaises(ImapRuntimeError):
                await AsyncImapClient.connect(server.host, server.port,
                                              starttls=True)
        asyncio.run(scenario())

    def test_no_starttls_offered(self):
        server = MockImapServer().start()
        self.addCleanup(server.stop)

        async def scenario():
            with self.assertRaises(ImapRuntimeError):
                await AsyncImapClient.connect(server.host, server.port,
                                              starttls=True)
        asyncio.run(scenario())


def drop_connection(server, command: str):
    """The next ``command`` is answered with BYE, once"""
    def hook(session, tag, args):
        del server.hooks[command]
        session.closed = True
        return b'* BYE going down\r\n'
    server.hooks[command] = hook


class SyncReconnectTest(MockServerTestCase):

    def setUp(self):
        super().setUp()
        for i in range(3):
            self.server.add_message('INBOX', make_message('m%d' % i))
        self.server.mailbox('Archive')
        self.settings['reconnect_delay'] = 0

    def test_read_only_command_is_repeated(self):
        client = self.connect()
        with client:
            messages = client.messages(INBOX)
            drop_connection(self.server, 'UID')
            again = client.messages(INBOX)
            self.assertEqual([m.uid for m in again],
                             [m.uid for m in messages])
        self.assertEqual(len(self.server.sessions), 2)
        # the folder was selected again on the new connection
        self.assertIn('LOGIN', self.server.sessions[1].commands)
        self.assertIn('SELECT', self.server.sessions[1].commands)

    def test_search_and_list_are_repeated(self):
        from pymaillib.imap.query.builders.search import SearchQueryBuilder
        client = self.connect()
        with client:
            client.select_folder(INBOX)
            drop_connection(self.server, 'UID')
            self.assertEqual(
                list(client.search(SearchQueryBuilder().all(), uid=True)),
                [1, 2, 3])
            drop_connection(self.server, 'LIST')
            self.assertEqual([f.name for f in client.folders()],
                             ['Archive', 'INBOX'])
        self.assertEqual(len(self.server.sessions), 3)

    def test_commands_which_change_things_are_not_repeated(self):
        client = self.connect()
        with client:
            messages = client.messages(INBOX)
            drop_connection(self.server, 'UID')
            with self.assertRaises(Exception) as caught:
                client.add_flags(messages[0], '\\Seen')
            self.assertIsInstance(caught.exception, (ImapClientAbort, OSError))
            # nothing was done twice, nothing at all
            self.assertEqual(len(self.server.sessions), 1)
            # but the next command works on a new connection
            client.add_flags(messages[0], '\\Seen')
            self.assertTrue(messages[0].seen)
        self.assertEqual(len(self.server.sessions), 2)

    def test_stale_messages_after_reconnect(self):
        client = self.connect()
        with client:
            messages = client.messages(INBOX)
            drop_connection(self.server, 'UID')
            self.server.reset_mailbox('INBOX')
            self.server.add_message('INBOX', make_message('other mail'))
            client.messages(INBOX)    # reconnects, new UIDVALIDITY
            client.select_folder(ARCHIVE)
            with self.assertRaises(ImapUidValidityChanged):
                client.load(messages[0].headers)

    def test_gives_up(self):
        client = self.connect()
        with client:
            client.messages(INBOX)
            drop_connection(self.server, 'UID')
            self.server.stop()
            with self.assertRaises(ImapConnectionLost):
                client.messages(INBOX)

    def test_switched_off(self):
        self.settings['reconnect'] = 0
        client = self.connect()
        with client:
            client.messages(INBOX)
            drop_connection(self.server, 'UID')
            with self.assertRaises(Exception):
                client.messages(INBOX)
        self.assertEqual(len(self.server.sessions), 1)

    def test_login_is_repeated_with_a_new_token(self):
        self.server.tokens['user'] = 'tok1'
        tokens = iter(['tok1', 'tok2'])
        credentials = OAuth2Credentials('user', lambda: next(tokens))
        client = ImapClient(dict(self.settings), credentials)
        self.addCleanup(client.close)
        with client:
            client.messages(INBOX)
            self.server.tokens['user'] = 'tok2'     # the old one expired
            drop_connection(self.server, 'UID')
            self.assertEqual(len(client.messages(INBOX)), 3)

    def test_empty_result_is_still_a_result(self):
        client = self.connect()
        with client:
            client.select_folder(ARCHIVE)
            self.assertEqual(client.messages(ARCHIVE), [])


class AsyncReconnectTest(MockServerTestCase):

    def setUp(self):
        super().setUp()
        for i in range(3):
            self.server.add_message('INBOX', make_message('m%d' % i))
        self.server.mailbox('Archive')

    def open(self, **kwargs):
        return AsyncImapClient.open(
            self.server.host, self.server.port,
            UserCredentials('user', 'secret'), reconnect_delay=0, **kwargs)

    def test_read_only_command_is_repeated(self):
        async def scenario():
            async with await self.open() as client:
                await client.messages(INBOX)
                drop_connection(self.server, 'UID')
                messages = await client.messages(INBOX)
                self.assertEqual([m.uid for m in messages], [1, 2, 3])
                self.assertEqual(client.selected_folder, 'INBOX')
        asyncio.run(scenario())
        self.assertEqual(len(self.server.sessions), 2)
        self.assertIn('SELECT', self.server.sessions[1].commands)

    def test_changes_are_not_repeated(self):
        async def scenario():
            async with await self.open() as client:
                messages = await client.messages(INBOX)
                drop_connection(self.server, 'UID')
                with self.assertRaises(ImapConnectionLost):
                    await client.add_flags(messages[0], '\\Seen')
                self.assertEqual(len(self.server.sessions), 1)
                await client.add_flags(messages[0], '\\Seen')
                self.assertTrue(messages[0].seen)
        asyncio.run(scenario())
        self.assertEqual(len(self.server.sessions), 2)

    def test_fetch_stream_is_repeated_only_before_the_first_item(self):
        async def scenario():
            async with await self.open() as client:
                await client.select(INBOX)
                drop_connection(self.server, 'UID')
                got = [m async for m in client.iter_messages(INBOX)]
                self.assertEqual(len(got), 3)
        asyncio.run(scenario())

    def test_gives_up(self):
        async def scenario():
            async with await self.open(reconnect=2) as client:
                await client.noop()
                drop_connection(self.server, 'NOOP')
                self.server.stop()
                with self.assertRaises(ImapConnectionLost):
                    await client.noop()
        asyncio.run(scenario())

    def test_not_opened_by_open_is_not_restored(self):
        async def scenario():
            client = await AsyncImapClient.connect(self.server.host,
                                                   self.server.port)
            async with client:
                await client.login('user', 'secret')
                drop_connection(self.server, 'NOOP')
                with self.assertRaises(ImapConnectionLost):
                    await client.noop()
        asyncio.run(scenario())

    def test_failed_select_forgets_the_old_folder(self):
        async def scenario():
            async with await self.open() as client:
                await client.select(INBOX)
                with self.assertRaises(Exception):
                    await client.select('Nowhere')
                self.assertIsNone(client.selected_folder)
        asyncio.run(scenario())

    def test_oversized_literal_closes_the_connection(self):
        from pymaillib.imap.exceptions.base import ImapLiteralTooLarge

        async def scenario():
            async with await self.open() as client:
                client.max_literal_size = 10
                message = (await client.messages(INBOX))[0]
                with self.assertRaises(ImapLiteralTooLarge):
                    await client.load(message.raw)
                self.assertTrue(client.closed)
        asyncio.run(scenario())


if __name__ == '__main__':
    unittest.main()
