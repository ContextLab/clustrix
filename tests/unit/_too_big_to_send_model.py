"""A project module with a global too big to send a piece, for
``test_parallelize``: a job is not sent ``TABLE`` (over the 1,000,000
bytes a value may take), so a piece's process that imports this module
from its file has the file's value, not one the caller changed."""

TABLE = list(range(400_000))


def step(x):
    return x * TABLE[1]
