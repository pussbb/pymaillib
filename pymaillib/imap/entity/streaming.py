# -*- coding: utf-8 -*-
"""
    Incremental decoding of Content-Transfer-Encoding
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    Used to stream big attachments chunk by chunk (``client.stream``):
    chunks come in arbitrary sizes, so a chunk can end in the middle of a
    base64 quartet or of a quoted-printable line.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import base64
import binascii
import quopri

from .email_message import decode_part


class _Part(object):
    def __init__(self, encoding):
        self.encoding = encoding


class TransferDecoder(object):
    """``feed()`` chunks of an encoded body, collect decoded data

    ::

        decoder = TransferDecoder('base64')
        data = decoder.feed(chunk1) + decoder.feed(chunk2) + decoder.finish()
    """

    def __init__(self, encoding):
        self.encoding = (encoding or '7bit').lower()
        self._buffer = b''

    def feed(self, data: bytes) -> bytes:
        if self.encoding == 'base64':
            return self._base64(data)
        if self.encoding == 'quoted-printable':
            return self._quopri(data)
        if self.encoding in ('7bit', '8bit', 'binary'):
            return data
        # uuencode and friends: decoded when everything has arrived
        self._buffer += data
        return b''

    def finish(self) -> bytes:
        """Decodes what is left"""
        rest, self._buffer = self._buffer, b''
        if self.encoding == 'base64':
            rest = rest + b'=' * (-len(rest) % 4)
            try:
                return base64.b64decode(rest)
            except binascii.Error:
                return b''
        if self.encoding == 'quoted-printable':
            return quopri.decodestring(rest)
        if self.encoding in ('7bit', '8bit', 'binary') or not rest:
            return b''
        decoded = decode_part(_Part(self.encoding), rest)
        return rest if decoded is None else decoded

    def _base64(self, data: bytes) -> bytes:
        data = self._buffer + b''.join(data.split())
        usable = len(data) - len(data) % 4
        self._buffer = data[usable:]
        if not usable:
            return b''
        try:
            return base64.b64decode(data[:usable])
        except binascii.Error:
            # drop characters which are not base64 (the same is done by
            # the non strict decoders of the email package)
            clean = bytes(c for c in data[:usable] if c in _B64)
            clean += b'=' * (-len(clean) % 4)
            return base64.b64decode(clean)

    def _quopri(self, data: bytes) -> bytes:
        data = self._buffer + data
        # a line may end with the soft break "=" and the next chunk continues
        # it: decode complete lines only
        cut = data.rfind(b'\n') + 1
        self._buffer = data[cut:]
        return quopri.decodestring(data[:cut]) if cut else b''


_B64 = frozenset(b'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz'
                 b'0123456789+/=')
