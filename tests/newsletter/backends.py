"""Mail backends that misbehave on purpose, for newsletter delivery tests."""

from django.core.mail.backends.locmem import EmailBackend as LocMemBackend


class FlakyBackend(LocMemBackend):
    """Raise for the addresses in ``fail_for``; deliver the rest like the locmem backend."""

    fail_for: set[str] = set()
    closed = 0

    def send_messages(self, messages):
        for message in messages:
            if message.to[0] in self.fail_for:
                raise ConnectionError(f"refused {message.to[0]}")
        return super().send_messages(messages)

    def close(self):
        type(self).closed += 1
        return super().close()


class SilentBackend(LocMemBackend):
    """Accept the call but report that nothing was delivered."""

    def send_messages(self, messages):
        return 0


class BrokenCloseBackend(LocMemBackend):
    def close(self):
        raise OSError("close failed")
