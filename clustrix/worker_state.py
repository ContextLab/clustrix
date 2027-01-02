"""What a worker process must not carry from one call into the next.

The workers of :mod:`clustrix.loop_workers` are kept between calls, and a pass
can change settings that belong to the whole process. :class:`ProcessState` says
whether it did; a worker in which it did is not used for another call. It looks
at

* the variables of a module of the user's own, and of its classes: numbers,
  texts, lists, dicts, sets, and objects of its own classes, with what is in
  them. Of any other object, such as an array, only whether it is another one;
* in an installed module, the variables that hold a number, a text, True or
  False;
* the settings in :data:`_SETTINGS`, which are in no variable.

What is kept in a ``contextvars`` variable (the precision of ``decimal``, the
error state and the print options of NumPy 2) is not in this list: every task
runs in a context of its own.
"""

import contextlib
import gc
import importlib
import locale
import os
import signal
import socket
import sys
import types
from collections import deque
from typing import Any, Callable, Dict, List, Set, Tuple

#: The values that are compared in the variables of an installed module. None
#: is not one of them: it is what a cache holds before its first use.
_PLAIN = frozenset({bool, int, float, complex, str, bytes})

#: Modules whose variables change by themselves.
_NOT_COMPARED = frozenset({"__main__", "builtins", "sys", "warnings", "threading"})


def _of_the_process(sys: Any) -> Any:
    signals = (signal.SIGTERM, signal.SIGABRT, signal.SIGFPE)
    return (
        sys.getrecursionlimit(),
        sys.getswitchinterval(),
        gc.isenabled(),
        gc.get_threshold(),
        socket.getdefaulttimeout(),
        locale.setlocale(locale.LC_ALL),
        [signal.getsignal(number) for number in signals],
    )


def _of_torch(torch: Any) -> Any:
    return (
        torch.get_default_dtype(),
        torch.get_default_device(),
        torch.get_num_threads(),
        torch.is_grad_enabled(),
        torch.is_inference_mode_enabled(),
        torch.is_autocast_enabled(),
        torch.get_deterministic_debug_mode(),
        torch.get_float32_matmul_precision(),
        torch.is_anomaly_enabled(),
        torch.backends.cudnn.benchmark,
        torch.backends.cudnn.deterministic,
    )


#: Settings that a module keeps in no variable of its own: what gives them, as
#: something to compare.
_SETTINGS: Dict[str, Callable[[Any], Any]] = {
    "sys": _of_the_process,
    "logging": lambda logging: (logging.root.level, logging.root.manager.disable),
    "numpy": lambda numpy: (numpy.geterr(), repr(numpy.get_printoptions())),
    "pandas": lambda pandas: pandas.describe_option(_print_desc=False),
    # The backend is chosen at the first figure.
    "matplotlib": lambda matplotlib: {
        name: str(matplotlib.rcParams[name])
        for name in matplotlib.rcParams
        if name != "backend"
    },
    "torch": _of_torch,
}


class ProcessState:
    """The state each module was in when its import had ended."""

    def __init__(self, installed: Tuple[str, ...]):
        self._installed = installed
        self._known: Dict[str, types.ModuleType] = {}
        #: Of each number and text: the variables of its module, its name, and
        #: what it was. Three lists, which are quick to compare.
        self._spaces: List[Dict[str, Any]] = []
        self._names: List[str] = []
        self._values: List[Any] = []
        #: name -> contents, for the modules of the user's own
        self._own: Dict[str, Any] = {}
        self._settings: Dict[str, Any] = {}
        self._loading = False
        #: directory -> whether it is one of an installed package
        self._places: Dict[str, bool] = {}
        self._note()
        # What every import statement calls for a module that is not loaded.
        bootstrap: Any = getattr(importlib, "_bootstrap")
        space: Dict[str, Any] = bootstrap.__dict__
        space["_find_and_load"] = self._noted(space["_find_and_load"])

    def _noted(self, load: Callable[..., Any]) -> Callable[..., Any]:
        def find_and_load(name: str, import_: Any) -> Any:
            if self._loading or sys.modules.get(name) is not None:
                return load(name, import_)
            self._loading = True
            before = self.changed()
            try:
                return load(name, import_)
            finally:
                # An import may set something in another module, as a plugin
                # does that registers itself: that is no change by a pass.
                self._keep(before)
                self._note()
                self._loading = False

        return find_and_load

    def _note(self) -> None:
        """Keep the state of the modules that were not there before."""
        for name, module in list(sys.modules.items()):
            if self._known.get(name) is module:
                continue
            self._known[name] = module
            if name in _SETTINGS:
                with contextlib.suppress(AttributeError):  # its import failed
                    self._settings[name] = _SETTINGS[name](module)
            package = name.partition(".")[0]  # clustrix sets its own variables
            if name in _NOT_COMPARED or package == "clustrix":
                continue
            if not isinstance(module, types.ModuleType):
                continue
            space = vars(module)
            path = space.get("__file__")
            if isinstance(path, str) and not self._is_installed(path):
                self._own[name] = _contents(module)
                continue
            for known, value in list(space.items()):
                if type(value) in _PLAIN and not known.startswith("__"):
                    self._spaces.append(space)
                    self._names.append(known)
                    self._values.append(value)

    def _is_installed(self, path: str) -> bool:
        directory = os.path.dirname(path)
        if directory not in self._places:
            place = os.path.realpath(directory) + os.sep
            self._places[directory] = place.startswith(self._installed)
        return self._places[directory]

    def changed(self) -> Set[Tuple[str, str]]:
        """What is not as it was: the module, or the place in the lists of
        numbers and texts, and what of it."""
        found = set()
        values = list(map(dict.get, self._spaces, self._names))
        if values != self._values:
            for place, (now, before) in enumerate(zip(values, self._values)):
                if now is not before and now != before:
                    found.add((str(place), "a number or a text"))
        for name, before in self._own.items():
            if _contents(self._known[name]) != before:
                found.add((name, "its variables"))
        for name, before in self._settings.items():
            if _SETTINGS[name](self._known[name]) != before:
                found.add((name, "its settings"))
        return found

    def _keep(self, before: Set[Tuple[str, str]]) -> None:
        """Take what has changed since ``before`` as it is now."""
        for module, what in self.changed() - before:
            if what == "its variables":
                self._own[module] = _contents(self._known[module])
            elif what == "its settings":
                self._settings[module] = _SETTINGS[module](self._known[module])
            else:
                place = int(module)
                self._values[place] = self._spaces[place].get(self._names[place])


def _contents(module: types.ModuleType) -> Any:
    """Of the variables of a module, and of those of the classes it defines."""
    spaces = [vars(module)]
    for value in list(vars(module).values()):
        if isinstance(value, type) and value.__module__ == module.__name__:
            spaces.append(dict(vars(value)))
    return [
        {
            name: _content(value, module.__name__)
            for name, value in list(space.items())
            if not name.startswith("__") and not isinstance(value, types.ModuleType)
        }
        for space in spaces
    ]


def _content(value: Any, module: str, depth: int = 6) -> Any:
    """What is in ``value``, as something to compare with what is in it later."""
    kind = type(value)
    if kind in _PLAIN or value is None:
        return kind, value
    if not depth:
        return id(value)
    if isinstance(value, dict):
        parts = [part for item in list(value.items()) for part in item]
    elif isinstance(value, (list, tuple, set, frozenset, deque)):
        parts = list(value)
    elif kind.__module__ == module and isinstance(
        getattr(value, "__dict__", None), dict
    ):
        parts = [part for item in list(vars(value).items()) for part in item]
    else:
        return id(value)
    return id(value), [_content(part, module, depth - 1) for part in parts]
