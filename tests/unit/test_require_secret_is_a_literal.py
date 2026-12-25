"""A check with no secret configured is waived by the literal ``False`` and by nothing else.

``require_secret`` decides whether an unsigned delivery is accepted, so a value that merely LOOKS false
(an empty setting, a ``0`` read from a file, the text ``"false"``) must never be the one that opens the
door.
"""

from __future__ import annotations

import pytest

from cogno_gateway import ChannelConfig, WebChannel, create_channel

PROVIDERS = {
    "telegram": dict(token="tg-token-x"),
    "evolution": dict(base_url="http://h.invalid", token="ev-key-x", instance="inst-x"),
    "whatsapp_cloud": dict(token="cl-token-x", instance="12345"),
}
NOT_A_DECISION = ["", 0, None, "false", [], 0.0, {}]
IDS = [repr(v) for v in NOT_A_DECISION]


def _accepts_unsigned(kind: str, value: object) -> bool:
    config = ChannelConfig(require_secret=value, **PROVIDERS[kind])  # type: ignore[arg-type]
    return create_channel(kind, config).verify(headers={}, body=b"{}")


@pytest.mark.parametrize("value", NOT_A_DECISION, ids=IDS)
@pytest.mark.parametrize("kind", list(PROVIDERS))
def test_a_provider_webhook_stays_closed(kind, value):
    assert _accepts_unsigned(kind, value) is False


@pytest.mark.parametrize("kind", list(PROVIDERS))
def test_the_literal_false_waives_and_the_literal_true_requires(kind):
    assert _accepts_unsigned(kind, False) is True
    assert _accepts_unsigned(kind, True) is False


@pytest.mark.parametrize("value", [v for v in NOT_A_DECISION if v is not None],
                         ids=[i for i, v in zip(IDS, NOT_A_DECISION) if v is not None])
def test_the_web_widget_reads_an_explicit_value_the_same_way(value):
    """Unset (``None``) is the widget's own default, open by design; any other value is an answer to
    the question, and only ``False`` answers no."""
    built = create_channel("web", ChannelConfig(require_secret=value))  # type: ignore[arg-type]
    assert built.verify(headers={}, body=b"") is False
    assert WebChannel(require_secret=value).verify(headers={}, body=b"") is False


def test_unset_is_the_same_wherever_it_is_said():
    """Left out, passed as ``None`` and through the factory: three ways of not answering the question."""
    unset = [WebChannel(), WebChannel(require_secret=None), create_channel("web"),
             create_channel("web", ChannelConfig(require_secret=None))]
    assert [c.verify(headers={}, body=b"") for c in unset] == [True] * 4
    held = WebChannel(secret="s3", require_secret=None)
    assert held.verify(headers={"x-webchat-secret": "s3"}, body=b"") is True
    assert held.verify(headers={}, body=b"") is False


def test_the_web_widget_is_open_unset_and_with_the_literal_false():
    for config in (ChannelConfig(), ChannelConfig(require_secret=False)):
        assert create_channel("web", config).verify(headers={}, body=b"") is True
    assert WebChannel().verify(headers={}, body=b"") is True
    assert WebChannel(require_secret=True).verify(headers={}, body=b"") is False


@pytest.mark.parametrize("value,required", [(False, False), (True, True), ("", True), (0, True)],
                         ids=["False", "True", "empty text", "zero"])
def test_the_posture_is_a_boolean_and_an_explicit_value_wins_over_the_default(value, required):
    config = ChannelConfig(require_secret=value)             # type: ignore[arg-type]
    assert config.secret_required(default=True) is required
    assert config.secret_required(default=False) is required
