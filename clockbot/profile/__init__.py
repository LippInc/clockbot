"""The setup file: a closed, validated description of one app that Clockbot is plugged into.

`load(path)` reads one `clockbot.yaml`, refuses anything outside the contract with named reasons, and
returns a `Profile`. It reads nothing but the file: no network, no environment values, no Docker.
"""
from .load import load
from .params import check_request
from .rules import RULES
from .schema import BUILTIN_READINGS, PARAM_TOKEN_RE, SERVICE_READINGS, log_matcher, Profile, ProfileError, Reason
from .verbs import VERB_ORDER, VERBS

__all__ = ["load", "Profile", "ProfileError", "Reason", "VERBS", "VERB_ORDER", "BUILTIN_READINGS",
           "SERVICE_READINGS", "PARAM_TOKEN_RE", "check_request", "log_matcher", "RULES"]
