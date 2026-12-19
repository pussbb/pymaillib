# -*- coding: utf-8 -*-
"""
    Operations on messages: flags, delete, copy, move, sort, thread, paging,
    streaming, CONDSTORE, UIDVALIDITY (blocking and asyncio clients)

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import asyncio
import base64
import os
import unittest

from pymaillib.imap.aio import AsyncImapClient
from pymaillib.imap.entity.folder import ImapFolder
from pymaillib.imap.entity.message_ops import parse_copyuid, parse_uid_set
from pymaillib.imap.entity.streaming import TransferDecoder
from pymaillib.imap.exceptions import ImapRuntimeError, ImapUnsupportedCommand
from pymaillib.imap.exceptions.base import ImapUidValidityChanged, \
    ImapLiteralTooLarge, \
    ImapClientError
from pymaillib.imap.query.builders.search import SearchQueryBuilder
from tests.base import MockServerTestCase, make_message, MULTIPART

INBOX = ImapFolder(b'INBOX', b'/', {})
ARCHIVE = ImapFolder(b'Archive', b'/', {})

BIG = os.urandom(5000)
BIG_MESSAGE = (
    b'From: A <a@example.com>\nSubject: big\nMIME-Version: 1.0\n'
    b'Content-Type: multipart/mixed; boundary="XX"\n\n'
    b'--XX\nContent-Type: text/plain\n\nhi\n'
    b'--XX\nContent-Type: application/octet-stream; name="big.bin"\n'
    b'Content-Disposition: attachment; filename="big.bin"\n'
    b'Content-Transfer-Encoding: base64\n\n' +
    b'\n'.join(base64.encodebytes(BIG).split(b'\n')) + b'\n--XX--\n')


def threaded(subject, number, references=None):
    extra = 'Message-ID: <t{}@x>\n'.format(number)
    if references:
        extra += 'References: {}\n'.format(references)
    return ('From: a@example.com\nSubject: {}\nDate: Mon, {} Dec 2015 '
            '08:41:29 -0500\n{}\nbody\n'.format(
                subject, number, extra)).encode()


class OpsCase(MockServerTestCase):

    def setUp(self):
        super().setUp()
        self.server.add_message('INBOX', make_message('b second'))
        self.server.add_message('INBOX', make_message('a first'),
                                flags=['\\Seen'])
        self.server.add_message('INBOX', make_message('c third'))
        self.server.mailbox('Archive')
        self.server.mailbox('Sent')
        self.server.set_special_use('Sent', '\\Sent')

    def without(self, *names):
        self.server.capabilities = tuple(
            c for c in self.server.capabilities if c not in names)

    def uids(self, name):
        return [m.uid for m in self.server.mailbox(name).messages]


class ParsingTest(unittest.TestCase):

    def test_copyuid(self):
        self.assertEqual(parse_copyuid(b'[COPYUID 7 2:3,9 11:13]'),
                         (7, {2: 11, 3: 12, 9: 13}))
        self.assertEqual(parse_copyuid('nothing'), (None, {}))
        self.assertEqual(parse_copyuid(None), (None, {}))

    def test_uid_set(self):
        self.assertEqual(parse_uid_set('1,3:5'), [1, 3, 4, 5])


class FlagsTest(OpsCase):

    def test_add_remove_replace(self):
        with self.connect() as client:
            messages = client.messages(INBOX)
            first = messages[0]
            self.assertFalse(first.seen)
            client.add_flags(first, '\\Seen', '\\Flagged')
            self.assertTrue(first.seen)
            self.assertIn('\\Flagged', first.flags)
            client.remove_flags(messages, '\\Flagged')
            self.assertNotIn('\\Flagged', first.flags)
            client.replace_flags(messages[1:], '\\Answered')
            self.assertEqual(list(messages[1].flags), ['\\Answered'])
            self.assertFalse(messages[1].seen)
        self.assertEqual(self.server.mailbox('INBOX').messages[0].flags,
                         {'\\Seen'})

    def test_one_command_per_folder(self):
        with self.connect() as client:
            messages = client.messages(INBOX)
            mark = len(self.server.commands)
            client.add_flags(messages, '\\Seen')
        self.assertEqual(self.server.commands[mark:], ['UID'])

    def test_rejects_other_objects(self):
        with self.connect() as client:
            with self.assertRaises(ImapRuntimeError):
                client.add_flags([1, 2], '\\Seen')


class DeleteTest(OpsCase):

    def test_delete_expunges_only_given_messages(self):
        with self.connect() as client:
            messages = client.messages(INBOX)
            # an unrelated message is marked deleted too
            client.add_flags(messages[2], '\\Deleted')
            client.delete(messages[0])
        self.assertTrue(messages[0].expunged)
        self.assertFalse(messages[2].expunged)
        # UID EXPUNGE leaves the other message alone
        self.assertEqual(self.uids('INBOX'), [2, 3])

    def test_delete_without_expunge(self):
        with self.connect() as client:
            messages = client.messages(INBOX)
            client.delete(messages[0], expunge=False)
        self.assertEqual(self.uids('INBOX'), [1, 2, 3])
        self.assertIn('\\Deleted', self.server.mailbox('INBOX').messages[0]
                      .flags)

    def test_without_uidplus_all_deleted_are_removed(self):
        self.without('UIDPLUS')
        with self.connect() as client:
            messages = client.messages(INBOX)
            client.delete(messages[1])
        self.assertEqual(self.uids('INBOX'), [1, 3])

    def test_deleted_message_can_not_be_used(self):
        with self.connect() as client:
            message = client.messages(INBOX)[0]
            client.delete(message)
            with self.assertRaises(ImapRuntimeError):
                client.add_flags(message, '\\Seen')


class CopyMoveTest(OpsCase):

    def test_copy_returns_uid_mapping(self):
        with self.connect() as client:
            messages = client.messages(INBOX)
            mapping = client.copy(messages[:2], 'Archive')
        self.assertEqual(mapping, {1: 1, 2: 2})
        self.assertEqual(self.uids('INBOX'), [1, 2, 3])
        self.assertEqual(self.uids('Archive'), [1, 2])

    def test_copy_to_folder_object(self):
        with self.connect() as client:
            message = client.messages(INBOX)[0]
            client.copy(message, ARCHIVE)
        self.assertEqual(self.uids('Archive'), [1])

    def test_move_updates_the_message(self):
        with self.connect() as client:
            messages = client.messages(INBOX)
            client.move(messages[1], 'Archive')
            moved = messages[1]
            self.assertEqual(moved.folder.name, 'Archive')
            self.assertEqual(moved.uid, 1)
            self.assertFalse(moved.expunged)
            self.assertEqual(client.load(moved.headers)['Subject'], 'a first')
        self.assertEqual(self.uids('INBOX'), [1, 3])
        self.assertEqual(self.uids('Archive'), [1])

    def test_move_without_move_extension(self):
        self.without('MOVE')
        with self.connect() as client:
            messages = client.messages(INBOX)
            client.move(messages[:2], 'Archive')
            self.assertEqual([m.folder.name for m in messages[:2]],
                             ['Archive', 'Archive'])
        self.assertEqual(self.uids('INBOX'), [3])
        self.assertEqual(self.uids('Archive'), [1, 2])

    def test_move_to_missing_folder(self):
        with self.connect() as client:
            message = client.messages(INBOX)[0]
            with self.assertRaises(ImapClientError):
                client.move(message, ImapFolder(b'Nowhere', b'/', {}))
        self.assertEqual(self.uids('INBOX'), [1, 2, 3])

    def test_moved_message_is_loadable(self):
        with self.connect() as client:
            message = client.messages(INBOX)[0]
            client.move(message, 'Archive')
            self.assertEqual(client.load(message.headers).get('Subject'),
                             'b second')


class UidValidityTest(OpsCase):

    def test_stale_message_is_refused(self):
        with self.connect() as client:
            messages = client.messages(INBOX)
            # another folder gets selected, INBOX is rebuilt meanwhile
            client.select_folder(ARCHIVE)
            self.server.reset_mailbox('INBOX')
            self.server.add_message('INBOX', make_message('other mail'))
            with self.assertRaises(ImapUidValidityChanged):
                client.load(messages[0].text)
            with self.assertRaises(ImapUidValidityChanged):
                client.add_flags(messages[0], '\\Seen')
            with self.assertRaises(ImapUidValidityChanged):
                client.delete(messages[0])
        # the new message was not touched
        self.assertEqual(self.server.mailbox('INBOX').messages[0].flags, set())

    def test_fresh_listing_works(self):
        with self.connect() as client:
            client.messages(INBOX)
            self.server.reset_mailbox('INBOX')
            self.server.add_message('INBOX', make_message('other mail'))
            messages = client.messages(INBOX)
            self.assertEqual(client.load(messages[0].headers)['Subject'],
                             'other mail')

    def test_error_is_a_runtime_error(self):
        self.assertTrue(issubclass(ImapUidValidityChanged, ImapRuntimeError))


class SortThreadTest(OpsCase):

    def test_sort_by_subject(self):
        with self.connect() as client:
            client.select_folder(INBOX)
            self.assertEqual(client.sort(['SUBJECT']), [2, 1, 3])
            self.assertEqual(client.sort(['REVERSE', 'SUBJECT']), [3, 1, 2])
            query = SearchQueryBuilder().unseen()
            self.assertEqual(client.sort(['SUBJECT'], query), [1, 3])
            self.assertEqual(client.sort(['SUBJECT'], uid=False), [2, 1, 3])

    def test_sorted_messages(self):
        with self.connect() as client:
            messages = client.sorted_messages(INBOX, ['SUBJECT'])
        self.assertEqual([m.subject for m in messages],
                         ['a first', 'b second', 'c third'])

    def test_unsupported_sort(self):
        self.without('SORT')
        with self.connect() as client:
            client.select_folder(INBOX)
            with self.assertRaises(ImapUnsupportedCommand):
                client.sort(['DATE'])

    def test_threads(self):
        for name, number, refs in (('topic', 1, None), ('Re: topic', 2, '<t1@x>'),
                                   ('other', 3, None),
                                   ('Re: Re: topic', 4, '<t1@x> <t2@x>')):
            self.server.add_message('Archive', threaded(name, number, refs))
        with self.connect() as client:
            client.select_folder(ARCHIVE)
            self.assertEqual(client.thread('REFERENCES'), [[1, 2, 4], [3]])
            self.assertEqual(client.thread('ORDEREDSUBJECT'),
                             [[1, 2, 4], [3]])
            tree = client.threads(ARCHIVE)
            self.assertEqual([[m.uid for m in branch] for branch in tree],
                             [[1, 2, 4], [3]])

    def test_empty_thread(self):
        with self.connect() as client:
            client.select_folder(ARCHIVE)
            self.assertEqual(client.thread(), [])


class PagingTest(OpsCase):

    def test_pages(self):
        for i in range(7):
            self.server.add_message('Archive', make_message('m%d' % i))
        with self.connect() as client:
            mark = len(self.server.commands)
            got = [m.uid for m in client.iter_messages(ARCHIVE, page_size=3)]
            self.assertEqual(got, list(range(1, 8)))
            # SELECT, SEARCH and 3 FETCH pages
            self.assertEqual(self.server.commands[mark:].count('UID'), 4)
            newest = [m.uid for m in client.iter_messages(
                ARCHIVE, page_size=4, reverse=True)]
            self.assertEqual(newest, list(range(7, 0, -1)))

    def test_query(self):
        with self.connect() as client:
            seen = list(client.iter_messages(
                INBOX, query=SearchQueryBuilder().seen()))
        self.assertEqual([m.uid for m in seen], [2])


class SpecialUseTest(OpsCase):

    def test_special_folder(self):
        with self.connect() as client:
            sent = client.special_folder('\\Sent')
            self.assertEqual(sent.name, 'Sent')
            self.assertEqual(sent.special_use, '\\Sent')
            self.assertEqual(client.special_folder('\\sent').name, 'Sent')
            self.assertIsNone(client.special_folder('\\Trash'))
            inbox = client.folder_by_name('INBOX')
            self.assertIsNone(inbox.special_use)


class CondstoreTest(OpsCase):

    def test_modseq_in_listing(self):
        with self.connect() as client:
            messages = client.messages(INBOX)
            self.assertTrue(all(m.modseq for m in messages))
            self.assertEqual(client.selected_highest_modseq,
                             max(m.modseq for m in messages))

    def test_changes(self):
        with self.connect() as client:
            messages, mark = client.changes(INBOX, 0)
            self.assertEqual(len(messages), 3)
            self.assertEqual(client.changes(INBOX, mark), ([], mark))
            client.add_flags(messages[0], '\\Flagged')
            changed, newer = client.changes(INBOX, mark)
            self.assertEqual([m.uid for m in changed], [1])
            self.assertGreater(newer, mark)
            self.server.add_message('INBOX', make_message('new one'))
            added, _ = client.changes(INBOX, newer)
            self.assertEqual([m.uid for m in added], [4])

    def test_without_condstore(self):
        self.without('CONDSTORE')
        with self.connect() as client:
            messages = client.messages(INBOX)
            self.assertEqual(len(messages), 3)
            self.assertTrue(all(m.modseq is None for m in messages))
            with self.assertRaises(ImapUnsupportedCommand):
                client.changes(INBOX, 1)


class StreamingTest(OpsCase):

    def setUp(self):
        super().setUp()
        self.server.add_message('Archive', BIG_MESSAGE)

    def attachment(self, client):
        message = client.messages(ARCHIVE)[0]
        client.load(message, 'attachments')
        return message.attachments[0]

    def test_stream_matches_content(self):
        with self.connect() as client:
            attachment = self.attachment(client)
            self.assertEqual(attachment.filename, 'big.bin')
            expected = client.load(attachment.content)
            self.assertEqual(expected, BIG)
            for chunk_size in (1, 7, 64, 1000, 10 ** 6):
                chunks = list(client.stream(attachment, chunk_size))
                self.assertEqual(b''.join(chunks), BIG, chunk_size)

    def test_chunks_are_small(self):
        with self.connect() as client:
            attachment = self.attachment(client)
            mark = len(self.server.commands)
            chunks = list(client.stream(attachment.content, 400))
            self.assertGreater(len(chunks), 5)
            self.assertLessEqual(max(map(len, chunks)), 400)
            self.assertEqual(self.server.commands[mark:].count('UID'),
                             len(chunks))
            self.assertEqual(b''.join(chunks), BIG)

    def test_stream_does_not_set_seen(self):
        with self.connect() as client:
            attachment = self.attachment(client)
            b''.join(client.stream(attachment, 500))
        self.assertNotIn('\\Seen',
                         self.server.mailbox('Archive').messages[0].flags)

    def test_not_an_attachment(self):
        with self.connect() as client:
            with self.assertRaises(ImapRuntimeError):
                list(client.stream(object()))


class TransferDecoderTest(unittest.TestCase):

    def feed(self, encoding, data, size):
        decoder = TransferDecoder(encoding)
        out = b''
        for start in range(0, len(data), size):
            out += decoder.feed(data[start:start + size])
        return out + decoder.finish()

    def test_base64_any_chunking(self):
        encoded = base64.encodebytes(BIG)
        for size in (1, 2, 3, 5, 76, 77, 4096):
            self.assertEqual(self.feed('base64', encoded, size), BIG, size)

    def test_base64_without_padding_and_noise(self):
        self.assertEqual(self.feed('base64', b'YWJj\r\nZGU', 3), b'abcde')
        self.assertEqual(self.feed('BASE64', b'', 3), b'')

    def test_quoted_printable_any_chunking(self):
        data = b'caf=E9 soft =\nbreak\nsecond line=3D\n'
        want = b'caf\xe9 soft break\nsecond line=\n'
        for size in (1, 2, 3, 5, 100):
            self.assertEqual(self.feed('quoted-printable', data, size), want)

    def test_passthrough(self):
        for encoding in ('7bit', '8bit', 'binary', None):
            self.assertEqual(self.feed(encoding, b'abc\xffdef', 2),
                             b'abc\xffdef')

    def test_uuencode(self):
        import binascii
        body = b'begin 644 x\n' + binascii.b2a_uu(b'hello world') + \
            b'end\n'
        self.assertEqual(self.feed('x-uuencode', body, 4), b'hello world')


class AsyncOpsTest(OpsCase):

    def run_async(self, coroutine):
        return asyncio.run(coroutine)

    async def client(self):
        client = await AsyncImapClient.connect(self.server.host,
                                               self.server.port)
        await client.login(self.USER, self.PASSWORD)
        return client

    def test_flags_and_delete(self):
        async def scenario():
            async with await self.client() as client:
                messages = await client.messages(INBOX)
                await client.add_flags(messages[0], '\\Seen')
                self.assertTrue(messages[0].seen)
                await client.remove_flags(messages[0], '\\Seen')
                self.assertFalse(messages[0].seen)
                await client.replace_flags(messages[1], '\\Flagged')
                self.assertEqual(list(messages[1].flags), ['\\Flagged'])
                await client.delete(messages[2])
                self.assertTrue(messages[2].expunged)
        self.run_async(scenario())
        self.assertEqual(self.uids('INBOX'), [1, 2])

    def test_copy_and_move(self):
        async def scenario():
            async with await self.client() as client:
                messages = await client.messages(INBOX)
                mapping = await client.copy(messages[0], 'Archive')
                self.assertEqual(mapping, {1: 1})
                await client.move(messages[1:], ARCHIVE)
                self.assertEqual([m.folder.name for m in messages[1:]],
                                 ['Archive', 'Archive'])
                self.assertEqual([m.uid for m in messages[1:]], [2, 3])
                text = await client.load(messages[2].headers)
                self.assertEqual(text['Subject'], 'c third')
        self.run_async(scenario())
        self.assertEqual(self.uids('INBOX'), [1])
        self.assertEqual(self.uids('Archive'), [1, 2, 3])

    def test_move_without_extension(self):
        self.without('MOVE')

        async def scenario():
            async with await self.client() as client:
                messages = await client.messages(INBOX)
                await client.move(messages[0], 'Archive')
                self.assertEqual(messages[0].folder.name, 'Archive')
        self.run_async(scenario())
        self.assertEqual(self.uids('INBOX'), [2, 3])

    def test_uidvalidity(self):
        async def scenario():
            async with await self.client() as client:
                messages = await client.messages(INBOX)
                await client.select(ARCHIVE)
                self.server.reset_mailbox('INBOX')
                self.server.add_message('INBOX', make_message('x'))
                with self.assertRaises(ImapUidValidityChanged):
                    await client.load(messages[0].text)
                with self.assertRaises(ImapUidValidityChanged):
                    await client.move(messages[0], 'Archive')
        self.run_async(scenario())
        self.assertEqual(self.uids('Archive'), [])

    def test_sort_thread_and_paging(self):
        for name, number, refs in (('topic', 1, None), ('Re: topic', 2, '<t1@x>'),
                                   ('other', 3, None)):
            self.server.add_message('Archive', threaded(name, number, refs))

        async def scenario():
            async with await self.client() as client:
                await client.select(INBOX)
                self.assertEqual(await client.sort(['SUBJECT']), [2, 1, 3])
                ordered = await client.sorted_messages(INBOX, ['SUBJECT'])
                self.assertEqual([m.subject for m in ordered],
                                 ['a first', 'b second', 'c third'])
                await client.select(ARCHIVE)
                self.assertEqual(await client.thread(), [[1, 2], [3]])
                tree = await client.threads(ARCHIVE)
                self.assertEqual([[m.uid for m in b] for b in tree],
                                 [[1, 2], [3]])
                paged = [m.uid async for m in
                         client.iter_messages(ARCHIVE, page_size=2)]
                self.assertEqual(paged, [1, 2, 3])
                backwards = [m.uid async for m in client.iter_messages(
                    ARCHIVE, page_size=2, reverse=True)]
                self.assertEqual(backwards, [3, 2, 1])
        self.run_async(scenario())

    def test_special_folder_and_changes(self):
        async def scenario():
            async with await self.client() as client:
                sent = await client.special_folder('\\Sent')
                self.assertEqual(sent.name, 'Sent')
                self.assertIsNone(await client.special_folder('\\Trash'))
                messages, mark = await client.changes(INBOX, 0)
                self.assertEqual(len(messages), 3)
                await client.add_flags(messages[1], '\\Flagged')
                changed, _ = await client.changes(INBOX, mark)
                self.assertEqual([m.uid for m in changed], [2])
        self.run_async(scenario())

    def test_stream(self):
        self.server.add_message('Archive', BIG_MESSAGE)

        async def scenario():
            async with await self.client() as client:
                message = (await client.messages(ARCHIVE))[0]
                await client.load(message, 'attachments')
                attachment = message.attachments[0]
                chunks = [c async for c in client.stream(attachment, 333)]
                self.assertEqual(b''.join(chunks), BIG)
                self.assertGreater(len(chunks), 10)
                content = await client.load(attachment.content)
                self.assertEqual(content, BIG)
        self.run_async(scenario())


if __name__ == '__main__':
    unittest.main()


class LiteralLimitTest(OpsCase):

    def huge(self, session, tag, args):
        # the server claims a 3 GB literal and never sends it
        return b'* 1 FETCH (BODY[] {3000000000}\r\n'

    def test_blocking_client(self):
        self.server.hooks['UID'] = self.huge
        with self.connect() as client:
            with self.assertRaises(ImapLiteralTooLarge):
                client.load(client.messages(INBOX)[0].text)

    def test_limit_is_a_setting(self):
        self.settings['max_literal_size'] = 100
        with self.connect() as client:
            self.assertEqual(client.max_literal_size, 100)
            message = client.messages(INBOX)[0]
            with self.assertRaises(ImapLiteralTooLarge):
                client.load(message.raw)  # the message is bigger than 100
        self.settings['max_literal_size'] = 10 ** 6
        with self.connect() as client:
            message = client.messages(INBOX)[0]
            self.assertEqual(client.load(message.headers)['Subject'],
                             'b second')

    def test_async_client(self):
        self.server.hooks['UID'] = self.huge

        async def scenario():
            client = await AsyncImapClient.connect(self.server.host,
                                                   self.server.port)
            async with client:
                await client.login(self.USER, self.PASSWORD)
                await client.select(INBOX)
                with self.assertRaises(ImapLiteralTooLarge):
                    await client.messages(INBOX)
        asyncio.run(scenario())

    def test_async_limit_can_be_changed(self):
        async def scenario():
            client = await AsyncImapClient.connect(self.server.host,
                                                   self.server.port)
            async with client:
                await client.login(self.USER, self.PASSWORD)
                client.max_literal_size = 10
                await client.select(INBOX)
                with self.assertRaises(ImapLiteralTooLarge):
                    await client.load(
                        (await client.messages(INBOX))[0].raw)
        asyncio.run(scenario())
