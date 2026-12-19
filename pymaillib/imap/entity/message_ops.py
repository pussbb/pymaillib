# -*- coding: utf-8 -*-
"""
    Helpers shared by the blocking and the asyncio clients to work with
    several messages at once (flags, copy, move, delete).

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import re
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..exceptions import ImapRuntimeError
from .folder import ImapFolder
from .message import ImapMessage

_COPYUID = re.compile(r'COPYUID (\d+) ([\d:,*]+) ([\d:,*]+)')


def as_messages(messages: Any) -> List[ImapMessage]:
    """One message or an iterable of messages -> list"""
    if isinstance(messages, ImapMessage):
        messages = [messages]
    result = list(messages)
    for message in result:
        if not isinstance(message, ImapMessage):
            raise ImapRuntimeError('Expected ImapMessage, got {!r}'.format(
                message))
        if message.expunged or message.uid is None:
            raise ImapRuntimeError('{!r} does not exist any more'.format(
                message))
    return result


def group_by_folder(messages: List[ImapMessage]) -> List[
        Tuple[ImapFolder, Optional[int], List[ImapMessage]]]:
    """Messages of the same folder (and UIDVALIDITY) go to one command"""
    groups: 'OrderedDict' = OrderedDict()
    for message in messages:
        key = (message.folder.name, message.uidvalidity)
        groups.setdefault(key, (message.folder, message.uidvalidity, []))[
            2].append(message)
    return list(groups.values())


def parse_uid_set(text: str) -> List[int]:
    """``2:4,7`` -> [2, 3, 4, 7]"""
    result: List[int] = []
    for part in text.split(','):
        start, _, end = part.partition(':')
        if end:
            result.extend(range(int(start), int(end) + 1))
        else:
            result.append(int(start))
    return result


def parse_copyuid(text) -> Tuple[Optional[int], Dict[int, int]]:
    """``[COPYUID 1001 2,3 5:6]`` -> (1001, {2: 5, 3: 6}), (None, {}) if the
    server did not send it"""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode('utf-8', 'replace')
    match = _COPYUID.search(text or '')
    if not match:
        return None, {}
    source = parse_uid_set(match.group(2))
    target = parse_uid_set(match.group(3))
    return int(match.group(1)), dict(zip(source, target))


def apply_flags(messages: Iterable[ImapMessage], results: Iterable[dict]):
    """Updates ``flags`` of messages from the answers to STORE"""
    by_uid = {message.uid: message for message in messages}
    for result in results:
        message = by_uid.get(result.get('UID'))  # type: ignore[arg-type]
        if message is not None and result.get('FLAGS') is not None:
            message.flags = list(result['FLAGS'])


def flag_list(flags: Iterable) -> List[str]:
    if isinstance(flags, (str, bytes)):
        flags = [flags]
    return [f.decode() if isinstance(f, bytes) else str(f) for f in flags]


def moved(messages: List[ImapMessage], target: ImapFolder,
          validity: Optional[int], mapping: Dict[int, int]):
    """Messages follow the move: they belong to the target folder now. If the
    server did not tell the new UIDs the messages are marked as expunged."""
    for message in messages:
        new_uid = mapping.get(message.uid)
        if new_uid is None:
            message.expunged = True
            continue
        message.folder = target
        message.uid = new_uid
        message.uidvalidity = validity


def attachment_of(value):
    """Attachment, or the not loaded ``attachment.content`` of it"""
    from .lazy import Unloaded
    from .message import Attachment
    if isinstance(value, Unloaded):
        value = value.entity
    if not isinstance(value, Attachment):
        raise ImapRuntimeError('Expected an Attachment, got {!r}'.format(
            value))
    return value


def map_tree(tree: list, by_uid: dict) -> list:
    """[[1, [2], [3]]] -> same nesting with ImapMessage objects"""
    return [map_tree(item, by_uid) if isinstance(item, list)
            else by_uid.get(item) for item in tree]
