# -*- coding: utf-8 -*-
# cython: language_level=3, boundscheck=False, wraparound=False, cdivision=True
"""
    Fast IMAP response tokenizer.

    Works directly on the buffer of the ``bytes`` object (no copies of the
    whole line, no per-character appends): every token is cut out of the
    source with a single slice.

    Semantics are identical to the pure python implementation in
    ``_parsers.py`` (tests/test_parsers_parity.py checks both against each
    other):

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
from cpython.bytes cimport PyBytes_FromStringAndSize, PyBytes_AS_STRING, \
    PyBytes_GET_SIZE

from .exceptions import ImapResponseParserError

cdef enum:
    C_SPACE = 32
    C_QUOTE = 34       # "
    C_SINGLE_QUOTE = 39    # '
    C_LIST_START = 40  # (
    C_LIST_END = 41    # )
    C_BACKSLASH = 92   # \
    C_SQ_START = 91    # [
    C_SQ_END = 93      # ]
    C_LT = 60          # <
    C_GT = 62          # >
    C_LITERAL_START = 123  # {
    C_LITERAL_END = 125    # }
    MAX_DEPTH = 250  # keep in sync with _parsers.py

# sentinel returned by read_value when ``)`` closes the current list
cdef object LIST_END = object()


cdef inline bint _is_digits(const unsigned char* buf, Py_ssize_t start,
                            Py_ssize_t end):
    cdef Py_ssize_t i
    if end <= start:
        return False
    for i in range(start, end):
        if buf[i] < 48 or buf[i] > 57:
            return False
    return True


cdef inline bint _is_nil(const unsigned char* buf, Py_ssize_t start,
                         Py_ssize_t end):
    return (end - start == 3 and
            (buf[start] | 32) == 110 and      # n
            (buf[start + 1] | 32) == 105 and  # i
            (buf[start + 2] | 32) == 108)     # l


cdef object _to_int(bytes line, const unsigned char* buf, Py_ssize_t start,
                    Py_ssize_t end):
    cdef long long value = 0
    cdef Py_ssize_t i
    if end - start > 18:
        return int(line[start:end])
    for i in range(start, end):
        value = value * 10 + (buf[i] - 48)
    return value


cdef class ResponseTokenizer:
    """Tokenize an IMAP response line into python objects"""

    cdef bytes line
    cdef const unsigned char* buf
    cdef Py_ssize_t size
    cdef Py_ssize_t pos
    cdef list literals
    cdef int depth

    def __init__(self, line, list literals):
        self.parse_line(line, literals)

    def parse_line(self, line, list literals):
        if not isinstance(line, bytes):
            line = bytes(line)
        self.line = line
        self.buf = <const unsigned char*>PyBytes_AS_STRING(line)
        self.size = PyBytes_GET_SIZE(line)
        self.pos = 0
        self.depth = 0
        self.literals = literals

    def __iter__(self):
        return self

    def __next__(self):
        cdef object value
        while True:
            value = self.read_value()
            if value is LIST_END:
                # stray ')' on the top level is ignored
                continue
            return value

    def __repr__(self):
        return 'Line {!r}. Literal values {!r}'.format(self.line,
                                                      self.literals)

    cdef object read_value(self):
        """Reads next token. Raises StopIteration at the end of the line and
        returns LIST_END when ``)`` found"""
        cdef unsigned char current
        cdef Py_ssize_t size = self.size
        cdef const unsigned char* buf = self.buf

        while self.pos < size and buf[self.pos] == C_SPACE:
            self.pos += 1
        if self.pos >= size:
            raise StopIteration

        current = buf[self.pos]
        if current == C_LIST_END:
            self.pos += 1
            return LIST_END
        if current == C_LIST_START:
            self.pos += 1
            return self.read_list()
        if current == C_QUOTE or current == C_SINGLE_QUOTE:
            self.pos += 1
            return self.read_quoted(current)
        return self.read_atom()

    cdef list read_list(self):
        cdef list result = []
        cdef object item
        if self.depth >= MAX_DEPTH:
            raise ImapResponseParserError(
                'Lists are nested too deep in {!r}'.format(self.line))
        self.depth += 1
        while True:
            try:
                item = self.read_value()
            except StopIteration:
                raise ImapResponseParserError(
                    'Could not find closing ) in line {!r}'.format(self.line))
            if item is LIST_END:
                break
            result.append(item)
        self.depth -= 1
        return result

    cdef bytes read_quoted(self, unsigned char quote):
        cdef Py_ssize_t start = self.pos
        cdef Py_ssize_t pos = start
        cdef Py_ssize_t size = self.size
        cdef const unsigned char* buf = self.buf
        cdef unsigned char c
        while pos < size:
            c = buf[pos]
            if c == C_BACKSLASH:
                pos += 2
                continue
            if c == quote:
                self.pos = pos + 1
                return PyBytes_FromStringAndSize(<const char*>buf + start,
                                                 pos - start)
            pos += 1
        raise ImapResponseParserError(
            'Could not find {!r} in line {!r}'.format(chr(quote), self.line))

    cdef object read_atom(self):
        cdef Py_ssize_t start = self.pos
        cdef Py_ssize_t pos = start
        cdef Py_ssize_t size = self.size
        cdef const unsigned char* buf = self.buf
        cdef unsigned char c
        cdef int brackets = 0
        while pos < size:
            c = buf[pos]
            if c == C_BACKSLASH:
                pos += 2
                continue
            if c == C_SQ_START:
                brackets += 1
            elif c == C_SQ_END:
                if brackets > 0:
                    brackets -= 1
            elif brackets == 0 and (c == C_SPACE or c == C_LIST_END):
                break
            pos += 1
        if pos > size:
            pos = size
        self.pos = pos

        if (buf[start] == C_LITERAL_START and pos - start > 2 and
                buf[pos - 1] == C_LITERAL_END):
            return self.get_literal(start + 1, pos - 1)
        if pos == start or _is_nil(buf, start, pos):
            return None
        if _is_digits(buf, start, pos):
            return _to_int(self.line, buf, start, pos)
        return PyBytes_FromStringAndSize(<const char*>buf + start, pos - start)

    cdef object get_literal(self, Py_ssize_t start, Py_ssize_t end):
        cdef const unsigned char* buf = self.buf
        cdef Py_ssize_t expected
        if buf[end - 1] == 43:  # {123+}
            end -= 1
        if not _is_digits(buf, start, end):
            raise ImapResponseParserError(
                'Invalid literal size {!r}'.format(self.line[start - 1:end + 1]))
        expected = <Py_ssize_t>_to_int(self.line, buf, start, end)
        if not self.literals:
            raise ImapResponseParserError(
                'Literal list is empty. Line {!r}'.format(self.line))
        value = self.literals.pop(0)
        if len(value) != expected:
            raise ImapResponseParserError(
                'Expected {} but got {} . Value: {!r}'.format(
                    expected, len(value), value))
        return value


cdef inline Py_ssize_t _find(const unsigned char* buf, Py_ssize_t size,
                             unsigned char what, Py_ssize_t start):
    cdef Py_ssize_t i
    for i in range(start, size):
        if buf[i] == what:
            return i
    return -1


cdef object _between(bytes line, unsigned char opening, unsigned char closing):
    """Returns bytes between first opening char and first closing char after
    it, None if there is no opening char"""
    cdef const unsigned char* buf = <const unsigned char*>PyBytes_AS_STRING(
        line)
    cdef Py_ssize_t size = PyBytes_GET_SIZE(line)
    cdef Py_ssize_t start = _find(buf, size, opening, 0)
    cdef Py_ssize_t end
    if start < 0:
        return None
    start += 1
    end = _find(buf, size, closing, start)
    if end < 0:
        end = size
    return line[start:end]


def get_transferred(bytes line):
    """Get number of transferred data inside <>"""
    return _between(line, C_LT, C_GT)


def get_part(bytes line, default=None):
    """Get returned part name"""
    cdef object part = _between(line, C_SQ_START, C_SQ_END)
    if part is None:
        return default
    return part


cpdef tuple parse_atom_name(bytes name):
    """Splits ``BODY[HEADER]<0>`` into ``BODY`` and
    ``{'part': b'HEADER', 'transferred': b'0'}``. Names without part or
    transferred markers get an empty dict.
    """
    cdef const unsigned char* buf = <const unsigned char*>PyBytes_AS_STRING(
        name)
    cdef Py_ssize_t size = PyBytes_GET_SIZE(name)
    cdef Py_ssize_t i
    cdef unsigned char c
    for i in range(size):
        c = buf[i]
        if c == C_SQ_START or c == C_LT:
            rest = name[i:]
            return name[:i], {'part': get_part(rest),
                              'transferred': get_transferred(rest)}
    return name, {}
