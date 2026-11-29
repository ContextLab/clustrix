"""A project module whose state is more objects than the state digest
reads (``__cx_state``'s limit), for ``test_cluster_splits_loops``: a loop
that reaches it must not be divided."""


class Tally:
    """Pickles without its count (a cache, a handle's bookkeeping): only
    the state digest, reading ``__dict__``, sees the count change."""

    def __init__(self):
        self.n = 0

    def __reduce__(self):
        return (Tally, ())


#: More objects than the state digest reads (``__cx_state``'s limit),
#: with the tally last.
MANY = [[0] for _ in range(100_001)] + [Tally()]


def reset():
    MANY[-1].n = 0
