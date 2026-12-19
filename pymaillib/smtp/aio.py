# -*- coding: utf-8 -*-
"""
    asyncio SMTP client
    ~~~~~~~~~~~~~~~~~~~
    ::

        client = await AsyncSmtpClient.connect('smtp.example.com', 587,
                                               starttls=True)
        async with client:
            await client.login('me', 'secret')
            await client.send(message)

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio
import base64
import re
import socket
import ssl as ssl_module
from typing import Dict, Iterable, List, Optional, Tuple, Union

from .._aiotls import close_writer, start_tls
from ..auth import oauthbearer_string, plain_string, xoauth2_string
from ..imap.tls import build_ssl_context
from ..user import OAuth2Credentials
from .exceptions import SmtpAuthenticationError, SmtpConnectionError, \
    SmtpError, SmtpRecipientsRefused, SmtpSenderRefused, SmtpUnsupported
from .message import prepare_message

SslArg = Union[None, bool, ssl_module.SSLContext]
_MAX_LINE = 1 << 16


def _context(value: SslArg) -> Optional[ssl_module.SSLContext]:
    if value is True:
        return build_ssl_context({})
    return value or None


class AsyncSmtpClient(object):
    """Minimal asyncio SMTP client, one command at a time"""

    def __init__(self, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, host: str, port: int,
                 timeout: float = 10, local_hostname: Optional[str] = None):
        self._reader = reader
        self._writer = writer
        self.host = host
        self.port = port
        self._timeout = timeout
        self._local_hostname = local_hostname or socket.getfqdn() or \
            'localhost'
        self._lock = asyncio.Lock()
        self.greeting = ''
        self.features: Dict[str, str] = {}
        self.authenticated = False

    # -- connection --------------------------------------------------------
    @classmethod
    async def connect(cls, host: str, port: int = 25, ssl: SslArg = None,
                      starttls: SslArg = None, timeout: float = 10,
                      local_hostname: Optional[str] = None
                      ) -> 'AsyncSmtpClient':
        """Opens the connection, reads the greeting and says EHLO

        :param ssl: TLS from the first byte (port 465): True or a context
        :param starttls: upgrade to TLS with STARTTLS (port 587): True or a
            context. The server must offer it.
        """
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=_context(ssl),
                                        limit=_MAX_LINE), timeout)
        except (OSError, asyncio.TimeoutError, ssl_module.SSLError) as exp:
            raise SmtpConnectionError('Could not connect to {}:{}: {!r}'
                                      .format(host, port, exp)) from exp
        client = cls(reader, writer, host, port, timeout, local_hostname)
        try:
            code, text = await client._reply()
            if code != 220:
                raise SmtpConnectionError(text, code)
            client.greeting = text
            await client.ehlo()
            if starttls:
                await client.starttls(starttls)
        except BaseException:
            await client.close()
            raise
        return client

    @classmethod
    async def open(cls, host: str, port: int, credentials=None,
                   ssl: SslArg = None, starttls: SslArg = None,
                   auth: Optional[str] = None, timeout: float = 10,
                   local_hostname: Optional[str] = None
                   ) -> 'AsyncSmtpClient':
        """Connects and logs in with UserCredentials (AUTH PLAIN) or
        OAuth2Credentials (XOAUTH2, or OAUTHBEARER if ``auth`` says so)"""
        client = await cls.connect(host, port, ssl, starttls, timeout,
                                   local_hostname)
        try:
            if isinstance(credentials, OAuth2Credentials):
                if str(auth or '').upper() == 'OAUTHBEARER':
                    await client.authenticate_oauthbearer(
                        credentials.username, credentials.token())
                else:
                    await client.authenticate_xoauth2(
                        credentials.username, credentials.token())
            elif credentials is not None:
                await client.login(credentials.username, credentials.password)
        except BaseException:
            await client.close()
            raise
        return client

    async def close(self):
        """Closes the connection without QUIT"""
        await close_writer(self._writer)

    async def quit(self):
        try:
            await self._command('QUIT')
        except SmtpError:
            pass
        finally:
            await self.close()

    async def __aenter__(self) -> 'AsyncSmtpClient':
        return self

    async def __aexit__(self, *exc):
        await self.quit()
        return False

    # -- low level -----------------------------------------------------------
    async def _reply(self) -> Tuple[int, str]:
        """Reads a reply (may have several lines)"""
        lines: List[str] = []
        while True:
            try:
                raw = await asyncio.wait_for(self._reader.readuntil(b'\n'),
                                             self._timeout)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError,
                    OSError, asyncio.TimeoutError) as exp:
                raise SmtpConnectionError('Connection lost: {!r}'.format(exp)
                                          ) from exp
            line = raw.decode('utf-8', 'replace').rstrip('\r\n')
            if not re.match(r'^\d{3}([ -]|$)', line):
                raise SmtpConnectionError('Bad reply {!r}'.format(line))
            lines.append(line[4:])
            if line[3:4] != '-':
                return int(line[:3]), '\n'.join(lines)

    async def _write(self, data: bytes):
        try:
            self._writer.write(data)
            await asyncio.wait_for(self._writer.drain(), self._timeout)
        except (OSError, asyncio.TimeoutError) as exp:
            raise SmtpConnectionError('Connection lost: {!r}'.format(exp)
                                      ) from exp

    async def _command(self, line: str) -> Tuple[int, str]:
        async with self._lock:
            await self._write(line.encode('utf-8') + b'\r\n')
            return await self._reply()

    # -- commands --------------------------------------------------------------
    async def ehlo(self):
        code, text = await self._command('EHLO ' + self._local_hostname)
        if code != 250:
            code, text = await self._command('HELO ' + self._local_hostname)
            if code != 250:
                raise SmtpError(text, code)
            self.features = {}
            return
        self.features = {}
        for line in text.split('\n')[1:]:
            name, _, value = line.partition(' ')
            self.features[name.lower()] = value

    def supports(self, extension: str) -> bool:
        return extension.lower() in self.features

    async def starttls(self, ssl: SslArg = True):
        """Encrypts the connection (certificate and host name are verified)"""
        if not self.supports('starttls'):
            raise SmtpUnsupported('The server does not offer STARTTLS')
        code, text = await self._command('STARTTLS')
        if code != 220:
            raise SmtpError(text, code)
        try:
            await start_tls(self._reader, self._writer,
                            _context(ssl) or build_ssl_context({}),
                            self.host, self._timeout)
        except (OSError, ssl_module.SSLError, asyncio.TimeoutError) as exp:
            raise SmtpConnectionError('TLS handshake failed: {!r}'.format(exp)
                                      ) from exp
        self.authenticated = False
        await self.ehlo()   # what the server offered before is void now

    async def login(self, username: str, password: str):
        """AUTH PLAIN"""
        await self._authenticate('PLAIN', plain_string(username, password))

    async def authenticate_xoauth2(self, username: str, access_token: str):
        await self._authenticate('XOAUTH2',
                                 xoauth2_string(username, access_token))

    async def authenticate_oauthbearer(self, username: str,
                                       access_token: str):
        await self._authenticate('OAUTHBEARER', oauthbearer_string(
            username, access_token, self.host, self.port))

    async def _authenticate(self, mechanism: str, initial: bytes):
        offered = self.features.get('auth', '').upper().split()
        if mechanism not in offered:
            raise SmtpUnsupported('The server does not offer AUTH {} '
                                  '(offers {})'.format(mechanism, offered))
        code, text = await self._command('AUTH {} {}'.format(
            mechanism, base64.b64encode(initial).decode()))
        if code == 334:
            # error as JSON (RFC 7628), an empty line ends the exchange
            code, text = await self._command('')
        if code != 235:
            raise SmtpAuthenticationError(text, code)
        self.authenticated = True

    async def noop(self):
        code, text = await self._command('NOOP')
        if code != 250:
            raise SmtpError(text, code)

    async def send(self, message, sender: Optional[str] = None,
                   recipients: Optional[Iterable[str]] = None
                   ) -> Dict[str, Tuple[int, str]]:
        """Sends the message, see :meth:`SmtpClient.send`"""
        sender, to, data = prepare_message(message, sender, recipients)
        limit = self.features.get('size', '').strip()
        if limit.isdigit() and int(limit) and len(data) > int(limit):
            raise SmtpError('The message is bigger ({} bytes) than the '
                            'server accepts ({})'.format(len(data), limit))
        async with self._lock:
            options = ''
            if self.supports('8bitmime') and any(b > 127 for b in data):
                options = ' BODY=8BITMIME'
            await self._write('MAIL FROM:<{}>{}\r\n'.format(
                sender, options).encode('utf-8'))
            code, text = await self._reply()
            if code != 250:
                await self._reset()
                raise SmtpSenderRefused(text, code)
            refused: Dict[str, Tuple[int, str]] = {}
            for address in to:
                await self._write('RCPT TO:<{}>\r\n'.format(address)
                                  .encode('utf-8'))
                code, text = await self._reply()
                if code not in (250, 251):
                    refused[address] = (code, text)
            if len(refused) == len(to):
                await self._reset()
                raise SmtpRecipientsRefused(refused)
            await self._write(b'DATA\r\n')
            code, text = await self._reply()
            if code != 354:
                await self._reset()
                raise SmtpError(text, code)
            stuffed = re.sub(rb'(?m)^\.', b'..', data)
            if not stuffed.endswith(b'\r\n'):
                stuffed += b'\r\n'
            await self._write(stuffed + b'.\r\n')
            code, text = await self._reply()
            if code != 250:
                raise SmtpError(text, code)
            return refused

    async def _reset(self):
        """After a failure of the transaction (the lock is held)"""
        try:
            await self._write(b'RSET\r\n')
            await self._reply()
        except SmtpError:
            pass
