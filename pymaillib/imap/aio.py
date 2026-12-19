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
import imaplib
import re
import ssl as ssl_module
import time
from typing import AsyncIterator, List, NamedTuple, Optional

from .commands import ImapBaseCommand
from .constants import FOLDER_UNTAGGED_KEYS, IMAP4REV1_CAPABILITY_KEYS, \
    IMAP4_COMMANDS
from .entity.email_message import EmailMessage, ImapFetchedItem
from .entity.folder import ImapFolder
from .entity.lazy import load_async
from .entity.message import ImapMessage
from .exceptions import ImapRuntimeError
from .parsers import tokenize_atom_response
from .query.builders.fetch import FetchQueryBuilder
from .query.builders.search import SearchQueryBuilder
from .query.builders.store import StoreQueryBuilder
from .utf7 import imap4_utf7_encode

_LITERAL_AT_END = re.compile(rb'\{(\d+)\+?\}$')
_FETCH_LINE = re.compile(rb'^(\d+) FETCH (.*)$', re.S)
_STATUS_LINE = re.compile(rb'^(?P<tag>\S+) (?P<status>OK|NO|BAD) ?(?P<text>.*)$',
                          re.S)
_BYTES_LIMIT = 2 ** 26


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


async def read_response(reader: asyncio.StreamReader) -> ImapResponse:
    """Reads one response from the stream: a line, every literal announced
    at the end of it and the rest of the line after the literal.

    Raises ImapRuntimeError if connection is closed.
    """
    parts = []
    literals = []
    while True:
        try:
            line = await reader.readuntil(b'\r\n')
            line = line[:-2]
        except asyncio.IncompleteReadError as exp:
            raise ImapRuntimeError('Connection closed by the server') from exp
        parts.append(line)
        match = _LITERAL_AT_END.search(line)
        if not match:
            break
        try:
            literals.append(await reader.readexactly(int(match.group(1))))
        except asyncio.IncompleteReadError as exp:
            raise ImapRuntimeError('Connection closed by the server') from exp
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
        self.capabilities = set()
        self.greeting: Optional[ImapResponse] = None
        self.selected = None
        self.selected_folder: Optional[str] = None

    # -- connection -----------------------------------------------------
    @classmethod
    async def connect(cls, host: str, port: int = imaplib.IMAP4_PORT,
                      ssl=None, timeout: float = 60) -> 'AsyncImapClient':
        """Opens connection and reads server greeting

        :param ssl: True, ssl.SSLContext or None for a not secure connection
        """
        if ssl is True:
            ssl = ssl_module.create_default_context()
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
        except BaseException:
            await client.close()
            raise
        return client

    async def close(self):
        """Closes the connection without LOGOUT"""
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except (ConnectionError, ssl_module.SSLError, OSError):
            pass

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
        if IMAP4REV1_CAPABILITY_KEYS & self.capabilities:
            self.capabilities |= IMAP4_COMMANDS

    def _update_capabilities_from(self, line: bytes):
        match = re.search(rb'\[CAPABILITY ([^\]]*)\]|^CAPABILITY (.*)$', line)
        if match:
            text = match.group(1) or match.group(2)
            self._update_capabilities(text.decode().split())

    # -- low level ------------------------------------------------------
    async def _read(self) -> ImapResponse:
        return await asyncio.wait_for(read_response(self._reader),
                                      self._timeout)

    def _next_tag(self) -> bytes:
        self._tag_number += 1
        return b'A%04d' % self._tag_number

    def _write(self, data: bytes):
        self._writer.write(data)

    def _check(self, tagged: ImapResponse):
        """Raises an exception if the command was not successful"""
        match = _STATUS_LINE.match(tagged.tag + b' ' + tagged.line)
        status = match.group('status').decode()
        text = match.group('text')
        self._update_capabilities_from(text)
        ImapBaseCommand().check_response(status, [text])
        return text

    async def _stream(self, command: bytes, literal: bytes = None,
                      ) -> AsyncIterator[ImapResponse]:
        """Sends the command and yields untagged responses until the tagged
        one arrives. The tagged status is checked when the stream ends.
        Commands are serialized with a lock which is held while the caller
        iterates, so iterate to the end (or close the generator).
        """
        async with self._lock:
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
                    yield response

    async def execute(self, command, literal: bytes = None) -> List[
            ImapResponse]:
        """Executes a command and returns all untagged responses"""
        if isinstance(command, str):
            command = command.encode()
        return [r async for r in self._stream(command, literal)]

    # -- commands -------------------------------------------------------
    async def capability(self) -> set:
        await self.execute('CAPABILITY')
        return self.capabilities

    async def noop(self):
        await self.execute('NOOP')

    async def login(self, user: str, password: str):
        await self.execute(b'LOGIN ' + quote(user) + b' ' + quote(password))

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
            b'LIST ' + quote(directory) + b' ' + _pattern(pattern))
        return [ImapFolder.build(r.line[len(b'LIST '):]) for r in responses
                if r.line.startswith(b'LIST ')]

    async def select(self, folder, readonly: bool = False) -> dict:
        """SELECT / EXAMINE a folder (name or ImapFolder). Returns the same
        dict as ``ImapClient.folder_stats``"""
        name = folder.imap_name() if isinstance(folder, ImapFolder) \
            else _pattern(folder)
        if isinstance(name, str):
            name = name.encode()
        responses = await self.execute(
            (b'EXAMINE ' if readonly else b'SELECT ') + name)
        self.selected = name
        self.selected_folder = folder.name if isinstance(folder, ImapFolder) \
            else folder
        result = {}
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

    async def close_folder(self):
        await self.execute('CLOSE')
        self.selected = None
        self.selected_folder = None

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
        async for response in self._stream(command):
            match = _FETCH_LINE.match(response.line)
            if not match:
                continue
            line = match.group(1) + b' ' + match.group(2)
            yield ImapFetchedItem(tokenize_atom_response(line,
                                                         response.literals))

    async def messages(self, folder: ImapFolder, uids='1:*',
                       sequence=None) -> List[ImapMessage]:
        """Messages of a folder with the cheap data only (UID, flags,
        envelope, size, internal date), see :meth:`load` for the rest"""
        if self.selected_folder != folder.name:
            await self.select(folder)
        query = FetchQueryBuilder(sequence, None if sequence else uids)
        query.fetch_flags().fetch_envelope().fetch_rfc822_size()
        query.fetch_internal_date()
        return [ImapMessage.from_fetched(folder, item)
                async for item in self.fetch(query)]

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

    async def search(self, query: SearchQueryBuilder) -> List[int]:
        sequence, criteria = query.build()
        command = b'SEARCH ' + (sequence + ' ' + criteria).strip().encode()
        found = []
        for response in await self.execute(command):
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

    async def idle(self, timeout: float = None) -> AsyncIterator[bytes]:
        """IDLE: yields untagged responses (``b'4 EXISTS'``) when the server
        sends them. Leave the loop (``break``) to send DONE.

        :param timeout: stop after that many seconds without any response
        """
        async with self._lock:
            tag = self._next_tag()
            self._write(tag + b' IDLE\r\n')
            await self._writer.drain()
            response = await self._read()
            if response.tag != b'+':
                self._check(response)
                raise ImapRuntimeError('Server did not start IDLE')
            try:
                while True:
                    try:
                        response = await asyncio.wait_for(
                            read_response(self._reader),
                            timeout or self._timeout)
                    except asyncio.TimeoutError:
                        if timeout:
                            return
                        raise
                    if response.tag == b'*':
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


def _pattern(value) -> bytes:
    """Folder name or pattern as a quoted string (modified UTF-7)"""
    return quote(imap4_utf7_encode(value))
