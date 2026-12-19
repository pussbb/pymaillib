# -*- coding: utf-8 -*-
"""
    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import unittest
from datetime import datetime, timezone

from pymaillib.imap import utils
from pymaillib.imap.entity.email_message import EmailMessage
from pymaillib.imap.exceptions import ImapRuntimeError
from pymaillib.imap.query.builders import build_sequence, \
    build_numeric_sequence


class SequenceTest(unittest.TestCase):

    def test_build_sequence_mixed_input(self):
        self.assertEqual(build_sequence([[1, 2], 4, '7:9']), '7:9,1:2,4')
        self.assertEqual(build_sequence(5), '5')
        self.assertEqual(build_sequence(b'1,2,3'), '1:3')
        self.assertEqual(build_sequence([3, 1, 2]), '1:3')
        self.assertEqual(build_sequence('1,3'), '1,3')
        self.assertEqual(build_sequence(['1,3', '5:7']), '5:7,1,3')
        self.assertEqual(build_sequence({4, 5, 9}), '4:5,9')
        self.assertEqual(build_sequence('*'), '*')
        self.assertEqual(build_sequence(range(1, 6)), '1:5')

    def test_build_sequence_empty(self):
        self.assertEqual(build_sequence([]), '')
        self.assertEqual(build_sequence(None), '')

    def test_build_sequence_invalid(self):
        for value in ('abc', '1,x', [1, 'q']):
            with self.assertRaises(ImapRuntimeError, msg=value):
                build_sequence(value)

    def test_numeric_sequence_is_sorted_and_unique(self):
        self.assertEqual(build_numeric_sequence([5, 1, 3, 2, 3]),
                         ['1:3', '5'])


class UtilsTest(unittest.TestCase):

    def test_is_iterable(self):
        for value in ([1], (1,), {1}, {1: 2}, iter([1]), range(3)):
            self.assertTrue(utils.is_iterable(value), value)
        for value in ('a', b'a', 5, None, bytearray(b'a')[:0].decode()):
            self.assertFalse(utils.is_iterable(value), value)

    def test_list_to_dict(self):
        self.assertEqual(utils.list_to_dict([b'a', b'1', b'b', [b'c', b'2']]),
                         {b'a': b'1', b'b': {b'c': b'2'}})
        self.assertEqual(utils.list_to_dict(None), {})
        self.assertEqual(utils.list_to_dict([]), {})
        self.assertEqual(utils.list_to_dict(['a']), {})

    def test_linear_list(self):
        self.assertEqual(list(utils.linear_list([1, [2, [3, b'x']], 5])),
                         [1, 2, 3, b'x', 5])

    def test_decode_list_items(self):
        self.assertEqual(utils.decode_list_items([b'a', [b'b\xff'], 1, None]),
                         ['a', ['b�'], 1, None])

    def test_decode_parameter_value(self):
        decode = utils.decode_parameter_value
        self.assertEqual(decode('=?utf-8?B?0L/RgNC40LLQtdGC?='), 'привет')
        self.assertEqual(decode(b'plain'), 'plain')
        self.assertEqual(decode('=?iso-8859-1?q?caf=E9?= x'), 'café x')
        self.assertEqual(decode('=?utf-8?B?0L/RgNC40LLQtdGC?= '
                                '=?utf-8?Q?_world?='), 'привет world')
        self.assertEqual(decode(None), '')
        self.assertEqual(decode(''), '')
        # not a string value must not fail (header was a number)
        self.assertEqual(decode(41), '41')

    def test_decode_parameter_value_unknown_charset(self):
        self.assertEqual(utils.decode_parameter_value(
            '=?x-unknown?q?abc?='), 'abc')

    def test_decode_parameter_value_raw_8bit(self):
        self.assertEqual(utils.decode_parameter_value(b'caf\xe9'), 'caf\ufffd')
        self.assertEqual(utils.decode_parameter_value('caf\u00e9'), 'caf\u00e9')

    def test_build_content_part(self):
        self.assertEqual(utils.build_content_part('TEXT', 'Plain'),
                         'text/plain')

    def test_parse_datetime(self):
        self.assertIsNone(utils.parse_datetime(''))
        self.assertIsNone(utils.parse_datetime(None))
        value = utils.parse_datetime('07-Dec-2015 08:38:58 -0500')
        self.assertEqual(value.utcoffset().total_seconds(), -5 * 3600)
        self.assertEqual((value.year, value.month, value.day), (2015, 12, 7))

    def test_get_date(self):
        self.assertEqual(utils.get_date('2015-12-07'), '07-Dec-2015')
        self.assertEqual(utils.get_date(datetime(2016, 2, 3)), '03-Feb-2016')
        self.assertEqual(utils.get_date(
            datetime(2016, 2, 3, tzinfo=timezone.utc)), '03-Feb-2016')
        self.assertEqual(utils.get_date(''), '')
        self.assertIsNone(utils.get_date(None))

    def test_escape_string(self):
        self.assertEqual(utils.escape_string('abc'), '"abc"')
        self.assertEqual(utils.escape_string('a"b'), '"a\\"b"')
        self.assertEqual(utils.escape_string('a\\b'), '"a\\\\b"')
        self.assertEqual(utils.escape_string(['a', 'b"c']), '"a b\\"c"')
        self.assertEqual(utils.escape_string(5), '"5"')

    def test_build_imap_response_line(self):
        data = [(b'1 (UID 1 BODY[1] {3}', b'abc'), b' FLAGS (\\Seen))',
                None,
                b'2 (UID 2)']
        lines = list(utils.build_imap_response_line(data))
        self.assertEqual(lines, [
            (b'1 (UID 1 BODY[1] {3} FLAGS (\\Seen))', [b'abc']),
            (b'2 (UID 2)', []),
        ])

    def test_build_imap_response_line_nothing_found(self):
        self.assertEqual(list(utils.build_imap_response_line([None])), [])
        self.assertEqual(list(utils.build_imap_response_line([])), [])

    def test_build_imap_response_line_several_literals(self):
        data = [(b'1 (BODY[1] {1}', b'a'), (b' BODY[2] {2}', b'bb'), b')']
        self.assertEqual(list(utils.build_imap_response_line(data)),
                         [(b'1 (BODY[1] {1} BODY[2] {2})', [b'a', b'bb'])])

    def test_parse_email(self):
        msg = utils.parse_email(b'Subject: x\r\n\r\nbody\r\n')
        self.assertIsInstance(msg, EmailMessage)
        self.assertEqual(msg['Subject'], 'x')

    def test_parse_email_headers(self):
        msg = utils.parse_email_headers(b'Subject: x\r\nFrom: a@b.c\r\n\r\n')
        self.assertIsInstance(msg, EmailMessage)
        self.assertEqual(msg['From'], 'a@b.c')
