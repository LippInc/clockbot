"""The sandbox file's queries must select the labels the sandbox actually writes (found live: an empty customer-latency
series). Part 2's legacy lane moved these checks from the ops API's built-in query table (gone) to the readings of
`sandbox/clockbot.yaml`, which is where the sandbox's PromQL lives now."""
from pathlib import Path

from clockbot.profile import load
from sandbox.traffic.app import CHECKOUT

SANDBOX = Path(__file__).resolve().parents[2] / "sandbox" / "clockbot.yaml"


def promql(name: str) -> str:
    return load(SANDBOX).readings[name].promql


def test_client_latency_query_selects_the_route_label_the_traffic_generator_writes():
    assert f'route="{CHECKOUT}"' in promql("client.checkout_p95_s")


def test_error_shares_read_zero_when_there_are_no_errors_and_stay_empty_without_traffic():
    # A numerator with no series (no 5xx yet) is a real zero; an empty denominator (no scrape) stays no data.
    for name in ("shop.error_ratio_5xx", "shop.error_ratio_4xx", "shop.error_ratio_all"):
        num, _, den = promql(name).partition(") / ")
        assert "or vector(0)" in num and "or vector(0)" not in den, name
