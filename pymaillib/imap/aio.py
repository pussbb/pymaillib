# -*- coding: utf-8 -*-
"""
    Asyncio IMAP client
    ~~~~~~~~~~~~~~~~~~~

    Reads server responses straight from the socket as they arrive and feeds
    them to the same tokenizer / entities as the blocking
    :class:`pymaillib.imap.client.ImapClient`. Because nothing waits for the
    complete tagged response, big ``FETCH`` results are available message by
    message (``async for item in client.fetch(...)``) and ``IDLE`` can push
    server notifications to the caller the moment they are sent.

    Example::

        async with await AsyncImapClient.connect('imap.example.com', 993,
                                                 ssl=True) as client:
            await client.login('user', 'secret')
            await client.select('INBOX')
            async for item in client.fetch(FetchQueryBuilder.all('1:*')):
                print(item.uid, item.envelope.subject)
            async for event in client.idle():
                print(event)    # b'4 EXISTS'
                break

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio
import base64
import imaplib
import re
import ssl as ssl_module
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, \
    NamedTuple, Optional, Set

from .._aiotls import close_writer, start_tls
from .commands import ImapBaseCommand
from .commands.login import choose_mechanism, initial_response
from .tls import build_ssl_context
from .constants import IDLE_RENEW, IMAP4_PORT, DEFAULT_MAX_LITERAL_SIZE, FLAG_DELETED, FOLDER_UNTAGGED_KEYS, IMAP4REV1_CAPABILITY_KEYS, \
    IMAP4_COMMANDS
from .entity.email_message import EmailMessage, ImapFetchedItem
from .entity.folder import ImapFolder
from .entity.lazy import load_async
from .entity.message import ImapMessage, Attachment
from .entity.message_ops import as_messages, group_by_folder, apply_flags, \
    flag_list, moved, parse_copyuid, attachment_of, map_tree
from .entity.streaming import TransferDecoder
from .exceptions import ImapRuntimeError, ImapUidValidityChanged, \
    ImapUnsupportedCommand, ImapLiteralTooLarge, ImapConnectionLost, \
    ImapAuthorizationException, ImapClientError
from .parsers import tokenize_atom_response, ResponseTokenizer
from .query.builders import build_sequence
from .query.builders.fetch import FetchQueryBuilder
from .query.builders.search import SearchQueryBuilder
from .query.builders.store import StoreQueryBuilder
from .utf7 import imap4_utf7_encode

_LITERAL_AT_END = re.compile(rb'\{(\d+)\+?\}$')
_FETCH_LINE = re.compile(rb'^(\d+) FETCH (.*)$', re.S)
_STATUS_LINE = re.compile(rb'^(?P<tag>\S+) (?P<status>OK|NO|BAD) ?(?P<text>.*)$',
                          re.S)
_BYTES_LIMIT = 2 ** 26


#: Errors which mean that the connection does not work any more
LOST_CONNECTION = (ImapConnectionLost, OSError, EOFError,
                   asyncio.TimeoutError, asyncio.IncompleteReadError)


class ImapResponse(NamedTuple):
    """One logical server response (a line with all its literals)

    ``tag`` is ``b'*'`` for untagged responses, ``b'+'`` for continuation
    requests and the command tag for the final response of a command.
    """
    tag: bytes
    line: bytes
    literals: List[bytes]


def quote(value) -> bytes:
    """Quoted string for IMAP command arguments"""
    if isinstance(value, str):
        value = value.encode('utf-8')
    return b'"' + value.replace(b'\\', b'\\\\').replace(b'"', b'\\"') + b'"'


async def read_response(reader: asyncio.StreamReader,
                        max_literal_size: int = DEFAULT_MAX_LITERAL_SIZE
                        ) -> ImapResponse:
    """Reads one response from the stream: a line, every literal announced
    at the end of it and the rest of the line after the literal.

    Raises ImapRuntimeError if connection is closed and ImapLiteralTooLarge
    if a literal is bigger than ``max_literal_size``.
    """
    parts = []
    literals = []
    while True:
        try:
            line = await reader.readuntil(b'\r\n')
            line = line[:-2]
        except asyncio.IncompleteReadError as exp:
            raise ImapConnectionLost('Connection closed by the server') \
                from exp
        parts.append(line)
        match = _LITERAL_AT_END.search(line)
        if not match:
            break
        size = int(match.group(1))
        if size > max_literal_size:
            raise ImapLiteralTooLarge(
                'Server announced a literal of {} bytes, the limit is '
                '{}'.format(size, max_literal_size))
        try:
            literals.append(await reader.readexactly(size))
        except asyncio.IncompleteReadError as exp:
            raise ImapConnectionLost('Connection closed by the server') \
                from exp
    full = b''.join(parts)
    tag, _, rest = full.partition(b' ')
    return ImapResponse(tag, rest, literals)


class AsyncImapClient(object):
    """Minimal asyncio IMAP client. Commands are executed one at a time."""

    def __init__(self, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, timeout: float = 60):
        self._reader = reader
        self._writer = writer
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._tag_number = 0
        self.capabilities: Set[str] = set()
        self.greeting: Optional[ImapResponse] = None
        self.selected: Optional[bytes] = None
        self.selected_folder: Optional[str] = None
        self.selected_stats: Dict[str, Any] = {}
        #: the connection is dropped when the server announces more
        self.max_literal_size = DEFAULT_MAX_LITERAL_SIZE
        self.authenticated = False
        #: how many times a lost connection is restored (clients made by
        #: :meth:`open` only) and the pause before the first attempt
        self.reconnect_attempts = 0
        self.reconnect_delay = 0.0
        self._reopen: Optional[Callable[[], Awaitable['AsyncImapClient']]] \
            = None
        self._lost = False
        self._readonly = False
        self.last_status_text = b''

    # -- connection -----------------------------------------------------
    @classmethod
    async def connect(cls, host: str, port: int = IMAP4_PORT,
                      ssl=None, timeout: float = 60, starttls=None
                      ) -> 'AsyncImapClient':
        """Opens connection and reads server greeting

        :param ssl: True, ssl.SSLContext or None for a not secure connection.
            TLS from the first byte (port 993), the certificate is verified
        :param starttls: True or ssl.SSLContext: upgrade the connection with
            STARTTLS (port 143) before anything else is sent. If the server
            does not offer it the connection is closed.
        """
        if ssl is True:
            ssl = build_ssl_context({})
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl or None,
                                    limit=_BYTES_LIMIT),
            timeout)
        client = cls(reader, writer, timeout)
        try:
            client.greeting = await client._read()
            if client.greeting.tag != b'*':
                raise ImapRuntimeError('Unexpected greeting {}'.format(
                    client.greeting))
            client._update_capabilities_from(client.greeting.line)
            if starttls:
                await client.starttls(host, starttls)
        except BaseException:
            await client.close()
            raise
        return client

    async def starttls(self, host: str, context=True):
        """STARTTLS: encrypts the connection. Call it before the login."""
        if 'STARTTLS' not in self.capabilities:
            await self.capability()
        if 'STARTTLS' not in self.capabilities:
            raise ImapRuntimeError('Server does not offer STARTTLS')
        await self.execute('STARTTLS')
        if context is True:
            context = build_ssl_context({})
        try:
            await start_tls(self._reader, self._writer, context, host,
                            self._timeout)
        except (OSError, ssl_module.SSLError, asyncio.TimeoutError) as exp:
            raise ImapRuntimeError('TLS handshake failed: {!r}'.format(exp)
                                   ) from exp
        # what the server told before is void
        self.capabilities = set()
        await self.capability()

    @classmethod
    async def open(cls, host: str, port: int, credentials, ssl=None,
                   starttls=None, auth: Optional[str] = None,
                   timeout: float = 60, reconnect: int = 1,
                   reconnect_delay: float = 0.5) -> 'AsyncImapClient':
        """Connects and logs in. When the connection is lost the client
        connects again, logs in, selects the folder again and repeats the
        command, but only if it is a read only one (FETCH, SEARCH, LIST,
        SELECT ...) and nothing was received of it yet. Commands which change
        something fail with ImapConnectionLost, the next command uses the new
        connection.

        :param credentials: UserCredentials (LOGIN or PLAIN) or
            OAuth2Credentials (XOAUTH2, or OAUTHBEARER with ``auth``)
        :param reconnect: attempts, 0 - never
        """
        async def once() -> 'AsyncImapClient':
            client = await cls.connect(host, port, ssl, timeout, starttls)
            try:
                await client.login_with(credentials, auth, host, port)
            except BaseException:
                await client.close()
                raise
            return client

        client = await once()
        client._reopen = once
        client.reconnect_attempts = reconnect
        client.reconnect_delay = reconnect_delay
        return client

    async def login_with(self, credentials, mechanism: Optional[str] = None,
                         host: Optional[str] = None,
                         port: Optional[int] = None):
        """Logs in with UserCredentials or OAuth2Credentials"""
        chosen = choose_mechanism(credentials, mechanism)
        if chosen == 'LOGIN':
            await self.login(credentials.username, str(credentials.password))
        else:
            await self.authenticate(chosen, initial_response(
                chosen, credentials, host, port))

    @property
    def closed(self) -> bool:
        """True if the connection is closed (by us or by the server)"""
        return self._writer.is_closing() or self._reader.at_eof()

    async def close(self):
        """Closes the connection without LOGOUT"""
        await close_writer(self._writer)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()
        return False

    # -- capabilities ---------------------------------------------------
    def supports(self, name: str) -> bool:
        return name.upper() in self.capabilities

    def _update_capabilities(self, names):
        self.capabilities |= {n.upper() for n in names}
        # THREAD=REFERENCES also means THREAD
        self.capabilities |= {n.partition('=')[0] for n in self.capabilities}
        if IMAP4REV1_CAPABILITY_KEYS & self.capabilities:
            self.capabilities |= IMAP4_COMMANDS

    def _update_capabilities_from(self, line: bytes):
        match = re.search(rb'\[CAPABILITY ([^\]]*)\]|^CAPABILITY (.*)$', line)
        if match:
            text = match.group(1) or match.group(2)
            self._update_capabilities(text.decode().split())

    # -- low level ------------------------------------------------------
    async def _read(self) -> ImapResponse:
        try:
            return await asyncio.wait_for(
                read_response(self._reader, self.max_literal_size),
                self._timeout)
        except ImapLiteralTooLarge:
            # the data of the literal is still on its way: the stream is
            # of no use any more
            await self.close()
            raise

    def _next_tag(self) -> bytes:
        self._tag_number += 1
        return b'A%04d' % self._tag_number

    def _write(self, data: bytes):
        self._writer.write(data)

    def _check(self, tagged: ImapResponse):
        """Raises an exception if the command was not successful"""
        match = _STATUS_LINE.match(tagged.tag + b' ' + tagged.line)
        if match is None:
            raise ImapRuntimeError('Malformed response {!r}'.format(tagged))
        status = match.group('status').decode()
        text = match.group('text')
        self.last_status_text = text
        self._update_capabilities_from(text)
        ImapBaseCommand().check_response(status, [text])
        return text

    async def _exchange(self, command: bytes, literal: Optional[bytes] = None,
                        ) -> AsyncIterator[ImapResponse]:
        """Sends the command and yields untagged responses until the tagged
        one arrives. The caller holds the lock."""
        tag = self._next_tag()
        if literal is not None:
            self._write(tag + b' ' + command + b' {%d}\r\n' % len(literal))
            await self._writer.drain()
            response = await self._read()
            if response.tag != b'+':
                # server refused the literal: this is the tagged response
                self._check(response)
                return
            self._write(literal + b'\r\n')
        else:
            self._write(tag + b' ' + command + b'\r\n')
        await self._writer.drain()
        while True:
            response = await self._read()
            if response.tag == tag:
                self._check(response)
                return
            if response.tag == b'*':
                if response.line[:3].upper() == b'BYE' and \
                        not command.upper().startswith(b'LOGOUT'):
                    raise ImapConnectionLost(
                        'Server closed the connection: {!r}'.format(
                            response.line))
                yield response

    async def _stream(self, command: bytes, literal: Optional[bytes] = None,
                      idempotent: bool = False
                      ) -> AsyncIterator[ImapResponse]:
        """Yields untagged responses of the command. Commands are serialized
        with a lock which is held while the caller iterates, so iterate to
        the end (or close the generator).

        If the connection is lost before the first response, a client made by
        :meth:`open` connects again and repeats a command which is
        ``idempotent``.
        """
        attempt = 0
        while True:
            yielded = False
            try:
                async with self._lock:
                    if self._lost and self._reopen is not None:
                        await self._restore()
                    async for response in self._exchange(command, literal):
                        yielded = True
                        yield response
                return
            except LOST_CONNECTION:
                self._lost = True
                if yielded or not idempotent or self._reopen is None or \
                        attempt >= self.reconnect_attempts:
                    raise
                attempt += 1

    async def _restore(self):
        """New connection in place of the lost one (the lock is held)"""
        last: Optional[BaseException] = None
        for number in range(max(1, self.reconnect_attempts)):
            if number and self.reconnect_delay:
                await asyncio.sleep(self.reconnect_delay * 2 ** (number - 1))
            elif self.reconnect_delay and not number:
                await asyncio.sleep(self.reconnect_delay)
            try:
                await close_writer(self._writer)
                assert self._reopen is not None
                fresh = await self._reopen()
                self._reader, self._writer = fresh._reader, fresh._writer
                self.greeting = fresh.greeting
                self.capabilities = fresh.capabilities
                self._lost = False
                if self.selected_folder is not None and self.selected:
                    await self._reselect()
                return
            except ImapAuthorizationException:
                raise
            except LOST_CONNECTION + (ImapRuntimeError,) as exp:
                last = exp
        self._lost = True
        raise ImapConnectionLost('Could not restore the connection: '
                                 '{}'.format(last)) from last

    async def _reselect(self):
        command = (b'EXAMINE ' if self._readonly else b'SELECT ') + \
            self.selected
        responses = [r async for r in self._exchange(command)]
        self.selected_stats = _select_stats(responses)

    async def execute(self, command, literal: bytes = None,
                      idempotent: bool = False) -> List[ImapResponse]:
        """Executes a command and returns all untagged responses"""
        if isinstance(command, str):
            command = command.encode()
        return [r async for r in self._stream(command, literal, idempotent)]

    # -- commands -------------------------------------------------------
    async def capability(self) -> set:
        await self.execute('CAPABILITY')
        return self.capabilities

    async def noop(self):
        await self.execute('NOOP', idempotent=True)

    async def login(self, user: str, password: str):
        if 'LOGINDISABLED' in self.capabilities:
            raise ImapAuthorizationException(
                'The server disabled LOGIN on this connection: it wants an '
                'encrypted connection (ssl or starttls)')
        await self.execute(b'LOGIN ' + quote(user) + b' ' + quote(password))
        self.authenticated = True

    async def authenticate(self, mechanism: str, initial: bytes):
        """AUTHENTICATE with PLAIN, XOAUTH2 or OAUTHBEARER. ``initial`` is
        the response of the client (see :mod:`pymaillib.auth`)."""
        mechanism = mechanism.upper()
        if 'AUTH=' + mechanism not in self.capabilities:
            raise ImapAuthorizationException(
                'The server does not offer AUTH={}'.format(mechanism))
        encoded = base64.b64encode(initial)
        async with self._lock:
            tag = self._next_tag()
            sasl_ir = self.supports('SASL-IR')
            command = tag + b' AUTHENTICATE ' + mechanism.encode()
            if sasl_ir:
                command += b' ' + (encoded or b'=')
            self._write(command + b'\r\n')
            await self._writer.drain()
            sent = sasl_ir
            while True:
                response = await self._read()
                if response.tag == b'+':
                    # the first one asks for the response, the next ones are
                    # error descriptions (JSON): an empty line ends it
                    self._write((b'' if sent else encoded) + b'\r\n')
                    sent = True
                    await self._writer.drain()
                elif response.tag == tag:
                    try:
                        self._check(response)
                    except ImapAuthorizationException:
                        raise
                    except ImapClientError as exp:
                        raise ImapAuthorizationException(exp) from exp
                    self.authenticated = True
                    return

    async def logout(self):
        try:
            await self.execute('LOGOUT')
        finally:
            await self.close()

    async def namespace(self) -> bytes:
        responses = await self.execute('NAMESPACE')
        return responses[0].line[len(b'NAMESPACE '):] if responses else b''

    async def folders(self, directory: str = '', pattern: str = '*') \
            -> List[ImapFolder]:
        responses = await self.execute(
            b'LIST ' + quote(directory) + b' ' + _pattern(pattern),
            idempotent=True)
        return [ImapFolder.build(r.line[len(b'LIST '):]) for r in responses
                if r.line.startswith(b'LIST ')]

    async def select(self, folder, readonly: bool = False) -> dict:
        """SELECT / EXAMINE a folder (name or ImapFolder). Returns the same
        dict as ``ImapClient.folder_stats``"""
        name = folder.imap_name() if isinstance(folder, ImapFolder) \
            else _pattern(folder)
        if isinstance(name, str):
            name = name.encode()
        # a failed SELECT leaves nothing selected
        self.selected = None
        self.selected_folder = None
        self.selected_stats = {}
        responses = await self.execute(
            (b'EXAMINE ' if readonly else b'SELECT ') + name,
            idempotent=True)
        self.selected = name
        self._readonly = readonly
        self.selected_folder = folder.name if isinstance(folder, ImapFolder) \
            else folder
        self.selected_stats = _select_stats(responses)
        return self.selected_stats

    @property
    def selected_uidvalidity(self) -> Optional[int]:
        """UIDVALIDITY of the selected folder"""
        return self.selected_stats.get('UIDVALIDITY')

    @property
    def selected_highest_modseq(self) -> Optional[int]:
        """HIGHESTMODSEQ of the selected folder (None without CONDSTORE)"""
        return self.selected_stats.get('HIGHESTMODSEQ')

    async def ensure_selected(self, folder: ImapFolder,
                              uidvalidity: int = None):
        """Selects the folder if needed and checks that UIDs of an earlier
        listing are still valid (raises ImapUidValidityChanged)"""
        if self.selected_folder != folder.name:
            await self.select(folder)
        if uidvalidity is not None and \
                self.selected_uidvalidity != uidvalidity:
            raise ImapUidValidityChanged(
                'UIDVALIDITY of {} is {} but it was {}: list the folder '
                'again'.format(folder.name, self.selected_uidvalidity,
                               uidvalidity))

    async def close_folder(self):
        await self.execute('CLOSE')
        self.selected = None
        self.selected_folder = None
        self.selected_stats = {}

    async def create_folder(self, name: str):
        await self.execute(b'CREATE ' + _pattern(name))

    async def delete_folder(self, name: str):
        await self.execute(b'DELETE ' + _pattern(name))

    async def fetch(self, query: FetchQueryBuilder) \
            -> AsyncIterator[ImapFetchedItem]:
        """Yields ImapFetchedItem for every message as soon as the server
        sent it"""
        if not isinstance(query, FetchQueryBuilder):
            raise ImapRuntimeError('query must be a FetchQueryBuilder')
        sequence, items = query.build()
        command = b'FETCH ' + sequence.encode() + b' ' + items.encode()
        if query.uids:
            command = b'UID ' + command
        async for response in self._stream(command, idempotent=True):
            match = _FETCH_LINE.match(response.line)
            if not match:
                continue
            line = match.group(1) + b' ' + match.group(2)
            yield ImapFetchedItem(tokenize_atom_response(line,
                                                         response.literals))

    async def messages(self, folder: ImapFolder, uids='1:*',
                       sequence=None, changed_since: int = None) \
            -> List[ImapMessage]:
        """Messages of a folder with the cheap data only (UID, flags,
        envelope, size, internal date), see :meth:`load` for the rest"""
        if self.selected_folder != folder.name:
            await self.select(folder)
        query = FetchQueryBuilder(sequence, None if sequence else uids)
        query.fetch_flags().fetch_envelope().fetch_rfc822_size()
        query.fetch_internal_date()
        if changed_since is not None:
            if not self.supports('CONDSTORE'):
                raise ImapUnsupportedCommand('CONDSTORE')
            query.changed_since(changed_since)
        elif self.supports('CONDSTORE'):
            query.fetch_modseq()
        validity = self.selected_uidvalidity
        return [ImapMessage.from_fetched(folder, item, validity)
                async for item in self.fetch(query)]

    async def changes(self, folder: ImapFolder, since_modseq: int):
        """Messages added or changed since ``since_modseq`` (CONDSTORE).
        Deleted messages are not reported (that needs QRESYNC).

        :return: (list of ImapMessage, highest mod-sequence)
        """
        await self.select(folder)
        messages = await self.messages(folder, changed_since=since_modseq)
        highest = max([self.selected_highest_modseq or 0] +
                      [m.modseq or 0 for m in messages])
        return messages, highest

    async def iter_messages(self, folder: ImapFolder, page_size: int = 500,
                            reverse: bool = False,
                            query: SearchQueryBuilder = None
                            ) -> AsyncIterator[ImapMessage]:
        """Async generator of messages, ``page_size`` are fetched at a time
        ::

            async for msg in client.iter_messages(folder, page_size=200):
                ...
        """
        await self.select(folder)
        uids = await self.search(query or SearchQueryBuilder().all(),
                                 uid=True)
        if reverse:
            uids.reverse()
        for start in range(0, len(uids), page_size):
            page = uids[start:start + page_size]
            by_uid = {m.uid: m for m in await self.messages(folder, uids=page)}
            for uid in page:
                if uid in by_uid:
                    yield by_uid[uid]

    async def load(self, *args):
        """Loads lazy attributes of messages and attachments::

            text = await client.load(msg.text)
            text, html = await client.load(msg.text, msg.html)
            await client.load(msg, 'headers', 'attachments')

        :return: the value, or list of values if there are several arguments
        """
        return await load_async(self, args)

    async def store(self, query: StoreQueryBuilder) -> List[dict]:
        args = query.build()
        command = b'STORE ' + b' '.join(a.encode() for a in args)
        if query.uids:
            command = b'UID ' + command
        result = []
        for response in await self.execute(command):
            match = _FETCH_LINE.match(response.line)
            if match:
                result.append(dict(tokenize_atom_response(
                    match.group(1) + b' ' + match.group(2),
                    response.literals)))
        return result

    async def search(self, query: SearchQueryBuilder, uid: bool = False) \
            -> List[int]:
        sequence, criteria = query.build()
        command = b'SEARCH ' + (sequence + ' ' + criteria).strip().encode()
        if uid:
            command = b'UID ' + command
        found: List[int] = []
        for response in await self.execute(command, idempotent=True):
            if response.line.startswith(b'SEARCH'):
                found.extend(int(i) for i in response.line.split()[1:])
        return found

    async def expunge(self) -> List[int]:
        return [int(r.line.split()[0]) for r in await self.execute('EXPUNGE')
                if r.line.endswith(b'EXPUNGE')]

    async def append(self, folder, message: EmailMessage, flags=None):
        """Appends a message to a folder. Returns UID if the server supports
        UIDPLUS, otherwise 0"""
        name = folder.imap_name() if isinstance(folder, ImapFolder) \
            else _pattern(folder)
        if isinstance(name, str):
            name = name.encode()
        command = b'APPEND ' + name
        if flags:
            command += b' (' + ' '.join(flags).encode() + b')'
        # Time2Internaldate returns already quoted string
        command += b' ' + imaplib.Time2Internaldate(time.time()).encode()
        await self.execute(command, message.as_bytes())
        return 0

    async def idle(self, timeout: Optional[float] = None,
                   renew: float = IDLE_RENEW) -> AsyncIterator[bytes]:
        """IDLE: yields untagged responses (``b'4 EXISTS'``) when the server
        sends them. Leave the loop (``break``) to send DONE. Servers drop a
        client which idles for 30 minutes: IDLE is ended and started again
        every ``renew`` seconds, the caller does not see it.

        :param timeout: stop after that many seconds without any response
        :param renew: seconds after which IDLE is started again
        """
        loop = asyncio.get_running_loop()
        quiet_since = loop.time()
        async with self._lock:
            while True:
                tag = self._next_tag()
                self._write(tag + b' IDLE\r\n')
                await self._writer.drain()
                response = await self._read()
                if response.tag != b'+':
                    self._check(response)
                    raise ImapRuntimeError('Server did not start IDLE')
                round_ends = loop.time() + max(1.0, renew)
                try:
                    while True:
                        limit = round_ends
                        if timeout is not None:
                            limit = min(limit, quiet_since + timeout)
                        wait = limit - loop.time()
                        if wait <= 0:
                            break
                        try:
                            response = await asyncio.wait_for(
                                read_response(self._reader,
                                              self.max_literal_size), wait)
                        except asyncio.TimeoutError:
                            break
                        if response.tag == b'*':
                            if response.line[:3].upper() == b'BYE':
                                raise ImapConnectionLost(
                                    'Server closed the connection')
                            quiet_since = loop.time()
                            yield response.line
                finally:
                    # always leave IDLE otherwise the connection is unusable
                    self._write(b'DONE\r\n')
                    await self._writer.drain()
                    while True:
                        response = await self._read()
                        if response.tag == tag:
                            self._check(response)
                            break
                if timeout is not None and \
                        loop.time() - quiet_since >= timeout:
                    return

    # -- JavaMail like operations on messages ----------------------------
    async def _store_flags(self, messages, flags, mode: str):
        messages = as_messages(messages)
        flags = flag_list(flags)
        for folder, validity, group in group_by_folder(messages):
            await self.ensure_selected(folder, validity)
            query = StoreQueryBuilder(uids=[m.uid for m in group])
            getattr(query, mode)(*flags)
            apply_flags(group, await self.store(query))
        return messages

    async def add_flags(self, messages, *flags) -> List[ImapMessage]:
        """``await client.add_flags(msg, '\\\\Seen')``; ``msg.flags`` is
        updated"""
        return await self._store_flags(messages, flags, 'add')

    async def remove_flags(self, messages, *flags) -> List[ImapMessage]:
        return await self._store_flags(messages, flags, 'remove')

    async def replace_flags(self, messages, *flags) -> List[ImapMessage]:
        return await self._store_flags(messages, flags, 'replace')

    async def delete(self, messages, expunge: bool = True):
        """Marks messages as \\\\Deleted and removes them from the server"""
        messages = await self.add_flags(messages, FLAG_DELETED)
        if not expunge:
            return messages
        for folder, validity, group in group_by_folder(messages):
            await self.ensure_selected(folder, validity)
            await self._expunge([m.uid for m in group])
            for message in group:
                message.expunged = True
        return messages

    async def _expunge(self, uids: List[int]):
        if self.supports('UIDPLUS'):
            await self.execute(b'UID EXPUNGE ' + build_sequence(uids).encode())
        else:
            await self.expunge()

    async def _target_folder(self, folder) -> ImapFolder:
        if isinstance(folder, ImapFolder):
            return folder
        for candidate in await self.folders():
            if candidate.name == folder:
                return candidate
        raise ImapRuntimeError('Folder {} does not exist'.format(folder))

    def _copyuid(self, responses: List[ImapResponse]):
        """COPYUID response code (tagged or untagged)"""
        for text in [self.last_status_text] + [r.line for r in responses]:
            validity, mapping = parse_copyuid(text)
            if validity is not None:
                return validity, mapping
        return None, {}

    async def copy(self, messages, folder) -> Dict[int, int]:
        """Copies messages to the folder (ImapFolder or its name)

        :return: {uid in the source folder: uid in the target folder}
        """
        messages = as_messages(messages)
        target = await self._target_folder(folder)
        result = {}
        for source, validity, group in group_by_folder(messages):
            await self.ensure_selected(source, validity)
            responses = await self.execute(
                b'UID COPY ' + build_sequence([m.uid for m in group]).encode()
                + b' ' + _folder_arg(target))
            result.update(self._copyuid(responses)[1])
        return result

    async def move(self, messages, folder) -> List[ImapMessage]:
        """Moves messages (MOVE, or COPY and delete without it). The message
        objects follow the move: ``folder`` and ``uid`` are the new ones."""
        messages = as_messages(messages)
        target = await self._target_folder(folder)
        for source, validity, group in group_by_folder(messages):
            await self.ensure_selected(source, validity)
            uids = [m.uid for m in group]
            command = b' ' + build_sequence(uids).encode() + b' ' + \
                _folder_arg(target)
            if self.supports('MOVE'):
                responses = await self.execute(b'UID MOVE' + command)
            else:
                responses = await self.execute(b'UID COPY' + command)
                copied = self._copyuid(responses)
                await self.add_flags(group, FLAG_DELETED)
                await self._expunge(uids)
                moved(group, target, *copied)
                continue
            moved(group, target, *self._copyuid(responses))
        return messages

    async def sort(self, criteria: List[str], query: SearchQueryBuilder = None,
                   charset: str = 'UTF-8', uid: bool = True) -> List[int]:
        """SORT (RFC 5256) of the selected folder, returns UIDs"""
        search = str(query) if query is not None else 'ALL'
        command = 'SORT ({}) {} {}'.format(' '.join(criteria), charset, search)
        responses = await self.execute(('UID ' if uid else '') + command,
                                       idempotent=True)
        found: List[int] = []
        for response in responses:
            if response.line.startswith(b'SORT'):
                found.extend(int(i) for i in response.line.split()[1:])
        return found

    async def sorted_messages(self, folder: ImapFolder, criteria: List[str],
                              query: SearchQueryBuilder = None
                              ) -> List[ImapMessage]:
        await self.select(folder)
        uids = await self.sort(criteria, query)
        by_uid = {m.uid: m for m in await self.messages(folder, uids=uids)} \
            if uids else {}
        return [by_uid[uid] for uid in uids if uid in by_uid]

    async def thread(self, algorithm: str = 'REFERENCES',
                     query: SearchQueryBuilder = None, charset: str = 'UTF-8',
                     uid: bool = True) -> list:
        """THREAD of the selected folder: nested lists of UIDs"""
        search = str(query) if query is not None else 'ALL'
        command = 'THREAD {} {} {}'.format(algorithm, charset, search)
        responses = await self.execute(('UID ' if uid else '') + command,
                                       idempotent=True)
        for response in responses:
            if response.line.startswith(b'THREAD'):
                data = response.line[len(b'THREAD'):].strip()
                return list(ResponseTokenizer(data, [])) if data else []
        return []

    async def threads(self, folder: ImapFolder, algorithm: str = 'REFERENCES',
                      query: SearchQueryBuilder = None) -> list:
        await self.select(folder)
        tree = await self.thread(algorithm, query)
        by_uid = {m.uid: m for m in await self.messages(folder)}
        return map_tree(tree, by_uid)

    async def stream(self, attachment, chunk_size: int = 65536
                     ) -> AsyncIterator[bytes]:
        """Async generator of the decoded content of an attachment, only
        ``chunk_size`` bytes are fetched at a time::

            async for chunk in client.stream(attachment):
                out.write(chunk)
        """
        attachment = attachment_of(attachment)
        message, part = attachment.message, attachment.part
        await self.ensure_selected(message.folder, message.uidvalidity)
        decoder = TransferDecoder(part.encoding)
        total, offset = part.size, 0
        while total is None or offset < total:
            size = chunk_size if total is None \
                else min(chunk_size, total - offset)
            query = FetchQueryBuilder(uids=[message.uid])
            query.fetch_body_peek(part.mime_id, size, offset)
            data = b''
            async for item in self.fetch(query):
                data = item.get_fetched_part(part.mime_id) or b''
            if not data:
                break
            offset += len(data)
            decoded = decoder.feed(data)
            if decoded:
                yield decoded
        decoded = decoder.finish()
        if decoded:
            yield decoded

    async def special_folder(self, use: str) -> Optional[ImapFolder]:
        """Folder with the role (RFC 6154): ``'\\\\Sent'``, ``'\\\\Trash'`` ..."""
        for folder in await self.folders():
            if folder.special_use and folder.special_use.lower() == \
                    use.lower():
                return folder
        return None


def _folder_arg(folder: ImapFolder) -> bytes:
    name = folder.imap_name()
    return name if isinstance(name, bytes) else name.encode()


def _select_stats(responses: List[ImapResponse]) -> Dict[str, Any]:
    """Untagged responses of SELECT -> ``{'EXISTS': 3, 'UIDVALIDITY': 1 ..}``"""
    result: Dict[str, Any] = {}
    for response in responses:
        line = response.line
        match = re.match(rb'(\d+) (EXISTS|RECENT)$', line)
        if match:
            result[match.group(2).decode()] = int(match.group(1))
            continue
        # * FLAGS (...)   or   * OK [UIDVALIDITY 1] text
        match = re.match(rb'FLAGS \((.*)\)$', line) or re.match(
            rb'OK \[(?:PERMANENTFLAGS) \((.*?)\)\]', line)
        if match:
            key = 'FLAGS' if line.startswith(b'FLAGS') else 'PERMANENTFLAGS'
            result[key] = match.group(1).split(b' ')
            continue
        match = re.match(rb'OK \[([A-Z]+) (\d+)\]', line)
        if match and match.group(1).decode() in FOLDER_UNTAGGED_KEYS:
            result[match.group(1).decode()] = int(match.group(2))
    return result


def _pattern(value) -> bytes:
    """Folder name or pattern as a quoted string (modified UTF-7)"""
    return quote(imap4_utf7_encode(value))
