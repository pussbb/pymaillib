# -*- coding: utf-8 -*-
"""
    Different ways to talk to a server: TLS, process over stdin/stdout,
    dropped and slow connections.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import unittest

from pymaillib.imap.client import ImapClient
from pymaillib.imap.exceptions.base import ImapClientError, ImapRuntimeError
from pymaillib.imap.tls import build_ssl_context
from pymaillib.imap.imap4 import IMAP4, IMAP4SSL
from pymaillib.user import UserCredentials
from tests.base import MockServerTestCase
from pymaillib.testing import MockImapServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_certificate(directory):
    """Self signed certificate for 127.0.0.1 or None if no openssl"""
    openssl = shutil.which('openssl')
    if not openssl:
        return None
    key = os.path.join(directory, 'key.pem')
    cert = os.path.join(directory, 'cert.pem')
    result = subprocess.run(
        [openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout',
         key, '-out', cert, '-days', '2', '-subj', '/CN=127.0.0.1',
         '-addext', 'subjectAltName=IP:127.0.0.1'],
        capture_output=True)
    return (cert, key) if result.returncode == 0 else None


class StreamTransportTest(unittest.TestCase):
    """host = ``stream://command`` talks to a process"""

    def client(self):
        command = 'stream://{} -m pymaillib.testing --stdio'.format(
            sys.executable)
        cwd = os.getcwd()
        os.chdir(ROOT)
        self.addCleanup(os.chdir, cwd)
        client = ImapClient({'host': command}, UserCredentials('user',
                                                               'secret'))
        self.addCleanup(client.close)
        return client

    def test_stream(self):
        client = self.client()
        self.assertTrue(client.supports('UNSELECT'))
        with client:
            folders = list(client.folders())
            self.assertEqual([f.name for f in folders], ['INBOX'])
            client.select_folder(folders[0])
            from pymaillib.imap.query.builders.fetch import FetchQueryBuilder
            item = list(client.fetch(
                FetchQueryBuilder('1').fetch_envelope()))[0]
            self.assertEqual(item['ENVELOPE'].subject, 'stdio')


class TlsTransportTest(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)
        pair = make_certificate(self.directory)
        if not pair:
            self.skipTest('openssl is not available')
        self.cert, self.key = pair
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, self.key)
        self.server = MockImapServer(ssl_context=context).start()
        self.addCleanup(self.server.stop)

    def settings(self, **extra):
        return dict({'host': self.server.host, 'port': self.server.port,
                     'secure': True, 'keyfile': None, 'certfile': None,
                     'timeout': 5}, **extra)

    def client(self, **extra):
        client = ImapClient(self.settings(**extra),
                            UserCredentials('user', 'secret'))
        self.addCleanup(client.close)
        return client

    def test_unknown_certificate_is_rejected_by_default(self):
        with self.assertRaises(ImapRuntimeError) as exp:
            self.client()
        self.assertIn('CERTIFICATE_VERIFY_FAILED', str(exp.exception))

    def test_trusted_certificate(self):
        client = self.client(cafile=self.cert)
        with client:
            self.assertEqual([f.name for f in client.folders()], ['INBOX'])

    def test_host_name_is_verified(self):
        # certificate is issued for 127.0.0.1 only
        with self.assertRaises(ImapRuntimeError) as exp:
            self.client(cafile=self.cert, host='localhost')
        self.assertIn('mismatch', str(exp.exception).lower())

    def test_verification_can_be_switched_off(self):
        for value in (False, 'no', 'false', '0'):
            with self.subTest(value=value):
                client = self.client(verify=value)
                with client:
                    self.assertTrue(list(client.folders()))

    def test_verify_string_true_still_verifies(self):
        for value in (True, 'yes', 'true', '1'):
            with self.subTest(value=value):
                with self.assertRaises(ImapRuntimeError):
                    self.client(verify=value)

    def test_client_certificate(self):
        client = self.client(cafile=self.cert, certfile=self.cert,
                             keyfile=self.key)
        with client:
            self.assertTrue(list(client.folders()))

    def test_ready_made_context(self):
        context = ssl.create_default_context(cafile=self.cert)
        client = self.client(ssl_context=context)
        with client:
            self.assertTrue(list(client.folders()))

    def test_missing_cafile(self):
        with self.assertRaises(OSError):
            self.client(cafile=os.path.join(self.directory, 'nope.pem'))

    def test_ssl_class_verifies_by_default(self):
        with self.assertRaises(ImapRuntimeError):
            IMAP4SSL(self.server.host, self.server.port, timeout=5)

    def test_ssl_class_with_trusted_certificate(self):
        context = ssl.create_default_context(cafile=self.cert)
        imap = IMAP4SSL(self.server.host, self.server.port,
                        ssl_context=context, timeout=5)
        self.addCleanup(imap.shutdown)
        self.assertEqual(imap.login('user', 'secret')[0], 'OK')
        self.assertEqual(imap.list()[0], 'OK')

    def test_async_client_verifies_by_default(self):
        import asyncio
        from pymaillib.imap.aio import AsyncImapClient

        async def run(ssl_option):
            client = await AsyncImapClient.connect(
                self.server.host, self.server.port, ssl=ssl_option, timeout=5)
            await client.close()

        with self.assertRaises(ssl.SSLCertVerificationError):
            asyncio.run(run(True))
        asyncio.run(run(ssl.create_default_context(cafile=self.cert)))


class BuildSslContextTest(unittest.TestCase):

    def test_defaults_verify(self):
        context = build_ssl_context({})
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

    def test_verify_off(self):
        context = build_ssl_context({'verify': False})
        self.assertEqual(context.verify_mode, ssl.CERT_NONE)
        self.assertFalse(context.check_hostname)

    def test_context_option_wins(self):
        context = ssl.create_default_context()
        self.assertIs(build_ssl_context({'ssl_context': context,
                                         'verify': False}), context)

    def test_config_file_option(self):
        import tempfile
        from pymaillib.settings import Config
        with tempfile.NamedTemporaryFile('w', suffix='.ini') as ini:
            ini.write('[imap]\nhost=x\nsecure=yes\nverify=no\n'
                      'cafile=/some/ca.pem\n')
            ini.flush()
            config = Config().from_config_file(ini.name)
        self.assertIs(config['imap']['verify'], False)
        self.assertEqual(config['imap']['cafile'], '/some/ca.pem')
        self.assertIs(Config()['imap']['verify'], True)


class ConnectionProblemsTest(MockServerTestCase):

    def test_plain_client(self):
        imap = IMAP4(self.server.host, self.server.port, timeout=3)
        self.addCleanup(imap.shutdown)
        self.assertIn('IMAP4REV1', imap.capabilities)

    def test_server_closes_connection_during_command(self):
        self.server.hooks['LIST'] = lambda session, tag, args: (
            setattr(session, 'closed', True) or b'* BYE going away\r\n')
        client = self.connect()
        with client:
            with self.assertRaises(Exception):
                list(client.folders())

    def test_server_error_response(self):
        self.server.hooks['NAMESPACE'] = lambda s, tag, a: (
            tag + ' BAD something is wrong\r\n').encode()
        client = self.connect()
        with client:
            with self.assertRaises(ImapClientError):
                client.namespace()

    def test_slow_server_times_out(self):
        def slow(session, tag, args):
            time.sleep(1.5)
            return (tag + ' OK late\r\n').encode()

        self.server.hooks['NOOP'] = slow
        self.settings['timeout'] = 0.3
        client = self.connect()
        with client:
            with self.assertRaises(Exception):
                client.noop()

    def test_unknown_command_is_bad(self):
        client = self.connect()
        with client:
            with self.assertRaises(ImapClientError):
                client.xatom('NOSUCHTHING')
