"""What runs one piece of a divided loop, in a worker process or a cluster job.

:func:`run_piece` calls the loop's body once per item and returns what the
passes did: the values they collected, what they printed and warned about, and
the exception that stopped them, if one did. ``clustrix.parallelize`` replays
that in the caller.

A cluster job has no clustrix installed. ``parallelize`` therefore loads this
file under the name ``__clustrix_piece__``, which no process can import, and
its functions are pickled by value. It imports the standard library and
cloudpickle only, and must not import clustrix.
"""

import array
import collections
import collections.abc
import contextlib
import copyreg
import ctypes
import functools
import gc
import hashlib
import importlib
import io
import itertools
import linecache
import logging
import operator
import os
import pickle
import random
import re
import struct
import sys
import time
import traceback
import types
import warnings

import cloudpickle

#: Types whose content is looked at by the check for changed values. A value
#: of any other type (a model, a graph) may fill in a cache when it is read,
#: so a change to one is a warning and not an error.
_CONTAINERS = (list, dict, set, frozenset, tuple, collections.deque, bytearray)
_ATOMS = frozenset({int, float, complex, bool, str, bytes, type(None), range, slice})
_SIMPLE = _ATOMS - {slice}  # whose bounds may change
_DICTS = (
    dict,
    collections.Counter,
    collections.OrderedDict,
    collections.defaultdict,
)
_CODE = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType)
_CHECKED_PACKAGES = frozenset(
    {"builtins", "numpy", "torch", "random", "collections", "itertools"}
)
_FRAMES = frozenset({"DataFrame", "Series", "Index"})


class _Refused(Exception):
    """The loop broke a rule that is checked while it runs."""


def exception_links(error):  # type: ignore[no-untyped-def]
    """``error`` and every exception its chain reaches, and how they link.

    Returns ``(found, links)``: ``found[0]`` is ``error``; ``links[i]`` is
    ``(index of found[i].__cause__, index of its __context__, its
    __suppress_context__)``, an index None where there is no exception.
    The members of an exception group are followed too. Pickle does not
    keep ``__cause__``, ``__context__`` or ``__suppress_context__``; sent
    with ``found`` in one pickle, these rebuild the chain as it was
    (``loop_workers.restore_chain``). Its source is also run in a remote
    job's stage 2 (``utils``), so it imports only builtins.
    """
    import builtins

    groups = getattr(builtins, "BaseExceptionGroup", None)
    found = []
    index = {}
    pending = [error]
    while pending:
        current = pending.pop(0)
        if id(current) in index:
            continue
        index[id(current)] = len(found)
        found.append(current)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
        if groups is not None and isinstance(current, groups):
            pending.extend(current.exceptions)
    links = []
    for current in found:
        cause = current.__cause__
        context = current.__context__
        links.append(
            (
                None if cause is None else index[id(cause)],
                None if context is None else index[id(context)],
                bool(current.__suppress_context__),
            )
        )
    return found, links


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------


class _Stream(io.StringIO):
    """``sys.stdout`` or ``sys.stderr`` of a pass: text becomes an event.

    There is one of each in a process, for all its pieces: a module that a
    piece imports may keep ``sys.stdout``, and print to it in a later piece.
    Between pieces it is whatever has its name then.
    """

    encoding = errors = None  # type: ignore[assignment]
    terminal = seeks = line_buffering = False  # type: ignore[assignment]

    def __init__(self, name):
        super().__init__()
        self._name = name
        self.events = None

    def write(self, text):
        if not isinstance(text, str):
            kind = type(text).__name__
            raise TypeError(f"write() argument must be str, not {kind}")
        if self.events is None:
            now = getattr(sys, self._name)
            return (getattr(sys, f"__{self._name}__") if now is self else now).write(
                text
            )
        if self.encoding and not text.isascii():
            text.encode(self.encoding, self.errors or "strict")  # may raise
        if text:
            self.events.append((self._name, text))
        return len(text)

    def isatty(self):
        return self.terminal

    def _unreadable(self, *_):
        raise io.UnsupportedOperation("not readable")

    read = readline = readlines = __next__ = _unreadable

    def readable(self):
        return False

    def seekable(self):
        return self.seeks

    def _reconfigure(self, **options):
        """Of the caller's too, which writes the text in the end."""
        io.TextIOWrapper(io.BytesIO()).reconfigure(**options)  # may raise
        for name in ("encoding", "errors"):
            if options.get(name) is not None:
                setattr(self, name, options[name])
        for name in ("line_buffering", "write_through"):
            if options.get(name) is not None:
                vars(self)[name] = bool(options[name])
        if self.events is not None:
            self.events.append(("reconfigure", (self._name, options)))

    def fileno(self):
        """Of the process: ``subprocess`` can write to it, past the loop."""
        return getattr(sys, f"__{self._name}__").fileno()


class _Bytes:
    """``sys.stdout.buffer``. (Not an ``io`` class: those are abstract, and a
    job's key cannot be made of one.)"""

    closed = False

    def __init__(self, stream):
        self._stream = stream
        self._count = 0

    def writable(self):
        return True

    def readable(self):
        return False

    isatty = readable

    def seekable(self):
        return self._stream.seekable()

    def tell(self):
        """Of the bytes written here: what a ``TextIOWrapper`` around a stream
        that can seek asks. Where the caller's file is, no piece knows."""
        if not self.seekable():
            raise OSError(29, "Illegal seek")
        return self._count

    def fileno(self):
        return self._stream.fileno()

    def write(self, data):
        data = bytes(memoryview(data))
        self._count += len(data)
        if self._stream.events is not None:
            self._stream.events.append((self._stream._name, data))
        return len(data)

    def flush(self):
        pass

    close = flush


_STREAMS = "_clustrix_piece_streams"


@contextlib.contextmanager
def _streams_to(events, like):
    """``sys.stdout`` and ``sys.stderr`` add to ``events``. ``like`` says how
    the caller's two are: see :func:`streams_like`."""
    streams = getattr(sys, _STREAMS, None)
    if streams is None:
        streams = _Stream("stdout"), _Stream("stderr")
        setattr(sys, _STREAMS, streams)
    before = [dict(vars(stream)) for stream in streams]
    for stream, (facts, terminal, seeks, binary, changes) in zip(streams, like):
        for name in ("buffer", "reconfigure", *_OF_A_STREAM):
            vars(stream).pop(name, None)
        vars(stream).update(facts, terminal=terminal, seeks=seeks, events=events)
        if binary:
            stream.buffer = _Bytes(stream)
        if changes:
            stream.reconfigure = stream._reconfigure
    try:
        with (
            contextlib.redirect_stdout(streams[0]),
            contextlib.redirect_stderr(streams[1]),
        ):
            yield streams
            for stream in (sys.stdout, sys.stderr):
                with contextlib.suppress(AttributeError, ValueError):
                    stream.flush()  # one that a pass has put around ours
    finally:
        for stream, old in zip(streams, before):
            vars(stream).clear()
            vars(stream).update(old)


_OF_A_STREAM = (
    *("name", "mode", "encoding", "errors"),
    *("line_buffering", "write_through"),
)


def streams_like():
    """Of ``sys.stdout`` and ``sys.stderr``: some attributes, whether it is a
    terminal, whether it can seek, whether it takes bytes, and whether ``reconfigure`` is there.
    """
    found = []
    for stream in (sys.stdout, sys.stderr):
        answers = []
        for name in ("isatty", "seekable"):
            try:
                answers.append(bool(getattr(stream, name)()))
            except (AttributeError, ValueError):  # none, or closed
                answers.append(False)
        facts = {name: attribute_of(stream, name) for name in _OF_A_STREAM}
        facts = {n: v for n, v in facts.items() if type(v) in (str, bool)}
        has = [hasattr(stream, name) for name in ("buffer", "reconfigure")]
        found.append((facts, *answers, *has))
    return tuple(found)


def _joined(events, ends):
    """``events`` with neighbouring text for one stream made one event, and
    how many writes each pass made. ``ends``: ``len(events)`` after a pass."""
    joined = []
    text = []
    writes = array.array("Q")
    made = position = 0

    def put():
        if text:
            joined.append((text[0][0], type(text[0][1])().join([t for _, t in text])))
            text.clear()

    for end in ends:
        for event in events[position:end]:
            kind = event[0]
            if text and (kind != text[0][0] or type(event[1]) is not type(text[0][1])):
                put()
            if kind == "stdout" or kind == "stderr":
                text.append(event)
            else:
                joined.append(event)
                made += type(kind) is int
        writes.append(made)
        made, position = 0, end
    put()
    return joined, writes


#: They have no state that a pass could change.
_OUTPUT = (_Stream, _Bytes)


class _Named(type):
    """Stands for a warning category of the caller's in a filter: a category
    of the name ``wanted``, or one derived from it, is its subclass."""

    def __subclasscheck__(cls, other):
        return any((c.__module__, c.__qualname__) == cls.wanted for c in other.__mro__)


def _sendable_record(record, carried):
    """The attributes of a log record. As in ``logging.handlers.QueueHandler``,
    the message is merged with its arguments, and a traceback is made text."""
    found = dict(vars(record))
    found["msg"], found["args"] = record.getMessage(), None
    if record.exc_info:
        if record.exc_info[0] is not None:
            found["exc_text"] = logging.Formatter().formatException(record.exc_info)
        found["exc_info"] = None
    for name, value in found.items():
        if type(value) not in _ATOMS:  # from ``extra``
            found[name] = carried.copied(value, str)
    return found


class _Passes(logging.Filter):
    """In the place of a filter: the caller's own has its turn later."""

    def filter(self, record):
        return True


def _stands_for(kind, name, level, filters):
    """A handler that does nothing, where the caller's logger has one: a pass
    may look whether there is one, and of what class."""
    made = getattr(importlib.import_module(f"logging{kind[0]}"), kind[1])
    handler = made.__new__(made)
    logging.Handler.__init__(handler)
    handler.name = name
    for method in ("emit", "handle", "flush", "close"):
        setattr(handler, method, lambda *args: None)
    vars(handler).update(stream=None, baseFilename=None, level=level)
    handler.filters = [_Passes() for _ in range(filters)]
    handler.clustrix_stand_in = True
    return handler


@contextlib.contextmanager
def _logs_to(events, carried, loggers, disabled):
    """A log record becomes an event, which the caller's handlers get later.

    ``loggers``: name -> level, whether it propagates, whether it is disabled,
    how many filters it has, and the class, name, level and number of filters of
    its handlers, of the caller's loggers; the root logger's name is ``""``. A
    handler that a pass adds itself is used at
    once, and the event says so.
    """
    root = logging.getLogger()
    manager = root.manager
    found = [v for v in manager.loggerDict.values() if isinstance(v, logging.Logger)]
    before = [
        (one, one.level, one.handlers, one.filters, one.propagate, one.disabled)
        for one in (root, *found)
    ]
    was_disabled = manager.disable
    for name in loggers:
        if name:
            logging.getLogger(name)
    for name, one in [("", root), *manager.loggerDict.items()]:
        if isinstance(one, logging.Logger):
            said = loggers.get(name, (0, True, False, 0, ()))
            level, propagates, off, filters, handlers = said
            one.handlers = [_stands_for(*handler) for handler in handlers]
            one.filters = [_Passes() for _ in range(filters)]
            one.propagate, one.disabled = propagates, off
            one.level = level
    root.setLevel(root.level)  # forgets what each logger had enabled
    manager.disable = disabled
    original, configure = logging.Logger.callHandlers, logging.basicConfig

    def call_handlers(self, record):
        logger, handled = self, False
        while logger is not None:
            for handler in logger.handlers:
                if not hasattr(handler, "clustrix_stand_in"):
                    handled = True
                    if record.levelno >= handler.level:
                        handler.handle(record)
            logger = logger.parent if logger.propagate else None
        try:
            events.append(("log", (_sendable_record(record, carried), handled)))
        except Exception:  # noqa: BLE001 - logging says so on stderr
            logging.Handler().handleError(record)

    @functools.wraps(configure)
    def basic_config(**options):
        if root.handlers and not options.get("force"):
            return
        try:
            sent(options, carried)
        except Exception:  # noqa: BLE001 - such as an open file, which stays here
            configure(**options)
            return
        # The caller's root logger gets it, as in an ordinary loop.
        events.append(("configure", options))
        root.handlers = [_stands_for(("", "StreamHandler"), None, 0, 0)]
        if options.get("level") is not None:
            root.setLevel(options["level"])

    logging.Logger.callHandlers = call_handlers
    logging.basicConfig = basic_config
    try:
        yield
    finally:
        logging.Logger.callHandlers, logging.basicConfig = original, configure
        manager.disable = was_disabled
        for one, level, *rest in before:
            one.handlers, one.filters, one.propagate, one.disabled = rest
            one.level = level
        root.setLevel(root.level)


class _Probe(Warning):
    """To ask Python whether the filters have been set since."""


def _levels_outside(frame, code, filename, lineno):
    """How many calls outside of the function with this code the place is, 0 if
    it is in it or in what it calls."""
    levels = None
    while frame is not None:
        here = (frame.f_code.co_filename, frame.f_lineno) == (filename, lineno)
        if here:
            return levels or 0
        if levels is not None:
            levels += 1
        elif frame.f_code is code:
            levels = 1
        frame = frame.f_back
    return 0


@contextlib.contextmanager
def _captured(events, filters, carried, body):
    """Warnings become events; the caller's filters hold.

    Gives what is called before and after each pass. An event says more than what
    and where: whether the pass had filters of its own then, which have decided;
    whether any filters were set since the event before, after which Python shows
    again what it has shown once; and how far outside of ``body`` the place is,
    as ``stacklevel=2`` says.
    """
    registry = {}  # where Python notes what it has shown, until filters are set
    set_since = False

    def look(ours=False):
        """``ours``: between two passes, where nothing that is set counts."""
        nonlocal set_since
        try:
            warnings.warn_explicit("", _Probe, "", 0, registry=registry)
        except _Probe:
            pass
        if "seen" not in registry:
            registry["seen"] = True
            set_since = set_since or not ours

    def moved():
        nonlocal set_since
        look()
        found, set_since = set_since, False
        return found

    def record(message, category, filename, lineno, file=None, line=None):
        if category is _Probe:
            return
        own = (warnings.filters, warnings.defaultaction) != (ours, filters[1])
        outside = _levels_outside(sys._getframe(1), body.__code__, filename, lineno)
        if vars(message) or not _SIMPLE.issuperset(map(type, message.args)):
            message = carried.copied(message, lambda live: live)
        said = message, filename, lineno, own, moved(), outside
        events.append(("warning", said))

    default = warnings.defaultaction
    with warnings.catch_warnings():
        # resetwarnings() tells the interpreter the filters changed, so what
        # an earlier piece in this process was shown is not remembered.
        warnings.resetwarnings()
        sent, warnings.defaultaction = filters
        warnings.filters[:] = [
            (
                action,
                None if message is None else re.compile(*message),
                (
                    category
                    if isinstance(category, type)
                    else _Named(category[1], (Warning,), {"wanted": category})
                ),
                None if module is None else re.compile(*module),
                lineno,
            )
            for action, message, category, module, lineno in sent
        ]
        ours = list(warnings.filters)
        warnings.showwarning = record
        try:
            yield look
            if set_since:
                events.append(("warning", None))
        finally:
            warnings.defaultaction = default


# --------------------------------------------------------------------------
# Random numbers (check 4)
# --------------------------------------------------------------------------


def _python_state(module):
    """What reads the state of ``random``: in its memory, and not with
    ``getstate()``, which makes a tuple of 625 numbers after every pass.

    The memory is a position, which every draw moves, and 624 numbers, all of
    which change when the position starts again. So it is enough to compare the
    position and a few of the numbers.
    """
    generator = module.random.__self__
    start = id(generator) + object.__basicsize__
    memory = (ctypes.c_uint32 * 625).from_address(start)
    return lambda: (memory[0], memory[200], memory[400], generator.gauss_next)


def _numpy_state(module):
    """What reads the state of ``numpy.random``."""
    last = [None, None, None]  # the generator's memory, its normal number, state

    def read():
        bits = module.random.mtrand._rand._bit_generator
        raw = None
        if type(bits).__name__ == "MT19937":
            # 624 numbers and a position, as above. A draw that only takes the
            # second normal number of a pair leaves them as they are.
            memory = memory_of(bits)
            raw = id(bits), memory[624], memory[200], memory[400]
            if raw == last[0] and not last[1]:
                return last[2]
        state = module.random.get_state(legacy=False)
        last[:] = raw, state.get("has_gauss"), repr(state.get("gauss"))
        key = state["state"].get("key") if raw is None else raw
        last[2] = (
            repr(state["state"]) if key is None else key,
            state.get("has_gauss"),
            state.get("gauss"),
        )
        return last[2]

    memories = {}

    def memory_of(bits):
        if id(bits) not in memories:
            start = bits.ctypes.state_address
            memories[id(bits)] = bits, (ctypes.c_uint32 * 625).from_address(start)
        return memories[id(bits)][1]

    return read


def _torch_state(module):
    generator = module.default_generator
    return lambda: generator.get_state().numpy().tobytes()


#: module -> (the package that holds the generator, what makes a function that
#: reads its state, the functions that seed it, what to write instead).
_GENERATORS = {
    "random": (
        "random",
        _python_state,
        ("seed", "setstate"),
        "random.Random(seed), or random.seed(seed)",
    ),
    "numpy": (
        "numpy.random",
        _numpy_state,
        ("seed", "set_state"),
        "numpy.random.default_rng(seed), or numpy.random.seed(seed)",
    ),
    "torch": (
        "torch",
        _torch_state,
        ("manual_seed", "set_rng_state", "seed"),
        "torch.manual_seed(seed)",
    ),
}


def _global_generators():
    """The generators there is one of in a process, by the package's name."""
    found = {"random": random.random.__self__}
    if "numpy" in sys.modules:
        found["numpy"] = importlib.import_module("numpy.random").mtrand._rand
        found["numpy bits"] = getattr(found["numpy"], "_bit_generator", None)
    if "torch" in sys.modules:
        found["torch"] = importlib.import_module("torch").default_generator
    return found


def _whole_states():
    """For each global generator, what returns a function that puts its state
    of now back."""
    found = [lambda: functools.partial(random.setstate, random.getstate())]
    for name, package in (("numpy", "numpy.random"), ("torch", "torch")):
        if name in sys.modules:
            module = importlib.import_module(package)
            found.append(functools.partial(_state_kept, name, module))
    return found


def _state_kept(name, module):
    if name == "numpy":
        return functools.partial(module.set_state, module.get_state())
    return functools.partial(
        module.default_generator.set_state, module.default_generator.get_state()
    )


def _seeder(package, name):
    """``random.seed`` or the like, which says when it was called."""
    place = importlib.import_module(_GENERATORS[package][0])
    function = getattr(place, name)
    if hasattr(function, "cx_called"):
        return function  # made for an earlier piece in this process

    @functools.wraps(function)
    def seed(*args, **kwargs):
        if seed.cx_called is not None:
            seed.cx_called(package)
        return function(*args, **kwargs)

    seed.cx_called = None
    return seed


def _is_seeder(value):
    return type(value) is types.FunctionType and "cx_called" in vars(value)


class _GlobalGenerators:
    """Whether a pass drew from a global generator it had not seeded."""

    def __init__(self, body, spaces, carried):
        used = {
            name.split(".")[0]
            for code in _codes(body.__code__)
            for name in code.co_names
        }
        loaded = {"numpy": "numpy" in sys.modules, "torch": "torch" in sys.modules}
        self._importing = False
        self._before = {}
        self._seeded = {}
        self._states = {}
        self._undo = []
        self._carried = carried
        self._spaces = list(spaces)
        for name, (holder, *_) in _GENERATORS.items():
            if name in used or loaded.get(name, True):
                with contextlib.suppress(ImportError):
                    importlib.import_module(holder)
                    self._watch(name)
        # What every import statement calls for a module that is not loaded.
        space = vars(importlib._bootstrap)
        self._set(space, "_find_and_load", self._loader(space["_find_and_load"]))

    def _loader(self, load):
        """A module may draw numbers when it is imported, as ``rich`` does. In
        the caller that has happened long ago: it is undone here."""

        def find_and_load(name, import_):
            if self._importing or name in sys.modules:
                return load(name, import_)
            self._importing = True
            try:
                states = [state() for state in _whole_states()]
                try:
                    return load(name, import_)
                finally:
                    for restore in states:
                        restore()
                    for package in ("numpy", "torch"):
                        if package in sys.modules and package not in self._states:
                            self._watch(package)
            finally:
                self._importing = False

        return find_and_load

    def _watch(self, name):
        """Look at this package's generator after each pass, and hear when it is
        seeded."""
        holder, state, functions, _ = _GENERATORS[name]
        try:
            self._states[name] = state(sys.modules.get(name))
            self._before[name] = self._states[name]()
        except AttributeError:  # its import failed half way
            self._states.pop(name, None)
            return
        place = sys.modules.get(holder)  # which looking at the state has imported
        seeders = {}
        for function in functions:
            self._set(vars(place), function, self._carried.seeder(name, function))
            seeder = getattr(place, function)
            self._set(vars(seeder), "cx_called", self._note)
            seeders[id(seeder.__wrapped__)] = seeder
        # ``from random import seed``: the function itself, not its module.
        also = {"torch": "torch.random", "numpy": "numpy.random.mtrand"}.get(name)
        spaces = [*self._spaces, *([vars(sys.modules.get(also))] if also else [])]
        for space in spaces:
            for known, value in list(space.items()):
                if id(value) in seeders:
                    self._set(space, known, seeders[id(value)])

    def _set(self, space, name, value):
        self._undo.append((space, name, space[name]))
        space[name] = value

    def restore(self):
        """A piece may run inside a pass of another one, which has its own."""
        for space, name, value in reversed(self._undo):
            space[name] = value

    def _note(self, name):
        # Seeding after drawing does not make the draw repeatable.
        if name not in self._seeded:
            self._seeded[name] = self._states[name]() == self._before[name]

    def check(self):
        """Called after each pass."""
        for name, state in self._states.items():
            now = state()
            if now != self._before[name] and not self._seeded.get(name, False):
                raise _Refused(
                    f"the loop draws random numbers from the global generator "
                    f"of `{_GENERATORS[name][0]}`, which every pass shares, so "
                    f"its numbers depend on the passes before it. Seed inside "
                    f"the loop, from the loop variable: "
                    f"{_GENERATORS[name][3]}. A library may have drawn them: "
                    f"scikit-learn's SVC and Lasso do in fit, unless they are "
                    f"given random_state=seed, and so does a torch DataLoader."
                )
            self._before[name] = now
        self._seeded.clear()


def _codes(code):
    """``code`` and the code of every function defined in it."""
    found = [code]
    for constant in code.co_consts:
        if isinstance(constant, types.CodeType):
            found += _codes(constant)
    return found


# --------------------------------------------------------------------------
# Values the loop was given (checks 5 and 6)
# --------------------------------------------------------------------------


class _Hash:
    """A file that keeps only a digest of what is written to it."""

    def __init__(self):
        self._hash = hashlib.blake2b(digest_size=16)

    def write(self, data):
        self._hash.update(data)
        return len(data)

    def digest(self):
        return self._hash.digest()


class _Digest(cloudpickle.Pickler):
    """Pickles a value into a digest.

    Unless ``whole``, objects of other types are left out and kept in
    ``others``, to be digested on their own: a list of models whose caches
    were filled in is not a changed list. Random generators always are, in
    ``generators``, whatever holds them.
    """

    def __init__(self, whole=False):
        self._sink = _Hash()
        super().__init__(self._sink, protocol=5)
        self._whole = whole
        self._seen = set()
        self._global = {id(value) for value in _global_generators().values()}
        self._top = None
        self.others = []
        self.generators = []

    def persistent_id(self, value):
        kind = type(value)
        if _is_collector(value):
            return "collector"
        if _is_seeder(value):
            return "global"
        if kind in _ATOMS or isinstance(value, _CODE):
            return None
        if id(value) in self._global or kind in _OUTPUT:
            return "global"  # watched by _GlobalGenerators, or has no state
        if value is not self._top and _is_generator(value):
            if id(value) not in self._seen:
                self._seen.add(id(value))
                self.generators.append(value)
            return "generator"
        package = _package(kind)
        if package == "pandas" and not _FRAMES.isdisjoint(
            base.__name__ for base in kind.__mro__
        ):
            digest, generators = _frame_digest(value)
            self.generators += generators
            return ("frame", digest)
        if (
            self._whole
            or isinstance(value, _CONTAINERS + (random.Random, pickle.PickleBuffer))
            or package in _CHECKED_PACKAGES
            and attribute_of(value, "state_dict") is None  # a torch module or optimizer
        ):
            return None
        if id(value) not in self._seen:
            self._seen.add(id(value))
            self.others.append(value)
        return ("other", kind.__qualname__)

    def reducer_override(self, value):
        if _is_tensor(value):
            reduced = _reduced_tensor(value)
            # Which a pickle leaves out, and ``backward()`` adds to.
            grad = value.grad if value.is_leaf else None
            return reduced if grad is None else (list, ((reduced, grad),))
        if type(value) is io.TextIOWrapper and hasattr(value.buffer, "getvalue"):
            with contextlib.suppress(OSError):  # a `for` is going through it
                return str, (value.tell(),)
            return str, (value.buffer.tell(),)
        return super().reducer_override(value)

    def of(self, value):
        self._top = value
        self.dump(value)
        return self._sink.digest()


def _frame_digest(value):
    """A digest of a pandas object's values, and the generators among them.

    Its pickle also says how its columns lie in memory, which reading it can
    change.
    """
    if hasattr(value, "columns"):
        parts = [value.iloc[:, i].array for i in range(value.shape[1])]
        parts += _labels(value.index) + _labels(value.columns)
    elif hasattr(value, "index") and hasattr(value, "array"):
        parts = [value.array, value.name, *_labels(value.index)]
    else:
        parts = _labels(value)
    parts.append(getattr(value, "attrs", None))
    plain = [
        part.to_numpy().copy() if type(part).__name__ == "NumpyExtensionArray" else part
        for part in parts
    ]
    pickler = _Digest(whole=True)
    return pickler.of(plain), pickler.generators


def _labels(index):
    """What a pandas index holds. A MultiIndex has no single array."""
    if hasattr(index, "levels"):
        levels = [level.array for level in index.levels]
        return [*levels, *index.codes, list(index.names)]
    return [index.array, list(index.names)]


def _state_of(value, depth=3):
    """``(digest, digest of the objects of other types in it, the type of the
    first of those, digests of the random generators in it)``. Of a value that
    cannot be pickled again, the same of its parts, ``depth`` levels down."""
    try:
        pickler = _Digest()
        digest, others, kind = pickler.of(value), None, None
        generators = pickler.generators
        if pickler.others:
            inner = _Digest(whole=True)
            others, kind = inner.of(pickler.others), type(pickler.others[0]).__name__
            generators = generators + inner.generators
        drawn = [_Digest(whole=True).of(generator) for generator in generators]
        return digest, others, kind, drawn
    except Exception:  # noqa: BLE001 - it arrived; that it does not leave is no change
        return _state_by_parts(value, depth)


def _state_by_parts(value, depth):
    if isinstance(value, dict):
        parts = [part for item in value.items() for part in item]
    elif isinstance(value, _CONTAINERS):
        parts = list(value)
    else:
        parts = [part for item in _attributes(value) for part in item]
    if not depth or _is_generator(value):
        return id(value), None, None, []
    found, others, drawn = [], [], []
    for part in parts:
        own, other, _, generators = _state_of(part, depth - 1)
        found.append(own)
        others.append(other)
        drawn += generators
    kind = type(value).__name__
    if isinstance(value, _CONTAINERS):
        return tuple(found), tuple(others), kind, drawn
    return kind, (tuple(found), tuple(others)), kind, drawn


def _attributes(value):
    """``[(name, value)]`` of an object of any class."""
    found = list(attribute_of(value, "__dict__", {}).items())
    for slot in copyreg._slotnames(type(value)):
        with contextlib.suppress(AttributeError):
            found.append((slot, object.__getattribute__(value, slot)))
    return found


def _values_to_watch(body, inputs, reached):
    """``[(what to call it, what gives it)]`` for everything the body was
    given: a variable can also be given another value."""

    found = [(f"`{name}`", value) for name, value in inputs]
    watched = []
    for name, value in body.__globals__.items():
        if not name.startswith("__") and not _is_seeder(value):
            watched.append(
                (f"the global `{name}`", functools.partial(body.__globals__.get, name))
            )
            found.append((f"the global `{name}`", value))
    for name, value in found:
        if isinstance(value, functools.partial):  # ``partial(out.append)``
            found += [(name, part) for part in (value.func, *value.args)]
        if isinstance(value, (types.BuiltinFunctionType, types.MethodType)):
            value = value.__self__  # ``push = out.append``
        if not isinstance(value, _CODE):
            watched.append((name, functools.partial(_itself, value)))
    for name, holder, attribute in reached.held:
        if any(holder is cell for cell in body.__closure__ or ()):
            continue  # the loop variable, which a helper reads
        give = functools.partial(getattr, holder, attribute, None)
        watched.append((name, give))
    return watched


def _itself(value):
    return value


def attribute_of(value, name, default=None):
    """``getattr`` of any object: a ``__getattr__`` may raise what it likes."""
    try:
        return getattr(value, name, default)
    except Exception:  # noqa: BLE001 - such as KeyError, of an ``AttrDict``
        return default


def _besides_iterators(item):
    """What is in an item, and in the iterators in it, but not how far those
    are: ``for key, group in ...: list(group)`` changes nothing."""
    found, pending = [], [item]
    while pending:
        value = pending.pop()
        if isinstance(value, collections.abc.Iterator):
            pending += gc.get_referents(value)
        elif type(value) is tuple:
            pending += value
        else:
            found.append(value)
    return found


def _is_generator(value):
    return _is_generator_type(type(value))


def _is_generator_type(kind):
    package = _package(kind)
    if package == "scipy":  # a sequence of scipy.stats.qmc, as Sobol
        return any(base.__name__ == "QMCEngine" for base in kind.__mro__)
    return issubclass(kind, random.Random) or (
        package in ("numpy", "torch") and kind.__name__ in ("Generator", "RandomState")
    )


def _installed(name):
    """Whether a module is Python's or an installed package's, not the user's."""
    file = getattr(sys.modules.get(name), "__file__", None) or ""
    return (
        name in sys.builtin_module_names
        or name == __name__
        or "site-packages" in file
        or "dist-packages" in file
        or file.startswith(os.path.dirname(os.__file__))
    )


_KEPT_BY_A_FUNCTION = {
    "__defaults__": "a default argument",
    "__kwdefaults__": "a default argument",
    "__dict__": "an attribute",
}


class _Reached:
    """What the loop, and the user's own functions and objects it uses, reach.

    Libraries are not searched: one may keep a generator of its own whose
    draws do not matter (``tempfile``).
    """

    def __init__(self, body, inputs):
        #: ``[(what to call it, generator)]``: random generators a pass can draw
        #: from. A piece starts from a copy of each, in the same state, so the
        #: pieces would repeat each other's numbers.
        self.generators = []
        #: The namespaces of the user's functions.
        self.spaces = [body.__globals__]
        #: Functions and classes of the script or the notebook.
        self.defined = []
        #: ``[(what to call it, holder, attribute)]``: what they keep.
        self.held = []
        seen = {id(value) for value in _global_generators().values()}
        todo = [(body, "the loop", "")] + [(v, f"`{n}`", "") for n, v in inputs]
        while todo:
            value, name, user = todo.pop()
            if id(value) in seen:
                continue
            seen.add(id(value))
            if _is_generator(value):
                used = user and not name.startswith("a generator in")
                called = name + (f", which {user} uses," if used else "")
                self.generators.append((called, value))
            else:
                todo += [(v, called, name) for called, v in self._parts(value, name)]

    def _parts(self, value, name):
        kind = type(value)
        if isinstance(value, (types.FunctionType, type)):
            if value.__module__ == "__main__":
                self.defined.append(value)
            elif _installed(value.__module__):
                return []
        if kind is types.MethodType:
            return [(name, value.__func__), (name, value.__self__)]
        if kind is types.BuiltinFunctionType:
            owner = value.__self__
            return [] if isinstance(owner, types.ModuleType) else [(name, owner)]
        if kind is functools.partial:
            held = [value.func, *value.args, *value.keywords.values()]
            return [(name, part) for part in held]
        if kind is types.FunctionType:
            return self._used(value)
        if isinstance(value, type):
            held = list(vars(value).items())
            for attribute, one in held:
                special = attribute.startswith("_") and attribute.endswith("_")
                if not (special or callable(one) or hasattr(type(one), "__get__")):
                    called = f"`{attribute}` of the class `{value.__name__}`"
                    self.held.append((called, value, attribute))
            held = [(n, attribute_of(v, "__func__", v)) for n, v in held]
            return [(f"`{n}`", v) for n, v in held] + [(name, value.__base__)]
        if isinstance(value, (list, tuple, dict)) and len(value) <= 100:
            held = value.values() if isinstance(value, dict) else value
            name = name.removeprefix("a generator in ")
            return [(f"a generator in {name}", v) for v in held]
        held = _attributes(value) if kind not in _ATOMS else []
        if held:
            if _installed(str(kind.__module__)):
                # Given by the user: ``ShuffleSplit(random_state=generator)``.
                return [(f"`{n}`", v) for n, v in held if _is_generator(v)]
            return [(f"`{n}`", v) for n, v in held] + [(name, kind)]
        return []

    def _used(self, function):
        names = {n for code in _codes(function.__code__) for n in code.co_names}
        space = function.__globals__
        self.spaces.append(space)
        used = [(n, space[n]) for n in names if n in space]
        for _, module in list(used):
            if isinstance(module, types.ModuleType) and not _installed(module.__name__):
                self.spaces.append(vars(module))
                used += [(n, vars(module)[n]) for n in names if n in vars(module)]
        for attribute, what in _KEPT_BY_A_FUNCTION.items():
            if getattr(function, attribute):
                name = f"{what} of `{function.__name__}`"
                self.held.append((name, function, attribute))
        used += (function.__kwdefaults__ or {}).items()
        used += [("a default argument", v) for v in function.__defaults__ or ()]
        for variable, cell in zip(
            function.__code__.co_freevars, function.__closure__ or ()
        ):
            with contextlib.suppress(ValueError):
                used.append((variable, cell.cell_contents))
                user = function.__name__
                name = f"`{variable}`, which `{user}` uses,"
                self.held.append((name, cell, "cell_contents"))
        return [(n if " " in n else f"`{n}`", v) for n, v in used]


def _define_in_main(defined):
    """Make the script's functions and classes attributes of ``__main__``,
    which is not the script here. ``pickle``, and so ``torch.save`` and a
    process pool, finds them there by name."""
    # Not an ``import`` statement: the key of a job, and what is shipped with
    # it, follow those, and would take in the user's whole script.
    main = importlib.import_module("__main__")
    for value in defined:
        if "." not in value.__qualname__:
            setattr(main, value.__qualname__, value)


def _states(watched):
    """What :func:`_check_unchanged` compares. An object that has several
    names is looked at once."""
    found, states = {}, []
    for name, give in watched:
        value = give()
        if isinstance(value, _CODE):  # which function or class it is, only
            found[id(value)] = value, (id(value), None, None, [])
        if id(value) not in found:
            found[id(value)] = value, _state_of(value)
        states.append(found[id(value)][1])
    return states


def _check_unchanged(watched, before, events):
    for (name, give), old, new in zip(watched, before, _states(watched)):
        value = give()
        itself = _is_generator(value)
        if new[3] != old[3] or (itself and new != old):
            where = name if itself else f"a generator in {name}"
            raise _Refused(
                f"the loop draws random numbers from {where} (a "
                f"{type(value).__name__}), which was made before the loop. Each "
                f"piece of the loop has its own copy of it, so the pieces would "
                f"repeat each other's numbers. Make one in every pass, from the "
                f"loop variable: rng = numpy.random.default_rng(i)."
            )
        if new[0] != old[0]:
            raise _Refused(
                f"the loop changes {name} (a {type(value).__name__}), which "
                f"was made before the loop. Each piece of the loop has its own "
                f"copy, so the change would be lost. Make the object inside "
                f"the loop, or collect the new values: append them to a list, "
                f"or write them to a new array."
            )
        if new[1] != old[1]:
            events.append(
                (
                    "lost",
                    f"the loop changed {name} (a {new[2]}), which was made "
                    "before the loop. Each piece of the loop has its own copy, "
                    "so the change is lost: it is not in the object after the "
                    "loop, and other pieces did not see it. Create the object "
                    "inside the loop, or collect what you need from it. If it "
                    "only filled in a cache, nothing is wrong.",
                )
            )


# --------------------------------------------------------------------------
# What the loop collects into, reached in another way (check 3)
# --------------------------------------------------------------------------


_AN_ITEM = "an item the loop goes over"


def _reads_a_collector(name, route="another object"):
    return (
        f"the loop collects into `{name}`, and also reaches it through {route} "
        f"and uses it. A pass cannot see what other passes collected. Collect "
        f"into a list, dict or array that nothing else in the loop reads."
    )


def _use(self, *args, **kwargs):
    """Every operation of a :class:`_Collector`."""
    state = object.__getattribute__(self, "_state")
    state["used"] = state["used"] or state["armed"]
    raise _Refused(_reads_a_collector(state["name"]))


class _Collector:
    """In a pass, in the place of an object the loop collects into.

    ``results = self.results`` is common and harmless while the loop uses only
    the rest of ``self``. So the object is not refused when it is sent, but
    when a pass uses it: a use raises, and is remembered in case the pass
    catches that. ``x is None`` and ``isinstance`` cannot be seen. While it is
    not ``armed``, clustrix's own look at the inputs is no use.
    """

    __slots__ = ("_state",)

    def __init__(self, name):
        state = {"name": name, "armed": False, "used": False, "route": _AN_ITEM}
        object.__setattr__(self, "_state", state)

    def __getattribute__(self, attribute):
        if attribute == "__class__":
            return _Collector
        state = object.__getattribute__(self, "_state")
        if state["armed"]:
            _use(self)
        if attribute.startswith("__"):
            return object.__getattribute__(self, attribute)
        raise AttributeError(_reads_a_collector(state["name"]))

    def __reduce_ex__(self, protocol):
        state = object.__getattribute__(self, "_state")
        return _use(self) if state["armed"] else (_Collector, (state["name"],))

    # Python and NumPy look these up on the class. Without them NumPy would
    # make an array of one object, and say nothing.
    for _name in """
        len length_hint bool iter next reversed contains getitem setitem delitem
        eq ne lt le gt ge hash str repr format bytes int float complex index
        round trunc floor ceil neg pos abs invert call enter exit setattr delattr
        dir sizeof copy deepcopy fspath buffer array array_ufunc array_function
        array_namespace torch_function dataframe dlpack arrow_c_array
        arrow_c_stream
        add sub mul matmul truediv floordiv mod divmod pow lshift rshift and xor or
        radd rsub rmul rmatmul rtruediv rfloordiv rmod rdivmod rpow rlshift
        rrshift rand rxor ror
        iadd isub imul imatmul itruediv ifloordiv imod ipow ilshift irshift iand
        ixor ior
    """.split():
        locals()[f"__{_name}__"] = _use
    del _name
    __array_interface__ = property(_use)
    __array_struct__ = property(_use)


def _is_collector(value):
    # By name: a loop in a pass of another one has this module twice.
    kind = type(value)
    return (kind.__module__, kind.__name__) == (__name__, "_Collector")


@contextlib.contextmanager
def _in_the_place_of(names, module, spaces, carried):
    """The stand-ins of the global variables ``names`` of ``module``, which the
    loop collects into, are in the namespaces ``spaces`` that are its own."""
    spaces = [space for space in spaces if space.get("__name__") == module]
    imported = sys.modules.get(module)
    if module != "__main__" and imported is not None:
        spaces.append(vars(imported))
    before = [(s, name, s[name]) for s in spaces for name in names if name in s]
    try:
        for space, name, _ in before:
            space[name] = carried.find(("collector", name), {})
        yield
    finally:
        for space, name, value in reversed(before):
            space[name] = value


def _arm(stand_ins, armed):
    for value in stand_ins:
        object.__getattribute__(value, "_state")["armed"] = armed


class _Meets(cloudpickle.Pickler):
    """Whether pickling a value comes to ``wanted``."""

    def __init__(self, wanted):
        super().__init__(_Hash(), protocol=5)
        self._wanted = wanted
        self.met = False

    def persistent_id(self, value):
        self.met = self.met or value is self._wanted
        return "collector" if _is_collector(value) else None


def _check_not_used(stand_ins, body, given):
    """Refuse the loop if a pass used one of ``stand_ins``."""
    for wanted in stand_ins:
        state = object.__getattribute__(wanted, "_state")
        if not state["used"]:
            continue
        found = [(f"`{name}`", value) for name, value in given]
        found += [
            (f"the global `{name}`", body.__globals__[name])
            for name in body.__code__.co_names
            if name in body.__globals__
        ]
        for route, value in found:
            meets = _Meets(wanted)
            with contextlib.suppress(Exception):
                meets.dump(value)
            if meets.met:
                raise _Refused(_reads_a_collector(state["name"], route))
        raise _Refused(_reads_a_collector(state["name"], state["route"]))


# --------------------------------------------------------------------------
# What goes to a piece and comes back
# --------------------------------------------------------------------------


def _has_no_state(value):
    """Whether ``value`` is nothing but itself: ``object()``, or an instance
    of a plain class without attributes, such as a marker for "missing"."""
    kind = type(value)
    if kind is object:
        return True
    if not (
        kind.__new__ is object.__new__
        and kind.__reduce_ex__ is object.__reduce_ex__
        and kind.__reduce__ is object.__reduce__
        and getattr(kind, "__getstate__", None) is getattr(object, "__getstate__", None)
        and kind.__flags__ & 1 << 9  # made by a class statement
    ):
        return False
    slots = copyreg._slotnames(kind)
    size = object.__basicsize__ + (2 + len(slots)) * struct.calcsize("P")
    if kind.__basicsize__ > size:
        return False  # a base class written in C has fields of its own
    for name in slots:
        with contextlib.suppress(AttributeError):
            object.__getattribute__(value, name)
            return False
    return not kind.__dictoffset__ or not object.__getattribute__(value, "__dict__")


def _is_tensor(value):
    # Looked up on the type: a stand-in counts every look at itself as a use.
    return hasattr(type(value), "untyped_storage")


def _in_memory(tensor):
    """The numbers of a tensor as they are in memory. ``x.conj()`` and the
    imaginary part of it are views that only say that a sign is another."""
    value = tensor.detach()
    if value.is_conj():
        value = value.conj()
    return value._neg_view() if value.is_neg() else value


def _as_array(value):
    """A NumPy view of the memory of an array or a CPU tensor, or None."""
    numpy = sys.modules.get("numpy")
    if numpy is None:
        return None
    if _is_tensor(value):
        if value.device.type != "cpu" or value.is_sparse:
            return None
        value = _in_memory(value)
        if str(value.dtype) == "torch.bfloat16":  # which NumPy does not have
            value = value.view(importlib.import_module("torch").int16)
        return value.numpy()
    if issubclass(type(value), (numpy.ndarray, memoryview)):
        return numpy.asarray(value)
    return None


def shares_memory(one, other):
    """Whether a write to one array or tensor can be seen in the other."""
    if _is_tensor(one) and _is_tensor(other) and one.device.type != "cpu":
        starts = [value.untyped_storage().data_ptr() for value in (one, other)]
        return starts[0] == starts[1]
    one, other = _as_array(one), _as_array(other)
    if one is None or other is None:
        return False
    numpy = importlib.import_module("numpy")
    if not numpy.may_share_memory(one, other):
        return False
    try:
        return numpy.shares_memory(one, other, max_work=10_000)
    except RuntimeError:  # too many strides to tell
        return True


def _layout(value):
    """``(address, shape, strides in bytes, size of an element)`` of an array
    or a tensor, or None."""
    if _is_tensor(value):
        if str(value.layout) != "torch.strided":
            return None
        size = value.element_size()
        strides = tuple([stride * size for stride in value.stride()])
        return value.data_ptr(), tuple(value.shape), strides, size
    if type(value) is memoryview:
        value = _as_array(value)
    kind = type(value)
    if hasattr(kind, "__array_interface__") and hasattr(kind, "strides"):
        address = value.__array_interface__["data"][0]
        return address, value.shape, value.strides, value.itemsize
    return None


def _extent(value):
    """Where the memory of an array or a tensor begins and ends, or None."""
    layout = _layout(value)
    if layout is None or 0 in layout[1]:
        return None
    low, shape, strides, size = layout
    high = low + size
    for length, stride in zip(shape, strides):
        if stride < 0:
            low += stride * (length - 1)
        else:
            high += stride * (length - 1)
    return low, high


def _memory_of(value):
    """Where the memory is of a data frame, one of pandas' own arrays, a sparse
    matrix, an ``array.array`` or a bytearray."""
    kind = type(value)
    if kind is array.array or kind is bytearray:
        size = len(value) * getattr(value, "itemsize", 1)
        if not size:
            return []
        start = ctypes.addressof(ctypes.c_char.from_buffer(value))
        return [(start, start + size)]
    if _package(kind) == "pandas":
        arrays = value._mgr.arrays if hasattr(value, "_mgr") else [value]
        names = ("_ndarray", "_data", "_mask")  # the last two of ``Int64``
        parts = [attribute_of(one, name, None) for one in arrays for name in names]
        parts += arrays
    elif _package(kind) == "scipy" and hasattr(kind, "nnz"):
        parts = list(vars(value).values())
    else:
        return []
    return [extent for extent in map(_extent, parts) if extent is not None]


def _elements(value):
    """What is in a dict, a list, an array of objects or an object."""
    if isinstance(value, dict):
        return list(value.values())
    if isinstance(value, (list, tuple, collections.deque)):
        return list(value)
    if hasattr(type(value), "__array_interface__"):
        return value.ravel().tolist() if value.dtype.hasobject else []
    return [*attribute_of(value, "__dict__", {}).values()]


#: Nothing in these can be changed, or leads to anything.
_LEAVES = (type, types.ModuleType, types.CodeType, logging.Logger)


_BUILT_IN = frozenset({list, tuple, dict, set})
#: Objects of these packages that nothing changes.
_CONSTANT = frozenset({"datetime", "decimal", "fractions", "pathlib", "re"})


def is_constant(value):
    kind = type(value)
    if kind in _ATOMS or kind in _BUILT_IN or isinstance(value, _LEAVES):
        return kind not in _BUILT_IN
    if kind is types.BuiltinFunctionType:
        return isinstance(value.__self__, (types.ModuleType, type(None)))
    if kind is types.FunctionType:
        return not (
            value.__closure__
            or value.__defaults__
            or value.__kwdefaults__
            or value.__dict__
        )
    if _package(kind) == "numpy" and hasattr(kind, "item"):
        return not hasattr(kind, "setflags") and not _is_record(value)
    return _package(kind) in _CONSTANT


def parts_of(value):
    """What ``value`` refers to that can lead to data: its elements and
    attributes, and the variables and defaults of a function. Of an array that
    is a view, what it is a view of."""
    kind = type(value)
    if kind in _BUILT_IN:
        found = [*value, *value.values()] if kind is dict else list(value)
        return [part for part in found if type(part) not in _ATOMS]
    if kind in _ATOMS or isinstance(value, _LEAVES) or kind is _GROUP:
        return []
    if kind is types.FunctionType:
        found = [*(value.__closure__ or ()), *(value.__defaults__ or ())]
        return found + [value.__kwdefaults__, value.__dict__]
    if hasattr(kind, "__array_interface__") and hasattr(kind, "strides"):
        if value.base is not None:
            return [value.base]
        return value.ravel().tolist() if value.dtype.hasobject else []
    if _is_tensor(value):
        return []
    if _package(kind) == "pandas" and hasattr(value, "_mgr"):
        return _cells_of(value)
    found = gc.get_referents(value)
    return [] if _ATOMS.issuperset(map(type, found)) else found


def _cells_of(value):
    """What is in the cells of a pandas object that has objects in them: a
    list is also in the table that a row or a group was made from."""
    if hasattr(value, "columns"):
        columns = [value.iloc[:, i] for i in range(value.shape[1])]
    else:
        columns = [value]
    found = [
        column.array
        for column in columns
        if str(getattr(column, "dtype", None)) == "object"
    ]
    return [cell for cells in found for cell in cells if type(cell) not in _ATOMS]


class Carried:
    """The objects that keep their identity between the caller and a piece.

    Python finds ``np.nan`` in a dict, and a marker with ``is``, only because
    it is the same object; a pickle makes another one. Such objects cross as
    a persistent id, a tuple whose first word says how to find them:

    * ``attribute``: of a module; ``stream``, ``generator``, ``seeder``: what a
      process has one of; ``piece``: of this file;
    * ``known``: by a number the caller gave it; ``new``: made in the piece;
    * ``collector``: what the loop collects into. A piece gets a stand-in;
    * ``variable``: the cell of a variable the loop collects into, which a
      function reads. A piece gets one that holds the stand-in;
    * ``captured``: an item of the loop, as it was when it was yielded;
    * ``group``: a group of ``itertools.groupby``, which is empty as soon as
      the next is asked for; what it held is sent.

    The caller has one of these for a call, and each piece makes its own.
    """

    def __init__(self, in_caller):
        self.in_caller = in_caller
        #: id -> (the object, its persistent id)
        self.ids = {}
        #: number -> the object; a piece has numbers of its own.
        self.known = {}
        self._numbers = itertools.count() if in_caller else itertools.count(-1, -1)
        self._numbered = {}  # of the functions and classes in ``known``, by id
        #: What is collected into, by name; in a piece, the stand-ins.
        self.collectors = {}
        #: The cells of the variables they are in, by name.
        self.variables = {}
        #: type -> what to do with a value of it, or None.
        self.kinds = {}
        #: The attributes of modules that have no state, and how many modules
        #: there were when they were looked for.
        self._markers = {}
        self._modules = 0
        #: id -> the persistent id of an object that had no state, and those.
        self._marked = {}
        #: The arrays and tensors collected into, with the name of each.
        self._memory = []
        #: The name of each object collected into that has memory, such as a
        #: column of a data frame, and where that is.
        self._stores = []
        self._kept = []
        self._seeders = {}
        #: id -> the number of the global variables of a function.
        self._spaces = {}
        #: The standard streams that there were when it was made.
        self._streams = {}
        # Each is named here: a job has only the functions this code names.
        ours = (_made_error, _with_attributes, _cached, _as_tensor, _as_record)
        ours += (_as_view, _filled, _dressed, _with_parts, self._arrived)
        ours += (_filled_enum, _made_function, _as_file)
        self._ours = {f.__name__: f for f in ours}
        for name, function in self._ours.items():
            self._name(function, "piece", name)
        for name in ("stdin", "stdout", "stderr"):
            self._streams[name] = getattr(sys, name)
            for stream in (getattr(sys, name), getattr(sys, f"__{name}__")):
                if stream is not None:
                    self._name(stream, "stream", name)
        if in_caller:
            self._one_in_a_process()

    def _name(self, value, *pid):
        self.ids[id(value)] = value, pid
        return pid

    def _one_in_a_process(self):
        for name, generator in _global_generators().items():
            if generator is not None:
                self._name(generator, "generator", name)
        for package, (holder, _, seeders, _) in _GENERATORS.items():
            module = sys.modules.get(holder)
            for name in seeders if module is not None else ():
                self._name(getattr(module, name), "seeder", package, name)

    def collect(self, name, value, depth):
        """Say that the loop collects into ``value``, called ``name``, and
        changes what is in it down to ``depth``."""
        self.collectors[name] = value
        self.kinds.clear()
        inside = [value]
        for level in range(depth + 1):
            held = []
            for one in inside:
                if is_constant(one):
                    continue
                self.ids.setdefault(id(one), (one, ("collector", name)))
                self._stores += [(name, *part) for part in _memory_of(one)]
                if _extent(one) is not None:
                    self._stores.append((name, *_extent(one)))
                    self._memory.append((name, one, *_extent(one)))
                elif level < depth:
                    held += _elements(one)
            inside = held

    def collect_variable(self, name, cell):
        """Say that the loop collects into the variable of this cell."""
        self.variables[name] = cell
        self._name(cell, "variable", name)

    def collected(self, value):
        """The persistent id of the collector that ``value`` is, or whose
        memory it shares."""
        found = self.ids.get(id(value))
        if found is not None and found[1] and found[1][0] == "collector":
            return found[1]
        extent = _extent(value) if self._memory else None
        if extent is not None:
            for name, into, low, high in self._memory:
                if extent[0] < high and low < extent[1] and shares_memory(value, into):
                    return "collector", name
        return None

    def stored(self, value):
        """The name of the object collected into that may show in ``value``, such
        as a data frame in a column of it, or None; for two arrays,
        :meth:`collected` says it exactly."""
        if not self._stores or self.collected(value):
            return None
        own = _extent(value)
        for low, high in [own] if own else _memory_of(value):
            for name, start, end in self._stores:
                if low < end and start < high:
                    return name
        return None

    # What is to be done with the values of a type. Each gives a persistent
    # id, or None to pickle the value.

    def handler(self, kind):
        found = self.kinds[kind] = self._handler(kind)
        return found

    def _handler(self, kind):
        if kind is float:
            return self._float
        if kind is _GROUP:
            return self._group
        if kind is Captured:
            return lambda item: ("captured", item.data, item.buffers, item.refs)
        if self.collectors and self.in_caller:
            if kind in (types.BuiltinFunctionType, types.MethodType):
                return lambda value: self.collected(value.__self__)
            if kind.__name__ in _DICT_VIEWS:  # its ``mapping`` is a proxy of the dict
                return lambda value: self.collected(gc.get_referents(value.mapping)[0])
            if kind is memoryview or hasattr(kind, "__array_interface__"):
                return self.collected
            if hasattr(kind, "untyped_storage"):
                return self.collected
        return self._marker if kind.__new__ is object.__new__ else None

    def _float(self, value):
        if value == value:
            return None
        for name in ("numpy", "math"):
            if getattr(sys.modules.get(name), "nan", None) is value:
                return self._name(value, "attribute", name, "nan")
        return self._number(value, float)

    def _group(self, value):
        return self._name(value, "group", next(self._numbers), list(value))

    def _marker(self, value):
        if not _has_no_state(value):
            return None  # also one that has been given attributes since
        if id(value) in self._marked:
            return self._marked[id(value)]
        if self._modules != len(sys.modules):
            self._modules = len(sys.modules)
            self._markers = _markers_of_modules()
        found = self._markers.get(id(value))
        if found is not None:
            return self._mark(value, "attribute", *found)
        return self._number(value, type(value))

    def _number(self, value, kind):
        word = "known" if self.in_caller else "new"
        number = next(self._numbers)
        self.known[number] = value
        name = self._name if kind is float else self._mark
        return name(value, word, number, kind)

    def sent_definition(self, value, reduced):
        """``reduced``, with a number for a function or a class of the caller's:
        one that comes back is then the caller's own, and not a copy that takes
        the place of what the caller's class has."""
        make, given, state, *_, fill = reduced
        number = self._numbered.setdefault(id(value), next(self._numbers))
        self.known[number] = value
        space = None
        if type(value) is types.FunctionType:
            space = self._spaces.setdefault(id(value.__globals__), number + 0.5)
            self.known[space] = value.__globals__
        # Looked up: ``self._arrived`` is another object every time.
        arrived = self._ours["_arrived"]
        return make, given, (number, space, state, fill), None, None, arrived

    def _arrived(self, value, state):
        number, space, state, fill = state
        fill(value, state)
        self.known[number] = value
        self._name(value, "known", number, None)
        if space is not None:
            self.known[space] = value.__globals__
            self._name(value.__globals__, "known", space, None)

    def _mark(self, value, *pid):
        self._marked[id(value)] = pid
        self._kept.append(value)
        return pid

    def find(self, pid, made):
        """The object with this persistent id. ``made``: those of one piece."""
        word, *what = pid
        if word == "known" and not self.in_caller and what[0] not in self.known:
            self.known[what[0]] = _another(what[1])
            name = self._name if what[1] is float else self._mark
            name(self.known[what[0]], *pid)
        if word == "known":
            return self.known[what[0]]
        if word == "new":
            return made.setdefault(what[0], _another(what[1]))
        if word == "collector":
            if not self.in_caller and what[0] not in self.collectors:
                self.collectors[what[0]] = _Collector(what[0])
            return self.collectors[what[0]]
        if word == "variable":
            if what[0] not in self.variables:
                stand_in = self.find(("collector", *what), made)
                self.collect_variable(*what, types.CellType(stand_in))
            return self.variables[what[0]]
        if word == "group":  # twice in an item, it is still one iterator
            return made.setdefault(("group", what[0]), iter(what[1]))
        if word == "captured":
            return Captured(*what)
        if word == "piece":
            return self._ours[what[0]]
        if word == "attribute":
            found = getattr(importlib.import_module(what[0]), what[1])
        elif word == "stream":
            found = self._streams[what[0]]
        elif word == "seeder":
            found = self.seeder(*what)
        else:
            importlib.import_module(what[0].split()[0])
            found = _global_generators()[what[0]]
        name = self._mark if _has_no_state(found) else self._name
        name(found, *pid)
        return found

    def seeder(self, package, name):
        """The one :func:`_seeder` of this function in the piece."""
        key = package, name
        return self._seeders.setdefault(key, _seeder(*key))

    def opened(self, data):
        """What :class:`Sender` wrote."""
        return _loaded(data, self)

    def copied(self, value, otherwise):
        """``value`` as it is now, for an event that is sent later; what
        ``otherwise`` makes of it if it cannot be sent."""
        try:
            return self.opened(sent(value, self))
        except Exception:  # noqa: BLE001 - reported when the events are sent
            return otherwise(value)


#: Types of most of what is pickled, that never have a persistent id.
_PLAIN = frozenset({str, int, bool, type(None), tuple, bytes})
_GROUP = type(next(itertools.groupby("a"))[1])
_DICT_VIEWS = frozenset({"dict_keys", "dict_values", "dict_items"})


def _another(kind):
    return float("nan") if kind is float else object.__new__(kind)


def _markers_of_modules():
    """``{id: (module, name)}`` of the objects without state that a process
    which imports the module has as well."""
    by_value = {module for module in cloudpickle.list_registry_pickle_by_value()}
    found = {}
    for module_name, module in list(sys.modules.items()):
        if module_name in ("__main__", "__mp_main__") or module_name in by_value:
            continue
        if not isinstance(module, types.ModuleType):
            continue
        for name, value in list(vars(module).items()):
            if type(value).__new__ is object.__new__ and _has_no_state(value):
                found.setdefault(id(value), (module_name, name))
    return found


class _Opener(pickle.Unpickler):
    """Reads what :class:`Sender` wrote."""

    def __init__(self, data, carried, buffers=(), refs=()):
        super().__init__(io.BytesIO(data), buffers=buffers)
        self._carried = carried
        self._refs = refs
        self._made = {}

    def persistent_load(self, pid):
        if pid[0] == "ref":
            return self._refs[pid[1]]
        return self._carried.find(pid, self._made)


def _loaded(data, *more):
    load = _Opener(data, *more).load
    return _without_warnings(load) if b"itertools" in data else load()


def _without_warnings(function, *arguments):
    """Python 3.12 and 3.13 warn that 3.14 cannot pickle ``itertools``."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return function(*arguments)


class Captured:
    """An item of the loop, pickled when the iterator yielded it."""

    def __init__(self, data, buffers, refs):
        self.data = data
        #: The large buffers of arrays, and the classes and functions in it.
        self.buffers = buffers
        self.refs = refs
        self.reaches = None
        self.generators = False

    def __eq__(self, other):
        return vars(self) == vars(other)

    def opened(self, carried):
        buffers = map(bytearray, self.buffers)  # a pass may write to its array
        return _loaded(self.data, carried, buffers, self.refs)


def _made_error(kind, builtin, given, arguments):
    """An exception of class ``kind``, without calling its own ``__init__``:
    that may take other arguments than ``error.args``, or format them again."""
    try:
        error = builtin.__new__(kind, *given)
        builtin.__init__(error, *given)
    except TypeError:  # not what the built-in class takes either
        error = BaseException.__new__(kind)
    object.__setattr__(error, "args", arguments)
    return error


def _with_attributes(value, attributes):
    for name, attribute in attributes.items():
        # Past a ``__setattr__`` of its own that refuses attributes. Some of
        # the fields of a built-in exception can only be read.
        with contextlib.suppress(AttributeError, TypeError):
            object.__setattr__(value, name, attribute)


def _as_tensor(data, dtype, shape, strides, conjugate, negative, requires_grad):
    torch = importlib.import_module("torch")
    if len(data):
        # A copy, or its storage could not be resized.
        flat = torch.frombuffer(data, dtype=dtype).clone()
    else:
        flat = torch.empty(0, dtype=dtype)
    value = flat.as_strided(shape, strides) if flat.numel() else flat.reshape(shape)
    if negative:
        value = value._neg_view()
    if conjugate:
        value = value.conj()
    if value._is_view():
        value = value.detach()  # from ``flat``, which nobody has
    return value.requires_grad_(requires_grad)


def _as_view(data, format, shape):
    view = memoryview(data)
    return view.cast(format, shape) if shape else view.cast(format)


def _as_record(array):
    return array[0]


def _filled(cell, contents):
    cell.cell_contents = contents[0]


_NO_FILE = "<dynamic-code>"


class _Bare:
    """A function without what it holds, which :func:`_dressed` adds."""

    def __init__(self, function):
        code, space, name = function.__code__, function.__globals__, function.__name__
        cells = tuple([types.CellType() for _ in code.co_freevars])
        self.function = types.FunctionType(code, space, name, None, cells)
        self.function.__module__ = function.__module__


def _dressed(bare, closure):
    return _made_function(bare.__code__, bare.__globals__, closure)


def _made_function(code, space, closure):
    return types.FunctionType(code, space, code.co_name, None, closure)


def _with_parts(function, parts):
    for name, value in parts.items():
        setattr(function, name, value)


#: What a function has besides its code, its variables and its attributes.
_OF_A_FUNCTION = (
    *("__name__", "__qualname__", "__module__", "__doc__"),
    *("__defaults__", "__kwdefaults__", "__annotations__"),
)


def _parts_of_function(function):
    """For :func:`_with_parts`."""
    parts = {name: getattr(function, name) for name in _OF_A_FUNCTION}
    return {**parts, "__dict__": vars(function).copy()}


def _cached(function, parameters):
    return functools.lru_cache(**parameters)(function)


def _sent_by_value(function):
    """Whether no other process can import ``function``."""
    module = function.__module__
    if module == "__main__" or module in cloudpickle.list_registry_pickle_by_value():
        return True
    found = sys.modules.get(module)
    for name in function.__qualname__.split("."):
        found = getattr(found, name, None)
    return found is not function


def _package(kind):
    """Where a class is from. In Cython a function's class has a descriptor
    for ``__module__``, and not a name."""
    return str(kind.__module__).partition(".")[0]


def _made_by_statement(kind):
    """The classes of ``kind`` that a class statement made."""
    return [c for c in kind.__mro__ if c.__flags__ & 1 << 9]


#: The formats that ``memoryview.cast`` can make.
_NATIVE = frozenset("cbB?hHiIlLqQnNfd")


def _reduced_view(view):
    """A memoryview of a copy of these bytes. (Cloudpickle makes it ``bytes``.)"""
    if view.format.strip("@") not in _NATIVE:
        raise _Unknown
    data = view.tobytes() if view.readonly else bytearray(view.tobytes())
    shape = view.shape if view.nbytes and view.ndim != 1 else ()
    return _as_view, (data, view.format, shape)


class Sender(cloudpickle.Pickler):
    """Pickles what goes to a piece, and what it sends back.

    ``careful``: an attribute of an exception that cannot be sent is left out,
    with a note. ``links``: an exception takes those it is chained to along.
    """

    def __init__(self, sink, carried, buffer_callback=None, careful=False, links=True):
        super().__init__(sink, protocol=5, buffer_callback=buffer_callback)
        self._carried = carried
        self._ids = carried.ids
        self._kinds = carried.kinds
        self._handler = carried.handler
        self._careful = careful
        self._links = links

    def persistent_id(self, value):
        if type(value) in _PLAIN:
            return None
        found = self._ids.get(id(value))
        if found is not None:
            return found[1]
        kind = type(value)
        handler = self._kinds[kind] if kind in self._kinds else self._handler(kind)
        return None if handler is None else handler(value)

    def reducer_override(self, value):
        if _is_collector(value):
            if any(value is own for own in self._carried.collectors.values()):
                _use(value)  # collecting one is a use of it
            # Of a loop around this one.
            state = object.__getattribute__(value, "_state")
            return type(value), (state["name"],)
        if _is_tensor(value):
            if value.grad_fn is not None:
                raise _Refused(
                    "it is part of an autograd graph, which stays in this process. "
                    "Compute it inside the loop, or give the loop tensor.detach()."
                    if self._carried.in_caller
                    else "a collected tensor is part of an autograd graph, which "
                    "cannot leave the piece. Collect tensor.detach(), or "
                    "tensor.item() for a number."
                )
            return _reduced_tensor(value)
        if isinstance(value, BaseException):
            return self._reduced_error(value)
        kind = type(value)
        if kind is types.FunctionType:
            return self._reduced_function(value)
        if kind is types.CellType:
            return _reduced_cell(value)
        if kind is functools._lru_cache_wrapper and _sent_by_value(value):
            reduced = _cached, (value.__wrapped__, value.cache_parameters())
            if not self._carried.in_caller:
                return reduced
            return self._carried.sent_definition(
                value, (*reduced, {}, _with_attributes)
            )
        if kind is types.BuiltinFunctionType:
            owner = self._ids.get(id(value.__self__))
            if owner is not None and owner[1] and owner[1][0] == "stream":
                return getattr, (value.__self__, value.__name__)
        if kind is _Bare:
            return self._dynamic_function_reduce(value.function)
        if kind is memoryview:
            with contextlib.suppress(_Unknown):
                return _reduced_view(value)
        if kind is types.CodeType:
            make, given = self.dispatch_table[kind](value)
            # Cloudpickle leaves out the name of the file.
            named = [value.co_filename if p == _NO_FILE else p for p in given]
            return make, tuple(named)
        if self._carried.in_caller and _package(kind) == "tqdm":
            raise TypeError("processes cannot share a progress bar")
        if kind.__module__ == "itertools":
            return _without_warnings(value.__reduce_ex__, 5)
        if kind is io.TextIOWrapper:
            return _reduced_file(value)
        if _is_record(value):
            # NumPy's own way makes one that ignores what is written to it.
            numpy = importlib.import_module("numpy")
            return _as_record, (numpy.array([value], value.dtype),)
        if _answers_for_itself(kind):
            return _reduced_by_parts(value)
        if _goes_its_own_way(kind):
            return _reduced_container(value)
        reduced = super().reducer_override(value)
        if (
            isinstance(value, type)
            and reduced is not NotImplemented
            and len(reduced) > 2
        ):
            reduced = _with_members(value, _with_slots(value, reduced))
            if self._carried.in_caller:
                return self._carried.sent_definition(value, reduced)
        return reduced

    def _reduced_function(self, value):
        """As cloudpickle does, but functions that share a variable share it
        there too; and one that a pass made, and that reads the caller's global
        variables, reads those themselves when it is back."""
        if id(value.__globals__) in self._ids and _sent_by_value(value):
            given = value.__code__, value.__globals__, value.__closure__
            parts = _parts_of_function(value)
            return _made_function, given, parts, None, None, _with_parts
        reduced = super().reducer_override(value)
        if not isinstance(reduced, tuple):
            return reduced
        make, (*given, _), (state, more), *rest = reduced
        more["__closure__"] = None
        reduced = make, (*given, value.__closure__), (state, more), *rest
        if not self._carried.in_caller:
            return reduced
        return self._carried.sent_definition(value, reduced)

    def _reduced_error(self, value):
        """An exception or a warning, rebuilt without calling its class.

        Pickle calls the class with ``error.args``. Many a class takes other
        arguments, or formats them. What the class's own ``__reduce__`` says
        is used, unless that did not work (``careful``)."""
        kind = type(value)
        made = _made_by_statement(kind)
        builtin = next(c for c in kind.__mro__ if c not in made)
        own = any({"__reduce__", "__reduce_ex__"} & vars(c).keys() for c in made)
        if builtin.__module__ != "builtins" or (own and not self._careful):
            return super().reducer_override(value)
        _, given, *state = builtin.__reduce__(value)
        arguments = value.args
        attributes = _fields(builtin, value)
        attributes.update((state and state[0]) or {})
        attributes.update(vars(value))
        for name in copyreg._slotnames(kind):
            with contextlib.suppress(AttributeError):
                attributes[name] = object.__getattribute__(value, name)
        if self._links:
            for name in ("__cause__", "__context__", "__suppress_context__"):
                if getattr(value, name):
                    attributes[name] = getattr(value, name)
        if self._careful:
            given = tuple(a if self._can_go(a) is None else str(a) for a in given)
            arguments = tuple(
                a if self._can_go(a) is None else str(a) for a in arguments
            )
            notes = []
            for name in list(attributes):
                why = self._can_go(attributes[name])
                if why is not None:
                    del attributes[name]
                    notes.append(f"Its attribute `{name}` could not be sent: {why}")
            if notes:
                attributes["__notes__"] = attributes.get("__notes__", []) + notes
        return (
            _made_error,
            (kind, builtin, given, arguments),
            attributes,
            None,
            None,
            _with_attributes,
        )

    def _can_go(self, value):
        """None, or why ``value`` cannot be sent and read again."""
        try:
            self._carried.opened(sent(value, self._carried, True, self._links))
            return None
        except Exception as error:  # noqa: BLE001 - any failure is the answer
            return f"{type(error).__name__}: {error}"


def _fields(builtin, error):
    """The fields a built-in exception has besides its arguments: the ``name``
    of an ImportError, which pickle keeps, or of a NameError, which it drops.
    Not the ``obj`` of an AttributeError, which can be anything and large."""
    found = {}
    for base in builtin.__mro__:
        for name, field in vars(base).items():
            if type(field) is types.MemberDescriptorType and name != "obj":
                value = getattr(error, name)
                if value is not None and not name.startswith("__"):
                    found[name] = value
    return found


def _packed_strides(value):
    """Strides for a tensor of this shape with less between its elements, and
    how many elements it then spans.

    Which of its dimensions follow on one another is as it was: ``view(-1)``
    works, or raises, as it did. A gap becomes one element.
    """
    shape, strides = value.shape, list(value.stride())
    order = sorted(
        (i for i, length in enumerate(shape) if length > 1 and strides[i]),
        key=lambda i: strides[i],
    )
    end = packed_end = span = 1
    packed = list(strides)
    for i in order:
        if strides[i] < end:  # windows, which have elements in common
            last = [(length - 1) * s for length, s in zip(shape, strides)]
            return strides, sum(last) + 1
        packed[i] = packed_end if strides[i] == end else packed_end + 1
        end = strides[i] * shape[i]
        packed_end = packed[i] * shape[i]
        span += packed[i] * (shape[i] - 1)
    return packed, span


def _reduced_tensor(value):
    """A tensor on the CPU by its own numbers, in the order they have in memory.
    Torch would send all the memory that a view is a view of, with every row of
    a table."""
    plain = (
        type(value).__name__ == "Tensor"
        and value.device.type == "cpu"
        and str(value.layout) == "torch.strided"
        and not value.is_quantized
        and not vars(value)
    )
    if plain:
        torch = importlib.import_module("torch")
        numbers, strides = _in_memory(value), value.stride()
        if not value.numel():
            flat = torch.empty(0, dtype=value.dtype)
        else:
            packed, span = _packed_strides(value)
            if packed == list(strides):
                flat = numbers.as_strided((span,), (1,), value.storage_offset())
            else:
                strides = packed
                flat = torch.zeros(span, dtype=value.dtype)
                # Once, where every row of an expanded tensor is the same one.
                once = numbers[tuple([slice(None if s else 1) for s in strides])]
                flat.as_strided(once.shape, strides).copy_(once)
        data = pickle.PickleBuffer(flat.view(torch.uint8).numpy())
        signs = value.is_conj(), value.is_neg()
        given = data, value.dtype, value.shape, strides, *signs, value.requires_grad
        return _as_tensor, given
    return value.__reduce_ex__(5)


def _reduced_cell(cell):
    try:
        contents = (cell.cell_contents,)
    except ValueError:
        return types.CellType, ()
    # The contents come later: a function can be in a cell of its own.
    return types.CellType, (), contents, None, None, _filled


def _with_slots(kind, reduced):
    """What cloudpickle makes of a class of the script, with its name in full
    and its ``__slots__``: it makes one whose objects have a ``__dict__``."""
    if reduced[0].__name__ != "_make_skeleton_class":
        return reduced
    make, given, (attributes, more), *rest = reduced
    slots = vars(kind).get("__slots__")
    if any(attribute_of(b, "__name__") == "NamedTuple" for b in given[2]):
        slots = None  # it makes a class with slots by itself
    first = {"__qualname__": kind.__qualname__}
    if slots is not None:
        first["__slots__"] = slots
    given = [{**part, **first} if isinstance(part, dict) else part for part in given]
    if slots is None:
        return make, tuple(given), (attributes, more), *rest
    attributes = {
        name: value
        for name, value in attributes.items()
        if type(value) is not types.MemberDescriptorType and name != "__slots__"
    }
    return make, tuple(given), (attributes, more), *rest


_OF_A_MEMBER = frozenset({"_name_", "_value_", "__objclass__", "_sort_order_"})


def _with_members(kind, reduced):
    """What cloudpickle makes of an Enum of the script, with the attributes that
    its members have, and the other names of a member."""
    if reduced[0].__name__ != "_make_skeleton_enum":
        return reduced
    make, (bases, name, full, _, *given), (state, more), *rest, fill = reduced
    members = dict(kind.__members__)
    state = {k: v for k, v in state.items() if k not in members}, more
    values = {name: member.value for name, member in members.items()}
    own = {
        name: {k: v for k, v in vars(member).items() if k not in _OF_A_MEMBER}
        for name, member in members.items()
    }
    return (
        make,
        (bases, name, full, values, *given),
        (state, own, fill),
        *rest,
        (_filled_enum),
    )


def _filled_enum(kind, state):
    state, own, fill = state
    fill(kind, state)
    for name, attributes in own.items():
        vars(kind[name]).update(attributes)


def _goes_its_own_way(kind):
    """Whether this is a class derived from list or dict that gives something
    else than what it holds when it is gone through."""
    plain = (
        kind.__reduce_ex__ is object.__reduce_ex__
        and kind.__reduce__ is object.__reduce__
    )
    if issubclass(kind, list):
        return plain and kind.__iter__ is not list.__iter__
    return plain and issubclass(kind, dict) and kind.items is not dict.items


def _reduced_container(value):
    """As Python does, but with what it holds."""
    make, given, state, items, pairs = value.__reduce_ex__(5)
    if items is not None:
        items = list.__iter__(value)
    if pairs is not None:
        pairs = iter(dict.items(value))
    return make, given, state, items, pairs


def _answers_for_itself(kind):
    """Whether pickle would ask a ``__getattr__`` of the user's for names such
    as ``__setstate__``. One that looks in a dict raises a KeyError."""
    made = _made_by_statement(kind)
    own = {"__reduce__", "__reduce_ex__", "__getstate__", "__setstate__"}
    own |= {"__getnewargs__", "__getnewargs_ex__"}
    builtin = next(c for c in kind.__mro__ if c not in made)
    if (
        builtin not in (object, list, dict)
        or not any("__getattr__" in vars(one) for one in made)
        or any(own & vars(one).keys() for one in made)
    ):
        return False
    # Python checks this too: an object with more in it, in C, is not sent.
    places = len(copyreg._slotnames(kind)) + 2  # and its dict and weak references
    return kind.__basicsize__ <= builtin.__basicsize__ + places * tuple.__itemsize__


def _reduced_by_parts(value):
    """As Python does, without asking ``value`` for anything."""
    attributes = {}
    for name in copyreg._slotnames(type(value)):
        with contextlib.suppress(AttributeError):
            attributes[name] = object.__getattribute__(value, name)
    with contextlib.suppress(AttributeError):  # one with only slots has none
        attributes.update(object.__getattribute__(value, "__dict__"))
    items = list.__iter__(value) if isinstance(value, list) else None
    pairs = iter(dict.items(value)) if isinstance(value, dict) else None
    given = copyreg.__newobj__, (type(value),)
    return *given, attributes, items, pairs, _with_attributes


def _reduced_file(file):
    """An open text file, with its bytes: ``tell()`` counts those, and the
    ``StringIO`` that cloudpickle makes of it counts characters.

    All is read from ``file`` itself. Its name may be another file's by now, or
    the number of a descriptor."""
    if (
        file is sys.stdin
        or file.isatty()
        or not (file.readable() and file.seekable() and hasattr(file, "mode"))
    ):
        raise pickle.PicklingError(f"{file} cannot be read from its beginning")
    place = file.tell()
    try:
        file.seek(0)
        lines, ends = file.readlines(), file.newlines
        file.buffer.seek(0)
        data = file.buffer.read()
    finally:
        file.seek(place)
    given = data, file.name, file.mode, file.encoding, file.errors
    # A file does not say what ``newline`` it was opened with. One that gives
    # the same lines, and says the same of their ends, is as good.
    for newline in (None, "", "\n", "\r", "\r\n"):
        copy = _as_file(*given, newline, 0)
        if copy.readlines() == lines and copy.newlines == ends:
            return _as_file, (*given, newline, place)
    raise pickle.PicklingError(f"the file {file.name} is being changed")


def _as_file(data, name, mode, encoding, errors, newline, place):
    raw = io.BytesIO(data)
    raw.name = name
    file = io.TextIOWrapper(raw, encoding, errors, newline)
    file.mode = mode
    file.seek(place)
    return file


def _is_record(value):
    """Whether it is one row of a structured NumPy array."""
    return (
        _package(type(value)) == "numpy"
        and type(value).__name__ in ("void", "record")
        and value.dtype.names is not None
    )


def sent(value, carried, careful=False, links=True):
    """``value`` as the bytes that ``carried.opened`` reads there."""
    sink = io.BytesIO()
    Sender(sink, carried, careful=careful, links=links).dump(value)
    return sink.getvalue()


# --------------------------------------------------------------------------
# What the passes write
# --------------------------------------------------------------------------


class _Unknown(Exception):
    """A value of a type whose copy may not be what Python would have used."""


def _copied(value):
    """``value`` as it is now, for a statement that takes its content."""
    kind = type(value)
    if kind in _ATOMS or isinstance(value, _CODE):
        return value
    if kind in (list, tuple, collections.deque):
        return kind([_copied(part) for part in value])
    if kind in _DICTS:
        made = value.copy()
        for key, part in value.items():
            made[key] = _copied(part)
        return made
    if kind in (set, frozenset, bytearray):
        return kind(value)
    if kind is array.array:
        return value[:]
    if kind is memoryview:
        make, given = _reduced_view(value)
        return make(*given)
    package = _package(kind)
    if package == "numpy" and hasattr(value, "dtype"):
        if value.dtype.hasobject:
            raise _Unknown
        return value.copy() if hasattr(value, "setflags") else value
    if package == "torch" and hasattr(value, "requires_grad"):
        if value.grad_fn is not None:
            return value  # refused when the piece ends, with a better reason
        made = value.detach()
        # A copy has the numbers computed that the tensor only marks.
        conjugate, negative = made.is_conj(), made.is_neg()
        made = made.conj() if conjugate else made
        made = made._neg_view() if negative else made
        made = made.clone()
        made = made._neg_view() if negative else made
        made = made.conj() if conjugate else made
        return made.requires_grad_(value.requires_grad)
    if package == "pandas" and hasattr(value, "copy"):
        return value.copy()
    if package == "scipy" and hasattr(value, "nnz"):
        return value.copy()
    raise _Unknown


def _is_numbers(value, single):
    """Whether a data frame takes the content of ``value``, and keeps nothing
    of it. ``single``: one cell takes the whole value."""
    if _is_record(value):
        return False
    if hasattr(type(value), "dtype") or hasattr(type(value), "dtypes"):
        kinds = getattr(value, "dtypes", None)
        kinds = [value.dtype] if kinds is None or hasattr(kinds, "kind") else kinds
        return not (single and value.ndim) and all(
            getattr(k, "kind", "") != "O" for k in kinds
        )
    parts = value.values() if type(value) is dict else value
    return (
        not single
        and type(value) in (list, tuple, dict)
        and all(type(part) in _ATOMS or _is_numbers(part, True) for part in parts)
    )


class _Index:
    """``_Index()[a:b, c]`` is what ``x[a:b, c]`` gives to ``x``."""

    def __getitem__(self, index):
        return index


#: What is written to, when nothing is known of it: see ``parallelize._described``.
_ANYTHING = ("other", None, None)
#: In a path: an index that is not known.
_SOMEWHERE = object()


def _below(into, index):
    """What is at ``index`` of something described by ``into``."""
    kind, size, inner = into
    if kind == "numbers" or type(index) is slice:
        return into
    if kind == "objects":
        parts = index if type(index) is tuple else (index,)
        left = size[len(parts) :]
        if left or not all(map(_is_position, parts)):
            return kind, left, inner
    if type(inner) is dict:
        inner = inner.get(index) if type(index) in _ATOMS else None
    return _ANYTHING if inner is None or kind == "frame" else inner


def _is_one_label(columns, index):
    """Whether ``index`` names one cell of a pandas object."""
    parts = index if columns and type(index) is tuple else (index,)
    return len(parts) > bool(columns) and not any(
        type(part) is slice
        or hasattr(type(part), "__iter__")
        and not isinstance(part, (str, bytes, tuple))
        for part in parts
    )


def _is_position(index, kind="objects"):
    """Whether ``index`` is a number. ``an_array[True]`` is all of the array."""
    if type(index) is bool:
        return kind == "list"
    if not hasattr(type(index), "__index__") or getattr(index, "shape", ()):
        return False
    if kind == "objects" and type(index) not in _SIMPLE:
        with contextlib.suppress(Exception):
            operator.index(index)
            return True
        return False  # the array says so, with an error of its own
    return True


def _is_scalar(value):
    """Whether it is a number, a text or a date, of Python or of NumPy."""
    numpy = importlib.import_module("numpy")
    if isinstance(value, numpy.generic):
        return value.dtype.kind != "V"
    return is_constant(value)


def _adds_itself(value):
    """Whether ``a_list += value`` may be an addition by the class of ``value``,
    and not the list's own, which takes its elements. Only a call would tell, and
    it may count, or take from ``value``."""
    return hasattr(type(value), "__radd__") and not _is_tensor(value)


class _Writes:
    """Turns the values of a collecting statement into what is sent back.

    An ordinary loop runs the statement at once. A divided one runs it when
    the piece has ended. What becomes of each value is decided here, for one
    write at a time, from the operator, the type of what is written to, the
    index and the value:

    * What the statement copies out of the value is copied now.
    * What it stores is kept, and sent as it is at the end of the pass: also
      the elements of a list that ``+=`` or ``extend`` adds.
    * An iterator is used up now.
    * Where it is not known which of these holds, a later change of the value
      in the same pass is an error (:meth:`check`).

    * ``+=`` and ``extend`` of a list go through the value now, as Python does,
      unless the value's own class adds: ``a_list += an_array`` is NumPy's
      addition, and the value keeps its type.

    ``sites`` describes each statement: None if it keeps every value, and
    otherwise its text, the method or operator, the variable it writes to, how
    many indices it has, what ``parallelize._described`` says of the variable,
    whether another statement may change what this one stored, whether another
    one writes to the variable, and whether the elements of the value are added
    to a list. A change of
    an object that the same pass stored is made at once, on that object.
    """

    index = _Index()

    def __init__(self, events, sites, unset):
        self._events = events
        #: For :meth:`names`.
        self.held, self.order = {}, {}
        #: Of an exception, the variable that it says has no value, or None.
        self._unset = unset
        self._sites = sites
        self._watched = []
        self._refused = None
        #: What an iterator gave before it raised.
        self._part = None
        #: What this pass stored, by variable: path -> ``(holder, key)``, with
        #: the object at ``holder[key]`` of an event; ``_loose``: those of
        #: which the path is not known exactly; ``_tails``: path of a list ->
        #: what was added at its end.
        self._own = collections.defaultdict(dict)
        self._loose = collections.defaultdict(list)
        self._tails = {}

    def names(self, found):
        """What ``locals()`` or ``dir()`` gave, as in an ordinary loop."""
        kept = {n: None for n in found if not n.startswith("__cx_")}
        if isinstance(found, list):
            return sorted({**kept, **self.held})
        kept = {**{n: found[n] for n in kept}, **self.held}
        last = len(self.order)
        return dict(sorted(kept.items(), key=lambda i: self.order.get(i[0], last)))

    def log(self, site, *values):
        spec = self._sites[site]
        if spec is None:
            self._events.append((site, values))
            return
        text, how, root, depth, into, followed, several, takes_elements = spec
        if (
            not followed
            and not takes_elements
            and _SIMPLE.issuperset(map(type, values))
        ):
            self._events.append((site, values))
            return
        if how == "assign":
            value, *indices = values
        else:
            *indices, value = values
        levels = [into]
        for index in indices:
            levels.append(_below(levels[-1], index))
        path = ()
        if followed:
            path = self._path(root, levels, indices)
            if self._done_now(text, how, root, path, indices, value):
                return
        taken = [
            self._index(text, level[0], index) for level, index in zip(levels, indices)
        ]
        place = 0 if how == "assign" else depth
        try:
            last = indices[-1] if indices else None
            target = levels[depth - (how == "assign")]
            kept = self._taken(text, how, target, last, value, several)
            several_put = how in ("extend", "iadd") or type(last) is slice
            if followed and target[0] == "list" and several_put:
                kept = list(kept)  # each of them may be written to
        except BaseException:
            # It has added what came before. (Of nothing, ``counts[key]``.)
            part = self._part
            if how != "assign" and (part or part == [] and target[0] == "list"):
                taken.insert(place, self._part)
                self._events.append((site, taken))
            raise
        finally:
            self._part = None
        taken.insert(place, kept)
        self._events.append((site, taken))
        if followed:
            self._remember(how, root, path, levels, taken, place)

    def _taken(self, text, how, into, index, value, several):
        """What is sent of ``value``, which ``how`` writes to an object that
        ``into`` describes. ``several``: other statements write there too."""
        kind, size, _ = into
        if type(value) in _SIMPLE:
            if kind == "list" and how == "extend":
                self._gone_through(value)  # a number has no elements
            elif kind == "list" and how == "iadd":
                operator.iadd([], value)
            return value
        if how == "assign":
            if kind == "dict" or (kind == "list" and type(index) is not slice):
                return value
            if kind == "objects":
                parts = index if type(index) is tuple else (index,)
                if len(parts) == len(size) and all(map(_is_position, parts)):
                    return value
                if type(value) in (list, tuple) and all(map(_is_scalar, value)):
                    return value[:]  # a row of numbers or texts
            if kind == "list":
                try:
                    elements = iter(value)  # once: it may count, or open a file
                except TypeError:
                    [][index] = value  # says so as a list does
                is_array = hasattr(type(value), "setflags")
                return self._gone_through(value if is_array else elements)
        elif how in ("append", "add"):
            if kind in ("list", "set"):
                return value
        elif how == "extend":
            if kind == "list":
                return self._gone_through(value)
            if hasattr(type(value), "__next__"):
                value = self._gone_through(value)
        elif kind == "list" and how == "iadd" and not _adds_itself(value):
            return self._gone_through(value)
        elif kind == "dict" and how == "ior" and not hasattr(value, "keys"):
            return self._pairs(value)
        elif hasattr(type(value), "__next__"):
            return iter(self._gone_through(value))
        elif (kind == "fixed" or kind == "list" and several) and hasattr(
            type(value), "__array__"
        ):
            self._refuse(
                f"{text} adds an array to a list or a tuple, which makes an "
                f"array of both. Begin with an array, or use a list and extend()."
            )
        elif kind in ("list", "set", "dict", "fixed"):
            shallow = self._shallow(kind, how, value)
            if shallow is not None:
                return shallow
            kind = "numbers"
        if kind == "frame":
            columns, objects = size
            cell = _is_one_label(columns, index)
            stored = cell and objects  # a column of objects takes it as it is
            kind = "other" if stored or not _is_numbers(value, cell) else "numbers"
        if kind == "objects" and _package(type(value)) == "numpy":
            return value.copy()  # its elements are kept
        if kind in ("numbers", "number"):
            with contextlib.suppress(_Unknown):
                return _copied(value)
        return self._watch(text, value)

    def _shallow(self, kind, how, value):
        """``value`` for an operator that keeps its elements, or None."""
        if isinstance(value, tuple):
            return value
        if isinstance(value, (list, set, dict, collections.deque)):
            return value.copy()
        if _package(type(value)) == "numpy" and hasattr(value, "setflags"):
            return value.copy()
        return None

    def _pairs(self, value):
        """The pairs in ``value``. A dict takes the two parts of each as it
        gets it."""

        def parts(pair):
            try:
                return list(pair)
            except TypeError:
                return pair  # the dict says so, with an error of its own

        return self._gone_through(parts(pair) for pair in value)

    def _gone_through(self, value):
        """The elements of ``value``, which a list takes one after the other."""
        if (
            hasattr(type(value), "setflags")
            and type(value).__name__ == "ndarray"
            and value.ndim == 1
            and value.dtype.kind not in "OV"
        ):
            return value.copy()  # its numbers, which nothing changes
        self._part = part = []
        part.extend(value)
        self._part = None
        return part

    def _index(self, text, kind, index):
        """``index`` of an object of this kind, as it is now."""
        if type(index) in _SIMPLE or kind == "dict":
            return index  # a dict keeps the key itself
        if type(index) is tuple:
            return tuple([self._index(text, kind, part) for part in index])
        if type(index) is slice:
            bounds = (index.start, index.stop, index.step)
            return slice(*[self._index(text, kind, bound) for bound in bounds])
        if hasattr(type(index), "__index__") and not hasattr(index, "dtype"):
            if kind == "list":
                return operator.index(index)
            if kind in ("numbers", "objects"):
                # An array says with an error of its own that it has no number.
                with contextlib.suppress(Exception):
                    return operator.index(index)
        with contextlib.suppress(_Unknown):
            return _copied(index)
        return self._watch(text, index)

    def _watch(self, text, value):
        self._watched.append((text, value, _state_of(value)))
        return value

    def caught(self):
        """Called first in each ``except`` of the body."""
        name = self._unset(sys.exc_info()[1])
        if name is not None:
            self._refuse(_has_no_value(name))

    def _refuse(self, why):
        """The pass may catch this exception: :meth:`check` raises it again."""
        self._refused = _Refused(why)
        raise self._refused

    def raise_refused(self):
        if self._refused is not None:
            raise self._refused

    def check(self):
        """Called after each pass."""
        self.raise_refused()
        for text, value, before in self._watched:
            if _state_of(value) != before:
                raise _Refused(
                    f"{text} writes a {type(value).__name__} that "
                    f"the same pass changes afterwards. Whether the change "
                    f"should be in the result depends on what it is written "
                    f"to, which is not known here. Write a copy, for example "
                    f"`value.copy()`."
                )
        self._watched.clear()
        self._own.clear()
        self._loose.clear()
        self._tails.clear()

    # What the same pass stored, and then changes

    def _path(self, root, levels, indices):
        """``indices`` in the one form each place has."""
        path = ()
        for (kind, size, _), index in zip(levels, indices):
            if kind == "dict":
                path += (index,)
            elif kind == "objects":
                parts = index if type(index) is tuple else (index,)
                known = len(parts) <= len(size) and all(map(_is_position, parts))
                path += (
                    (
                        tuple(
                            [
                                operator.index(part) % length if length else 0
                                for part, length in zip(parts, size)
                            ]
                        )
                        if known
                        else _SOMEWHERE
                    ),
                )
            elif kind == "list" and _is_position(index, kind):
                number = operator.index(index)
                if number < 0 and size is not None:
                    number += size
                added = self._tails.get((root, path), ())
                if size is None and -len(added) <= number < 0:
                    path += (added[number],)
                else:
                    path += (number if number >= 0 else _SOMEWHERE,)
            else:
                path += (_SOMEWHERE,)
        return path

    def _done_now(self, text, how, root, path, indices, value):
        """Change what this pass stored, if that is what is written to."""
        edited = path[:-1] if how == "assign" else path
        own = self._own[root]
        for length in range(len(edited), 0, -1):
            if _SOMEWHERE not in edited[:length] and edited[:length] in own:
                holder, key = own[edited[:length]]
                rest = indices[length:]
                if not rest and how.startswith("i"):
                    holder[key] = getattr(operator, how)(holder[key], value)
                    return True
                into = holder[key]
                for index in rest[:-1]:
                    into = into[index]
                if how == "assign":
                    into[rest[-1]] = value
                elif how.startswith("i"):
                    made = getattr(operator, how)(into[rest[-1]], value)
                    into[rest[-1]] = made
                else:
                    getattr(into[rest[-1]] if rest else into, how)(value)
                return True
        for stored, holder, key in self._loose[root]:
            if len(stored) <= len(edited) and _may_be(stored, edited):
                if _in_use(holder, key, indices[len(stored) :]):
                    self._refuse(
                        f"{text} may change an object that the same pass has "
                        f"stored there and uses by another name. Which object "
                        f"it is depends on the other passes. Change the object "
                        f"first, and store it when it is ready."
                    )
        return False

    def _remember(self, how, root, path, levels, taken, place):
        """Note where the objects are that an event stores."""
        own, loose = self._own[root], self._loose[root]
        value = taken[place]
        if how == "assign":
            for known in [p for p in own if _may_be(p[: len(path)], path)]:
                if _SOMEWHERE in path:
                    loose.append((known, *own[known]))
                del own[known]
            if _SOMEWHERE not in path:
                own[path] = taken, place
            elif type(value) is list and type(taken[-1]) is slice:
                loose.extend((path, value, i) for i in range(len(value)))
            else:
                loose.append((path, taken, place))
            return
        kind = levels[len(path)][0]
        if kind == "dict" and type(value) in _DICTS:
            for key in value:
                own[path + (key,)] = value, key
        elif kind == "dict" and type(value) is list:  # of _pairs
            for pair in value:
                if type(pair) is list and len(pair) == 2:
                    with contextlib.suppress(TypeError):  # no key of a dict
                        own[path + (pair[0],)] = pair, 1
        elif kind == "list":
            added = [(taken, place)]
            if how != "append":
                if type(value) is not list:
                    return
                added = [(value, i) for i in range(len(value))]
            tail = self._tails.setdefault((root, path), [])
            for holder, key in added:
                # The one thing that is this place, and may be another number.
                mark = _Added()
                tail.append(mark)
                own[path + (mark,)] = holder, key
                loose.append(((*path, _SOMEWHERE), holder, key))


class _Added:
    """In a path: the place of something added to the end of a list."""


def _may_be(one, other):
    """Whether two paths may lead to the same place."""
    return all(
        a is b or a is _SOMEWHERE or b is _SOMEWHERE or a == b
        for a, b in zip(one, other)
    )


def _shows(value):
    """Whether ``value`` is a view of something the pass has too."""
    if _is_tensor(value):
        return value._is_view()
    if not hasattr(type(value), "setflags") or value.base is None:
        return False
    alone = importlib.import_module("numpy").zeros(2)[:1]
    return sys.getrefcount(value.base) > sys.getrefcount(alone.base)


def _in_use(holder, key, rest):
    """Whether the pass has the object at ``holder[key]``, or what is inside
    it at ``rest``, by another name."""
    alone = [[]]
    unused = sys.getrefcount(alone[0])
    with contextlib.suppress(LookupError, TypeError, AttributeError):  # not there
        for index in (key, *rest):
            if type(holder[index]) not in _SIMPLE and (
                sys.getrefcount(holder[index]) > unused
                # A row of an array shows that array, which was just looked at.
                or not hasattr(type(holder), "ndim")
                and _shows(holder[index])
            ):
                return True
            holder = holder[index]
    return False


# --------------------------------------------------------------------------
# What leaves the piece (check 7)
# --------------------------------------------------------------------------


def _packed(events, carried):
    """``events`` as bytes. Raises :class:`_Refused` naming what cannot go."""
    for careful in (False, True):
        try:
            return sent(events, carried, careful)
        except _Refused:
            raise
        except Exception as error:  # noqa: BLE001 - told below, with its name
            reason = error
    for _, values in events:
        for value in values if isinstance(values, (tuple, list)) else (values,):
            try:
                sent(value, carried, True)
            except Exception as error:  # noqa: BLE001
                raise _Refused(
                    f"the loop collects a {type(value).__name__} that "
                    f"cannot be pickled ({type(error).__name__}: {error}), "
                    f"so it cannot be brought back. Collect what you need "
                    f"from it instead."
                ) from None
    raise reason


def failure_of(error, carried=None):
    """``error`` in a form that can be sent: ``("raised", bytes, traceback)``.

    The bytes hold what :func:`exception_links` returns, for
    ``loop_workers.rebuilt_error``. What of it cannot be sent is left out.
    """
    carried = carried or Carried(in_caller=False)
    # From the body's own frame on: the first is run_piece's.
    inner = error.__traceback__.tb_next if error.__traceback__ else None
    trace = "".join(traceback.format_exception(type(error), error, inner))
    for careful in (False, True):
        try:
            data = sent(exception_links(error), carried, careful, links=False)
            carried.opened(data)
            return ("raised", data, trace)
        except Exception:  # noqa: BLE001  # nosec B112 - try with less of it
            continue
    described = RuntimeError(f"{type(error).__name__}: {error}")
    return ("raised", sent(exception_links(described), carried), trace)


_UNSET = re.compile(r"variable '([^']+)'")


def _has_no_value(name):
    return (
        f"`{name}` has no value in this pass of the loop. Each pass starts "
        f"afresh: a value left by an earlier pass, or set before a loop that "
        f"also assigns it, is not carried into the next one. Give it a value in "
        f"every pass before it is read."
    )


def carried_name(error, body, assigned):
    """The body's own name an ``UnboundLocalError`` is about, or None."""
    if not isinstance(error, NameError) or error.__traceback__ is None:
        return None
    last = error.__traceback__
    while last.tb_next is not None:
        last = last.tb_next
    if last.tb_frame.f_code not in _codes(body.__code__):
        return None  # a mistake in a function the body calls
    found = _UNSET.search(str(error))
    return found.group(1) if found and found.group(1) in assigned else None


# --------------------------------------------------------------------------


#: "Can't get attribute 'name' on <module ...>": what pickle says when a
#: module has no object of the name it was given.
_MISSING_ATTRIBUTE = re.compile(r"Can't get attribute '([A-Za-z_][\w.<>]*)'")


def unloadable_reason(error):
    """Why something could not be unpickled: the error's type, and the name
    that could not be found when pickle said which. Never the rest of the
    error's text, which can hold a value."""
    said = f"{type(error).__name__} was raised while unpickling it"
    name = getattr(error, "name", None)
    if not isinstance(name, str) or not name.isidentifier():
        found = _MISSING_ATTRIBUTE.search(str(error)) if error.args else None
        name = found.group(1) if found else None
    if name:
        said += f": nothing named {name} could be found there"
    return said


def run_piece(data, streams):
    """Run the piece that ``parallelize.PieceArguments`` wrote in ``data``."""
    events = []
    with _streams_to(events, streams) as ours:
        return _opened_and_run(Carried(in_caller=False), data, events, ours)


def _opened_and_run(carried, data, events, streams):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            arguments = carried.opened(data)
        # What the caller's modules print and warn about when they are
        # imported was shown when the caller imported them.
        events.clear()
        # One may have put its own around them: the caller's does that work.
        sys.stdout, sys.stderr = streams
    except Exception as error:  # noqa: BLE001 - reported
        why = (
            f"what the loop needs could not be loaded in the process that runs "
            f"the piece ({unloadable_reason(error)}). Something the loop uses is "
            f"known only to the process that calls it. Define it in a module, or "
            f"inside the loop."
        )
        return (b"", [], ("refused", why), 0.0)
    return _run(carried, events, *arguments)


def renamed(code, own, name, file):
    """``code`` of a function called ``own`` as of one whose name in full is
    ``name``, with all that is defined in it."""

    def full(known):
        return name + known[len(own) :] if f"{known}.".startswith(f"{own}.") else known

    more, inner = {}, []
    for one in code.co_consts:
        if isinstance(one, types.CodeType):
            one = renamed(one, own, name, file)
        elif type(one) is str and one.startswith(f"{own}.<locals>"):
            one = full(one)  # of a class, and of a function on Python 3.10
        inner.append(one)
    if sys.version_info >= (3, 11):
        more["co_qualname"] = full(code.co_qualname)
    return code.replace(co_filename=file, co_consts=tuple(inner), **more)


def _named_as_written(body, name, module, file, first, lines):
    """``body`` as its frames are to look in a traceback and a log record: with
    the function's own name (in full) and file. Where that file does not exist (a
    notebook cell, or another machine), its ``lines`` from ``first`` on."""
    if not os.path.exists(file) and file not in linecache.cache:
        text = ["\n"] * (first - 1) + lines
        linecache.cache[file] = (len(text), None, text, file)
    called = name.rpartition(".")[2]
    code = renamed(body.__code__, body.__name__, name, file)
    code = code.replace(co_name=called)
    return types.FunctionType(code, body.__globals__, called, None, body.__closure__)


def _run(
    carried,
    events,
    body,
    written,
    names,
    inputs,
    missing,
    items,
    held,
    whole,
    assigned,
    sites,
    filters,
    logs,
    shared,
    seen,
):
    """Run ``body`` over ``items``; return ``(events, writes, failure, seconds)``.

    Args:
        carried: The :class:`Carried` that opened what follows.
        events: The list that the output of the passes goes to.
        body: ``body(item, log, *inputs)``: one pass through the loop.
        written: Where it is from, for :func:`_named_as_written`.
        names: The name of each of ``inputs``.
        inputs: The values the body reads.
        missing: The positions in ``inputs`` of variables that had no value
            when the loop began.
        items: This piece's share of what the loop goes over.
        held: ``[(what to call it, object)]``: what in ``items`` the caller
            or another item also has.
        whole: The positions of items that have such an object, but were
            pickled by themselves, with whether that object is an iterator.
        assigned: The names the body gives a value.
        sites: How each collecting statement uses its values (:class:`_Writes`).
        filters: The caller's warning filters.
        logs: The caller's loggers, for :func:`_logs_to`.
        shared: The names of the global variables that are collected into.
        seen: For a body that calls ``locals()``, the function's variables in
            order, and those of them that are collected into.

    Returns:
        The events, as bytes, are ``(site, values)`` for a collecting statement,
        ``("stdout" | "stderr", text or bytes)``, ``("reconfigure", (which of
        them, options))``, ``("warning", what _captured says or None)``,
        ``("log", (the record's attributes, whether a handler
        of the pass had it))``, ``("configure", options of basicConfig)`` and
        ``("lost", message)``, in the order they happened.
        ``writes`` is how many ``(site, values)`` each pass made. ``failure``
        is None, ``("refused", why)`` or the exception of the pass that raised
        (:func:`failure_of`) and that pass's place in ``items``. ``seconds`` is
        what the passes took.
    """
    body = _named_as_written(body, *written)
    ends = []
    failure = None
    seconds = 0.0
    unset = functools.partial(carried_name, body=body, assigned=assigned)
    writes = _Writes(events, sites, unset)
    log = writes.log
    for name in shared:
        stand_in = carried.find(("collector", name), {})
        object.__getattribute__(stand_in, "_state")["route"] = "a global variable"
    for name in seen[1]:
        writes.held[name] = carried.find(("collector", name), {})
        object.__getattribute__(writes.held[name], "_state")["route"] = "`locals()`"
    writes.order = {name: place for place, name in enumerate(seen[0])}
    stand_ins = list(carried.collectors.values())
    try:
        with (
            _captured(events, filters, carried, body) as look,
            contextlib.ExitStack() as undo,
        ):
            given = [
                (name, value)
                for position, (name, value) in enumerate(zip(names, inputs))
                if position not in missing
            ]
            reached = _Reached(body, given)
            _define_in_main(reached.defined)
            undo.enter_context(
                _in_the_place_of(shared, written[1], reached.spaces, carried)
            )
            values = _values_to_watch(body, given, reached)
            # The message names the generator rather than what holds it.
            watched = [found for found in values if _is_generator(found[1]())]
            for name, one in reached.generators + held:
                watched.append((name, functools.partial(_itself, one)))
            watched += values
            before = _states(watched)
            generators = _GlobalGenerators(body, reached.spaces, carried)
            undo.callback(generators.restore)
            undo.enter_context(_logs_to(events, carried, *logs))
            # In the body, ``if name is __cx_log__: del name``.
            arguments = [log if i in missing else v for i, v in enumerate(inputs)]
            undo.callback(_arm, stand_ins, False)
            _arm(stand_ins, True)
            started = time.perf_counter()
            for position, item in enumerate(items):
                if type(item) is Captured:
                    item = item.opened(carried)
                own = []
                if position in whole:
                    parts = [item] if whole[position] else _besides_iterators(item)
                    own = [(_AN_ITEM, functools.partial(_itself, p)) for p in parts]
                item_before = _states(own)
                try:
                    look(ours=True)
                    body(item, log, *arguments)
                    look()
                except BaseException as error:  # noqa: BLE001 - raised in the caller
                    _check_not_used(stand_ins, body, given)
                    if isinstance(error, _Refused):
                        raise  # by a stand-in of a loop around this one
                    name = unset(error)
                    if name is not None:
                        raise _Refused(_has_no_value(name)) from None
                    writes.check()
                    failure = (*failure_of(error, carried), position)
                    break
                _check_not_used(stand_ins, body, given)
                generators.check()
                writes.check()
                _check_unchanged(own, item_before, events)
                ends.append(len(events))
            seconds = time.perf_counter() - started
            _arm(stand_ins, False)
            if failure is None:
                _check_unchanged(watched, before, events)
        ends.append(len(events))
        joined, counts = _joined(events, ends)
        _arm(stand_ins, True)  # collecting one is a use of it
        return (_packed(joined, carried), counts, failure, seconds)
    except _Refused as refusal:
        return (b"", [], ("refused", str(refusal)), seconds)
