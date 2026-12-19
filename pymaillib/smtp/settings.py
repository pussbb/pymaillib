# -*- coding: utf-8 -*-
"""
    SMTP settings
    ~~~~~~~~~~~~~

    ================ ======================================================
    host, port       server. Default port: 465 for SSL, 587 for STARTTLS,
                     25 without encryption
    secure           yes - encrypt the connection
    secure_type      ``SSL`` (TLS from the first byte) or ``STARTTLS``.
                     Default for ``secure = yes``: SSL on port 465,
                     STARTTLS on any other port
    timeout          seconds, default 10
    username,        login. Default: the credentials of the mailbox
    password
    local_hostname   name used in EHLO
    auth             OAUTHBEARER instead of XOAUTH2 for OAuth2Credentials
    cafile, capath,  TLS options, see :mod:`pymaillib.imap.tls`
    certfile,
    keyfile, verify
    ================ ======================================================

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
from typing import Any, Mapping, Optional

SMTP_DEFAULTS: dict = {
    'host': '',
    'port': None,
    'secure': False,
    'secure_type': None,
    'timeout': 10,
    'username': None,
    'password': None,
    'local_hostname': None,
    'auth': None,
    'keyfile': None,
    'certfile': None,
    'cafile': None,
    'capath': None,
    'verify': True,
}

SSL = 'SSL'
STARTTLS = 'STARTTLS'
_TRUE = {True, 'yes', 'true', '1', 'on', 'y'}


def _is_true(value: Any) -> bool:
    return value in _TRUE or str(value).strip().lower() in _TRUE


def secure_mode(settings: Mapping) -> Optional[str]:
    """None (plain), ``'SSL'`` or ``'STARTTLS'``"""
    kind = str(settings.get('secure_type') or '').strip().upper()
    if kind:
        if kind in ('SSL', 'TLS', 'SSL/TLS'):
            return SSL
        if kind in ('STARTTLS', 'TLS/STARTTLS'):
            return STARTTLS
        raise ValueError('Unknown secure_type {!r}, use SSL or '
                         'STARTTLS'.format(kind))
    if not _is_true(settings.get('secure')):
        return None
    port = settings.get('port')
    return SSL if port in (None, '', 465, '465') else STARTTLS


def smtp_port(settings: Mapping) -> int:
    port = settings.get('port')
    if port not in (None, ''):
        return int(port)
    return {SSL: 465, STARTTLS: 587}.get(secure_mode(settings) or '', 25)
