# -*- coding: utf-8 -*-
"""
    Imap4
    ~~~~~~~~~~~~~~~~
    Imap4 helper client library

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import imaplib
import select
import socket
import ssl

import collections.abc

from datetime import datetime

from typing import Any

from .constants import DEFAULT_MAX_LITERAL_SIZE, debug_level
from .tls import build_ssl_context
from .exceptions.base import ImapClientError, ImapClientAbort, \
    ImapClientReadOnlyError, ImapByeByeException, ImapRuntimeError, \
    ImapLiteralTooLarge

imaplib.IMAP4.error = ImapClientError
imaplib.IMAP4.abort = ImapClientAbort
imaplib.IMAP4.readonly = ImapClientReadOnlyError


def _profile(func):
    if func.__func__.__name__.startswith('_'):
        return func

    def wrapper(*args, **kwargs):
        start = datetime.now()
        try:
            return func(*args, **kwargs)
        finally:
            print('Function "{}" done in {}.'.format(func.__func__,
                                                     datetime.now() - start),
                  flush=True)
    return wrapper


class _LimitedLiterals(object):
    """Refuses literals which are bigger than ``max_literal_size``: a server
    could announce ``{4000000000}`` and keep the client reading for ever"""

    max_literal_size = DEFAULT_MAX_LITERAL_SIZE

    def read(self, size):
        if size > self.max_literal_size:
            raise ImapLiteralTooLarge(
                'Server announced a literal of {} bytes, the limit is '
                '{}'.format(size, self.max_literal_size))
        return super().read(size)


_CHUNK = 1 << 16
_MAXLINE = 1000000   # the same limit as imaplib


class _SocketReader(_LimitedLiterals):
    """Reads lines and literals from ``self.sock`` with its own buffer.

    ``imaplib`` reads through a file object: a timeout of the socket breaks
    that file for good (python < 3.14) and it can not tell if data is
    waiting. Its ``read`` and ``readline`` are meant to be replaced, this
    does it the same way on every python version. :meth:`has_data` is what
    IDLE needs.
    """

    def _buffer(self) -> bytearray:
        # imaplib calls read() while it is still in __init__
        buffer = self.__dict__.get('_rbuf')
        if buffer is None:
            buffer = self.__dict__['_rbuf'] = bytearray()
        return buffer

    def _fill(self, want: int = _CHUNK) -> None:
        data = self.sock.recv(max(_CHUNK, min(want, 1 << 22)))
        if not data:
            raise self.abort('socket error: EOF')
        self._buffer().extend(data)

    def read(self, size):
        """Exactly ``size`` bytes"""
        if size > self.max_literal_size:
            raise ImapLiteralTooLarge(
                'Server announced a literal of {} bytes, the limit is '
                '{}'.format(size, self.max_literal_size))
        buffer = self._buffer()
        while len(buffer) < size:
            self._fill(size - len(buffer))
        if len(buffer) == size:
            data = bytes(buffer)
            buffer.clear()
        else:
            data = bytes(buffer[:size])
            del buffer[:size]
        return data

    def readline(self):
        """One line with its line end"""
        buffer = self._buffer()
        start = 0
        while True:
            end = buffer.find(b'\n', start)
            if end >= 0:
                break
            if len(buffer) > _MAXLINE:
                raise self.error('got more than %d bytes' % _MAXLINE)
            start = len(buffer)
            self._fill()
        line = bytes(buffer[:end + 1])
        del buffer[:end + 1]
        return line

    def has_data(self, timeout: float = 0) -> bool:
        """True if a response (or the end of the connection) is waiting:
        waits up to ``timeout`` seconds"""
        if b'\n' in self._buffer():
            return True
        if getattr(self.sock, 'pending', None) and self.sock.pending():
            return True
        readable, _, _ = select.select([self.sock], [], [], max(0, timeout))
        return bool(readable)


class IMAP4(_SocketReader, imaplib.IMAP4):

    def __init__(self, host: Any, port: int, timeout: int=60):
        self._timeout = timeout
        super().__init__(host, port)

    def _create_socket(self, timeout=None):
        if timeout is None:
            timeout = self._timeout
        return socket.create_connection((self.host, self.port), timeout)

    def _check_bye(self):
        try:
            super()._check_bye()
        except ImapClientError as exp:
            raise ImapByeByeException(exp)

    def open(self, *args, **kwargs):
        try:
            super().open(*args, **kwargs)
        except BaseException as excp:
            raise ImapRuntimeError(excp)

    if __debug__:
        def __getattribute__(self, item):
            item = super().__getattribute__(item)
            if debug_level() > 5 and isinstance(item, collections.abc.Callable):
                    return _profile(item)
            return item


class IMAP4SSL(_SocketReader, imaplib.IMAP4_SSL):

    def __init__(self, host: Any, port: int, keyfile=None, certfile=None,
                 ssl_context=None, timeout: int=60):
        self._timeout = timeout
        if ssl_context is None:
            # keyfile/certfile were removed from imaplib in python 3.12 and
            # imaplib's own default context does not verify the server
            ssl_context = build_ssl_context({'keyfile': keyfile,
                                             'certfile': certfile})
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout=None):
        if timeout is None:
            timeout = self._timeout
        sock = IMAP4._create_socket(self, timeout)
        try:
            return self.ssl_context.wrap_socket(sock,
                                                server_hostname=self.host)
        except Exception as excp:
            raise ImapRuntimeError(excp)


class IMAP4Stream(_LimitedLiterals, imaplib.IMAP4_stream):

    def __init__(self, command: str):
        super().__init__(command=command.replace('stream:/', '', 1))
