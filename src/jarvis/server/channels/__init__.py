"""Messaging channels for the running Jarvis server."""

import time


class ReplyRejected(Exception):
    """The provider explicitly refused this part or no connection was made."""

    def __init__(self, retry_after=None):
        super().__init__()
        # Never shorten a long or unrecognized Retry-After.
        self.delay = {None: 1, "0": 1, "1": 1, "2": 2}.get(retry_after)


class ReplySender:
    """One bounded retry across the entire reply, never for ambiguous delivery."""

    def __init__(self, stop, valid):
        self.stop, self.valid = stop, valid
        self.retried = False

    def post(self, operation, *args, **kwargs):
        while ((self.stop is None or not self.stop.is_set())
               and (self.valid is None or self.valid())):
            try:
                return operation(*args, **kwargs)
            except ReplyRejected as rejection:
                if self.retried or rejection.delay is None:
                    return None
                self.retried = True
                if self.stop is None:
                    time.sleep(rejection.delay)
                elif self.stop.wait(rejection.delay):
                    return None
        return None
