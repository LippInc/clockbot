"""The named queries must select the labels the sandbox actually writes (found live: an empty customer-latency series)."""
from clockbot.opsapi.telemetry import QUERIES, render_query
from sandbox.traffic.app import CHECKOUT


def test_client_latency_query_selects_the_route_label_the_traffic_generator_writes():
    assert f'route="{CHECKOUT}"' in QUERIES["client_checkout_p95_s"]


def test_error_shares_read_zero_when_there_are_no_errors_and_stay_empty_without_traffic():
    # A numerator with no series (no 5xx yet) is a real zero; an empty denominator (no scrape) stays no data.
    for name in ("error_ratio_5xx", "error_ratio_4xx", "error_ratio_all"):
        q = render_query(name, "green")
        num, _, den = q.partition(") / ")
        assert "or vector(0)" in num and "or vector(0)" not in den, name
    assert "or" in QUERIES["payments_error_rate"] and "vector(0)" not in QUERIES["payments_error_rate"]
