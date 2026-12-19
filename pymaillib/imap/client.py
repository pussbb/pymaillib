# -*- coding: utf-8 -*-
"""
    Imap4
    ~~~~~~~~~~~~~~~~
    Imap4 helper client library

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import inspect
import itertools
import ssl
import time
import warnings
from datetime import datetime
from threading import Lock, current_thread
from traceback import print_exception

from typing import Iterable, Iterator, Any, Dict, List, Optional, Set

from .utils import is_iterable
from .query.builders.search import SearchQueryBuilder
from .query.builders.store import StoreQueryBuilder
from .query.builders.fetch import FetchQueryBuilder
from .commands.message import AppendMessageCommand, UpdateMessageCommand, \
    DeleteMessageCommand
from .commands.store import ImapStoreCommand
from .commands.search import ImapSearchCommand
from .commands.message_ops import ImapCopyCommand, ImapMoveCommand, \
    ImapExpungeCommand, ImapSortCommand, ImapThreadCommand
from .commands.fetch import ImapFetchCommand
from .commands.folder import *
from .commands.folders import ImapFolderListCommand
from .commands.id import ImapIDCommand
from .commands.login import ImapLoginCommand
from .commands.namespace import Namespace
from .commands.scalix_id import ImaXScalixIDCommand
from .commands.unselect import ImapUnSelectFolderCommand
from .commands.wrapper import ImapLibWrapper
from .constants import IDLE_RENEW, DEFAULT_RECONNECT, DEFAULT_RECONNECT_DELAY, \
    debug_level, IMAP4_PORT, IMAP4_SSL_PORT, \
    DEFAULT_MAX_LITERAL_SIZE, IMAP4REV1_CAPABILITY_KEYS, IMAP4_COMMANDS, \
    FLAG_DELETED
from .entity.folder import ImapFolder
from .entity.server import Namespaces, ImapNamespace
from .entity.email_message import EmailMessage
from .entity.lazy import load_sync
from .entity.message import ImapMessage, Attachment
from .entity.message_ops import as_messages, group_by_folder, apply_flags, \
    flag_list, moved, attachment_of, map_tree
from .entity.streaming import TransferDecoder

from .exceptions.base import ImapClientError, ImapObjectNotFound, \
    ImapIllegalStateException, ImapUidValidityChanged, \
    ImapUnsupportedCommand, ImapInvalidArgument, ImapConnectionLost, \
    ImapClientAbort, ImapByeByeException
from .tls import build_ssl_context, is_true
from .imap4 import IMAP4SSL, IMAP4, IMAP4Stream
from ..user import UserCredentials


#: Errors which mean that the connection does not work any more
LOST_CONNECTION = (ImapClientAbort, ImapByeByeException, OSError, EOFError)


class ImapClient(object):
    """Helper class to work with IMAP

    """
    _initialized = False

    def __init__(self, settings: dict, auth_data: UserCredentials):
        """Create new instance of imap client class. Automatically connect to
        the server, authorize user and get some details about the server

        :param settings: ProxyConfig
        :param auth_data: UserCredentials
        :return:
        """
        self._initialized = True
        self.__opened = False
        self.__lock = Lock()
        self.capabilities: Set[str] = set()
        self.last_untagged_responses: dict = {}
        self._count = 0
        self.__settings = settings
        self.__server_info = None
        self.__imap_obj = None
        self.__auth_data = auth_data
        self._selected = None
        self._reselect: Optional[ImapFolder] = None
        self._selected_stats: dict = {}
        self._lost = False
        self._init_connection()

    def _init_connection(self):
        self.__imap_obj = self.__init_imap_obj()
        self.__imap_obj.max_literal_size = self.max_literal_size
        self.__opened = True
        if self.starttls and not self.secure:
            self.__start_tls(self.__imap_obj)
        self._update_capabilities(
            ImapLoginCommand(self.__auth_data, self.__settings.get('auth'),
                             self.host, self.port).run(self.__imap_obj)
        )
        self._update_capabilities(self.__imap_obj.capabilities)
        self._update_server_info(self.__imap_obj)

    def __enter__(self):
        if not self.__lock.locked():
            self.__lock.acquire()

        self._count += 1

        if debug_level() > 5:
            print('Lock acquired ', current_thread().name,
                  datetime.now().isoformat())
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_tb:
            print_exception(exc_type, exc_val, exc_tb)

        self._count -= 1
        if not self._count:
            self.__lock.release()
        if debug_level() > 5:
            print('Lock released ', current_thread().name,
                  datetime.now().isoformat())
        return False

    def __getattr__(self, item) -> IMAP4:
        # private names must never be proxied: looking up self.__imap_obj
        # before it is set would end in infinite recursion
        if item.startswith('_'):
            raise AttributeError(item)
        if getattr(self.__imap_obj, item):
            def wrapper(*args, **kwargs):
                return self.imaplib(item, *args, **kwargs)
            return wrapper  # type: ignore[return-value]
        raise AttributeError(item)

    def __repr__(self):
        return """Imap connection host: {host} port: {port} secure: {secure}.
        {capabilities}""".format(host=self.host, port=self.port,
                                 secure=self.secure,
                                 capabilities=self.__server_info)

    def _simple_command(self, command: ImapBaseCommand) -> Any:
        """Generic function to execute Imap commands

        Raises:
            - ImapUnsupportedCommand if server does not support command
            - ImapRuntimeError if caller tries to execute command without
                acquiring context
            - ImapRuntimeError if connection to the server was closed and any
                requests will fail.

        :param command: object instanceof ImapBaseCommand
        :return:
        """

        if not self.__lock.locked():
            raise ImapIllegalStateException('Working outside context')
        if not self.supports(command.name):
            raise ImapUnsupportedCommand(command)

        attempts = self.reconnect_attempts
        if self._lost and attempts:
            # an earlier command found the connection dead: a command which
            # changes something must not be sent into the void, it goes to the
            # new connection
            self._reconnect(attempts)
        try:
            return self.__run(command, bool(attempts))
        except LOST_CONNECTION:
            self._lost = True
            if not (command.idempotent and attempts):
                raise
        self._reconnect(attempts)
        try:
            return self.__run(command, bool(attempts))
        except LOST_CONNECTION:
            self._lost = True
            raise

    def __run(self, command: ImapBaseCommand, prime: bool) -> Any:
        imap_obj = self.__imap_obj
        assert imap_obj is not None
        result = command.run(imap_obj)
        if prime and inspect.isgenerator(result):
            # commands are generators: nothing is sent until the first item
            # is asked for. Do it here, where a lost connection is noticed
            # (and a read only command can be repeated)
            try:
                result = itertools.chain((next(result),), result)
            except StopIteration:
                result = iter(())
        self.last_untagged_responses = imap_obj.untagged_responses

        if self.last_untagged_responses and debug_level() > 5:
            warnings.warn('Data left {}'.format(self.last_untagged_responses),
                          RuntimeWarning)
        return result

    @property
    def reconnect_attempts(self) -> int:
        """How many times a lost connection is restored, setting
        ``reconnect`` (default 1, 0 - never)"""
        value = self.__settings.get('reconnect')
        try:
            return max(0, int(DEFAULT_RECONNECT if value in (None, '')
                              else value))
        except (TypeError, ValueError):
            return 0

    def _reconnect(self, attempts: int):
        """New connection: login, the folder is selected again. Raises
        ImapConnectionLost if it fails ``attempts`` times"""
        delay = self.__settings.get('reconnect_delay')
        delay = float(DEFAULT_RECONNECT_DELAY if delay in (None, '')
                      else delay)
        folder, last = self._reselect, None
        for number in range(attempts):
            if number and delay:
                time.sleep(delay * 2 ** (number - 1))
            old, self.__imap_obj = self.__imap_obj, None
            if old is not None:
                try:
                    old.shutdown()
                except Exception:  # pylint: disable=broad-except
                    pass
            try:
                self._selected = None
                self._init_connection()
                self._lost = False
                if folder is not None:
                    self.select_folder(folder)
                return
            except LOST_CONNECTION + (ImapRuntimeError,) as exp:
                last = exp
                self._lost = True
        raise ImapConnectionLost('Could not restore the connection to {}: '
                                 '{}'.format(self.host, last)) from last

    def supports(self, command_name: str):
        """Checks if IMAP server support IMAP command or not. All supported
        IMAP commands by the server in :attr:capabilities

        :param command_name: IMAP command name ignore letter case
        :return: True if IMAP command is supported be IMAP server otherwise
            False
        """
        return command_name.upper() in self.capabilities

    def close(self):
        """Close current connection to the IMAP server

        :return:
        """
        if not self.__opened:
            return
        self.__opened = False
        if self.__imap_obj:
            self.__imap_obj.shutdown()

    def __del__(self):
        # ImapClient called with invalid arguments should raise TypeError
        # but ImapClient.__del__ should not complain
        if not getattr(self, '_initialized', False):
            return
        try:
            self.close()
        except Exception as excp:
            warnings.warn(str(excp), RuntimeWarning)

    @property
    def opened(self):
        """Indicates if connection to the IMAP is alive

        :return: True if connection established and alive otherwise False
        """
        return self.__opened

    def _update_capabilities(self, capabilities: list):
        """Updates list of available command at IMAP server

        :param capabilities: None or list with IMAP commands
        :return: None
        """

        if not capabilities:
            return
        self.capabilities |= set(capabilities)
        # THREAD=REFERENCES also means THREAD
        self.capabilities |= {name.partition('=')[0]
                              for name in self.capabilities
                              if isinstance(name, str)}
        if IMAP4REV1_CAPABILITY_KEYS & self.capabilities:
            self.capabilities = self.capabilities | IMAP4_COMMANDS
        if 'X-SCALIX-1' in self.capabilities:
            self.capabilities.add('X-SCALIX-ID')

    def _update_server_info(self, imap_obj):
        """Executes :class:ImapIDCommand to identify client library and
        get server info. This function must be executed once per session.
        Please reuse it if it's really necessary.

        :param imap_obj: object
        :return:
        """
        if not self.supports(ImapIDCommand._COMMAND):
            # ID is an extension (RFC 2971), not every server has it
            return
        try:
            self.__server_info = ImapIDCommand().run(imap_obj)
        except ImapClientError as exp:
            warnings.warn('Could not get server info: {}'.format(exp),
                          RuntimeWarning)

    @property
    def server_info(self):
        """Returns server related information

        :return: ServerInfo
        """
        return self.__server_info

    @property
    def host(self):
        """Returns host used for connection to the IMAP server

        :return: string
        """
        return self.__settings.get('host')

    @property
    def secure(self):
        """Flag which describes what type of connection was used - simple
        socket connection or secured socket connection (SSL)

        :return: boolean
        """
        return self.__settings.get('secure')

    @property
    def port(self):
        """Returns port number for connection

        :return: int
        """
        return self.__settings.get('port')

    @property
    def keyfile(self):
        """Optional attribute for a secured connection type.
        PEM formatted file that contains your private key

        :return: str
        """
        return self.__settings.get('keyfile')

    @property
    def certfile(self):
        """Optional attribute for a secured connection type.
        PEM formatted certificate chain file

        :return: str
        """
        return self.__settings.get('certfile')

    @property
    def timeout(self):
        """Socket timeout

        :return:
        """
        return self.__settings.get('timeout', 60)

    def __init_imap_obj(self) -> Any:
        """Creates new IMAP4 object

        :return: IMAP4
        """
        if not self.host:
            raise ImapInvalidArgument('host', self.host)
        if self.host.startswith('stream://'):
            return IMAP4Stream(self.host)
        if self.secure:
            return self.__init_imapssl_obj()
        if not self.port:
            self.__settings['port'] = str(IMAP4_PORT)
        return IMAP4(host=self.host, port=self.port, timeout=self.timeout)

    @property
    def starttls(self) -> bool:
        """True if a plain connection is upgraded with STARTTLS"""
        return is_true(self.__settings.get('starttls'))

    def __start_tls(self, imap_obj):
        """STARTTLS before the login. If the server can not do it the
        connection is closed: the password must not go over a plain
        connection when the user asked for TLS."""
        try:
            if 'STARTTLS' not in imap_obj.capabilities:
                raise ImapRuntimeError('Server does not offer STARTTLS')
            try:
                imap_obj.starttls(ssl_context=build_ssl_context(
                    self.__settings))
            except (ssl.SSLError, OSError) as exp:
                raise ImapRuntimeError(exp) from exp
        except BaseException:
            self.__opened = False
            try:
                imap_obj.shutdown()
            except Exception:  # pylint: disable=broad-except
                pass
            raise

    @property
    def max_literal_size(self) -> int:
        """Biggest literal accepted from the server, see setting
        ``max_literal_size``"""
        return int(self.__settings.get('max_literal_size') or
                   DEFAULT_MAX_LITERAL_SIZE)

    def __init_imapssl_obj(self) -> IMAP4SSL:
        """ Creates new IMAP4 object with secure connection

        :return: IMAP4SSL
        """
        if not self.port:
            self.__settings['port'] = str(IMAP4_SSL_PORT)

        return IMAP4SSL(host=self.host, port=self.port,
                        ssl_context=build_ssl_context(self.__settings),
                        timeout=self.timeout)

    def folders(self, directory: str='""', pattern: str ='*',
                namespace: ImapNamespace=None) -> Iterable[ImapFolder]:
        """Get folder list from IMAP server. Executes LIST command at IMAP
        server.
        :return: list with ImapFolders
        """
        if namespace and namespace.name:
            directory = '"{}"'.format(namespace.name)
        yield from self._simple_command(
            ImapFolderListCommand(directory, pattern)
        )

    @property
    def selected_folder(self) -> Optional[str]:
        """Name of the folder selected by :meth:`select_folder` (None if
        unknown or if nothing is selected)"""
        return self._selected

    def folder_stats(self, folder: ImapFolder) -> dict:
        """Get additional information for an folder which is not available
        in IMAP LIST command. Executes EXAMINE command at IMAP server.

        :param folder: ImapFolder
        :return: dict
        """
        # EXAMINE replaces the selected folder
        self._forget_selection()
        return self._simple_command(ImapFolderDetailsCommand(folder))

    def un_select_folder(self):
        """Executes UNSELECT folder

        """
        self._forget_selection()
        self._simple_command(ImapUnSelectFolderCommand())

    def release_current_folder(self):
        """
        
        :return: 
        """
        try:
            self.un_select_folder()
        except ImapUnsupportedCommand as _:
            # if imap server does not support UNSELECT imap command than we
            # need to re establish connection.
            self.imaplib('close')

    def update_folder_info(self, folder: ImapFolder) -> ImapFolder:
        """Updates additional information about folder for an ImapFolder object.

        :param folder: ImapFolder
        :return: ImapFolder
        """
        if not folder.selectable:
            return folder
        folder.stats = self.folder_stats(folder)
        return folder

    def folder_by_name(self, name: str, safe=False) -> ImapFolder:
        """Search for a folder by name

        Raises:
                - ImapObjectNotFound if folder not found

        :param name: str folder name
        :param safe: bool if folder name is escaped or not. Default
            value is False and it will try to escape string
        :return: ImapFolder folder
        """
        if not name:
            raise ImapRuntimeError('Folder name is empty')
        if not safe:
            name = ImapFolder.escape_name(name)
        folders = self._simple_command(ImapFolderListCommand(pattern=name))
        if not folders:
            raise ImapObjectNotFound('Folder {} not found'.format(name))
        try:
            return next(folders)
        except StopIteration as _:
            raise ImapObjectNotFound('Folder {} not found'.format(name))

    def folder_exists(self, name: str) -> bool:
        """Checks if folder exists at IMAP server

        :param name: str folder name
        :return: True if folder exists at IMAP server otherwise False
        """
        if isinstance(name, ImapFolder):
            name = name.name
        try:
            self.folder_by_name(name)
        except ImapObjectNotFound as _:
            return False
        else:
            return True

    def rename_folder(self, folder: ImapFolder, new_folder_name: str,
                      parent_folder: ImapFolder):
        """Change namr of the existing folder name

        :param parent_folder: ImapFolder
        :param folder: ImapFolder instance
        :param new_folder_name: AnyStr
        :return:
        """
        res = self._simple_command(
            ImapRenameFolderCommand(folder, new_folder_name, parent_folder)
        )
        return self.folder_by_name(res, safe=True)

    def create_folder(self, name: str, parent=None):
        """Create new folder at IMAP server

        :param name:
        :param parent:
        :return: ImapFolder instance new created folder
        """
        return self.folder_by_name(
            self._simple_command(ImapCreateFolderCommand(name, parent)),
            safe=True
        )

    def delete_folder(self, folder: ImapFolder):
        """Delete existing folder from IMAP

        :param folder: ImapFolder instance
        """
        return self._simple_command(ImapDeleteFolderCommand(folder))

    def select_folder(self, folder: ImapFolder) -> None:
        """Select folder

        :param folder:
        """
        self._forget_selection()
        result = self._simple_command(ImapSelectFolderCommand(folder))
        self._selected = folder.name
        self._reselect = folder
        self._selected_stats = result
        return result

    def _forget_selection(self):
        self._selected = None
        self._reselect: Optional[ImapFolder] = None

    @property
    def selected_uidvalidity(self) -> Optional[int]:
        """UIDVALIDITY of the selected folder"""
        return self._selected_stats.get('UIDVALIDITY')

    @property
    def selected_highest_modseq(self) -> Optional[int]:
        """HIGHESTMODSEQ of the selected folder when it was selected
        (None without CONDSTORE)"""
        return self._selected_stats.get('HIGHESTMODSEQ')

    def ensure_selected(self, folder: ImapFolder, uidvalidity: int = None):
        """Selects the folder (for reading and writing) if another one is
        selected and checks that UIDs of an earlier listing are still valid

        Raises:
            - ImapUidValidityChanged if UIDVALIDITY is not the same as
              ``uidvalidity``
        """
        if self._selected != folder.name:
            self.select_folder(folder)
        if uidvalidity is not None and \
                self.selected_uidvalidity != uidvalidity:
            raise ImapUidValidityChanged(
                'UIDVALIDITY of {} is {} but it was {}: list the folder '
                'again'.format(folder.name, self.selected_uidvalidity,
                               uidvalidity))

    def fetch(self, query: FetchQueryBuilder):
        """Retries messages from a folder

        :param folder: ImapFolder object
        :param query: FetchQueryBuilder object
        """
        yield from self._simple_command(ImapFetchCommand(query))

    def store(self, query: StoreQueryBuilder):
        """To avoid all those calls to STORE trying calling it with multiple
         message ids. You can either pass a comma separate listed
         (e.g. "1,2,3,4"), ranges of message ids (e.g. "1:10") or a
         combination of both (e.g. "1,2,5,1:10"). Note that most servers
         seem to have a limit on the number of message ids allowed per call
         so you'll probably still need to chunk the ids into blocks (of say 200
         messages) and call STORE multiple times. This will still be much, much
          faster than calling STORE per message.

        :return:
        """
        return self._simple_command(ImapStoreCommand(query))

    def search(self, query: SearchQueryBuilder, uid: bool = False):
        """Executes SEARCH

        :param query: SearchQueryBuilder
        :param uid: return UIDs instead of sequence numbers
        :return: generator of int
        """
        return self._simple_command(ImapSearchCommand(query, uid=uid))

    def messages(self, folder: ImapFolder, uids: Any = '1:*',
                 sequence: Any = None, changed_since: int = None) \
            -> List[ImapMessage]:
        """Lists messages of a folder with the cheap data only: UID, flags,
        envelope, size and internal date. Everything else is loaded on demand
        with :meth:`load`.

        :param folder: ImapFolder
        :param uids: UID set, default all messages
        :param sequence: sequence numbers set (instead of ``uids``)
        :param changed_since: only messages changed after this mod-sequence
            (CONDSTORE)
        :return: list of ImapMessage
        """
        if self.selected_folder != folder.name:
            self.select_folder(folder)
        query = FetchQueryBuilder(sequence, None if sequence else uids)
        query.fetch_flags().fetch_envelope().fetch_rfc822_size()
        query.fetch_internal_date()
        if changed_since is not None:
            if not self.supports('CONDSTORE'):
                raise ImapUnsupportedCommand('CONDSTORE')
            query.changed_since(changed_since)
        elif self.supports('CONDSTORE'):
            query.fetch_modseq()
        validity = self.selected_uidvalidity
        return [ImapMessage.from_fetched(folder, item, validity)
                for item in self.fetch(query)]

    def changes(self, folder: ImapFolder, since_modseq: int):
        """Messages which were added or changed since ``since_modseq``
        (CONDSTORE). Save the returned mod-sequence for the next call. Note
        that deleted messages are not reported (that needs QRESYNC): compare
        ``search(all, uid=True)`` with your cache.

        :return: (list of ImapMessage, highest mod-sequence)
        """
        self.select_folder(folder)  # fresh HIGHESTMODSEQ
        messages = self.messages(folder, changed_since=since_modseq)
        highest = max([self.selected_highest_modseq or 0] +
                      [m.modseq or 0 for m in messages])
        return messages, highest

    def iter_messages(self, folder: ImapFolder, page_size: int = 500,
                      reverse: bool = False, query: SearchQueryBuilder = None):
        """Generator of messages: the list of UIDs is requested once and the
        messages are fetched ``page_size`` at a time, so a huge folder does
        not need one huge response.

        :param reverse: newest first
        :param query: only messages which match (default all)
        """
        self.select_folder(folder)
        uids = list(self.search(query or SearchQueryBuilder().all(),
                                uid=True))
        if reverse:
            uids.reverse()
        for start in range(0, len(uids), page_size):
            page = uids[start:start + page_size]
            by_uid = {m.uid: m for m in self.messages(folder, uids=page)}
            for uid in page:
                if uid in by_uid:
                    yield by_uid[uid]

    # -- JavaMail like operations on messages ----------------------------
    def _store_flags(self, messages, flags, mode: str) -> List[ImapMessage]:
        messages = as_messages(messages)
        flags = flag_list(flags)
        for folder, validity, group in group_by_folder(messages):
            self.ensure_selected(folder, validity)
            query = StoreQueryBuilder(uids=[m.uid for m in group])
            getattr(query, mode)(*flags)
            apply_flags(group, self.store(query))
        return messages

    def add_flags(self, messages, *flags) -> List[ImapMessage]:
        """Sets flags of the messages: ``client.add_flags(msg, '\\\\Seen')``.
        ``message.flags`` is updated."""
        return self._store_flags(messages, flags, 'add')

    def remove_flags(self, messages, *flags) -> List[ImapMessage]:
        """Clears flags of the messages"""
        return self._store_flags(messages, flags, 'remove')

    def replace_flags(self, messages, *flags) -> List[ImapMessage]:
        """Replaces all flags of the messages"""
        return self._store_flags(messages, flags, 'replace')

    def delete(self, messages, expunge: bool = True) -> List[ImapMessage]:
        """Marks messages as \\\\Deleted and removes them from the server
        (``expunge=False`` only marks them). Without UIDPLUS the server can
        only remove *all* messages marked as deleted in the folder."""
        messages = self.add_flags(messages, FLAG_DELETED)
        if not expunge:
            return messages
        for folder, validity, group in group_by_folder(messages):
            self.ensure_selected(folder, validity)
            uids = [m.uid for m in group] if self.supports('UIDPLUS') \
                else None
            self._simple_command(ImapExpungeCommand(uids))
            for message in group:
                message.expunged = True
        return messages

    def _target_folder(self, folder) -> ImapFolder:
        return folder if isinstance(folder, ImapFolder) \
            else self.folder_by_name(folder)

    def copy(self, messages, folder) -> Dict[int, int]:
        """Copies messages to the folder (ImapFolder or its name)

        :return: {uid in the source folder: uid in the target folder}, empty
            if the server does not support UIDPLUS
        """
        messages = as_messages(messages)
        target = self._target_folder(folder)
        result = {}
        for source, validity, group in group_by_folder(messages):
            self.ensure_selected(source, validity)
            _, mapping = self._simple_command(
                ImapCopyCommand([m.uid for m in group], target.imap_name()))
            result.update(mapping)
        return result

    def move(self, messages, folder) -> List[ImapMessage]:
        """Moves messages to the folder (ImapFolder or its name). Uses MOVE
        if the server has it, COPY and delete otherwise. The message objects
        follow the move: ``message.folder`` and ``message.uid`` are the new
        ones (if the server did not tell the new UIDs the message is marked
        as ``expunged``)."""
        messages = as_messages(messages)
        target = self._target_folder(folder)
        for source, validity, group in group_by_folder(messages):
            self.ensure_selected(source, validity)
            uids = [m.uid for m in group]
            if self.supports('MOVE'):
                new_validity, mapping = self._simple_command(
                    ImapMoveCommand(uids, target.imap_name()))
            else:
                new_validity, mapping = self._simple_command(
                    ImapCopyCommand(uids, target.imap_name()))
                self.add_flags(group, FLAG_DELETED)
                self._simple_command(ImapExpungeCommand(
                    uids if self.supports('UIDPLUS') else None))
            moved(group, target, new_validity, mapping)
        return messages

    def idle(self, timeout: Optional[float] = None,
             renew: float = IDLE_RENEW) -> Iterator[bytes]:
        """IDLE (RFC 2177): waits for the server to tell what happens in
        the selected folder, no polling::

            client.select_folder(inbox)
            for event in client.idle():
                if event.endswith(b'EXISTS'):    # b'4 EXISTS': new mail
                    break                         # DONE is sent

        Yields untagged responses without the ``*``: ``b'4 EXISTS'``,
        ``b'2 EXPUNGE'``, ``b'1 FETCH (FLAGS (\\\\Seen))'``. The connection is
        busy while the generator is open: use another client for other
        work. Servers drop an idle client after about 30 minutes, so IDLE is
        ended and started again every ``renew`` seconds (nobody notices).

        :param timeout: stop after that many seconds without any event
            (None - wait for ever)
        :param renew: seconds after which IDLE is started again
        """
        if not self.__lock.locked():
            raise ImapIllegalStateException('Working outside context')
        if not self.supports('IDLE'):
            raise ImapUnsupportedCommand('IDLE')
        if self._selected is None:
            raise ImapRuntimeError('Select a folder before IDLE')
        imap_obj = self.__imap_obj
        if not hasattr(imap_obj, 'has_data'):
            raise ImapRuntimeError('IDLE needs a socket connection')
        quiet_since = time.monotonic()
        while True:
            round_ends = time.monotonic() + max(1.0, renew)
            self.__idle_start(imap_obj)
            try:
                while True:
                    now = time.monotonic()
                    limit = round_ends
                    if timeout is not None:
                        limit = min(limit, quiet_since + timeout)
                    if limit <= now:
                        break
                    if not imap_obj.has_data(min(limit - now, 1.0)):
                        continue
                    line = imap_obj.readline().rstrip(b'\r\n')
                    if not line.startswith(b'* '):
                        continue
                    if line[2:5].upper() == b'BYE':
                        raise ImapByeByeException(line[2:].decode(
                            'utf-8', 'replace'))
                    quiet_since = time.monotonic()
                    yield line[2:]
            except BaseException:
                # the consumer left (GeneratorExit) or the connection is
                # gone: leave IDLE if it is still possible, the original
                # error is the one which counts
                try:
                    self.__idle_stop(imap_obj)
                except LOST_CONNECTION:
                    pass
                raise
            events: List[bytes] = self.__idle_stop(imap_obj)
            yield from events
            if events:
                quiet_since = time.monotonic()
            if timeout is not None and \
                    time.monotonic() - quiet_since >= timeout:
                return

    @staticmethod
    def __idle_start(imap_obj):
        tag = imap_obj._new_tag()
        imap_obj.send(tag + b' IDLE\r\n')
        imap_obj._idle_tag = tag
        line = imap_obj.readline()
        if not line.startswith(b'+'):
            imap_obj._idle_tag = None
            # NO or BAD: the reason is in the tagged response
            ImapBaseCommand().check_response(
                'BAD' if b' BAD' in line.upper() else 'NO',
                [line.partition(b' ')[2].strip()])

    @staticmethod
    def __idle_stop(imap_obj) -> List[bytes]:
        """DONE, then everything up to the tagged response"""
        tag = getattr(imap_obj, '_idle_tag', None)
        if tag is None:
            return []
        imap_obj._idle_tag = None
        imap_obj.send(b'DONE\r\n')
        events: List[bytes] = []
        while True:
            line = imap_obj.readline().rstrip(b'\r\n')
            if line.startswith(tag):
                status = line[len(tag):].strip().upper()
                if not status.startswith(b'OK'):
                    ImapBaseCommand().check_response(
                        'BAD' if status.startswith(b'BAD') else 'NO',
                        [status.partition(b' ')[2]])
                return events
            if line.startswith(b'* ') and line[2:5].upper() != b'BYE':
                events.append(line[2:])

    def sort(self, criteria: List[str], query: SearchQueryBuilder = None,
             charset: str = 'UTF-8', uid: bool = True) -> List[int]:
        """SORT (RFC 5256) of the selected folder

        :param criteria: ``['REVERSE', 'DATE']``, keys: ARRIVAL, CC, DATE,
            FROM, SIZE, SUBJECT, TO
        :param query: only messages which match (default all)
        :return: list of UIDs (or sequence numbers if ``uid=False``)
        """
        search = str(query) if query is not None else 'ALL'
        return self._simple_command(
            ImapSortCommand(criteria, search, charset, uid))

    def sorted_messages(self, folder: ImapFolder, criteria: List[str],
                        query: SearchQueryBuilder = None) \
            -> List[ImapMessage]:
        """Messages of the folder in the order given by the server"""
        self.select_folder(folder)
        uids = self.sort(criteria, query)
        by_uid = {m.uid: m for m in self.messages(folder, uids=uids)} \
            if uids else {}
        return [by_uid[uid] for uid in uids if uid in by_uid]

    def thread(self, algorithm: str = 'REFERENCES',
               query: SearchQueryBuilder = None, charset: str = 'UTF-8',
               uid: bool = True) -> list:
        """THREAD (RFC 5256) of the selected folder

        :param algorithm: REFERENCES or ORDEREDSUBJECT
        :return: threads as nested lists of UIDs:
            ``[[1, 2, [3], [4, 5]], [6]]``
        """
        search = str(query) if query is not None else 'ALL'
        return self._simple_command(
            ImapThreadCommand(algorithm, search, charset, uid))

    def threads(self, folder: ImapFolder, algorithm: str = 'REFERENCES',
                query: SearchQueryBuilder = None) -> list:
        """Like :meth:`thread` but with ImapMessage objects"""
        self.select_folder(folder)
        tree = self.thread(algorithm, query)
        by_uid = {m.uid: m for m in self.messages(folder)}
        return map_tree(tree, by_uid)

    def stream(self, attachment: Attachment, chunk_size: int = 65536):
        """Generator of the decoded content of an attachment. Only
        ``chunk_size`` bytes (of the encoded data) are fetched at a time, so
        the attachment never has to fit in memory::

            with open(attachment.filename, 'wb') as out:
                for chunk in client.stream(attachment):
                    out.write(chunk)
        """
        attachment = attachment_of(attachment)
        message, part = attachment.message, attachment.part
        self.ensure_selected(message.folder, message.uidvalidity)
        decoder = TransferDecoder(part.encoding)
        total, offset = part.size, 0
        while total is None or offset < total:
            size = chunk_size if total is None \
                else min(chunk_size, total - offset)
            query = FetchQueryBuilder(uids=[message.uid])
            query.fetch_body_peek(part.mime_id, size, offset)
            item = next(iter(self.fetch(query)), None)
            data = (item.get_fetched_part(part.mime_id) if item else b'') \
                or b''
            if not data:
                break
            offset += len(data)
            decoded = decoder.feed(data)
            if decoded:
                yield decoded
        decoded = decoder.finish()
        if decoded:
            yield decoded

    def special_folder(self, use: str) -> Optional[ImapFolder]:
        """Folder with the role (RFC 6154), e.g. ``'\\\\Sent'``,
        ``'\\\\Trash'``, ``'\\\\Drafts'``, ``'\\\\Junk'``, ``'\\\\Archive'``.
        None if the server has no such folder."""
        for folder in self.folders():
            if folder.special_use and folder.special_use.lower() == \
                    use.lower():
                return folder
        return None

    def load(self, *args) -> Any:
        """Loads lazy attributes of messages and attachments::

            text = client.load(msg.text)
            text, html = client.load(msg.text, msg.html)
            client.load(msg, 'headers', 'attachments')

        Several attributes are fetched together, folders are selected when
        needed. Must be called inside of ``with client:``.

        :return: the value, or list of values if there are several arguments
        """
        return load_sync(self, args)

    def scalix_id(self) -> dict:
        """Gets additional information about current user. Will work only for
         Scalix IMAP server.

        :return: dict
        """
        return self._simple_command(ImaXScalixIDCommand())

    def namespace(self) -> Namespaces:
        """Returns imap server namespaces

        :return: Namespaces obj
        """
        return self._simple_command(Namespace())

    def imaplib(self, func, *args, **kwargs) -> Any:
        """Executes imapli.Imap4 functions

        :param func: imaplib Imap4 function name
        :param args: function arguments
        :param kwargs: function named arguments
        :return:
        """
        # imaplib functions can change the state (close, select ...)
        self._forget_selection()
        return self._simple_command(ImapLibWrapper(func, *args, **kwargs))

    def append_message(self, message: EmailMessage, folder: ImapFolder,
                       flags:str =None) -> EmailMessage:
        """
        
        :param message: 
        :param folder: 
        :return: 
        """
        if flags is not None and is_iterable(flags):
            flags = '({})'.format(' '.join([str(item) for item in flags]))
        return self._simple_command(AppendMessageCommand(message, folder,
                                                         flags))

    def update_message(self, message: EmailMessage, folder:ImapFolder) \
            -> EmailMessage:
        """
        
        :param message: 
        :param folder: 
        :return: 
        """
        return self._simple_command(UpdateMessageCommand(message, folder))

    def delete_message(self, message: EmailMessage) -> EmailMessage:
        """
        
        :param uids: 
        :return: 
        """
        self._simple_command(DeleteMessageCommand(message.uid))
        message.uid = None  # type: ignore[assignment]
        return message

