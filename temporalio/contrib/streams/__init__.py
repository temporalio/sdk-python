"""Helpers for the Streams API.

:py:class:`BufferedAppender` batches appends to one Stream in client and
Activity code. :py:func:`current_producer` returns the default Producer of the
running Activity, and :py:func:`as_producer` restores a stored one.

.. warning::
    This package is experimental and may change in future versions.
"""

from temporalio.contrib.streams._appender import BufferedAppender
from temporalio.contrib.streams._producer import as_producer, current_producer

__all__ = ["BufferedAppender", "as_producer", "current_producer"]
