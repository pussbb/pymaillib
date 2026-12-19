# -*- coding: utf-8 -*-
"""
    Imap4 response tokenizer (pure python)
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

    Slower fallback for ``pyimapparser`` (cython). Both implementations have
    the same semantics, tests/test_parsers_parity.py compares them:

    * ``NIL`` (any case) and empty atoms become ``None``
    * unquoted digits become ``int``
    * quoted strings are returned as raw ``bytes`` (``"NIL"`` and ``"12"`` are
      strings, not ``None`` / ``int``). Backslash escapes are kept verbatim.
    * ``(..)`` becomes a (nested) ``list``
    * ``{N}`` is replaced with the next value of ``literals``
    * ``[...]`` inside an atom may contain spaces and parentheses
      (``BODY[HEADER.FIELDS (DATE FROM)]``)

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""

from typing import AnyStr, Optional

from .exceptions import ImapResponseParserError

_SPACE = 32
_QUOTES = (34, 39)  # " '
_LIST_START = 40  # (
_LIST_END = 41  # )
_BACKSLASH = 92
_SQ_START = 91  # [
_SQ_END = 93  # ]
_LITERAL_START = 123  # {
_LITERAL_END = 125  # }
MAX_DEPTH = 250  # keep in sync with pyimapparser.pyx

_LIST_END_MARK = object()


def parse_value(val: bytes):
    """Parse unquoted value from IMAP response

    :param val:
    :return:
    """
    if not val or val.lower() == b'nil':
        return None
    if val.isdigit():
        return int(val)
    return val


def literal_size(line: bytes) -> int:
    """Get length of transferred value ``{123}``, ``{123+}``

    :param line:
    :return: int
    """
    try:
        return int(line.strip(b'{}+'))
    except ValueError:
        raise ImapResponseParserError(
            'Invalid literal size {!r}'.format(line)
        ) from None


def _between(line: bytes, opening: bytes, closing: bytes):
    start = line.find(opening)
    if start < 0:
        return None
    start += 1
    end = line.find(closing, start)
    if end < 0:
        end = len(line)
    return line[start:end]


def get_part(line: bytes, default=None) -> Optional[bytes]:
    """Get returned part name

    :param line:
    :param default:
    :return:
    """
    part = _between(line, b'[', b']')
    return default if part is None else part


def get_transferred(line: bytes) -> Optional[AnyStr]:
    """Get number of transferred data inside <>

    :param line:
    :return: bytes
    """
    return _between(line, b'<', b'>')


def check_literal(value: bytes, size: int):
    """Check if length of transferred data is equals to length reported by the
    server in literal size({0})

    Raises:
        ImapResponseParserError if real data length does not match with length
        reported by the server

    :param value: bytes
    :param size: int
    :return value if length is correct
    """
    if size != len(value):
        msg = 'Expected {} but got {} . ' \
              'Value: {}'.format(size, len(value), value)
        raise ImapResponseParserError(msg)
    return value


class ResponseTokenizer(object):
    """Tokenize string into simple lexemes

    """

    __slots__ = ('_line', '_literals', '_len', '_pos', '_depth')

    def __init__(self, line, literals):
        self.parse_line(line, literals)

    def parse_line(self, line, literals):
        self._line = bytes(line)
        self._literals = literals
        self._len = len(self._line)
        self._pos = 0
        self._depth = 0

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            value = self._read_value()
            if value is _LIST_END_MARK:
                # stray ')' on the top level is ignored
                continue
            return value

    def __repr__(self):
        return 'Line {!r}. Literal values {!r}'.format(self._line,
                                                      self._literals)

    def _read_value(self):
        line, size, pos = self._line, self._len, self._pos
        while pos < size and line[pos] == _SPACE:
            pos += 1
        if pos >= size:
            self._pos = pos
            raise StopIteration

        current = line[pos]
        if current == _LIST_END:
            self._pos = pos + 1
            return _LIST_END_MARK
        if current == _LIST_START:
            self._pos = pos + 1
            return self._read_list()
        if current in _QUOTES:
            self._pos = pos + 1
            return self._read_quoted(current)
        self._pos = pos
        return self._read_atom()

    def _read_list(self) -> list:
        if self._depth >= MAX_DEPTH:
            raise ImapResponseParserError(
                'Lists are nested too deep in {!r}'.format(self._line))
        self._depth += 1
        result = []
        while True:
            try:
                item = self._read_value()
            except StopIteration:
                raise ImapResponseParserError(
                    'Could not find closing ) in line {!r}'.format(self._line)
                ) from None
            if item is _LIST_END_MARK:
                break
            result.append(item)
        self._depth -= 1
        return result

    def _read_quoted(self, quote: int) -> bytes:
        line, size = self._line, self._len
        start = pos = self._pos
        while pos < size:
            char = line[pos]
            if char == _BACKSLASH:
                pos += 2
                continue
            if char == quote:
                self._pos = pos + 1
                return line[start:pos]
            pos += 1
        raise ImapResponseParserError(
            'Could not find {!r} in line {!r}'.format(chr(quote), self._line)
        )

    def _read_atom(self):
        line, size = self._line, self._len
        start = pos = self._pos
        brackets = 0
        while pos < size:
            char = line[pos]
            if char == _BACKSLASH:
                pos += 2
                continue
            if char == _SQ_START:
                brackets += 1
            elif char == _SQ_END:
                if brackets > 0:
                    brackets -= 1
            elif brackets == 0 and (char == _SPACE or char == _LIST_END):
                break
            pos += 1
        pos = min(pos, size)
        self._pos = pos
        value = line[start:pos]
        if (len(value) > 2 and value[0] == _LITERAL_START and
                value[-1] == _LITERAL_END):
            return self._get_literal(value)
        return parse_value(value)

    def _get_literal(self, literal_str: bytes):
        size = literal_size(literal_str)
        if not self._literals:
            raise ImapResponseParserError(
                'Literal list is empty. Line {!r}'.format(self._line))
        return check_literal(self._literals.pop(0), size)


def parse_atom_name(name: bytes):
    """Splits ``BODY[HEADER]<0>`` into ``BODY`` and
    ``{'part': b'HEADER', 'transferred': b'0'}``. Names without part or
    transferred markers get an empty dict.
    """
    for index, char in enumerate(name):
        if char == _SQ_START or char == 60:  # [ <
            rest = name[index:]
            return name[:index], {'part': get_part(rest),
                                  'transferred': get_transferred(rest)}
    return name, {}
