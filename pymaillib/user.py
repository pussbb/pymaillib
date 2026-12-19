# -*- coding: utf-8 -*-
"""
    Mail User
    ~~~~~~~~~~~~~~~~
    Mail User contains classes for user related information

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import collections
from typing import Callable, NamedTuple, Union


UserCredentials = collections.namedtuple(
    'UserCredentials',
    ['username', 'password']
)

UserInfo = collections.namedtuple(
    'UserInfo',
    ['auth_id', 'display_name', 'mail_address', 'global_id']
)


class OAuth2Credentials(NamedTuple):
    """User name and OAuth 2.0 access token (Gmail, Outlook ...) for
    ``AUTHENTICATE XOAUTH2``. ``access_token`` may be a function which
    returns a fresh token: it is called every time the client has to log
    in, so a reconnect after the token expired gets a new one::

        OAuth2Credentials('me@gmail.com', lambda: refresh()['access_token'])
    """
    username: str
    access_token: Union[str, Callable[[], str]]

    def token(self) -> str:
        """The access token"""
        value = self.access_token
        return value() if callable(value) else value

    @property
    def password(self) -> str:
        """The token, so that code which only knows UserCredentials works"""
        return self.token()
