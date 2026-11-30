"""Classes whose operators do more than compute, for
``tests/unit/test_loop_calls.py``: kept out of that module's globals, where
every class would be a candidate for an operator on an untyped value."""

import logging

LOG = logging.getLogger("_operator_model")


class LogsWhenAdded:
    def __init__(self, v):
        self.v = v

    def __add__(self, other):
        logging.info("added %s", self.v)
        return self.v + other


class WritesWhenCompared:
    def __init__(self, v):
        self.v = v

    def __lt__(self, other):
        with open("compared.txt", "a") as handle:
            handle.write(str(self.v))
        return self.v < other.v


class Counter:
    """A property reading a module-level setting changes nothing."""

    def __init__(self, v):
        self.v = v

    @property
    def doubled(self):
        return 2 * self.v


class SetsTheLevelWhenAssigned:
    def __setattr__(self, name, value):
        LOG.setLevel(logging.DEBUG)
        object.__setattr__(self, name, value)
