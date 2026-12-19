# -*- coding: utf-8 -*-
"""
    AsyncImapClient (pymaillib.imap.aio) against the mock server

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio
import unittest

from pymaillib.imap.aio import AsyncImapClient, read_response, quote
from pymaillib.imap.entity.email_message import EmailMessage
from pymaillib.imap.exceptions import ImapRuntimeError
from pymaillib.imap.exceptions.base import ImapAuthorizationException, \
    ImapClientException
from pymaillib.imap.exceptions.rfc5530 import ImapAlreadyExists
from pymaillib.imap.query.builders.fetch import FetchQueryBuilder
from pymaillib.imap.query.builders.search import SearchQueryBuilder
from pymaillib.imap.query.builders.store import StoreQueryBuilder
from tests.base import MockServerTestCase, make_message, MULTIPART


class AsyncTestCase(MockServerTestCase):

    def setUp(self):
        super().setUp()
        self.server.add_message('INBOX', make_message('first'))
        self.server.add_message('INBOX', make_message('second'),
                                flags=['\\Seen'])
        self.server.add_message('INBOX', MULTIPART)

    def run_async(self, coroutine):
        return asyncio.run(asyncio.wait_for(coroutine, 20))

    async def connect(self, login=True):
        client = await AsyncImapClient.connect(self.server.host,
                                               self.server.port, timeout=5)
        if login:
            await client.login('user', 'secret')
        return client


class StreamReaderTest(unittest.TestCase):

    def feed(self, data: bytes):
        async def run():
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            result = []
            try:
                while True:
                    result.append(await read_response(reader))
            except ImapRuntimeError:
                return result
        return asyncio.run(run())

    def test_untagged_and_tagged(self):
        result = self.feed(b'* 1 EXISTS\r\nA0001 OK done\r\n')
        self.assertEqual([(r.tag, r.line) for r in result],
                         [(b'*', b'1 EXISTS'), (b'A0001', b'OK done')])

    def test_literal_followed_by_more_line(self):
        result = self.feed(b'* 1 FETCH (BODY[1] {5}\r\na\r\nb) FLAGS (\\Seen)'
                           b'\r\nA1 OK\r\n')
        self.assertEqual(result[0].literals, [b'a\r\nb)'[:5]])

    def test_literal_may_contain_crlf_and_protocol_text(self):
        data = b'x\r\nA1 OK fake\r\n'
        result = self.feed(b'* 1 FETCH (BODY[1] {%d}\r\n%s)\r\nA1 OK\r\n' % (
            len(data), data))
        self.assertEqual(result[0].literals, [data])
        self.assertEqual(result[0].line, b'1 FETCH (BODY[1] {%d})' % len(data))
        self.assertEqual(result[1].tag, b'A1')

    def test_several_literals(self):
        result = self.feed(b'* 1 FETCH (BODY[1] {1}\r\naBODY[2] {2}\r\nbb)\r\n')
        self.assertEqual(result[0].literals, [b'a', b'bb'])
        self.assertEqual(result[0].line,
                         b'1 FETCH (BODY[1] {1}BODY[2] {2})')

    def test_continuation(self):
        self.assertEqual(self.feed(b'+ idling\r\n')[0].tag, b'+')

    def test_truncated_literal(self):
        self.assertEqual(self.feed(b'* 1 FETCH (BODY[1] {50}\r\nshort'), [])

    def test_quote(self):
        self.assertEqual(quote('a"b\\c'), b'"a\\"b\\\\c"')


class AsyncClientTest(AsyncTestCase):

    def test_login_and_capabilities(self):
        async def run():
            async with await self.connect() as client:
                self.assertTrue(client.supports('IDLE'))
                self.assertTrue(client.supports('uidplus'))
                self.assertIn(b'CAPABILITY', client.greeting.line)
                await client.capability()
                await client.noop()
        self.run_async(run())

    def test_bad_login(self):
        async def run():
            client = await self.connect(login=False)
            async with client:
                with self.assertRaises(ImapAuthorizationException):
                    await client.login('user', 'wrong')
        self.run_async(run())

    def test_folders_and_namespace(self):
        self.server.mailbox('Archive')
        self.server.mailbox('Archive/2015')

        async def run():
            async with await self.connect() as client:
                names = {f.name for f in await client.folders()}
                self.assertEqual(names, {'INBOX', 'Archive', 'Archive/2015'})
                sub = await client.folders(pattern='Archive/*')
                self.assertEqual([f.name for f in sub], ['Archive/2015'])
                self.assertIn(b'"/"', await client.namespace())
        self.run_async(run())

    def test_select(self):
        async def run():
            async with await self.connect() as client:
                info = await client.select('INBOX')
                self.assertEqual(info['EXISTS'], 3)
                self.assertEqual(info['UIDNEXT'], 4)
                self.assertEqual(info['UNSEEN'], 1)
                self.assertIn(b'\\Seen', info['FLAGS'])
                self.assertIn(b'\\Seen', info['PERMANENTFLAGS'])
                with self.assertRaises(ImapClientException):
                    await client.select('missing')
        self.run_async(run())

    def test_fetch_streams_items(self):
        async def run():
            async with await self.connect() as client:
                await client.select('INBOX')
                query = FetchQueryBuilder(uids='1:*').fetch_envelope()
                query.fetch_body_structure()
                subjects = []
                async for item in client.fetch(query):
                    subjects.append(item['ENVELOPE'].subject)
                    self.assertIn('BODYSTRUCTURE', item)
                self.assertEqual(subjects, ['first', 'second', 'multipart'])
        self.run_async(run())

    def test_fetch_literals(self):
        async def run():
            async with await self.connect() as client:
                await client.select('INBOX')
                query = FetchQueryBuilder(uids='3')
                query.fetch_body_peek('1.1').fetch_body_peek('2')
                items = [i async for i in client.fetch(query)]
                self.assertEqual(items[0]['BODY']['1.1'], b'plain part')
                self.assertEqual(items[0]['BODY'][2], b'AAECAwQF')
        self.run_async(run())

    def test_fetch_is_available_before_response_is_complete(self):
        """First item is delivered while the server is still busy"""
        import threading
        release = threading.Event()
        self.server.hooks['NOOP'] = None
        original = self.server.hooks.get('FETCH')

        # send first message then wait before sending the tagged response
        def slow_fetch(session, tag, args):
            session.cmd_fetch([args[0], args[1]], True)
            release.wait(5)
            return (tag + ' OK FETCH completed\r\n').encode()

        self.server.hooks['UID'] = lambda s, tag, args: (
            slow_fetch(s, tag, args[1:]) if str(args[0]).upper() == 'FETCH'
            else None)

        async def run():
            async with await self.connect() as client:
                await client.select('INBOX')
                query = FetchQueryBuilder(uids='1:*').fetch_flags()
                stream = client.fetch(query)
                first = await asyncio.wait_for(stream.__anext__(), 3)
                self.assertEqual(first['UID'], 1)
                self.assertFalse(release.is_set())
                release.set()
                rest = [i async for i in stream]
                self.assertEqual([i['UID'] for i in rest], [2, 3])
        self.run_async(run())

    def test_fetch_requires_query(self):
        async def run():
            async with await self.connect() as client:
                await client.select('INBOX')
                with self.assertRaises(ImapRuntimeError):
                    async for _ in client.fetch('1:*'):
                        pass
        self.run_async(run())

    def test_search_and_store(self):
        async def run():
            async with await self.connect() as client:
                await client.select('INBOX')
                self.assertEqual(
                    await client.search(SearchQueryBuilder().unseen()), [1, 3])
                query = StoreQueryBuilder(1)
                query.add('\\Seen')
                result = await client.store(query)
                self.assertEqual(result[0]['FLAGS'], ['\\Seen'])
                self.assertEqual(
                    await client.search(SearchQueryBuilder().unseen()), [3])
        self.run_async(run())

    def test_append_and_expunge(self):
        msg = EmailMessage()
        msg['Subject'] = 'async'
        msg['From'] = 'a@example.com'
        msg.set_content('é text')

        async def run():
            async with await self.connect() as client:
                await client.select('INBOX')
                await client.append('INBOX', msg, ['\\Deleted'])
                self.assertEqual(
                    len(self.server.mailbox('INBOX').messages), 4)
                self.assertEqual(await client.expunge(), [4])
        self.run_async(run())

    def test_append_to_missing_folder_fails(self):
        msg = EmailMessage()
        msg.set_content('x')

        async def run():
            async with await self.connect() as client:
                with self.assertRaises(ImapClientException):
                    await client.append('nope', msg)
        self.run_async(run())

    def test_folder_create_and_delete(self):
        async def run():
            async with await self.connect() as client:
                await client.create_folder('new folder')
                with self.assertRaises(ImapAlreadyExists):
                    await client.create_folder('new folder')
                names = {f.name for f in await client.folders()}
                self.assertIn('new folder', names)
                await client.delete_folder('new folder')
                names = {f.name for f in await client.folders()}
                self.assertNotIn('new folder', names)
        self.run_async(run())

    def test_commands_are_serialized(self):
        """Concurrent tasks must not interleave their responses"""
        async def run():
            async with await self.connect() as client:
                await client.select('INBOX')

                async def subjects():
                    query = FetchQueryBuilder(uids='1:*').fetch_envelope()
                    return [i['ENVELOPE'].subject
                            async for i in client.fetch(query)]
                results = await asyncio.gather(*[subjects()
                                                 for _ in range(5)])
                for result in results:
                    self.assertEqual(result, ['first', 'second', 'multipart'])
        self.run_async(run())

    def test_idle_receives_push(self):
        async def run():
            async with await self.connect() as client:
                await client.select('INBOX')
                events = []
                loop = asyncio.get_running_loop()
                loop.call_later(0.2, lambda: self.server.add_message(
                    'INBOX', make_message('pushed')))
                async for event in client.idle():
                    events.append(event)
                    break
                self.assertEqual(events, [b'4 EXISTS'])
                # connection is usable after IDLE
                await client.noop()
                self.assertEqual(
                    len(await client.search(SearchQueryBuilder().all())), 4)
        self.run_async(run())

    def test_idle_timeout(self):
        async def run():
            async with await self.connect() as client:
                await client.select('INBOX')
                events = [e async for e in client.idle(timeout=0.2)]
                self.assertEqual(events, [])
                await client.noop()
        self.run_async(run())

    def test_server_closes_connection(self):
        self.server.hooks['NOOP'] = lambda s, tag, args: (
            setattr(s, 'closed', True) or b'')

        async def run():
            async with await self.connect() as client:
                with self.assertRaises(ImapRuntimeError):
                    await client.noop()
        self.run_async(run())

    def test_timeout(self):
        import time
        self.server.hooks['NOOP'] = lambda s, tag, args: (
            time.sleep(1) or (tag + ' OK slow\r\n').encode())

        async def run():
            client = await AsyncImapClient.connect(
                self.server.host, self.server.port, timeout=0.2)
            async with client:
                await client.login('user', 'secret')
                with self.assertRaises(asyncio.TimeoutError):
                    await client.noop()
        self.run_async(run())

    def test_logout(self):
        async def run():
            client = await self.connect()
            await client.logout()
        self.run_async(run())
        self.assertIn('LOGOUT', self.server.commands)

    def test_connection_refused(self):
        self.server.stop()

        async def run():
            await AsyncImapClient.connect(self.server.host, self.server.port,
                                          timeout=2)
        with self.assertRaises(OSError):
            self.run_async(run())
        self.server = type(self.server)().start()
