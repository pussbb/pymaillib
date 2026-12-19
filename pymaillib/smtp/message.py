# -*- coding: utf-8 -*-
"""
    Message -> envelope and bytes for SMTP
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import copy
import email
import email.policy
import re
from email.message import Message
from email.utils import getaddresses
from typing import Iterable, List, Optional, Tuple, Union

from .exceptions import SmtpError

_BCC = re.compile(rb'^Bcc:[^\n]*(?:\n[ \t][^\n]*)*\n', re.I | re.M)


def _addresses(message: Message, *headers: str) -> List[str]:
    seen: List[str] = []
    for header in headers:
        for value in message.get_all(header, []):
            # folded headers: a line break inside makes the parser reject it.
            # Value by value: one malformed header must not hide the others
            value = re.sub(r'\r?\n[ \t]*', ' ', str(value))
            for _, address in getaddresses([value]):
                if address and address not in seen:
                    seen.append(address)
    return seen


def _strip_bcc(data: bytes) -> bytes:
    """Removes the Bcc header (only from the header block)"""
    head, sep, body = data.partition(b'\n\n')
    if not sep:
        return _BCC.sub(b'', data + b'\n')[:-1]
    return _BCC.sub(b'', head + b'\n')[:-1] + sep + body


def prepare_message(message: Union[Message, bytes, str],
                    sender: Optional[str] = None,
                    recipients: Optional[Iterable[str]] = None
                    ) -> Tuple[str, List[str], bytes]:
    """Envelope sender, envelope recipients and the message as bytes with
    CRLF line ends and without the ``Bcc`` header, ready for DATA.

    Sender and recipients are taken from the message (``Sender`` or ``From``;
    ``To``, ``Cc`` and ``Bcc``) unless they are given.
    """
    if isinstance(message, str):
        message = message.encode('utf-8')
    if isinstance(message, (bytes, bytearray)):
        data = re.sub(rb'\r?\n', b'\n', bytes(message))
        parsed = email.message_from_bytes(data, policy=email.policy.compat32)
        data = _strip_bcc(data)
    elif isinstance(message, Message):
        parsed = message
        clone = copy.deepcopy(message)
        del clone['Bcc']
        data = re.sub(rb'\r?\n', b'\n',
                      clone.as_bytes(policy=email.policy.SMTP))
    else:
        raise SmtpError('Can not send {!r}'.format(message))

    if sender is None:
        found = _addresses(parsed, 'Sender') or _addresses(parsed, 'From')
        if not found:
            raise SmtpError('No sender: the message has no From header')
        sender = found[0]
    recipient_list = list(recipients) if recipients is not None else \
        _addresses(parsed, 'To', 'Cc', 'Bcc')
    if not recipient_list:
        raise SmtpError('No recipients: the message has no To, Cc or Bcc')
    return sender, recipient_list, data.replace(b'\n', b'\r\n')
