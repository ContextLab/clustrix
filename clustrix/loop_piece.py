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

import collections
import contextlib
import functools
import hashlib
import importlib
import io
import os
import pickle
import random
import re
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
_CODE = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType)
_CHECKED_PACKAGES = frozenset({"builtins", "numpy", "torch", "random", "collections"})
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
    """``sys.stdout`` or ``sys.stderr`` of a pass: text becomes an event."""

    def __init__(self, name, events):
        super().__init__()
        self._name = name
        self._events = events

    def write(self, text):
        if text:
            self._events.append((self._name, text))
        return len(text)


def _joined(events):
    """``events`` with neighbouring text for one stream made one event."""
    joined = []
    text = []
    for event in events:
        if text and event[0] != text[0][0]:
            joined.append((text[0][0], "".join(part for _, part in text)))
            text = []
        if event[0] in ("stdout", "stderr"):
            text.append(event)
        else:
            joined.append(event)
    if text:
        joined.append((text[0][0], "".join(part for _, part in text)))
    return joined


class _Named(type):
    """Stands for a warning category of the caller's in a filter: a category
    of that name, or one derived from it, is its subclass."""

    def __new__(cls, module, name):
        made = super().__new__(cls, name, (Warning,), {})
        made.wanted = (module, name)
        return made

    def __init__(cls, module, name):
        super().__init__(name, (Warning,), {})

    def __subclasscheck__(cls, other):
        return any((c.__module__, c.__qualname__) == cls.wanted for c in other.__mro__)


@contextlib.contextmanager
def _captured(events, filters):
    """Text and warnings become events; the caller's warning filters hold."""

    def record(message, category, filename, lineno, file=None, line=None):
        if not _survives(category):
            category = UserWarning
        events.append(("warning", (str(message), category, filename, lineno)))

    default = warnings.defaultaction
    with (
        contextlib.redirect_stdout(_Stream("stdout", events)),
        contextlib.redirect_stderr(_Stream("stderr", events)),
        warnings.catch_warnings(),
    ):
        # resetwarnings() tells the interpreter the filters changed, so what
        # an earlier piece in this process was shown is not remembered.
        warnings.resetwarnings()
        sent, warnings.defaultaction = filters
        warnings.filters[:] = [
            (
                action,
                None if message is None else re.compile(*message),
                category if isinstance(category, type) else _Named(*category),
                None if module is None else re.compile(*module),
                lineno,
            )
            for action, message, category, module, lineno in sent
        ]
        warnings.showwarning = record
        try:
            yield
        finally:
            warnings.defaultaction = default


# --------------------------------------------------------------------------
# Random numbers (check 4)
# --------------------------------------------------------------------------


def _numpy_state(module):
    state = module.random.get_state(legacy=False)
    inner = state.get("state")
    key = inner.get("key") if isinstance(inner, dict) else None
    return (
        repr(inner) if key is None else (key.tobytes(), inner["pos"]),
        state.get("has_gauss"),
        state.get("gauss"),
    )


#: module -> (the package that holds the generator, its state, the functions
#: that seed it, what to write instead).
_GENERATORS = {
    "random": (
        "random",
        lambda module: module.getstate(),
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
        lambda module: module.get_rng_state().numpy().tobytes(),
        ("manual_seed", "set_rng_state", "seed"),
        "torch.manual_seed(seed)",
    ),
}


class _GlobalGenerators:
    """Whether a pass drew from a global generator it had not seeded."""

    def __init__(self, body):
        used = {
            name.split(".")[0]
            for code in _codes(body.__code__)
            for name in code.co_names
        }
        loaded = {"numpy": "numpy" in sys.modules, "torch": "torch" in sys.modules}
        self._before = {}
        self._seeded = {}
        self._modules = {}
        replaced = {}
        for name, (holder, state, seeders, _) in _GENERATORS.items():
            if name not in used and not loaded.get(name, True):
                continue
            try:
                place = importlib.import_module(holder)
            except ImportError:
                continue
            self._modules[name] = module = importlib.import_module(name)
            for seeder in seeders:
                original = getattr(place, seeder)
                # A kept worker already has the wrapper of an earlier piece.
                original = getattr(original, "__wrapped__", original)
                wrapper = self._watched(name, original)
                setattr(place, seeder, wrapper)
                replaced[id(original)] = wrapper
            self._before[name] = state(module)
        # ``from random import seed``: the function itself, not its module.
        space = body.__globals__
        for name, value in list(space.items()):
            if id(value) in replaced:
                space[name] = replaced[id(value)]

    def _state(self, name):
        return _GENERATORS[name][1](self._modules[name])

    def _watched(self, name, original):
        @functools.wraps(original)
        def seed(*args, **kwargs):
            # Seeding after drawing does not make the draw repeatable.
            if name not in self._seeded:
                self._seeded[name] = self._state(name) == self._before[name]
            return original(*args, **kwargs)

        seed.__wrapped__ = original
        return seed

    def check(self):
        """Called after each pass."""
        for name in self._modules:
            now = self._state(name)
            if now != self._before[name] and not self._seeded.get(name, False):
                raise _Refused(
                    f"the loop draws random numbers from the global generator "
                    f"of `{_GENERATORS[name][0]}`, which every pass shares, so "
                    f"its numbers depend on the passes before it. Seed inside "
                    f"the loop, from the loop variable: "
                    f"{_GENERATORS[name][3]}. A scikit-learn estimator takes "
                    f"random_state=seed."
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
    were filled in is not a changed list.
    """

    def __init__(self, whole=False):
        self._sink = _Hash()
        super().__init__(self._sink, protocol=5)
        self._whole = whole
        self._seen = set()
        self.others = []

    def persistent_id(self, value):
        kind = type(value)
        if kind in _ATOMS or isinstance(value, _CODE):
            return None
        package = str(kind.__module__).partition(".")[0]
        if package == "pandas" and not _FRAMES.isdisjoint(
            base.__name__ for base in kind.__mro__
        ):
            return ("frame", _frame_digest(value))
        if (
            self._whole
            or isinstance(value, _CONTAINERS + (random.Random, pickle.PickleBuffer))
            or package in _CHECKED_PACKAGES
            and not hasattr(value, "state_dict")  # a torch module or optimizer
        ):
            return None
        if id(value) not in self._seen:
            self._seen.add(id(value))
            self.others.append(value)
        return ("other", kind.__qualname__)

    def of(self, value):
        self.dump(value)
        return self._sink.digest()


def _frame_digest(value):
    """A digest of a pandas object's values.

    Its pickle also says how its columns lie in memory, which reading it can
    change.
    """
    if hasattr(value, "columns"):
        parts = [value.iloc[:, i].array for i in range(value.shape[1])]
        parts += [value.index.array, value.index.names]
        parts += [value.columns.array, value.columns.names]
    elif hasattr(value, "index") and hasattr(value, "array"):
        parts = [value.array, value.name, value.index.array, value.index.names]
    else:
        parts = [value.array, value.names]
    plain = [
        part.to_numpy().copy() if type(part).__name__ == "NumpyExtensionArray" else part
        for part in parts
    ]
    return _Digest(whole=True).of(plain)


def _state_of(value):
    """``(digest, digest of the objects of other types in it, the type of the
    first of those)``, or None for a value that cannot be pickled again."""
    try:
        pickler = _Digest()
        digest = pickler.of(value)
        others = pickler.others
        if not others:
            return digest, None, None
        return digest, _Digest(whole=True).of(others), type(others[0]).__name__
    except Exception:  # noqa: BLE001 - it arrived; that it does not leave is no change
        return None


def _values_to_watch(body, inputs):
    """``[(what to call it, value)]`` for everything the body was given."""
    found = [(f"`{name}`", value) for name, value in inputs]
    found += [
        (f"the global `{name}`", value)
        for name, value in body.__globals__.items()
        if not name.startswith("__")
    ]
    watched = []
    for name, value in found:
        if isinstance(value, types.FunctionType):
            for variable, cell in zip(
                value.__code__.co_freevars, value.__closure__ or ()
            ):
                with contextlib.suppress(ValueError):
                    watched.append(
                        (f"`{variable}`, which {name} uses", cell.cell_contents)
                    )
        elif not isinstance(value, _CODE):
            watched.append((name, value))
    return watched


def _is_generator(value):
    kind = type(value)
    package = str(kind.__module__).partition(".")[0]
    return isinstance(value, random.Random) or (
        package in ("numpy", "torch") and kind.__name__ in ("Generator", "RandomState")
    )


def _installed(name):
    """Whether a module is Python's or an installed package's, not the user's."""
    file = getattr(sys.modules.get(name), "__file__", None) or ""
    return (
        name in sys.builtin_module_names
        or "site-packages" in file
        or file.startswith(os.path.dirname(os.__file__))
    )


def _generators_reached(body, inputs):
    """``[(what to call it, generator)]`` for the random generators that the
    loop, and the user's own functions and objects it uses, can draw from.

    A piece starts from a copy of each, in the same state, so the pieces would
    repeat each other's numbers. Libraries are not searched: one may keep a
    generator of its own whose draws do not matter (``tempfile``).
    """
    shared = [random.random.__self__]  # the global ones: _GlobalGenerators
    if "numpy" in sys.modules:
        shared.append(importlib.import_module("numpy.random").mtrand._rand)
    if "torch" in sys.modules:
        shared.append(importlib.import_module("torch").default_generator)
    seen = {id(value) for value in shared}
    found = []
    todo = [(body, "the loop", "")] + [(v, f"`{n}`", "") for n, v in inputs]
    while todo:
        value, name, user = todo.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        kind = type(value)
        parts = []
        if _is_generator(value):
            found.append((name + (f", which {user} uses," if user else ""), value))
        elif kind is types.MethodType:
            parts = [(name, value.__func__), (name, value.__self__)]
        elif kind is types.FunctionType and not _installed(value.__module__):
            names = {n for code in _codes(value.__code__) for n in code.co_names}
            space = value.__globals__
            used = [(n, space[n]) for n in names if n in space]
            for _, module in list(used):
                if isinstance(module, types.ModuleType) and not _installed(
                    module.__name__
                ):
                    used += [(n, vars(module)[n]) for n in names if n in vars(module)]
            used += (value.__kwdefaults__ or {}).items()
            used += [("a default argument", v) for v in value.__defaults__ or ()]
            for variable, cell in zip(
                value.__code__.co_freevars, value.__closure__ or ()
            ):
                with contextlib.suppress(ValueError):
                    used.append((variable, cell.cell_contents))
            parts = [(n if " " in n else f"`{n}`", v) for n, v in used]
        elif isinstance(value, type) and not _installed(value.__module__):
            parts = [(f"`{n}`", v) for n, v in list(vars(value).items())]
        elif isinstance(value, (list, tuple, dict)) and len(value) <= 100:
            held = value.values() if isinstance(value, dict) else value
            parts = [(f"a generator in {name}", v) for v in held]
        elif hasattr(value, "__dict__") and not _installed(kind.__module__):
            parts = [(f"`{n}`", v) for n, v in list(vars(value).items())]
            parts.append((name, kind))
        todo += [(part, called, name) for called, part in parts]
    return found


def _check_unchanged(watched, before, events):
    for (name, value), old in zip(watched, before):
        new = _state_of(value) if old is not None else None
        if old is None or new is None:
            continue
        if new[0] != old[0]:
            raise _Refused(
                f"the loop changes {name} (a {type(value).__name__}), which "
                f"was made before the loop. Each piece of the loop has its own "
                f"copy, so the change would be lost. Make the object inside "
                f"the loop, or collect the new values: append them to a list, "
                f"or write them to a new array."
                + (
                    " A random generator can be made in every pass, from the "
                    "loop variable: rng = numpy.random.default_rng(i)."
                    if _is_generator(value)
                    else ""
                )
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
# What leaves the piece (check 7)
# --------------------------------------------------------------------------


def _survives(value):
    """Whether ``value`` can be sent and rebuilt on the other side."""
    try:
        # bandit B301: bytes this process has just written itself.
        cloudpickle.loads(cloudpickle.dumps(value))  # nosec B301
        return True
    except Exception:  # noqa: BLE001 - any failure means it cannot travel
        return False


class _Outgoing(cloudpickle.Pickler):
    """Pickles collected values, refusing a tensor that has a graph."""

    def __init__(self, sink):
        from torch import Tensor

        super().__init__(sink, protocol=5)
        self._tensor = Tensor

    def persistent_id(self, value):
        if isinstance(value, self._tensor) and value.grad_fn is not None:
            raise _Refused(
                "a collected tensor is part of an autograd graph, which cannot "
                "leave the piece. Collect tensor.detach(), or tensor.item() "
                "for a number."
            )
        return None


def _packed(events):
    """``events`` as bytes. Raises :class:`_Refused` naming what cannot go."""
    pickler = _Outgoing if "torch" in sys.modules else cloudpickle.Pickler

    def dumps(value):
        sink = io.BytesIO()
        pickler(sink).dump(value)
        return sink.getvalue()

    try:
        return dumps(events)
    except _Refused:
        raise
    except Exception:  # noqa: BLE001 - found again below, with its name
        for _, values in events:
            for value in values if isinstance(values, tuple) else (values,):
                try:
                    dumps(value)
                except Exception as error:  # noqa: BLE001
                    raise _Refused(
                        f"the loop collects a {type(value).__name__} that "
                        f"cannot be pickled ({type(error).__name__}: {error}), "
                        f"so it cannot be brought back. Collect what you need "
                        f"from it instead."
                    ) from None
        raise


def failure_of(error):
    """``error`` in a form that can be sent; see ``loop_workers.rebuilt_error``.

    An exception whose ``__init__`` takes more than the message can be pickled
    and not unpickled. It is sent in parts then, and put together without
    calling ``__init__``; only if the parts cannot travel is it described.
    """
    # From the body's own frame on: the first is run_piece's.
    inner = error.__traceback__.tb_next if error.__traceback__ else None
    trace = "".join(traceback.format_exception(type(error), error, inner))
    chain = exception_links(error)
    if _survives(chain):
        return ("raised", chain, trace)
    parts = (type(error), error.args, dict(vars(error)))
    if _survives(parts):
        return ("raised in parts", parts, trace)
    described = RuntimeError(f"{type(error).__name__}: {error}")
    return ("raised", ([described], [(None, None, False)]), trace)


_UNSET = re.compile(r"variable '([^']+)'")


def _carried_name(error, body, assigned):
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


def run_piece(body, names, inputs, items, held, assigned, filters, pack):
    """Run ``body`` over ``items``; return ``(events, failure, seconds)``.

    Args:
        body: ``body(item, log, *inputs)``: one pass through the loop.
        names: The name of each of ``inputs``.
        inputs: The values the body reads. ``NotImplemented`` stands for a
            variable that had no value when the loop began.
        items: This piece's share of what the loop goes over.
        held: The positions in ``items`` of objects the caller also holds.
        assigned: The names the body gives a value.
        filters: The caller's warning filters.
        pack: Return the events as bytes (a worker process), not as they are.

    Returns:
        The events are ``(site, values)`` for a collecting statement,
        ``("stdout" | "stderr", text)``, ``("warning", (message, category,
        file, line))`` and ``("lost", message)``, in the order they happened.
        ``failure`` is None, ``("refused", why)`` or the exception of the
        pass that raised (``failure_of``) and that pass's place in ``items``. ``seconds`` is what the passes took.
    """
    events = []
    failure = None
    seconds = 0.0

    def log(site, *values):
        events.append((site, values))

    try:
        with _captured(events, filters):
            given = [
                (name, value)
                for name, value in zip(names, inputs)
                if value is not NotImplemented
            ]
            watched = _values_to_watch(body, given)
            watched += _generators_reached(body, given)
            watched += [("an item the loop goes over", items[i]) for i in held]
            before = [_state_of(value) for _, value in watched]
            generators = _GlobalGenerators(body)
            arguments = [log if v is NotImplemented else v for v in inputs]
            started = time.perf_counter()
            for position, item in enumerate(items):
                try:
                    body(item, log, *arguments)
                except BaseException as error:  # noqa: BLE001 - raised in the caller
                    name = _carried_name(error, body, assigned)
                    if name is not None:
                        raise _Refused(
                            f"`{name}` has no value in this pass of the loop. "
                            f"Each pass starts afresh: a value left by an "
                            f"earlier pass, or set before a loop that also "
                            f"assigns it, is not carried into the next one. "
                            f"Give it a value in every pass before it is read."
                        ) from None
                    failure = (*failure_of(error), position)
                    break
                generators.check()
            seconds = time.perf_counter() - started
            if failure is None:
                _check_unchanged(watched, before, events)
        packed = _packed(_joined(events))
    except _Refused as refusal:
        return (
            cloudpickle.dumps([]) if pack else [],
            ("refused", str(refusal)),
            seconds,
        )
    return (packed if pack else _joined(events), failure, seconds)
