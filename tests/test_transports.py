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
from pymaillib.imap.exceptions.base import ImapClientError
from pymaillib.imap.imap4 import IMAP4, IMAP4SSL
from pymaillib.user import UserCredentials
from tests.base import MockServerTestCase
from tests.mock_imap import MockImapServer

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
        command = 'stream://{} -m tests.mock_imap --stdio'.format(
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

    def test_client_over_tls(self):
        # NOTE: ImapClient does not pass a verifying ssl context to imaplib,
        # so a self signed certificate is accepted (imaplib default is
        # ssl._create_stdlib_context which does not verify certificates)
        client = ImapClient(self.settings(),
                            UserCredentials('user', 'secret'))
        self.addCleanup(client.close)
        with client:
            self.assertEqual([f.name for f in client.folders()], ['INBOX'])

    def test_ssl_client_with_trusted_certificate(self):
        context = ssl.create_default_context(cafile=self.cert)
        imap = IMAP4SSL(self.server.host, self.server.port,
                        ssl_context=context, timeout=5)
        self.addCleanup(imap.shutdown)
        self.assertEqual(imap.login('user', 'secret')[0], 'OK')
        self.assertEqual(imap.list()[0], 'OK')

    def test_ssl_client_accepts_certfile_and_keyfile(self):
        # keyfile/certfile were removed from imaplib in 3.12 but are still
        # accepted by pymaillib: certificate is used as client certificate
        # and the connection to the server must work with default context
        # being replaced by a trusted one
        context = ssl.create_default_context(cafile=self.cert)
        context.load_cert_chain(self.cert, self.key)
        imap = IMAP4SSL(self.server.host, self.server.port,
                        ssl_context=context, timeout=5)
        self.addCleanup(imap.shutdown)
        self.assertTrue(imap.capabilities)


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
