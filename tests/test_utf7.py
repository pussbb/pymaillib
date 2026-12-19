# -*- coding: utf-8 -*-
"""
    IMAP modified UTF-7 (RFC 3501, 5.1.3)

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import random
import unittest

from pymaillib.imap import _utf7, utf7

SAMPLES = [
    ('INBOX', b'INBOX'),
    ('', b''),
    ('a&b', b'a&-b'),
    ('&', b'&-'),
    ('~peter/mail/台北/日本語',
     b'~peter/mail/&U,BTFw-/&ZeVnLIqe-'),
    ('тест', b'&BEIENQRBBEI-'),
    ('café', b'caf&AOk-'),
    ('Entwürfe', b'Entw&APw-rfe'),
    ('\U0001f600', b'&2D3eAA-'),
    ('a b/c.d', b'a b/c.d'),
]


class Utf7Cases(object):
    module = None

    def test_samples(self):
        for text, wire in SAMPLES:
            with self.subTest(text=text):
                self.assertEqual(self.module.imap4_utf7_encode(text), wire)
                self.assertEqual(self.module.imap4_utf7_decode(wire), text)

    def test_round_trip(self):
        rnd = random.Random(1)
        alphabet = 'ab &-/.éж中\U0001f600"\\()[]'
        for _ in range(500):
            text = ''.join(rnd.choice(alphabet)
                           for _ in range(rnd.randint(0, 12)))
            self.assertEqual(self.module.imap4_utf7_decode(
                self.module.imap4_utf7_encode(text)), text, text)

    def test_ascii_stays_readable(self):
        self.assertEqual(self.module.imap4_utf7_encode('Sent Items/2015'),
                         b'Sent Items/2015')


class PurePythonUtf7Test(Utf7Cases, unittest.TestCase):
    module = _utf7


class WrapperUtf7Test(Utf7Cases, unittest.TestCase):
    module = utf7

    def test_encode_bytes_is_unchanged(self):
        self.assertEqual(utf7.imap4_utf7_encode(b'already bytes'),
                         b'already bytes')
