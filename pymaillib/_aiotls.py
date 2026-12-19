# -*- coding: utf-8 -*-
"""
    STARTTLS for asyncio streams
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~
    ``StreamWriter.start_tls`` exists since python 3.11. For older versions
    the same is done with the event loop.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio
import ssl
from typing import Optional


async def start_tls(reader: asyncio.StreamReader,
                    writer: asyncio.StreamWriter, context: ssl.SSLContext,
                    server_hostname: Optional[str] = None,
                    timeout: Optional[float] = None):
    """Upgrades the connection to TLS, ``reader`` and ``writer`` keep
    working"""
    if hasattr(writer, 'start_tls'):
        await asyncio.wait_for(
            writer.start_tls(context, server_hostname=server_hostname),
            timeout)
        return
    await writer.drain()  # pragma: no cover (python < 3.11)
    loop = asyncio.get_running_loop()  # pragma: no cover
    transport = writer.transport  # pragma: no cover
    protocol = transport.get_protocol()  # pragma: no cover
    new_transport = await asyncio.wait_for(  # pragma: no cover
        loop.start_tls(transport, protocol, context,
                       server_hostname=server_hostname), timeout)
    # what StreamWriter.start_tls does in newer versions
    writer._transport = new_transport  # type: ignore[attr-defined]
    reader._transport = None  # type: ignore[attr-defined]
    reader.set_transport(new_transport)  # type: ignore[arg-type]
    protocol._transport = new_transport  # type: ignore[attr-defined]


async def close_writer(writer: asyncio.StreamWriter, timeout: float = 3):
    """Closes the connection. A TLS connection waits for the close_notify of
    the other side (30 seconds by default) which many servers never send, the
    connection is aborted after ``timeout``."""
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout)
    except asyncio.TimeoutError:
        writer.transport.abort()
    except (OSError, ssl.SSLError):
        pass
