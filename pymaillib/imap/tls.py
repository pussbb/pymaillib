# -*- coding: utf-8 -*-
"""
    TLS settings
    ~~~~~~~~~~~~
    Builds the :class:`ssl.SSLContext` used for secure IMAP connections.

    The server certificate and its host name are verified by default. Options
    (keys of the ``[imap]`` config section / settings dict):

    * ``cafile`` / ``capath`` - trust these CA certificates instead of (not in
      addition to) the system ones. Useful for a private CA or a self signed
      server certificate.
    * ``keyfile`` / ``certfile`` - client certificate.
    * ``verify`` - set to false to switch the verification off
      (**insecure**, anybody on the network can read the mailbox).
    * ``ssl_context`` - ready made context, all other options are ignored.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import ssl
from typing import Optional


def build_ssl_context(settings: dict) -> ssl.SSLContext:
    """Creates SSL context for the settings

    :param settings: dict with the options described in the module doc
    :return: ssl.SSLContext
    """
    context = settings.get('ssl_context')
    if context is not None:
        return context

    context = ssl.create_default_context(
        cafile=settings.get('cafile') or None,
        capath=settings.get('capath') or None,
    )
    if not _is_true(settings.get('verify', True)):
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if settings.get('certfile') or settings.get('keyfile'):
        context.load_cert_chain(settings.get('certfile') or
                                settings.get('keyfile'),
                                settings.get('keyfile') or None)
    return context


def _is_true(value: Optional[object]) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ('0', 'no', 'false', 'off', '')
    return bool(value)
