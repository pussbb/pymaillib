# -*- coding: utf-8 -*-
"""
    Lazy loaded entities
    ~~~~~~~~~~~~~~~~~~~~
    JavaMail like entities: a message is created from a cheap listing
    (UID, flags, envelope, size) and everything expensive - headers, body
    structure, text, attachments - is fetched on demand::

        messages = client.messages(folder)          # one FETCH for all
        msg = messages[0]
        msg.subject                                 # already there
        msg.text                                    # <not loaded ...>
        text = client.load(msg.text)                # FETCH BODY.PEEK[1]
        msg.text                                    # the same str now

        # asyncio, nothing is fetched twice, one FETCH per folder
        text, headers = await aclient.load(msg.text, msg.headers)
        await aclient.load(msg.attachments[0].content)

    Reading a field which is not loaded yet returns an :class:`Unloaded`
    placeholder. It knows what it stands for (so it can be given to
    ``load``) and raises :class:`NotLoadedError` when it is used as a value,
    instead of silently being falsy or empty.

    ``load`` accepts any number of placeholders (or ``load(entity, 'text',
    'html')``) and returns the loaded value, or a list of values for several
    arguments. Fields which depend on others (``text`` needs ``structure``)
    are loaded in as many rounds as needed.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
from collections import OrderedDict
from typing import Any, Callable, Generator, Iterable, List, NamedTuple, \
    Optional, Tuple

from ..exceptions import ImapRuntimeError, ImapObjectNotFound
from ..query.builders.fetch import FetchQueryBuilder

__all__ = ['LazyField', 'LazyEntity', 'Unloaded', 'NotLoadedError',
           'FetchRequest', 'plan_load', 'build_query', 'load_sync',
           'load_async']


class NotLoadedError(ImapRuntimeError):
    """A lazy attribute was used before it was loaded"""


class Unloaded(object):
    """Placeholder returned for an attribute that is not loaded yet"""

    __slots__ = ('entity', 'field')

    def __init__(self, entity: 'LazyEntity', field: 'LazyField'):
        self.entity = entity
        self.field = field

    def _fail(self, *args, **kwargs):
        raise NotLoadedError(
            '{} is not loaded: call "load({})" first'.format(
                self._describe(), 'entity.' + self.field.name))

    __bool__ = __len__ = __iter__ = __str__ = __getitem__ = __int__ = _fail
    __contains__ = __bytes__ = __float__ = _fail

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        self._fail()

    def _describe(self) -> str:
        return '{}.{}'.format(type(self.entity).__name__, self.field.name)

    def __repr__(self):
        return '<not loaded {} of {!r}>'.format(self._describe(), self.entity)


class LazyField(object):
    """Descriptor of an attribute which is loaded on demand

    :param fetch: ``fetch(entity) -> list of specs`` what to FETCH from the
        server. Specs: ``('structure',)``, ``('flags',)`` or
        ``('peek', '<section>')`` for ``BODY.PEEK[<section>]`` (``''`` is the
        whole message). An empty list means the value is computed from
        other fields.
    :param parse: ``parse(entity, fetched_item) -> value``
        (``fetched_item`` is None if nothing was fetched)
    :param requires: names of the fields that must be loaded first
    """

    def __init__(self, fetch: Callable[[Any], list], parse: Callable,
                 requires: Iterable[str] = (), doc: str = None):
        self.fetch = fetch
        self.parse = parse
        self.requires = tuple(requires)
        self.name = None
        self.__doc__ = doc

    def __set_name__(self, owner, name):
        self.name = name

    def __get__(self, entity, owner=None):
        if entity is None:
            return self
        try:
            return entity._loaded[self.name]
        except KeyError:
            return Unloaded(entity, self)

    def __set__(self, entity, value):
        raise AttributeError('{} is read only, use load()'.format(self.name))


class LazyEntity(object):
    """Base class of entities with :class:`LazyField` attributes"""

    def __init__(self):
        self._loaded = {}

    def is_loaded(self, name: str) -> bool:
        return name in self._loaded

    def lazy_fields(self) -> List[str]:
        return [name for name in dir(type(self))
                if isinstance(getattr(type(self), name, None), LazyField)]

    def lazy_target(self):
        """The message which is used to FETCH the data of the entity"""
        return self

    def lazy_field(self, name: str) -> LazyField:
        field = getattr(type(self), name, None)
        if not isinstance(field, LazyField):
            raise AttributeError('{} has no lazy field "{}"'.format(
                type(self).__name__, name))
        return field


class FetchRequest(NamedTuple):
    """One FETCH to execute: ``specs`` of every message of ``uids``"""
    folder: Any
    uids: List[int]
    specs: Tuple[tuple, ...]
    uidvalidity: Optional[int] = None


def normalize_refs(args: tuple) -> Tuple[List[Unloaded], bool]:
    """``load(msg.text, msg.headers)`` or ``load(msg, 'text', 'headers')``
    -> (list of placeholders, was it a single reference)"""
    if not args:
        raise ImapRuntimeError('Nothing to load')
    if isinstance(args[0], LazyEntity):
        entity, names = args[0], args[1:]
        if not names:
            raise ImapRuntimeError('Specify names of the fields to load')
        refs = [Unloaded(entity, entity.lazy_field(name)) for name in names]
        return refs, False
    refs = []
    for arg in args:
        if not isinstance(arg, Unloaded):
            raise ImapRuntimeError(
                'load() expects not loaded attributes (or an entity and '
                'field names), got {!r}. It is loaded already?'.format(arg))
        refs.append(arg)
    return refs, len(refs) == 1


def _with_requirements(entity, field, ordered: OrderedDict):
    for name in field.requires:
        _with_requirements(entity, entity.lazy_field(name), ordered)
    if not entity.is_loaded(field.name):
        ordered[(id(entity), field.name)] = (entity, field)


def plan_load(refs: List[Unloaded]) -> Generator[
        List[FetchRequest], List[dict], list]:
    """Coroutine free description of what ``load`` does. Yields a list of
    :class:`FetchRequest` and expects to be sent the list of results
    (``{uid: ImapFetchedItem}`` for every request). Returns the loaded values
    in the order of ``refs``. The same plan drives the blocking and the
    asyncio client."""
    pending: 'OrderedDict' = OrderedDict()
    for ref in refs:
        _with_requirements(ref.entity, ref.field, pending)

    while pending:
        ready = [(e, f) for e, f in pending.values()
                 if all(e.is_loaded(r) for r in f.requires)]
        if not ready:  # pragma: no cover - requirements are always added
            raise ImapRuntimeError('Circular lazy field requirements')

        computed = []
        messages: 'OrderedDict' = OrderedDict()   # id -> (message, [(entity, field, specs)])
        for entity, field in ready:
            specs = field.fetch(entity)
            if not specs:
                computed.append((entity, field))
                continue
            target = entity.lazy_target()
            messages.setdefault(id(target), (target, []))[1].append(
                (entity, field, specs))

        # messages needing the same data are fetched with one command
        groups: 'OrderedDict' = OrderedDict()
        for target, entries in messages.values():
            specs = tuple(OrderedDict.fromkeys(
                spec for _, _, s in entries for spec in s))
            key = (target.folder.name, target.uidvalidity, specs)
            groups.setdefault(key, (target.folder, specs, [],
                                    target.uidvalidity))[2].append(
                (target, entries))

        requests = [FetchRequest(folder, [t.uid for t, _ in members], specs,
                                 validity)
                    for folder, specs, members, validity in groups.values()]
        results = (yield requests) if requests else []

        for (_, _, members, _), fetched in zip(groups.values(), results):
            for target, entries in members:
                item = fetched.get(target.uid)
                if item is None:
                    raise ImapObjectNotFound(
                        'Message {} is not found in folder {} (deleted?)'
                        .format(target.uid, target.folder.name))
                for entity, field, _ in entries:
                    entity._loaded[field.name] = field.parse(entity, item)
        for entity, field in computed:
            entity._loaded[field.name] = field.parse(entity, None)

        for entity, field in ready:
            del pending[(id(entity), field.name)]

    return [ref.entity._loaded[ref.field.name] for ref in refs]


def build_query(uids: List[int], specs: Iterable[tuple]) -> FetchQueryBuilder:
    """FETCH query for specs of :class:`FetchRequest`"""
    query = FetchQueryBuilder(uids=uids)
    for spec in specs:
        kind = spec[0]
        if kind == 'structure':
            query.fetch_body_structure()
        elif kind == 'flags':
            query.fetch_flags()
        elif kind == 'peek':
            query.fetch_body_peek(spec[1])
        else:
            raise ImapRuntimeError('Unknown fetch spec {!r}'.format(spec))
    return query


def _result(values: list, single: bool):
    return values[0] if single else values


def load_sync(client, args: tuple):
    """Implementation of ``ImapClient.load``"""
    refs, single = normalize_refs(args)
    generator = plan_load(refs)
    try:
        requests = next(generator)
        while True:
            results = []
            for request in requests:
                client.ensure_selected(request.folder, request.uidvalidity)
                fetched = client.fetch(build_query(request.uids,
                                                   request.specs))
                results.append({item['UID']: item for item in fetched})
            requests = generator.send(results)
    except StopIteration as stop:
        return _result(stop.value, single)


async def load_async(client, args: tuple):
    """Implementation of ``AsyncImapClient.load``"""
    refs, single = normalize_refs(args)
    generator = plan_load(refs)
    try:
        requests = next(generator)
        while True:
            results = []
            for request in requests:
                await client.ensure_selected(request.folder,
                                             request.uidvalidity)
                fetched = [item async for item in client.fetch(
                    build_query(request.uids, request.specs))]
                results.append({item['UID']: item for item in fetched})
            requests = generator.send(results)
    except StopIteration as stop:
        return _result(stop.value, single)
