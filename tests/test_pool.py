# -*- coding: utf-8 -*-
"""
    Pool of asyncio connections

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio

from pymaillib.imap.entity.folder import ImapFolder
from pymaillib.imap.exceptions import ImapRuntimeError
from pymaillib.imap.exceptions.base import ImapClientError
from pymaillib.imap.pool import AsyncImapPool
from tests.base import MockServerTestCase, make_message

INBOX = ImapFolder(b'INBOX', b'/', {})


class PoolTest(MockServerTestCase):

    def setUp(self):
        super().setUp()
        for i in range(3):
            self.server.add_message('INBOX', make_message('m%d' % i))
        self.server.mailbox('Archive')

    def pool(self, **kwargs):
        return AsyncImapPool.create(self.server.host, self.server.port,
                                    self.USER, self.PASSWORD, **kwargs)

    def test_connections_are_reused(self):
        async def scenario():
            async with self.pool(size=3) as pool:
                for _ in range(5):
                    async with pool.acquire() as client:
                        await client.noop()
                self.assertEqual(pool.opened, 1)
                self.assertEqual(pool.idle, 1)
        asyncio.run(scenario())
        self.assertEqual(len(self.server.sessions), 1)

    def test_concurrent_tasks_up_to_size(self):
        running = []
        peak = []

        async def worker(pool):
            async with pool.acquire() as client:
                running.append(1)
                peak.append(len(running))
                messages = await client.messages(INBOX)
                await asyncio.sleep(0.05)
                running.pop()
                return [m.uid for m in messages]

        async def scenario():
            async with self.pool(size=2) as pool:
                results = await asyncio.gather(*[worker(pool)
                                                 for _ in range(6)])
                self.assertEqual(results, [[1, 2, 3]] * 6)
                self.assertEqual(max(peak), 2)
                self.assertEqual(pool.opened, 2)
        asyncio.run(scenario())
        self.assertEqual(len(self.server.sessions), 2)

    def test_connections_are_independent(self):
        async def scenario():
            async with self.pool(size=2) as pool:
                async with pool.acquire() as first:
                    async with pool.acquire() as second:
                        await first.select(INBOX)
                        await second.select(ImapFolder(b'Archive', b'/', {}))
                        self.assertEqual(first.selected_folder, 'INBOX')
                        self.assertEqual(second.selected_folder, 'Archive')
        asyncio.run(scenario())

    def test_waiting_task_gets_the_released_connection(self):
        order = []

        async def scenario():
            async with self.pool(size=1) as pool:
                async def second():
                    async with pool.acquire() as client:
                        order.append('second')
                        await client.noop()

                async with pool.acquire() as client:
                    task = asyncio.ensure_future(second())
                    await asyncio.sleep(0.05)
                    order.append('first done')
                await task
        asyncio.run(scenario())
        self.assertEqual(order, ['first done', 'second'])
        self.assertEqual(len(self.server.sessions), 1)

    def test_server_errors_keep_the_connection(self):
        async def scenario():
            async with self.pool(size=1) as pool:
                with self.assertRaises(ImapClientError):
                    async with pool.acquire() as client:
                        await client.select('nowhere')
                self.assertEqual(pool.idle, 1)
                async with pool.acquire() as client:
                    await client.noop()
        asyncio.run(scenario())
        self.assertEqual(len(self.server.sessions), 1)

    def test_broken_connection_is_replaced(self):
        async def scenario():
            async with self.pool(size=1, max_idle=0) as pool:
                async with pool.acquire() as client:
                    await client.noop()
                    # the server drops the connection while it is idle
                    client._writer.close()
                async with pool.acquire() as client:
                    await client.noop()
                self.assertEqual(pool.opened, 1)
        asyncio.run(scenario())
        self.assertEqual(len(self.server.sessions), 2)

    def test_dead_idle_connection_is_found_by_noop(self):
        async def scenario():
            async with self.pool(size=1, max_idle=0) as pool:
                async with pool.acquire() as client:
                    await client.noop()

                def hang_up(session, tag, args):
                    # only the first connection is dropped
                    del self.server.hooks['NOOP']
                    session.closed = True
                    return b'* BYE server is going down\r\n'
                self.server.hooks['NOOP'] = hang_up
                async with pool.acquire() as client:
                    await client.noop()
                self.assertEqual(pool.opened, 1)
        asyncio.run(scenario())
        self.assertEqual(len(self.server.sessions), 2)

    def test_cancelled_task_does_not_poison_the_pool(self):
        async def scenario():
            async with self.pool(size=1) as pool:
                async def slow():
                    async with pool.acquire() as client:
                        await client.select(INBOX)
                        async for _ in client.idle(timeout=30):
                            pass
                task = asyncio.ensure_future(slow())
                await asyncio.sleep(0.1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(pool.opened, 0)
                async with pool.acquire() as client:
                    self.assertEqual(len(await client.messages(INBOX)), 3)
        asyncio.run(scenario())

    def test_failed_login_frees_the_slot(self):
        async def scenario():
            pool = AsyncImapPool.create(self.server.host, self.server.port,
                                        'user', 'wrong', size=1)
            async with pool:
                for _ in range(2):
                    with self.assertRaises(Exception):
                        async with pool.acquire():
                            pass
                self.assertEqual(pool.opened, 0)
        asyncio.run(scenario())

    def test_closed_pool(self):
        async def scenario():
            pool = self.pool(size=2)
            async with pool.acquire() as client:
                await client.noop()
            await pool.close()
            self.assertEqual(pool.idle, 0)
            with self.assertRaises(ImapRuntimeError):
                async with pool.acquire():
                    pass
        asyncio.run(scenario())

    def test_connection_in_use_is_closed_when_given_back(self):
        async def scenario():
            pool = self.pool(size=1)
            async with pool.acquire() as client:
                await pool.close()
                self.assertFalse(client.closed)
            self.assertTrue(client.closed)
            self.assertEqual(pool.opened, 0)
        asyncio.run(scenario())

    def test_size_must_be_positive(self):
        with self.assertRaises(ValueError):
            AsyncImapPool(lambda: None, size=0)
