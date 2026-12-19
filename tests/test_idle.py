# -*- coding: utf-8 -*-
"""
    IDLE of the blocking and the asyncio client, the socket reader

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio
import socket
import threading
import time
import unittest

from pymaillib.imap.aio import AsyncImapClient
from pymaillib.imap.entity.folder import ImapFolder
from pymaillib.imap.exceptions import ImapRuntimeError
from pymaillib.imap.exceptions.base import ImapByeByeException, \
    ImapLiteralTooLarge, ImapClientAbort, ImapUnsupportedCommand
from pymaillib.imap.imap4 import IMAP4
from pymaillib.user import UserCredentials
from tests.base import MockServerTestCase, make_message

INBOX = ImapFolder(b'INBOX', b'/', {})


class IdleCase(MockServerTestCase):

    def setUp(self):
        super().setUp()
        self.server.add_message('INBOX', make_message('first'))

    def deliver_later(self, delay=0.15, subject='news', times=1):
        def deliver():
            for number in range(times):
                time.sleep(delay)
                self.server.add_message(
                    'INBOX', make_message('{} {}'.format(subject, number)))
        thread = threading.Thread(target=deliver, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)


class SyncIdleTest(IdleCase):

    def test_new_mail(self):
        client = self.connect()
        with client:
            client.select_folder(INBOX)
            self.deliver_later()
            events = []
            for event in client.idle(timeout=5):
                events.append(event)
                if event.endswith(b'EXISTS'):
                    break
            self.assertEqual(events, [b'2 EXISTS'])
            # the connection works after DONE
            self.assertEqual(len(client.messages(INBOX)), 2)
        self.assertIn('IDLE', self.server.commands)

    def test_several_events_one_after_another(self):
        client = self.connect()
        with client:
            client.select_folder(INBOX)
            self.deliver_later(delay=0.05, times=3)
            seen = []
            for event in client.idle(timeout=5):
                seen.append(event)
                if len(seen) == 3:
                    break
            self.assertEqual(seen, [b'2 EXISTS', b'3 EXISTS', b'4 EXISTS'])
            client.noop()

    def test_timeout_ends_the_generator(self):
        client = self.connect()
        with client:
            client.select_folder(INBOX)
            started = time.monotonic()
            self.assertEqual(list(client.idle(timeout=0.3)), [])
            self.assertLess(time.monotonic() - started, 3)
            client.noop()

    def test_idle_is_renewed(self):
        client = self.connect()
        with client:
            client.select_folder(INBOX)
            self.deliver_later(delay=2.6)
            events = []
            for event in client.idle(timeout=5, renew=1):
                events.append(event)
                break
            self.assertEqual(events, [b'2 EXISTS'])
            # the event arrived after at least two rounds of IDLE
        self.assertGreaterEqual(self.server.commands.count('IDLE'), 3)

    def test_events_between_done_and_ok_are_not_lost(self):
        client = self.connect()
        with client:
            client.select_folder(INBOX)

            # the server sends an EXISTS right after the client said DONE
            # (once)
            session = self.server.sessions[0]
            original = session.cmd_idle

            def idle_with_tail(args):
                result = original(args)
                session.cmd_idle = original
                session.untagged('7 EXISTS')
                return result
            self.server.sessions[0].cmd_idle = idle_with_tail
            events = list(client.idle(timeout=0.2))
            self.assertEqual(events, [b'7 EXISTS'])

    def test_needs_a_folder_and_support(self):
        client = self.connect()
        with client:
            with self.assertRaises(ImapRuntimeError):
                next(client.idle())
        self.server.capabilities = tuple(
            c for c in self.server.capabilities if c != 'IDLE')
        client = self.connect()
        with client:
            client.select_folder(INBOX)
            with self.assertRaises(ImapUnsupportedCommand):
                next(client.idle())

    def test_outside_context(self):
        client = self.connect()
        with self.assertRaises(Exception):
            next(client.idle())

    def test_server_says_bye(self):
        client = self.connect()
        with client:
            client.select_folder(INBOX)

            def bye(session, tag, args):
                session.send(b'+ idling\r\n')
                session.send(b'* BYE shutting down\r\n')
                session.closed = True
                return b''
            self.server.hooks['IDLE'] = bye
            with self.assertRaises(ImapByeByeException):
                list(client.idle(timeout=2))


class AsyncIdleTest(IdleCase):

    def open(self):
        return AsyncImapClient.open(self.server.host, self.server.port,
                                    UserCredentials('user', 'secret'))

    def test_new_mail_and_renew(self):
        async def scenario():
            async with await self.open() as client:
                await client.select(INBOX)
                self.deliver_later(delay=1.6)
                events = []
                async for event in client.idle(timeout=5, renew=1):
                    events.append(event)
                    break
                self.assertEqual(events, [b'2 EXISTS'])
                await client.noop()
        asyncio.run(scenario())
        self.assertGreaterEqual(self.server.commands.count('IDLE'), 2)

    def test_timeout(self):
        async def scenario():
            async with await self.open() as client:
                await client.select(INBOX)
                self.assertEqual([e async for e in client.idle(timeout=0.2)],
                                 [])
                await client.noop()
        asyncio.run(scenario())


class SocketReaderTest(unittest.TestCase):
    """The reader of IMAP4 on a server which sends what it wants"""

    def serve(self, chunks, then_wait=0.0):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        self.addCleanup(listener.close)

        def run():
            conn, _ = listener.accept()
            try:
                # the greeting, then the answer to the CAPABILITY which
                # imaplib asks for in its constructor
                conn.sendall(chunks[0])
                conn.settimeout(0.5)
                try:
                    tag = conn.recv(1024).split(b' ')[0]
                except socket.timeout:    # newer imaplib does not ask
                    tag = b''
                if tag:
                    conn.sendall(b'* CAPABILITY IMAP4rev1\r\n' + tag +
                                 b' OK done\r\n')
                for chunk in chunks[1:]:
                    time.sleep(0.01)
                    conn.sendall(chunk)
                time.sleep(then_wait)
            finally:
                conn.close()
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return listener.getsockname()[1]

    def client(self, chunks, **kwargs):
        port = self.serve(chunks, **kwargs)
        imap = IMAP4('127.0.0.1', port, timeout=3)
        self.addCleanup(imap.shutdown)
        return imap

    def test_lines_and_literals_in_odd_pieces(self):
        body = b'x' * 100000
        stream = (b'* 1 FETCH (BODY[] {%d}\r\n' % len(body) + body +
                  b')\r\n* 2 EXISTS\r\n')
        pieces = [b'* OK [CAPABILITY IMAP4rev1] hi\r\n'] + \
            [stream[i:i + 7] for i in range(0, 203, 7)] + [stream[203:]]
        imap = self.client(pieces)
        self.assertIn('IMAP4REV1', imap.capabilities)
        self.assertEqual(imap.readline(), b'* 1 FETCH (BODY[] {100000}\r\n')
        self.assertEqual(imap.read(100000), body)
        self.assertEqual(imap.readline(), b')\r\n')
        self.assertEqual(imap.readline(), b'* 2 EXISTS\r\n')

    def test_has_data_sees_what_is_buffered(self):
        # two responses in one packet: the second one is in the buffer, not
        # in the socket
        imap = self.client([b'* OK [CAPABILITY IMAP4rev1] hi\r\n',
                            b'* 1 EXISTS\r\n* 2 EXISTS\r\n'], then_wait=0.5)
        self.assertTrue(imap.has_data(2))
        self.assertEqual(imap.readline(), b'* 1 EXISTS\r\n')
        self.assertTrue(imap.has_data(0))
        self.assertEqual(imap.readline(), b'* 2 EXISTS\r\n')
        self.assertFalse(imap.has_data(0.05))

    def test_timeout_does_not_break_the_reader(self):
        imap = self.client([b'* OK [CAPABILITY IMAP4rev1] hi\r\n',
                            b'* 1 EXI', b'STS\r\n'])
        imap.sock.settimeout(0.001)
        got = None
        for _ in range(500):
            try:
                got = imap.readline()
                break
            except (socket.timeout, TimeoutError):
                time.sleep(0.001)
        self.assertEqual(got, b'* 1 EXISTS\r\n')

    def test_eof(self):
        imap = self.client([b'* OK [CAPABILITY IMAP4rev1] hi\r\n',
                            b'* 1 EXISTS'])
        with self.assertRaises(ImapClientAbort):
            imap.readline()

    def test_literal_limit(self):
        imap = self.client([b'* OK [CAPABILITY IMAP4rev1] hi\r\n'])
        imap.max_literal_size = 10
        with self.assertRaises(ImapLiteralTooLarge):
            imap.read(11)


if __name__ == '__main__':
    unittest.main()
