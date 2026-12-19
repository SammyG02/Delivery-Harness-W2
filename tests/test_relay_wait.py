"""19 Dec: after Sim Hours' 12:25 EAT fix, 20-second long-polls failed with "the relay failed; try again" at their
timeout, and health requests reached us 3-4 s late. The poll wait must be settable without a code change."""
import importlib


def test_relay_wait_can_be_set_from_the_environment(monkeypatch):
    from harness import relay
    monkeypatch.setenv("HARNESS_RELAY_WAIT_S", "8")
    assert importlib.reload(relay).WAIT_S == 8
    monkeypatch.delenv("HARNESS_RELAY_WAIT_S")
    assert importlib.reload(relay).WAIT_S == 20
    monkeypatch.setenv("HARNESS_RELAY_WAIT_S", "nonsense")
    assert importlib.reload(relay).WAIT_S == 20
    monkeypatch.delenv("HARNESS_RELAY_WAIT_S")
    importlib.reload(relay)
