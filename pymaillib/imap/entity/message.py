# -*- coding: utf-8 -*-
"""
    Lazy message
    ~~~~~~~~~~~~
    :class:`ImapMessage` knows what a listing gives (UID, flags, envelope,
    size, internal date) and loads everything else on demand, see
    :mod:`pymaillib.imap.entity.lazy`.

    =============== =========================================== ===========
    attribute       value                                       loaded
    =============== =========================================== ===========
    uid, flags,     from the listing                            always
    subject, from_,
    to, cc, date,
    size ...
    headers         ``EmailMessage`` with all headers           ``load``
    structure       ``BodyStructure``                           ``load``
    text / html     decoded ``str`` or None if no such part     ``load``
    attachments     list of :class:`Attachment`                 ``load``
    raw             complete ``EmailMessage``                   ``load``
    =============== =========================================== ===========

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
from typing import List, Optional

from .body_structure import SimpleBodyPart
from .email_message import decode_part, ImapFetchedItem
from .folder import ImapFolder
from .lazy import LazyEntity, LazyField

_ENVELOPE_FIELDS = ('date', 'subject', 'from_', 'sender', 'reply_to', 'to',
                    'cc', 'bcc', 'in_reply_to', 'message_id')


def is_attachment(part: SimpleBodyPart) -> bool:
    """Part which is not a body of the message"""
    if part.is_multipart() or part.content_part == 'message/rfc822':
        return False
    if part.filename or 'attachment' in (part.attributes or {}):
        return True
    return part.main_type != 'text'


def decode_text(part: SimpleBodyPart, data: bytes) -> str:
    """Transfer encoding and charset of a text part -> str"""
    decoded = decode_part(part, data)
    if decoded is None:
        decoded = data
    try:
        return decoded.decode(part.charset or 'utf-8', errors='replace')
    except LookupError:
        return decoded.decode('utf-8', errors='replace')


def _text_part(message: 'ImapMessage', content_type: str) \
        -> Optional[SimpleBodyPart]:
    for part in message.structure:
        if part.content_part == content_type and not is_attachment(part):
            return part
    return None


def _fetch_text(content_type: str):
    def fetch(message):
        part = _text_part(message, content_type)
        return [('peek', part.mime_id)] if part else []
    return fetch


def _parse_text(content_type: str):
    def parse(message, item):
        part = _text_part(message, content_type)
        if part is None:
            return None
        return decode_text(part, item.get_fetched_part(part.mime_id) or b'')
    return parse


def _parse_attachments(message: 'ImapMessage', item) -> List['Attachment']:
    return [Attachment(message, part) for part in message.structure
            if is_attachment(part)]


class Attachment(LazyEntity):
    """A part of a message; ``content`` is loaded on demand"""

    def __init__(self, message: 'ImapMessage', part: SimpleBodyPart):
        super().__init__()
        self.message = message
        self.part = part
        self.mime_id = part.mime_id
        self.content_type = part.content_part
        self.filename = part.filename or part.name or None
        self.size = part.size
        self.encoding = part.encoding

    def lazy_target(self):
        return self.message

    content = LazyField(
        fetch=lambda self: [('peek', self.mime_id)],
        parse=lambda self, item: _attachment_content(self, item),
        doc='Decoded bytes of the attachment')

    def __repr__(self):
        return '<Attachment {} {} {} bytes of message {}>'.format(
            self.filename or self.mime_id, self.content_type, self.size,
            self.message.uid)


def _attachment_content(attachment: Attachment, item) -> bytes:
    data = item.get_fetched_part(attachment.mime_id) or b''
    decoded = decode_part(attachment.part, data)
    return data if decoded is None else decoded


class ImapMessage(LazyEntity):
    """Message of a folder, see the module documentation"""

    def __init__(self, folder: ImapFolder, uid: int, flags=(), envelope=None,
                 size: int = None, internal_date=None, uidvalidity: int = None,
                 modseq: int = None):
        super().__init__()
        self.folder = folder
        self.uid = uid
        #: UIDVALIDITY of the folder when the message was listed. Loading
        #: or changing the message fails if the folder has another one now
        self.uidvalidity = uidvalidity
        #: CONDSTORE mod-sequence (None if server does not support it)
        self.modseq = modseq
        #: True after the message was deleted
        self.expunged = False
        self.flags = list(flags or [])
        self.size = size
        self.internal_date = internal_date
        self.envelope = envelope
        for name in _ENVELOPE_FIELDS:
            setattr(self, name, getattr(envelope, name, None))

    @classmethod
    def from_fetched(cls, folder: ImapFolder, item: ImapFetchedItem,
                     uidvalidity: int = None) -> 'ImapMessage':
        """Creates message from the result of FETCH (UID FLAGS ENVELOPE
        RFC822.SIZE INTERNALDATE)"""
        return cls(folder, item['UID'], item.get('FLAGS'),
                   item.get('ENVELOPE'), item.get('RFC822.SIZE'),
                   item.get('INTERNALDATE'), uidvalidity, item.get('MODSEQ'))

    @property
    def seen(self) -> bool:
        return '\\Seen' in self.flags

    headers = LazyField(
        fetch=lambda self: [('peek', 'HEADER')],
        parse=lambda self, item: item['HEADER'],
        doc='All headers as EmailMessage')

    structure = LazyField(
        fetch=lambda self: [('structure',)],
        parse=lambda self, item: item['BODYSTRUCTURE'],
        doc='BodyStructure of the message')

    raw = LazyField(
        fetch=lambda self: [('peek', '')],
        parse=lambda self, item: item.email_message,
        doc='The complete message as EmailMessage')

    text = LazyField(
        fetch=_fetch_text('text/plain'), parse=_parse_text('text/plain'),
        requires=('structure',),
        doc='Text of the first text/plain part, None if there is not any')

    html = LazyField(
        fetch=_fetch_text('text/html'), parse=_parse_text('text/html'),
        requires=('structure',),
        doc='Text of the first text/html part, None if there is not any')

    attachments = LazyField(
        fetch=lambda self: [], parse=_parse_attachments,
        requires=('structure',),
        doc='Attachments, their content is loaded separately')

    def __repr__(self):
        return '<ImapMessage {} uid={} {!r}>'.format(
            self.folder.name, self.uid, self.subject)
