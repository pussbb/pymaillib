# -*- coding: utf-8 -*-
"""
    SMTP
    ~~~~
    :class:`SmtpClient` (blocking) and :class:`AsyncSmtpClient` (asyncio)

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
from .aio import AsyncSmtpClient
from .client import SmtpClient
from .exceptions import SmtpError, SmtpConnectionError, \
    SmtpAuthenticationError, SmtpUnsupported, SmtpSenderRefused, \
    SmtpRecipientsRefused
from .message import prepare_message

__all__ = ['SmtpClient', 'AsyncSmtpClient', 'SmtpError',
           'SmtpConnectionError', 'SmtpAuthenticationError', 'SmtpUnsupported', 'SmtpSenderRefused',
           'SmtpRecipientsRefused', 'prepare_message']
