class ShopifyError(Exception):
    """Base for all Shopify-layer failures."""


class ShopifyAuthError(ShopifyError):
    """Token rejected even after a forced refresh."""


class ShopifyThrottled(ShopifyError):
    """GraphQL cost throttle hit — retryable."""


class ShopifyUnavailable(ShopifyError):
    """Network-level failure talking to Shopify — retryable."""


class TokenGrantError(ShopifyError):
    """client_credentials grant failed."""


class ShopifyGraphQLError(ShopifyError):
    """A GraphQL failure. The base class is a TOP-LEVEL ``errors`` response (a query/permission/
    server problem): its ``messages`` may carry internal detail and must NOT be shown to a UI --
    log ``codes`` instead. Field-level ``userErrors`` (safe, human-readable validation messages)
    are the ``ShopifyUserError`` subclass, which a UI MAY surface."""

    def __init__(self, messages: list[str], codes: tuple[str, ...] = ()) -> None:
        super().__init__("; ".join(messages))
        self.messages = messages
        self.codes = codes


class ShopifyUserError(ShopifyGraphQLError):
    """A mutation's ``userErrors`` -- field-level validation messages Shopify intends for display
    (e.g. "Zip is not valid"). Safe to pass through to the admin panel, unlike a top-level
    ``ShopifyGraphQLError``."""


class SizeEditError(ShopifyError):
    """A size edit was refused by our own pre-commit checks; nothing was committed.

    ``reason`` is one of ``line_not_found``, ``ambiguous_line``, ``total_changed``,
    ``missing_ids`` -- a self-check failure distinct from a Shopify ``userErrors`` rejection
    (which stays a ``ShopifyGraphQLError``).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
