# -*- coding: utf-8 -*-
"""
    Lazy loaded messages (pymaillib.imap.entity.lazy / message)

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio

from pymaillib.imap.aio import AsyncImapClient
from pymaillib.imap.entity.email_message import EmailMessage
from pymaillib.imap.entity.folder import ImapFolder
from pymaillib.imap.entity.lazy import Unloaded, NotLoadedError, LazyField
from pymaillib.imap.entity.message import Attachment, ImapMessage
from pymaillib.imap.exceptions import ImapRuntimeError, ImapObjectNotFound
from pymaillib.imap.exceptions.base import ImapIllegalStateException
from tests.base import MockServerTestCase, make_message, MULTIPART

INBOX = ImapFolder(b'INBOX', b'/', {})
ARCHIVE = ImapFolder(b'Archive', b'/', {})

QUOTED_PRINTABLE = (
    b'From: Q <q@example.com>\nSubject: qp\nContent-Type: text/plain; '
    b'charset="iso-8859-1"\nContent-Transfer-Encoding: quoted-printable\n\n'
    b'caf=E9 =\nau lait\n')
HTML_ONLY = (
    b'From: h@example.com\nSubject: html\nContent-Type: text/html; '
    b'charset="utf-8"\n\n<p>only html</p>\n')


class LazyTestCase(MockServerTestCase):

    def setUp(self):
        super().setUp()
        self.server.add_message('INBOX', make_message('plain', body='hello\n'))
        self.server.add_message('INBOX', MULTIPART, flags=['\\Seen'])
        self.server.add_message('INBOX', QUOTED_PRINTABLE)
        self.server.add_message('INBOX', HTML_ONLY)
        self.server.add_message('Archive', make_message('archived'))
        self.client = self.connect()

    def commands_after(self, mark):
        return self.server.commands[mark:]


class MessageListingTest(LazyTestCase):

    def test_listing_has_the_cheap_data(self):
        with self.client as client:
            messages = client.messages(INBOX)
        self.assertEqual([m.uid for m in messages], [1, 2, 3, 4])
        first, second = messages[:2]
        self.assertIsInstance(first, ImapMessage)
        self.assertEqual(first.subject, 'plain')
        self.assertEqual(first.from_[0].addr_spec, 'sender@example.com')
        self.assertEqual(first.to[0].addr_spec, 'rcpt@example.com')
        self.assertEqual(first.message_id.strip('<>').split('@')[1],
                         'example.com')
        self.assertEqual(first.date.year, 2015)
        self.assertFalse(first.seen)
        self.assertTrue(second.seen)
        self.assertEqual(second.size, len(MULTIPART.replace(b'\n', b'\r\n')))
        self.assertEqual(second.internal_date.year, first.internal_date.year)
        self.assertIs(first.folder, INBOX)
        self.assertIn('plain', repr(first))

    def test_listing_is_one_fetch(self):
        with self.client as client:
            mark = len(self.server.commands)
            client.messages(INBOX)
        self.assertEqual(self.commands_after(mark), ['SELECT', 'UID'])

    def test_selected_folder_is_reused(self):
        with self.client as client:
            client.messages(INBOX)
            mark = len(self.server.commands)
            client.messages(INBOX, uids='2')
        self.assertEqual(self.commands_after(mark), ['UID'])

    def test_listing_by_uids_and_sequence(self):
        with self.client as client:
            self.assertEqual([m.uid for m in client.messages(INBOX, '2:3')],
                             [2, 3])
            self.assertEqual([m.uid for m in client.messages(
                INBOX, sequence='4')], [4])

    def test_empty_folder(self):
        self.server.mailbox('Empty')
        with self.client as client:
            self.assertEqual(client.messages(
                ImapFolder(b'Empty', b'/', {})), [])

    def test_listing_requires_context(self):
        with self.assertRaises(ImapIllegalStateException):
            self.client.messages(INBOX)


class UnloadedTest(LazyTestCase):

    def setUp(self):
        super().setUp()
        with self.client as client:
            self.message = client.messages(INBOX)[0]

    def test_not_loaded_fields_are_placeholders(self):
        for name in ('headers', 'structure', 'raw', 'text', 'html',
                     'attachments'):
            value = getattr(self.message, name)
            self.assertIsInstance(value, Unloaded, name)
            self.assertIs(value.entity, self.message)
            self.assertEqual(value.field.name, name)
            self.assertFalse(self.message.is_loaded(name))

    def test_placeholder_can_not_be_used_as_a_value(self):
        text = self.message.text
        for use in (lambda: bool(text), lambda: len(text), lambda: str(text),
                    lambda: list(text), lambda: text[0], lambda: text.strip(),
                    lambda: 'x' in text, lambda: int(text)):
            with self.assertRaises(NotLoadedError):
                use()

    def test_placeholder_repr_says_what_it_is(self):
        text = repr(self.message.text)
        self.assertIn('not loaded', text)
        self.assertIn('ImapMessage.text', text)

    def test_placeholder_error_tells_what_to_do(self):
        with self.assertRaises(NotLoadedError) as exp:
            str(self.message.text)
        self.assertIn('load', str(exp.exception))

    def test_not_loaded_error_is_a_runtime_error(self):
        self.assertTrue(issubclass(NotLoadedError, ImapRuntimeError))

    def test_lazy_fields_are_read_only(self):
        with self.assertRaises(AttributeError):
            self.message.text = 'x'

    def test_lazy_field_list(self):
        self.assertEqual(set(self.message.lazy_fields()),
                         {'headers', 'structure', 'raw', 'text', 'html',
                          'attachments'})

    def test_field_on_class_is_the_descriptor(self):
        self.assertIsInstance(ImapMessage.text, LazyField)

    def test_unknown_field(self):
        with self.assertRaises(AttributeError):
            self.message.lazy_field('nope')


class LoadTest(LazyTestCase):

    def setUp(self):
        super().setUp()
        with self.client as client:
            self.messages = client.messages(INBOX)
        self.plain, self.multi, self.qp, self.html_only = self.messages

    def load(self, *args):
        with self.client as client:
            return client.load(*args)

    def test_load_text(self):
        text = self.load(self.plain.text)
        self.assertEqual(text.strip(), 'hello')
        self.assertEqual(self.plain.text, text)  # now it is a value
        self.assertTrue(self.plain.is_loaded('text'))

    def test_load_returns_value_for_one_and_list_for_many(self):
        single = self.load(self.multi.text)
        many = self.load(self.multi.html, self.multi.headers)
        self.assertEqual(single, 'plain part')
        self.assertEqual(len(many), 2)
        self.assertEqual(many[0], '<b>html part</b>')
        self.assertEqual(many[1]['Subject'], 'multipart')

    def test_load_by_name(self):
        text, html = self.load(self.multi, 'text', 'html')
        self.assertEqual((text, html), ('plain part', '<b>html part</b>'))
        with self.assertRaises(ImapRuntimeError):
            self.load(self.multi)
        with self.assertRaises(AttributeError):
            self.load(self.multi, 'nope')

    def test_dependencies_are_loaded_first(self):
        self.assertFalse(self.multi.is_loaded('structure'))
        self.load(self.multi.text)
        self.assertTrue(self.multi.is_loaded('structure'))
        self.assertTrue(self.multi.structure.is_multipart())

    def test_only_what_was_asked_is_fetched(self):
        self.load(self.plain.headers)
        self.assertTrue(self.plain.is_loaded('headers'))
        for name in ('structure', 'text', 'html', 'raw', 'attachments'):
            self.assertFalse(self.plain.is_loaded(name), name)

    def test_headers(self):
        headers = self.load(self.plain.headers)
        self.assertEqual(headers['Subject'], 'plain')
        self.assertEqual(headers['To'], 'rcpt@example.com')

    def test_raw(self):
        raw = self.load(self.multi.raw)
        self.assertIsInstance(raw, EmailMessage)
        self.assertEqual(raw['Subject'], 'multipart')
        self.assertEqual(len(list(raw.iter_attachments())), 1)

    def test_structure(self):
        structure = self.load(self.multi.structure)
        self.assertEqual([p.mime_id for p in structure],
                         ['0', '1', '1.1', '1.2', '2'])

    def test_quoted_printable_and_charset(self):
        self.assertEqual(self.load(self.qp.text), 'café au lait\r\n')

    def test_html_only_message(self):
        text, html = self.load(self.html_only.text, self.html_only.html)
        self.assertIsNone(text)
        self.assertEqual(html.strip(), '<p>only html</p>')

    def test_single_part_message_has_no_attachments(self):
        self.assertEqual(self.load(self.plain.attachments), [])

    def test_unknown_charset_does_not_fail(self):
        raw = (b'Subject: x\nContent-Type: text/plain; charset="x-nope"\n\n'
               b'abc\n')
        self.server.add_message('INBOX', raw)
        with self.client as client:
            message = client.messages(INBOX, uids='5')[0]
            self.assertEqual(client.load(message.text).strip(), 'abc')

    def test_load_does_not_mark_messages_as_seen(self):
        self.load(self.plain.text, self.plain.raw, self.plain.headers)
        self.assertNotIn('\\Seen', self.server.mailbox('INBOX')
                         .messages[0].flags)

    def test_already_loaded_attribute_can_not_be_loaded_again(self):
        self.load(self.plain.text)
        with self.assertRaises(ImapRuntimeError):
            self.load(self.plain.text)

    def test_nothing_to_load(self):
        with self.assertRaises(ImapRuntimeError):
            self.load()

    def test_load_requires_context(self):
        with self.assertRaises(ImapIllegalStateException):
            self.client.load(self.plain.text)

    def test_deleted_message(self):
        self.server.mailbox('INBOX').messages.pop(0)
        with self.assertRaises(ImapObjectNotFound):
            self.load(self.plain.text)

    def test_load_is_batched(self):
        with self.client as client:
            client.select_folder(INBOX)
            mark = len(self.server.commands)
            values = client.load(*[m.headers for m in self.messages])
        self.assertEqual([v['Subject'] for v in values],
                         ['plain', 'multipart', 'qp', 'html'])
        self.assertEqual(self.commands_after(mark), ['UID'])  # one FETCH

    def test_dependency_rounds(self):
        with self.client as client:
            client.select_folder(INBOX)
            mark = len(self.server.commands)
            texts = client.load(*[m.text for m in self.messages])
        self.assertEqual(texts[1], 'plain part')
        # one FETCH for all structures, then the texts: messages which have
        # the text in a different part can not share a FETCH
        # (plain + qp: part 1, multipart: part 1.1)
        self.assertEqual(self.commands_after(mark), ['UID', 'UID', 'UID'])

    def test_messages_of_different_folders(self):
        with self.client as client:
            archived = client.messages(ARCHIVE)[0]
            text, archived_text = client.load(self.plain.text, archived.text)
        self.assertEqual(text.strip(), 'hello')
        self.assertEqual(archived_text.strip(), 'body text')
        self.assertEqual(self.client.selected_folder, 'Archive')

    def test_load_selects_the_folder_of_the_message(self):
        with self.client as client:
            client.select_folder(ARCHIVE)
            mark = len(self.server.commands)
            client.load(self.plain.text)
        self.assertEqual(self.commands_after(mark)[0], 'SELECT')
        self.assertEqual(self.client.selected_folder, 'INBOX')

    def test_selected_folder_tracking(self):
        with self.client as client:
            self.assertEqual(client.selected_folder, 'INBOX')  # from setUp
            client.un_select_folder()
            self.assertIsNone(client.selected_folder)
            client.select_folder(INBOX)
            self.assertEqual(client.selected_folder, 'INBOX')
            client.folder_stats(ARCHIVE)
            self.assertIsNone(client.selected_folder)
            client.select_folder(INBOX)
            client.un_select_folder()
            self.assertIsNone(client.selected_folder)
            client.select_folder(INBOX)
            client.imaplib('close')
            self.assertIsNone(client.selected_folder)


class AttachmentTest(LazyTestCase):

    def setUp(self):
        super().setUp()
        with self.client as client:
            self.message = client.messages(INBOX, uids='2')[0]
            self.attachments = client.load(self.message.attachments)

    def test_attachments_come_from_the_structure(self):
        self.assertEqual(len(self.attachments), 1)
        attachment = self.attachments[0]
        self.assertIsInstance(attachment, Attachment)
        self.assertEqual(attachment.filename, 'a.bin')
        self.assertEqual(attachment.content_type, 'application/octet-stream')
        self.assertEqual(attachment.mime_id, '2')
        self.assertEqual(attachment.encoding, 'base64')
        self.assertIs(attachment.message, self.message)
        self.assertIn('a.bin', repr(attachment))

    def test_content_is_not_loaded(self):
        content = self.attachments[0].content
        self.assertIsInstance(content, Unloaded)
        with self.assertRaises(NotLoadedError):
            len(content)

    def test_load_content(self):
        attachment = self.attachments[0]
        with self.client as client:
            mark = len(self.server.commands)
            content = client.load(attachment.content)
        self.assertEqual(content, bytes(range(6)))  # base64 is decoded
        self.assertEqual(attachment.content, content)
        # INBOX is selected already
        self.assertEqual(self.commands_after(mark), ['UID'])

    def test_content_of_several_attachments_with_text(self):
        with self.client as client:
            text, content = client.load(self.message.text,
                                        self.attachments[0].content)
        self.assertEqual(text, 'plain part')
        self.assertEqual(content, bytes(range(6)))

    def test_attachment_fields(self):
        self.assertEqual(self.attachments[0].lazy_fields(), ['content'])
        self.assertIs(self.attachments[0].lazy_target(), self.message)


class AsyncLazyTest(LazyTestCase):

    def run_async(self, coroutine):
        return asyncio.run(asyncio.wait_for(coroutine, 20))

    async def connect(self):
        client = await AsyncImapClient.connect(self.server.host,
                                               self.server.port, timeout=5)
        await client.login('user', 'secret')
        return client

    def test_messages_and_load(self):
        async def run():
            async with await self.connect() as client:
                messages = await client.messages(INBOX)
                self.assertEqual([m.subject for m in messages],
                                 ['plain', 'multipart', 'qp', 'html'])
                self.assertIsInstance(messages[1].text, Unloaded)
                text = await client.load(messages[1].text)
                self.assertEqual(text, 'plain part')
                self.assertEqual(messages[1].text, 'plain part')
                html, headers = await client.load(messages[1].html,
                                                  messages[1].headers)
                self.assertEqual(html, '<b>html part</b>')
                self.assertEqual(headers['Subject'], 'multipart')
        self.run_async(run())

    def test_attachments(self):
        async def run():
            async with await self.connect() as client:
                message = (await client.messages(INBOX, uids='2'))[0]
                attachments = await client.load(message.attachments)
                content = await client.load(attachments[0].content)
                self.assertEqual(content, bytes(range(6)))
        self.run_async(run())

    def test_load_is_batched_and_selects_folders(self):
        async def run():
            async with await self.connect() as client:
                inbox = await client.messages(INBOX)
                archived = await client.messages(ARCHIVE)
                mark = len(self.server.commands)
                values = await client.load(inbox[0].headers,
                                           inbox[1].headers,
                                           archived[0].headers)
                self.assertEqual([v['Subject'] for v in values],
                                 ['plain', 'multipart', 'archived'])
                self.assertEqual(self.commands_after(mark),
                                 ['SELECT', 'UID', 'SELECT', 'UID'])
        self.run_async(run())

    def test_load_by_name(self):
        async def run():
            async with await self.connect() as client:
                message = (await client.messages(INBOX, uids='3'))[0]
                text, = await client.load(message, 'text')
                self.assertEqual(text, 'café au lait\r\n')
        self.run_async(run())

    def test_deleted_message(self):
        async def run():
            async with await self.connect() as client:
                message = (await client.messages(INBOX, uids='1'))[0]
                self.server.mailbox('INBOX').messages.pop(0)
                with self.assertRaises(ImapObjectNotFound):
                    await client.load(message.text)
        self.run_async(run())

    def test_loading_concurrently(self):
        async def run():
            async with await self.connect() as client:
                messages = await client.messages(INBOX)
                texts = await asyncio.gather(*[client.load(m.text)
                                               for m in messages])
                self.assertEqual(texts[0].strip(), 'hello')
                self.assertEqual(texts[1], 'plain part')
                self.assertIsNone(texts[3])
        self.run_async(run())
