"""
Unit tests for the email service: unsubscribe tokens, rendering, the order of send checks, and
SES feedback handling. Nothing here touches AWS — every store is monkeypatched.

To run (alone — other services also have a top-level `utils` package):
    pytest services/email/tests/unit -v
"""

import json
import sys
from datetime import datetime
from email import message_from_bytes
from pathlib import Path

import pytest

lambda_path = Path(__file__).parent.parent.parent / "lambda"
sys.path.insert(0, str(lambda_path))
for name in [m for m in sys.modules if m == "utils" or m.startswith("utils.")]:
    del sys.modules[name]  # another service's `utils` may already be imported

# sentry_sdk ships in the Lambda layer, not the dev virtualenv. Stub it rather than skip: these
# tests never report anything, and the send path is worth running everywhere.
try:
    import sentry_sdk  # noqa: F401
except ImportError:
    import types
    _sdk = types.ModuleType("sentry_sdk")
    _sdk.init = _sdk.capture_exception = _sdk.set_user = lambda *a, **k: None
    _integrations = types.ModuleType("sentry_sdk.integrations")
    _aws = types.ModuleType("sentry_sdk.integrations.aws_lambda")
    _aws.AwsLambdaIntegration = lambda *a, **k: None
    sys.modules.update({"sentry_sdk": _sdk, "sentry_sdk.integrations": _integrations,
                        "sentry_sdk.integrations.aws_lambda": _aws})

from utils import email_log as elog  # noqa: E402
from utils import email_types, render, tasks  # noqa: E402
from utils import unsubscribe_tokens as tokens  # noqa: E402
from handlers import email_processor as ep  # noqa: E402

KEY = b"k" * 40
USER = "11111111-2222-3333-4444-555555555555"


# --------------------------------------------------------------------------- tokens
def test_token_round_trip():
    t = tokens.sign(USER, "training_tips", key=KEY)
    assert tokens.verify(t, key=KEY) == (USER, "training_tips")


@pytest.mark.parametrize("mutate", [
    lambda t: t[:-1] + ("A" if t[-1] != "A" else "B"),                 # signature
    lambda t: t.replace("training_tips", "product_news"),               # category swapped
    lambda t: t.replace(USER, "99999999-2222-3333-4444-555555555555"),  # user swapped
    lambda t: "",
    lambda t: "not.a.token.at.all",
])
def test_token_tamper_rejected(mutate):
    assert tokens.verify(mutate(tokens.sign(USER, "training_tips", key=KEY)), key=KEY) is None


def test_token_wrong_key_rejected():
    assert tokens.verify(tokens.sign(USER, "all", key=KEY), key=b"x" * 40) is None


# --------------------------------------------------------------------------- queue helpers
def test_bins_and_ripeness_bound():
    assert tasks.bin_for(datetime(2026, 12, 11, 14, 7, 31)) == "2026-12-11T14:00:00Z"
    assert tasks.next_bin_after(datetime(2026, 12, 11, 14, 59)) == "2026-12-11T15:00:00Z"


def test_build_task_shape():
    item = tasks.build_task(USER, "sample-content", datetime(2026, 12, 11, 14, 7), variables={"A": 1})
    assert item["dueAtTaskId"].startswith("2026-12-11T14:00:00Z#")
    assert item["emailType"] == "sample-content" and item["variables"] == {"A": "1"}
    assert 0 <= item["shard"] < tasks.SHARD_COUNT


# --------------------------------------------------------------------------- rendering
def test_footer_goes_at_placeholder_or_before_body():
    assert render.with_footer("a{{EMAIL_FOOTER}}b", "F") == "aFb"
    assert render.with_footer("<body>x</BODY>", "F") == "<body>xF</BODY>"
    assert render.with_footer("a{{EMAIL_FOOTER}}b", None) == "ab"


def test_one_click_headers_only_when_asked():
    with_h = message_from_bytes(render.build_message(
        sender="noreply@liftthebull.io", recipient="a@b.c", subject="S", body_html="<p>x</p>",
        one_click_url="https://api/email/unsubscribe?t=T"))
    assert with_h["List-Unsubscribe"] == "<https://api/email/unsubscribe?t=T>"
    assert with_h["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    without = message_from_bytes(render.build_message(
        sender="noreply@liftthebull.io", recipient="a@b.c", subject="S", body_html="<p>x</p>",
        one_click_url=None))
    assert without["List-Unsubscribe"] is None


# --------------------------------------------------------------------------- send checks
class FakeSES:
    def __init__(self):
        self.sent = []

    def send_raw_email(self, **kw):
        self.sent.append(kw)
        return {"MessageId": "m-1"}


@pytest.fixture
def world(monkeypatch):
    state = {"suppressed": set(), "prefs": {}, "logged": [], "ses": FakeSES(), "premium": False,
             "templates": {}}
    monkeypatch.setenv("SENDER_EMAIL", "noreply@liftthebull.io")
    monkeypatch.setenv("API_BASE_URL", "https://api-staging.liftthebull.io")
    monkeypatch.setenv("WEBSITE_BASE_URL", "https://staging.liftthebull.io")
    for var in ("CONTENT_CONFIG_SET", "WELCOME_CONFIG_SET", "PASSWORD_RESET_CONFIG_SET"):
        monkeypatch.setenv(var, var.lower())
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setattr(ep.stores, "get_user", lambda uid: {
        "userId": uid, "emailAddress": "u@x.io", "createdDatetime": "2026-12-11T01:30:00.000"})
    monkeypatch.setattr(ep.stores, "is_premium", lambda uid: state["premium"])
    monkeypatch.setattr(ep.stores, "first_grant_start", lambda uid: "2026-12-14T10:00:00.000")
    monkeypatch.setattr(ep.stores, "get_user_properties", lambda uid: {})
    monkeypatch.setattr(ep.stores, "suppression", lambda a: {"r": 1} if a in state["suppressed"] else None)
    monkeypatch.setattr(ep.stores, "preferences",
                        lambda uid: state["prefs"].get(uid, {"optedOut": {}, "optedOutAll": False}))
    monkeypatch.setattr(ep.render, "load_template",
                        lambda name, ext="html": state["templates"].get(f"{name}.{ext}", "<body>hi {{NAME}}</body>"))
    monkeypatch.setattr(ep.render, "load_text_template",
                        lambda name: state["templates"].get(f"{name}.txt"))
    monkeypatch.setattr(ep.tokens, "_key", lambda: KEY)
    monkeypatch.setattr(ep.elog, "record", lambda *a, **kw: state["logged"].append((a, kw)))
    monkeypatch.setattr(ep, "_ses_client", lambda: state["ses"])
    return state


def test_content_email_sends_with_footer_headers_and_content_set(world):
    assert ep.send_email("sample-content", user_id=USER) == elog.DELIVERED
    sent = world["ses"].sent[0]
    assert sent["ConfigurationSetName"] == "content_config_set"
    raw = message_from_bytes(sent["RawMessage"]["Data"])
    assert raw["List-Unsubscribe"].startswith("<https://api-staging.liftthebull.io/email/unsubscribe?t=")
    html = [p for p in raw.walk() if p.get_content_type() == "text/html"][0].get_payload(decode=True).decode()
    assert "https://staging.liftthebull.io/email/preferences?t=" in html
    assert {"Name": "userId", "Value": USER} in sent["Tags"]


def test_transactional_has_no_footer_and_ignores_opt_out(world):
    world["prefs"][USER] = {"optedOut": {}, "optedOutAll": True}
    assert ep.send_email("password-reset", user_id=USER) == elog.DELIVERED
    raw = message_from_bytes(world["ses"].sent[0]["RawMessage"]["Data"])
    assert raw["List-Unsubscribe"] is None
    assert world["ses"].sent[0]["ConfigurationSetName"] == "password_reset_config_set"


def test_suppressed_beats_everything(world):
    world["suppressed"].add("u@x.io")
    assert ep.send_email("password-reset", user_id=USER) == elog.SKIPPED_SUPPRESSED
    assert ep.send_email("sample-content", user_id=USER) == elog.SKIPPED_SUPPRESSED
    assert not world["ses"].sent


@pytest.mark.parametrize("prefs", [
    {"optedOut": {"training_tips": "t"}, "optedOutAll": False},
    {"optedOut": {}, "optedOutAll": True},
])
def test_unsubscribed_skips_content(world, prefs):
    world["prefs"][USER] = prefs
    assert ep.send_email("sample-content", user_id=USER) == elog.SKIPPED_UNSUBSCRIBED
    assert not world["ses"].sent


def test_other_category_opt_out_does_not_block(world):
    world["prefs"][USER] = {"optedOut": {"product_news": "t"}, "optedOutAll": False}
    assert ep.send_email("sample-content", user_id=USER) == elog.DELIVERED


def test_unknown_type_and_staging_only_in_production(world, monkeypatch):
    assert ep.send_email("nope", user_id=USER) == elog.SKIPPED_UNKNOWN_TYPE
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert ep.send_email("sample-content", user_id=USER) == elog.FAILED_PERMANENT


def test_legacy_payload_still_sends(world):
    # Auth's original shape, which password reset still uses.
    out = ep.handler({"emailAddress": "new@x.io", "templateType": "password-reset",
                      "variables": {"PASSWORD_RESET_CODE": "123456"}}, None)
    assert out["statusCode"] == 200
    assert world["ses"].sent[0]["Destinations"] == ["new@x.io"]


# --------------------------------------------------------------------------- SES feedback
def _sns(message):
    return {"Records": [{"EventSource": "aws:sns", "Sns": {"Message": json.dumps(message)}}]}


def test_permanent_bounce_suppresses_transient_does_not(monkeypatch):
    calls = []
    monkeypatch.setattr(ep.stores, "suppress", lambda addr, reason, **kw: calls.append((addr, reason, kw)))
    mail = {"messageId": "m-9", "tags": {"userId": [USER]}}
    ep.handler(_sns({"eventType": "Bounce", "mail": mail, "bounce": {
        "bounceType": "Transient", "bounceSubType": "MailboxFull",
        "bouncedRecipients": [{"emailAddress": "a@x.io"}]}}), None)
    assert calls == []
    ep.handler(_sns({"eventType": "Bounce", "mail": mail, "bounce": {
        "bounceType": "Permanent", "bounceSubType": "General",
        "bouncedRecipients": [{"emailAddress": "a@x.io"}]}}), None)
    assert calls[0][:2] == ("a@x.io", "bounce") and calls[0][2]["user_id"] == USER


def test_suppress_aliases_every_attribute_name(monkeypatch):
    """`subType` is a DynamoDB reserved word; unaliased, the first live hard bounce failed to save.
    The handler tests above mock `suppress` away, so only a test of the expression catches this."""
    import re
    from utils import stores
    seen = {}

    class FakeTable:
        def update_item(self, **kw):
            seen.update(kw)

    monkeypatch.setattr(stores, "_table", lambda env: FakeTable())
    stores.suppress("A@X.io", "bounce", sub_type="General", message_id="m-1", user_id=USER)
    expr = seen["UpdateExpression"]
    bare = [w for w in re.findall(r"(?<![#:\w])([A-Za-z_]\w*)", expr)
            if w not in ("SET", "if_not_exists")]
    assert bare == [], f"unaliased attribute names: {bare}"
    assert set(seen["ExpressionAttributeNames"].values()) == {
        "reason", "lastAt", "source", "subType", "sesMessageId", "userId", "firstAt"}
    assert seen["Key"] == {"emailAddress": "a@x.io"}


def test_complaint_suppresses_and_opts_out_of_all(monkeypatch):
    suppressed, opted = [], []
    monkeypatch.setattr(ep.stores, "suppress", lambda addr, reason, **kw: suppressed.append(reason))
    monkeypatch.setattr(ep.stores, "opt_out", lambda uid, cat, source: opted.append((uid, cat)))
    ep.handler(_sns({"eventType": "Complaint", "mail": {"messageId": "m", "tags": {"userId": [USER]}},
                     "complaint": {"complainedRecipients": [{"emailAddress": "a@x.io"}]}}), None)
    assert suppressed == ["complaint"] and opted == [(USER, email_types.ALL)]


# --------------------------------------------------------------------------- public API
def test_api_rejects_bad_token_and_get_never_writes(monkeypatch):
    monkeypatch.setattr(ep.tokens, "_key", lambda: KEY)
    writes = []
    monkeypatch.setattr(ep.stores, "opt_out", lambda *a, **k: writes.append(a))
    monkeypatch.setattr(ep.stores, "set_preferences", lambda *a, **k: writes.append(a))
    monkeypatch.setattr(ep.stores, "preferences", lambda uid: {"optedOut": {}, "optedOutAll": False})

    bad = ep.handler({"httpMethod": "GET", "path": "/email/preferences",
                      "queryStringParameters": {"t": "junk"}}, None)
    assert bad["statusCode"] == 400

    t = tokens.sign(USER, "training_tips", key=KEY)
    ok = ep.handler({"httpMethod": "GET", "path": "/email/preferences",
                     "queryStringParameters": {"t": t}}, None)
    body = json.loads(ok["body"])
    assert ok["statusCode"] == 200 and body["highlighted"] == "training_tips"
    assert [c["key"] for c in body["categories"]] == list(email_types.CATEGORIES)
    assert writes == []

    one = ep.handler({"httpMethod": "POST", "path": "/email/unsubscribe",
                      "queryStringParameters": {"t": t}, "body": "List-Unsubscribe=One-Click"}, None)
    assert one["statusCode"] == 200 and writes == [(USER, "training_tips")]


# --------------------------------------------------------------------------- welcome
def test_welcome_skipped_for_premium(world):
    world["premium"] = True
    assert ep.send_email("welcome", user_id=USER) == elog.SKIPPED_PRECONDITION
    assert not world["ses"].sent


def test_welcome_sends_to_free_user_with_its_own_footer_text_part_and_deadline(world):
    world["templates"]["welcome.html"] = (
        "<body>by {{INTRO_DEADLINE}} <a href=\"{{UNSUBSCRIBE_URL}}\">Unsubscribe</a></body>")
    world["templates"]["welcome.txt"] = "by {{INTRO_DEADLINE}}\nUnsubscribe: {{UNSUBSCRIBE_URL}}"
    assert ep.send_email("welcome", user_id=USER) == elog.DELIVERED
    sent = world["ses"].sent[0]
    assert sent["ConfigurationSetName"] == "welcome_config_set"
    raw = message_from_bytes(sent["RawMessage"]["Data"])
    assert raw["Subject"] == "You\u2019re in. Now show up." or "Now show up." in str(raw["Subject"])
    assert raw["List-Unsubscribe"] is not None  # content email: one-click headers
    parts = {p.get_content_type(): p.get_payload(decode=True).decode() for p in raw.walk()
             if p.get_content_type() in ("text/html", "text/plain")}
    html, text = parts["text/html"], parts["text/plain"]
    # Created 2026-12-11 01:30 UTC = Dec 10, 20:30 New York; +72h = Sun, Dec 13 there.
    assert "by Sun, Dec 13" in html and "by Sun, Dec 13" in text
    assert "https://staging.liftthebull.io/email/preferences?t=" in html
    assert html.count("Unsubscribe") == 1  # no injected second footer
    assert "{{" not in html and "{{" not in text


@pytest.mark.parametrize("created,tz,expected", [
    ("2026-12-11T01:30:00.000", "America/New_York", "Sun, Dec 13"),
    ("2026-12-11T01:30:00.000", "Asia/Tokyo", "Mon, Dec 14"),
    ("2026-12-11T01:30:00.000", "Not/AZone", "Sun, Dec 13"),     # unknown zone -> New York
    ("2026-12-11T01:30:00.000", None, "Sun, Dec 13"),
    ("2026-12-01T09:00:00Z", "Europe/London", "Fri, Dec 4"),     # no zero padding on the day
])
def test_intro_deadline_text(created, tz, expected):
    assert email_types.intro_deadline_text(created, tz) == expected


def test_new_user_series_queues_welcome_then_last_call():
    from datetime import timedelta
    steps = email_types.SERIES["new_user"]
    # Last call 48h out: 24h before the 72h intro window closes.
    assert steps == [("welcome", timedelta(minutes=5)), ("last-call", timedelta(hours=48))]


# --------------------------------------------------------------------------- 1.2.2 price split
def _ctx(version=None, premium=False, first_grant=None, lift_tab=False):
    props = {} if version is None else {"firstAppVersion": version}
    if lift_tab:
        props["firstLiftTabSeenAt"] = "2026-12-19T15:04:05.123"
    return email_types.RenderContext(
        user_id=USER, user={"createdDatetime": "2026-12-11T01:30:00.000"}, user_properties=props,
        premium_lookup=lambda: premium, first_grant_lookup=lambda: first_grant)


@pytest.mark.parametrize("version,expected", [
    ("1.2.2", "welcome-4999"), ("1.2.10", "welcome-4999"), ("1.3", "welcome-4999"),
    ("2.0.0", "welcome-4999"), ("1.2.1", "welcome"), ("1.1.8", "welcome"), ("1.2", "welcome"),
    (None, "welcome"), ("", "welcome"), ("1.2.2-beta", "welcome"),
])
def test_welcome_template_by_first_version_once_past_the_lift_tab(version, expected):
    assert email_types.get("welcome").template_name(_ctx(version, lift_tab=True)) == expected


@pytest.mark.parametrize("version,lift_tab,expected", [
    # 1.2.3+ and not on the Lift tab yet: the free design.
    ("1.2.3", False, "welcome-free"), ("1.2.10", False, "welcome-free"),
    ("1.3", False, "welcome-free"), ("2.0.0", False, "welcome-free"),
    # Reached the Lift tab: back to the price design.
    ("1.2.3", True, "welcome-4999"),
    # Before 1.2.3 the property is never sent, so its absence means nothing.
    ("1.2.2", False, "welcome-4999"), ("1.2.1", False, "welcome"), (None, False, "welcome"),
])
def test_welcome_free_design_only_for_123_before_the_lift_tab(version, lift_tab, expected):
    assert email_types.get("welcome").template_name(_ctx(version, lift_tab=lift_tab)) == expected


def test_welcome_subject_follows_the_design():
    spec = email_types.get("welcome")
    assert spec.subject_for("welcome-free") == "You\u2019re in. No subscription needed."
    assert spec.subject_for("welcome-4999") == spec.subject == "You\u2019re in. Now show up."


def test_welcome_free_design_sends_with_its_subject_and_tag(world, monkeypatch):
    monkeypatch.setattr(ep.stores, "get_user_properties", lambda uid: {"firstAppVersion": "1.2.3"})
    world["templates"]["welcome-free.html"] = "<body>free <a href=\"{{UNSUBSCRIBE_URL}}\">x</a></body>"
    assert ep.send_email("welcome", user_id=USER) == elog.DELIVERED
    sent = world["ses"].sent[0]
    assert {"Name": "template", "Value": "welcome-free"} in sent["Tags"]
    assert sent["ConfigurationSetName"] == "welcome_config_set"  # same email, same metrics
    raw = message_from_bytes(sent["RawMessage"]["Data"])
    assert "No subscription needed." in str(raw["Subject"])
    assert world["logged"][-1][1]["template"] == "welcome-free"


def test_welcome_free_design_still_skipped_for_premium():
    assert email_types.get("welcome").precondition(_ctx("1.2.3", premium=True)) is False


def test_welcome_sends_the_4999_design_and_tags_it(world, monkeypatch):
    monkeypatch.setattr(ep.stores, "get_user_properties", lambda uid: {"firstAppVersion": "1.2.2"})
    world["templates"]["welcome-4999.html"] = "<body>49 <a href=\"{{UNSUBSCRIBE_URL}}\">x</a></body>"
    assert ep.send_email("welcome", user_id=USER) == elog.DELIVERED
    sent = world["ses"].sent[0]
    assert {"Name": "template", "Value": "welcome-4999"} in sent["Tags"]
    assert sent["ConfigurationSetName"] == "welcome_config_set"  # same email, same metrics
    assert world["logged"][-1][1]["template"] == "welcome-4999"


@pytest.mark.parametrize("version,premium,sends", [
    ("1.2.2", False, True), ("1.2.2", True, False), ("1.2.1", False, False), (None, False, False),
])
def test_last_call_only_on_4999_price_and_free(version, premium, sends):
    spec = email_types.get("last-call")
    assert spec.precondition(_ctx(version, premium)) is sends
    assert spec.category == "product_news" and spec.config_set_env == "CONTENT_CONFIG_SET"


def test_last_call_deadline_matches_welcome_upper_case():
    assert email_types.get("last-call").variables(_ctx("1.2.2")) == {"INTRO_DEADLINE_UPPER": "SUN, DEC 13"}


@pytest.mark.parametrize("start,expected", [
    ("2026-12-14T10:00:00.000", "2026"), ("2027-06-01T00:00:00Z", "2027"),
    ("2031-01-01T00:00:00", "2028"), ("2025-05-05T00:00:00", "2026"), ("garbage", "2026"),
])
def test_member_since_year_clamped_to_existing_cards(start, expected):
    from datetime import datetime, timezone
    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    assert email_types.member_since_year(start, now=now) == expected


def test_welcome_premium_and_existing_user_emails_registered():
    wp, mtn = email_types.get("welcome-premium"), email_types.get("meet-the-new")
    emp = email_types.get("early-member-price")
    assert wp.precondition(_ctx(premium=True))           # premium is the point
    assert wp.variables(_ctx(first_grant="2027-02-01T00:00:00")) == {"MEMBER_SINCE_YEAR": "2027"}
    # The update email does not skip Premium (the version decides); the offer does.
    assert mtn.precondition(_ctx(premium=True)) and mtn.precondition(_ctx())
    assert not emp.precondition(_ctx(premium=True)) and emp.precondition(_ctx())
    assert mtn.subject == "Meet the new Lift the Bull"
    assert emp.subject == "Early members get $49.99 a year"
    assert mtn.category == emp.category == "product_news"


def test_early_member_last_call_registered():
    lc = email_types.get("early-member-last-call")
    assert lc.subject == "Last call for your early member price"
    assert lc.template == "early-member-last-call"
    assert lc.category == "product_news"
    assert not lc.precondition(_ctx(premium=True)) and lc.precondition(_ctx())


@pytest.mark.parametrize("props,sends", [
    ({"latestAppVersion": "1.1.8"}, True),
    ({"latestAppVersion": "1.1.4", "firstAppVersion": "1.1.1"}, True),
    ({}, True),                                                    # no version on record
    ({"latestAppVersion": "1.2.0"}, False),                        # the 3D model is in 1.2.0
    ({"latestAppVersion": "1.2.2"}, False),
    ({"latestAppVersion": "2.0"}, False),
    ({"firstAppVersion": "1.2.1"}, False),                         # no latest: first stands in
    ({"latestAppVersion": "1.1.8", "firstAppVersion": "1.1.8"}, True),
])
def test_meet_the_new_only_before_the_3d_model(props, sends):
    ctx = email_types.RenderContext(user_id=USER, user={}, user_properties=props,
                                    premium_lookup=lambda: True)
    assert email_types.get("meet-the-new").precondition(ctx) is sends


@pytest.mark.parametrize("props,premium,sends", [
    ({"firstAppVersion": "1.2.0"}, False, True),
    ({"firstAppVersion": "1.2.2", "hasMetStrengthTierConditions": False}, False, True),
    ({"firstAppVersion": "1.1.8", "latestAppVersion": "1.2.2"}, False, False),  # updated, not started on 1.2
    ({}, False, False),                                                         # no first version
    ({"firstAppVersion": "1.2.1"}, True, False),                                # premium
    ({"firstAppVersion": "1.2.1", "hasMetStrengthTierConditions": True}, False, False),  # unlocked
])
def test_tier_nudge_audience(props, premium, sends):
    ctx = email_types.RenderContext(user_id=USER, user={}, user_properties=props,
                                    premium_lookup=lambda: premium)
    assert email_types.get("tier-nudge").precondition(ctx) is sends


def test_tier_nudge_uses_the_free_design_with_its_own_subject():
    spec = email_types.get("tier-nudge")
    assert spec.template_name(_ctx()) == "welcome-free"
    assert spec.subject_for("welcome-free") == "No subscription needed"
    assert spec.category == "product_news"


# --------------------------------------------------------------------------- SEND_ONCE
def test_send_once_sends_only_for_the_first_claim(world, monkeypatch):
    claimed = set()

    def claim(uid, etype):
        if (uid, etype) in claimed:
            return False
        claimed.add((uid, etype))
        return True
    monkeypatch.setattr(ep.elog, "claim_once", claim)
    event = {"invocationType": "SEND_ONCE", "userId": USER, "emailType": "welcome-premium"}
    assert ep.handler(event, None)["outcome"] == elog.DELIVERED
    assert ep.handler(event, None)["outcome"] == "already_sent"
    assert len(world["ses"].sent) == 1


def test_send_once_transient_failure_queues_instead_of_releasing(world, monkeypatch):
    monkeypatch.setattr(ep.elog, "claim_once", lambda uid, etype: True)
    monkeypatch.setattr(ep, "send_email", lambda *a, **k: elog.FAILED_TRANSIENT)
    queued = []
    monkeypatch.setattr(ep.scheduling, "enqueue", lambda uid, etype, due, **k: queued.append((uid, etype)))
    out = ep.send_once({"userId": USER, "emailType": "welcome-premium"})
    assert out["outcome"] == elog.FAILED_TRANSIENT and queued == [(USER, "welcome-premium")]
