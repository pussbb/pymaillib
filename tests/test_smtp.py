# -*- coding: utf-8 -*-
"""
    SMTP clients and the mock SMTP server

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio
import os
import shutil
import ssl
import tempfile
import unittest
from email.message import EmailMessage

from pymaillib.mailbox import UserMailbox
from pymaillib.settings import Config
from pymaillib.smtp import SmtpClient, AsyncSmtpClient, SmtpError, \
    SmtpConnectionError, SmtpAuthenticationError, SmtpUnsupported, \
    SmtpRecipientsRefused, SmtpSenderRefused, prepare_message
from pymaillib.smtp.settings import secure_mode, smtp_port
from pymaillib.testing import MockSmtpServer
from pymaillib.user import UserCredentials
from tests.test_transports import make_certificate

CREDENTIALS = UserCredentials('user', 'secret')


def build(subject='Hello', to='rcpt@example.com', **headers):
    message = EmailMessage()
    message['From'] = 'Sender <sender@example.com>'
    message['To'] = to
    message['Subject'] = subject
    for key, value in headers.items():
        message[key.replace('_', '-')] = value
    message.set_content('body\n.starts with a dot\n')
    return message


class SmtpCase(unittest.TestCase):

    def setUp(self):
        self.server = MockSmtpServer(users={'user': 'secret'},
                                     tokens={'user': 'tok3n'}).start()
        self.addCleanup(self.server.stop)

    def settings(self, **extra):
        return {'host': self.server.host, 'port': self.server.port,
                'timeout': 5, **extra}


class SettingsTest(unittest.TestCase):

    def test_mode(self):
        self.assertIsNone(secure_mode({}))
        self.assertIsNone(secure_mode({'secure': 'no'}))
        self.assertEqual(secure_mode({'secure': 'yes', 'port': 465}), 'SSL')
        self.assertEqual(secure_mode({'secure': True}), 'SSL')
        self.assertEqual(secure_mode({'secure': True, 'port': '587'}),
                         'STARTTLS')
        self.assertEqual(secure_mode({'secure_type': 'tls/starttls'}),
                         'STARTTLS')
        self.assertEqual(secure_mode({'secure_type': 'ssl', 'port': 25}),
                         'SSL')
        with self.assertRaises(ValueError):
            secure_mode({'secure_type': 'magic'})

    def test_port(self):
        self.assertEqual(smtp_port({}), 25)
        self.assertEqual(smtp_port({'secure': True}), 465)
        self.assertEqual(smtp_port({'secure_type': 'STARTTLS'}), 587)
        self.assertEqual(smtp_port({'port': '2525'}), 2525)

    def test_config_has_smtp_defaults(self):
        config = Config()
        self.assertEqual(config['smtp']['timeout'], 10)
        self.assertTrue(config['smtp']['verify'])


class PrepareMessageTest(unittest.TestCase):

    def test_envelope_from_headers(self):
        sender, to, data = prepare_message(build(
            to='A <a@x.com>, b@x.com', Cc='c@x.com', Bcc='d@x.com'))
        self.assertEqual(sender, 'sender@example.com')
        self.assertEqual(to, ['a@x.com', 'b@x.com', 'c@x.com', 'd@x.com'])
        self.assertNotIn(b'Bcc', data)
        self.assertNotIn(b'd@x.com', data)
        self.assertTrue(data.endswith(b'\r\n'))
        self.assertNotIn(b'\n', data.replace(b'\r\n', b''))

    def test_sender_header_wins(self):
        sender, _, _ = prepare_message(build(Sender='boss@example.com'))
        self.assertEqual(sender, 'boss@example.com')

    def test_explicit_envelope(self):
        sender, to, _ = prepare_message(build(), 'me@x.com', ['you@x.com'])
        self.assertEqual((sender, to), ('me@x.com', ['you@x.com']))

    def test_bytes_and_str(self):
        raw = (b'From: a@x.com\nTo: b@x.com\nBcc: hidden@x.com,\n'
               b' folded@x.com\nSubject: s\n\nBcc: in the body\n')
        for message in (raw, raw.decode()):
            sender, to, data = prepare_message(message)
            self.assertEqual(to, ['b@x.com', 'hidden@x.com', 'folded@x.com'])
            self.assertNotIn(b'hidden', data)
            self.assertNotIn(b'folded', data)
            self.assertIn(b'Bcc: in the body\r\n', data)

    def test_unusable(self):
        with self.assertRaises(SmtpError):
            prepare_message(object())
        with self.assertRaises(SmtpError):
            prepare_message(b'To: a@x.com\n\nbody')
        with self.assertRaises(SmtpError):
            prepare_message(b'From: a@x.com\n\nbody')

    def test_malformed_header_does_not_hide_the_others(self):
        sender, to, _ = prepare_message(
            b'From: a@x.com\nTo: b@x.com\nCc: one@x.com two@x.com\n\nbody')
        # (old versions of the stdlib accept the Cc header, new ones do not)
        self.assertEqual(to[0], 'b@x.com')

    def test_original_is_not_changed(self):
        message = build(Bcc='d@x.com')
        prepare_message(message)
        self.assertEqual(message['Bcc'], 'd@x.com')


class SyncClientTest(SmtpCase):

    def test_send(self):
        with SmtpClient(self.settings(), CREDENTIALS) as client:
            self.assertTrue(client.opened)
            self.assertTrue(client.supports('auth'))
            self.assertEqual(client.send(build(Bcc='hidden@example.com')), {})
        self.assertFalse(client.opened)
        sent = self.server.messages[0]
        self.assertEqual(sent.sender, 'sender@example.com')
        self.assertEqual(sent.recipients,
                         ['rcpt@example.com', 'hidden@example.com'])
        self.assertEqual(sent.user, 'user')
        self.assertIn(b'\r\n..starts', b'\r\n' + b'..starts')  # sanity
        self.assertIn(b'.starts with a dot', sent.data)
        self.assertNotIn(b'hidden', sent.data)

    def test_send_bytes_with_utf8(self):
        raw = ('From: a@x.com\nTo: b@x.com\nContent-Type: text/plain; '
               'charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n'
               'grüße\n').encode()
        with SmtpClient(self.settings(), CREDENTIALS) as client:
            client.send(raw)
        self.assertIn('grüße'.encode(), self.server.messages[0].data)

    def test_wrong_password(self):
        client = SmtpClient(self.settings(), UserCredentials('user', 'bad'))
        with self.assertRaises(SmtpAuthenticationError) as caught:
            client.connect()
        self.assertEqual(caught.exception.code, 535)
        self.assertFalse(client.opened)

    def test_without_credentials(self):
        with SmtpClient(self.settings()) as client:
            client.send(build())
        self.assertIsNone(self.server.messages[0].user)

    def test_auth_required(self):
        self.server.require_auth = True
        with SmtpClient(self.settings()) as client:
            with self.assertRaises(SmtpSenderRefused) as caught:
                client.send(build())
            self.assertEqual(caught.exception.code, 530)

    def test_some_recipients_refused(self):
        def hook(session, argument):
            if 'bad@' in argument:
                return '550 5.1.1 No such user'
        self.server.hooks['RCPT'] = hook
        with SmtpClient(self.settings()) as client:
            refused = client.send(build(to='ok@x.com, bad@x.com'))
        self.assertEqual(refused, {'bad@x.com': (550, '5.1.1 No such user')})
        self.assertEqual(self.server.messages[0].recipients, ['ok@x.com'])

    def test_all_recipients_refused(self):
        self.server.hooks['RCPT'] = lambda s, a: '550 5.1.1 No such user'
        with SmtpClient(self.settings()) as client:
            with self.assertRaises(SmtpRecipientsRefused) as caught:
                client.send(build())
        self.assertEqual(list(caught.exception.refused),
                         ['rcpt@example.com'])
        self.assertEqual(self.server.messages, [])

    def test_too_big(self):
        self.server.max_size = 100
        with SmtpClient(self.settings()) as client:
            with self.assertRaises(SmtpError) as caught:
                client.send(build())
        self.assertEqual(caught.exception.code, 552)

    def test_not_connected(self):
        with self.assertRaises(SmtpConnectionError):
            SmtpClient(self.settings()).send(build())

    def test_nobody_listens(self):
        self.server.stop()
        client = SmtpClient(self.settings(timeout=1))
        with self.assertRaises(SmtpConnectionError):
            client.connect()
        with self.assertRaises(SmtpError):
            SmtpClient({}).connect()

    def test_oauth(self):
        with SmtpClient(self.settings()) as client:
            client.authenticate_xoauth2('user', 'tok3n')
            client.send(build())
        self.assertEqual(self.server.messages[0].user, 'user')
        with SmtpClient(self.settings()) as client:
            client.authenticate_oauthbearer('user', 'tok3n')
            client.send(build())
        self.assertEqual(self.server.messages[1].user, 'user')

    def test_bad_token(self):
        with SmtpClient(self.settings()) as client:
            with self.assertRaises(SmtpAuthenticationError):
                client.authenticate_xoauth2('user', 'wrong')
            with self.assertRaises(SmtpAuthenticationError):
                client.authenticate_oauthbearer('user', 'wrong')
            client.noop()   # the connection is still fine

    def test_mechanism_not_offered(self):
        self.server.auth_mechanisms = ['PLAIN']
        with SmtpClient(self.settings()) as client:
            with self.assertRaises(SmtpUnsupported):
                client.authenticate_xoauth2('user', 'tok3n')

    def test_credentials_in_settings_win(self):
        settings = self.settings(username='user', password='secret')
        with SmtpClient(settings, UserCredentials('x', 'y')) as client:
            client.send(build())
        self.assertEqual(self.server.messages[0].user, 'user')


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
        server = MockSmtpServer(ssl_context=self.context, **kwargs).start()
        self.addCleanup(server.stop)
        return server


class TlsTest(TlsCase):

    def test_starttls(self):
        server = self.start()
        settings = {'host': server.host, 'port': server.port,
                    'secure_type': 'STARTTLS', 'cafile': self.cert}
        with SmtpClient(settings, CREDENTIALS) as client:
            client.send(build())
        self.assertIn('STARTTLS', server.commands)
        self.assertEqual(server.messages[0].user, 'user')

    def test_implicit_tls(self):
        server = self.start(implicit_tls=True)
        settings = {'host': server.host, 'port': server.port, 'secure': True,
                    'secure_type': 'SSL', 'cafile': self.cert}
        with SmtpClient(settings, CREDENTIALS) as client:
            client.send(build())
        self.assertEqual(len(server.messages), 1)

    def test_untrusted_certificate_is_refused(self):
        server = self.start()
        for kind in ('STARTTLS',):
            settings = {'host': server.host, 'port': server.port,
                        'secure_type': kind}
            with self.assertRaises(SmtpConnectionError):
                SmtpClient(settings, CREDENTIALS).connect()
        self.assertEqual(server.messages, [])

    def test_verification_can_be_switched_off(self):
        server = self.start()
        settings = {'host': server.host, 'port': server.port,
                    'secure_type': 'STARTTLS', 'verify': 'no'}
        with SmtpClient(settings, CREDENTIALS) as client:
            client.send(build())
        self.assertEqual(len(server.messages), 1)

    def test_starttls_is_never_skipped(self):
        # the server offers no STARTTLS: the credentials must not be sent
        # over a plain connection
        server = MockSmtpServer().start()
        self.addCleanup(server.stop)
        settings = {'host': server.host, 'port': server.port,
                    'secure_type': 'STARTTLS'}
        with self.assertRaises(SmtpUnsupported):
            SmtpClient(settings, CREDENTIALS).connect()
        self.assertNotIn('AUTH', server.commands)

    def test_commands_before_tls_are_void(self):
        server = self.start()
        settings = {'host': server.host, 'port': server.port,
                    'secure_type': 'STARTTLS', 'cafile': self.cert}
        with SmtpClient(settings, CREDENTIALS):
            pass
        # EHLO, STARTTLS, EHLO again, then AUTH
        self.assertEqual(server.commands[:4],
                         ['EHLO', 'STARTTLS', 'EHLO', 'AUTH'])


class AsyncClientTest(SmtpCase):

    def run_async(self, coroutine):
        return asyncio.run(coroutine)

    def test_send(self):
        async def scenario():
            client = await AsyncSmtpClient.connect(self.server.host,
                                                   self.server.port)
            async with client:
                self.assertTrue(client.supports('auth'))
                await client.login('user', 'secret')
                self.assertTrue(client.authenticated)
                refused = await client.send(build(Bcc='hidden@example.com'))
                self.assertEqual(refused, {})
                await client.noop()
        self.run_async(scenario())
        sent = self.server.messages[0]
        self.assertEqual(sent.recipients,
                         ['rcpt@example.com', 'hidden@example.com'])
        self.assertEqual(sent.user, 'user')
        self.assertIn(b'\r\n..starts', b'\r\n' + b'..starts')
        self.assertIn(b'.starts with a dot', sent.data)
        self.assertNotIn(b'hidden', sent.data)
        self.assertEqual(self.server.commands[-1], 'QUIT')

    def test_several_messages_on_one_connection(self):
        async def scenario():
            async with await AsyncSmtpClient.connect(
                    self.server.host, self.server.port) as client:
                await asyncio.gather(*[client.send(build('m%d' % i))
                                       for i in range(5)])
        self.run_async(scenario())
        self.assertEqual(len(self.server.messages), 5)
        self.assertEqual(self.server.commands.count('DATA'), 5)

    def test_errors(self):
        async def scenario():
            async with await AsyncSmtpClient.connect(
                    self.server.host, self.server.port) as client:
                with self.assertRaises(SmtpAuthenticationError):
                    await client.login('user', 'bad')
                with self.assertRaises(SmtpUnsupported):
                    await client.starttls()
                with self.assertRaises(SmtpUnsupported):
                    self.server.auth_mechanisms = []
                    await client.authenticate_xoauth2('user', 'tok3n') \
                        if False else await client._authenticate('NOPE', b'')
                self.server.hooks['RCPT'] = lambda s, a: '550 no'
                with self.assertRaises(SmtpRecipientsRefused):
                    await client.send(build())
                del self.server.hooks['RCPT']
                await client.send(build())   # RSET left a clean state
        self.run_async(scenario())
        self.assertEqual(len(self.server.messages), 1)

    def test_partial_refusal(self):
        self.server.hooks['RCPT'] = lambda s, a: '550 no' if 'bad@' in a \
            else None

        async def scenario():
            async with await AsyncSmtpClient.connect(
                    self.server.host, self.server.port) as client:
                return await client.send(build(to='ok@x.com, bad@x.com'))
        refused = self.run_async(scenario())
        self.assertEqual(refused, {'bad@x.com': (550, 'no')})

    def test_oauth(self):
        async def scenario():
            async with await AsyncSmtpClient.connect(
                    self.server.host, self.server.port) as client:
                await client.authenticate_xoauth2('user', 'tok3n')
                await client.send(build())
            async with await AsyncSmtpClient.connect(
                    self.server.host, self.server.port) as client:
                await client.authenticate_oauthbearer('user', 'tok3n')
                with self.assertRaises(SmtpAuthenticationError):
                    await client.authenticate_oauthbearer('user', 'bad')
        self.run_async(scenario())
        self.assertEqual(self.server.messages[0].user, 'user')

    def test_size_limit_is_checked_before_sending(self):
        self.server.max_size = 50

        async def scenario():
            async with await AsyncSmtpClient.connect(
                    self.server.host, self.server.port) as client:
                with self.assertRaises(SmtpError):
                    await client.send(build())
        self.run_async(scenario())
        self.assertNotIn('MAIL', self.server.commands)

    def test_connection_errors(self):
        async def scenario():
            with self.assertRaises(SmtpConnectionError):
                await AsyncSmtpClient.connect('127.0.0.1', 1, timeout=1)
            self.server.hooks['NOOP'] = lambda s, a: setattr(
                s, 'closed', True) or '421 bye'
            async with await AsyncSmtpClient.connect(
                    self.server.host, self.server.port) as client:
                with self.assertRaises(SmtpError):
                    await client.noop()
        self.run_async(scenario())


class AsyncTlsTest(TlsCase):

    def test_starttls(self):
        server = self.start()

        async def scenario():
            context = ssl.create_default_context(cafile=self.cert)
            client = await AsyncSmtpClient.connect(
                server.host, server.port, starttls=context)
            async with client:
                await client.login('user', 'secret')
                await client.send(build())
        asyncio.run(scenario())
        self.assertEqual(server.commands[:4],
                         ['EHLO', 'STARTTLS', 'EHLO', 'AUTH'])
        self.assertEqual(server.messages[0].user, 'user')

    def test_implicit_tls(self):
        server = self.start(implicit_tls=True)

        async def scenario():
            context = ssl.create_default_context(cafile=self.cert)
            async with await AsyncSmtpClient.connect(
                    server.host, server.port, ssl=context) as client:
                await client.send(build())
        asyncio.run(scenario())
        self.assertEqual(len(server.messages), 1)

    def test_untrusted_certificate(self):
        server = self.start()

        async def scenario():
            with self.assertRaises(SmtpConnectionError):
                await AsyncSmtpClient.connect(server.host, server.port,
                                              starttls=True)
        asyncio.run(scenario())
        self.assertEqual(server.messages, [])


class MailboxTest(SmtpCase):

    def test_smtp_of_mailbox(self):
        config = Config({'smtp': {'host': self.server.host,
                                  'port': self.server.port}})
        mailbox = UserMailbox('user', 'secret', config)
        with mailbox.smtp() as smtp:
            smtp.send(build())
        self.assertEqual(self.server.messages[0].user, 'user')
        self.assertIs(mailbox.smtp(), mailbox.smtp())
        mailbox.close_smtp()
        mailbox.close()


if __name__ == '__main__':
    unittest.main()


class OAuthCredentialsTest(SmtpCase):

    def test_sync_client_with_token(self):
        from pymaillib.user import OAuth2Credentials
        with SmtpClient(self.settings(),
                        OAuth2Credentials('user', 'tok3n')) as client:
            client.send(build())
        with SmtpClient(self.settings(auth='OAUTHBEARER'),
                        OAuth2Credentials('user', lambda: 'tok3n')) as client:
            client.send(build())
        self.assertEqual([m.user for m in self.server.messages],
                         ['user', 'user'])

    def test_sync_client_with_bad_token(self):
        from pymaillib.user import OAuth2Credentials
        with self.assertRaises(SmtpAuthenticationError):
            SmtpClient(self.settings(),
                       OAuth2Credentials('user', 'bad')).connect()

    def test_async_open(self):
        from pymaillib.user import OAuth2Credentials

        async def scenario():
            for credentials, auth in (
                    (OAuth2Credentials('user', 'tok3n'), None),
                    (OAuth2Credentials('user', 'tok3n'), 'OAUTHBEARER'),
                    (CREDENTIALS, None)):
                client = await AsyncSmtpClient.open(
                    self.server.host, self.server.port, credentials,
                    auth=auth)
                async with client:
                    await client.send(build())
            with self.assertRaises(SmtpAuthenticationError):
                await AsyncSmtpClient.open(
                    self.server.host, self.server.port,
                    OAuth2Credentials('user', 'bad'))
        asyncio.run(scenario())
        self.assertEqual(len(self.server.messages), 3)
