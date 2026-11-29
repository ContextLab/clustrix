"""A project module holding a value whose state digest is slow to take, for
``test_cluster_splits_loops``: 45000 one-item lists a helper reads (90000
objects, under the digest's limit). Each piece of a divided loop that
reaches it digests it, object by object, before and after its iterations,
which costs far more than iterations that do nothing."""

BIG = [[i] for i in range(45_000)]


def first():
    return float(BIG[0][0])
