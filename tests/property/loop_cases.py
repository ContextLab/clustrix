"""Generated loops for the differential harness: one route to state each.

A case is a module of its own. It holds some state a loop can reach other
than through its own locals, a helper that reaches it, and a function ``f``
whose top-level loop calls that helper through a *carrier* -- a plain call,
a method of a module-level object, a dict of callables, a
``functools.partial``, a lambda -- and writes the result to a *collector*.
``observe()`` returns what the call left behind outside its return value.

The routes are the rows of the design note in ``clustrix/AGENTS.md`` ("Loop
division: design note"): each entry of :data:`ROUTES` names its class there
(L, G, V, S, N, U, M, or C for what the caller set before the call, which
the note's route table lists as open; E for an effect outside the process
the call classification must see before the overlap witness re-runs an
iteration; R for a collector read back through code the body calls; X for
an error the first piece raised from state a direct call does not start
from; P for a proxy whose iteration is its target's; B for a BaseException
the loop raises; C1-C5 for the families of review C: identity of a
module's object, a source changed as the loop goes, a project module's
global read dynamically, warnings recorded under each action, an
exception's chain) and the review rows it stands for.

Nothing here runs a loop. :mod:`tests.property.differential` writes cases
to files and runs them in fresh interpreters.
"""

import random
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from hypothesis import strategies as st

#: name -> (class, review rows, module-level setup, helper body, observe
#: expression, needs). The helper takes ``x`` and returns a number. ``needs``
#: names an optional import the case cannot run without.
ROUTES: Dict[str, Tuple[str, str, str, str, str, Optional[str]]] = {
    # -- a control: nothing outside the iteration --------------------------
    "pure": ("-", "-", "", "return repr(x)", "None", None),
    # For the loops over a producer (ITERABLES): what the producer has
    # logged so far, which listing it before the loop changes.
    "reads_producer_log": ("-", "-", "", "return (repr(x), len(LOG))", "None", None),
    # -- G: a random generator reached through code -------------------------
    "numpy_generator_global": (
        "G",
        "1",
        "import numpy as np\nRNG = np.random.default_rng(7)",
        "return round(float(RNG.random()), 12)",
        "None",
        "numpy",
    ),
    "random_instance_global": (
        "G",
        "1",
        "import random\nRNG = random.Random(7)",
        "return round(RNG.random(), 12)",
        "None",
        None,
    ),
    "generator_in_default": (
        "G",
        "3",
        "import random",
        None,  # the helper is written with the default; see _helper()
        "None",
        None,
    ),
    "generator_in_object": (
        "G",
        "4",
        "import random\nclass Net:\n    def __init__(self):\n"
        "        self.rng = random.Random(7)\n    def run(self, x):\n"
        "        return round(self.rng.random() + x, 12)\nNET = Net()",
        "return NET.run(x)",
        "None",
        None,
    ),
    "random_subclass": (
        "G",
        "11",
        "import random\nclass Counting(random.Random):\n"
        "    def __init__(self):\n        super().__init__(7)\n        self.n = 0\n"
        "    def random(self):\n        self.n += 1\n        return self.n\n"
        "RNG = Counting()",
        "return RNG.random()",
        "None",
        None,
    ),
    "generator_as_dict_key": (
        "G",
        "12",
        "import random\nclass Key:\n    def __init__(self):\n"
        "        self.rng = random.Random(7)\n    def __hash__(self):\n"
        "        return 1\nTABLE = {Key(): 'v'}",
        "return round(next(iter(TABLE)).rng.random(), 12)",
        "None",
        None,
    ),
    "generator_by_globals": (
        "G",
        "13",
        "import random\nRNG = random.Random(7)",
        "return round(globals()['RNG'].random(), 12)",
        "None",
        None,
    ),
    "generator_behind_weakref": (
        "G",
        "17",
        "import random, weakref\nclass Box:\n    pass\nBOX = Box()\n"
        "BOX.rng = random.Random(7)\nREF = weakref.ref(BOX)",
        "return round(REF().rng.random(), 12)",
        "None",
        None,
    ),
    "global_random_module": (
        "G",
        "7",
        "import random",
        "return round(random.random(), 12)",
        "None",
        None,
    ),
    "torch_generator_global": (
        "G",
        "-",
        "import torch\nGEN = torch.Generator().manual_seed(7)",
        "return round(float(torch.rand(1, generator=GEN)), 6)",
        "None",
        "torch",
    ),
    # -- S: shared state reached through code --------------------------------
    # An in-place operator on a view of a global array: the global changes.
    "numpy_view_of_global_in_place": (
        "S",
        "operators (coordinator)",
        "import numpy as np\nOUTER = np.zeros(4)",
        "v = OUTER[:]\n    v += 1\n    return float(OUTER[0])",
        "OUTER.tolist()",
        "numpy",
    ),
    "global_dict_item": (
        "S",
        "18",
        "STATE = {'n': 0}",
        "STATE['n'] += 1\n    return STATE['n']",
        "STATE['n']",
        None,
    ),
    "global_statement": (
        "S",
        "18",
        "N = 0",
        "global N\n    N += 1\n    return N",
        "N",
        None,
    ),
    "itertools_count": (
        "S",
        "18",
        "import itertools\nIDS = itertools.count()",
        "return next(IDS)",
        "None",
        None,
    ),
    "class_attribute": (
        "S",
        "20",
        "class Counter:\n    n = 0\n    def bump(self):\n"
        "        type(self).n += 1\n        return type(self).n\nC = Counter()",
        "return C.bump()",
        "Counter.n",
        None,
    ),
    "classmethod_registry": (
        "S",
        "20",
        "class Reg:\n    items = []\n    @classmethod\n"
        "    def add(cls, v):\n        cls.items.append(v)\n        return len(cls.items)",
        "return Reg.add(x)",
        "list(Reg.items)",
        None,
    ),
    "staticmethod_counter": (
        "S",
        "20",
        "class K:\n    n = 0\n    @staticmethod\n    def bump():\n"
        "        K.n += 1\n        return K.n",
        "return K.bump()",
        "K.n",
        None,
    ),
    "closure_nonlocal": (
        "S",
        "21",
        "def _make():\n    n = 0\n    def bump():\n        nonlocal n\n"
        "        n += 1\n        return n\n    return bump\nBUMP = _make()",
        "return BUMP()",
        "None",
        None,
    ),
    "mutable_default": (
        "S",
        "22",
        "def remember(v, seen=[]):\n    seen.append(v)\n    return len(seen)",
        "return remember(x)",
        "None",
        None,
    ),
    "keyword_default": (
        "S",
        "22",
        "def remember(v, *, seen=[]):\n    seen.append(v)\n    return len(seen)",
        "return remember(x)",
        "None",
        None,
    ),
    "function_attribute": (
        "S",
        "-",
        "def tally():\n    tally.n = getattr(tally, 'n', 0) + 1\n    return tally.n",
        "return tally()",
        "None",
        None,
    ),
    "imported_module_global": (
        "S",
        "23",
        "",
        "import {sibling}\n    {sibling}.COUNT += 1\n    return {sibling}.COUNT",
        "__import__('{sibling}').COUNT",
        None,
    ),
    "with_global_alias": (
        "S",
        "15",
        "ACC = []\nclass Ctx:\n    def __init__(self, o):\n        self.o = o\n"
        "    def __enter__(self):\n        return self.o\n    def __exit__(self, *a):\n"
        "        return False\ndef get_acc():\n    return ACC",
        "with Ctx(get_acc()) as o:\n        o.append(x)\n    return len(ACC)",
        "list(ACC)",
        None,
    ),
    "lru_cache_mutable": (
        "S",
        "probe",
        "import functools\n@functools.lru_cache(maxsize=None)\n"
        "def table():\n    return []",
        "t = table()\n    t.append(x)\n    return len(t)",
        "None",
        None,
    ),
    "pyplot_current_figure": (
        "S",
        "probe (pyplot)",
        "import matplotlib\nmatplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\nplt.figure()",
        "plt.plot([0, 1], [x, x])\n    return x",
        "len(plt.gca().get_lines())",
        "matplotlib",
    ),
    # -- N: state reached by computed name -----------------------------------
    "sys_modules_lookup": (
        "N",
        "probe",
        "import sys\nCOUNT = 0",
        "m = sys.modules[__name__]\n    m.COUNT += 1\n    return m.COUNT",
        "COUNT",
        None,
    ),
    "frame_lookup": (
        "N",
        "probe",
        "import inspect\nFRAMEN = 0",
        "g = inspect.currentframe().f_globals\n    g['FRAMEN'] += 1\n    return g['FRAMEN']",
        "FRAMEN",
        None,
    ),
    # -- U: state that cannot be read ----------------------------------------
    "queue_global": (
        "U",
        "24",
        "import queue\nQ = queue.Queue()\nfor _i in range(100):\n    Q.put(_i)",
        "return Q.get() * 100 + x",
        "Q.qsize()",
        None,
    ),
    # -- V: a value changed where the digest could not see it ----------------
    "logger_level": (
        "V",
        "probe",
        "import logging\nLOG = logging.getLogger('{name}')\nLOG.setLevel(1)",
        "LOG.setLevel(LOG.level + 1)\n    return LOG.level",
        "None",
        None,
    ),
    "reduce_omits_state": (
        "V",
        "14, 19",
        "class Hidden:\n    def __init__(self):\n        self.n = 0\n"
        "    def get(self):\n        self.n += 1\n        return self.n\n"
        "    def __reduce__(self):\n        return (Hidden, ())\nH = Hidden()",
        "return H.get()",
        "H.n",
        None,
    ),
    "torch_grad": (
        "V",
        "25",
        "import torch\nW = torch.ones(3, requires_grad=True)",
        "(W * x).sum().backward()\n    return round(float(W.grad.sum()), 6)",
        "None",
        "torch",
    ),
    # -- E: an effect outside the process that the call classification must
    # see, or the overlap witness performs it a second time (a line written
    # twice). One per fail-open hole the scan of loop_calls found. The file
    # is in the interpreter's private working directory; observe() sorts its
    # lines, since pieces write them concurrently.
    "effect_through_unresolved_method": (
        "E",
        "scan 1",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\n"
        "class Journal:\n    def note(self, x):\n"
        "        with open(LOGFILE, 'a') as h:\n            h.write(f'{x}\\n')\n"
        "        return x\n"
        "def journal():\n    return Journal()",
        "j = journal()\n    return j.note(x)",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "effect_in_inherited_init": (
        "E",
        "scan 2",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\n"
        "class Noted:\n    def __init__(self, x):\n"
        "        with open(LOGFILE, 'a') as h:\n            h.write(f'{x}\\n')\n"
        "class Child(Noted):\n    pass",
        "Child(x)\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "effect_in_mapped_callable": (
        "E",
        "scan 3",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\n"
        "def record(x):\n    with open(LOGFILE, 'a') as h:\n"
        "        h.write(f'{x}\\n')\n    return x",
        "return sum(map(record, [x]))",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    # A listed function that calls what it is handed, handed a callable
    # the loop picks at run time: textwrap.indent's predicate.
    "effect_in_callable_picked_by_the_loop": (
        "E",
        "scan 3 (coordinator)",
        "import os\nimport textwrap\nLOGFILE = os.path.abspath('{name}.log')\n"
        "def write_line(line):\n    with open(LOGFILE, 'a') as h:\n"
        "        h.write(line.strip() + '\\n')\n    return True\n"
        "PREDICATES = [write_line]",
        "p = PREDICATES[x % 1]\n    textwrap.indent(str(x), ' ', p)\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    # The whole logging package was listed safe: a FileHandler writes.
    "effect_through_logging_handler": (
        "E",
        "scan 4",
        "import logging\nimport os\nLOGFILE = os.path.abspath('{name}.log')",
        "handler = logging.FileHandler(LOGFILE)\n"
        "    handler.emit(logging.makeLogRecord({'msg': str(x)}))\n"
        "    handler.close()\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    # An operator calls a method of its operand's class: a project
    # class's method with an effect, reached only through the operator.
    "dunder_binary_operator": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __add__(self, other):\n        _note(self.v)\n        return self.v",
        "return Rec(x) + 1",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_reflected_operator": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __radd__(self, other):\n        _note(self.v)\n        return self.v",
        "return 1 + Rec(x)",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_comparison": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __lt__(self, other):\n        _note(self.v)\n        return True",
        "Rec(x) < 0\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_augmented_assignment": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __iadd__(self, other):\n        _note(self.v)\n        return self",
        "r = Rec(x)\n    r += 1\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_getitem": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __getitem__(self, key):\n        _note(self.v)\n        return 0",
        "Rec(x)[0]\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_setitem": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __setitem__(self, key, value):\n        _note(self.v)",
        "r = Rec(x)\n    r[0] = 1\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_contains": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __contains__(self, item):\n        _note(self.v)\n        return True",
        "0 in Rec(x)\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_iteration": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __iter__(self):\n        _note(self.v)\n        return iter(())",
        "for _ in Rec(x):\n        pass\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_context_manager": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __enter__(self):\n        _note(self.v)\n        return self\n    def __exit__(self, *exc):\n        return False",
        "with Rec(x):\n        pass\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_property_get": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    @property\n    def doubled(self):\n        _note(self.v)\n        return 2 * self.v",
        "return Rec(x).doubled",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_getattr": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __getattr__(self, name):\n        _note(self.v)\n        return 0",
        "return Rec(x).missing",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_setattr": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __setattr__(self, name, value):\n        _note(self.v)\n        object.__setattr__(self, name, value)",
        "r = Rec(x)\n    r.w = 1\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_sorted_elements": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __lt__(self, other):\n        _note(self.v)\n        return self.v < other.v",
        "sorted([Rec(x), Rec(x + 1)])\n    return x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_truth_test": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __bool__(self):\n        _note(self.v)\n        return True",
        "if Rec(x):\n        return x\n    return -x",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    "dunder_format": (
        "E",
        "operators (coordinator)",
        "import os\nLOGFILE = os.path.abspath('{name}.log')\ndef _note(v):\n    with open(LOGFILE, 'a') as h:\n        h.write(str(v) + '\\n')\nclass Rec:\n    def __init__(self, v):\n        object.__setattr__(self, 'v', v)\n    def __format__(self, spec):\n        _note(self.v)\n        return 'r'",
        "return f'{Rec(x)}' + str(x)",
        "sorted(open(LOGFILE).read().split()) if os.path.exists(LOGFILE) else []",
        None,
    ),
    # -- C: what the caller set before the call ------------------------------
    "caller_set_module_attribute": (
        "C",
        "probe (route 9)",
        "",
        "import {sibling}\n    return {sibling}.DT * x",
        "None",
        None,
    ),
}

#: Review F, invariants T and P (clustrix/AGENTS.md). Routes whose helper
#: returns something a pickle does not bring back as it is: name -> (rows,
#: setup, body, observe, needs). ``SOURCES()`` lists what the value came
#: from, which the collector ``changed_after`` changes after the loop.
_VALUES: Dict[str, Tuple[str, str, str, str, Optional[str]]] = {
    "shared_nan": (
        "F3",
        "NAN = float('nan')",
        "return [NAN, NAN, float('nan')]",
        "None",
        None,
    ),
    "library_nan": (
        "F3",
        "import math\nimport numpy as np",
        "return (np.nan, math.nan, np.float64('nan'), float('nan'))",
        "None",
        "numpy",
    ),
    "nan_met_twice": (
        "F3",
        "NAN = float('nan')\nSEEN = [NAN, 1.0]",
        "row = [NAN, float(x)]\nreturn (NAN in SEEN, row == [NAN, float(x)], row)",
        "None",
        None,
    ),
    "object_of_a_global": (
        "F5",
        "HELD = {'a': [1]}\nSOURCES = lambda: [HELD['a']]",
        "return HELD['a']",
        "HELD",
        None,
    ),
    "object_in_a_new_one": (
        "F5",
        "HELD = [1]\nSOURCES = lambda: [HELD]",
        "return {'x': x, 'held': (HELD, [HELD])}",
        "HELD",
        None,
    ),
    "object_of_a_closure": (
        "F5",
        "def outer():\n    cell = [1]\n    def inner(x):\n        return cell\n"
        "    return inner\nINNER = outer()\nSOURCES = lambda: [INNER(0)]",
        "return INNER(x)",
        "INNER(0)",
        None,
    ),
    "object_of_a_default": (
        "F5",
        "def inner(x, held=[1]):\n    return held\nSOURCES = lambda: [inner(0)]",
        "return [inner(x)]",
        "inner(0)",
        None,
    ),
    "object_of_a_class": (
        "F5",
        "class Holder:\n    held = [1]\nSOURCES = lambda: [Holder.held]",
        "return Holder().held",
        "Holder.held",
        None,
    ),
    "object_of_a_cache": (
        "F5",
        "import functools\n@functools.lru_cache(None)\ndef cached(k):\n"
        "    return [k]\nSOURCES = lambda: [cached(0), cached(1)]",
        "return cached(x % 2)",
        "[cached(0), cached(1)]",
        None,
    ),
    "object_of_an_instance": (
        "F5",
        "class Net:\n    def __init__(self):\n        self.held = [1]\n"
        "NET = Net()\nSOURCES = lambda: [NET.held]",
        "return (NET.held, x)",
        "NET.held",
        None,
    ),
    "tensor_with_a_graph": (
        "F1",
        "import torch\nW = torch.ones(2, requires_grad=True)",
        "return (W * float(x)).sum()",
        "W.grad",
        "torch",
    ),
    "tensor_view": (
        "F8",
        "import torch\nT = torch.arange(6.0)\nSOURCES = lambda: [T]",
        "return T[x % 4 : x % 4 + 2]",
        "T",
        "torch",
    ),
    "tensor_detached": (
        "F8",
        "import torch\nT = torch.arange(6.0)\nSOURCES = lambda: [T]",
        "return T.detach()",
        "T",
        "torch",
    ),
    "tensor_of_its_own": (
        "-",
        "import torch",
        "return torch.arange(3.0) * float(x)",
        "None",
        "torch",
    ),
    "tensors_that_share": (
        "F8",
        "import torch",
        "t = torch.arange(4.0) + float(x)\nreturn (t, t[:2], t.detach())",
        "None",
        "torch",
    ),
    "array_view": (
        "F8",
        "import numpy as np\nA = np.arange(6.0)\nSOURCES = lambda: [A]",
        "return A[x % 4 : x % 4 + 2]",
        "A",
        "numpy",
    ),
    "array_through_asarray": (
        "F8",
        "import numpy as np\nA = np.arange(6.0)\nSOURCES = lambda: [A]",
        "return np.asarray(A)",
        "A",
        "numpy",
    ),
    "array_read_only": (
        "F6",
        "import numpy as np",
        "a = np.arange(3.0) + x\na.flags.writeable = False\nreturn a",
        "None",
        "numpy",
    ),
    "masked_array": (
        "F6",
        "import numpy as np",
        "a = np.ma.masked_greater(np.arange(4.0) + x % 3, 3)\n"
        "a.harden_mask()\nreturn (a, np.ma.array([1.0, x]))",
        "None",
        "numpy",
    ),
    "state_left_out": (
        "F6",
        "class P:\n    def __init__(self, v):\n        self.v = v\n"
        "        self.cache = {'a': v}\n    def __getstate__(self):\n"
        "        return {'v': self.v, 'cache': None}\n    def __repr__(self):\n"
        "        return 'P(%r)' % (vars(self),)",
        "return P(x)",
        "None",
        None,
    ),
    "state_worked_out_again": (
        "F6",
        "MADE = []\nclass P:\n    def __init__(self, v):\n        self.v = v\n"
        "        MADE.append(v)\n    def __reduce__(self):\n"
        "        return (P, (self.v,))\n    def __repr__(self):\n"
        "        return 'P(%r)' % (vars(self),)",
        "return P(x)",
        "None",
        None,
    ),
    "error_with_a_cause": (
        "F6",
        "",
        "try:\n    try:\n        raise KeyError(x)\n    except KeyError as inner:\n"
        "        raise ValueError(x) from inner\nexcept ValueError as outer:\n"
        "    return outer",
        "None",
        None,
    ),
    "address_in_a_set": (
        "F4",
        "class N:\n    pass\nHELD = [N() for _ in range(4)]\n"
        "SKIP = {id(HELD[1]), id(HELD[2])}",
        "return id(HELD[x % 4]) in SKIP",
        "None",
        None,
    ),
    "hash_in_a_set": (
        "F4",
        "class N:\n    pass\nHELD = [N() for _ in range(4)]\n"
        "SKIP = {hash(HELD[1]), hash(HELD[2])}",
        "return hash(HELD[x % 4]) in SKIP",
        "None",
        None,
    ),
}

#: A library's setting of the whole process: name -> (setup, the call that
#: sets it, how to read it, the call that puts it back, needs).
_SETTERS: Dict[str, Tuple[str, str, str, str, Optional[str]]] = {
    "sets_first_weekday": (
        "import calendar",
        "calendar.setfirstweekday(x % 7)",
        "calendar.firstweekday()",
        "calendar.setfirstweekday(0)",
        None,
    ),
    "sets_time_zone_path": (
        "import zoneinfo",
        "zoneinfo.reset_tzpath(['/tmp/x'])",
        "'/tmp/x' in zoneinfo.TZPATH",
        "zoneinfo.reset_tzpath()",
        None,
    ),
    "sets_a_logger": (
        "import logging",
        "logging.getLogger('{name}').propagate = False",
        "logging.getLogger('{name}').propagate",
        "None",
        None,
    ),
    "registers_a_class": (
        "import collections.abc\nclass Q:\n    pass",
        "collections.abc.Sized.register(Q)",
        "isinstance(Q(), collections.abc.Sized)",
        "None",
        None,
    ),
    "registers_an_implementation": (
        "import functools\n@functools.singledispatch\ndef shown(v):\n"
        "    return 'any'",
        "shown.register(int)(lambda v: 'int')",
        "shown(1)",
        "None",
        None,
    ),
    "sets_numpy_buffer": (
        "import numpy as np",
        "np.setbufsize(16 * (100 + x % 5))",
        "np.getbufsize()",
        "np.setbufsize(8192)",
        "numpy",
    ),
    "sets_special_errors": (
        "import scipy.special as sc",
        "sc.seterr(domain='raise')",
        "sc.geterr()['domain']",
        "sc.seterr(domain='ignore')",
        "scipy",
    ),
    "sets_interactive": (
        "import matplotlib",
        "matplotlib.interactive(True)",
        "matplotlib.is_interactive()",
        "matplotlib.interactive(False)",
        "matplotlib",
    ),
    "sets_a_torch_hook": (
        "import torch\nfrom torch.nn.modules import module as m",
        "m.register_module_forward_hook(print)",
        "len(m._global_forward_hooks)",
        "m._global_forward_hooks.clear()",
        "torch",
    ),
    "sets_argument_checks": (
        "import torch",
        "torch.distributions.Distribution.set_default_validate_args(False)",
        "torch.distributions.Distribution._validate_args",
        "torch.distributions.Distribution.set_default_validate_args(True)",
        "torch",
    ),
}


def _indented(body: str) -> str:
    """A helper's body of several lines, as ``_helper`` puts it in place."""
    return body.replace("\n", "\n    ")


ROUTES.update(
    {
        name: ("T", rows, setup, _indented(body), observe, needs)
        for name, (rows, setup, body, observe, needs) in _VALUES.items()
    }
)
ROUTES.update(
    {
        name: (
            "P",
            "F7",
            f"{setup}\ndef read():\n    found = {read}\n    {restore}\n    return found",
            _indented(f"{call}\nreturn x"),
            "read()",
            needs,
        )
        for name, (setup, call, read, restore, needs) in _SETTERS.items()
    }
)

#: name -> the call expression the loop body makes, given the helper's name.
CARRIERS: Dict[str, str] = {
    "direct": "{h}(x)",
    "method": "CARRIER.call(x)",
    "dict_of_callables": "CALLS['h'](x)",
    "partial": "PARTIAL(x)",
    "lambda": "(lambda v: {h}(v))(x)",
}

#: name -> (before the loop, the write, after the loop).
COLLECTORS: Dict[str, Tuple[str, str, str]] = {
    "append": ("out = []", "out.append({call})", "return out"),
    "dict": ("out = {}", "out[x] = {call}", "return sorted(out.items())"),
    "plus_equals": ("out = []", "out += [{call}]", "return out"),
    # Review F: what the loop collects into is not only a container, and
    # what it collected is written to once the loop is over.
    "changed_after": ("out = []", "out.append({call})", "touch()\n    return out"),
    "object_that_counts": (
        "out = Results()",
        "out.add(({call}, len(ADDED)))",
        "return out.rows",
    ),
    "keys_that_count": (
        "out = {}",
        "out[Key(x)] = ({call}, len(HASHED))",
        "return list(out.values())",
    ),
}

#: What the collectors above use, in every case's module.
_COLLECTING = """
ADDED = []
class Results:
    def __init__(self):
        self.rows = []
    def add(self, row):
        ADDED.append(1)
        self.rows.append(row)
HASHED = []
class Key:
    def __init__(self, v):
        self.v = v
    def __hash__(self):
        HASHED.append(1)
        return hash(str(self.v)) if isinstance(self.v, str) else 7
    def __eq__(self, other):
        return self.v == other.v
SOURCES = lambda: []
def touch():
    for source in SOURCES():
        if isinstance(source, list):
            source.append(99)
        else:
            source[0] = 99
"""

#: name -> (class, review rows, the loop's iterable, setup). Routes whose
#: state is the iterable itself: the loop runs over it, the body is plain.
ITERABLES: Dict[str, Tuple[str, str, str, str]] = {
    "list": ("-", "-", "list(range(START, START + N_ITEMS))", ""),
    "chain_from_generators": (
        "L",
        "8",
        "itertools.chain.from_iterable([produce(LOG)])",
        "import itertools\nLOG = []\ndef produce(log):\n    for t in range(N_ITEMS):\n"
        "        log.append(t)\n        yield t",
    ),
    "zip_with_generator": (
        "L",
        "16",
        "zip(produce(LOG), range(N_ITEMS))",
        "LOG = []\ndef produce(log):\n    for t in range(N_ITEMS):\n"
        "        log.append(t)\n        yield t",
    ),
    "chain_with_lazy_iterable": (
        "L",
        "10",
        "itertools.chain(range(2), Lazy(LOG))",
        "import itertools\nLOG = []\nclass Lazy:\n    def __init__(self, log):\n"
        "        self.log = log\n    def __iter__(self):\n"
        "        for t in range(N_ITEMS - 2):\n            self.log.append(t)\n"
        "            yield t",
    ),
}

#: Cases whose loop is not "call a helper, collect its result": name ->
#: (class, review rows, the whole module, needs). Each defines ``f``,
#: ``ARGS`` and ``observe``; ``{sibling}`` is a project module beside it
#: whose source is in :data:`SIBLINGS`.
WHOLE_CASES: Dict[str, Tuple[str, str, str, Optional[str]]] = {
    # A loop over an argument that a helper with no source changes as the
    # loop goes: a direct call reads each item after the iterations before
    # it ran. The in-order run used to iterate the items listed before the
    # loop, and the reach check missed what a flat iterator reads.
    "producer_a_helper_changes": (
        "V",
        "-",
        "import numpy as np\n"
        "exec('def bump_all(a):\\n    a += 1\\n')\n"
        "def f(a):\n    out = []\n    for v in a:\n        out.append(float(v))\n"
        "        bump_all(a)\n    return out, a.tolist()\n"
        "ARGS = lambda: (np.zeros(N_ITEMS),)\nobserve = lambda: None\n",
        "numpy",
    ),
    "producer_flat_a_helper_changes": (
        "V",
        "-",
        "import numpy as np\n"
        "exec('def bump_all(a):\\n    a += 1\\n')\n"
        "def f(a):\n    out = []\n    for v in a.flat:\n        out.append(float(v))\n"
        "        bump_all(a)\n    return out, a.tolist()\n"
        "ARGS = lambda: (np.zeros(N_ITEMS),)\nobserve = lambda: None\n",
        "numpy",
    ),
    # An iteration raises unless an earlier one has changed ``holder``
    # through a helper with no source: only a piece after the first meets
    # the error, which a direct call never raises.
    "error_after_a_hidden_change": (
        "V",
        "-",
        "exec('def bump(h):\\n    h[0] += 1\\n')\n"
        "def f(xs, holder):\n    out = []\n    for i, v in enumerate(xs):\n"
        "        if i > 0 and holder[0] == 0:\n"
        "            raise ValueError('holder still 0 at %d' % i)\n"
        "        out.append(v)\n        bump(holder)\n    return out, list(holder)\n"
        "ARGS = lambda: (list(range(N_ITEMS)), [0])\nobserve = lambda: None\n",
        None,
    ),
    "torch_view_of_collector": (
        "M",
        "26",
        "import numpy as np\nimport torch\n"
        "def f(xs):\n    acc = np.zeros(N_ITEMS)\n    view = torch.from_numpy(acc)\n"
        "    for x in xs:\n        acc[x] = float(view.sum()) + 1\n    return acc.tolist()\n"
        "ARGS = lambda: (list(range(N_ITEMS)),)\nobserve = lambda: None\n",
        "torch",
    ),
    "module_rng_in_body": (
        "G",
        "5",
        "import {sibling}\n"
        "def f(xs):\n    out = []\n    for x in xs:\n"
        "        out.append(round(float({sibling}.RNG.random()), 12))\n    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)),)\nobserve = lambda: None\n",
        "numpy",
    ),
    "module_rng_in_helper": (
        "G",
        "2",
        "import {sibling}\n"
        "def noisy(x):\n    return round(float({sibling}.RNG.random()) + x, 12)\n"
        "def f(xs):\n    out = []\n    for x in xs:\n        out.append(noisy(x))\n"
        "    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)),)\nobserve = lambda: None\n",
        "numpy",
    ),
    "helper_changes_its_argument": (
        "V",
        "6, 14",
        "class Hidden:\n    def __init__(self):\n        self.n = 0\n"
        "    def __reduce__(self):\n        return (Hidden, ())\n"
        "def step(o):\n    setattr(o, 'n', o.n + 1)\n    return o.n\n"
        "def f(o, xs):\n    out = []\n    for x in xs:\n        out.append(step(o))\n"
        "    return out, o.n\n"
        "ARGS = lambda: (Hidden(), list(range(N_ITEMS)))\nobserve = lambda: None\n",
        None,
    ),
    "train_epoch_comprehension": (
        "V",
        "6",
        "import torch\n"
        "def train_epoch(model, opt, X, y):\n    opt.zero_grad()\n"
        "    loss = ((model(X).squeeze(-1) - y) ** 2).mean()\n    loss.backward()\n"
        "    opt.step()\n    return round(loss.item(), 6)\n"
        "def f(model, opt, X, y):\n    return [train_epoch(model, opt, X, y) for _ in range(N_ITEMS)]\n"
        "def ARGS():\n    torch.manual_seed(0)\n    model = torch.nn.Linear(3, 1)\n"
        "    opt = torch.optim.SGD(model.parameters(), lr=0.1)\n"
        "    return model, opt, torch.ones(16, 3), torch.zeros(16)\n"
        "observe = lambda: None\n",
        "torch",
    ),
    "manual_seed_in_helper": (
        "G",
        "7",
        "import torch\n"
        "def draw(x):\n    torch.manual_seed(x % 2)\n    return round(float(torch.rand(1)), 6)\n"
        "def f(xs):\n    out = []\n    for x in xs:\n        out.append(draw(x) + float(torch.rand(1)))\n"
        "    return [round(v, 6) for v in out]\n"
        "ARGS = lambda: (list(range(N_ITEMS)),)\nobserve = lambda: None\n",
        "torch",
    ),
    # The producer's log handed to the function, as reviews 1 and 2 wrote
    # them (rows 8, 10, 16): the body reads how far the producer has run.
    "chain_from_generators_reading_log": (
        "L",
        "8",
        "import itertools\n"
        "def produce(log):\n    for t in range(N_ITEMS):\n        log.append(t)\n"
        "        yield t\n"
        "def f(log):\n    out = []\n"
        "    for x in itertools.chain.from_iterable([produce(log)]):\n"
        "        out.append((x, len(log)))\n    return out\n"
        "ARGS = lambda: ([],)\nobserve = lambda: None\n",
        None,
    ),
    "chain_with_lazy_iterable_reading_log": (
        "L",
        "10",
        "import itertools\n"
        "class Lazy:\n    def __init__(self, log):\n        self.log = log\n"
        "    def __iter__(self):\n        for t in range(N_ITEMS - 2):\n"
        "            self.log.append(t)\n            yield t\n"
        "def f(log):\n    out = []\n"
        "    for x in itertools.chain(range(2), Lazy(log)):\n"
        "        out.append((x, len(log)))\n    return out\n"
        "ARGS = lambda: ([],)\nobserve = lambda: None\n",
        None,
    ),
    "zip_with_generator_reading_log": (
        "L",
        "16",
        "def produce(log):\n    for t in range(N_ITEMS):\n        log.append(t)\n"
        "        yield t\n"
        "def f(log):\n    out = []\n"
        "    for a, b in zip(produce(log), range(N_ITEMS)):\n"
        "        out.append((a, b, len(log)))\n    return out\n"
        "ARGS = lambda: ([],)\nobserve = lambda: None\n",
        None,
    ),
    # Review A3/B (5b42079): a collector a module global holds, read back
    # through code the body calls. A piece does not perform its writes, so
    # it read the collector stale (``[0]*9``) or raised KeyError.
    "collector_read_back_through_a_helper": (
        "R",
        "27",
        "HOLDER = {}\n"
        "def seen():\n    return HOLDER['out']\n"
        "def f(xs):\n    out = []\n    HOLDER['out'] = out\n    for x in xs:\n"
        "        out.append(len(seen()))\n    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)),)\nobserve = lambda: None\n",
        None,
    ),
    "collector_read_back_through_a_property": (
        "R",
        "27",
        "HOLDER = {}\n"
        "class Box:\n    @property\n    def seen(self):\n        return HOLDER['out']\n"
        "def f(xs, box):\n    out = []\n    HOLDER['out'] = out\n    for x in xs:\n"
        "        out.append(len(box.seen))\n    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)), Box())\nobserve = lambda: None\n",
        None,
    ),
    "collector_read_back_through_a_method": (
        "R",
        "27",
        "HOLDER = {}\n"
        "class Box:\n    def count(self):\n        return len(HOLDER['out'])\n"
        "def f(xs, box):\n    out = []\n    HOLDER['out'] = out\n    for x in xs:\n"
        "        out.append(box.count())\n    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)), Box())\nobserve = lambda: None\n",
        None,
    ),
    # Read back through objects the search passed without counting: the
    # dict behind a bound builtin, a library wrapper's registry (audit of
    # A3, p1/p2).
    "collector_read_back_through_a_bound_method": (
        "R",
        "33",
        "HOLDER = {}\nBOUND = HOLDER.get\n"
        "def f(xs):\n    out = []\n    HOLDER['out'] = out\n    for x in xs:\n"
        "        out.append(len(BOUND('out')))\n    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)),)\nobserve = lambda: None\n",
        None,
    ),
    "collector_read_back_through_a_dispatcher": (
        "R",
        "33",
        "import functools\nHOLDER = {}\n"
        "@functools.singledispatch\ndef seen(x):\n    return HOLDER['out']\n"
        "def f(xs):\n    out = []\n    HOLDER['out'] = out\n    for x in xs:\n"
        "        out.append(len(seen(x)))\n    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)),)\nobserve = lambda: None\n",
        None,
    ),
    "collector_read_back_through_a_metaclass_property": (
        "R",
        "27",
        "HOLDER = {}\n"
        "class Meta(type):\n    @property\n    def seen(cls):\n"
        "        return HOLDER['out']\n"
        "class Klass(metaclass=Meta):\n    pass\n"
        "def f(xs, klass):\n    out = []\n    HOLDER['out'] = out\n    for x in xs:\n"
        "        out.append(len(klass.seen))\n    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)), Klass)\nobserve = lambda: None\n",
        None,
    ),
    # The first piece draws from its worker's own ``random``, which the
    # caller seeded (the harness's ``seed()``): its error is one a direct
    # call never meets, and its success would have been refused.
    "first_piece_error_from_a_drawing_argument": (
        "X",
        "28",
        "import random\n"
        "FIRST = random.Random(0).random()\n"
        "def f(xs, draw):\n    out = []\n    for x in xs:\n        v = draw()\n"
        "        if x == xs[0] and v != FIRST:\n"
        "            raise ValueError('a draw the caller never made')\n"
        "        out.append(round(v, 12))\n    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)), lambda: random.random())\n"
        "observe = lambda: None\n",
        None,
    ),
    # The same, raising an error whose pickle is ``(cls, args)``: a mark
    # kept on the exception was lost on the way back (audit of A3, p3).
    "first_piece_error_whose_pickle_drops_its_attributes": (
        "X",
        "32",
        "import json, random\n"
        "FIRST = random.Random(0).random()\n"
        "def f(xs, draw):\n    out = []\n    for x in xs:\n        v = draw()\n"
        "        if x == xs[0] and v != FIRST:\n"
        "            raise json.JSONDecodeError('a draw the caller never made', 'd', 0)\n"
        "        out.append(round(v, 12))\n    return out\n"
        "ARGS = lambda: (list(range(N_ITEMS)), lambda: random.random())\n"
        "observe = lambda: None\n",
        None,
    ),
    # The caller set a project module's state after importing it; a worker
    # imports the module afresh, and the first piece raises KeyError.
    "first_piece_error_from_module_state": (
        "X",
        "29",
        "import {sibling}\n"
        "def f(xs):\n    out = []\n    for x in xs:\n"
        "        out.append({sibling}.scaled(x))\n    return out\n"
        "def ARGS():\n    {sibling}.setup(3)\n    return (list(range(N_ITEMS)),)\n"
        "observe = lambda: None\n",
        None,
    ),
    # A mappingproxy is C, but its iteration is the wrapped mapping's own
    # ``__iter__``: one that hands each key out once was iterated a second
    # time, one that raises half way was listed ahead of the loop.
    "proxy_over_a_draining_mapping": (
        "P",
        "30",
        "import types\nfrom collections.abc import Mapping\n"
        "CALLS = [0]\n"
        "class Drain(Mapping):\n    def __init__(self):\n"
        "        self.keys_ = list(range(N_ITEMS))\n"
        "    def __getitem__(self, k):\n        return k\n"
        "    def __len__(self):\n        return len(self.keys_)\n"
        "    def __iter__(self):\n        CALLS[0] += 1\n        while self.keys_:\n"
        "            yield self.keys_.pop(0)\n"
        "def f(src):\n    out = []\n    for x in src:\n        out.append(x * 2)\n"
        "    return out\n"
        "def ARGS():\n    CALLS[0] = 0\n    return (types.MappingProxyType(Drain()),)\n"
        "observe = lambda: CALLS[0]\n",
        None,
    ),
    "proxy_over_a_mapping_that_raises": (
        "P",
        "30",
        "import types\nfrom collections.abc import Mapping\n"
        "class Half(Mapping):\n"
        "    def __getitem__(self, k):\n        return k\n"
        "    def __len__(self):\n        return N_ITEMS\n"
        "    def __iter__(self):\n        for k in range(N_ITEMS):\n"
        "            if k == N_ITEMS // 2:\n"
        "                raise RuntimeError('the source ran out')\n"
        "            yield k\n"
        "ACC = []\n"
        "def f(src, acc):\n    for x in src:\n        acc.append(x * 2)\n    return acc\n"
        "def ARGS():\n    ACC.clear()\n    return (types.MappingProxyType(Half()), ACC)\n"
        "observe = lambda: list(ACC)\n",
        None,
    ),
    # A BaseException the loop's own code raises: a direct call leaves what
    # the iterations before it collected; the divided call left nothing.
    "base_exception_in_an_iteration": (
        "B",
        "31",
        "class Stop(BaseException):\n    pass\n"
        "ACC = []\n"
        "def f(xs, acc):\n    for x in xs:\n"
        "        if x == xs[len(xs) // 2]:\n            raise Stop('stopped')\n"
        "        acc.append(x * 10)\n    return acc\n"
        "def ARGS():\n    ACC.clear()\n    return (list(range(N_ITEMS)), ACC)\n"
        "observe = lambda: list(ACC)\n",
        None,
    ),
    "generator_raises_midway": (
        "L",
        "9",
        "def produce():\n    for t in range(N_ITEMS):\n        if t == 2:\n"
        "            raise ValueError('producer failed')\n        yield t\n"
        "import itertools\n"
        "def f(seen):\n    for x in itertools.chain.from_iterable([produce()]):\n"
        "        seen.append(x * 10)\n    return seen\n"
        "SEEN = []\nARGS = lambda: (SEEN,)\nobserve = lambda: list(SEEN)\n",
        None,
    ),
}

#: route -> the source of the project module the case imports.
SIBLINGS: Dict[str, str] = {
    "imported_module_global": "COUNT = 0\n",
    "caller_set_module_attribute": "DT = 0.1\n",
    "module_rng_in_body": "import numpy as np\nRNG = np.random.default_rng(7)\n",
    "module_rng_in_helper": "import numpy as np\nRNG = np.random.default_rng(7)\n",
    "first_piece_error_from_module_state": (
        "CONFIG = {}\n"
        "def setup(scale):\n    CONFIG['scale'] = scale\n"
        "def scaled(x):\n    return x * CONFIG['scale']\n"
    ),
}

#: Review C's route families (``WHOLE_CASES`` entries, kind "C1".."C5").
#: Each is a whole module; ``{sibling}`` is its project module.

# C1: an object a module's global holds, met as an item, must be that
# object in a piece: ``x is S``, ``x in {S}``, ``d[S]``.
_C1_SENTINELS = {
    "project": ("import {sibling}", "{sibling}.MISSING"),
    "dataclasses": ("import dataclasses", "dataclasses.MISSING"),
    "inspect": ("import inspect", "inspect.Parameter.empty"),
    "enum": ("import {sibling}", "{sibling}.Color.RED"),
}
for _kind, (_import, _s) in _C1_SENTINELS.items():
    for _test, _expr in (
        ("is", "x is S"),
        ("in_set", "x in {S}"),
        ("dict_key", "TABLE.get(x, -1)"),
    ):
        WHOLE_CASES[f"c1_{_kind}_{_test}"] = (
            "C1",
            "C1",
            f"{_import}\nS = {_s}\nTABLE = {{S: 1}}\n"
            "def f(xs):\n    out = []\n    for x in xs:\n"
            f"        out.append(repr({_expr}))\n    return out\n"
            "ARGS = lambda: ([S if i % 3 == 0 else i for i in range(N_ITEMS)],)\n"
            "observe = lambda: None\n",
            None,
        )
        SIBLINGS[f"c1_{_kind}_{_test}"] = (
            "import enum\nMISSING = object()\n"
            "class Color(enum.Enum):\n    RED = 1\n    BLUE = 2\n"
        )

# C2: the object the loop runs over, grown or shrunk as it goes by a
# helper with no source; a direct call iterates what it holds then (or
# raises, for a mapping or a deque changed while iterated).
_C2_SOURCES = {
    "list_subclass": "class L(list):\n    pass\nmake = lambda: L(range(N_ITEMS))",
    "dict_subclass": "class D(dict):\n    pass\n"
    "make = lambda: D((i, i) for i in range(N_ITEMS))",
    "ordered_dict": "import collections\n"
    "make = lambda: collections.OrderedDict((i, i) for i in range(N_ITEMS))",
    "deque": "import collections\nmake = lambda: collections.deque(range(N_ITEMS))",
    "user_sequence": "class Seq:\n    def __init__(self, items):\n"
    "        self.items = list(items)\n"
    "    def __len__(self):\n        return len(self.items)\n"
    "    def __getitem__(self, i):\n        return self.items[i]\n"
    "    def append(self, v):\n        self.items.append(v)\n"
    "    def pop(self):\n        return self.items.pop()\n"
    "make = lambda: Seq(range(N_ITEMS))",
}
_C2_CHANGES = {
    # A dict grows by a new key, anything else by appending.
    "grown": "exec('def change_hidden(s, x):\\n"
    "    if len(s) < 2 * N_ITEMS:\\n"
    "        if isinstance(s, dict):\\n"
    "            s[len(s) + 100] = x\\n"
    "        else:\\n"
    "            s.append(x)\\n', globals())\n",
    "shrunk": "exec('def change_hidden(s, x):\\n"
    "    if len(s) > N_ITEMS // 2:\\n"
    "        if isinstance(s, dict):\\n"
    "            s.popitem()\\n"
    "        else:\\n"
    "            s.pop()\\n', globals())\n",
}
for _source, _make in _C2_SOURCES.items():
    for _change, _helper_src in _C2_CHANGES.items():
        WHOLE_CASES[f"c2_{_source}_{_change}"] = (
            "C2",
            "C2",
            f"{_make}\n{_helper_src}"
            "def f(s):\n    out = []\n    for x in s:\n"
            "        out.append(repr(x))\n        change_hidden(s, x)\n"
            "    return out, len(s)\n"
            "ARGS = lambda: (make(),)\nobserve = lambda: None\n",
            None,
        )

# C3: a project module's global the caller changed after importing it,
# read in the loop other than as ``module.NAME``.
_C3_READS = {
    "getattr_constant": "getattr(M, 'SCALE')",
    "getattr_computed": "getattr(M, 'SC' + 'ALE')",
    "attrgetter": "GET(M)",
    "partial_getattr": "PART()",
    "vars": "vars(M)['SCALE']",
    "module_dict": "M.__dict__['SCALE']",
    "import_module": "importlib.import_module(NAME).SCALE",
    "rebound_function": "M.LOSS(1)",
}
for _read, _expr in _C3_READS.items():
    WHOLE_CASES[f"c3_{_read}"] = (
        "C3",
        "C3",
        "import functools, importlib, operator\n"
        "import {sibling} as M\nNAME = '{sibling}'\n"
        "GET = operator.attrgetter('SCALE')\n"
        "PART = functools.partial(getattr, M, 'SCALE')\n"
        "def f(xs):\n    out = []\n    for x in xs:\n"
        f"        out.append(x * {_expr})\n    return out\n"
        "def ARGS():\n    M.SCALE = 5\n    M.LOSS = M.loss_b\n"
        "    return (list(range(N_ITEMS)),)\n"
        "def observe():\n    M.SCALE = 1\n    M.LOSS = M.loss_a\n",
        None,
    )
    SIBLINGS[f"c3_{_read}"] = (
        "SCALE = 1\n"
        "def loss_a(x):\n    return x + 1\n"
        "def loss_b(x):\n    return x * 100\n"
        "LOSS = loss_a\n"
    )

# C4: a body that records the warnings it raises, under each action the
# caller set, as a filter and as ``warnings.defaultaction``.
for _action in ("default", "once", "module", "always", "ignore", "error"):
    for _how, _setup in (
        ("filter", f"warnings.simplefilter({_action!r})"),
        (
            "defaultaction",
            f"warnings.resetwarnings()\n    warnings.defaultaction = {_action!r}",
        ),
    ):
        WHOLE_CASES[f"c4_{_how}_{_action}"] = (
            "C4",
            "C4",
            "import warnings\n"
            "def warn(x):\n    warnings.warn('same text', UserWarning)\n"
            "    if x % 2:\n        warnings.warn('odd %d' % x, UserWarning)\n"
            "def f(xs):\n    counts = []\n    for x in xs:\n"
            "        with warnings.catch_warnings(record=True) as seen:\n"
            "            warn(x)\n"
            "        counts.append(len(seen))\n    return counts\n"
            f"def ARGS():\n    {_setup}\n    return (list(range(N_ITEMS)),)\n"
            "def observe():\n    warnings.defaultaction = 'default'\n",
            None,
        )

# C5: an error raised with a cause, with an implicit context, and with
# its context suppressed, in the first piece's iteration or a later one's.
_C5_RAISES = {
    "from_cause": "raise ValueError('outer %d' % x) from KeyError('inner')",
    "implicit_context": "try:\n                {}['k']\n"
    "            except KeyError:\n"
    "                raise ValueError('outer %d' % x)",
    "from_none": "try:\n                {}['k']\n"
    "            except KeyError:\n"
    "                raise ValueError('outer %d' % x) from None",
}
for _where, _at in (("first", "0"), ("later", "N_ITEMS - 2")):
    for _kind, _raise in _C5_RAISES.items():
        WHOLE_CASES[f"c5_{_kind}_{_where}"] = (
            "C5",
            "C5",
            "def f(xs):\n    out = []\n    for x in xs:\n"
            f"        if x == {_at}:\n            {_raise}\n"
            "        out.append(x)\n    return out\n"
            "ARGS = lambda: (list(range(N_ITEMS)),)\nobserve = lambda: None\n",
            None,
        )

# Review E, E1 ("shared"): an object a project module's global holds that
# the loop is also handed -- as an item, inside an argument, or through a
# second global -- is one object in a piece, or the loop runs in order.
_SHARED_SIBLING = (
    "class Box:\n    def __init__(self, v):\n        self.v = v\n"
    "REG = [Box(i) for i in range(64)]\n"
    "FIRST = REG[0]\n"
    "BY_NAME = {'first': REG[0]}\n"
)
_SHARED_BODIES = {
    # an item the global holds
    "item_in_global": ("xs", "x in M.REG", "(list(M.REG[:N_ITEMS]),)"),
    "item_index": ("xs", "M.REG.index(x)", "(list(M.REG[:N_ITEMS]),)"),
    # an argument holding what the global holds
    "argument_and_global": (
        "xs, reg",
        "(x in reg, reg[0] is M.REG[0])",
        "(list(range(N_ITEMS)), M.REG)",
    ),
    # two globals holding one object, items plain
    "two_globals": (
        "xs",
        "(M.FIRST is M.REG[0], M.BY_NAME['first'] is M.FIRST)",
        "(list(range(N_ITEMS)),)",
    ),
    # an item changed through the global the loop reads back
    "item_changed": (
        "xs",
        "(setattr(x, 'v', x.v + 100), sum(b.v for b in M.REG))[1]",
        "(list(M.REG[:N_ITEMS]),)",
    ),
}
for _shape, (_params, _expr, _args) in _SHARED_BODIES.items():
    WHOLE_CASES[f"shared_{_shape}"] = (
        "E1",
        "E1",
        "import {sibling} as M\n"
        f"def f({_params}):\n    out = []\n    for x in xs:\n"
        f"        out.append(repr({_expr}))\n    return out\n"
        f"ARGS = lambda: {_args}\n"
        "def observe():\n    seen = [b.v for b in M.REG]\n"
        "    for i, b in enumerate(M.REG):\n        b.v = i\n    return seen\n",
        None,
    )
    SIBLINGS[f"shared_{_shape}"] = _SHARED_SIBLING

N_ITEMS = 8


@dataclass(frozen=True)
class Case:
    """One generated loop: the module's name, its source and a sibling's."""

    name: str
    route: str
    carrier: str
    collector: str
    iterable: str
    source: str
    sibling: Optional[Tuple[str, str]]  # (module name, source) or None
    needs: Optional[str]
    caller_setup: str  # run in the caller after importing, before the call
    cores: int = 4  # the divided run's @cluster(cores=...)
    n_items: int = N_ITEMS


def _helper(route: str, body: str) -> str:
    if route == "generator_in_default":
        return (
            "def helper(x, rng=random.Random(7)):\n"
            "    return round(rng.random(), 12)\n"
        )
    return "def helper(x):\n    " + body + "\n"


def build_case(
    route: str,
    carrier: str,
    collector: str,
    iterable: str,
    number: int,
    n_items: int = N_ITEMS,
    cores: int = 4,
    start: int = 0,
) -> Case:
    """The module for one combination; ``number`` makes its name unique.
    ``n_items`` is the loop's length, ``start`` the first item of a loop
    over a list, ``cores`` the divided run's ``@cluster(cores=...)``."""
    name = f"cx_case_{number}"
    sibling_name = f"cx_case_{number}_model"
    sibling: Optional[Tuple[str, str]] = None
    caller_setup = ""
    if route in SIBLINGS:
        sibling = (sibling_name, SIBLINGS[route])
    if route in WHOLE_CASES:
        _kind, _rows, module, needs = WHOLE_CASES[route]
        source = f"N_ITEMS = {n_items}\n" + module.replace("{sibling}", sibling_name)
        return Case(
            name,
            route,
            "-",
            "-",
            "-",
            _named(source, name),
            sibling,
            needs,
            "",
            cores,
            n_items,
        )
    kind, _rows, setup, body, observe, needs = ROUTES[route]
    setup = setup.replace("{name}", name).replace("{sibling}", sibling_name)
    observe = observe.replace("{sibling}", sibling_name).replace("{name}", name)
    if body is not None:
        body = body.replace("{sibling}", sibling_name).replace("{name}", name)
    if route == "caller_set_module_attribute":
        caller_setup = f"import {sibling_name}\n{sibling_name}.DT = 0.01\n"
    _ikind, _irows, iter_expr, iter_setup = ITERABLES[iterable]
    before, write, after = COLLECTORS[collector]
    call = CARRIERS[carrier].replace("{h}", "helper")
    lines: List[str] = [
        f"N_ITEMS = {n_items}",
        f"START = {start}",
        "import functools",
        _COLLECTING,
        setup,
        iter_setup,
        _helper(route, body or ""),
        "class _Carrier:\n    def call(self, x):\n        return helper(x)\n",
        "CARRIER = _Carrier()",
        "CALLS = {'h': helper}",
        "PARTIAL = functools.partial(helper)",
        "def f():",
        f"    {before}",
        f"    for x in {iter_expr}:",
        "        " + write.replace("{call}", call).replace("\n", "\n        "),
        f"    {after}",
        "ARGS = lambda: ()",
        f"observe = lambda: {observe}",
    ]
    if iterable != "list":
        # The loop's item is not a number the helper can use as an index;
        # keep it a number, and observe the producer's log.
        lines[-1] = f"observe = lambda: ({observe}, list(LOG))"
    return Case(
        name,
        route,
        carrier,
        collector,
        iterable,
        _named("\n".join(lines) + "\n", name),
        sibling,
        needs,
        caller_setup,
        cores,
        n_items,
    )


def _named(source: str, name: str) -> str:
    """``source`` with a docstring naming the case added to ``f``.

    clustrix remembers what it decided about a loop by its code object, and
    two code objects compile equal when their code is, whatever module they
    are in: without this, a fallback in one case was applied to every other
    case whose ``f`` reads the same."""
    lines = source.split("\n")
    at = next(i for i, line in enumerate(lines) if line.startswith("def f("))
    lines.insert(at + 1, f'    """{name}"""')
    return "\n".join(lines)


def all_combinations() -> List[Tuple[str, str, str, str]]:
    """Every (route, carrier, collector, iterable) the generator can make."""
    combos = [
        (route, carrier, collector, "list")
        for route in ROUTES
        if route != "reads_producer_log"
        for carrier in CARRIERS
        for collector in COLLECTORS
    ]
    combos += [
        ("reads_producer_log", "direct", collector, iterable)
        for iterable in ITERABLES
        if iterable != "list"
        for collector in COLLECTORS
    ]
    combos += [(route, "-", "-", "-") for route in WHOLE_CASES]
    return combos


def route_class(route: str, iterable: str = "list") -> str:
    if route in WHOLE_CASES:
        return WHOLE_CASES[route][0]
    if iterable != "list":
        return ITERABLES[iterable][0]
    return ROUTES[route][0]


def review_rows(route: str, iterable: str = "list") -> str:
    if route in WHOLE_CASES:
        return WHOLE_CASES[route][1]
    if iterable != "list":
        return ITERABLES[iterable][1]
    return ROUTES[route][1]


#: Loop lengths a composed case draws from: every length up to 12, where
#: pieces of one or two items and more pieces than items are, and a few
#: longer ones.
LENGTHS = list(range(1, 13)) + [16, 23, 32]
#: The divided run's cores: how many pieces, and whether a worker is
#: handed more than one.
CORES = [2, 3, 4, 5, 6]


#: One composed case's draw: (combination, length, cores, first item).
Composition = Tuple[Tuple[str, str, str, str], int, int, int]


def compose(rng: random.Random, number: int) -> Case:
    """A case composed at random: any combination, at any length, divided
    among any number of cores, over items starting anywhere."""
    composition: Composition = (
        rng.choice(_COMBINATIONS),
        rng.choice(LENGTHS),
        rng.choice(CORES),
        rng.randrange(1000),
    )
    return composed(composition, number)


def composed(composition: Composition, number: int) -> Case:
    combo, n_items, cores, start = composition
    return build_case(*combo, number, n_items=n_items, cores=cores, start=start)


def compositions(combinations: List[Tuple[str, str, str, str]]):
    """The same draw as :func:`compose`, as a hypothesis strategy over the
    given combinations: it shrinks toward the first combination, the
    shortest loop, two cores and the first item 0."""
    return st.tuples(
        st.sampled_from(combinations),
        st.sampled_from(LENGTHS),
        st.sampled_from(CORES),
        st.integers(0, 999),
    )


_COMBINATIONS = all_combinations()
