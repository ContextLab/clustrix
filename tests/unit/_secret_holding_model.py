"""A project module that holds a token beside what a loop reads, for
``test_parallelize``'s tests of what a job is sent. The tests set the
token here, in the caller, after importing this module (a token a module
reads from the environment as it is imported is the same); a job's
process that imports this file has none."""

SCALE = 3
SECRET = ""


class Settings:
    SCALE = 3
    SECRET = ""


def by_name(value, owner, name):
    # Reads an attribute of what it is handed by a name computed at run time.
    return value * getattr(owner, name)


def by_class(value, other):
    # Reads ``Settings.SCALE`` exactly, and a ``SECRET`` of another object.
    return value * Settings.SCALE + len(other.SECRET)
