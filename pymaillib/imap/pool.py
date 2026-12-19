# -*- coding: utf-8 -*-
"""
    Pool of asyncio IMAP connections
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    One :class:`AsyncImapClient` runs one command at a time. To work on
    several folders or messages concurrently take a connection from the pool
    for as long as needed::

        pool = AsyncImapPool.create('imap.example.com', 993, 'me', 'secret',
                                    ssl=True, size=4)
        async with pool:
            async def worker(folder):
                async with pool.acquire() as client:
                    return await client.messages(folder)

            lists = await asyncio.gather(*map(worker, folders))

    Connections are opened when they are needed, up to ``size``; a task which
    needs one more waits until another task gives its connection back.
    A connection which was idle for ``max_idle`` seconds is checked with NOOP
    before it is used again, a closed or broken one is replaced.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio
import contextlib
import time
from typing import AsyncIterator, Awaitable, Callable, List, Optional, Tuple

from .aio import AsyncImapClient
from .exceptions import ImapRuntimeError
from .exceptions.base import ImapClientException

Factory = Callable[[], Awaitable[AsyncImapClient]]

# errors after which the connection can not be used any more
_BROKEN = (OSError, EOFError, asyncio.TimeoutError, asyncio.IncompleteReadError,
           ImapRuntimeError)


class AsyncImapPool(object):
    """Limited number of connections which are reused"""

    def __init__(self, factory: Factory, size: int = 4, max_idle: float = 30):
        """
        :param factory: coroutine function returning a connected and logged
            in client
        :param size: maximum number of connections
        :param max_idle: seconds a connection may be idle before it is
            checked (NOOP) on the next use. 0 - check every time
        """
        if size < 1:
            raise ValueError('size must be at least 1')
        self._factory = factory
        self._size = size
        self._max_idle = max_idle
        self._idle: List[Tuple[AsyncImapClient, float]] = []
        self._opened = 0
        self._condition: Optional[asyncio.Condition] = None
        self._closed = False

    @classmethod
    def create(cls, host: str, port: int, user: str, password: str,
               ssl=None, timeout: float = 60, size: int = 4,
               max_idle: float = 30) -> 'AsyncImapPool':
        """Pool of connections to ``host`` logged in as ``user``"""
        async def factory() -> AsyncImapClient:
            client = await AsyncImapClient.connect(host, port, ssl=ssl,
                                                   timeout=timeout)
            try:
                await client.login(user, password)
            except BaseException:
                await client.close()
                raise
            return client
        return cls(factory, size, max_idle)

    # -- state -------------------------------------------------------------
    @property
    def size(self) -> int:
        return self._size

    @property
    def opened(self) -> int:
        """Connections which exist now (idle and in use)"""
        return self._opened

    @property
    def idle(self) -> int:
        """Connections waiting for a task"""
        return len(self._idle)

    def _lock(self) -> asyncio.Condition:
        # created lazily: it is bound to the running loop
        if self._condition is None:
            self._condition = asyncio.Condition()
        return self._condition

    # -- acquire / release -------------------------------------------------
    @contextlib.asynccontextmanager
    async def acquire(self) -> AsyncIterator[AsyncImapClient]:
        """Gives a connection for the ``async with`` block. The connection
        is dropped, not reused, if the block fails because of the
        connection."""
        client = await self._take()
        discard = False
        try:
            yield client
        except _BROKEN:
            discard = True
            raise
        except ImapClientException:
            # server said NO / BAD: the connection is fine
            raise
        except BaseException:
            # cancelled in the middle of a command: the stream is in an
            # unknown state
            discard = True
            raise
        finally:
            await self._give_back(client, discard)

    async def _take(self) -> AsyncImapClient:
        condition = self._lock()
        while True:
            async with condition:
                if self._closed:
                    raise ImapRuntimeError('Pool is closed')
                if self._idle:
                    client, since = self._idle.pop()
                    reserved = True
                elif self._opened < self._size:
                    self._opened += 1
                    client, since, reserved = None, 0.0, False
                else:
                    await condition.wait()
                    continue
            if client is None:
                try:
                    return await self._factory()
                except BaseException:
                    await self._forget()
                    raise
            if await self._alive(client, since):
                return client
            await self._discard(client)

    async def _alive(self, client: AsyncImapClient, since: float) -> bool:
        if client.closed:
            return False
        if time.monotonic() - since < self._max_idle:
            return True
        try:
            await client.noop()
        except (ImapClientException, *_BROKEN):
            return False
        return True

    async def _give_back(self, client: AsyncImapClient, discard: bool):
        if discard or client.closed or self._closed:
            await self._discard(client)
            return
        condition = self._lock()
        async with condition:
            self._idle.append((client, time.monotonic()))
            condition.notify()

    async def _discard(self, client: AsyncImapClient):
        with contextlib.suppress(Exception):
            await client.close()
        await self._forget()

    async def _forget(self):
        """A connection does not exist any more, somebody may open one"""
        condition = self._lock()
        async with condition:
            self._opened -= 1
            condition.notify()

    # -- life cycle ----------------------------------------------------------
    async def close(self):
        """Closes idle connections now and the others when they are given
        back. The pool can not be used afterwards."""
        condition = self._lock()
        async with condition:
            self._closed = True
            idle, self._idle = self._idle, []
            condition.notify_all()
        for client, _ in idle:
            await self._discard(client)

    async def __aenter__(self) -> 'AsyncImapPool':
        return self

    async def __aexit__(self, *exc):
        await self.close()
        return False
