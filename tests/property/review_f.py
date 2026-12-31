"""The loops review F found silently wrong, as it wrote them.

Each is a module in the form :mod:`tests.property.differential` runs: ``f``,
``ARGS()`` and ``observe()``. A probe that changes a process-wide setting puts
it back in ``observe``, so it cannot reach the probe after it; ``cal_before``
comes before the probes that leave a worker's calendar changed. ``finding`` is
the review's class (F1 to F8); ``tests/unit/test_review_f_loops.py`` says what
answers each.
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
        name=f"cx_review_f_{probe.name}",
        route=probe.name,
        carrier="-",
        collector="-",
        iterable="-",
        source=probe.source,
        sibling=probe.sibling,
        needs=probe.needs,
        caller_setup="",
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
]
