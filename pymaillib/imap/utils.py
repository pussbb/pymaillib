# -*- coding: utf-8 -*-
"""
    Imap4 Utils
    ~~~~~~~~~~~~~~~~
    Some helpers functions maybe you not need them but they are common
    and spread all over the IMAP module

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""

import operator
import collections.abc
from datetime import datetime
from email import policy
from email.header import decode_header as _email_decode_header
from email.parser import BytesParser, BytesHeaderParser
from typing import Any, AnyStr

import dateutil.parser

byte2int = operator.itemgetter(0)

END_OF_LIST_ORD = byte2int(b')')


def list_to_dict(items):
    """Create dictionary from a parenthesized list of attribute/value pairs

    :param items: list
    :return: dict
    """
    if not items:
        items = []

    # minimal
    #  dict(zip(items[0::2], items[1::2])
    def recursive(item):
        """Check value of parenthesized list and if it a sublist
        call list_to_dict recursively

        :param item:
        :return:
        """
        if is_iterable(item):
            return list_to_dict(item)
        return item

    return dict(zip(items[0::2], [recursive(item) for item in items[1::2]]))


def is_iterable(item):
    """Checks if variable is sequence excluding string and bytes

    :param item:
    :return: boolean
    """
    return isinstance(item, collections.abc.Iterable) and not \
        isinstance(item, (bytes, str))


def build_content_part(main, subtype):
    """Helper function for BodyStructure entities.

    :param main: bytes
    :param subtype: bytes
    :return: bytes
    """
    return '/'.join([main, subtype]).lower()


def linear_list(data):
    """Join multidimensional list (imaplib response) into linear list

    :param data:
    :return: generator
    """
    for item in iter(data):
        if is_iterable(item):
            yield from linear_list(item)
        else:
            yield item


def decode_list_items(data):
    """Check items in list and decode bytes to str if needed

    :param data:
    :return:
    """
    res = []
    for item in iter(data):
        if isinstance(item, (bytearray, bytes)):
            res.append(item.decode(errors='replace'))
            continue
        if is_iterable(item):
            res.append(decode_list_items(item))
            continue
        res.append(item)
    return res


def decode_parameter_value(value: AnyStr):
    """Decodes strings like '=?UTF-8?Q?' into human readable string

    :param value: bytes
    :return:
    """
    if not value:
        return ''

    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode('utf-8', errors='replace')
    elif not isinstance(value, str):
        value = str(value)

    res = []
    for part, enc in _email_decode_header(value):
        if isinstance(part, bytes):
            try:
                res.append(part.decode(enc or 'utf-8', errors='replace'))
            except LookupError:
                # unknown charset in encoded word
                res.append(part.decode('utf-8', errors='replace'))
        else:
            res.append(part)
    return ''.join(res)


def build_imap_response_line(lines):
    """Build line from imaplib library

    :param lines: iterable
    :return: tuple bytes, list with literal values
    """
    # imaplib returns [None] if nothing was found
    lines = iter([line for line in lines if line])
    for line in lines:
        result = []
        literals = []
        while True:
            if is_iterable(line):
                line, literal = line
                literals.append(literal)
            result.append(line)
            if line[-1] == END_OF_LIST_ORD:
                break
            line = lines.__next__()
        yield b''.join(result), literals


def parse_datetime(value):
    """Parse date string from imap to datetime object

    :param value:
    :return:
    """

    if not value:
        return None
    return dateutil.parser.parse(value)


def parse_email(data: bytes) -> 'EmailMessage':
    """

    :param data: bytes
    :return: EmailMessage
    """
    return BytesParser(_class=EmailMessage, policy=policy.strict) \
        .parsebytes(data)


def parse_email_headers(data: bytes) -> 'EmailMessage':
    """

    :param data: bytes
    :return: EmailMessage
    """
    return BytesHeaderParser(_class=EmailMessage, policy=policy.default) \
        .parsebytes(data)


# import recursion
from .entity.email_message import EmailMessage


def escape_string(data: Any) -> str:
    """escapes string

    :param data:
    :return: str
    """
    if is_iterable(data):
        data = ' '.join([str(item) for item in data])
    return '"{}"'.format(
        str(data).replace('\\', '\\\\').replace('"', '\\"'))


def get_date(value):
    """Returns date as string in format DD-Jun-YYYY

    :param value:
    :return:
    """
    if not value:
        return value
    if not isinstance(value, datetime):
        value = parse_datetime(value)
    return value.strftime("%d-%b-%Y")
