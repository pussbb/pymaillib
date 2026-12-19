# -*- coding: utf-8 -*-
"""
    Mock SMTP server
    ~~~~~~~~~~~~~~~~
    SMTP server on 127.0.0.1 which keeps the mail it receives in memory::

        with MockSmtpServer() as server:
            ...send mail to server.host, server.port...
            server.messages[0].recipients

    It implements EHLO/HELO, STARTTLS (give ``ssl_context``; with
    ``implicit_tls=True`` the connection is TLS from the first byte),
    AUTH PLAIN / LOGIN / XOAUTH2 / OAUTHBEARER, MAIL, RCPT, DATA, RSET, NOOP,
    VRFY and QUIT. ``server.hooks['RCPT'] = callable(session, argument) ->
    str | None`` changes the answer to a command (return the whole reply
    line, e.g. ``'550 no such user'``).

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import base64
import socketserver
import ssl
import threading
from typing import Callable, Dict, List, NamedTuple, Optional

CRLF = b'\r\n'


class SentMessage(NamedTuple):
    sender: str
    recipients: List[str]
    data: bytes
    user: Optional[str]


class MockSmtpServer(object):
    """SMTP server listening on 127.0.0.1 in a background thread"""

    def __init__(self, ssl_context: Optional[ssl.SSLContext] = None,
                 implicit_tls: bool = False, require_auth: bool = False,
                 users: Optional[Dict[str, str]] = None,
                 tokens: Optional[Dict[str, str]] = None,
                 max_size: int = 10 * 1024 * 1024):
        """
        :param ssl_context: server side context, enables STARTTLS
        :param implicit_tls: TLS from the first byte (port 465)
        :param require_auth: MAIL is refused (530) until the client has
            authenticated
        :param users: ``{'user': 'password'}`` for AUTH PLAIN and LOGIN
        :param tokens: ``{'user': 'access token'}`` for XOAUTH2/OAUTHBEARER
        """
        self.ssl_context = ssl_context
        self.implicit_tls = implicit_tls
        self.require_auth = require_auth
        self.users = users if users is not None else {'user': 'secret'}
        self.tokens = tokens if tokens is not None else {}
        self.max_size = max_size
        self.messages: List[SentMessage] = []
        self.sessions: List['SmtpSession'] = []
        self.hooks: Dict[str, Callable] = {}
        self.auth_mechanisms = ['PLAIN', 'LOGIN', 'XOAUTH2', 'OAUTHBEARER']
        self._server = _Server(('127.0.0.1', 0), _Handler, self)
        self.host, self.port = self._server.server_address[:2]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={'poll_interval': 0.01},
                                        daemon=True)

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

    @property
    def commands(self) -> List[str]:
        """Names of the commands received from all clients"""
        return [c for s in self.sessions for c in s.commands]


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, handler, mock: MockSmtpServer):
        self.mock = mock
        super().__init__(address, handler)

    def get_request(self):
        sock, addr = super().get_request()
        if self.mock.implicit_tls:
            sock = self.mock.ssl_context.wrap_socket(sock, server_side=True)
        return sock, addr


class _Handler(socketserver.StreamRequestHandler):

    def handle(self):
        session = SmtpSession(self.request, self.server.mock)
        self.server.mock.sessions.append(session)
        try:
            session.run()
        except (ConnectionError, ssl.SSLError, OSError):
            pass
        finally:
            session.shutdown()


class SmtpSession(object):
    """One client connection"""

    def __init__(self, sock, mock: MockSmtpServer):
        self.sock = sock
        self.mock = mock
        self.commands: List[str] = []
        self.tls = isinstance(sock, ssl.SSLSocket)
        self.user: Optional[str] = None
        self.closed = False
        self.greeted = False
        self._reset()
        self._file = sock.makefile('rwb', buffering=0)

    def _reset(self):
        self.sender: Optional[str] = None
        self.recipients: List[str] = []

    def shutdown(self):
        """Sends close_notify (clients wait for it) and closes"""
        try:
            if isinstance(self.sock, ssl.SSLSocket):
                self.sock.unwrap()
        except (OSError, ssl.SSLError, ValueError):
            pass

    # -- io ----------------------------------------------------------------
    def reply(self, text: str):
        self._file.write(text.encode('utf-8', 'replace') + CRLF)

    def readline(self) -> Optional[bytes]:
        line = self._file.readline(65536)
        return line.rstrip(b'\r\n') if line else None

    # -- loop --------------------------------------------------------------
    def run(self):
        self.reply('220 mock.example.com ESMTP ready')
        while not self.closed:
            line = self.readline()
            if line is None:
                break
            text = line.decode('utf-8', 'replace')
            name, _, argument = text.partition(' ')
            name = name.upper()
            self.commands.append(name)
            hook = self.mock.hooks.get(name)
            answer = hook(self, argument) if hook else None
            if answer is not None:
                self.reply(answer)
                continue
            handler = getattr(self, 'cmd_' + name.lower(), None)
            if handler is None:
                self.reply('500 5.5.2 Command not recognized')
                continue
            handler(argument.strip())

    # -- commands ----------------------------------------------------------
    def _extensions(self) -> List[str]:
        result = ['mock.example.com', '8BITMIME', 'PIPELINING',
                  'SIZE %d' % self.mock.max_size]
        if self.mock.ssl_context and not self.tls:
            result.append('STARTTLS')
        if self.mock.auth_mechanisms:
            result.append('AUTH ' + ' '.join(self.mock.auth_mechanisms))
        return result

    def cmd_ehlo(self, argument):
        lines = self._extensions()
        for line in lines[:-1]:
            self.reply('250-' + line)
        self.reply('250 ' + lines[-1])
        self.greeted = True
        self._reset()

    def cmd_helo(self, argument):
        self.reply('250 mock.example.com')
        self.greeted = True
        self._reset()

    def cmd_starttls(self, argument):
        if not self.mock.ssl_context or self.tls:
            self.reply('502 5.5.1 STARTTLS not available')
            return
        self.reply('220 2.0.0 Ready to start TLS')
        self.sock = self.mock.ssl_context.wrap_socket(self.sock,
                                                      server_side=True)
        self._file = self.sock.makefile('rwb', buffering=0)
        self.tls = True
        self.user = None
        self.greeted = False   # the client has to say EHLO again
        self._reset()

    def cmd_noop(self, argument):
        self.reply('250 2.0.0 OK')

    def cmd_rset(self, argument):
        self._reset()
        self.reply('250 2.0.0 OK')

    def cmd_vrfy(self, argument):
        self.reply('252 2.5.2 Cannot VRFY user')

    def cmd_quit(self, argument):
        self.reply('221 2.0.0 Bye')
        self.closed = True

    # authentication
    def _check_password(self, user: str, password: str):
        if self.mock.users.get(user) == password and password is not None:
            self.user = user
            self.reply('235 2.7.0 Authentication successful')
        else:
            self.reply('535 5.7.8 Authentication credentials invalid')

    def _challenge(self, text: str = '') -> Optional[bytes]:
        self.reply('334 ' + base64.b64encode(text.encode()).decode())
        line = self.readline()
        if line is None or line == b'*':
            return None
        return base64.b64decode(line)

    def cmd_auth(self, argument):
        mechanism, _, initial = argument.partition(' ')
        mechanism = mechanism.upper()
        if mechanism not in self.mock.auth_mechanisms:
            self.reply('504 5.5.4 Unrecognized authentication type')
            return
        if self.user:
            self.reply('503 5.5.1 Already authenticated')
            return
        if mechanism == 'LOGIN':
            user = base64.b64decode(initial) if initial else \
                self._challenge('Username:')
            password = self._challenge('Password:') if user is not None \
                else None
            if user is None or password is None:
                self.reply('501 5.7.0 Authentication cancelled')
                return
            self._check_password(user.decode(), password.decode())
            return
        data = base64.b64decode(initial) if initial else self._challenge()
        if data is None:
            self.reply('501 5.7.0 Authentication cancelled')
            return
        if mechanism == 'PLAIN':
            parts = data.split(b'\0')
            if len(parts) != 3:
                self.reply('501 5.5.2 Malformed PLAIN response')
                return
            self._check_password(parts[1].decode(), parts[2].decode())
            return
        # XOAUTH2:      user=<user>\x01auth=Bearer <token>\x01\x01
        # OAUTHBEARER:  n,a=<user>,\x01auth=Bearer <token>\x01\x01
        fields = {}
        for part in data.decode().replace('n,a=', 'user=', 1).split(
                '\x01'):
            key, _, value = part.partition('=')
            fields[key.split(',')[0]] = value.split(',')[0] if \
                key == 'user' or key.startswith('n') else value
        user = fields.get('user')
        token = fields.get('auth', '')[len('Bearer '):] \
            if fields.get('auth', '').startswith('Bearer ') else None
        if user is not None and token and self.mock.tokens.get(user) == token:
            self.user = user
            self.reply('235 2.7.0 Authentication successful')
        else:
            # RFC 7628: JSON error, the client has to answer with an empty
            # line before the final failure
            error = base64.b64encode(
                b'{"status":"401","schemes":"Bearer","scope":"mail"}')
            self.reply('334 ' + error.decode())
            self.readline()
            self.reply('535 5.7.8 Authentication credentials invalid')

    # mail transaction
    def _address(self, argument: str, keyword: str) -> Optional[str]:
        head, _, rest = argument.partition(':')
        if head.strip().upper() != keyword or not rest.strip():
            return None
        rest = rest.strip()
        if rest.startswith('<'):
            end = rest.find('>')
            return rest[1:end] if end > 0 else None
        return rest.split()[0]

    def cmd_mail(self, argument):
        if not self.greeted:
            self.reply('503 5.5.1 Say EHLO first')
            return
        if self.mock.require_auth and not self.user:
            self.reply('530 5.7.0 Authentication required')
            return
        sender = self._address(argument, 'FROM')
        if sender is None:
            self.reply('501 5.1.7 Syntax: MAIL FROM:<address>')
            return
        for option in argument.upper().split()[1:]:
            if option.startswith('SIZE=') and option[5:].isdigit() and \
                    int(option[5:]) > self.mock.max_size:
                self.reply('552 5.3.4 Message size exceeds limit')
                return
        self.sender = sender
        self.recipients = []
        self.reply('250 2.1.0 OK')

    def cmd_rcpt(self, argument):
        if self.sender is None:
            self.reply('503 5.5.1 Need MAIL before RCPT')
            return
        recipient = self._address(argument, 'TO')
        if recipient is None:
            self.reply('501 5.1.3 Syntax: RCPT TO:<address>')
            return
        self.recipients.append(recipient)
        self.reply('250 2.1.5 OK')

    def cmd_data(self, argument):
        if self.sender is None or not self.recipients:
            self.reply('503 5.5.1 Need MAIL and RCPT before DATA')
            return
        self.reply('354 End data with <CR><LF>.<CR><LF>')
        lines = []
        size = 0
        while True:
            line = self.readline()
            if line is None:
                return
            if line == b'.':
                break
            if line.startswith(b'..'):
                line = line[1:]
            lines.append(line)
            size += len(line) + 2
        if size > self.mock.max_size:
            self.reply('552 5.3.4 Message size exceeds limit')
        else:
            self.mock.messages.append(SentMessage(
                self.sender, list(self.recipients),
                CRLF.join(lines) + CRLF, self.user))
            self.reply('250 2.0.0 OK queued')
        self._reset()
