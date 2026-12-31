"""MQTT topic text: which characters a topic may hold.

A broker closes the connection of a client that publishes to a topic holding a control character
or a Unicode noncharacter (MQTT 3.1.1, 1.5.3), so one bad name would take the whole bridge off MQTT.
"""

_SEPARATORS_AND_WILDCARDS = frozenset(" /+#")


def _refused_by_brokers(char: str) -> bool:
    code = ord(char)
    return (
        code < 0x20
        or 0x7F <= code <= 0x9F
        or 0xD800 <= code <= 0xDFFF  # a lone surrogate
        or 0xFDD0 <= code <= 0xFDEF
        or code & 0xFFFE == 0xFFFE
    )


def is_publishable(topic: str) -> bool:
    """Whether a broker accepts `topic` from this client."""
    return not any(_refused_by_brokers(char) for char in topic)


def topic_safe_string(text: str) -> str:
    """`text` as one MQTT topic level: what the level cannot hold becomes an underscore."""
    return "".join(
        "_" if char in _SEPARATORS_AND_WILDCARDS or _refused_by_brokers(char) else char
        for char in text
    )
