# -*- coding: utf-8 -*-
"""
    Imap4 commands which work with several messages by UID: COPY, MOVE,
    EXPUNGE, SORT, THREAD

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import imaplib
from typing import Iterable, List

from ..entity.message_ops import parse_copyuid
from ..parsers import ResponseTokenizer
from ..query.builders import build_sequence
from . import ImapBaseCommand


def _pop_copyuid(imap_obj: imaplib.IMAP4):
    """``[COPYUID validity from to]`` code of the last tagged response"""
    data = imap_obj.untagged_responses.pop('COPYUID', None)
    if not data:
        return None, {}
    last = data[-1]
    text = last.decode() if isinstance(last, bytes) else str(last)
    return parse_copyuid('COPYUID ' + text)


class _UidSetCommand(ImapBaseCommand):

    def __init__(self, uids: Iterable[int]):
        self._uids = build_sequence(list(uids))


class ImapCopyCommand(_UidSetCommand):
    """``UID COPY`` returns (UIDVALIDITY of target, {old uid: new uid})"""

    _COMMAND = 'COPY'

    def __init__(self, uids: Iterable[int], folder_name):
        super().__init__(uids)
        self._folder = folder_name

    def error_message(self):
        return 'Could not copy messages to {}. '.format(self._folder)

    def run(self, imap_obj: imaplib.IMAP4):
        imap_obj.untagged_responses.pop('COPYUID', None)
        typ, data = imap_obj.uid('COPY', self._uids, self._folder)
        self.check_response(typ, data)
        return _pop_copyuid(imap_obj)


class ImapMoveCommand(ImapCopyCommand):
    """``UID MOVE`` (RFC 6851), same result as COPY"""

    _COMMAND = 'MOVE'

    def error_message(self):
        return 'Could not move messages to {}. '.format(self._folder)

    def run(self, imap_obj: imaplib.IMAP4):
        imap_obj.untagged_responses.pop('COPYUID', None)
        typ, data = imap_obj.xatom('UID', 'MOVE', self._uids, self._folder)
        self.check_response(typ, data)
        return _pop_copyuid(imap_obj)


class ImapExpungeCommand(_UidSetCommand):
    """``UID EXPUNGE`` (UIDPLUS) removes only messages of the set, plain
    ``EXPUNGE`` (``uids=None``) removes every message with \\\\Deleted"""

    _COMMAND = 'EXPUNGE'

    def __init__(self, uids: Iterable[int] = None):
        self._uids = build_sequence(list(uids)) if uids is not None else None

    def run(self, imap_obj: imaplib.IMAP4):
        if self._uids is None:
            typ, data = imap_obj.expunge()
        else:
            typ, data = imap_obj.uid('EXPUNGE', self._uids)
        self.check_response(typ, data)
        return True


class ImapSortCommand(ImapBaseCommand):
    """``UID SORT`` returns list of UIDs (or sequence numbers)"""

    idempotent = True

    _COMMAND = 'SORT'

    def __init__(self, criteria: List[str], search: str, charset: str,
                 uid: bool):
        self._criteria = '({})'.format(' '.join(criteria))
        self._search = search
        self._charset = charset
        self._uid = uid

    def run(self, imap_obj: imaplib.IMAP4):
        args = (self._criteria, self._charset, self._search)
        if self._uid:
            typ, data = imap_obj.uid('SORT', *args)
        else:
            typ, data = imap_obj.sort(*args)
        self.check_response(typ, data)
        return [int(i) for i in (data[0] or b'').split()]


class ImapThreadCommand(ImapBaseCommand):
    """``UID THREAD`` returns nested lists: ``[[1, 2, [3], [4]], [5]]``"""

    idempotent = True

    _COMMAND = 'THREAD'

    def __init__(self, algorithm: str, search: str, charset: str, uid: bool):
        self._algorithm = algorithm
        self._search = search
        self._charset = charset
        self._uid = uid

    def run(self, imap_obj: imaplib.IMAP4):
        args = (self._algorithm, self._charset, self._search)
        if self._uid:
            typ, data = imap_obj.uid('THREAD', *args)
        else:
            typ, data = imap_obj.thread(*args)
        self.check_response(typ, data)
        if not data or not data[0]:
            return []
        return list(ResponseTokenizer(data[0], []))
