"""The setup file: a closed, validated description of one app that Clockbot is plugged into.

`load(path)` reads one `clockbot.yaml`, refuses anything outside the contract with named reasons, and
returns a `Profile`. It reads nothing but the file: no network, no environment values, no Docker.

Importing it registers one yaml representer (for the read-only runbook lists, on every PyYAML dumper) so that a
yaml dump of a loaded profile's runbooks writes plain lists; nothing else of yaml is touched.
"""
from .load import load
from .params import check_request
from .ownertext import owner_text_problem
from .rules import RULES
from .schema import (
    BUILTIN_READINGS, CAUSES, OFFERED_KEY_CAP, PARAM_TOKEN_RE, RESERVED_CHECK_NAMES, SERVICE_READINGS, default_unit,
    log_matcher, offered_keys, offered_keys_of, Profile, ProfileError, Reason,
)
from .verbs import VERB_ORDER, VERBS

__all__ = ["load", "Profile", "ProfileError", "Reason", "VERBS", "VERB_ORDER", "BUILTIN_READINGS",
           "SERVICE_READINGS", "PARAM_TOKEN_RE", "check_request", "log_matcher", "RULES", "RESERVED_CHECK_NAMES",
           "owner_text_problem", "offered_keys", "offered_keys_of", "OFFERED_KEY_CAP", "CAUSES", "default_unit"]
