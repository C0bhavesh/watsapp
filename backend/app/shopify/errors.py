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


class ReturnReasonUnavailable(ShopifyError):
    """A return reason could not be resolved to a live ``ReturnReasonDefinition`` id -- the handle
    is missing or ``deleted: true`` in the store (or has no enum->handle mapping at all).

    Fail-closed: ``create_return`` raises this BEFORE sending ``returnCreate``, so nothing is ever
    recorded against an unresolved reason. ``handles`` are the unresolved handles (internal -- never
    shown to a UI). A distinct type so the router maps it to a clear "reason unavailable" message,
    not the ambiguous "may already have reached Shopify" of a transport error."""

    def __init__(self, handles: list[str]) -> None:
        super().__init__(f"unresolved return reason handles: {', '.join(handles)}")
        self.handles = tuple(handles)


class SizeEditError(ShopifyError):
    """An order edit was refused by our own pre-commit checks; nothing was committed.

    ``reason`` is one of:
    - ``line_not_found`` -- no calculated line matched the variant to edit.
    - ``ambiguous_line`` -- two order lines share the variant, so the edit cannot target one.
    - ``missing_ids`` -- the calculated order / line id was absent from the begin response.
    - ``total_changed`` -- (size change) the staged total drifted from the expected total.
    - ``currency_mismatch`` -- (items edit) the target total's currency != the calculated order's.
    - ``no_discount_target`` -- (items edit) no still-active line remains to host a discount.
    - ``discount_exceeds_line`` -- (items edit) the lowering discount exceeds the host subtotal.
    - ``total_unknown`` -- (items edit) a target was requested but Shopify returned no running
      total, so the target could not be applied/verified.
    - ``total_mismatch`` -- (items edit) the staged total did not land on the target.
    A self-check failure distinct from a Shopify ``userErrors`` rejection (``ShopifyGraphQLError``).

    ``detail`` is an optional human-readable suffix (e.g. the staged vs target amounts for
    ``total_mismatch``) the orchestration appends to the admin-facing message.
    """

    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(f"{reason} {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail
