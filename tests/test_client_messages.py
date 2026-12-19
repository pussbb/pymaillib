# -*- coding: utf-8 -*-
"""
    Message level tests of ImapClient (FETCH / STORE / SEARCH / APPEND ...)
    against the mock IMAP server.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
from datetime import datetime, timezone

from pymaillib.imap.entity.email_message import EmailMessage
from pymaillib.imap.entity.folder import ImapFolder
from pymaillib.imap.exceptions.base import ImapClientError, \
    ImapInvalidArgument, ImapRuntimeError
from pymaillib.imap.query.builders.fetch import FetchQueryBuilder
from pymaillib.imap.query.builders.search import SearchQueryBuilder
from pymaillib.imap.query.builders.store import StoreQueryBuilder
from tests.base import MockServerTestCase, make_message, MULTIPART

INBOX = ImapFolder(b'INBOX', b'/', {})


class MessagesTestCase(MockServerTestCase):

    def setUp(self):
        super().setUp()
        self.first = self.server.add_message(
            'INBOX', make_message('first', body='one\n'),
            date=datetime(2015, 12, 7, tzinfo=timezone.utc).timestamp())
        self.second = self.server.add_message(
            'INBOX', make_message('second é'.encode('utf-8').decode(
                'latin-1'), sender='Other <other@example.org>',
                body='two two\n'),
            flags=['\\Seen', '\\Flagged'],
            date=datetime(2016, 6, 1, tzinfo=timezone.utc).timestamp())
        self.multi = self.server.add_message('INBOX', MULTIPART,
                                             flags=['\\Answered'])
        self.imap = self.connect()

    def fetch(self, query):
        with self.imap as client:
            client.select_folder(INBOX)
            return list(client.fetch(query))


class FetchTest(MessagesTestCase):

    def test_fetch_all_macro_by_sequence(self):
        items = self.fetch(FetchQueryBuilder.all('1:*'))
        self.assertEqual([i['SEQ'] for i in items], [1, 2, 3])
        first = items[0]
        self.assertEqual(first['RFC822.SIZE'], len(self.first.raw))
        self.assertEqual(first['FLAGS'], [])
        self.assertEqual(items[1]['FLAGS'], ['\\Flagged', '\\Seen'])
        self.assertEqual(first['INTERNALDATE'].year, 2015)
        self.assertIsNotNone(first['ENVELOPE'])

    def test_fetch_by_uid(self):
        query = FetchQueryBuilder(uids='2:3').fetch_flags()
        items = self.fetch(query)
        self.assertEqual([i['UID'] for i in items], [2, 3])

    def test_fetch_single_and_list_of_ids(self):
        items = self.fetch(FetchQueryBuilder([1, 3]).fetch_flags())
        self.assertEqual([i['SEQ'] for i in items], [1, 3])

    def test_fetch_nothing(self):
        self.assertEqual(self.fetch(FetchQueryBuilder(uids='99')), [])

    def test_fetch_invalid_query(self):
        with self.imap as client:
            with self.assertRaises(ImapInvalidArgument):
                list(client.fetch('1:*'))

    def test_fetch_requires_a_message_set(self):
        with self.assertRaises(ImapRuntimeError):
            FetchQueryBuilder()
        with self.assertRaises(ImapRuntimeError):
            FetchQueryBuilder(1, uids=2)

    def test_envelope(self):
        item = self.fetch(FetchQueryBuilder(uids='1').fetch_envelope())[0]
        envelope = item['ENVELOPE']
        self.assertEqual(envelope.subject, 'first')
        self.assertTrue(envelope.message_id.endswith('@example.com>'))
        self.assertEqual(envelope.date.year, 2015)
        sender = envelope.from_[0]
        self.assertEqual(sender.name, 'Sender')
        self.assertEqual(sender.mailbox, 'sender')
        self.assertEqual(sender.host, 'example.com')
        self.assertEqual(sender.addr_spec, 'sender@example.com')
        self.assertEqual(envelope.to[0].addr_spec, 'rcpt@example.com')

    def test_envelope_multiple_recipients(self):
        item = self.fetch(FetchQueryBuilder(uids='3').fetch_envelope())[0]
        to = item['ENVELOPE'].to
        self.assertEqual([a.addr_spec for a in to],
                         ['b@example.com', 'c@example.com'])
        self.assertEqual(to[1].name, 'C')

    def test_envelope_encoded_subject(self):
        raw = make_message('=?utf-8?B?0L/RgNC40LLQtdGC?= =?utf-8?Q?_world?=')
        self.server.add_message('INBOX', raw)
        item = self.fetch(FetchQueryBuilder(uids='4').fetch_envelope())[0]
        self.assertEqual(item['ENVELOPE'].subject, 'привет world')

    def test_envelope_quote_in_subject(self):
        self.server.add_message('INBOX', make_message('say "hi" \\ there'))
        item = self.fetch(FetchQueryBuilder(uids='4').fetch_envelope())[0]
        self.assertEqual(item['ENVELOPE'].subject, 'say \\"hi\\" \\\\ there')

    def test_internal_date(self):
        item = self.fetch(FetchQueryBuilder(uids='2')
                          .fetch_internal_date())[0]
        self.assertEqual(item['INTERNALDATE'],
                         datetime(2016, 6, 1, tzinfo=timezone.utc))

    def test_bodystructure_simple(self):
        item = self.fetch(FetchQueryBuilder(uids='1')
                          .fetch_body_structure())[0]
        parts = list(item['BODYSTRUCTURE'])
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].content_part, 'text/plain')
        self.assertEqual(parts[0].encoding, '7bit')
        self.assertFalse(item['BODYSTRUCTURE'].is_multipart())

    def test_bodystructure_multipart(self):
        item = self.fetch(FetchQueryBuilder(uids='3')
                          .fetch_body_structure())[0]
        structure = item['BODYSTRUCTURE']
        self.assertTrue(structure.is_multipart())
        parts = {p.mime_id: p for p in structure}
        self.assertEqual(parts['0'].content_part, 'multipart/mixed')
        self.assertEqual(parts['1'].content_part, 'multipart/alternative')
        self.assertEqual(parts['1.1'].content_part, 'text/plain')
        self.assertEqual(parts['1.1'].charset, 'utf-8')
        self.assertEqual(parts['1.2'].content_part, 'text/html')
        self.assertEqual(parts['2'].content_part, 'application/octet-stream')
        self.assertEqual(parts['2'].filename, 'a.bin')
        self.assertEqual(parts['2'].encoding, 'base64')
        self.assertIs(structure.find_by_mime_id('2'), parts['2'])
        self.assertIsNone(structure.find_by_mime_id('9'))

    def test_body_parts(self):
        query = FetchQueryBuilder(uids='3')
        query.fetch_body_peek('1.1').fetch_body_peek('1.2')
        query.fetch_body_peek('2')
        item = self.fetch(query)[0]
        self.assertEqual(item['BODY']['1.1'], b'plain part')
        self.assertEqual(item['BODY']['1.2'], b'<b>html part</b>')
        self.assertEqual(item['BODY'][2], b'AAECAwQF')
        self.assertEqual(item.get_fetched_part(2), b'AAECAwQF')
        self.assertEqual(item.get_fetched_part('1.1'), b'plain part')

    def test_body_partial(self):
        item = self.fetch(FetchQueryBuilder(uids='1')
                          .fetch_body_peek('', 10, 0))[0]
        self.assertEqual(item.get_fetched_part(0).as_bytes()[:4], b'From')

    def test_header(self):
        item = self.fetch(FetchQueryBuilder(uids='1').fetch_header())[0]
        self.assertEqual(item['HEADER']['Subject'], 'first')
        self.assertEqual(item.header_item('Subject'), 'first')

    def test_header_fields(self):
        query = FetchQueryBuilder(uids='1')
        query.fetch_header_item('Subject').fetch_header_item('From')
        item = self.fetch(query)[0]
        self.assertEqual(item['HEADER']['Subject'], 'first')
        self.assertEqual(item['HEADER']['From'], 'Sender <sender@example.com>')
        self.assertIsNone(item['HEADER']['To'])

    def test_rfc822(self):
        item = self.fetch(FetchQueryBuilder(uids='3').fetch_rfc822())[0]
        message = item['RFC822']
        self.assertIsInstance(message, EmailMessage)
        self.assertEqual(message['Subject'], 'multipart')
        self.assertEqual(item.email_message['Subject'], 'multipart')
        self.assertEqual(len(list(message.iter_attachments())), 1)

    def test_rfc822_header_and_size(self):
        query = FetchQueryBuilder(uids='3').fetch_rfc822_header()
        query.fetch_rfc822_size()
        item = self.fetch(query)[0]
        self.assertEqual(item['HEADER']['Subject'], 'multipart')
        self.assertEqual(item['RFC822.SIZE'], len(self.multi.raw))

    def test_rfc822_marks_message_as_seen(self):
        self.fetch(FetchQueryBuilder(uids='1').fetch_rfc822())
        self.assertIn('\\Seen', self.first.flags)

    def test_peek_does_not_mark_message_as_seen(self):
        self.fetch(FetchQueryBuilder(uids='1').fetch_body_peek('1'))
        self.assertNotIn('\\Seen', self.first.flags)

    def test_fetched_item_attribute_access(self):
        item = self.fetch(FetchQueryBuilder(uids='1').fetch_flags()
                          .fetch_rfc822_size())[0]
        self.assertEqual(item.uid, 1)
        self.assertEqual(item.rfc822_size, len(self.first.raw))
        self.assertIsNone(item.nothing)
        self.assertIn('UID', repr(item))

    def test_get_fetched_mime_part(self):
        query = FetchQueryBuilder(uids='3').fetch_body_structure()
        query.fetch_body_peek('2')
        item = self.fetch(query)[0]
        info, data = item.get_fetched_mime_part(2)
        self.assertEqual(info.filename, 'a.bin')
        self.assertEqual(data, b'AAECAwQF')
        with self.assertRaises(ImapRuntimeError):
            item.get_fetched_mime_part(7)

    def test_get_fetched_mime_part_needs_bodystructure(self):
        item = self.fetch(FetchQueryBuilder(uids='3').fetch_body_peek('2'))[0]
        with self.assertRaises(ImapRuntimeError):
            item.get_fetched_mime_part(2)

    def test_large_literal(self):
        body = ('x' * 99 + '\n') * 5000
        self.server.add_message('INBOX', make_message('big', body=body))
        item = self.fetch(FetchQueryBuilder(uids='4').fetch_body_peek('1'))[0]
        self.assertEqual(len(item['BODY'][1]), len(body.replace('\n', '\r\n')))

    def test_literal_with_protocol_characters(self):
        body = '") * (BODY[1] {5}\n'
        self.server.add_message('INBOX', make_message('tricky', body=body))
        item = self.fetch(FetchQueryBuilder(uids='4').fetch_body_peek('1'))[0]
        self.assertEqual(item['BODY'][1], body.replace('\n', '\r\n').encode())

    def test_many_messages(self):
        for index in range(300):
            self.server.add_message('INBOX', make_message('m%d' % index))
        items = self.fetch(FetchQueryBuilder.all('1:*'))
        self.assertEqual(len(items), 303)
        self.assertEqual(items[-1]['ENVELOPE'].subject, 'm299')


class StoreTest(MessagesTestCase):

    def store(self, query):
        with self.imap as client:
            client.select_folder(INBOX)
            return list(client.store(query))

    def test_add_flags(self):
        query = StoreQueryBuilder(1)
        query.add('\\Seen', '\\Flagged')
        result = self.store(query)
        self.assertEqual(len(result), 1)
        self.assertEqual(self.first.flags, {'\\Seen', '\\Flagged'})
        self.assertEqual(set(result[0]['FLAGS']), {'\\Seen', '\\Flagged'})

    def test_remove_flags(self):
        query = StoreQueryBuilder(2)
        query.remove('\\Flagged')
        self.store(query)
        self.assertEqual(self.second.flags, {'\\Seen'})

    def test_replace_flags(self):
        query = StoreQueryBuilder(2)
        query.replace('\\Draft')
        self.store(query)
        self.assertEqual(self.second.flags, {'\\Draft'})

    def test_store_range(self):
        query = StoreQueryBuilder('1:3')
        query.add('\\Deleted')
        result = self.store(query)
        self.assertEqual(len(result), 3)

    def test_store_by_uid(self):
        query = StoreQueryBuilder(uids='3')
        query.add('\\Seen')
        result = self.store(query)
        self.assertEqual(result[0]['UID'], 3)
        self.assertIn('\\Seen', self.multi.flags)

    def test_store_silent(self):
        query = StoreQueryBuilder(1)
        query.silent = True
        query.add('\\Seen')
        self.assertEqual(self.store(query), [])
        self.assertIn('\\Seen', self.first.flags)

    def test_store_invalid_query(self):
        with self.imap as client:
            client.select_folder(INBOX)
            with self.assertRaises(ImapInvalidArgument):
                client.store('1')

    def test_store_in_examine_mode_fails(self):
        with self.imap as client:
            client.folder_stats(INBOX)  # EXAMINE (read only)
            query = StoreQueryBuilder(1)
            query.add('\\Seen')
            with self.assertRaises(ImapClientError):
                list(client.store(query))


class SearchTest(MessagesTestCase):

    def search(self, query):
        with self.imap as client:
            client.select_folder(INBOX)
            return list(client.search(query))

    def test_all(self):
        self.assertEqual(self.search(SearchQueryBuilder().all()), [1, 2, 3])

    def test_seen_unseen(self):
        self.assertEqual(self.search(SearchQueryBuilder().seen()), [2])
        self.assertEqual(self.search(SearchQueryBuilder().unseen()), [1, 3])

    def test_flags(self):
        self.assertEqual(self.search(SearchQueryBuilder().flagged()), [2])
        self.assertEqual(self.search(SearchQueryBuilder().answered()), [3])
        self.assertEqual(self.search(SearchQueryBuilder().deleted()), [])
        self.assertEqual(self.search(SearchQueryBuilder().undeleted()),
                         [1, 2, 3])

    def test_subject_and_from(self):
        self.assertEqual(self.search(SearchQueryBuilder().subject('first')),
                         [1])
        self.assertEqual(self.search(SearchQueryBuilder().from_('other')), [2])
        self.assertEqual(self.search(SearchQueryBuilder().to('b@example')),
                         [3])

    def test_body_and_text(self):
        self.assertEqual(self.search(SearchQueryBuilder().body('two two')),
                         [2])
        self.assertEqual(self.search(SearchQueryBuilder().text('multipart')),
                         [3])

    def test_header(self):
        self.assertEqual(
            self.search(SearchQueryBuilder().header('Message-ID', 'multi@')),
            [3])

    def test_dates(self):
        self.assertEqual(self.search(SearchQueryBuilder().before('01-Jan-2016')),
                         [1])
        self.assertEqual(self.search(SearchQueryBuilder().on('01-Jun-2016')),
                         [2])
        self.assertEqual(self.search(SearchQueryBuilder().sent_on('08-Dec-2015')),
                         [3])

    def test_size(self):
        self.assertEqual(self.search(SearchQueryBuilder().larger(500)), [3])
        self.assertEqual(self.search(SearchQueryBuilder().smaller(200)),
                         [1, 2])

    def test_not_and_or(self):
        self.assertEqual(self.search(SearchQueryBuilder().not_('SEEN')),
                         [1, 3])
        self.assertEqual(
            self.search(SearchQueryBuilder().or_('SUBJECT first',
                                                 'SUBJECT multipart')),
            [1, 3])

    def test_combined(self):
        query = SearchQueryBuilder().unseen().subject('multi')
        self.assertEqual(self.search(query), [3])

    def test_sequence_set_and_uid(self):
        self.assertEqual(self.search(SearchQueryBuilder(uids='2:3')), [2, 3])
        self.assertEqual(self.search(SearchQueryBuilder('1,3')), [1, 3])

    def test_no_results(self):
        self.assertEqual(self.search(SearchQueryBuilder().subject('zzz')), [])

    def test_search_invalid_query(self):
        with self.imap as client:
            client.select_folder(INBOX)
            with self.assertRaises(ImapInvalidArgument):
                client.search('ALL')


class AppendTest(MessagesTestCase):

    def message(self, subject='appended'):
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = 'me@example.com'
        msg['To'] = 'you@example.com'
        msg.set_content('hello\nworld\n')
        return msg

    def test_append_returns_uid(self):
        folder = ImapFolder(b'INBOX', b'/', {})
        with self.imap as client:
            msg = client.append_message(self.message(), folder)
        self.assertEqual(msg.uid, 4)
        stored = self.server.mailbox('INBOX').messages[-1]
        self.assertIn(b'Subject: appended', stored.raw)
        self.assertIn(b'hello\r\nworld', stored.raw)

    def test_append_with_flags(self):
        with self.imap as client:
            client.append_message(self.message(), INBOX,
                                  ['\\Seen', '\\Draft'])
        self.assertEqual(self.server.mailbox('INBOX').messages[-1].flags,
                         {'\\Seen', '\\Draft'})

    def test_append_creates_missing_folder(self):
        folder = ImapFolder(b'Brand New', b'/', {})
        with self.imap as client:
            msg = client.append_message(self.message(), folder)
        self.assertEqual(msg.uid, 1)
        self.assertEqual(len(self.server.mailbox('Brand New').messages), 1)

    def test_append_unicode_message(self):
        msg = self.message('Ayons asperges pour le déjeuner')
        msg.set_content('Cela ressemble à un excellent recipie déjeuner.')
        with self.imap as client:
            client.select_folder(INBOX)
            client.append_message(msg, INBOX)
            item = list(client.fetch(FetchQueryBuilder(uids='4')
                                     .fetch_envelope()))[0]
        self.assertEqual(item['ENVELOPE'].subject,
                         'Ayons asperges pour le déjeuner')

    def test_append_only_accepts_email_messages(self):
        with self.imap as client:
            with self.assertRaises(ImapInvalidArgument):
                client.append_message(b'raw', INBOX)

    def test_update_message_replaces_old_one(self):
        with self.imap as client:
            client.select_folder(INBOX)
            msg = client.append_message(self.message(), INBOX)
            old_uid = msg.uid
            msg.replace_header('Subject', 'changed')
            client.update_message(msg, INBOX)
        self.assertNotEqual(msg.uid, old_uid)
        uids = [m.uid for m in self.server.mailbox('INBOX').messages]
        self.assertNotIn(old_uid, uids)
        self.assertIn(msg.uid, uids)

    def test_update_message_without_uid(self):
        with self.imap as client:
            with self.assertRaises(ImapRuntimeError):
                client.update_message(self.message(), INBOX)

    def test_delete_message(self):
        with self.imap as client:
            client.select_folder(INBOX)
            msg = client.append_message(self.message(), INBOX)
            self.assertEqual(len(self.server.mailbox('INBOX').messages), 4)
            client.delete_message(msg)
        self.assertEqual(len(self.server.mailbox('INBOX').messages), 3)
        self.assertIsNone(msg.uid)
