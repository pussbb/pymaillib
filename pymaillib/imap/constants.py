# -*- coding: utf-8 -*-
"""
    Imap4 constants
    ~~~~~~~~~~~~~~~~
    Imap4 constants

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import imaplib
import re

IMAP4_PORT = 143
IMAP4_SSL_PORT = 993


def debug_level() -> int:
    """``imaplib.Debug``"""
    return getattr(imaplib, 'Debug', 0)

#: Biggest literal (message, attachment, ...) accepted from a server
DEFAULT_MAX_LITERAL_SIZE: int = 256 * 1024 * 1024

#: IDLE is ended and started again after this many seconds: servers drop
#: clients which idle for 30 minutes (RFC 2177)
IDLE_RENEW = 25 * 60

#: A lost connection is restored once, after half a second
DEFAULT_RECONNECT = 1
DEFAULT_RECONNECT_DELAY = 0.5

IMAP_DEFAULTS: dict = {
    'host': '',
    'port': IMAP4_PORT,
    'secure': False,
    'keyfile': None,
    'certfile': None,
    'cafile': None,
    'capath': None,
    'verify': True,
    'starttls': False,
    'auth': None,
    'reconnect': DEFAULT_RECONNECT,
    'reconnect_delay': DEFAULT_RECONNECT_DELAY,
    'max_literal_size': DEFAULT_MAX_LITERAL_SIZE,
}

IMAP4_COMMANDS = {'CAPABILITY', 'LOGOUT', 'LOGIN', 'DELETE', 'RENAME', 'CREATE',
                  'EXAMINE', 'SELECT', 'NOOP', 'SUBSCRIBE', 'UNSUBSCRIBE',
                  'LIST', 'LSUB', 'APPEND', 'CHECK', 'CLOSE', 'EXPUNGE',
                  'SEARCH', 'FETCH', 'PARTIAL', 'STORE', 'COPY', 'UID',
                  # pseudo command, see commands.wrapper.ImapLibWrapper
                  'IMAP4'}

IMAP4REV1_CAPABILITY_KEYS = {'IMAP4rev1', 'IMAP4REV1'}

FOLDER_UNTAGGED_KEYS = ('FLAGS', 'RECENT', 'UNSEEN', 'UIDVALIDITY', 'UIDNEXT',
                        'PERMANENTFLAGS', 'HIGHESTMODSEQ')

IMAP4_OK_RESULT = 'OK'
IMAP4_NO_RESULT = 'NO'
IMAP4_BAD_REQUEST = 'BAD'

IMAP4_FOLDER_SPECIAL_CHARS = re.compile(rb'([\s,/"_)(\[\]]+)')

#  NOT USED FOR NOW
IMAP_SPECIAL_FLAGS = [
    'ANSWERED',
    'DELETED',
    'DRAFT',
    'FLAGGED',
    'RECENT',
    'SEEN',
    'UNSEEN',
]

FLAG_DELETED = r'\Deleted'
FLAG_SEEN = r'\Seen'
FLAG_ANSWERED = r'\Answered'
FLAG_FLAGGED = r'\Flagged'
FLAG_DRAFT = r'\Draft'
FLAG_RECENT = r'\Recent'
