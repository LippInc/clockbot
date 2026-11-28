"""The sandbox's own platform driver (kind: demo): the blue/green router only.

Lives outside `clockbot/` on purpose: product code never imports it (tests/sandbox/test_no_sandbox_import.py).
The shop's two colours run on the product Docker driver, not here.
"""
from .driver import DemoDriver, DemoStep, Driver

__all__ = ["DemoDriver", "DemoStep", "Driver"]
