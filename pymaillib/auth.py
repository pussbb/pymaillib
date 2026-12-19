# -*- coding: utf-8 -*-
"""
    SASL initial responses
    ~~~~~~~~~~~~~~~~~~~~~~
    Strings (before base64) for AUTHENTICATE of IMAP and AUTH of SMTP.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
from typing import Optional


def plain_string(username: str, password: str, authzid: str = '') -> bytes:
    """PLAIN (RFC 4616)"""
    return '{}\0{}\0{}'.format(authzid, username, password).encode('utf-8')


def xoauth2_string(username: str, access_token: str) -> bytes:
    """XOAUTH2 (Google, Microsoft)"""
    return 'user={}\x01auth=Bearer {}\x01\x01'.format(
        username, access_token).encode('utf-8')


def oauthbearer_string(username: str, access_token: str,
                       host: Optional[str] = None,
                       port: Optional[int] = None) -> bytes:
    """OAUTHBEARER (RFC 7628)"""
    # "=" and "," in the user name are escaped (RFC 5801)
    user = username.replace('=', '=3D').replace(',', '=2C')
    fields = ''
    if host:
        fields += 'host={}\x01'.format(host)
    if port:
        fields += 'port={}\x01'.format(port)
    return 'n,a={},\x01{}auth=Bearer {}\x01\x01'.format(
        user, fields, access_token).encode('utf-8')
