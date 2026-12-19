# -*- coding: utf-8 -*-
"""
    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import os
import unittest

import pymaillib.settings as mailsettings


class BaseTestCase(unittest.TestCase):

    def setUp(self):
        self.test_conf = os.path.join(
            os.path.dirname(os.path.realpath(__file__)),
            'test_settings.ini',
        )

        self.config = mailsettings.Config().from_config_file(self.test_conf)



class MockServerTestCase(unittest.TestCase):
    """Starts a mock IMAP server (pymaillib/testing/imap_server.py) for every test"""

    USER = 'user'
    PASSWORD = 'secret'

    def setUp(self):
        from pymaillib.testing import MockImapServer
        self.server = MockImapServer().start()
        self.addCleanup(self.server.stop)
        self.settings = {
            'host': self.server.host,
            'port': self.server.port,
            'secure': False,
            'keyfile': None,
            'certfile': None,
            'timeout': 5,
        }

    def connect(self, user=None, password=None):
        from pymaillib.imap.client import ImapClient
        from pymaillib.user import UserCredentials
        client = ImapClient(
            dict(self.settings),
            UserCredentials(user or self.USER, password or self.PASSWORD)
        )
        self.addCleanup(client.close)
        return client


def make_message(subject='Hello', sender='Sender <sender@example.com>',
                 to='rcpt@example.com', body='body text\n', extra=''):
    """Simple RFC822 message as bytes"""
    return ('From: {}\nTo: {}\nSubject: {}\nDate: Mon, 7 Dec 2015 08:41:29 '
            '-0500\nMessage-ID: <{}@example.com>\n{}\n{}'.format(
                sender, to, subject, abs(hash(subject)) % 10 ** 6, extra,
                body)).encode()


MULTIPART = (
    b'From: A <a@example.com>\nTo: b@example.com, C <c@example.com>\n'
    b'Subject: multipart\nDate: Tue, 8 Dec 2015 10:00:00 +0000\n'
    b'Message-ID: <multi@example.com>\nMIME-Version: 1.0\n'
    b'Content-Type: multipart/mixed; boundary="XX"\n\n'
    b'--XX\nContent-Type: multipart/alternative; boundary="YY"\n\n'
    b'--YY\nContent-Type: text/plain; charset="utf-8"\n\nplain part\n'
    b'--YY\nContent-Type: text/html; charset="utf-8"\n\n<b>html part</b>\n'
    b'--YY--\n'
    b'--XX\nContent-Type: application/octet-stream; name="a.bin"\n'
    b'Content-Disposition: attachment; filename="a.bin"\n'
    b'Content-Transfer-Encoding: base64\n\nAAECAwQF\n'
    b'--XX--\n'
)
