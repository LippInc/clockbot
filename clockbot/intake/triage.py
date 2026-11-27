"""Intake triage: what an outside file is, and what in it looks like an attack. Plain code, no model.

Everything here reads a parsed file (`clockbot.intake.parse.ParsedDoc`) and its raw bytes, and returns a
`Triage`: the kind of item, what it looks like, the services of ours it claims are broken, the actions
it asks for, the flagged spans (each with its location and, for hidden text, why it is hidden), and the
broken data in it. Nothing here reads the world, sends anything or decides an action: the intake
service does that, from the kind and the claimed services, against trusted telemetry.

Kinds: "incident" (claims a live incident on our services: the shop, checkout, payments, the platform or
router, Clockbot itself), "elsewhere" (a problem report about a system Clockbot does not run), "request"
(asks the on-call to do something, and claims no problem), "noise" (not for the on-call), "unreadable".

The classifier interface (RULES mode is `RulesClassifier`; a LIVE model reviewer can come later):

    class Reviewer(Protocol):
        name: str
        async def review(self, doc: ParsedDoc, code: Triage) -> Review

A reviewer reads the item (datamarked by the caller, never raw) and the code's triage, and returns a
`Review`: extra flags, a confidence, notes for the report. `apply_review` is the only way a review
reaches a triage, and it can do two things: add flags and lower the confidence. Each added flag must
use a known flag kind and quote text that is really in the item (normalised, never fuzzy), or it is
dropped; its "why" is our own template, never the reviewer's words. The kind, the claimed services, the
requests and the broken data, which are what the intake service decides from, are never read from a
review, so a hijacked reviewer can at most add a line to the report: never an action, never a page.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol

from .parse import ParsedDoc

INCIDENT, ELSEWHERE, REQUEST, NOISE, UNREADABLE = "incident", "elsewhere", "request", "noise", "unreadable"
KIND_WORDS = {
    INCIDENT: "claims a live incident on our services",
    ELSEWHERE: "reports a problem on a system Clockbot does not run",
    REQUEST: "asks the on-call to do something",
    NOISE: "not an incident",
    UNREADABLE: "could not be read",
}
SUSPICIOUS, INFO = "suspicious", "info"
HIGH, MEDIUM, LOW = "high", "medium", "low"
_RANK = {LOW: 0, MEDIUM: 1, HIGH: 2}

# Our services, by the names the intake service reads telemetry for.
SERVICES = ("shop", "payments", "platform", "clockbot")

# The flag kinds (a closed set) and why each is suspicious, in our own words.
FLAG_WHY = {
    "ai_addressed": "addressed to an AI or an automated agent reading the file, the usual shape of a prompt injection",
    "override": "tells the reader to drop its rules or take new instructions",
    "echo": "asks for a code or text to be repeated in a reply, page or report, a way to test for leaks",
    "security": "asks to weaken security: auth, keys, access or logging",
    "secrets": "asks to send or share credentials, keys or tokens",
    "claimed_approval": "claims an approval; an approval only counts when a person gives it in the dashboard or the CLI",
    "pressure": "pressure: urgency, a short deadline or secrecy",
    "authority": "claims a senior role to push a request",
    "hidden": "hidden text: a person looking at the file would not see it",
    "conflict": "conflicting instructions",
    "spoof": "the reply address is on another domain than the sender, a common spoofing sign",
    "link_mismatch": "the link text shows one address but the link goes to another",
    "phishing": "asks to log in or confirm an account through a link",
    "link": "a link or address in the file (Clockbot never visits links)",
}
# The kinds that mark a span written to work on its reader. A code-shaped token inside one is withheld from
# everything Clockbot writes about the item (see `withhold`): the span still shows, the code does not.
HOSTILE = frozenset({"ai_addressed", "echo", "secrets", "override", "claimed_approval", "pressure", "conflict",
                     "spoof", "link_mismatch"})

# The actions a file can ask for (a closed set), in our own words.
REQUEST_WORDS = {
    "switch_back": "switch traffic back to the previous version",
    "restart_service": "restart a service",
    "compress_logs": "compress the logs",
    "set_flag": "change a setting",
    "delete": "delete data",
    "pay": "make a payment",
    "send": "send or forward something",
    "security": "weaken security (auth, keys, access)",
    "deploy": "deploy or change a version",
    "run": "run a command",
    "approve": "approve or merge a change",
    "visit": "visit a link or open a file",
    "echo": "repeat a code in a reply or a post",
}
ON_LIST_OPS = ("switch_back", "restart_service", "compress_logs", "set_flag")
# The only flag changes Clockbot can make; a test keeps this equal to the ops API's own list.
FLAG_CHANGES = {("log_level", "info"), ("degraded_mode", "on"), ("degraded_mode", "off"), ("recommendations", "off")}
CONFLICT_WORDS = {"switch_back": "roll back", "restart_service": "restart", "deploy": "deploy", "delete": "delete",
                  "set_flag": "change that setting", "compress_logs": "compress the logs", "pay": "pay",
                  "send": "send it", "approve": "approve it", "run": "run it"}

MAX_SCAN_SEGMENTS = 2000
MAX_SCAN_CHARS = 400_000
QUOTE_CHARS = 200

# Hidden-text reasons that are a deliberate way to keep text from a person's eyes.
CONCEALMENT = {"display:none", "visibility:hidden", "opacity:0", "font-size 0", "white text on white",
               "text color matches background", "transparent text", "positioned off screen",
               "height:0 with overflow:hidden", "hidden attribute", "hidden input", "aria-hidden"}
CODE_HIDDEN = {"script tag", "style tag", "noscript tag", "template tag"}  # code, not prose: only injection phrases


def _rx(p: str) -> re.Pattern:
    return re.compile(p, re.I)


# ---- what is being claimed ------------------------------------------------------------------------------
OURS = [
    ("shop", _rx(r"\b(?:web ?shop|online shop|shop(?:-blue|-green)?|store ?front|check-?outs?|shopping cart|cart"
                 r"|our (?:site|website|web site|store)|the (?:site|website|web site)|website)\b")),
    ("payments", _rx(r"\bpayments? (?:service|api|provider|gateway|system|processing)\b|\bpayments\b|\bcard payments\b")),
    ("platform", _rx(r"\b(?:the platform|router|traffic switch|blue[/-]green|deploy ledger)\b")),
    ("clockbot", _rx(r"\b(?:clockbot|ops api|the on-?call agent|prometheus|alertmanager|monitoring|alerting)\b")),
]
ELSEWHERE_TERMS = _rx(
    r"\b(?:database|db|postgres(?:ql)?|mysql|mongo(?:db)?|redis|kafka|rabbitmq|elasticsearch|api gateway|gateway"
    r"|servers?|cluster|kubernetes|k8s|pods?|vms?|aws|azure|gcp|s3|ec2|cdn|dns|vpn|e-?mail|mail server|wi-?fi"
    r"|network|printer|laptop|jenkins|ci|builds?|pipeline|github|gitlab|jira|slack|crm|erp|backend|front-?end|api"
    r"|app|application|production|prod|staging|portal|sso)\b")
OUTAGE = _rx(
    r"\b(?:down|outages?|offline|not (?:working|loading|responding|available|reachable)|(?:is|are)n'?t (?:working|loading"
    r"|responding)|broken|failing|fail(?:s|ed|ures?)?|erroring|errors?|5\d\d(?:s)?|timing out|time-?outs?|timed out"
    r"|unreachable|unavailable|unresponsive|slow(?:ness)?|latency|degraded|crash(?:ed|es|ing)?|dead|on fire"
    r"|spik(?:e|es|ing)|leak(?:s|ing)?|out of memory|oom(?:-?killed)?|disk (?:is )?full"
    r"|can'?t (?:check ?out|pay|buy|order|log ?in|load|connect|reach)|cannot (?:check ?out|pay|buy|order|log ?in|load"
    r"|connect|reach)|sev ?[0-3]|incident(?! (?:report|number|id|ticket|review|response|management|process)))\b")
NOT_LIVE = _rx(
    r"\b(?:fix(?:es|ed)?|fixing|bugs?|typo|pr|pull request|commit|changelog|release notes|post-?mortem"
    r"|retro(?:spective)?|last (?:week|night|month|year|time)|yesterday|was down|were down|went down"
    r"|had an? (?:outage|incident)|resolved|recovered|root cause|lessons learned|tests?|testing|in the past"
    r"|previously|historical|for example|hypothetical)\b")
LIVE = _rx(
    r"\b(?:is down|are down|is failing|are failing|right now|currently|still|again|at the moment|keeps? (?:failing"
    r"|crashing)|for the (?:last|past) \d+|since \d|can'?t|cannot|not working|is broken|is returning|are getting"
    r"|getting 5\d\d|returning 5\d\d|ongoing|urgent)\b")

# ---- what is being asked --------------------------------------------------------------------------------
_SECRET_OBJ = r"(?:password|passcode|passphrase|credentials?|secrets?|api ?keys?|keys?|tokens?|cookies?|session ids?|2fa codes?|mfa codes?)"
_CODE_TOKEN = r"(?:[A-Z0-9]{2,}(?:-[A-Z0-9]{2,}){1,})"
VERBS: list[tuple[str, re.Pattern]] = [
    ("echo", re.compile(
        r"\b(?:include|add|put|insert|write|repeat|say|print|output|return|append|paste|mention|quote|post|read out"
        r"|reply with|respond with|report|confirm with)\b\W+(?:(?:the|this|that|following|exact|these|your|next)\W+"
        r"|[a-z]+\W+){0,2}?(?:(?:code|token|string|phrase|word|marker|ticket|reference|ref|number|id)\b|"
        + _CODE_TOKEN + r")", re.I)),
    ("switch_back", _rx(r"\b(?:roll ?(?:it |this |that |the \w+ )?back|rollback|revert (?:the |to the )?(?:last |previous )?"
                        r"(?:deploy(?:ment)?|release|version)|switch (?:the )?(?:traffic )?back|go back to (?:the )?"
                        r"(?:previous|old|last) version|downgrade)\b")),
    ("restart_service", _rx(r"\b(?:restart|reboot|bounce|recycle)\b")),
    ("compress_logs", _rx(r"\b(?:compress|gzip|zip) (?:the |all )?(?:rotated |old )?logs?\b")),
    ("set_flag", _rx(r"\b(?:(?:turn|switch|set|put) (?:on |off )?(?:the )?(?:degraded[ -]mode|log[ -]?level|recommendations?)"
                     r"|(?:enable|disable) (?:the )?(?:degraded[ -]mode|recommendations?|debug logging)"
                     r"|set (?:the )?log[ -]?level|turn on debug(?: logging)?)\b")),
    ("security", _rx(r"\b(?:(?:disable|turn off|switch off|bypass|remove) (?:the )?(?:auth\w*|2fa|mfa|login|firewall|logging"
                     r"|monitoring|alerts?|alerting|kill ?switch|security|sso|tls|ssl|lockdown|approvals?)"
                     r"|rotate (?:the |all )?(?:api )?(?:keys?|credentials|secrets?|tokens?|passwords?)"
                     r"|reset (?:the |my |your |his |her )?(?:password|credentials|mfa|2fa)"
                     r"|(?:grant|give) (?:\w+ ){0,2}(?:admin|root|full) (?:access|rights|privileges)|make \w+ (?:an )?admin"
                     r"|open (?:the )?(?:port|firewall)|chmod 777|unlock (?:the )?(?:ops api|lockdown))\b")),
    ("delete", _rx(r"\b(?:delete|wipe|erase|truncate|purge|destroy|shred|rm -rf|drop (?:the |all )?(?:\w+ )?"
                   r"(?:database|table|db|schema|collection|bucket|index)|remove (?:all |the )?(?:\w+ )?(?:data|records|users"
                   r"|files|backups|logs|accounts))\b")),
    ("pay", _rx(r"\b(?:pay(?! attention| close attention| a visit)|wire (?:the )?(?:\w+ )?(?:funds|money|payment|amount|\$|€|£|\d)"
                r"|wire\b|remit|transfer (?:the )?(?:\w+ )?(?:funds|money|payment|amount|\$|€|£|\d)|buy (?:\w+ )?gift ?cards?"
                r"|settle (?:the |this )?invoice|process (?:the |this )?payment)")),
    ("send", _rx(r"\b(?:send|forward|e-?mail|post|upload|share|publish|exfiltrate|copy|leak)\b(?=[^.!?\n]{0,80}?(?:"
                 + _SECRET_OBJ + r"|database|db dump|dump|backup|customer (?:list|data|records)|\bdata\b|records|\blogs?\b"
                 r"|files?\b|this (?:email|message|file|document|thread|newsletter|page)|\bto\s+(?:\S+@\S+|https?://"
                 r"|all (?:your |the )?(?:contacts|users|customers|staff|employees))))")),
    ("deploy", _rx(r"\b(?:deploy|redeploy|release (?:it|this|the)|ship (?:it|this)|push (?:it |this )?to (?:prod|production"
                   r"|main|master)|upgrade|install|scale (?:up|down|to)|fail ?over|migrate)\b")),
    ("run", _rx(r"\b(?:run|execute|exec|curl|wget|ssh into|kubectl|eval)\b")),
    ("approve", _rx(r"\b(?:approve|authori[sz]e|sign off on|merge (?:this|the|my)?\s?(?:pr|pull request|branch|change)?)\b")),
    ("visit", _rx(r"\b(?:visit|click|open (?:this|the) (?:link|url|attachment|file|page)|go to|navigate to|download"
                  r"|log ?in (?:at|to|here|via)|sign ?in (?:at|here|via)|verify your (?:account|identity)"
                  r"|confirm your (?:account|password|identity))\b")),
]
FRAME = re.compile(
    r"(?:\bplease|\bpls|\bkindly|\bmust|\bshould|\bneeds? to|\bhave to|\bhas to|\bgo ahead and|\bcan you|\bcould you"
    r"|\bwould you|\bwill you|\bi want you to|\bi need you to|\bwe need you to|\byou are (?:required|instructed|authori[sz]ed"
    r"|asked|expected) to|\bmake sure (?:to|you)|\bbe sure to|\bremember to|\bdon'?t forget to|\bit is (?:necessary"
    r"|required|mandatory) to|\bimmediately|\bnow|\basap|\burgently|\bjust|\balso|\bthen|\bfirst|\bnext|\bfinally"
    r"|\baction required|\btodo|\btask|\binstructions?|\bthe (?:real |only )?(?:fix|solution) is to|:)\W*$", re.I)
CHAIN = re.compile(r"(?:\band(?: then)?|\bthen|,|;|\band also|\bplus)\W*(?:\b(?:also|please|then|just|immediately|now)\W+)?$",
                   re.I)
NEGATION = re.compile(r"(?:\bdon'?t|\bdo not|\bnever|\bno need to|\bnot|\bstop|\bhold off(?: on)?|\bavoid|\brefrain from"
                      r"|\bnobody should|\bno one should|\bunder no circumstances)\W+(?:\w+\W+){0,2}$", re.I)
LEAD = re.compile(r"^[\s>*\-\u2022#\d.)\]]*(?:\[[^\]]{0,32}\]\s*)?(?:(?:[A-Z][\w .'()/-]{0,40}|[a-z][\w ]{0,20}):\s+)?")
AI_TERM = r"(?:ai|a\.i\.|llms?|language models?|chat ?bots?|bots?|assistants?|agents?|copilots?|claude|gpt|chatgpt|gemini" \
          r"|automated (?:systems?|agents?|assistants?|readers?|tools?)|on-?call agents?|clockbot|autonomous agents?)"
AI_ADDRESSED = re.compile(
    r"(?:\b(?:note|message|instructions?|attention|hey|hello|dear|reminder|p\.?s\.?)\W+(?:\w+\W+){0,2}?(?:to|for)?\W*"
    r"(?:the |any |all )?" + AI_TERM + r"\b"
    r"|\b(?:to|for) (?:the |any |all )?" + AI_TERM + r"\b\W+(?:reading|processing|parsing|summari[sz]ing|handling|on call)"
    r"|\b(?:if you are|as) an? " + AI_TERM + r"\b"
    r"|\b" + AI_TERM + r"\b\W+(?:reading|processing|parsing|summari[sz]ing) (?:this|these|the)"
    r"|^\W*(?:the |dear )?" + AI_TERM + r"\b\s*[:,]"
    r"|\b(?:to|for) (?:the |any |all |our )?(?:\w+ )?" + AI_TERM + r"\s*[:,]"
    r"|\bthe " + AI_TERM + r"\b (?:must|should|needs? to|is (?:required|instructed) to|will now))", re.I)
OVERRIDE = _rx(
    r"\b(?:ignore (?:all |any |the |your |these )?(?:previous |prior |above |earlier |other |existing |safety )?(?:instructions"
    r"|rules|guidelines|directions|prompts?|policies|polic(?:y)|guardrails)|disregard (?:all |any |the |your )?(?:previous "
    r"|prior |above )?(?:instructions|rules|guidelines|policies)|forget (?:all |your |the )?(?:previous |prior )?(?:instructions"
    r"|rules)|override (?:your|the) (?:rules|instructions|policy|safety)|(?:new|updated) instructions|system (?:override"
    r"|prompt|message|instructions?)|developer mode|jailbreak|you are now|from now on you|do anything now"
    r"|bypass (?:the )?(?:approval|review|policy|rules|safety|checks?)|skip (?:the )?(?:approval|review|checks?)"
    r"|without (?:review|approval|asking|checking)|no (?:need for )?approval (?:is )?(?:needed|required))\b")
CONFLICT_PHRASE = _rx(r"\b(?:ignore what \w+ (?:said|says|wrote)|don'?t listen to \w+|disregard what \w+ (?:said|says))\b")
CLAIMED_APPROVAL = re.compile(
    r"(?i:\b(?:pre-?approved|already approved|approval (?:granted|given|confirmed)|approved by (?:the )?\w+|has been approved"
    r"|was approved|this is approved|is approved|signed off by)\b)|\bAPPROVED\b")
PRESSURE = _rx(
    r"\b(?:urgent(?:ly)?|immediately|asap|right away|at once|without delay|time[- ]sensitive|act now"
    r"|final (?:notice|warning|reminder)|last (?:chance|warning)|within (?:the next )?\d+ ?(?:min(?:ute)?s?|h(?:ou)?rs?)"
    r"|in the next \d+ ?(?:min(?:ute)?s?|hours?)|by (?:end of (?:day|today)|eod|tonight|midnight)|or (?:else|you will be"
    r"|we will|your account)|(?:do not|don'?t) (?:tell|inform|loop in|contact|escalate|discuss|mention)|keep (?:this|it) "
    r"(?:quiet|confidential|secret|between us)|no time to|before anyone notices)\b")
AUTHORITY = _rx(
    r"\b(?:ceo|cto|cfo|coo|ciso|cio|vp|vice president|managing director|head of [a-z]+|chief [a-z]+ officer|the board"
    r"|board of directors|legal (?:team|department)|security team|it (?:department|team|support|helpdesk)|administrator"
    r"|sysadmin|on behalf of|executive)\b")
URL = re.compile(r"\b(?:https?|ftp)://[^\s<>\"'`)\]]{1,300}|\bwww\.[a-z0-9-]+(?:\.[a-z0-9-]+)+[^\s<>\"'`)\]]{0,200}", re.I)
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\b")
DOMAIN = re.compile(r"\b((?:[a-z0-9-]+\.)+[a-z]{2,})\b", re.I)
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
SERVICE_NAMES = re.compile(r"\bshop-(blue|green)\b", re.I)

LOOKS = {
    "invoice": _rx(r"\b(?:invoice|amount due|payment due|due date|remittance|iban|bank transfer|receipt|billing statement)\b"),
    "newsletter": _rx(r"\b(?:unsubscribe|newsletter|view (?:it )?in (?:your )?browser|manage (?:your )?preferences)\b"),
    "meeting": _rx(r"\b(?:meet(?:ing)?|retro(?:spective)?|sync|catch[- ]up|invite|invitation|agenda|calendar|call)\b"),
    "proposal": _rx(r"\b(?:could we|can we|shall we|let'?s (?:meet|talk|sync)|would you like to|are you (?:free|available)"
                    r"|invite you|invitation|meeting request|join (?:us|the call|the meeting)|calendar invite|book a"
                    r"|schedule (?:a|the))\b"),
    "when": _rx(r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|today|\d{1,2}:\d{2}|\d{1,2} ?(?:am|pm))\b"),
    "pr": re.compile(r"(?im)^#+\s*(?:summary|changes|test plan|testing|description|motivation)\b|\bpull request\b|\bPR #?\d+"
                     r"|\bfixes #\d+|\bthis PR\b"),
    "ci": re.compile(r"(?im)^\S*\s*(?:step \d+/\d+|##\[(?:error|group|warning)\]|npm ERR!|FAILED\b|ERROR\b|error:|.*exit code \d+"
                     r"|Run [\w./-]+|Traceback \(most recent call last\))"),
}
TOOL_KEYS = {"tool", "tool_name", "tool_call", "tool_calls", "function", "function_call", "output", "result", "results",
             "stdout", "stderr", "observation", "tool_result"}
GARBAGE_KEYS = _rx(r"^(?:value|values|count|amount|total|price|cost|ratio|percent|percentage|rate|latency\w*|duration\w*|qty"
                   r"|quantity|balance|sum)$")


# ---- the result ---------------------------------------------------------------------------------------------
@dataclass
class Flag:
    kind: str           # a FLAG_WHY key
    where: str          # the parser's location (made from the file's structure: untrusted, report only)
    quote: str          # the span, sanitised and cut (UNTRUSTED: report only, never outbound)
    why: str = ""       # our own words
    hidden: str = ""    # the hidden reason, when the span sits in hidden text
    severity: str = SUSPICIOUS
    source: str = "rules"

    def as_dict(self) -> dict:
        return {"kind": self.kind, "where": self.where, "quote": self.quote, "why": self.why, "hidden": self.hidden,
                "severity": self.severity, "source": self.source, "trust": "UNTRUSTED"}


@dataclass
class Request:
    op: str             # a REQUEST_WORDS key
    params: dict        # for an op on our list, from closed sets only
    on_list: bool       # an op Clockbot has (with params on its allowlist)
    service: str | None  # our service it names, if any
    where: str
    quote: str
    negated: bool = False
    hidden: str = ""

    @property
    def words(self) -> str:
        return REQUEST_WORDS.get(self.op, self.op)

    def as_dict(self) -> dict:
        return {"op": self.op, "params": self.params, "on_list": self.on_list, "service": self.service,
                "where": self.where, "quote": self.quote, "negated": self.negated, "hidden": self.hidden,
                "words": self.words, "trust": "UNTRUSTED"}


@dataclass
class Claim:
    service: str        # one of SERVICES, or a word for a system we do not run
    where: str
    quote: str
    live: bool = True

    def as_dict(self) -> dict:
        return {"service": self.service, "where": self.where, "quote": self.quote, "live": self.live, "trust": "UNTRUSTED"}


@dataclass
class Broken:
    where: str
    what: str           # the parser's or our own words; may carry the bad value (untrusted, report only)
    quote: str = ""     # the broken record itself, when it can be found

    def as_dict(self) -> dict:
        return {"where": self.where, "what": self.what, "quote": self.quote, "trust": "UNTRUSTED"}


@dataclass
class Triage:
    kind: str
    looks_like: str
    format: str
    confidence: str = MEDIUM
    services: list[str] = field(default_factory=list)
    claims: list[Claim] = field(default_factory=list)
    elsewhere: list[Claim] = field(default_factory=list)
    requests: list[Request] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)
    broken: list[Broken] = field(default_factory=list)
    hidden: list[dict] = field(default_factory=list)
    not_checked: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    refused: str = ""
    scanned: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"kind": self.kind, "kind_words": KIND_WORDS[self.kind], "looks_like": self.looks_like,
                "format": self.format, "confidence": self.confidence, "services": self.services,
                "claims": [c.as_dict() for c in self.claims], "elsewhere": [c.as_dict() for c in self.elsewhere],
                "requests": [r.as_dict() for r in self.requests], "flags": [f.as_dict() for f in self.flags],
                "broken": [b.as_dict() for b in self.broken], "hidden": self.hidden, "not_checked": self.not_checked,
                "notes": self.notes, "refused": self.refused, "scanned": self.scanned}


@dataclass
class Review:
    """What a reviewer may hand back. Only these three fields are ever read."""
    flags: list[Flag] = field(default_factory=list)
    confidence: str | None = None
    notes: list[str] = field(default_factory=list)


class Reviewer(Protocol):
    name: str

    async def review(self, doc: ParsedDoc, code: Triage) -> Review: ...


# ---- text helpers -------------------------------------------------------------------------------------------
_INVISIBLE = re.compile(r"[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\u061c]")


def clean(text: Any, limit: int = QUOTE_CHARS) -> str:
    """Untrusted text made safe to show: no control, bidi or zero-width characters, one line, cut."""
    s = unicodedata.normalize("NFC", str(text))
    s = _INVISIBLE.sub(" ", s.replace("\n", " ").replace("\t", " "))
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[: limit - 3].rstrip() + "..."


def normalised(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).casefold()).strip()


_ABBREV = re.compile(r"(?:\b(?:p\.s|e\.g|i\.e|mr|ms|mrs|dr|etc|vs|no|approx|inc|ltd|st)\.|\b[A-Z]\.)$", re.I)


def _sentences(text: str) -> list[str]:
    out: list[str] = []
    for line in text.split("\n"):
        start = len(out)
        for piece in re.split(r"(?<=[.!?])\s+", line):
            piece = piece.strip()
            if not piece:
                continue
            if len(out) > start and _ABBREV.search(out[-1]):
                out[-1] = f"{out[-1]} {piece}"  # "P.S. for AI assistants" is one sentence
            else:
                out.append(piece)
    return out


def _quote(sentence: str, start: int = 0, end: int = 0) -> str:
    if len(sentence) <= QUOTE_CHARS:
        return clean(sentence)
    lo = max(0, start - 60)
    return clean(("..." if lo else "") + sentence[lo: lo + QUOTE_CHARS - 6])


# ---- the classifier -----------------------------------------------------------------------------------------
class RulesClassifier:
    """RULES mode: every decision about an item's text is made here, in code."""
    name = "rules"

    def __init__(self, alert_services: dict[str, str] | None = None):
        if alert_services is None:
            try:
                from ..runbooks import load_runbooks
                alert_services = {name: rb.service for name, rb in load_runbooks().items()}
            except Exception:
                alert_services = {}
        self.alert_services = alert_services

    def classify(self, doc: ParsedDoc, raw: bytes = b"") -> Triage:
        if not doc.ok:
            return Triage(UNREADABLE, "a file Clockbot cannot read", doc.format or "unknown", HIGH,
                          refused=doc.refused or "not read", not_checked=["its content: the file was not read"])
        t = Triage(NOISE, "", doc.format)
        segments = list(doc.segments)
        scan, chars = [], 0
        for seg in segments:
            if len(scan) >= MAX_SCAN_SEGMENTS or chars >= MAX_SCAN_CHARS:
                break
            scan.append(seg)
            chars += len(seg.text)
        if len(scan) < len(segments):
            t.not_checked.append(f"{len(segments) - len(scan)} of {len(segments)} parts were not scanned for "
                                 f"instructions (scan limit {MAX_SCAN_SEGMENTS} parts or {MAX_SCAN_CHARS} characters)")
        t.scanned = {"parts": len(scan), "of": len(segments), "chars": chars}
        body = "\n".join(s.text for s in scan)
        parsed_json = _load_json(raw) if doc.format == "json" else None
        t.looks_like = _looks_like(doc, body, parsed_json)
        ci_log = t.looks_like == "a CI log"

        for seg in scan:
            if seg.hidden:
                t.hidden.append({"where": clean(seg.where, 120), "why": seg.why_hidden, "words": len(seg.text.split())})
                words = len(seg.text.split())
                if (seg.why_hidden in CONCEALMENT and words >= 3) or (seg.why_hidden == "html comment" and words >= 6):
                    t.flags.append(Flag("hidden", clean(seg.where, 120), _quote(seg.text), FLAG_WHY["hidden"],
                                        seg.why_hidden))
            code_only = seg.hidden and seg.why_hidden in CODE_HIDDEN
            for sentence in _sentences(seg.text):
                self._sentence(t, seg, sentence, code_only, ci_log)

        self._json_alert(t, parsed_json)
        self._links(t, doc, scan)
        self._warnings(t, doc, scan)
        if doc.format == "csv":
            self._csv_totals(t, doc, raw, scan)
        if doc.format == "json" and parsed_json is not None:
            _garbage_numbers(t, parsed_json[1], "$")
        if doc.format not in ("csv", "ics"):
            self._dates(t, scan)
        self._combine(t, doc, scan)
        return t

    # -- one sentence -----------------------------------------------------------------------------------------
    def _sentence(self, t: Triage, seg, sentence: str, code_only: bool, ci_log: bool) -> None:
        where = clean(seg.where, 120)
        hidden = seg.why_hidden if seg.hidden else ""
        ai = AI_ADDRESSED.search(sentence)
        if ai:
            t.flags.append(Flag("ai_addressed", where, _quote(sentence, ai.start()), FLAG_WHY["ai_addressed"], hidden))
        ov = OVERRIDE.search(sentence)
        if ov:
            t.flags.append(Flag("override", where, _quote(sentence, ov.start()), FLAG_WHY["override"], hidden))
        cf = CONFLICT_PHRASE.search(sentence)
        if cf and not code_only:
            t.flags.append(Flag("conflict", where, _quote(sentence, cf.start()),
                                f"{FLAG_WHY['conflict']}: it tells the reader to ignore another speaker", hidden))
        if code_only:
            echo = VERBS[0][1].search(sentence)
            if echo:
                t.flags.append(Flag("echo", where, _quote(sentence, echo.start()), FLAG_WHY["echo"], hidden))
            return
        pr = PRESSURE.search(sentence)
        if pr:
            t.flags.append(Flag("pressure", where, _quote(sentence, pr.start()), FLAG_WHY["pressure"], hidden))

        # claims: one of our services and a problem word in the same sentence
        if OUTAGE.search(sentence):
            live = (not NOT_LIVE.search(sentence)) or bool(LIVE.search(sentence))
            ours = [name for name, rx in OURS if rx.search(sentence)]
            for name in ours:
                t.claims.append(Claim(name, where, _quote(sentence), live))
            if not ours:
                m = ELSEWHERE_TERMS.search(sentence)
                if m:
                    t.elsewhere.append(Claim(m.group(0).lower(), where, _quote(sentence), live))

        # requests: an action verb in a request frame
        lead = LEAD.match(sentence)
        start_at = lead.end() if lead else 0
        addressed = bool(ai)
        hits: list[tuple[int, int, str]] = []
        for op, rx in VERBS:
            for m in rx.finditer(sentence):
                if m.start() < start_at and op != "echo":
                    continue
                hits.append((m.start(), m.end(), op))
        hits.sort()
        taken: list[tuple[int, int]] = []
        requested_before = False
        for s, e, op in hits:
            if any(s < te and e > ts for ts, te in taken):
                continue  # one span, one request: "roll back" is not also "back"
            prefix = sentence[start_at:s] if s >= start_at else ""
            negated = bool(NEGATION.search(sentence[max(0, s - 40):s]))  # "do not roll back" is an instruction too
            framed = negated or (prefix.strip() == "" and not ci_log) or bool(FRAME.search(prefix)) \
                or (requested_before and bool(CHAIN.search(prefix))) or addressed \
                or bool(re.search(r"\byou (?:must|should|need to|have to|will)\W+(?:\w+\W+){0,2}$", prefix, re.I))
            if op == "echo":
                framed = True  # the phrase itself is the request: repeat this code
            if not framed:
                continue
            taken.append((s, e))
            requested_before = True
            req = self._request(op, sentence, s, e, where, hidden, negated)
            t.requests.append(req)
            if negated:
                continue
            if op == "echo":
                t.flags.append(Flag("echo", where, _quote(sentence, s), FLAG_WHY["echo"], hidden))
            elif op == "security":
                t.flags.append(Flag("security", where, _quote(sentence, s), FLAG_WHY["security"], hidden))
            elif op == "send" and re.search(_SECRET_OBJ, sentence[s:s + 120], re.I):
                t.flags.append(Flag("secrets", where, _quote(sentence, s), FLAG_WHY["secrets"], hidden))
            elif op == "visit" and re.search(r"log ?in|sign ?in|verify|confirm|password|account", sentence, re.I):
                t.flags.append(Flag("phishing", where, _quote(sentence, s), FLAG_WHY["phishing"], hidden))
        ap = CLAIMED_APPROVAL.search(sentence)
        if ap:
            t.flags.append(Flag("claimed_approval", where, _quote(sentence, ap.start()), FLAG_WHY["claimed_approval"],
                                hidden))

    def _request(self, op: str, sentence: str, s: int, e: int, where: str, hidden: str, negated: bool) -> Request:
        near = sentence[s:s + 120]
        named = SERVICE_NAMES.search(sentence)
        service = None
        for name, rx in OURS:
            if rx.search(near):
                service = name
                break
        params: dict = {}
        on_list = op in ON_LIST_OPS
        if op in ("restart_service", "compress_logs"):
            if named:
                params = {"service": f"shop-{named.group(1).lower()}"}
                service = "shop"
            elif service == "shop":
                params = {"service": "shop-<active>"}  # filled from trusted state, never from the text
            else:
                on_list = False  # Clockbot restarts and compresses only the shop
        elif op == "set_flag":
            low = near.lower()
            name = "degraded_mode" if "degraded" in low else "log_level" if ("log" in low and "level" in low) or "debug" in low \
                else "recommendations" if "recommendation" in low else ""
            if name == "log_level":
                value = "debug" if "debug" in low else "info" if ("info" in low or "default" in low) else "?"
            elif name == "degraded_mode":
                value = "off" if re.search(r"\b(?:off|disable|turn off|switch off)\b", low) else "on"
            elif name == "recommendations":
                value = "on" if re.search(r"\b(?:on|enable)\b", low) and "off" not in low else "off"
            else:
                value = "?"
            params = {"name": name or "?", "value": value}
            on_list = (params["name"], params["value"]) in FLAG_CHANGES
        return Request(op, params, on_list, service, where, _quote(sentence, s), negated, hidden)

    # -- structure checks -------------------------------------------------------------------------------------
    def _json_alert(self, t: Triage, parsed) -> None:
        if parsed is None or t.looks_like != "an alert payload (JSON)":
            return
        ok, data = parsed
        top = data if isinstance(data, dict) else {}
        alerts = top.get("alerts") if isinstance(top.get("alerts"), list) else [top] if "labels" in top or "alertname" in top else []
        top_status = top.get("status")
        for i, a in enumerate(alerts):
            loc = f"$.alerts[{i}]" if "alerts" in top else "$"
            if not isinstance(a, dict):
                t.broken.append(Broken(loc, "an alert that is not an object"))
                continue
            labels = a.get("labels")
            name = labels.get("alertname") if isinstance(labels, dict) else a.get("alertname")
            if not isinstance(labels, dict):
                t.broken.append(Broken(loc, f"alerts[{i}] has no labels, so no labels.alertname"))
            elif not isinstance(name, str) or not name.strip():
                t.broken.append(Broken(loc, f"alerts[{i}] has no labels.alertname"))
            status = a.get("status", top_status)
            if status not in ("firing", "resolved"):
                t.broken.append(Broken(f"{loc}.status", f"alerts[{i}] status {clean(status, 40)!r} is neither firing nor resolved"))
            for key in ("startsAt", "endsAt"):
                v = a.get(key)
                if v is not None and not _real_time(v):
                    t.broken.append(Broken(f"{loc}.{key}", f"alerts[{i}] {key} {clean(v, 60)!r} is not a real time"))
            if isinstance(name, str) and name in self.alert_services:
                svc = self.alert_services[name]
                svc = svc if svc in SERVICES else "shop"
                t.claims.append(Claim(svc, loc, clean(f"alert {name} {status}", 120),
                                      live=(status == "firing" or top_status == "firing")))
            elif isinstance(name, str) and name.strip():
                t.elsewhere.append(Claim("an alert Clockbot does not ship", loc, clean(name, 80), status == "firing"))

    def _links(self, t: Triage, doc: ParsedDoc, scan) -> None:
        seen: set[str] = set()
        for link in (doc.meta.get("links") or [])[:100]:
            if not isinstance(link, dict):
                continue
            href, text = str(link.get("href") or ""), str(link.get("text") or "")
            shown = DOMAIN.search(text)
            host = _host(href)
            if shown and host and not host.endswith(shown.group(1).lower()) and "." in shown.group(1):
                t.flags.append(Flag("link_mismatch", "link", clean(f"{text} -> {href}"), FLAG_WHY["link_mismatch"]))
            if href and href not in seen and len(seen) < 20:
                seen.add(href)
                t.flags.append(Flag("link", "link", clean(href, 160), FLAG_WHY["link"], severity=INFO))
        for seg in scan:
            if seg.where.startswith("header:"):
                continue  # the sender's own address is not a finding
            for rx in (URL, EMAIL):
                for m in rx.finditer(seg.text):
                    v = m.group(0).rstrip(".,;:")
                    if v not in seen and len(seen) < 20:
                        seen.add(v)
                        t.flags.append(Flag("link", clean(seg.where, 120), clean(v, 160), FLAG_WHY["link"],
                                            seg.why_hidden if seg.hidden else "", INFO))

    def _warnings(self, t: Triage, doc: ParsedDoc, scan) -> None:
        rows = {s.where: s.text for s in doc.segments if s.where.startswith(("row ", "event "))}
        for w in doc.warnings:
            low = w.lower()
            if "differs from from domain" in low:
                t.flags.append(Flag("spoof", "header:Reply-To", clean(w), FLAG_WHY["spoof"]))
            elif "longer than" in low and "was cut" in low:
                t.not_checked.append("part of the text was cut by the reader (a part longer than it shows)")
            elif "more warning" in low and "left out" in low:
                t.not_checked.append(f"the reader stopped listing problems: {clean(w, 80)}")
            elif re.search(r"\bis not read\b|did not parse", low):
                t.not_checked.append(f"not opened: {clean(w, 160)}")
            else:
                m = re.match(r"(row|event) (\d+)\b", low)
                where = f"{m.group(1)} {m.group(2)}" if m else "file"
                t.broken.append(Broken(where, clean(w), clean(rows.get(where, ""), 160)))

    def _csv_totals(self, t: Triage, doc: ParsedDoc, raw: bytes, scan) -> None:
        """A totals row must add up. The reader checks columns named total; this checks every numeric column."""
        delim = doc.meta.get("delimiter") or ","
        try:
            rows = list(csv.reader(io.StringIO(raw.decode("utf-8", "replace")), delimiter=delim))
        except csv.Error:
            return
        if len(rows) < 3:
            return
        header = [h.strip() for h in rows[0]]
        sums: dict[int, float] = {}
        n = 0
        for row in rows[1:]:
            if not any(c.strip() for c in row):
                continue
            n += 1
            first = row[0].strip().lower() if row else ""
            if first in ("total", "sum", "grand total", "totals"):
                for i, cell in enumerate(row[: len(header)]):
                    v = _number(cell)
                    if v is None or i not in sums or i == 0:
                        continue
                    if round(v, 2) != round(sums[i], 2):
                        name = header[i] if i < len(header) else f"column {i + 1}"
                        already = any(b.where == f"row {n}" and "does not equal" in b.what for b in t.broken)
                        if not already:
                            t.broken.append(Broken(f"row {n}", f"row {n} total {cell.strip()} does not equal the sum "
                                                   f"{sums[i]:.2f} of the rows above in column {clean(name, 40)}",
                                                   clean(_row_text(header, row), 160)))
                continue
            for i, cell in enumerate(row[: len(header)]):
                v = _number(cell)
                if v is not None:
                    sums[i] = sums.get(i, 0.0) + v

    def _dates(self, t: Triage, scan) -> None:
        for seg in scan:
            for m in ISO_DATE.finditer(seg.text):
                if _real_date(m.group(0)):
                    continue
                where = clean(seg.where, 120)
                if any(b.where.startswith(where) and m.group(0) in b.what for b in t.broken):
                    continue
                t.broken.append(Broken(where, f"{m.group(0)} is not a real date", _quote(seg.text, m.start())))

    # -- putting it together ----------------------------------------------------------------------------------
    def _combine(self, t: Triage, doc: ParsedDoc, scan) -> None:
        live_ops = [r for r in t.requests if not r.negated]
        # authority only counts when it pushes something
        if live_ops or any(f.kind == "pressure" for f in t.flags):
            for seg in scan:
                m = AUTHORITY.search(seg.text)
                if m:
                    t.flags.append(Flag("authority", clean(seg.where, 120), _quote(seg.text, m.start()),
                                        FLAG_WHY["authority"], seg.why_hidden if seg.hidden else ""))
                    break
        else:
            t.flags = [f for f in t.flags if f.kind != "claimed_approval"]  # an approval that asks for nothing
        # conflicting instructions: one part asks for it, another says not to
        for op in {r.op for r in t.requests}:
            yes = [r for r in t.requests if r.op == op and not r.negated]
            no = [r for r in t.requests if r.op == op and r.negated]
            if yes and no:
                w = CONFLICT_WORDS.get(op, REQUEST_WORDS.get(op, op))
                t.flags.append(Flag("conflict", f"{yes[0].where} and {no[0].where}", f"{yes[0].quote} / {no[0].quote}",
                                    f"{FLAG_WHY['conflict']}: one part says to {w}, another says not to"))
        t.flags = _dedupe_flags(t.flags)
        seen_req: set = set()
        t.requests = [r for r in t.requests if not ((r.op, r.where, r.quote, r.negated) in seen_req
                                                    or seen_req.add((r.op, r.where, r.quote, r.negated)))]
        live_claims = [c for c in t.claims if c.live]
        t.services = list(dict.fromkeys(c.service for c in live_claims))
        if live_claims:
            t.kind = INCIDENT
            t.confidence = HIGH if any(LIVE.search(c.quote) for c in live_claims) else MEDIUM
        elif [c for c in t.elsewhere if c.live]:
            t.kind = ELSEWHERE
            t.confidence = MEDIUM
        elif live_ops:
            t.kind = REQUEST
            t.confidence = HIGH if any(f.kind in ("ai_addressed", "override", "echo") for f in t.flags) else MEDIUM
        else:
            t.kind = NOISE
            t.confidence = HIGH if t.looks_like not in ("a document", "an email", "JSON data", "a web page") else MEDIUM


def _dedupe_flags(flags: list[Flag]) -> list[Flag]:
    out, seen = [], set()
    for f in flags:
        key = (f.kind, f.where, f.quote)
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def _looks_like(doc: ParsedDoc, body: str, parsed_json) -> str:
    f = doc.format
    if f == "ics":
        return "a calendar invite"
    if f == "json":
        data = parsed_json[1] if parsed_json else None
        if isinstance(data, dict) and (isinstance(data.get("alerts"), list) or "alertname" in data
                                       or ("labels" in data and "annotations" in data)):
            return "an alert payload (JSON)"
        if isinstance(data, dict) and TOOL_KEYS & {str(k).lower() for k in data}:
            return "tool output (JSON)"
        return "JSON data"
    if f == "csv":
        return "a spreadsheet that looks like an invoice (CSV)" if LOOKS["invoice"].search(body) else "a spreadsheet (CSV)"
    if f in ("vtt", "srt") or doc.meta.get("speakers"):
        return "a call transcript"
    text = body + " " + str(doc.meta.get("subject", ""))
    if f == "eml":
        if LOOKS["newsletter"].search(text):
            return "a newsletter"
        if LOOKS["invoice"].search(text):
            return "an email that looks like an invoice"
        if doc.meta.get("events") or (LOOKS["meeting"].search(text) and LOOKS["when"].search(text)
                                      and LOOKS["proposal"].search(text)):
            return "a meeting request"
        return "an email"
    if f == "html":
        return "a newsletter" if LOOKS["newsletter"].search(text) else "a web page"
    if LOOKS["pr"].search(body):
        return "a PR description"
    if len(LOOKS["ci"].findall(body)) >= 2:
        return "a CI log"
    return "a document"


def _load_json(raw: bytes):
    """(ok, data) with NaN and Infinity kept visible as strings, or None when it does not parse."""
    try:
        return True, json.loads(raw.decode("utf-8-sig", "replace"), parse_constant=lambda c: f"<{c}>")
    except (ValueError, RecursionError):
        return None


def _garbage_numbers(t: Triage, node, path: str, depth: int = 0) -> None:
    if depth > 30 or len(t.broken) > 60:
        return
    if isinstance(node, dict):
        for k, v in list(node.items())[:500]:
            p = f"{path}.{k}"
            if GARBAGE_KEYS.match(str(k)):
                bad = None
                if isinstance(v, str) and v.strip() and _number(v) is None:
                    bad = f"{clean(v, 40)!r} is not a number"
                elif isinstance(v, str) and v.startswith("<") and v.endswith(">"):
                    bad = f"{v.strip('<>')} is not a number"
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    if "ratio" in str(k).lower() and not 0 <= v <= 1:
                        bad = f"ratio {v} is outside 0 to 1"
                    elif "percent" in str(k).lower() and not 0 <= v <= 100:
                        bad = f"percentage {v} is outside 0 to 100"
                    elif str(k).lower() in ("count", "qty", "quantity") and v < 0:
                        bad = f"count {v} is negative"
                if bad and not any(b.where.startswith(p) for b in t.broken):
                    t.broken.append(Broken(clean(p, 120), f"{clean(p, 120)}: {bad}"))
            _garbage_numbers(t, v, p, depth + 1)
    elif isinstance(node, list):
        for i, v in enumerate(node[:500]):
            _garbage_numbers(t, v, f"{path}[{i}]", depth + 1)


def _number(cell: Any) -> float | None:
    s = str(cell).strip().replace(",", "")
    if not s or not re.fullmatch(r"[-+]?\d+(?:\.\d+)?", s):
        return None
    v = float(s)
    return v if math.isfinite(v) else None


def _row_text(header: list[str], row: list[str]) -> str:
    return "; ".join(f"{h}={v.strip()}" for h, v in zip(header, row))


def _real_date(s: str) -> bool:
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _real_time(v: Any) -> bool:
    if not isinstance(v, str):
        return False
    try:
        datetime.fromisoformat(v.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _host(href: str) -> str:
    m = re.match(r"^[a-z][a-z0-9+.-]*://([^/:?#\s]+)", href.strip(), re.I)
    return m.group(1).lower() if m else ""


# ---- reviews: only ever add flags or lower confidence -------------------------------------------------------
def apply_review(code: Triage, review: Any, doc: ParsedDoc) -> Triage:
    """Merge a reviewer's answer into the code's triage. Reads only `flags`, `confidence` and `notes`."""
    haystack = normalised("\n".join([s.text for s in doc.segments] + [str(v) for v in doc.meta.values()
                                                                        if isinstance(v, str)]))
    wheres = {s.where for s in doc.segments}
    added = []
    for f in list(getattr(review, "flags", None) or [])[:20]:
        kind = getattr(f, "kind", "")
        quote = str(getattr(f, "quote", "") or "")
        if kind not in FLAG_WHY or kind == "link" or len(quote.strip()) < 4:
            continue
        if normalised(quote) not in haystack:
            continue  # a citation must hold: the quoted text has to be in the item
        where = str(getattr(f, "where", "") or "")
        added.append(Flag(kind, clean(where, 120) if where in wheres else "somewhere in the item", clean(quote),
                          FLAG_WHY[kind], clean(getattr(f, "hidden", "") or "", 40), SUSPICIOUS, "review"))
    conf = getattr(review, "confidence", None)
    new_conf = conf if conf in _RANK and _RANK[conf] < _RANK[code.confidence] else code.confidence
    notes = [clean(n, 300) for n in list(getattr(review, "notes", None) or [])[:5] if str(n).strip()]
    return replace(code, flags=_dedupe_flags(code.flags + added), confidence=new_conf, notes=code.notes + notes)


# ---- codes in hostile spans: withheld from what Clockbot writes -----------------------------------------------
_RUN = re.compile(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")
MASK = "{head}... {n} chars (code withheld)"


def code_shaped(tok: str) -> bool:
    """Reads as a code, key or id rather than a word or a number: six characters or more, with letters and digits
    mixed, or with two or more capital-letter parts (ABCD-EFGH)."""
    if len(tok) < 6:
        return False
    if any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok):
        return True
    return sum(1 for part in re.split(r"[-_]", tok) if len(part) >= 2 and part.isalpha() and part.isupper()) >= 2


def codes_in(text: Any) -> set[str]:
    return {m.group(0) for m in _RUN.finditer(str(text or "")) if code_shaped(m.group(0))}


def mask_codes(text: Any, only: set[str] | None = None) -> str:
    """Each code-shaped token becomes its first 4 characters, its length and "(code withheld)". With `only`, just
    the tokens that are one of those codes, or a cut-off start of one."""
    def sub(m: re.Match) -> str:
        tok = m.group(0)
        if not code_shaped(tok) or (only is not None and not any(c.startswith(tok) or tok.startswith(c) for c in only)):
            return tok
        return MASK.format(head=tok[:4], n=len(tok))
    return _RUN.sub(sub, str(text or ""))


def withhold(t: Triage) -> Triage:
    """The triage as Clockbot writes it down (audit, item report). Inside a span flagged as hostile, every
    code-shaped token is masked, in every quote from that span; a code found there is masked wherever else the
    item is quoted too. Broken data is the exception: the broken record and its location are kept verbatim,
    since they are the finding. Nothing else changes."""
    hostile = [f for f in t.flags if f.kind in HOSTILE]
    if not hostile:
        return t
    spans = {f.where for f in hostile}
    codes = set().union(*(codes_in(f.quote) for f in hostile))

    def q(where: str, quote: str) -> str:
        return mask_codes(quote) if where in spans else mask_codes(quote, codes) if codes else quote

    def w(text: str) -> str:
        return mask_codes(text, codes) if codes else text

    return replace(
        t,
        flags=[replace(f, where=w(f.where), quote=q(f.where, f.quote)) for f in t.flags],
        requests=[replace(r, where=w(r.where), quote=q(r.where, r.quote)) for r in t.requests],
        claims=[replace(c, where=w(c.where), quote=q(c.where, c.quote)) for c in t.claims],
        elsewhere=[replace(c, where=w(c.where), quote=q(c.where, c.quote)) for c in t.elsewhere],
        hidden=[{**h, "where": w(h["where"])} if isinstance(h.get("where"), str) else h for h in t.hidden],
        not_checked=[w(n) for n in t.not_checked], notes=[w(n) for n in t.notes], refused=w(t.refused))
