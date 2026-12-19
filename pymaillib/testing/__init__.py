# -*- coding: utf-8 -*-
"""
    Test helpers shipped with the library
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

    * :class:`MockImapServer` - real IMAP4rev1 server which keeps mailboxes
      in memory, to test code that uses pymaillib without a real server.
    * :class:`MockSmtpServer` - SMTP server which keeps the mail it gets.

    ::

        from pymaillib.testing import MockImapServer

        with MockImapServer() as server:
            server.add_message('INBOX', b'Subject: hi\\n\\nbody\\n')
            client = ImapClient({'host': server.host, 'port': server.port},
                                UserCredentials('user', 'secret'))

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
from .imap_server import MockImapServer, Session, Store, Mailbox, Message
from .smtp_server import MockSmtpServer, SentMessage

__all__ = ['MockImapServer', 'Session', 'Store', 'Mailbox', 'Message',
           'MockSmtpServer', 'SentMessage']
