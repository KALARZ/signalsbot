"""Log redaction: secrets never reach the output, tracebacks included."""

from __future__ import annotations

import io
import logging

from ksb.observability.logging import MASK, REDACTOR, _StdlibRedactionFilter

TOKEN = "123456:telegram-token-for-the-test"


def test_a_library_traceback_is_scrubbed_too() -> None:
    REDACTOR.add(TOKEN)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(_StdlibRedactionFilter())
    logger = logging.getLogger("test.redaction")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        try:
            raise RuntimeError(f"POST https://api.telegram.org/bot{TOKEN}/getUpdates failed")
        except RuntimeError:
            logger.exception("polling failed for %s", f"bot{TOKEN}")
    finally:
        logger.removeHandler(handler)

    output = stream.getvalue()
    assert TOKEN not in output
    assert output.count(MASK) == 2  # the message and the exception in the traceback
    assert "Traceback" in output
