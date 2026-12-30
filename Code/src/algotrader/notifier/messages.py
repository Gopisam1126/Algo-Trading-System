"""What this system can say on Telegram: fixed texts with bounded holes (E19-S01).

Design record
-------------
**Decision.** The bot sends a :class:`Message` and nothing else, and a message is a
:class:`Template` with its values. Every value, whoever wrote it, is redacted, put
on one line, cut to the hole's own limit, escaped, and shown as ``<code>``. There
is no way to mark a value as trusted: the caller would have to be right every time.

**Alternatives rejected.** *A function that escapes*, for callers to remember.
*MarkdownV2*, where 18 characters need escaping and each place has rules of its own;
HTML has three. *Values as plain text*: Telegram's apps make links of anything that
looks like an address, a ``@name`` or a ``/command``, so a broker's error text could
put a link in a message the owner trusts. Inside ``<code>`` no other entity is
allowed (Bot API, read 30 Dec 2026).

**The failure it prevents.** A message Telegram refuses because a symbol held ``&``,
or that a stock's name or a broker's text can write a line of. A credential in an
error text that leaves this machine for good.

**What would make it wrong.** A message that needs a table or a list of a length not
known beforehand (E19-S02's briefing): that is a new kind of hole, here.
"""

from __future__ import annotations

import html
import re
import string
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, TypeAlias

from algotrader.common.logging import redact_start
from algotrader.common.text import escape_controls

__all__ = ["CONNECTED", "NOTHING_DONE", "SECOND_READER", "Message", "Template", "Value"]

Value: TypeAlias = str | int | Decimal

#: Telegram's limit on one message, after the tags are read (Bot API). Counted here in
#: UTF-16 units, tags included: more than Telegram counts, never less.
MAX_MESSAGE: Final = 4096
#: The longest any one hole may be.
MAX_VALUE: Final = 1024

_BOLD = re.compile(r"<b>[^<>&{}\n]+</b>")


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


@dataclass(frozen=True)
class Template:
    """``text`` with a ``{hole}`` for each name in ``limits``: how long it may be.

    Checked when it is made, so holding one means that whatever is put in it fits in
    one message. ``text`` may use ``<b>`` around plain words and no other tag.
    """

    name: str
    text: str
    limits: Mapping[str, int]

    def __post_init__(self) -> None:
        parts = list(string.Formatter().parse(self.text))
        holes = [name for _, name, _, _ in parts if name is not None]
        if any(spec or conversion for _, _, spec, conversion in parts):
            raise ValueError(f"{self.name}: a hole is only a name")
        if set(holes) != set(self.limits):
            raise ValueError(f"{self.name}: the holes and the limits do not name the same things")
        if any(not 1 <= limit <= MAX_VALUE for limit in self.limits.values()):
            raise ValueError(f"{self.name}: a limit is 1 to {MAX_VALUE}")
        if re.search("[<>&]", _BOLD.sub("", self.text)):
            raise ValueError(f"{self.name}: only <b>plain words</b>, and no other < > or &")
        # A character can be two units, and the tags are not counted by Telegram.
        most = _units(self.text) + sum(2 * self.limits[name] for name in holes)
        if not self.text.strip() or most > MAX_MESSAGE:
            raise ValueError(f"{self.name}: up to {most} characters, and 1 to {MAX_MESSAGE} fit")

    def __call__(self, **values: Value) -> Message:
        return Message(self, values)


@dataclass(frozen=True)
class Message:
    template: Template
    values: Mapping[str, Value]

    def __post_init__(self) -> None:
        if set(self.values) != set(self.template.limits):
            raise ValueError(f"{self.template.name} takes {sorted(self.template.limits)}")

    @property
    def html(self) -> str:
        """The text to send, for ``parse_mode=HTML``."""
        limits = self.template.limits
        return self.template.text.format(
            **{name: _shown(value, limits[name]) for name, value in self.values.items()}
        )


def _shown(value: Value, limit: int) -> str:
    text = escape_controls(redact_start(str(value))).strip() or "(empty)"
    if len(text) > limit:
        text = text[: limit - 1] + "\N{HORIZONTAL ELLIPSIS}"
    return f"<code>{html.escape(text, quote=False)}</code>"


# --- Every message there is ---------------------------------------------------

#: A 409 from ``getUpdates`` (AC3, OQ-1).
SECOND_READER: Final = Template(
    "second_reader",
    "<b>Someone else is using this bot's token.</b>\n"
    "Telegram says: {said}\n\n"
    "If you started a second copy of the notifier, stop it.\n"
    "If not, the token has leaked. Whoever has it can read what you write here and can write "
    "to you as this bot. Ask @BotFather for a new token (/token), put it in "
    "TELEGRAM_BOT_TOKEN, and restart the notifier.\n\n"
    "No new trade is opened until the notifier has been restarted.",
    {"said": 160},
)

#: The answer to everything the owner writes, until there are commands (E19-S04).
NOTHING_DONE: Final = Template(
    "nothing_done",
    "<b>Nothing was done.</b> This bot takes no commands yet, and it cannot stop trading.",
    {},
)

#: What ``python -m algotrader.notifier.setup`` sends.
CONNECTED: Final = Template(
    "connected",
    "<b>Connected.</b> This chat is the only one this bot will write to or listen to.",
    {},
)
