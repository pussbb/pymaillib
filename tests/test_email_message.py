# -*- coding: utf-8 -*-
"""
    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import base64
import binascii
import unittest
from collections import namedtuple

from pymaillib.imap.entity.email_message import decode_part, _uudecode, \
    EmailMessage, ImapFetchedItem

Part = namedtuple('Part', 'encoding')

def uuencode(data: bytes) -> bytes:
    lines = [b'begin 644 file']
    for index in range(0, len(data), 45):
        lines.append(binascii.b2a_uu(data[index:index + 45], backtick=True)
                     .rstrip(b'\n'))
    lines.append(b'`')
    lines.append(b'end')
    return b'\n'.join(lines) + b'\n'


UUENCODED = uuencode(b'Hello world!')


class DecodePartTest(unittest.TestCase):

    def test_quoted_printable(self):
        self.assertEqual(decode_part(Part('quoted-printable'),
                                     b'caf=C3=A9 =\r\nok'), 'café ok'.encode())

    def test_base64(self):
        self.assertEqual(decode_part(Part('base64'), b'AAECAwQF'),
                         bytes(range(6)))

    def test_base64_multiline(self):
        data = bytes(range(200))
        encoded = base64.encodebytes(data)
        self.assertEqual(decode_part(Part('base64'), encoded), data)

    def test_base64_without_padding(self):
        # data length is not a multiple of 3 and '=' is missing
        self.assertEqual(decode_part(Part('base64'), b'AAECAwQ'),
                         bytes(range(5)))

    def test_base64_with_invalid_characters(self):
        self.assertEqual(decode_part(Part('base64'), b'AAEC\r\n!AwQF'),
                         bytes(range(6)))

    def test_uuencode(self):
        for name in ('x-uuencode', 'uuencode', 'uue', 'x-uue'):
            self.assertEqual(decode_part(Part(name), UUENCODED), b'Hello world!')

    def test_uuencode_big(self):
        data = bytes(range(256)) * 3
        self.assertEqual(decode_part(Part('uuencode'), uuencode(data)), data)

    def test_uuencode_broken_returns_original(self):
        self.assertEqual(decode_part(Part('uuencode'), b'not uuencoded'),
                         b'not uuencoded')
        truncated = b'begin 644 f\n+2&5L;&\\@=V]R;&0A\n'
        self.assertEqual(decode_part(Part('uuencode'), truncated), truncated)

    def test_uudecode_helper(self):
        self.assertEqual(_uudecode(UUENCODED), b'Hello world!')
        self.assertEqual(_uudecode(b'junk\nbegin 600 x\n`\nend\n'), b'')
        # trailing garbage after valid data (broken encoders)
        line = binascii.b2a_uu(b'Hello world!').rstrip(b'\n') + b'  \n'
        self.assertEqual(_uudecode(b'begin 644 x\n' + line + b'`\nend\n'),
                         b'Hello world!')
        with self.assertRaises(binascii.Error):
            _uudecode(b'')

    def test_other_encodings_return_none(self):
        self.assertIsNone(decode_part(Part('7bit'), b'abc'))


class EmailMessageTest(unittest.TestCase):

    def test_uid_and_sequence(self):
        msg = EmailMessage()
        self.assertEqual((msg.uid, msg.sequence), (0, 0))
        msg.uid = 5
        msg.sequence = 7
        self.assertEqual((msg.uid, msg.sequence), (5, 7))

    def test_dump_and_repr(self):
        msg = EmailMessage()
        msg['Subject'] = 'dump'
        msg.set_content('text')
        self.assertIn(b'Subject: dump', msg.dump())
        self.assertIn('Subject: dump', repr(msg))

    def test_headers(self):
        msg = EmailMessage()
        msg['Subject'] = 'a'
        msg['X-Test'] = 'b'
        self.assertEqual([k for k, _ in msg.headers()], ['Subject', 'X-Test'])

    def test_get_content_with_linear_base64(self):
        raw = (b'Content-Type: text/plain\r\n'
               b'Content-Transfer-Encoding: base64\r\n\r\n'
               b'PGI+aGk8L2I+\r\nPGk+eW88L2k+\r\n')
        from pymaillib.imap.utils import parse_email
        msg = parse_email(raw)
        content = msg.get_content()
        self.assertIn('hi', str(content))


class FetchedItemTest(unittest.TestCase):

    def test_defaults(self):
        item = ImapFetchedItem()
        self.assertEqual(item, {})
        self.assertIsNone(item.email_message)
        self.assertIsNone(item.uid)

    def test_from_pairs(self):
        item = ImapFetchedItem([('UID', 5), ('SEQ', 1)])
        self.assertEqual(item.uid, 5)
        self.assertEqual(item.seq, 1)

    def test_rfc822_is_parsed(self):
        item = ImapFetchedItem([('RFC822', b'Subject: s\r\n\r\nb')])
        self.assertIsInstance(item['RFC822'], EmailMessage)
        self.assertEqual(item.header_item('Subject'), 's')

    def test_dict_values_are_merged(self):
        item = ImapFetchedItem()
        item['BODY'] = {1: b'a'}
        item['BODY'] = {2: b'b'}
        self.assertEqual(item['BODY'], {1: b'a', 2: b'b'})

    def test_body_zero_is_parsed_as_email(self):
        item = ImapFetchedItem()
        item['BODY'] = {0: b'Subject: s\r\n\r\nb'}
        self.assertIsInstance(item.get_fetched_part(0), EmailMessage)
        self.assertEqual(item.email_message['Subject'], 's')

    def test_header_fields_are_merged(self):
        item = ImapFetchedItem()
        item['BODY'] = {'HEADER.FIELDS (SUBJECT)': b'Subject: s\r\n\r\n'}
        item['BODY'] = {'HEADER.FIELDS (FROM)': b'From: a@b.c\r\n\r\n'}
        self.assertEqual(item['HEADER']['Subject'], 's')
        self.assertEqual(item['HEADER']['From'], 'a@b.c')

    def test_header_item_default(self):
        self.assertIsNone(ImapFetchedItem().header_item('X', None))
