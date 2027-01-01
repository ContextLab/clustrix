"""The loops earlier reviews found answered differently from a direct call.

Each is a module in the form :mod:`tests.property.differential` runs: ``f``,
``ARGS()`` and ``observe()``. ``finding`` is the review's class (F1 to F8), or
the review (G, Codex). A probe that changes a process-wide setting puts it
back in ``observe``, so it cannot reach the probe after it.

:data:`EQUAL`, :data:`REFUSED` and :data:`DIFFERENT` say what each does under
``@cluster(parallel=True)``; ``tests/unit/test_findings.py`` checks it.
"""

from dataclasses import dataclass
from typing import List, Optional, Tuple

from tests.property.loop_cases import Case


@dataclass
class Probe:
    """One loop whose divided answer was not the direct call's."""

    name: str
    finding: str
    needs: Optional[str]
    source: str
    sibling: Optional[Tuple[str, str]] = None


def as_case(probe: Probe) -> Case:
    """The probe in the form the differential runner takes."""
    return Case(
        name=f"cx_finding_{probe.name}",
        source=probe.source,
        sibling=probe.sibling,
        needs=probe.needs,
    )


PROBES: List[Probe] = [
    Probe(
        name="train_losses",
        finding="F1",
        needs="torch",
        source="""
import torch
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

def f(xs):
    torch.manual_seed(0)
    m = torch.nn.Linear(2, 1)
    o = torch.optim.SGD(m.parameters(), lr=0.1)
    losses = []
    for x in xs:
        losses.append(((m(torch.ones(4, 2) * x) - 1) ** 2).mean())
    loss = torch.stack(losses).mean()
    loss.backward()
    o.step()
    return (m.weight, m.weight.grad, loss.item())
observe = lambda: None
""",
    ),
    Probe(
        name="train_losses_arg",
        finding="F1",
        needs="torch",
        source="""
import torch

def f(m, o, xs):
    losses = []
    for x in xs:
        losses.append(((m(torch.ones(4, 2) * x) - 1) ** 2).mean())
    loss = torch.stack(losses).mean()
    loss.backward()
    o.step()
    return (loss.item(), m.weight, m.weight.grad)

def ARGS():
    torch.manual_seed(0)
    m = torch.nn.Linear(2, 1)
    o = torch.optim.SGD(m.parameters(), lr=0.1)
    return (m, o, [1.0, 2.0, 3.0, 4.0])

def observe():
    return None
""",
    ),
    Probe(
        name="train_sum",
        finding="F1",
        needs="torch",
        source="""
import torch

def f(m, o, xs):
    loss = 0
    for x in xs:
        loss = loss + ((m(torch.ones(4, 2) * x) - 1) ** 2).mean()
    loss.backward()
    o.step()
    return (loss.item(), m.weight)

def ARGS():
    torch.manual_seed(0)
    m = torch.nn.Linear(2, 1)
    o = torch.optim.SGD(m.parameters(), lr=0.1)
    return (m, o, [1.0, 2.0, 3.0, 4.0])
observe = lambda: None
""",
    ),
    Probe(
        name="train_iadd",
        finding="F1",
        needs="torch",
        source="""
import torch

def f(m, o, xs):
    loss = 0
    for x in xs:
        loss += ((m(torch.ones(4, 2) * x) - 1) ** 2).mean()
    loss.backward()
    o.step()
    return (loss.item(), m.weight)

def ARGS():
    torch.manual_seed(0)
    m = torch.nn.Linear(2, 1)
    o = torch.optim.SGD(m.parameters(), lr=0.1)
    return (m, o, [1.0, 2.0, 3.0, 4.0])
observe = lambda: None
""",
    ),
    Probe(
        name="train_cat",
        finding="F1",
        needs="torch",
        source="""
import torch

def f(m, o, xs):
    outs = [m(torch.ones(4, 2) * x) for x in xs]
    loss = ((torch.cat(outs) - 1) ** 2).mean()
    loss.backward()
    o.step()
    return (loss.item(), m.weight)

def ARGS():
    torch.manual_seed(0)
    m = torch.nn.Linear(2, 1)
    o = torch.optim.SGD(m.parameters(), lr=0.1)
    return (m, o, [1.0, 2.0, 3.0, 4.0])
observe = lambda: None
""",
    ),
    Probe(
        name="torch_graph",
        finding="F1",
        needs="torch",
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
import torch

def f(xs):
    W = torch.ones(3, requires_grad=True)
    out = []
    for x in xs:
        out.append((W * x).sum())
    sum(out).backward()
    return W.grad
observe = lambda: None
""",
    ),
    Probe(
        name="torch_leaf",
        finding="F1",
        needs="torch",
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
import torch

def f(xs):
    out = []
    for x in xs:
        w = torch.ones(2, requires_grad=True) * 1
        y = w * x
        y.sum()
        out.append(y)
    return [(o.requires_grad, o.is_leaf) for o in out]
observe = lambda: None
""",
    ),
    Probe(
        name="colglob",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
N = 0

class T:

    def note(s, x):
        global N
        N += 1

def h():
    return N

def f(xs):
    o = T()
    r = []
    for x in xs:
        r.append(h())
        o.note(x)
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="colglob2",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class C:
    n = 0

class T:

    def note(s, x):
        C.n += x

def h():
    return C.n

def f(xs):
    o = T()
    r = []
    for x in xs:
        o.note(x)
        r.append(h())
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="colglob3",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class T:
    n = 0

    def note(s, x):
        T.n += x

class U:

    def get(s):
        return T.n

def f(xs):
    o = T()
    u = U()
    r = []
    for x in xs:
        o.note(x)
        r.append(u.get())
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="colset",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class T:

    def __setitem__(s, k, v):
        C.n += v

class C:
    n = 0

def h():
    return C.n

def f(xs):
    o = T()
    r = []
    for x in xs:
        o[x] = x
        r.append(h())
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="coliadd",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class C:
    n = 0

class T:

    def __iadd__(s, v):
        C.n += v
        return s

def h():
    return C.n

def f(xs):
    o = T()
    r = []
    for x in xs:
        o += x
        r.append(h())
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="coldec",
        finding="F2",
        needs=None,
        source="""
import decimal
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class T:

    def note(s, x):
        decimal.getcontext().prec = x

def f(xs):
    o = T()
    r = []
    for x in xs:
        o.note(x)
        r.append(str(decimal.Decimal(1) / 3))
    decimal.getcontext().prec = 28
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="colseterr",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
import calendar

class T:

    def note(s, x):
        calendar.setfirstweekday(x % 7)

def f(xs):
    o = T()
    r = []
    for x in xs:
        o.note(x)
        r.append(calendar.firstweekday())
    return r

def observe():
    calendar.setfirstweekday(0)
""",
    ),
    Probe(
        name="colenv",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
import os

class T:

    def note(s, x):
        os.environ['ZZ'] = str(x)

def f(xs):
    o = T()
    r = []
    for x in xs:
        o.note(x)
        r.append(os.environ.get('ZZ'))
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="colfile",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class T:

    def __init__(s, p):
        s.p = p

    def note(s, x):
        open(s.p, 'a').write(str(x))

def f(xs):
    p = os.path.join(tempfile.mkdtemp(), 'log')
    o = T(p)
    r = []
    for x in xs:
        o.note(x)
        r.append(os.path.getsize(p) if os.path.exists(p) else -1)
    return r
import os, tempfile
observe = lambda: None
""",
    ),
    Probe(
        name="ctxcol",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class Reg:
    items = []

    def add(s, x):
        Reg.items.append(x)

    @property
    def n(s):
        return len(Reg.items)

def f(xs):
    a = Reg()
    b = Reg()
    r = []
    for x in xs:
        a.add(x)
        r.append(b.n)
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="propset",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class C:
    cur = None

class T1:

    @property
    def v(s):
        return C.cur

    @v.setter
    def v(s, q):
        C.cur = q

def g():
    return C.cur

def f(xs):
    t = T1()
    r = []
    for x in xs:
        t.v = x
        r.append(g())
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="colcache",
        finding="F2",
        needs=None,
        source="""
import functools
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

@functools.lru_cache(None)
def tbl(x):
    return [x]

class K:

    def put(s, x):
        tbl(x % 2).append(x)

def f(xs):
    k = K()
    r = []
    for x in xs:
        k.put(x)
        r.append(len(tbl(x % 2)))
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="loglevel",
        finding="F2",
        needs=None,
        source="""
import logging
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class Setter:

    def lvl(s, x):
        logging.getLogger('kk').setLevel(x * 10)

def f(xs):
    k = Setter()
    r = []
    for x in xs:
        k.lvl(x)
        r.append(logging.getLogger('kk').level)
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="hooks2",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class Ev:

    def __init__(s):
        s.cb = []

    def fire(s, x):
        for c in s.cb:
            c(x)

def f(xs):
    st = {'n': 0}

    def cb(x):
        st['n'] += x
    e = Ev()
    e.cb.append(cb)
    r = []
    for x in xs:
        e.fire(x)
        r.append(st['n'])
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="so_inter",
        finding="F2",
        needs=None,
        source=r"""
import sys
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

def f(xs):
    o = sys.stdout
    for x in xs:
        o.write('w%d\n' % x)
        print('p', x)
import io, sys
PRINTED = io.StringIO()
REAL = sys.stdout
INNER = ARGS

def ARGS():
    sys.stdout = PRINTED
    return INNER()

def observe():
    sys.stdout = REAL
    return PRINTED.getvalue()
""",
    ),
    Probe(
        name="so_inter2",
        finding="F2",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class T:

    def note(s, x):
        print('note', x)

def f(xs):
    o = T()
    for x in xs:
        o.note(x)
        print('p', x)
import io, sys
PRINTED = io.StringIO()
REAL = sys.stdout
INNER = ARGS

def ARGS():
    sys.stdout = PRINTED
    return INNER()

def observe():
    sys.stdout = REAL
    return PRINTED.getvalue()
""",
    ),
    Probe(
        name="nan_is",
        finding="F3",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

def f(xs, na):
    out = []
    for x in xs:
        work()
        out.append('miss' if x is na else 'ok')
    return out

def ARGS():
    n = float('nan')
    return ([1.0, n, 2.0, n, 3.0, n], n)
observe = lambda: None
""",
    ),
    Probe(
        name="nan_npis",
        finding="F3",
        needs="numpy",
        source="""
import numpy as np

def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

def f(xs):
    out = []
    for x in xs:
        work()
        out.append('miss' if x is np.nan else 'ok')
    return out

def ARGS():
    return ([1.0, np.nan, 2.0, np.nan, 3.0, np.nan],)
observe = lambda: None
""",
    ),
    Probe(
        name="nan_in",
        finding="F3",
        needs="numpy",
        source="""
import numpy as np

def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))
BAD = [np.nan, -1.0]

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(x in BAD)
    return out

def ARGS():
    return ([1.0, np.nan, 2.0, np.nan, -1.0, np.nan],)
observe = lambda: None
""",
    ),
    Probe(
        name="nan_dget",
        finding="F3",
        needs="numpy",
        source="""
import numpy as np

def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

def f(xs):
    code = {np.nan: 0, 1.0: 1, 2.0: 2, 3.0: 3}
    out = []
    for x in xs:
        work()
        out.append(code.get(x))
    return out

def ARGS():
    return ([1.0, np.nan, 2.0, np.nan, 3.0, np.nan],)
observe = lambda: None
""",
    ),
    Probe(
        name="nan_rowidx",
        finding="F3",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(x[0] is x[1])
    return out

def ARGS():
    n = float('nan')
    return ([(n, n), (1.5, 1.6), (n, n), (1.5, 1.5)],)
observe = lambda: None
""",
    ),
    Probe(
        name="nan_iter_unique",
        finding="F3",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

def f(xs):
    out = []
    for r in xs:
        work()
        out.append(len(set(r)))
    return out

def ARGS():
    n = float('nan')
    return ([[n, n, 1.0]] * 2 + [[n, 2.0, n], [n]],)
observe = lambda: None
""",
    ),
    Probe(
        name="objnan",
        finding="F3",
        needs="pandas",
        source="""
import numpy as np, pandas as pd

def D():
    return pd.DataFrame({'a': [1.0, 2, 3, np.nan] * 2, 'g': list('xyxyzzxy'), 'i': range(8)})
ARGS = lambda: (D(),)

def f(d):
    s = pd.Series(['a', np.nan, 'b', np.nan], dtype=object)
    r = []
    for v in s:
        r.append(v in [np.nan])
    return r
observe = lambda: None
""",
    ),
    Probe(
        name="nan_np",
        finding="F3",
        needs="numpy",
        source="""
import numpy as np

def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f():
    out = []
    for i in range(8):
        out.append(np.nan if i % 2 else float(work(i)))
    return (np.nan in out, out.count(np.nan), len(set(out)))
ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="nan_two",
        finding="F3",
        needs=None,
        source="""
def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f():
    a = []
    b = []
    for i in range(8):
        x = float('nan')
        work(i)
        a.append(x)
        b.append(x)
    return a == b
ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="nan_dict",
        finding="F3",
        needs=None,
        source="""
import math

def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f():
    d = {}
    for i in range(8):
        work(i)
        d[math.nan if i > 3 else i] = i
    return len(d)
ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="nan_items",
        finding="F3",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(x)
    return out == xs

def ARGS():
    return ([1.0, float('nan'), 2.0, float('nan'), 3.0, 4.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="nan_param",
        finding="F3",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f(xs, missing):
    out = []
    for x in xs:
        work()
        out.append(x if x > 2 else missing)
    return (sum((v is missing for v in out)), missing in out)

def ARGS():
    return ([1.0, 2.0, 3.0, 4.0], float('nan'))
observe = lambda: None
""",
    ),
    Probe(
        name="nan_global",
        finding="F3",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s
NA = float('nan')

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(x if x > 2 else NA)
    return (sum((v is NA for v in out)), NA in out)

def ARGS():
    return ([1.0, 2.0, 3.0, 4.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="nan_helper",
        finding="F3",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s
NA = float('nan')

def g(x):
    return x if x > 2 else NA

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(g(x))
    return (sum((v is NA for v in out)), NA in out)

def ARGS():
    return ([1.0, 2.0, 3.0, 4.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="set_nan",
        finding="F3",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f(xs):
    s = set()
    for x in xs:
        work()
        s.add(x)
    return len(s)

def ARGS():
    n = float('nan')
    return ([n, n, 1.0, n, n, 2.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="setcomp_nan",
        finding="F3",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f(xs):
    s = {x for x in xs if work()}
    return len(s)

def ARGS():
    n = float('nan')
    return ([n, n, 1.0, n, n, 2.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="id_skip",
        finding="F4",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

class N:

    def __init__(s, v):
        s.v = v

def f(xs):
    skip = {id(xs[2]), id(xs[5])}
    out = []
    for x in xs:
        work()
        if id(x) in skip:
            continue
        out.append(x.v)
    return out

def ARGS():
    return ([N(i) for i in range(8)],)
observe = lambda: None
""",
    ),
    Probe(
        name="id_skip2",
        finding="F4",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

class N:

    def __init__(s, v):
        s.v = v

def f(xs):
    skip = {id(xs[2]), id(xs[5])}
    out = []
    for x in xs:
        work()
        out.append((x.v, id(x) in skip))
    return out

def ARGS():
    return ([N(i) for i in range(8)],)
observe = lambda: None
""",
    ),
    Probe(
        name="hash_skip",
        finding="F4",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

class N:

    def __init__(s, v):
        s.v = v

def f(xs):
    skip = {hash(xs[2]), hash(xs[5])}
    out = []
    for x in xs:
        work()
        out.append((x.v, hash(x) in skip))
    return out

def ARGS():
    return ([N(i) for i in range(8)],)
observe = lambda: None
""",
    ),
    Probe(
        name="global_mut",
        finding="F5",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s
R8 = lambda: (list(range(8)),)
D = {'a': 1}

def g(x):
    return D

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(g(x))
    out[-1]['a'] = 5
    return (out[0], D)
ARGS = R8
observe = lambda: None
""",
    ),
    Probe(
        name="global_nested",
        finding="F5",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s
R8 = lambda: (list(range(8)),)

class N:
    pass
O = N()
O.p = N()
O.p.q = {'z': N()}

def g(x):
    return O.p.q['z']

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(g(x))
    return [o is O.p.q['z'] for o in out]
ARGS = R8
observe = lambda: None
""",
    ),
    Probe(
        name="closure_mut",
        finding="F5",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s
R8 = lambda: (list(range(8)),)

def mk():
    d = {'a': 1}

    def g(x):
        return d
    return g
g = mk()

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(g(x))
    out[-1]['a'] = 5
    return (out[0], g(0))
ARGS = R8
observe = lambda: None
""",
    ),
    Probe(
        name="default_mut",
        finding="F5",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s
R8 = lambda: (list(range(8)),)

def g(x, d={'a': 1}):
    return d

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(g(x))
    out[-1]['a'] = 5
    return (out[0], g(0))
ARGS = R8
observe = lambda: None
""",
    ),
    Probe(
        name="clsattr_mut",
        finding="F5",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s
R8 = lambda: (list(range(8)),)

class M:
    D = {'a': 1}

    def cfg(self):
        return self.D
m = M()

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(m.cfg())
    out[-1]['a'] = 5
    return (out[0], M.D)
ARGS = R8
observe = lambda: None
""",
    ),
    Probe(
        name="sentinel_closure",
        finding="F5",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def mk():
    S = object()

    def g(x):
        return S if x > 2 else x
    return (g, lambda v: v is S)
g, isS = mk()

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(g(x))
    return sum((isS(v) for v in out))

def ARGS():
    return ([1.0, 2.0, 3.0, 4.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="sentinel_default",
        finding="F5",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s
S = object()

def g(x, s=S):
    return s if x > 2 else x

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(g(x))
    return sum((v is S for v in out))

def ARGS():
    return ([1.0, 2.0, 3.0, 4.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="sentinel_classattr",
        finding="F5",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

class C:
    S = object()

    def g(self, x):
        return self.S if x > 2 else x

def f(xs):
    out = []
    c = C()
    for x in xs:
        work()
        out.append(c.g(x))
    return sum((v is C.S for v in out))

def ARGS():
    return ([1.0, 2.0, 3.0, 4.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="cached_obj",
        finding="F5",
        needs=None,
        source="""
import functools

def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

class C:

    def __init__(s):
        s.v = [1]

@functools.lru_cache(None)
def get():
    return C()

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(get())
    return len({id(o) for o in out})

def ARGS():
    return ([1.0, 2.0, 3.0, 4.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="cached_kw",
        finding="F5",
        needs=None,
        source="""
import functools

def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

@functools.lru_cache(None)
def get(k):
    return [k]

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(get(x % 2))
    out[0].append(9)
    return out

def ARGS():
    return (list(range(8)),)
observe = lambda: None
""",
    ),
    Probe(
        name="dc_missing",
        finding="F5",
        needs=None,
        source="""
import dataclasses

def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(dataclasses.MISSING if x > 2 else x)
    return sum((v is dataclasses.MISSING for v in out))

def ARGS():
    return ([1.0, 2.0, 3.0, 4.0],)
observe = lambda: None
""",
    ),
    Probe(
        name="sent_mod",
        finding="F5",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))
ARGS = lambda: (list(range(8)),)
import cx_sibling_sent_mod

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(cx_sibling_sent_mod.get(x))
    return [cx_sibling_sent_mod.isit(o) for o in out]
observe = lambda: None
""",
        sibling=(
            "cx_sibling_sent_mod",
            """
MISSING = object()

def get(x):
    return MISSING if x % 2 else x

def isit(x):
    return x is MISSING
""",
        ),
    ),
    Probe(
        name="globview",
        finding="F5",
        needs="numpy",
        source="""
import numpy as np

def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))
ARGS = lambda: (list(range(8)),)
G = np.arange(16.0).reshape(8, 2)

def g(i):
    return G[i]

def f(xs):
    out = []
    for i in xs:
        work()
        out.append(g(i))
    G[0] = 99
    return out[0]
observe = lambda: None
""",
    ),
    Probe(
        name="lam_modglob",
        finding="F5",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
K = 1

def bump():
    global K
    K += 1

def f(xs):
    out = []
    for x in xs:
        out.append(lambda q=x: K + q)
    bump()
    return [o() for o in out]
observe = lambda: None
""",
    ),
    Probe(
        name="cls_glob",
        finding="F5",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
K = 1

def bump():
    global K
    K += 1

def f(xs):
    out = []
    for x in xs:

        class Z:

            def v(s):
                return K
        out.append(Z())
    bump()
    return [o.v() for o in out]
observe = lambda: None
""",
    ),
    Probe(
        name="getstate",
        finding="F6",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class P:

    def __init__(s, v):
        s.v = v
        s.cache = {'a': v}

    def __getstate__(s):
        d = dict(vars(s))
        d['cache'] = None
        return d

def f(xs):
    out = []
    for x in xs:
        out.append(P(x))
    return [o.cache for o in out]
observe = lambda: None
""",
    ),
    Probe(
        name="reduce_",
        finding="F6",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class P:

    def __init__(s, v=0):
        s.v = v
        s.w = 0

    def __reduce__(s):
        return (P, (s.v,))

def f(xs):
    out = []
    for x in xs:
        p = P(x)
        p.w = x
        out.append(p)
    return [o.w for o in out]
observe = lambda: None
""",
    ),
    Probe(
        name="dictsub",
        finding="F6",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class D(dict):

    def __setitem__(s, k, v):
        super().__setitem__(k, (k, v))

def f(xs):
    out = []
    for x in xs:
        p = D()
        p['a'] = x
        out.append(p)
    return out
observe = lambda: None
""",
    ),
    Probe(
        name="listsub2",
        finding="F6",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

class L(list):

    def append(s, v):
        super().append((v, len(s)))

    def extend(s, v):
        for q in v:
            s.append(q)

def f(xs):
    out = []
    for x in xs:
        p = L()
        p.append(x)
        p.append(-x)
        out.append(p)
    return out
observe = lambda: None
""",
    ),
    Probe(
        name="exc_cause",
        finding="F6",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

def f(xs):
    errs = []
    for x in xs:
        try:
            try:
                {}[x]
            except KeyError as e:
                raise ValueError(x) from e
        except ValueError as e:
            errs.append(e)
    return [(repr(e), repr(e.__cause__), repr(e.__context__)) for e in errs]
observe = lambda: None
""",
    ),
    Probe(
        name="exc_ctx",
        finding="F6",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

def f(xs):
    errs = []
    for x in xs:
        try:
            x / 0
        except ZeroDivisionError as e:
            errs.append(e)
    return [e.__traceback__ is None for e in errs]
observe = lambda: None
""",
    ),
    Probe(
        name="exc_attr",
        finding="F6",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

def f(xs):
    errs = []
    for x in xs:
        try:
            getattr(x, 'zz')
        except AttributeError as e:
            errs.append(e)
    return [(e.name, e.obj) for e in errs]
observe = lambda: None
""",
    ),
    Probe(
        name="exc_key",
        finding="F6",
        needs=None,
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)

def f(xs):
    errs = []
    for x in xs:
        try:
            undefined_q
        except NameError as e:
            errs.append(e)
    return [e.name for e in errs]
observe = lambda: None
""",
    ),
    Probe(
        name="np_subcls",
        finding="F6",
        needs="numpy",
        source="""
import numpy as np

class U(np.ndarray):

    def __array_finalize__(s, o):
        s.u = getattr(o, 'u', None)

def f(a):
    P = []
    for i in range(4):
        b = (np.arange(3) * i).view(U)
        b.u = 'm'
        P.append(b)
    return ([p.u for p in P], [type(p) for p in P])

def ARGS():
    return (np.arange(4.0),)
observe = lambda: None
""",
    ),
    Probe(
        name="np_readonly",
        finding="F6",
        needs="numpy",
        source="""
import numpy as np

def f(a):
    out = []
    for i in range(4):
        out.append(np.broadcast_to(np.arange(3.0), (2, 3)))
    return [(o.tolist(), o.flags.writeable) for o in out]

def ARGS():
    return (np.arange(4.0),)
observe = lambda: None
""",
    ),
    Probe(
        name="pflags",
        finding="F6",
        needs="pandas",
        source="""
import numpy as np, pandas as pd

def D():
    return pd.DataFrame({'a': [1.0, 2, 3, np.nan] * 2, 'g': list('xyxyzzxy'), 'i': range(8)})
ARGS = lambda: (D(),)

def f(d):
    r = []
    for i in range(4):
        e = d.copy()
        e.my = i
        e.attrs['s'] = i
        r.append(e)
    return ([getattr(x, 'my', None) for x in r], [x.attrs for x in r])
observe = lambda: None
""",
    ),
    Probe(
        name="cal_before",
        finding="F7",
        needs=None,
        source="""
import calendar

def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))
ARGS = lambda: (list(range(8)),)

def f(xs):
    calendar.setfirstweekday(6)
    out = []
    for x in xs:
        work()
        out.append(calendar.weekheader(2)[:2])
    return out

def observe():
    calendar.setfirstweekday(0)
""",
    ),
    Probe(
        name="calen",
        finding="F7",
        needs=None,
        source="""
import calendar

def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f():
    out = []
    for i in range(6):
        calendar.setfirstweekday(i)
        work(i)
        out.append(calendar.monthcalendar(2024, 2)[0])
    return out

def observe():
    found = calendar.firstweekday()
    calendar.setfirstweekday(0)
    return found
ARGS = lambda: ()
""",
    ),
    Probe(
        name="npbuf",
        finding="F7",
        needs="numpy",
        source="""
import numpy as np

def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f():
    out = []
    for i in range(6):
        np.setbufsize(16 * (100 + i))
        out.append(work(i))
    return out

def observe():
    found = np.getbufsize()
    np.setbufsize(8192)
    return found
ARGS = lambda: ()
""",
    ),
    Probe(
        name="polyprint",
        finding="F7",
        needs="numpy",
        source="""
import numpy as np

def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s

def f():
    out = []
    for n in ['ascii', 'unicode', 'ascii', 'unicode', 'ascii']:
        np.polynomial.set_default_printstyle(n)
        out.append(work(1))
    return out

def observe():
    found = str(np.polynomial.Polynomial([1, 2, 3]))
    np.polynomial.set_default_printstyle('unicode')
    return found
ARGS = lambda: ()
""",
    ),
    Probe(
        name="scispecial",
        finding="F7",
        needs="scipy",
        source="""
def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s
import scipy.special as sc

def f():
    out = []
    for i in range(6):
        sc.seterr(all='raise' if i == 5 else 'ignore')
        out.append(work(i))
    return out

def observe():
    found = sc.geterr()
    sc.seterr(all='ignore')
    return found
ARGS = lambda: ()
""",
    ),
    Probe(
        name="abcreg",
        finding="F7",
        needs=None,
        source="""
import collections

def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s
import collections.abc

class Q1:
    pass

class Q2:
    pass

def f():
    out = []
    for c in [Q1, Q2] * 3:
        collections.abc.Sized.register(c)
        out.append(work(1))
    return out

def observe():
    return isinstance(Q1(), collections.abc.Sized)
ARGS = lambda: ()
""",
    ),
    Probe(
        name="loggerprop",
        finding="F7",
        needs=None,
        source="""
def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s
import logging

def f():
    out = []
    for n in ['a', 'b', 'c', 'd']:
        lg = logging.getLogger(n)
        lg.propagate = False
        out.append(work(1))
    return out

def observe():
    return [logging.getLogger(n).propagate for n in 'abcd']
ARGS = lambda: ()
""",
    ),
    Probe(
        name="loggerhandlers",
        finding="F7",
        needs=None,
        source="""
def work(i):
    s = 0
    for k in range(2000):
        s += k * i
    return s
import logging

def f():
    out = []
    for n in ['a2', 'b2', 'c2', 'd2']:
        logging.getLogger(n).disabled = True
        out.append(work(1))
    return out

def observe():
    return [logging.getLogger(n).disabled for n in ['a2', 'b2', 'c2', 'd2']]
ARGS = lambda: ()
""",
    ),
    Probe(
        name="singledisp",
        finding="F7",
        needs=None,
        source="""
import functools

def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s

@functools.singledispatch
def h(x):
    return 'b'

def f(xs):
    out = []
    for x in xs:
        h.register(x)(lambda v: 'r')
        out.append(work())
    return (out, h(1), h('a'))

def ARGS():
    return ([int, str, float, list],)
observe = lambda: None
""",
    ),
    Probe(
        name="abcreg_class",
        finding="F7",
        needs=None,
        source="""
def work(i=3):
    s = 0
    for k in range(2000):
        s += k * i
    return s
import abc

class B(abc.ABC):
    pass

class Q:
    pass

def f(xs):
    out = []
    for x in xs:
        B.register(x)
        out.append(work())
    return (out, issubclass(int, B))

def ARGS():
    return ([int, str, float, Q],)
observe = lambda: None
""",
    ),
    Probe(
        name="mpl_inter2",
        finding="F7",
        needs="matplotlib",
        source="""
import math
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
import matplotlib

def f(xs):
    out = []
    for x in xs:
        matplotlib.interactive(True)
        out.append(math.sqrt(x))
    return out

def observe():
    found = matplotlib.is_interactive()
    matplotlib.interactive(False)
    return found
""",
    ),
    Probe(
        name="mpl_style2",
        finding="F7",
        needs="matplotlib",
        source="""
import math
import matplotlib.style

def f(xs):
    out = []
    for x in xs:
        matplotlib.style.use(x)
        out.append(math.sqrt(4))
    return out

def ARGS():
    return (['ggplot', 'bmh', 'classic', 'dark_background'],)

def observe():
    found = matplotlib.rcParams['axes.facecolor']
    matplotlib.rcdefaults()
    return found
""",
    ),
    Probe(
        name="tzreset",
        finding="F7",
        needs=None,
        source="""
import math
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
import zoneinfo

def f(xs):
    out = []
    for x in xs:
        zoneinfo.reset_tzpath(['/tmp/x'])
        out.append(math.sqrt(x))
    return out

def observe():
    found = zoneinfo.TZPATH
    zoneinfo.reset_tzpath()
    return found
""",
    ),
    Probe(
        name="torch_hook",
        finding="F7",
        needs="torch",
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))
ARGS = lambda: (list(range(8)),)
import torch
from torch.nn.modules.module import register_module_forward_hook

def f(xs):
    out = []
    for x in xs:
        register_module_forward_hook(lambda *a: None)
        out.append(work())
    return out

def observe():
    found = len(torch.nn.modules.module._global_forward_hooks)
    torch.nn.modules.module._global_forward_hooks.clear()
    return found
""",
    ),
    Probe(
        name="torch_valargs",
        finding="F7",
        needs="torch",
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))
ARGS = lambda: (list(range(8)),)
import torch

def f(xs):
    out = []
    for x in xs:
        torch.distributions.Distribution.set_default_validate_args(False)
        out.append(work())
    return out

def observe():
    found = torch.distributions.Distribution._validate_args
    torch.distributions.Distribution.set_default_validate_args(True)
    return found
""",
    ),
    Probe(
        name="logger_lvl",
        finding="F7",
        needs=None,
        source="""
import logging

def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))
ARGS = lambda: (list(range(8)),)

def f(xs):
    out = []
    for x in xs:
        logging.getLogger('zz').level = 10 + x
        out.append(work())
    return out

def observe():
    return logging.getLogger('zz').level
""",
    ),
    Probe(
        name="logger_h",
        finding="F7",
        needs=None,
        source="""
import logging

def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))
ARGS = lambda: (list(range(8)),)
L = logging.getLogger('zw')

def hush():
    logging.getLogger('zw').propagate = False

def f(xs):
    out = []
    for x in xs:
        hush()
        out.append(work())
    return out

def observe():
    return logging.getLogger('zw').propagate
""",
    ),
    Probe(
        name="rngread_sk",
        finding="F7",
        needs="sklearn",
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))
ARGS = lambda: (list(range(8)),)
from sklearn.utils import check_random_state

def f(xs):
    out = []
    for x in xs:
        work()
        out.append(int(check_random_state(None).get_state()[1][x]))
    return out
observe = lambda: None
""",
    ),
    Probe(
        name="trow",
        finding="F8",
        needs="torch",
        source="""
import torch

def f(T):
    out = []
    for i in range(8):
        out.append(T[i])
    T[0] = 99
    return out

def ARGS():
    return (torch.arange(16.0).reshape(8, 2),)
observe = lambda: None
""",
    ),
    Probe(
        name="tdetach2",
        finding="F8",
        needs="torch",
        source="""
import torch

def f(T):
    out = {}
    for i in range(4):
        out[i] = T.detach()
    T += 1
    return out

def ARGS():
    return (torch.arange(4.0),)
observe = lambda: None
""",
    ),
    Probe(
        name="tnumpy",
        finding="F8",
        needs="torch",
        source="""
import torch

def f(T):
    out = []
    for i in range(4):
        out.append(T.numpy())
    T += 1
    return out

def ARGS():
    return (torch.arange(4.0),)
observe = lambda: None
""",
    ),
    Probe(
        name="sdict",
        finding="F8",
        needs="torch",
        source="""
import torch

def f(m):
    out = []
    for i in range(4):
        out.append(m.state_dict())
    with torch.no_grad():
        m.weight.zero_()
    return out

def ARGS():
    torch.manual_seed(0)
    return (torch.nn.Linear(2, 1),)
observe = lambda: None
""",
    ),
    Probe(
        name="sdict_clone",
        finding="F8",
        needs="torch",
        source="""
import torch

def f(m):
    out = []
    for i in range(4):
        out.append({k: v.detach() for k, v in m.state_dict().items()})
    with torch.no_grad():
        m.weight.zero_()
    return out

def ARGS():
    torch.manual_seed(0)
    return (torch.nn.Linear(2, 1),)
observe = lambda: None
""",
    ),
    Probe(
        name="t_shared_in_iter",
        finding="F8",
        needs="torch",
        source="""
import torch, numpy as np

def f(a):
    P = []
    for i in range(4):
        b = torch.arange(4.0) * i
        P.append((b, b[1:3], b.numpy()))
    P[1][0][1] = 77
    return P[1]

def ARGS():
    return (np.arange(4.0),)
observe = lambda: None
""",
    ),
    Probe(
        name="torch_detach",
        finding="F8",
        needs="torch",
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
import torch

def f(xs):
    W = torch.ones(3)
    out = []
    for x in xs:
        out.append(W.detach())
    W += 5
    return out
observe = lambda: None
""",
    ),
    Probe(
        name="torch_rowview",
        finding="F8",
        needs="torch",
        source="""
ARGS = lambda: ([1, 2, 3, 4, 5, 6, 7, 8],)
import torch
T = torch.arange(16.0).reshape(8, 2)

def g(i):
    return T[i]

def f(xs):
    out = []
    for x in xs:
        out.append(g(x - 1))
    T[0] = 99
    return out
observe = lambda: None
""",
    ),
    Probe(
        name="memv",
        finding="F8",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

def f(b):
    out = []
    for i in range(8):
        work()
        out.append(memoryview(b)[i:i + 1])
    b[0] = 99
    return [bytes(o) for o in out]

def ARGS():
    return (bytearray(range(8)),)
observe = lambda: None
""",
    ),
    Probe(
        name="dview",
        finding="F8",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

def f(d):
    out = []
    for i in range(4):
        work()
        out.append(d.keys())
    d['n'] = 1
    return [list(o) for o in out]

def ARGS():
    return ({'a': 1},)
observe = lambda: None
""",
    ),
    Probe(
        name="dviewitems",
        finding="F8",
        needs=None,
        source="""
def work(i=3):
    return sum((k * i for k in [1, 2, 3] * 1000))

def f(ds):
    out = []
    for d in ds:
        work()
        out.append(d.items())
    ds[0]['n'] = 1
    return [list(o) for o in out]

def ARGS():
    return ([{'a': 1} for _ in range(5)],)
observe = lambda: None
""",
    ),
    Probe(
        name="supp_swallow",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime
from contextlib import suppress
def f(xs):
    out=[]
    for s in xs:
        with suppress(ValueError):
            v=float(s)
        try: out.append(v*2)
        except Exception: out.append(None)
    return out
def A(): return ['1','2','x','3','y','5','z','7'],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="supp_swallow2",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime
from contextlib import suppress
def f(files):
    rows=[]
    for s in files:
        with suppress(Exception):
            rec=json.loads(s)
        with suppress(Exception):
            rows.append(rec['v'])
    return rows
def A(): return ['{"v":1}','{"v":2}','bad','{"v":3}','bad','{"v":4}','','{"v":5}'],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="ffill",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime
from contextlib import suppress
def f(xs):
    last=0.0
    out=[]
    for s in xs:
        with suppress(ValueError):
            last=float(s)
        out.append(last)
    return out
def A(): return ['1','2','','3','','5','','7'],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="ffill_used",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime
from contextlib import suppress
def f(records):
    temp=np.nan
    rows={}
    for i,rec in enumerate(records):
        with contextlib.suppress(KeyError):
            temp=rec['temp']
        rows[i]=(rec['id'],temp)
    return pd.DataFrame.from_dict(rows,orient='index',columns=['id','temp'])
def A(): return [dict(id=i,**({'temp':20.+i} if i%2==0 else {})) for i in range(12)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="user_cm",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime
from contextlib import suppress
class Skip:
    def __enter__(s): return s
    def __exit__(s,t,v,b): return t is ValueError
def f(xs):
    cur=None; out=[]
    for s in xs:
        with Skip(): cur=int(s)
        out.append(cur)
    return out
def A(): return ['1','2','','3','','5','','7'],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="with_return_cm",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime
from contextlib import suppress
@contextlib.contextmanager
def quiet():
    try: yield
    except Exception: pass
def f(paths):
    data=None; out=[]
    for p in paths:
        with quiet():
            data=json.loads(p)
        out.append(None if data is None else data['v'])
    return out
def A(): return ['{"v":1}','{"v":2}','bad','{"v":3}','bad','{"v":4}','','{"v":5}'],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="du_items",
        finding="G",
        needs="scipy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime, functools, torch, io, operator
import scipy.stats as st, scipy.sparse as sp, scipy.optimize as so, scipy.interpolate as si
from dateutil import tz
from zoneinfo import ZoneInfo
from datetime import datetime as DT, timedelta as TD
NY=tz.gettz('America/New_York')
def f(ts):
    out=[]
    for t in ts:
        out.append(t.replace(hour=0))
    return [(b-a).total_seconds()/3600 for a,b in zip(out,out[1:])], (out[-1]-ts[0]).total_seconds()
def A(): return [DT(2024,3,d,12,tzinfo=NY) for d in range(7,15)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="frame_nocopy",
        finding="G",
        needs="scipy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime, functools, torch, io, operator
import scipy.stats as st, scipy.sparse as sp, scipy.optimize as so, scipy.interpolate as si
from dateutil import tz
from zoneinfo import ZoneInfo
from datetime import datetime as DT, timedelta as TD
NY=tz.gettz('America/New_York')
def f(X):
    out=[]
    for i in range(len(X)):
        out.append(pd.Series(X[i],copy=False))
    X[:]=0
    return out
def A(): return np.arange(40.).reshape(8,5),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="ser_items_asarray",
        finding="G",
        needs="scipy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime, functools, torch, io, operator
import scipy.stats as st, scipy.sparse as sp, scipy.optimize as so, scipy.interpolate as si
from dateutil import tz
from zoneinfo import ZoneInfo
from datetime import datetime as DT, timedelta as TD
NY=tz.gettz('America/New_York')
def f(L):
    out=[]
    for x in L:
        out.append(pd.Series(x,copy=False))
    for x in L: x[0]=100
    return out
def A(): return list(np.arange(40.).reshape(8,5)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="evalpost",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime, functools, torch, dataclasses, enum, typing, warnings, os, tempfile, itertools
def f(xs):
    out=[]
    for x in xs: y=x*2; out.append(y)
    return out, eval('y')
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="localspost",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime, functools, torch, dataclasses, enum, typing, warnings, os, tempfile, itertools
def f(xs):
    out=[]
    for x in xs: y=x*2; out.append(y)
    return sorted(locals())
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="dirpost",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, contextlib, collections, copy, json, re, datetime, functools, torch, dataclasses, enum, typing, warnings, os, tempfile, itertools
def f(xs):
    out=[]
    for x in xs: y=x*2; out.append(y)
    return dir()
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="cfg_locals",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
def f(xs,lr=0.1,depth=3):
    config=dict(locals())
    out=[]
    for x in xs: out.append(x*lr)
    return config,out
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="cfg_locals2",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
def f(xs,lr=0.1,depth=3):
    n=len(xs)
    config=locals().copy()
    out=[]
    for x in xs: out.append(x*lr)
    return sorted(config),out
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="fmt_locals",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
def f(xs,name='run'):
    total=0.
    for x in xs: total+=x*.5
    n=len(xs)
    return "{name}: {total} over {n}".format(**locals())
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="query_post",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
def f(df,cols):
    thr=2.0
    m={}
    for c in cols: m[c]=df[c].mean()
    s=pd.Series(m).rename('mu').to_frame()
    return s.query('mu > @thr')
def A(): return pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde')),list('abcde')

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="query_body",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
def f(df,ks):
    thr=2.0
    m={}
    for k in ks: m[k]=len(df.query('a > @thr and b > @k'))
    return m
def A(): return pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde')),[0,1,2,3,4,5]

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="eval_body",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
def f(df,ks):
    thr=2.0
    m={}
    for k in ks: m[k]=df.eval('a*@thr + @k').sum()
    return m
def A(): return pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde')),[0,1,2,3,4,5]

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="q_silent",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
thr=0.0
def f(df,ks):
    thr=2.0
    m={}
    for k in ks: m[k]=len(df.query('a > @thr'))
    return m
def A(): return D0.copy(),[0,1,2,3,4,5]

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="q_silent_param",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
alpha=0.0
def f(df,ks,alpha):
    out=[]
    for k in ks: out.append(df.query('a > @alpha').b.mean()*k)
    return out
def A(): return D0.copy(),[0,1,2,3,4,5],2.0

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="q_global",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
THR=2.0
def f(df,ks):
    m={}
    for k in ks: m[k]=len(df.query('a > @THR and b> @k'))
    return m
def A(): return D0.copy(),[0,1,2,3,4,5]

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="q_setglobal",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
THR=0.0
def setit(v):
    globals()['THR']=v
def f(df,ks):
    m={}
    for k in ks: m[k]=len(df.query('a > @THR'))
    return m
def A(): setit(2.0); return D0.copy(),[0,1,2,3,4,5]

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="locals_pre_json",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
def f(xs,lr=.1,seed=3):
    params={k:v for k,v in locals().items() if k!='xs'}
    out=[]
    for x in xs: out.append(math.sin(x)*lr)
    return json.dumps(params),out
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="vars_post",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
def f(xs,lr=.1):
    acc=[]
    for x in xs: acc.append(x*lr)
    mean=sum(acc)/len(acc)
    return {k:v for k,v in vars().items() if k in('acc','mean','lr')}
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="percent_locals",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
def f(xs,lr=.1):
    acc=[]
    for x in xs: acc.append(x*lr)
    best=max(acc)
    print('lr=%(lr)s best=%(best)s' % locals())
    return best
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="eval_post_param",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
def f(xs,scale=3,metric='max(acc)*scale'):
    acc=[]
    for x in xs: acc.append(x*2)
    return eval(metric)
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="lam_eval",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, sys, inspect, warnings
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
def f(df,cols):
    w=2.; m={}
    for c in cols:
        m[c]=df.eval(f'{c}*@w').sum()
    return m
def A(): return D0.copy(),list('abcde')

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="q_try",
        finding="G",
        needs="scipy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, itertools, functools, torch, networkx as nx, sympy, string, statistics, random, hashlib, os, tempfile
import scipy.stats as st, scipy.signal as sg, scipy.ndimage as nd, scipy.optimize as so, scipy.integrate as sint, scipy.sparse as sp, scipy.linalg as sl, scipy.cluster.hierarchy as h, scipy.spatial as ss, scipy.fft as sf
G=lambda s=0:np.random.default_rng(s)
D0=pd.DataFrame(G().normal(size=(60,5)),columns=list('abcde')); D0['g']=list('xyz')*20
def f(df,ks):
    lim=0.5
    out=[]
    for k in ks:
        try: out.append(df.query('a > @lim and b < @k').shape[0])
        except Exception: out.append(np.nan)
    return out
def A(): return D0.copy(),[0,.1,.2,.3,.5,1.]

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="back_layout",
        finding="G",
        needs="scipy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, itertools, functools, torch, networkx as nx, sympy, string, statistics, random, hashlib, os, tempfile
import scipy.stats as st, scipy.signal as sg, scipy.ndimage as nd, scipy.optimize as so, scipy.integrate as sint, scipy.sparse as sp, scipy.linalg as sl, scipy.cluster.hierarchy as h, scipy.spatial as ss, scipy.fft as sf
G=lambda s=0:np.random.default_rng(s)
D0=pd.DataFrame(G().normal(size=(60,5)),columns=list('abcde')); D0['g']=list('xyz')*20
def f(n,y):
    comps=[]
    for i in range(n):
        M=np.random.default_rng(i).normal(size=(301,4))
        u=np.linalg.svd(M,full_matrices=False)[0]
        comps.append(u[:,0])
    return [c@y for c in comps]
def A(): return 8,G(9).normal(size=301)

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="q_post_silent",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, itertools, functools, torch, logging, sys, io, time, warnings, decimal, fractions, datetime, enum, dataclasses, types
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
BUF=io.StringIO()
def setup(fmt,stream=None):
    L=logging.getLogger('exp'); L.handlers[:]=[]; L.setLevel(20); L.propagate=False
    H=logging.StreamHandler(stream or BUF); H.setFormatter(logging.Formatter(fmt)); L.addHandler(H)
thr=2.5
def f(df,cols):
    thr=2.2
    m={}
    for c in cols: m[c]=df[c].mean()
    t=pd.Series(m).rename('mu').to_frame()
    return t.query('mu > @thr').index.tolist()
def A(): return D0.copy(),list('abcde')

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="log_time",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, itertools, functools, torch, logging, sys, io, time, warnings, decimal, fractions, datetime, enum, dataclasses, types
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
BUF=io.StringIO()
def setup(fmt,stream=None):
    L=logging.getLogger('exp'); L.handlers[:]=[]; L.setLevel(20); L.propagate=False
    H=logging.StreamHandler(stream or BUF); H.setFormatter(logging.Formatter(fmt)); L.addHandler(H)
def f(xs):
    log=logging.getLogger('exp')
    out=[]
    for x in xs: time.sleep(.15); log.info('t'); out.append(x)
    return out
def A(): BUF.truncate(0); BUF.seek(0); setup('%(created)f'); return list(range(8)),
def obs(): v=[float(x) for x in BUF.getvalue().split()]; return v[-1]-v[0]>.05

ARGS = A
observe = obs
""",
    ),
    Probe(
        name="tsfreq",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, itertools, functools, torch, logging, sys, io, time, warnings, decimal, fractions, datetime, enum, dataclasses, types
D0=pd.DataFrame(np.arange(40.).reshape(8,5)/8,columns=list('abcde'))
BUF=io.StringIO()
def setup(fmt,stream=None):
    L=logging.getLogger('exp'); L.handlers[:]=[]; L.setLevel(20); L.propagate=False
    H=logging.StreamHandler(stream or BUF); H.setFormatter(logging.Formatter(fmt)); L.addHandler(H)
def f(xs):
    o=[]
    for x in xs: o.append(pd.date_range('2020',periods=x+3,freq='B',tz='US/Eastern'))
    return [c.freq for c in o],o
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="lru_info",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, itertools, functools, types, operator, weakref, dataclasses, datetime, re, random, contextlib, io, json, time, string, enum, array, uuid
@functools.lru_cache(maxsize=None)
def fib(n): return n if n<2 else fib(n-1)+fib(n-2)
def f(xs):
    o=[]
    for x in xs: o.append(fib(x))
    return o,fib.cache_info().currsize
def A(): return [5,8,10,12,3,2,1,20],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="gram_eq",
        finding="G",
        needs="scipy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, itertools, functools, torch, string, statistics, datetime, contextlib, warnings, time, os, tempfile, pathlib
from contextlib import suppress
import scipy.stats as st, scipy.signal as sg, scipy.optimize as so, scipy.linalg as sl
G=lambda s=0:np.random.default_rng(s)
D0=pd.DataFrame(G().normal(size=(60,5)),columns=list('abcde')); D0['g']=list('xyz')*20
def f(X):
    o=[]
    for c in X.T: o.append(bool(c@c==(c.copy()@c.copy())))
    return o
def A(): return G(1).normal(size=(301,24)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="parse_supp",
        finding="G",
        needs="scipy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, itertools, functools, torch, string, statistics, datetime, contextlib, warnings, time, os, tempfile, pathlib
from contextlib import suppress
import scipy.stats as st, scipy.signal as sg, scipy.optimize as so, scipy.linalg as sl
G=lambda s=0:np.random.default_rng(s)
D0=pd.DataFrame(G().normal(size=(60,5)),columns=list('abcde')); D0['g']=list('xyz')*20
def f(lines):
    recs=[]; ts=None
    for ln in lines:
        with suppress(ValueError,IndexError): ts=datetime.datetime.fromisoformat(ln.split(',')[0])
        recs.append((ts,ln.split(',')[-1]))
    return pd.DataFrame(recs,columns=['ts','v'])
def A(): return ['2020-01-01,1','2020-01-02,2',',3','2020-01-04,4','bad,5','2020-01-06,6',',7',',8'],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="ckpt_skip",
        finding="G",
        needs="scipy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, json, re, itertools, functools, torch, string, statistics, datetime, contextlib, warnings, time, os, tempfile, pathlib
from contextlib import suppress
import scipy.stats as st, scipy.signal as sg, scipy.optimize as so, scipy.linalg as sl
G=lambda s=0:np.random.default_rng(s)
D0=pd.DataFrame(G().normal(size=(60,5)),columns=list('abcde')); D0['g']=list('xyz')*20
def f(xs):
    d=pathlib.Path(tempfile.mkdtemp()); o=[]
    for x in xs:
        p=d/f'{x%3}.txt'
        if p.exists(): o.append('cached')
        else: p.write_text('1'); o.append('new')
    return o
def A(): return list(range(9)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="ret_ma",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, itertools, functools, torch, types, operator, datetime, re, contextlib, io, scipy.sparse as sp
def f(xs):
    r=[]
    for x in xs: a=np.arange(4.)+x; r.append((a,np.ma.array(a,mask=[0,0,0,1])))
    for t in r: t[0][:]=-1
    return r
def A(): return list(range(8)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="nxdraw_net",
        finding="G",
        needs="matplotlib",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, itertools, functools, torch, types, datetime, re, contextlib, io, os, time, copyreg, decimal
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt, scipy.cluster.hierarchy as h, networkx as nx, scipy.stats as st, scipy.spatial as ss
G=lambda s=0:np.random.default_rng(s)
def figs(): return [(n,len(plt.figure(n).axes),[len(a.collections)+len(a.lines) for a in plt.figure(n).axes]) for n in plt.get_fignums()]
def f(ns):
    o=[]
    for n in ns: g=nx.path_graph(n); nx.draw_networkx_nodes(g,{k:(k,0) for k in g}); o.append(n)
    return o,figs()
def A(): plt.close('all'); return [3,4,5,6],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="voron",
        finding="G",
        needs="matplotlib",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, itertools, functools, torch, types, datetime, re, contextlib, io, os, time, copyreg, decimal
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt, scipy.cluster.hierarchy as h, networkx as nx, scipy.stats as st, scipy.spatial as ss
G=lambda s=0:np.random.default_rng(s)
def figs(): return [(n,len(plt.figure(n).axes),[len(a.collections)+len(a.lines) for a in plt.figure(n).axes]) for n in plt.get_fignums()]
def f(ns):
    o=[]
    for n in ns: v=ss.Voronoi(G(n).random((9,2))); ss.voronoi_plot_2d(v); o.append(n)
    return o,figs()
def A(): plt.close('all'); return [3,4,5,6],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="hull",
        finding="G",
        needs="matplotlib",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, itertools, functools, torch, types, datetime, re, contextlib, io, os, time, copyreg, decimal
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt, scipy.cluster.hierarchy as h, networkx as nx, scipy.stats as st, scipy.spatial as ss
G=lambda s=0:np.random.default_rng(s)
def figs(): return [(n,len(plt.figure(n).axes),[len(a.collections)+len(a.lines) for a in plt.figure(n).axes]) for n in plt.get_fignums()]
def f(ns):
    o=[]
    for n in ns: v=ss.ConvexHull(G(n).random((9,2))); ss.convex_hull_plot_2d(v); o.append(round(v.area,3))
    return o,figs()
def A(): plt.close('all'); return [3,4,5,6],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="probplot",
        finding="G",
        needs="matplotlib",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, itertools, functools, torch, types, datetime, re, contextlib, io, os, time, copyreg, decimal
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt, scipy.cluster.hierarchy as h, networkx as nx, scipy.stats as st, scipy.spatial as ss
G=lambda s=0:np.random.default_rng(s)
def figs(): return [(n,len(plt.figure(n).axes),[len(a.collections)+len(a.lines) for a in plt.figure(n).axes]) for n in plt.get_fignums()]
def f(xs):
    o=[]
    for x in xs: r=st.probplot(x,plot=plt); o.append(r[1][0])
    return o,figs()
def A(): plt.close('all'); return [G(i).normal(size=9) for i in range(5)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="ma_items",
        finding="G",
        needs="matplotlib",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, itertools, functools, torch, types, datetime, re, contextlib, io, os, time, copyreg, decimal
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt, scipy.cluster.hierarchy as h, networkx as nx, scipy.stats as st, scipy.spatial as ss
G=lambda s=0:np.random.default_rng(s)
def figs(): return [(n,len(plt.figure(n).axes),[len(a.collections)+len(a.lines) for a in plt.figure(n).axes]) for n in plt.get_fignums()]
def f(L):
    raw=[];o=[]
    for x in L: y=x*1.0; raw.append(y); o.append(np.ma.masked_array(y,mask=y>20))
    for y in raw: y-=y.mean()
    return [float(m.sum()) for m in o]
def A(): return list(np.arange(40.).reshape(8,5)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="ma_invalid",
        finding="G",
        needs="matplotlib",
        source=r"""
import numpy as np, math, pandas as pd, collections, copy, itertools, functools, torch, types, datetime, re, contextlib, io, os, time, copyreg, decimal
import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt, scipy.cluster.hierarchy as h, networkx as nx, scipy.stats as st, scipy.spatial as ss
G=lambda s=0:np.random.default_rng(s)
def figs(): return [(n,len(plt.figure(n).axes),[len(a.collections)+len(a.lines) for a in plt.figure(n).axes]) for n in plt.get_fignums()]
def f(L):
    raw=[];o=[]
    for x in L: y=x*1.0; raw.append(y); o.append(np.ma.masked_invalid(y,copy=False))
    for y in raw: y-=y.mean()
    return [float(m.sum()) for m in o]
def A(): return list(np.arange(40.).reshape(8,5)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="col_dot",
        finding="G",
        needs="numpy",
        source=r"""
import numpy as np, math, pandas as pd, scipy.stats as st, itertools, functools, collections, datetime
R=np.random.default_rng(1)
X=R.normal(size=(301,24)); Y=R.normal(size=301)
def f(X,y):
    out=[]
    for col in X.T:
        out.append(col @ y)
    return out
def A(): return X.copy(),Y.copy()

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="binary_out",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f():
    blocks=[]
    for i in range(1,9):
        blocks.append(np.array([i],dtype=">i2"))
    return np.frombuffer(b"".join(x.tobytes() for x in blocks),dtype=">i2").tolist()

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="binary_in",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f(blocks):
    return [int(np.frombuffer(x,dtype=">i2")[0]) for x in blocks]
def A():return [np.array([i],dtype=">i2") for i in range(1,9)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="binary_outer",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f(blocks):
    return [int(np.frombuffer(blocks[i],dtype=">i2")[0]) for i in range(8)]
def A():return [np.array([i],dtype=">i2") for i in range(1,9)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="hard_edit",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f(samples):
    out=[]
    for x in samples:
        a=x.copy()
        a[1]=0
        out.append(float(a.mean()))
    return out
def A():return [np.ma.array([i,0],mask=[0,1],hard_mask=True) for i in range(1,9)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="hard_slice",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f(samples):
    out=[]
    for x in samples:
        a=x.copy()
        a[:]=0
        out.append(a.count())
    return out
def A():return [np.ma.array([i,0],mask=[0,1],hard_mask=True) for i in range(1,9)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="early_zip",
        finding="Codex",
        needs=None,
        source=r"""
def f():
    out=[]
    for x,y in zip(range(8),range(7),strict=True):
        out.append(15//(x-3))
    return out

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="warning_side",
        finding="Codex",
        needs=None,
        source=r"""
import warnings
def f():
    out=[]
    for i in range(8):
        print(i)
        warnings.warn(str(i))
        out.append(i)
    return out
def A():
    warnings.showwarning=lambda m,*a,**k:print('WARN',m)
    return ()
def obs():warnings.showwarning=warnings._showwarning_orig

ARGS = A
observe = obs
""",
    ),
    Probe(
        name="warning_obj",
        finding="Codex",
        needs=None,
        source=r"""
import warnings
class InvalidSample(UserWarning):
    def __init__(self,i):
        self.sample=i
        super().__init__(f'bad sample {i}')
saved=[]
def f():
    out=[]
    for i in range(8):
        if i%2==0:
            warnings.warn(InvalidSample(i))
        out.append(i)
    return out
def A():
    warnings.showwarning=lambda m,*a,**k:saved.append(m.sample)
    return ()
def obs():
    warnings.showwarning=warnings._showwarning_orig
    return saved

ARGS = A
observe = obs
""",
    ),
    Probe(
        name="warning_list",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
import warnings
saved=[]
def f():
    out=[]
    for i in range(8):
        out.append(np.sqrt(-1))
        out.append(len(saved))
    return out
def A():
    warnings.simplefilter("always")
    warnings.showwarning=lambda m,*a,**k:saved.append(str(m))
    return ()
def obs():
    warnings.showwarning=warnings._showwarning_orig
    warnings.resetwarnings()
    return saved

ARGS = A
observe = obs
""",
    ),
    Probe(
        name="np_warn_assign",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
import warnings
saved=[]
def f():
    a=np.zeros(8,dtype=np.int8)
    for i in range(8):
        print(i)
        a[i]=i*50
    return a.tolist()

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="caught_write",
        finding="Codex",
        needs=None,
        source=r"""
class Key:
    def __hash__(self):return 0
    def __eq__(self,other):return 1//0
def f():
    d={}
    skipped=[]
    for i in range(8):
        try:
            d[Key()]=i
        except ArithmeticError:
            skipped.append(i)
    return skipped

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="silent_bad",
        finding="Codex",
        needs=None,
        source=r"""
class Key:
    def __hash__(self):return 0
    def __eq__(self,other):return 1//0
def f():
    d={}
    skipped=[]
    for i in range(8):
        try:
            d[Key()]=i
        except ArithmeticError:
            skipped.append(i)
        finally:
            pass
    return len(d),skipped

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="iter_indirect",
        finding="Codex",
        needs=None,
        source=r"""
def f(it):
    out=[]
    for i,x in enumerate(it):
        out.append(1//(x-5))
    return out
it=iter(range(8))
def A():return it,
def obs():return list(it)

ARGS = A
observe = obs
""",
    ),
    Probe(
        name="nested_failure",
        finding="Codex",
        needs=None,
        source=r"""
def f(out):
    for i,(x,y) in enumerate([(1,2),(3,4),(5,), (6,7)]):
        out.append(x+y)
    return out
def A():return [],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="array_write",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def normalise(x):
    if x.flags.writeable:
        return float(x.mean())
    return -1.
def f(xs):
    return [normalise(x) for x in xs]
def A():
    x=np.arange(16).reshape(8,2)
    x.setflags(write=False)
    return list(x),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="mask_hard",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f(xs):
    return [x.hardmask for x in xs]
def A():
    return [np.ma.array([i,0],mask=[0,1],hard_mask=True) for i in range(8)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="record_alias",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f(a):
    out=[]
    for row in a:
        out.append(np.shares_memory(row, a))
    return out
def A():return np.zeros((8,2)),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="overlap_shift",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f():
    x=np.arange(9)
    y=x[1:]
    out=[]
    for i in range(8):
        out.append(np.shares_memory(y,x[i:]))
    return out

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="custom_item",
        finding="Codex",
        needs=None,
        source=r"""
class Trial:
    def __init__(self,x):
        self.data=x
        self.scale=10
    def __getstate__(self):
        return {'data':self.data}
    def __setstate__(self,d):
        self.data=d['data']
        self.scale=1
def f(trials):
    return [t.data*t.scale for t in trials]
def A():return [Trial(i) for i in range(8)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="custom_type",
        finding="Codex",
        needs=None,
        source=r"""
class Sensor(float):
    def __reduce__(self):return float,(float(self),)
def f(xs):return [isinstance(x,Sensor) for x in xs]
def A():return [Sensor(i) for i in range(8)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="pyshare",
        finding="Codex",
        needs=None,
        source=r"""
class Trial:
    def __init__(self,raw):
        self.raw=raw
    def __getstate__(self): return {'raw':self.raw.copy()}
def f(x,y):
    return [x.raw is y for i in range(8)]
def A():
    data=[3]
    return Trial(data),data

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="group_default",
        finding="Codex",
        needs=None,
        source=r"""
from collections import defaultdict
def f():
    sizes=iter(range(30))
    groups=defaultdict(lambda:[sizes.__next__()])
    for i in range(8):
        groups[i//2].append(i)
    return dict(groups)

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="old_key",
        finding="Codex",
        needs=None,
        source=r"""
events=[]
class Existing:
    def __hash__(self):return 0
    def __eq__(self,other):
        events.append(other)
        return False
def f():
    d={Existing():1}
    out=[]
    for i in range(8):
        d[i]=10
        out.append(len(events))
    return out,events

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="old_value",
        finding="Codex",
        needs=None,
        source=r"""
events=[]
class Record:
    def __eq__(self,other):
        events.append(other)
        return False
def f():
    d=[Record()]+list(range(8))
    out=[]
    for i in range(8):
        d.remove(i)
        out.append(len(events))
    return out,events

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="old_final",
        finding="Codex",
        needs=None,
        source=r"""
events=[]
class Record:
    def __del__(self):
        events.append(1)
def f():
    d=[Record() for _ in range(8)]
    out=[]
    for i in range(8):
        d[i]=i
        out.append(len(events))
    return out,events

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="df_raw",
        finding="Codex",
        needs="pandas",
        source=r"""
import numpy as np
import pandas as pd
def f():
    a=np.arange(8)
    out=[]
    for i in range(8):
        out.append(pd.DataFrame({'x':a},copy=False))
    a[0]=99
    return [int(df.iat[0,0]) for df in out]

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="series_raw",
        finding="Codex",
        needs="pandas",
        source=r"""
import numpy as np
import pandas as pd
def f():
    a=np.arange(16)
    out=[]
    for i in range(8):
        out.append(pd.Series(a[2*i:2*i+2],copy=False))
    a[:]=-1
    return [int(s.sum()) for s in out]

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="axis_raw",
        finding="Codex",
        needs="pandas",
        source=r"""
import numpy as np
import pandas as pd
def f():
    a=np.arange(8)
    out=[]
    for i in range(8):
        out.append(pd.Index(a,copy=False))
    a[0]=99
    return [int(s[0]) for s in out]

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="df_multi",
        finding="Codex",
        needs="pandas",
        source=r"""
import numpy as np
import pandas as pd
def f():
    a=np.arange(8)
    out=[]
    for i in range(8):
        out.append(pd.DataFrame(a,copy=False))
    a[0]=99
    return [np.shares_memory(df.to_numpy(),a) for df in out]

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="pandas_names",
        finding="Codex",
        needs="pandas",
        source=r"""
import pandas as pd
def f():
    a=pd.Index(range(8),name='rows')
    out=[]
    for i in range(8):
        out.append(pd.Series(i,index=a))
    a.name='renamed'
    return [s.index.name for s in out]

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="np_dtype_order",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f():
    out=[]
    for i in range(8):
        out.append(np.array([i],dtype='>i4'))
    return [x.dtype.str for x in out]

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="np_dtype_in",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f(xs):
    return [x.dtype.str for x in xs]
def A():return [np.array([i],dtype='>i4') for i in range(8)],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="np_unshared",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f():
    out=[]
    for i in range(8):
        a=np.arange(10)
        out.append(a[1:])
    return [x.base is None for x in out]

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="factory_rng",
        finding="Codex",
        needs="numpy",
        source=r"""
from collections import defaultdict
import numpy as np
def f():
    rng=np.random.default_rng(17)
    groups=defaultdict(lambda: [int(rng.integers(100))])
    for i in range(8):
        groups[i%3].append(i)
    return dict(groups)

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="allocated",
        finding="Codex",
        needs=None,
        source=r"""
from collections import defaultdict
class Labels:
    def __init__(self):self.n=0
    def allocate(self):
        self.n+=1
        return self.n
def f():
    labels=Labels()
    groups=defaultdict(lambda:[labels.allocate()])
    for i in range(8):
        groups[i%3].append(i)
    return dict(groups),labels.n

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="try_real",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
from dataclasses import dataclass,field
@dataclass(frozen=True)
class Tag:
    code:int
    features:np.ndarray=field(hash=False)
def f():
    groups={}
    skipped=[]
    for i in range(8):
        try:
            groups[Tag(i%2,np.array([i,i]))]=i
        except ValueError:
            skipped.append(i)
    return skipped

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="try_builtin",
        finding="Codex",
        needs=None,
        source=r"""
class Key:
    def __hash__(self):return 0
    def __eq__(self,other):return 1//0
def f():
    groups={Key():1}
    skipped=[]
    for i in range(8):
        try:
            groups[i]=i
        except ArithmeticError:
            skipped.append(i)
    return skipped

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="new_logical",
        finding="Codex",
        needs=None,
        source=r"""
class K:
    def __init__(self,x):self.x=x
    def remember(self):
        events.append(self.x)
        return self.x
    def __hash__(self):return self.remember()
events=[]
def f():
    d={}
    out=[]
    for i in range(8):
        d[K(i)]=i
        out.append(len(events))
    return out,events

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="inp_event",
        finding="Codex",
        needs=None,
        source=r"""
events=[]
class K:
    def __init__(self,x):self.x=x
    def __getstate__(self):
        events.append(self.x)
        return {'x':self.x}
def f(xs):
    return [x.x for x in xs]
def A():return [K(i) for i in range(8)],
def obs():return len(events)

ARGS = A
observe = obs
""",
    ),
    Probe(
        name="ordered_unpack",
        finding="Codex",
        needs=None,
        source=r"""
def f(out):
    for a,b in [(1,1),(2,2),(3,3),(4,4),(5,),(6,6),(7,7),(8,8)]:
        out.append(a+b)
    return out
def A():return [],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="object_rng",
        finding="Codex",
        needs=None,
        source=r"""
import random
def f():
    out=[]
    for i in range(8):
        r=random.Random(i)
        r.label=i
        out.append(r)
    return [getattr(x,"label",-1) for x in out]

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="overlap_in",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f(x,y):
    return [np.shares_memory(x[i:], y) for i in range(8)]
def A():
    a=np.arange(9)
    return a,a[1:]

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="arr_flag",
        finding="Codex",
        needs="numpy",
        source=r"""
import numpy as np
def f(a):
    return [a.flags.writeable for i in range(8)]
def A():
    a=np.arange(8)
    a.flags.writeable=False
    return a,

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="strict_zip",
        finding="Codex",
        needs=None,
        source=r"""
def f(out):
    for x,y in zip(range(8),range(7),strict=True):
        out.append(x+y)
    return out
def A():return [],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="strict_zip_gen",
        finding="Codex",
        needs=None,
        source=r"""
def f(out):
    for i,(x,y) in enumerate(zip(range(8),range(7),strict=True)):
        out.append(x+y)
    return out
def A():return [],

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="exhausted",
        finding="Codex",
        needs=None,
        source=r"""
it=iter(range(8))
def f(xs):
    out=[]
    for x in xs:
        out.append(10//(x-2))
    return out
def A():return it,
def obs():return list(it)

ARGS = A
observe = obs
""",
    ),
    Probe(
        name="assign_error",
        finding="Codex",
        needs=None,
        source=r"""
def f():
    a=[0,0]
    for i in range(8):
        print("processing",i)
        a[i]=i
    return a

ARGS = lambda: ()
observe = lambda: None
""",
    ),
    Probe(
        name="tg_items",
        finding="Codex",
        needs="torch",
        source=r"""
import torch
def f(params):
    return [p.grad.item() if p.grad is not None else 0. for p in params]
def A():
    params=[torch.tensor(float(i),requires_grad=True) for i in range(8)]
    sum(p**2 for p in params).backward()
    return params,

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="torch_leaf_in",
        finding="Codex",
        needs="torch",
        source=r"""
import torch
def f(xs):
    return [x.is_leaf for x in xs]
def A():
    x=torch.arange(8.,requires_grad=True)
    return list(x*2),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="torch_back",
        finding="Codex",
        needs="torch",
        source=r"""
import torch
def f(xs):
    return [float(x.grad_fn is None) for x in xs]
def A():
    x=torch.arange(8.,requires_grad=True)
    return list(x*2),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="torch_view_read",
        finding="Codex",
        needs="torch",
        source=r"""
import torch
def f(x):
    return [a._base is x for a in x]
def A():return torch.arange(8.),

ARGS = A
observe = lambda: None
""",
    ),
    Probe(
        name="tensor_numpy",
        finding="Codex",
        needs="torch",
        source=r"""
import torch
import numpy as np
def f():
    a=np.arange(9.)
    b=torch.from_numpy(a)
    return [np.shares_memory(a,b[i:].numpy()) for i in range(8)]

ARGS = lambda: ()
observe = lambda: None
""",
    ),
]


#: Divided, and equal to the direct call.
EQUAL = """
    coldec colseterr colenv loglevel so_inter2 cfg_locals cfg_locals2 fmt_locals
    query_post query_body eval_body q_silent q_silent_param q_global q_setglobal
    locals_pre_json vars_post percent_locals eval_post_param lam_eval q_try
    back_layout q_post_silent tsfreq col_dot binary_out binary_in binary_outer
    warning_side np_warn_assign nested_failure array_write group_default
    np_dtype_order np_dtype_in np_unshared factory_rng allocated ordered_unpack
    arr_flag strict_zip strict_zip_gen assign_error
""".split()

#: Refused, and words of the message.
REFUSED = {
    "singledisp": "an attribute of `h`",
    "torch_leaf_in": "autograd graph",
    "torch_back": "autograd graph",
    "colglob2": "`n` of the class `C`",
    "train_losses": "autograd graph",
    "train_losses_arg": "autograd graph",
    "train_sum": "carried from one pass",
    "train_iadd": "autograd graph",
    "train_cat": "autograd graph",
    "torch_graph": "autograd graph",
    "torch_leaf": "autograd graph",
    "propset": "was made before the loop",
    "hooks2": "which was made before the loop",
    "ffill": "has no value in this pass",
    "ffill_used": "has no value in this pass",
    "user_cm": "has no value in this pass",
    "with_return_cm": "has no value in this pass",
    "parse_supp": "has no value in this pass",
    "supp_swallow": "has no value in this pass",
    "supp_swallow2": "has no value in this pass",
    "old_value": "which was made before the loop",
}

#: Divided, and different (``colfile`` and ``so_inter`` only as the pieces
#: happen to be timed): the difference the documentation lists or the rule the
#: loop breaks, and the loops.
DIFFERENT = {
    "copies: a piece works on pickled copies, so identity, views, flags and what a class leaves out of its pickle do not survive": """
        nan_is nan_npis nan_in nan_dget nan_rowidx nan_iter_unique objnan
        nan_np nan_two nan_dict nan_items nan_param nan_global nan_helper
        set_nan setcomp_nan id_skip id_skip2 hash_skip global_mut
        global_nested closure_mut default_mut clsattr_mut sentinel_closure
        sentinel_default sentinel_classattr cached_obj cached_kw dc_missing
        sent_mod globview lam_modglob cls_glob getstate reduce_ dictsub
        listsub2 exc_cause exc_ctx exc_attr exc_key np_subcls np_readonly
        pflags trow tdetach2 tnumpy sdict sdict_clone t_shared_in_iter
        torch_detach torch_rowview memv dview dviewitems du_items
        frame_nocopy ser_items_asarray ret_ma ma_items ma_invalid hard_edit
        hard_slice mask_hard record_alias overlap_shift custom_item
        custom_type pyshare df_raw series_raw axis_raw df_multi pandas_names
        object_rng overlap_in tg_items
        torch_view_read tensor_numpy inp_event
    """.split(),
    "settings: made before the loop, not in force in a piece": """
        cal_before
    """.split(),
    "effects: a cache or counter in the piece's process is lost": """
        lru_info
    """.split(),
    "order of events: the iterable is listed first, output comes when a piece ends": """
        log_time early_zip warning_obj iter_indirect exhausted
    """.split(),
    "names: the loop's variables do not exist after it": """
        evalpost localspost dirpost
    """.split(),
    "a collecting write that fails does so outside the pass's own ``try``": """
        caught_write silent_bad try_real try_builtin
    """.split(),
    "rule 1 broken: a pass uses what an earlier one changed": """
        colglob colglob3 colset coliadd colfile ctxcol colcache
        so_inter ckpt_skip warning_list old_key
        old_final new_logical
    """.split(),
    "rule 2 broken: the pass changes something it was given, or its process": """
        calen npbuf polyprint scispecial abcreg loggerprop loggerhandlers
        abcreg_class mpl_inter2 mpl_style2 tzreset torch_hook
        torch_valargs logger_lvl logger_h rngread_sk nxdraw_net voron hull
        probplot
    """.split(),
    "last digits: arrays arrive as contiguous copies": """
        gram_eq
    """.split(),
}
