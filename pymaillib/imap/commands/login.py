# -*- coding: utf-8 -*-
"""
    Imap4 Login Command
    ~~~~~~~~~~~~~~~~
    Executes IMAP LOGIN or AUTHENTICATE command to authorize user at imap
    server

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import re
from typing import Callable, List, Optional

from . import ImapBaseCommand
from ...auth import oauthbearer_string, plain_string, xoauth2_string
from ...user import OAuth2Credentials
from ..exceptions import ImapAuthorizationException, ImapClientError,\
    ImapReferralsException

_MATCH_URL_RE = re.compile(r'\[REFERRAL\s(?P<url>.*)\]\s(?P<message>.*)')

LOGIN = 'LOGIN'
PLAIN = 'PLAIN'
XOAUTH2 = 'XOAUTH2'
OAUTHBEARER = 'OAUTHBEARER'


def choose_mechanism(auth_data, requested: Optional[str] = None) -> str:
    """LOGIN, PLAIN, XOAUTH2 or OAUTHBEARER for the credentials"""
    requested = (requested or '').strip().upper()
    if isinstance(auth_data, OAuth2Credentials):
        if requested in ('', XOAUTH2):
            return XOAUTH2
        if requested == OAUTHBEARER:
            return OAUTHBEARER
        raise ImapAuthorizationException(
            'OAuth2Credentials can be used with XOAUTH2 or OAUTHBEARER, '
            'not with {}'.format(requested))
    if requested in ('', LOGIN):
        return LOGIN
    if requested == PLAIN:
        return PLAIN
    raise ImapAuthorizationException(
        'Mechanism {} needs OAuth2Credentials'.format(requested))


def initial_response(mechanism: str, auth_data, host: Optional[str] = None,
                     port: Optional[int] = None) -> bytes:
    """SASL initial response (not encoded)"""
    if mechanism == XOAUTH2:
        return xoauth2_string(auth_data.username, auth_data.token())
    if mechanism == OAUTHBEARER:
        return oauthbearer_string(auth_data.username, auth_data.token(),
                                  host, port)
    return plain_string(auth_data.username, str(auth_data.password))


class ImapLoginCommand(ImapBaseCommand):
    """Authorize user at imap server

    """

    _COMMAND = 'LOGIN'

    def __init__(self, auth_data, mechanism: Optional[str] = None,
                 host: Optional[str] = None, port: Optional[int] = None):
        self.auth_data = auth_data
        self.mechanism = choose_mechanism(auth_data, mechanism)
        self.host = host
        self.port = port

    def run(self, imap_obj):
        """
         imap_obj.login could not raise exception during auth if REFERRAL
         exist on server response.
         REFERRAL server response example:
          This server is down, try another one.
          1) OK [REFERRAL imap://testuser1@test.com;AUTH=PLAIN@64.186.18.200/]
          This server is down, try another one.
          1) NO [REFERRAL imap://testuser1@test.com;AUTH=PLAIN@64.186.18.200/]

          If wrong credentials were sent to server, Dovecot return:
               b'[AUTHENTICATIONFAILED] Authentication failed.'
          If wrong credentials were sent to server, Scalix return:
               b'LOGIN failure, user name or password rejected'
        :param imap_obj:
        :return:
        """
        capabilities = {str(c).upper() if not isinstance(c, bytes)
                        else c.decode().upper()
                        for c in getattr(imap_obj, 'capabilities', ())}
        if self.mechanism == LOGIN and 'LOGINDISABLED' in capabilities:
            raise ImapAuthorizationException(
                'The server disabled LOGIN on this connection: it wants an '
                'encrypted connection (secure=yes or starttls=yes)')
        if self.mechanism != LOGIN and \
                'AUTH=' + self.mechanism not in capabilities:
            raise ImapAuthorizationException(
                'The server does not offer AUTH={}'.format(self.mechanism))
        try:
            if self.mechanism == LOGIN:
                _, data = imap_obj.login(
                    self.auth_data.username,
                    str(self.auth_data.password)
                )
            else:
                _, data = imap_obj.authenticate(
                    self.mechanism, self._authobject())

            self.check_refferal(self.tagged_message(data))
            #  some servers can send updated CAPABILITY response
            #  as part of a successful authentication
            return self.untagged_value(imap_obj, 'CAPABILITY', b'').split(b' ')

        except ImapReferralsException as _:
            raise
        except ImapClientError as exception:
            self.check_refferal(exception.args[0])
            raise ImapAuthorizationException(exception)

    def _authobject(self) -> Callable[[bytes], bytes]:
        answers: List[bytes] = []

        def authobject(challenge: bytes) -> bytes:
            if not answers:
                answers.append(initial_response(
                    self.mechanism, self.auth_data, self.host, self.port))
                return answers[0]
            # the server explains the failure (JSON) and waits for an empty
            # line before it answers NO
            return b''
        return authobject

    def check_refferal(self, data):
        """Check if response message contains imap url

        Raises:
            - ImapReferralsException when returned data contains imap url
            it means that client must reestablish connection to the
            provided imap url

        :param data:
        :return:
        """

        if isinstance(data, (bytes, bytearray)):
            data = bytes(data).decode('utf-8', 'replace')
        elif not isinstance(data, str):
            data = str(data)
        match = _MATCH_URL_RE.match(data)
        if match:
            raise ImapReferralsException(match.group('url'),
                                         match.group('message'))
