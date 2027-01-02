"""Gojira: the package version is the nearest v* tag, stamped into the
distribution at build time (setuptools-scm, issue #169). Read it back from the
installed metadata; a checkout nothing installed reports that it is one."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("tenish-gojira")
except PackageNotFoundError:  # a bare checkout on sys.path, never installed
    __version__ = "0.0.0+uninstalled"
