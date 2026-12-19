# -*- coding: utf-8 -*-
"""
    SMTP exceptions
    ~~~~~~~~~~~~~~~

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
from typing import Dict, Optional, Tuple


class SmtpError(Exception):
    """Base class of all SMTP errors. ``code`` is the reply code of the
    server (None if the error is not an answer of the server)."""

    def __init__(self, message: str = '', code: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.code = code

    def __str__(self):
        return '{} {}'.format(self.code, self.message) if self.code \
            else self.message


class SmtpConnectionError(SmtpError):
    """Could not connect, TLS handshake failed or the connection was lost"""


class SmtpAuthenticationError(SmtpError):
    """The server did not accept the credentials or the token"""


class SmtpUnsupported(SmtpError):
    """The server lacks an extension which is needed (STARTTLS, AUTH ...)"""


class SmtpSenderRefused(SmtpError):
    """MAIL FROM was refused"""


class SmtpRecipientsRefused(SmtpError):
    """Some or all recipients were refused. If the message was sent to the
    others ``refused`` has them: ``{address: (code, message)}``"""

    def __init__(self, refused: Dict[str, Tuple[int, str]],
                 delivered: bool = False):
        super().__init__('Recipients refused: {}'.format(', '.join(
            '{} ({} {})'.format(a, c, m) for a, (c, m) in refused.items())))
        self.refused = refused
        #: the message was accepted for the other recipients
        self.delivered = delivered
