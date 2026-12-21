"""Owner settings that the canonical chain reads while it runs (methodology v1.2.20 section 5)."""

from __future__ import annotations

import logging
from collections.abc import Callable

from triggertrade.rules.trading import TradingRulesVersion

_LOGGER = logging.getLogger(__name__)


def enabled_coins_from_rules(
    current_rules: Callable[[], TradingRulesVersion | None],
) -> Callable[[], frozenset[str] | None]:
    """The coins the owner enabled in the current trading rules version; None when it cannot be read.

    `current_rules` is, for example, `TradingRulesStore(path, timeout=1.0).get_current`. The loop calls
    the result once per cycle, outside every database transaction.
    """

    def read() -> frozenset[str] | None:
        try:
            version = current_rules()
        except Exception as exc:  # noqa: BLE001 - an unreadable setting means "cannot be read", never "all coins".
            _LOGGER.warning("current trading rules cannot be read: %s", type(exc).__name__)
            return None
        if version is None:
            return None
        return frozenset(coin.symbol.upper() for coin in version.draft.coins if coin.enabled)

    return read


def owner_messages(create_message: Callable[..., object]) -> Callable[..., None]:
    """System messages for the owner, for example `MessageStore(path).create_message`.

    The text names only coins, sides and quantities: no exchange error text and no credentials.
    """

    def notify(*, dedupe_key: str, title: str, body: str) -> None:
        create_message(
            body=body,
            title=title,
            severity="WARNING",
            source="canonical_chain",
            dedupe_key=dedupe_key,
        )

    return notify
