"""Build a vendor SDK client on first use instead of in the constructor.

Importing ``openai`` costs ~0.3 s and ``anthropic`` 0.5-1 s. Adapters build
their client in ``__init__``, and the CLI builds the chat adapter before the
first paint, so that import sat on the startup critical path. With this mixin
the adapter only records how to build the client; ``self._client`` imports the
SDK and builds it on first access. :meth:`prewarm` lets a host pay that cost
in the background once the UI is up.

``self._client`` stays assignable so tests (and callers) can inject a fake.
"""

import threading
from typing import Any

# One lock for every adapter: building is rare (once per adapter) and the
# import it guards is process-global anyway.
_BUILD_LOCK = threading.Lock()


class LazySDKClient:
    """Mixin: ``self._client`` is built by :meth:`_build_client` on first use."""

    def _build_client(self) -> Any:
        """Import the SDK and return a configured client."""
        raise NotImplementedError

    @property
    def _client(self) -> Any:
        client = self.__dict__.get("_sdk_client")
        if client is None:
            # Double-checked: a background prewarm and the first request may
            # race; both must get the same client (one connection pool).
            with _BUILD_LOCK:
                client = self.__dict__.get("_sdk_client")
                if client is None:
                    client = self._build_client()
                    self.__dict__["_sdk_client"] = client
        return client

    @_client.setter
    def _client(self, value: Any) -> None:
        self.__dict__["_sdk_client"] = value

    @property
    def _client_built(self) -> bool:
        """Whether the client exists (closing must not build one)."""
        return self.__dict__.get("_sdk_client") is not None

    def prewarm(self) -> None:
        """Import the SDK and build the client now (safe from a worker thread)."""
        self._client  # noqa: B018 - the property access is the point
