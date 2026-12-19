"""19 Dec, Sim Hours after the outage: "On 502, 503 or a timeout, retry with growing waits plus a little randomness
(1, 2, 4, 8 s, up to about 30 s) and respect Retry-After. Instant retry loops made last night's load worse."
Our relay reconnected every 2 s when its loop crashed, and world calls waited 1-8 s with no randomness."""
from harness import relay
from harness.world import next_wait


def test_world_waits_grow_with_a_little_randomness_and_a_cap():
    waits = [next_wait(d) for d in (1, 2, 4, 8, 16, 32, 64)]
    assert all(d <= w <= d * 1.25 for d, w in zip((1, 2, 4, 8, 16, 30, 30), waits))
    assert len({round(next_wait(4), 6) for _ in range(20)}) > 1      # not all the same


def test_retry_after_is_respected():
    assert next_wait(1, retry_after=20) >= 20
    assert next_wait(1, retry_after=600) <= 60                       # never parked for minutes


def test_relay_reconnects_back_off_and_reset_after_a_healthy_spell():
    waits = [relay.crash_wait(n, ran_s=1) for n in range(1, 8)]
    assert waits[0] < 3 and waits[-1] <= 30 * 1.25 and waits[3] > waits[1]
    assert relay.crash_wait(6, ran_s=300) < 3                         # it had been running fine: start again small
