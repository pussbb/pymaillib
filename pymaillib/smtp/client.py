# -*- coding: utf-8 -*-
"""
    SMTP client
    ~~~~~~~~~~~
    ::

        settings = {'host': 'smtp.example.com', 'secure': True}
        with SmtpClient(settings, UserCredentials('me', 'secret')) as smtp:
            smtp.send(message)       # email.message.EmailMessage, bytes or str

    The connection is opened by the ``with`` block (or by :meth:`connect`).
    Certificates are verified, see :mod:`pymaillib.smtp.settings`.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import base64
import smtplib
import ssl
from typing import Dict, Iterable, Mapping, Optional, Tuple, Union

from ..imap.tls import build_ssl_context
from ..user import OAuth2Credentials, UserCredentials
from .exceptions import SmtpAuthenticationError, SmtpConnectionError, \
    SmtpError, SmtpRecipientsRefused, SmtpSenderRefused, SmtpUnsupported
from .message import prepare_message
from .settings import SSL, STARTTLS, SMTP_DEFAULTS, secure_mode, smtp_port


class SmtpClient(object):
    """Blocking SMTP client on top of :mod:`smtplib`"""

    def __init__(self, settings: Mapping,
                 credentials: Union[UserCredentials, OAuth2Credentials,
                                    None] = None):
        """
        :param credentials: UserCredentials (AUTH PLAIN/LOGIN), or
            OAuth2Credentials (XOAUTH2, or OAUTHBEARER if the setting
            ``auth`` says so)
        """
        self.settings: Dict = {**SMTP_DEFAULTS, **dict(settings)}
        self._oauth = credentials if isinstance(credentials,
                                                OAuth2Credentials) else None
        username = self.settings.get('username') or (
            credentials.username if credentials else None)
        password = self.settings.get('password') or (
            credentials.password if credentials and not self._oauth
            else None)
        self._credentials = (username, password) if username and password \
            else None
        self._smtp: Optional[smtplib.SMTP] = None

    # -- connection --------------------------------------------------------
    @property
    def host(self) -> str:
        return self.settings['host']

    @property
    def port(self) -> int:
        return smtp_port(self.settings)

    @property
    def secure(self) -> Optional[str]:
        """``None``, ``'SSL'`` or ``'STARTTLS'``"""
        return secure_mode(self.settings)

    @property
    def opened(self) -> bool:
        return self._smtp is not None and self._smtp.sock is not None

    @property
    def capabilities(self) -> Dict[str, str]:
        """Extensions of the server (EHLO): ``{'size': '1000', 'auth': ...}``"""
        return dict(self._smtp.esmtp_features) if self._smtp else {}

    def supports(self, extension: str) -> bool:
        return extension.lower() in self.capabilities

    def connect(self) -> 'SmtpClient':
        """Connects, upgrades to TLS when configured and logs in. Called by
        ``with``."""
        if self.opened:
            return self
        if not self.host:
            raise SmtpError('SMTP host is not set')
        timeout = float(self.settings.get('timeout') or 10)
        mode = self.secure
        local = self.settings.get('local_hostname')
        smtp: Optional[smtplib.SMTP] = None
        try:
            context = build_ssl_context(self.settings) if mode else None
            if mode == SSL:
                smtp = smtplib.SMTP_SSL(self.host, self.port, local or '',
                                        context=context, timeout=timeout)
            else:
                smtp = smtplib.SMTP(self.host, self.port, local or '',
                                    timeout=timeout)
            smtp.ehlo()
            if mode == STARTTLS:
                if not smtp.has_extn('starttls'):
                    raise SmtpUnsupported('The server does not offer '
                                          'STARTTLS')
                smtp.starttls(context=context)
                smtp.ehlo()
            self._smtp = smtp
            if self._oauth is not None:
                token = self._oauth.token()
                if str(self.settings.get('auth') or '').upper() == \
                        'OAUTHBEARER':
                    self.authenticate_oauthbearer(self._oauth.username, token)
                else:
                    self.authenticate_xoauth2(self._oauth.username, token)
            elif self._credentials:
                self.login(*self._credentials)
        except (smtplib.SMTPException, OSError, ssl.SSLError) as exp:
            if smtp is not None:
                try:
                    smtp.close()
                except Exception:  # pylint: disable=broad-except
                    pass
            self._smtp = None
            raise self._translate(exp) from exp
        except BaseException:
            self._smtp = None
            if smtp is not None:
                smtp.close()
            raise
        return self

    def close(self):
        """QUIT and close, does not fail if the server is gone"""
        smtp, self._smtp = self._smtp, None
        if smtp is None:
            return
        try:
            smtp.quit()
        except (smtplib.SMTPException, OSError):
            smtp.close()

    def __enter__(self) -> 'SmtpClient':
        return self.connect()

    def __exit__(self, *exc):
        self.close()
        return False

    # -- commands ----------------------------------------------------------
    def login(self, username: str, password: str):
        """AUTH with the best mechanism both sides know"""
        smtp = self._connected()
        try:
            smtp.login(username, password)
        except (smtplib.SMTPException, OSError) as exp:
            raise self._translate(exp) from exp

    def authenticate_xoauth2(self, username: str, access_token: str):
        """AUTH XOAUTH2 (Gmail, Outlook)"""
        from ..auth import xoauth2_string
        self._authenticate('XOAUTH2', xoauth2_string(username, access_token))

    def authenticate_oauthbearer(self, username: str, access_token: str,
                                 host: Optional[str] = None,
                                 port: Optional[int] = None):
        """AUTH OAUTHBEARER (RFC 7628)"""
        from ..auth import oauthbearer_string
        self._authenticate('OAUTHBEARER', oauthbearer_string(
            username, access_token, host or self.host, port or self.port))

    def _authenticate(self, mechanism: str, initial: bytes):
        smtp = self._connected()
        if mechanism not in smtp.esmtp_features.get('auth', '').upper().split():
            raise SmtpUnsupported('The server does not offer AUTH '
                                  + mechanism)
        try:
            code, reply = smtp.docmd('AUTH', '{} {}'.format(
                mechanism, base64.b64encode(initial).decode()))
            if code == 334:
                # the server sent an error as JSON: an empty answer ends it
                code, reply = smtp.docmd('')
            if code != 235:
                raise SmtpAuthenticationError(reply.decode('utf-8',
                                                           'replace'), code)
        except (smtplib.SMTPException, OSError) as exp:
            raise self._translate(exp) from exp

    def noop(self):
        try:
            return self._connected().noop()
        except (smtplib.SMTPException, OSError) as exp:
            raise self._translate(exp) from exp

    def send(self, message, sender: Optional[str] = None,
             recipients: Optional[Iterable[str]] = None
             ) -> Dict[str, Tuple[int, str]]:
        """Sends the message.

        :param message: ``email.message.Message``, bytes or str
        :param sender: envelope sender, default: ``Sender`` or ``From``
        :param recipients: envelope recipients, default: ``To``, ``Cc``,
            ``Bcc`` (the ``Bcc`` header is not sent)
        :return: ``{address: (code, message)}`` of recipients which were
            refused while the others got the message
        :raises SmtpRecipientsRefused: nobody got the message
        """
        smtp = self._connected()
        sender, to, data = prepare_message(message, sender, recipients)
        options = ['BODY=8BITMIME'] if smtp.has_extn('8bitmime') and any(
            byte > 127 for byte in data) else []
        try:
            refused = smtp.sendmail(sender, to, data, mail_options=options)
        except smtplib.SMTPRecipientsRefused as exp:
            raise SmtpRecipientsRefused(
                {a: (c, _text(m)) for a, (c, m) in exp.recipients.items()}
            ) from exp
        except (smtplib.SMTPException, OSError) as exp:
            raise self._translate(exp) from exp
        return {a: (c, _text(m)) for a, (c, m) in refused.items()}

    # -- helpers -----------------------------------------------------------
    def _connected(self) -> smtplib.SMTP:
        if not self.opened or self._smtp is None:
            raise SmtpConnectionError('Not connected: use "with" or '
                                      'connect()')
        return self._smtp

    @staticmethod
    def _translate(exp: BaseException) -> SmtpError:
        if isinstance(exp, SmtpError):
            return exp
        if isinstance(exp, smtplib.SMTPAuthenticationError):
            return SmtpAuthenticationError(_text(exp.smtp_error), exp.smtp_code)
        if isinstance(exp, smtplib.SMTPNotSupportedError):
            return SmtpUnsupported(str(exp))
        if isinstance(exp, smtplib.SMTPSenderRefused):
            return SmtpSenderRefused(_text(exp.smtp_error), exp.smtp_code)
        if isinstance(exp, smtplib.SMTPResponseException):
            return SmtpError(_text(exp.smtp_error), exp.smtp_code)
        return SmtpConnectionError('{}: {}'.format(type(exp).__name__, exp))


def _text(value) -> str:
    return value.decode('utf-8', 'replace') if isinstance(value, bytes) \
        else str(value)
