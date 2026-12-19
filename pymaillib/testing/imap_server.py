# -*- coding: utf-8 -*-
"""
    Mock IMAP4rev1 server
    ~~~~~~~~~~~~~~~~~~~~~

    Small but real IMAP server for tests: it speaks the protocol over a TCP
    socket (optionally TLS) or over stdin/stdout, keeps mailboxes in memory
    and understands the subset of IMAP4rev1 used by pymaillib:

    CAPABILITY, ID, NAMESPACE, LOGIN, NOOP, CHECK, LOGOUT, LIST, LSUB, STATUS,
    SELECT, EXAMINE, UNSELECT, CLOSE, CREATE, DELETE, RENAME, SUBSCRIBE,
    UNSUBSCRIBE, APPEND (+ UIDPLUS APPENDUID/COPYUID), FETCH, STORE, SEARCH,
    COPY, EXPUNGE and the UID variants of FETCH/STORE/SEARCH/COPY.

    Usage::

        with MockImapServer() as server:
            server.add_message('INBOX', raw_bytes)
            client = imaplib.IMAP4('127.0.0.1', server.port)

    Behaviour can be altered per test with ``server.hooks``: a dict
    ``{'COMMAND': callable(session, tag, args) -> bytes | None}``. When a hook
    returns bytes they are sent to the client verbatim instead of the normal
    command handling.

    Run it as a script to get a server over stdio::

        python -m pymaillib.testing --stdio

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import email
import base64
import re
import socketserver
import ssl
import sys
import threading
import time
from datetime import datetime, timezone
from email import policy
from email.utils import getaddresses, parsedate_to_datetime
from typing import Dict, List, Optional

AUTH_MECHANISMS = ('PLAIN', 'XOAUTH2', 'OAUTHBEARER')

CAPABILITIES = ('IMAP4rev1', 'UNSELECT', 'NAMESPACE', 'ID', 'UIDPLUS',
                'CHILDREN', 'LITERAL+', 'IDLE', 'MOVE', 'SPECIAL-USE', 'SORT',
                'THREAD=REFERENCES', 'THREAD=ORDEREDSUBJECT', 'CONDSTORE')
SYSTEM_FLAGS = ('\\Answered', '\\Flagged', '\\Deleted', '\\Seen', '\\Draft')
DELIMITER = '/'
CRLF = b'\r\n'
# commands which exist only if the server advertises them
OPTIONAL_COMMANDS = ('UNSELECT', 'IDLE', 'NAMESPACE', 'ID', 'MOVE', 'SORT',
                     'THREAD')


class ImapProtocolError(Exception):
    """Raised inside of a command handler to answer with NO/BAD"""

    def __init__(self, message, status='NO'):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------
# formatting helpers
# --------------------------------------------------------------------------

def quote(value) -> bytes:
    """IMAP quoted string or NIL"""
    if value is None:
        return b'NIL'
    if isinstance(value, str):
        value = value.encode('utf-8')
    return b'"' + value.replace(b'\\', b'\\\\').replace(b'"', b'\\"') + b'"'


def string_or_literal(value) -> bytes:
    """Quoted string if possible otherwise literal"""
    if value is None:
        return b'NIL'
    if isinstance(value, str):
        value = value.encode('utf-8')
    if any(c in value for c in (b'\r', b'\n', b'\0')) or \
            any(c > 127 for c in value):
        return b'{%d}\r\n%s' % (len(value), value)
    return quote(value)


def parenthesize(items) -> bytes:
    return b'(' + b' '.join(items) + b')'


_CANONICAL = {f.lower(): f for f in SYSTEM_FLAGS}


def canonical_flag(flag: str) -> str:
    """System flags are case insensitive (``\\SEEN`` is ``\\Seen``)"""
    return _CANONICAL.get(flag.lower(), flag)


def format_flags(flags) -> bytes:
    return b'(' + b' '.join(f.encode() for f in sorted(flags)) + b')'


def internaldate(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime(
        '%d-%b-%Y %H:%M:%S +0000')


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

class Message(object):

    def __init__(self, uid: int, raw: bytes, flags=(), date: float = None):
        self.uid = uid
        self.raw = raw
        self.flags = {canonical_flag(f) for f in flags}
        self.date = date if date is not None else time.time()
        self.modseq = 0
        self._parsed = None

    @property
    def parsed(self):
        if self._parsed is None:
            self._parsed = email.message_from_bytes(self.raw,
                                                    policy=policy.compat32)
        return self._parsed

    @property
    def header_bytes(self) -> bytes:
        return header_part(self.raw)

    @property
    def text_bytes(self) -> bytes:
        return self.raw[len(self.header_bytes):]


def header_part(raw: bytes) -> bytes:
    """Header block of a message including the empty separator line"""
    for sep in (b'\r\n\r\n', b'\n\n'):
        index = raw.find(sep)
        if index >= 0:
            return raw[:index + len(sep)]
    return raw + CRLF


class Mailbox(object):

    def __init__(self, name: str, uidvalidity: int = 1):
        self.name = name
        self.messages: List[Message] = []
        self.uidvalidity = uidvalidity
        self.uidnext = 1
        self.subscribed = True
        self.selectable = True
        self.special_use: Optional[str] = None     # \\Sent, \\Trash ...
        self.highestmodseq = 1

    def add(self, raw: bytes, flags=(), date=None) -> Message:
        msg = Message(self.uidnext, raw, flags, date)
        self.uidnext += 1
        self.messages.append(msg)
        self.touch(msg)
        return msg

    def touch(self, msg: Message):
        """Message was changed: CONDSTORE mod-sequence"""
        self.highestmodseq += 1
        msg.modseq = self.highestmodseq

    @property
    def unseen(self):
        for index, msg in enumerate(self.messages, 1):
            if '\\Seen' not in msg.flags:
                return index
        return 0


class Store(object):
    """Users and their mailboxes"""

    def __init__(self):
        self.lock = threading.RLock()
        self.users = {'user': 'secret'}
        self.mailboxes: Dict[str, Mailbox] = {}
        self._validity = 0
        self.create('INBOX')

    def create(self, name: str) -> Mailbox:
        self._validity += 1
        box = Mailbox(name, 1000 + self._validity)
        self.mailboxes[self.key(name)] = box
        return box

    @staticmethod
    def key(name: str) -> str:
        return 'INBOX' if name.upper() == 'INBOX' else name

    def get(self, name: str) -> Optional[Mailbox]:
        return self.mailboxes.get(self.key(name))

    def children(self, name: str):
        prefix = name + DELIMITER
        return [b for b in self.mailboxes.values()
                if b.name.startswith(prefix)]


# --------------------------------------------------------------------------
# request argument parsing
# --------------------------------------------------------------------------

class Atom(str):
    """Not quoted token"""


def _parse_args(text: bytes, literals):
    """Parses command arguments: atoms, quoted strings, (lists), literals"""
    pos = 0
    size = len(text)

    def parse_one():
        nonlocal pos
        while pos < size and text[pos] == 32:
            pos += 1
        if pos >= size:
            return None
        char = text[pos]
        if char == 40:  # (
            pos += 1
            items = []
            while True:
                while pos < size and text[pos] == 32:
                    pos += 1
                if pos >= size:
                    raise ImapProtocolError('unbalanced (', 'BAD')
                if text[pos] == 41:
                    pos += 1
                    return items
                items.append(parse_one())
        if char == 34:  # "
            pos += 1
            out = bytearray()
            while pos < size and text[pos] != 34:
                if text[pos] == 92:
                    pos += 1
                out.append(text[pos])
                pos += 1
            pos += 1
            return out.decode('utf-8', 'surrogateescape')
        if char == 123:  # {n}
            end = text.index(b'}', pos)
            pos = end + 1
            return literals.pop(0)
        start = pos
        depth = 0
        while pos < size:
            c = text[pos]
            if c in (91, 60):  # [ <
                depth += 1
            elif c in (93, 62):
                depth -= 1
            elif depth <= 0 and c in (32, 40, 41):
                break
            pos += 1
        return Atom(text[start:pos].decode('utf-8', 'surrogateescape'))

    result = []
    while True:
        item = parse_one()
        if item is None:
            break
        result.append(item)
    return result


def in_sequence(spec: str, value: int, last: int) -> bool:
    """Is value in the sequence set (without expanding it)"""
    for part in spec.split(','):
        start, sep, end = part.partition(':')
        if not start:
            continue
        first = last if start == '*' else int(start)
        second = (last if end == '*' else int(end)) if sep else first
        if min(first, second) <= value <= max(first, second):
            return True
    return False


def expand_sequence(spec: str, last: int) -> List[int]:
    """1,3:5,* -> [1, 3, 4, 5, last]"""
    result = []
    for part in spec.split(','):
        if not part:
            continue
        start, _, end = part.partition(':')
        first = last if start == '*' else int(start)
        if not _:
            result.append(first)
            continue
        second = last if end == '*' else int(end)
        if first > second:
            first, second = second, first
        result.extend(range(first, second + 1))
    return result


# --------------------------------------------------------------------------
# message structure helpers
# --------------------------------------------------------------------------

def address_list(value) -> bytes:
    if not value:
        return b'NIL'
    items = []
    for name, addr in getaddresses([value]):
        if not addr:
            continue
        mailbox, _, host = addr.partition('@')
        items.append(parenthesize([
            string_or_literal(name or None), b'NIL',
            string_or_literal(mailbox), string_or_literal(host or None)
        ]))
    return parenthesize(items) if items else b'NIL'


def envelope(msg: Message) -> bytes:
    parsed = msg.parsed

    def header(name):
        value = parsed.get(name)
        return None if value is None else str(value)

    sender = header('Sender') or header('From')
    reply_to = header('Reply-To') or header('From')
    return parenthesize([
        string_or_literal(header('Date')),
        string_or_literal(header('Subject')),
        address_list(header('From')),
        address_list(sender),
        address_list(reply_to),
        address_list(header('To')),
        address_list(header('Cc')),
        address_list(header('Bcc')),
        string_or_literal(header('In-Reply-To')),
        string_or_literal(header('Message-ID')),
    ])


def _params(part, skip=()) -> bytes:
    items = []
    for key, value in part.get_params(failobj=[], header='content-type')[1:]:
        if key.lower() in skip:
            continue
        if isinstance(value, tuple):
            value = value[2]
        items.extend([quote(key), quote(value)])
    return parenthesize(items) if items else b'NIL'


def _disposition(part) -> bytes:
    value = part.get('Content-Disposition')
    if not value:
        return b'NIL'
    params = part.get_params(failobj=[], header='content-disposition')
    items = []
    for key, val in params[1:]:
        if isinstance(val, tuple):
            val = val[2]
        items.extend([quote(key), quote(val)])
    return parenthesize([quote(params[0][0].lower()),
                         parenthesize(items) if items else b'NIL'])


def _body(part) -> bytes:
    payload = part.get_payload(decode=False)
    if isinstance(payload, list):
        return b''
    return payload.encode('ascii', 'surrogateescape')


def body_structure(part, extended=True) -> bytes:
    if part.is_multipart() and part.get_content_maintype() == 'multipart':
        items = [body_structure(sub, extended) for sub in part.get_payload()]
        items.append(quote(part.get_content_subtype()))
        if extended:
            items.extend([_params(part), b'NIL', b'NIL', b'NIL'])
        return parenthesize(items)

    maintype = part.get_content_maintype()
    body = _body(part)
    encoding = str(part.get('Content-Transfer-Encoding', '7bit')).lower()
    items = [
        quote(maintype), quote(part.get_content_subtype()), _params(part),
        string_or_literal(part.get('Content-ID')),
        string_or_literal(part.get('Content-Description')),
        quote(encoding), b'%d' % len(body),
    ]
    if maintype == 'message' and part.get_content_subtype() == 'rfc822':
        inner = part.get_payload()[0]
        items.append(envelope(Message(0, inner.as_bytes())))
        items.append(body_structure(inner, extended))
        items.append(b'%d' % body.count(b'\n'))
    elif maintype == 'text':
        items.append(b'%d' % body.count(b'\n'))
    if extended:
        items.extend([string_or_literal(part.get('Content-MD5')),
                      _disposition(part),
                      string_or_literal(part.get('Content-Language'))])
    return parenthesize(items)


def find_part(msg: Message, path: str):
    """Part by number like ``1.2`` (single part message is part 1)"""
    part = msg.parsed
    for number in path.split('.'):
        index = int(number)
        if part.get_content_maintype() == 'message' and \
                part.get_content_subtype() == 'rfc822':
            part = part.get_payload()[0]
        if part.is_multipart():
            try:
                part = part.get_payload()[index - 1]
            except IndexError:
                return None
        elif index != 1:
            return None
    return part


def part_headers(part) -> bytes:
    out = b''
    for key, value in part.raw_items():
        out += key.encode() + b': ' + str(value).encode(
            'utf-8', 'surrogateescape') + CRLF
    return out + CRLF


def select_headers(raw_header: bytes, names, exclude=False) -> bytes:
    names = {n.lower() for n in names}
    lines = re.split(rb'\r?\n(?![ \t])', raw_header.rstrip(b'\r\n'))
    kept = []
    for line in lines:
        if not line:
            continue
        name = line.split(b':', 1)[0].strip().decode().lower()
        if (name in names) != exclude:
            kept.append(line)
    return CRLF.join(kept) + CRLF + CRLF if kept else CRLF


def body_section(msg: Message, section: str) -> Optional[bytes]:
    """Data of ``BODY[section]``"""
    upper = section.upper()
    if not section:
        return msg.raw
    if upper == 'HEADER':
        return msg.header_bytes
    if upper == 'TEXT':
        return msg.text_bytes
    match = re.match(r'HEADER\.FIELDS(\.NOT)?\s*\((.*)\)$', section, re.I)
    if match:
        return select_headers(msg.header_bytes, match.group(2).split(),
                              bool(match.group(1)))
    path, _, suffix = section.partition('.')
    if path.isdigit():
        # 1.2.HEADER, 1.MIME, 1.2 ...
        parts = section.split('.')
        keyword: list = []
        while parts and not parts[-1].isdigit():
            keyword.insert(0, parts.pop())
        part = find_part(msg, '.'.join(parts)) if parts else None
        if part is None:
            return None
        name = '.'.join(keyword).upper()
        if name == 'MIME':
            return part_headers(part)
        if name == 'HEADER' and part.get_content_type() == 'message/rfc822':
            return part.get_payload()[0].as_bytes().split(b'\n\n', 1)[0] + \
                   CRLF + CRLF
        if name == 'TEXT' and part.get_content_type() == 'message/rfc822':
            return part.get_payload()[0].as_bytes().split(b'\n\n', 1)[-1]
        if part.get_content_type() == 'message/rfc822':
            return part.get_payload()[0].as_bytes()
        return _body(part)
    return None


# --------------------------------------------------------------------------
# SEARCH
# --------------------------------------------------------------------------

def _parse_date(value: str) -> datetime:
    return datetime.strptime(value, '%d-%b-%Y').replace(tzinfo=timezone.utc)


def matches(msg: Message, seq: int, total: int, criteria: list) -> bool:
    """criteria - already parsed list of tokens, consumed from the left"""
    return _match_all(msg, seq, total, list(criteria))


def _match_all(msg, seq, total, tokens: list) -> bool:
    while tokens:
        if not _match_one(msg, seq, total, tokens):
            return False
    return True


def base_subject(value) -> str:
    """Subject without Re: Fwd: prefixes"""
    value = str(value or '').strip().lower()
    while True:
        new = re.sub(r'^(re|fwd?)\s*:\s*', '', value)
        if new == value:
            return value
        value = new


def _first_address(msg: Message, header: str) -> str:
    addresses = getaddresses([str(msg.parsed.get(header, ''))])
    return addresses[0][1].lower() if addresses else ''


def _sort_value(msg: Message, key: str):
    if key == 'ARRIVAL':
        return (msg.date, msg.uid)
    if key == 'DATE':
        try:
            return parsedate_to_datetime(msg.parsed['Date']).timestamp()
        except (TypeError, ValueError):
            return 0
    if key == 'SIZE':
        return len(msg.raw)
    if key == 'SUBJECT':
        return base_subject(msg.parsed.get('Subject'))
    if key in ('FROM', 'TO', 'CC'):
        return _first_address(msg, key.title())
    raise ImapProtocolError('Unknown sort key {}'.format(key), 'BAD')


def sort_messages(found, keys):
    """found: [(seq, msg)], keys: ['REVERSE', 'DATE', ...]"""
    # stable sort: apply the least important key first
    parsed = []
    reverse = False
    for key in keys:
        if key == 'REVERSE':
            reverse = True
            continue
        parsed.append((key, reverse))
        reverse = False
    result = list(found)
    for key, descending in reversed(parsed):
        result.sort(key=lambda item: _sort_value(item[1], key),
                    reverse=descending)
    return result


def thread_messages(found, algorithm: str, is_uid: bool) -> str:
    ident = (lambda seq, msg: msg.uid) if is_uid else (lambda seq, msg: seq)
    if algorithm == 'ORDEREDSUBJECT':
        groups: dict = {}
        for item in sorted(found, key=lambda i: _sort_value(i[1], 'DATE')):
            groups.setdefault(base_subject(item[1].parsed.get('Subject')),
                              []).append(ident(*item))
        ordered = sorted(groups.values(), key=lambda g: g[0])
        return ''.join('(%s)' % ' '.join(map(str, g)) for g in ordered)

    by_id = {}
    for seq, msg in found:
        by_id[str(msg.parsed.get('Message-ID', '')).strip()] = (seq, msg)
    children: dict = {}
    roots = []
    for seq, msg in found:
        refs = str(msg.parsed.get('References', '') or
                   msg.parsed.get('In-Reply-To', '')).split()
        parent = next((by_id[r] for r in reversed(refs) if r in by_id), None)
        if parent is None or parent[1] is msg:
            roots.append((seq, msg))
        else:
            children.setdefault(parent[1].uid, []).append((seq, msg))

    def render(item):
        parts = [str(ident(*item))]
        kids = children.get(item[1].uid, [])
        while len(kids) == 1:
            item = kids[0]
            parts.append(str(ident(*item)))
            kids = children.get(item[1].uid, [])
        parts.extend('(%s)' % render(kid) for kid in kids)
        return ' '.join(parts)

    return ''.join('(%s)' % render(root) for root in roots)


def total_uid(msg: Message) -> int:
    """Largest possible UID, used for ``*`` in UID sets"""
    return 2 ** 32 - 1


def _text_of(msg: Message) -> str:
    return msg.raw.decode('utf-8', 'replace').lower()


def _match_one(msg, seq, total, tokens: list) -> bool:
    token = tokens.pop(0)
    if isinstance(token, list):
        return _match_all(msg, seq, total, list(token))
    key = str(token).upper()
    flags = {f.lower() for f in msg.flags}

    simple = {
        'ALL': True,
        'SEEN': '\\seen' in flags, 'UNSEEN': '\\seen' not in flags,
        'DELETED': '\\deleted' in flags, 'UNDELETED': '\\deleted' not in flags,
        'FLAGGED': '\\flagged' in flags, 'UNFLAGGED': '\\flagged' not in flags,
        'ANSWERED': '\\answered' in flags,
        'UNANSWERED': '\\answered' not in flags,
        'DRAFT': '\\draft' in flags, 'UNDRAFT': '\\draft' not in flags,
        'RECENT': False, 'NEW': False, 'OLD': True,
    }
    if key in simple:
        return simple[key]
    if key == 'NOT':
        return not _match_one(msg, seq, total, tokens)
    if key == 'OR':
        first = _match_one(msg, seq, total, tokens)
        second = _match_one(msg, seq, total, tokens)
        return first or second
    if key == 'UID':
        return in_sequence(str(tokens.pop(0)), msg.uid, total_uid(msg))
    if key in ('KEYWORD', 'UNKEYWORD'):
        found = str(tokens.pop(0)).lower() in flags
        return found if key == 'KEYWORD' else not found
    if key in ('SUBJECT', 'FROM', 'TO', 'CC', 'BCC'):
        needle = str(tokens.pop(0)).lower()
        return needle in str(msg.parsed.get(key.title(), '')).lower()
    if key == 'HEADER':
        name = str(tokens.pop(0))
        needle = str(tokens.pop(0)).lower()
        return needle in str(msg.parsed.get(name, '')).lower()
    if key == 'BODY':
        return str(tokens.pop(0)).lower() in \
            msg.text_bytes.decode('utf-8', 'replace').lower()
    if key == 'TEXT':
        return str(tokens.pop(0)).lower() in _text_of(msg)
    if key in ('LARGER', 'SMALLER'):
        limit = int(tokens.pop(0))
        return len(msg.raw) > limit if key == 'LARGER' \
            else len(msg.raw) < limit
    if key in ('SINCE', 'BEFORE', 'ON'):
        day = _parse_date(str(tokens.pop(0))).date()
        date = datetime.fromtimestamp(msg.date, timezone.utc).date()
        return {'SINCE': date >= day, 'BEFORE': date < day,
                'ON': date == day}[key]
    if key in ('SENTSINCE', 'SENTBEFORE', 'SENTON'):
        day = _parse_date(str(tokens.pop(0))).date()
        try:
            date = parsedate_to_datetime(msg.parsed['Date']).date()
        except (TypeError, ValueError):
            return False
        return {'SENTSINCE': date >= day, 'SENTBEFORE': date < day,
                'SENTON': date == day}[key]
    if re.match(r'^[\d:,*]+$', str(token)):
        return in_sequence(str(token), seq, total)
    raise ImapProtocolError('Unknown search key {}'.format(token), 'BAD')


# --------------------------------------------------------------------------
# session
# --------------------------------------------------------------------------

class Session(object):
    """One connected client"""

    def __init__(self, rfile, wfile, store: Store, hooks=None,
                 greeting=True, capabilities=CAPABILITIES, sock=None,
                 starttls_context: Optional[ssl.SSLContext] = None,
                 tls: bool = False, login_requires_tls: bool = False,
                 auth_mechanisms=AUTH_MECHANISMS, tokens=None):
        self.rfile = rfile
        self.wfile = wfile
        self.sock = sock
        self.starttls_context = starttls_context
        #: the connection is encrypted
        self.tls = tls
        self.login_requires_tls = login_requires_tls
        self.auth_mechanisms = tuple(auth_mechanisms)
        self.tokens = tokens if tokens is not None else {}
        self._upgrade = False
        self.store = store
        self.hooks = hooks if hooks is not None else {}
        self.state = 'NONAUTH'
        self.user = None
        self.mailbox: Optional[Mailbox] = None
        self.readonly = False
        self.closed = False
        self.commands: List[str] = []  # log of received commands
        self.greeting = greeting
        self.capabilities = tuple(capabilities)
        self.write_lock = threading.Lock()
        self.idle_event = threading.Event()

    # -- io ---------------------------------------------------------------
    def shutdown(self):
        """Sends close_notify when the connection is encrypted (clients wait
        for it)"""
        try:
            if isinstance(self.sock, ssl.SSLSocket):
                self.sock.unwrap()
        except (OSError, ssl.SSLError, ValueError):
            pass

    def send(self, data: bytes):
        with self.write_lock:
            self.wfile.write(data)
            self.wfile.flush()

    def untagged(self, text):
        if isinstance(text, str):
            text = text.encode('utf-8')
        self.send(b'* ' + text + CRLF)

    def advertised(self) -> tuple:
        """Capabilities for the current state of the connection"""
        caps = list(self.capabilities)
        encrypted_needed = self.login_requires_tls and not self.tls
        if self.starttls_context is not None and not self.tls:
            caps.append('STARTTLS')
        if encrypted_needed:
            caps.append('LOGINDISABLED')
        elif self.state == 'NONAUTH':
            caps.append('SASL-IR')
            caps.extend('AUTH=' + m for m in self.auth_mechanisms)
        return tuple(caps)

    def read_command(self):
        """Reads command line with all literals. Returns (tag, name, args)"""
        line = self.rfile.readline()
        if not line:
            return None
        literals = []
        full = b''
        while True:
            line = line.rstrip(b'\r\n')
            match = re.search(rb'\{(\d+)(\+?)\}$', line)
            if not match:
                full += line
                break
            full += line[:match.start()] + b'{%s}' % match.group(1)
            size = int(match.group(1))
            if not match.group(2):
                self.send(b'+ Ready for literal data\r\n')
            literals.append(self.rfile.read(size))
            line = self.rfile.readline()
            if not line:
                break
        return full, literals

    # -- main loop ----------------------------------------------------------
    def run(self):
        if self.greeting:
            self.untagged('OK [CAPABILITY {}] Mock IMAP ready'.format(
                ' '.join(self.advertised())))
        while not self.closed:
            try:
                request = self.read_command()
            except (OSError, ValueError):
                break
            if request is None:
                break
            full, literals = request
            tag, _, rest = full.decode('utf-8', 'surrogateescape').partition(
                ' ')
            name, _, rest = rest.partition(' ')
            name = name.upper()
            self.commands.append(name)
            try:
                self.dispatch(tag, name, rest.encode('utf-8',
                                                     'surrogateescape'),
                              literals)
                if self._upgrade:
                    self._upgrade_to_tls()
            except ImapProtocolError as exp:
                self.send('{} {} {}\r\n'.format(tag, exp.status, exp)
                          .encode('utf-8'))
            except (BrokenPipeError, ConnectionError):
                break
            except Exception as exp:
                # a bug of the mock must not look like a network error
                self.send('{} BAD Internal error: {!r}\r\n'.format(
                    tag, exp).encode('utf-8', 'replace'))

    def dispatch(self, tag, name, rest: bytes, literals):
        args = _parse_args(rest, literals)
        hook = self.hooks.get(name)
        if hook:
            result = hook(self, tag, args)
            if result is not None:
                self.send(result)
                return
        is_uid = False
        if name == 'UID':
            if not args:
                raise ImapProtocolError('Missing UID command', 'BAD')
            is_uid = True
            name = str(args.pop(0)).upper()
        handler = getattr(self, 'cmd_' + name.lower(), None)
        if handler is None or (name in OPTIONAL_COMMANDS and not any(
                c == name or c.startswith(name + '=')
                for c in self.capabilities)):
            raise ImapProtocolError('Unknown command {}'.format(name), 'BAD')
        message = handler(args, is_uid) if is_uid else handler(args)
        if isinstance(message, tuple):
            code, message = message
        else:
            code = None
        text = 'OK {}{}'.format('[{}] '.format(code) if code else '',
                                message or '{} completed'.format(name))
        self.send('{} {}\r\n'.format(tag, text).encode('utf-8'))

    # -- state checks -----------------------------------------------------
    def need_auth(self):
        if self.state == 'NONAUTH':
            raise ImapProtocolError('Not authenticated', 'BAD')

    def need_selected(self):
        self.need_auth()
        if self.mailbox is None:
            raise ImapProtocolError('No mailbox selected', 'BAD')

    # -- commands: any state ------------------------------------------------
    def cmd_capability(self, args):
        self.untagged('CAPABILITY ' + ' '.join(self.advertised()))

    def cmd_noop(self, args):
        if self.mailbox:
            self.untagged('{} EXISTS'.format(len(self.mailbox.messages)))

    def cmd_logout(self, args):
        self.untagged('BYE Mock IMAP logging out')
        self.closed = True

    def cmd_id(self, args):
        self.untagged('ID ("name" "MockIMAP" "version" "1.0" '
                      '"os" "python" "os-version" "3")')

    # -- not authenticated --------------------------------------------------
    def cmd_login(self, args):
        if len(args) != 2:
            raise ImapProtocolError('LOGIN needs user and password', 'BAD')
        user, password = (a.decode() if isinstance(a, bytes) else str(a)
                          for a in args)
        if user == 'referral':
            raise ImapProtocolError(
                '[REFERRAL imap://referral@other.example.com/] '
                'Try another server')
        if self.login_requires_tls and not self.tls:
            raise ImapProtocolError(
                '[PRIVACYREQUIRED] Plaintext authentication disallowed on '
                'non-secure (SSL/TLS) connections.')
        if self.store.users.get(user) != password:
            raise ImapProtocolError(
                '[AUTHENTICATIONFAILED] Authentication failed.')
        self.state = 'AUTH'
        self.user = user
        return 'CAPABILITY ' + ' '.join(self.advertised()), 'Logged in'

    def cmd_starttls(self, args):
        if self.state != 'NONAUTH':
            raise ImapProtocolError('STARTTLS only before login', 'BAD')
        if self.tls or self.starttls_context is None or self.sock is None:
            raise ImapProtocolError('TLS is not available', 'BAD')
        self._upgrade = True
        return 'Begin TLS negotiation now'

    def _upgrade_to_tls(self):
        """After the tagged OK of STARTTLS: handshake, new streams"""
        self._upgrade = False
        self.sock = self.starttls_context.wrap_socket(self.sock,
                                                      server_side=True)
        self.rfile = self.sock.makefile('rb')
        self.wfile = self.sock.makefile('wb', buffering=0)
        self.tls = True

    def _continuation(self, text: bytes = b'') -> Optional[bytes]:
        """``+ <base64>`` and the answer of the client, None if it cancelled
        with ``*``"""
        self.send(b'+ ' + base64.b64encode(text) + CRLF)
        line = self.rfile.readline().rstrip(b'\r\n')
        if line == b'*' or not line and not text:
            return None if line == b'*' else b''
        return base64.b64decode(line)

    def cmd_authenticate(self, args):
        if self.state != 'NONAUTH':
            raise ImapProtocolError('Already authenticated', 'BAD')
        if self.login_requires_tls and not self.tls:
            raise ImapProtocolError(
                '[PRIVACYREQUIRED] Plaintext authentication disallowed on '
                'non-secure (SSL/TLS) connections.')
        mechanism = str(args[0]).upper() if args else ''
        if mechanism not in self.auth_mechanisms:
            raise ImapProtocolError(
                'Unsupported authentication mechanism', 'NO')
        if len(args) > 1:   # SASL-IR: initial response in the command
            initial = args[1].decode() if isinstance(args[1], bytes) \
                else str(args[1])
            data = b'' if initial == '=' else base64.b64decode(initial)
        else:
            data = self._continuation()
            if data is None:
                raise ImapProtocolError('Authentication cancelled', 'BAD')
        user = None
        if mechanism == 'PLAIN':
            parts = data.split(b'\0')
            if len(parts) == 3 and \
                    self.store.users.get(parts[1].decode()) == parts[2].decode():
                user = parts[1].decode()
        else:
            fields = {}
            text = data.decode('utf-8', 'replace')
            if mechanism == 'OAUTHBEARER':
                text = text.replace('n,a=', 'user=', 1)
            for part in text.split('\x01'):
                key, _, value = part.partition('=')
                fields[key.split(',')[0]] = value.split(',')[0] \
                    if key.startswith(('user', 'n')) else value
            token = fields.get('auth', '')
            token = token[len('Bearer '):] if token.startswith('Bearer ') \
                else None
            candidate = fields.get('user')
            if candidate and token and self.tokens.get(candidate) == token:
                user = candidate
            elif mechanism in ('XOAUTH2', 'OAUTHBEARER'):
                # the failure is sent as a challenge with JSON (RFC 7628),
                # the client answers with an empty line
                self.send(b'+ ' + base64.b64encode(
                    b'{"status":"401","schemes":"Bearer","scope":"mail"}')
                    + CRLF)
                self.rfile.readline()
        if user is None:
            raise ImapProtocolError(
                '[AUTHENTICATIONFAILED] Authentication failed.')
        self.state = 'AUTH'
        self.user = user
        return 'CAPABILITY ' + ' '.join(self.advertised()), 'Authenticated'

    def cmd_namespace(self, args):
        self.need_auth()
        self.untagged('NAMESPACE (("" "{0}")) (("Other Users/" "{0}")) NIL'
                      .format(DELIMITER))

    # -- authenticated ------------------------------------------------------
    def _name(self, value) -> str:
        if isinstance(value, bytes):
            value = value.decode('utf-8', 'surrogateescape')
        return str(value)

    def _list_names(self, reference: str, pattern: str, only_subscribed):
        full = reference + pattern
        regex = ''.join('.*' if c == '*' else
                        '[^{}]*'.format(re.escape(DELIMITER)) if c == '%'
                        else re.escape(c) for c in full)
        boxes = sorted(self.store.mailboxes.values(), key=lambda b: b.name)
        for box in boxes:
            if only_subscribed and not box.subscribed:
                continue
            if re.fullmatch(regex, box.name) or \
                    (box.name == 'INBOX' and
                     re.fullmatch(regex, 'INBOX', re.I)):
                yield box

    def _list(self, kind, args, only_subscribed=False):
        self.need_auth()
        if len(args) != 2:
            raise ImapProtocolError('{} needs 2 arguments'.format(kind),
                                    'BAD')
        reference, pattern = (self._name(a) for a in args)
        if pattern == '':
            self.untagged('{} (\\Noselect) "{}" ""'.format(kind, DELIMITER))
            return
        for box in self._list_names(reference, pattern, only_subscribed):
            attrs = ['\\HasChildren' if self.store.children(box.name)
                     else '\\HasNoChildren']
            if not box.selectable:
                attrs.append('\\Noselect')
            if box.special_use:
                attrs.append(box.special_use)
            self.send(b'* %s (%s) "%s" %s\r\n' % (
                kind.encode(), ' '.join(attrs).encode(),
                DELIMITER.encode(), quote_mailbox(box.name)))

    def cmd_list(self, args):
        self._list('LIST', args)

    def cmd_lsub(self, args):
        self._list('LSUB', args, True)

    def cmd_subscribe(self, args):
        self.need_auth()
        box = self.store.get(self._name(args[0]))
        if not box:
            raise ImapProtocolError('[NONEXISTENT] No such mailbox')
        box.subscribed = True

    def cmd_unsubscribe(self, args):
        self.need_auth()
        box = self.store.get(self._name(args[0]))
        if box:
            box.subscribed = False

    def cmd_status(self, args):
        self.need_auth()
        box = self.store.get(self._name(args[0]))
        if not box:
            raise ImapProtocolError('[NONEXISTENT] No such mailbox')
        values = {
            'MESSAGES': len(box.messages), 'RECENT': 0,
            'UIDNEXT': box.uidnext, 'UIDVALIDITY': box.uidvalidity,
            'UNSEEN': sum('\\Seen' not in m.flags for m in box.messages),
        }
        items = ' '.join('{} {}'.format(k, values[str(k).upper()])
                         for k in args[1])
        self.send(b'* STATUS %s (%s)\r\n' % (quote_mailbox(box.name),
                                              items.encode()))

    def _select(self, args, readonly):
        self.need_auth()
        box = self.store.get(self._name(args[0]))
        self.mailbox = None
        self.state = 'AUTH'
        if box is None or not box.selectable:
            raise ImapProtocolError('[NONEXISTENT] Mailbox does not exist')
        self.mailbox = box
        self.readonly = readonly
        self.state = 'SELECTED'
        self.untagged('FLAGS ({})'.format(' '.join(SYSTEM_FLAGS)))
        self.untagged('{} EXISTS'.format(len(box.messages)))
        self.untagged('0 RECENT')
        if box.unseen:
            self.untagged('OK [UNSEEN {}] First unseen'.format(box.unseen))
        self.untagged('OK [UIDVALIDITY {}] UIDs valid'.format(
            box.uidvalidity))
        self.untagged('OK [UIDNEXT {}] Predicted next UID'.format(box.uidnext))
        self.untagged('OK [HIGHESTMODSEQ {}] Highest'.format(
            box.highestmodseq))
        self.untagged('OK [PERMANENTFLAGS ({} \\*)] Limited'.format(
            ' '.join(SYSTEM_FLAGS)))
        return ('READ-ONLY' if readonly else 'READ-WRITE',
                '{} completed'.format('EXAMINE' if readonly else 'SELECT'))

    def cmd_select(self, args):
        return self._select(args, False)

    def cmd_examine(self, args):
        return self._select(args, True)

    def cmd_unselect(self, args):
        self.need_selected()
        self.mailbox = None
        self.state = 'AUTH'

    def cmd_close(self, args):
        self.need_selected()
        if not self.readonly:
            self._expunge(announce=False)
        self.mailbox = None
        self.state = 'AUTH'

    def cmd_idle(self, args):
        """Pushes ``* n EXISTS`` when MockImapServer.push() is called"""
        self.need_selected()
        self.idle_event.clear()
        self.send(b'+ idling\r\n')
        stop = threading.Event()

        def pusher():
            while not stop.is_set():
                if self.idle_event.wait(0.02):
                    self.idle_event.clear()
                    if self.mailbox is not None:
                        self.untagged('{} EXISTS'.format(
                            len(self.mailbox.messages)))

        thread = threading.Thread(target=pusher, daemon=True)
        thread.start()
        try:
            line = self.rfile.readline()
        finally:
            stop.set()
            thread.join()
        if line.strip().upper() != b'DONE':
            raise ImapProtocolError('Expected DONE', 'BAD')
        return 'IDLE terminated'

    def cmd_check(self, args):
        self.need_selected()

    def cmd_create(self, args):
        self.need_auth()
        name = self._name(args[0]).rstrip(DELIMITER)
        if not name:
            raise ImapProtocolError('Invalid mailbox name', 'BAD')
        with self.store.lock:
            if self.store.get(name):
                raise ImapProtocolError(
                    '[ALREADYEXISTS] Mailbox "{}" already exists'.format(name)
                )
            # create missing parents
            parts = name.split(DELIMITER)
            for index in range(1, len(parts)):
                parent = DELIMITER.join(parts[:index])
                if not self.store.get(parent):
                    self.store.create(parent)
            self.store.create(name)

    def cmd_delete(self, args):
        self.need_auth()
        name = self._name(args[0])
        with self.store.lock:
            box = self.store.get(name)
            if not box or box.name == 'INBOX':
                raise ImapProtocolError(
                    '[NONEXISTENT] Mailbox "{}" can not be deleted'.format(
                        name))
            if self.store.children(box.name):
                raise ImapProtocolError(
                    '[HASCHILDREN] Mailbox has inferior mailboxes')
            del self.store.mailboxes[self.store.key(name)]
            if self.mailbox is box:
                self.mailbox = None
                self.state = 'AUTH'

    def cmd_rename(self, args):
        self.need_auth()
        old, new = self._name(args[0]), self._name(args[1])
        with self.store.lock:
            box = self.store.get(old)
            if not box:
                raise ImapProtocolError('[NONEXISTENT] No such mailbox')
            if self.store.get(new):
                raise ImapProtocolError(
                    '[ALREADYEXISTS] Mailbox "{}" already exists'.format(new))
            moved = [box] + self.store.children(box.name)
            for item in moved:
                del self.store.mailboxes[self.store.key(item.name)]
                item.name = new + item.name[len(old):]
                self.store.mailboxes[self.store.key(item.name)] = item

    # -- messages -----------------------------------------------------------
    def cmd_append(self, args):
        self.need_auth()
        name = self._name(args[0])
        data = args[-1]
        flags = []
        date = None
        for item in args[1:-1]:
            if isinstance(item, list):
                flags = [str(f) for f in item]
            else:
                try:
                    date = datetime.strptime(
                        str(item), '%d-%b-%Y %H:%M:%S %z').timestamp()
                except ValueError:
                    raise ImapProtocolError('Invalid date', 'BAD')
        if not isinstance(data, bytes):
            raise ImapProtocolError('APPEND needs a literal', 'BAD')
        box = self.store.get(name)
        if box is None:
            raise ImapProtocolError('[TRYCREATE] Mailbox does not exist')
        data = normalize_crlf(data)
        with self.store.lock:
            msg = box.add(data, flags, date)
        if self.mailbox is box:
            self.untagged('{} EXISTS'.format(len(box.messages)))
        return 'APPENDUID {} {}'.format(box.uidvalidity, msg.uid), \
            'Append completed'

    def _sequence(self, spec, is_uid):
        """Returns list of (seq, message)"""
        box = self.mailbox
        total = len(box.messages)
        if is_uid:
            last = box.uidnext - 1
            return [(i, m) for i, m in enumerate(box.messages, 1)
                    if in_sequence(str(spec), m.uid, last)]
        return [(i, m) for i, m in enumerate(box.messages, 1)
                if in_sequence(str(spec), i, total)]

    def cmd_fetch(self, args, is_uid=False):
        self.need_selected()
        items = args[1]
        if not isinstance(items, list):
            items = [items]
        macros = {'ALL': ['FLAGS', 'INTERNALDATE', 'RFC822.SIZE', 'ENVELOPE'],
                  'FAST': ['FLAGS', 'INTERNALDATE', 'RFC822.SIZE'],
                  'FULL': ['FLAGS', 'INTERNALDATE', 'RFC822.SIZE', 'ENVELOPE',
                           'BODY']}
        expanded = []
        for item in items:
            expanded.extend(macros.get(str(item).upper(), [item]))
        if is_uid and 'UID' not in [str(i).upper() for i in expanded]:
            expanded.insert(0, 'UID')
        changed_since = None
        if len(args) > 2 and isinstance(args[2], list):
            modifier = [str(i).upper() for i in args[2]]
            if modifier[:1] == ['CHANGEDSINCE']:
                changed_since = int(modifier[1])
                if 'MODSEQ' not in [str(i).upper() for i in expanded]:
                    expanded.append('MODSEQ')
                if 'UID' not in [str(i).upper() for i in expanded]:
                    expanded.insert(0, 'UID')
        for seq, msg in self._sequence(args[0], is_uid):
            if changed_since is not None and msg.modseq <= changed_since:
                continue
            self._send_fetch(seq, msg, expanded)
        return None

    def _send_fetch(self, seq, msg: Message, items):
        out = []
        mark_seen = False
        for item in items:
            text = str(item)
            key = text.upper()
            if key == 'UID':
                out.append(b'UID %d' % msg.uid)
            elif key == 'FLAGS':
                out.append(b'FLAGS ' + format_flags(msg.flags))
            elif key == 'MODSEQ':
                out.append(b'MODSEQ (%d)' % msg.modseq)
            elif key == 'INTERNALDATE':
                out.append(b'INTERNALDATE ' + quote(internaldate(msg.date)))
            elif key == 'RFC822.SIZE':
                out.append(b'RFC822.SIZE %d' % len(msg.raw))
            elif key == 'ENVELOPE':
                out.append(b'ENVELOPE ' + envelope(msg))
            elif key in ('BODYSTRUCTURE', 'BODY'):
                out.append(key.encode() + b' ' + body_structure(
                    msg.parsed, key == 'BODYSTRUCTURE'))
            elif key in ('RFC822', 'RFC822.HEADER', 'RFC822.TEXT'):
                data = {'RFC822': msg.raw, 'RFC822.HEADER': msg.header_bytes,
                        'RFC822.TEXT': msg.text_bytes}[key]
                if key != 'RFC822.HEADER' and \
                        '\\Seen' not in msg.flags and not self.readonly:
                    mark_seen = True
                out.append(key.encode() + b' {%d}\r\n%s' % (len(data), data))
            elif key.startswith('BODY'):
                match = re.match(r'(BODY(?:\.PEEK)?)\[(.*)\](?:<(\d+)\.(\d+)>)?'
                                 r'$', text, re.I | re.S)
                if not match:
                    raise ImapProtocolError('Bad fetch item {}'.format(text),
                                            'BAD')
                data = body_section(msg, match.group(2)) or b''
                label = 'BODY[{}]'.format(match.group(2))
                if match.group(3) is not None:
                    start, length = int(match.group(3)), int(match.group(4))
                    data = data[start:start + length]
                    label += '<{}>'.format(start)
                if match.group(1).upper() == 'BODY' and \
                        '\\Seen' not in msg.flags and not self.readonly:
                    mark_seen = True
                out.append(label.encode() + b' {%d}\r\n%s' % (len(data),
                                                              data))
            else:
                raise ImapProtocolError('Unknown fetch item {}'.format(text),
                                        'BAD')
        if mark_seen:
            msg.flags.add('\\Seen')
            if self.mailbox is not None:
                self.mailbox.touch(msg)
            out.append(b'FLAGS ' + format_flags(msg.flags))
        self.send(b'* %d FETCH (%s)\r\n' % (seq, b' '.join(out)))

    def cmd_store(self, args, is_uid=False):
        self.need_selected()
        if self.readonly:
            raise ImapProtocolError('[READ-ONLY] Mailbox is read only')
        spec, mode, flags = args[0], str(args[1]).upper(), args[2]
        if not isinstance(flags, list):
            flags = [flags]
        flags = {canonical_flag(str(f)) for f in flags}
        silent = mode.endswith('.SILENT')
        mode = mode.replace('.SILENT', '')
        if mode not in ('FLAGS', '+FLAGS', '-FLAGS'):
            raise ImapProtocolError('Bad STORE mode', 'BAD')
        for seq, msg in self._sequence(spec, is_uid):
            if mode == 'FLAGS':
                msg.flags = set(flags)
            elif mode == '+FLAGS':
                msg.flags |= flags
            else:
                msg.flags -= flags
            self.mailbox.touch(msg)
            if not silent:
                self.send(b'* %d FETCH (%sFLAGS %s)\r\n' % (
                    seq, b'UID %d ' % msg.uid if is_uid else b'',
                    format_flags(msg.flags)))

    def cmd_search(self, args, is_uid=False):
        self.need_selected()
        if args and str(args[0]).upper() == 'CHARSET':
            args = args[2:]
        box = self.mailbox
        total = len(box.messages)
        result = []
        for seq, msg in enumerate(box.messages, 1):
            if matches(msg, seq, total, args):
                result.append(msg.uid if is_uid else seq)
        self.send(b'* SEARCH' + b''.join(b' %d' % i for i in result) + CRLF)

    def cmd_copy(self, args, is_uid=False):
        self.need_selected()
        target = self.store.get(self._name(args[1]))
        if target is None:
            raise ImapProtocolError('[TRYCREATE] No such mailbox')
        pairs = self._sequence(args[0], is_uid)
        uids = []
        with self.store.lock:
            for _, msg in pairs:
                uids.append(target.add(msg.raw, msg.flags, msg.date).uid)
        return 'COPYUID {} {} {}'.format(
            target.uidvalidity, ','.join(str(m.uid) for _, m in pairs),
            ','.join(map(str, uids))), 'Copy completed'

    def cmd_move(self, args, is_uid=False):
        self.need_selected()
        if self.readonly:
            raise ImapProtocolError('[READ-ONLY] Mailbox is read only')
        target = self.store.get(self._name(args[1]))
        if target is None:
            raise ImapProtocolError('[TRYCREATE] No such mailbox')
        pairs = self._sequence(args[0], is_uid)
        source = self.mailbox
        new_uids = []
        with self.store.lock:
            for _, msg in pairs:
                new_uids.append(target.add(msg.raw, msg.flags, msg.date).uid)
            removed = 0
            self.untagged('OK [COPYUID {} {} {}] Moved'.format(
                target.uidvalidity, ','.join(str(m.uid) for _, m in pairs),
                ','.join(map(str, new_uids))))
            for seq, msg in pairs:
                source.messages.remove(msg)
                self.untagged('{} EXPUNGE'.format(seq - removed))
                removed += 1
        return 'Move completed'

    def _sorted(self, keys, is_uid, criteria):
        box = self.mailbox
        total = len(box.messages)
        found = [(seq, msg) for seq, msg in enumerate(box.messages, 1)
                 if matches(msg, seq, total, criteria)]
        if keys is not None:
            found = sort_messages(found, keys)
        return [msg.uid if is_uid else seq for seq, msg in found]

    def cmd_sort(self, args, is_uid=False):
        self.need_selected()
        if not isinstance(args[0], list):
            raise ImapProtocolError('SORT needs a list of criteria', 'BAD')
        keys = [str(k).upper() for k in args[0]]
        result = self._sorted(keys, is_uid, args[2:])
        self.send(b'* SORT' + b''.join(b' %d' % i for i in result) + CRLF)

    def cmd_thread(self, args, is_uid=False):
        self.need_selected()
        algorithm = str(args[0]).upper()
        if algorithm not in ('REFERENCES', 'ORDEREDSUBJECT'):
            raise ImapProtocolError('Unknown thread algorithm', 'BAD')
        box = self.mailbox
        total = len(box.messages)
        found = [(seq, msg) for seq, msg in enumerate(box.messages, 1)
                 if matches(msg, seq, total, args[2:])]
        text = thread_messages(found, algorithm, is_uid)
        self.send(b'* THREAD ' + text.encode() + CRLF)

    def _expunge(self, announce=True, only_uids=None):
        box = self.mailbox
        index = 1
        with self.store.lock:
            while index <= len(box.messages):
                msg = box.messages[index - 1]
                if '\\Deleted' in msg.flags and (
                        only_uids is None or msg.uid in only_uids):
                    del box.messages[index - 1]
                    if announce:
                        self.untagged('{} EXPUNGE'.format(index))
                else:
                    index += 1

    def cmd_expunge(self, args, is_uid=False):
        self.need_selected()
        if self.readonly:
            raise ImapProtocolError('[READ-ONLY] Mailbox is read only')
        if is_uid:
            # UID EXPUNGE (UIDPLUS): only messages of the set
            only = {msg.uid for _, msg in self._sequence(args[0], True)}
            self._expunge(only_uids=only)
        else:
            self._expunge()


def quote_mailbox(name: str) -> bytes:
    if name and re.fullmatch(r"[A-Za-z0-9._\-]+", name):
        return name.encode()
    return quote(name.encode('utf-8', 'surrogateescape'))


def normalize_crlf(data: bytes) -> bytes:
    return re.sub(rb'\r?\n', CRLF, data)


# --------------------------------------------------------------------------
# servers
# --------------------------------------------------------------------------

class _Handler(socketserver.StreamRequestHandler):
    # imaplib writes small chunks, do not wait
    disable_nagle_algorithm = True

    def handle(self):
        server = self.server.mock
        session = Session(
            self.rfile, self.wfile, server.store, server.hooks,
            capabilities=server.capabilities, sock=self.request,
            starttls_context=server.starttls_context,
            tls=server.implicit_tls, tokens=server.tokens,
            login_requires_tls=server.login_requires_tls,
            auth_mechanisms=server.auth_mechanisms)
        server.sessions.append(session)
        try:
            session.run()
        finally:
            session.shutdown()


class _TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, handler, mock, ssl_context=None):
        self.mock = mock
        self.ssl_context = ssl_context
        super().__init__(address, handler)

    def get_request(self):
        sock, addr = super().get_request()
        if self.ssl_context:
            sock = self.ssl_context.wrap_socket(sock, server_side=True)
        return sock, addr


class MockImapServer(object):
    """IMAP server listening on 127.0.0.1 in a background thread"""

    def __init__(self, ssl_context: ssl.SSLContext = None,
                 starttls: bool = False, login_requires_tls: bool = False,
                 tokens: Optional[dict] = None):
        """
        :param ssl_context: server side context. TLS from the first byte
            (port 993) unless ``starttls`` is set
        :param starttls: offer STARTTLS (port 143) with ``ssl_context``
        :param login_requires_tls: LOGINDISABLED and no AUTHENTICATE before
            TLS is on
        :param tokens: ``{'user': 'access token'}`` for XOAUTH2/OAUTHBEARER
        """
        self.store = Store()
        self.hooks: dict = {}
        self.capabilities = CAPABILITIES
        self.auth_mechanisms = AUTH_MECHANISMS
        self.tokens = tokens if tokens is not None else {}
        self.login_requires_tls = login_requires_tls
        self.implicit_tls = bool(ssl_context) and not starttls
        self.starttls_context = ssl_context if starttls else None
        self.sessions: List[Session] = []
        self._server = _TCPServer(('127.0.0.1', 0), _Handler, self,
                                  None if starttls else ssl_context)
        self.host, self.port = self._server.server_address[:2]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={'poll_interval': 0.01},
                                        daemon=True)

    # -- lifecycle --
    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False

    # -- helpers for tests --
    def mailbox(self, name: str) -> Mailbox:
        return self.store.get(name) or self.store.create(name)

    def add_message(self, mailbox: str, raw, flags=(), date=None) -> Message:
        if isinstance(raw, str):
            raw = raw.encode()
        message = self.mailbox(mailbox).add(normalize_crlf(raw), flags, date)
        self.push(mailbox)
        return message

    def reset_mailbox(self, mailbox: str):
        """Empties the mailbox and changes its UIDVALIDITY like a server does
        when it has to renumber messages"""
        box = self.mailbox(mailbox)
        box.messages.clear()
        box.uidnext = 1
        box.uidvalidity += 1000

    def set_special_use(self, mailbox: str, attribute: str):
        """``set_special_use('Sent', '\\\\Sent')``"""
        self.mailbox(mailbox).special_use = attribute

    def push(self, mailbox: str):
        """Wakes up clients which are in IDLE with that mailbox selected"""
        box = self.store.get(mailbox)
        for session in list(self.sessions):
            if session.mailbox is box:
                session.idle_event.set()

    @property
    def commands(self) -> List[str]:
        """Names of all commands received from all clients"""
        return [c for s in self.sessions for c in s.commands]


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    if '--stdio' not in argv:
        print(__doc__)
        return 2
    store = Store()
    store.mailboxes['INBOX'].add(
        b'From: a@example.com\r\nSubject: stdio\r\n\r\nhello\r\n')
    Session(sys.stdin.buffer, sys.stdout.buffer, store).run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
