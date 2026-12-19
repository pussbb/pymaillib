# -*- coding: utf-8 -*-
"""
    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import inspect
import unittest

from pymaillib.imap.commands import ImapBaseCommand
from pymaillib.imap.exceptions import rfc5530, base, RFC5530
from pymaillib.imap.exceptions.base import ImapClientException, \
    ImapClientError, ImapRuntimeError, ImapReferralsException, \
    ImapInvalidArgument, ImapAuthorizationException


class ExceptionsTest(unittest.TestCase):

    def test_every_rfc5530_class_is_registered(self):
        classes = {cls for _, cls in inspect.getmembers(rfc5530,
                                                        inspect.isclass)
                   if cls.__module__ == rfc5530.__name__}
        self.assertEqual(classes, set(RFC5530.values()))

    def test_rfc5530_errors_are_client_errors(self):
        # except ImapClientError catches every error response, authorization
        # problems have their own base class
        for code, cls in RFC5530.items():
            if issubclass(cls, ImapAuthorizationException):
                continue
            self.assertTrue(issubclass(cls, ImapClientError), code)

    def test_codes_are_upper_case_rfc_names(self):
        for code, cls in RFC5530.items():
            self.assertEqual(code, code.upper())
            self.assertTrue(issubclass(cls, ImapClientException))

    def test_check_response_maps_every_code(self):
        command = ImapBaseCommand()
        for code, cls in RFC5530.items():
            with self.assertRaises(cls, msg=code):
                command.check_response(
                    'NO', ['NO [{}] text'.format(code),
                           '[{}] text'.format(code).encode()])

    def test_check_response_ok_returns_data(self):
        self.assertEqual(ImapBaseCommand().check_response('OK', [b'x']),
                         [b'x'])

    def test_check_response_unknown_code_uses_default(self):
        with self.assertRaises(ImapClientError):
            ImapBaseCommand().check_response('NO', [b'[WHATEVER] x'])
        with self.assertRaises(ImapClientError):
            ImapBaseCommand().check_response('BAD', [None])

    def test_command_name_must_be_set(self):
        with self.assertRaises(AssertionError):
            ImapBaseCommand().name

    def test_run_is_abstract(self):
        with self.assertRaises(NotImplementedError):
            ImapBaseCommand().run(None)

    def test_referral(self):
        exp = ImapReferralsException('imap://x', 'msg')
        self.assertEqual(exp.imap_url, 'imap://x')
        self.assertEqual(exp.message, 'msg')
        self.assertIsInstance(exp, ImapAuthorizationException)

    def test_invalid_argument(self):
        exp = ImapInvalidArgument('query', 5)
        self.assertIn('query', str(exp))
        self.assertIn('5', str(exp))
        self.assertIsInstance(exp, ImapRuntimeError)
        self.assertIsInstance(exp, RuntimeError)

    def test_imaplib_uses_pymaillib_exceptions(self):
        import imaplib
        self.assertIs(imaplib.IMAP4.error, base.ImapClientError)
        self.assertIs(imaplib.IMAP4.abort, base.ImapClientAbort)
        self.assertIs(imaplib.IMAP4.readonly, base.ImapClientReadOnlyError)
