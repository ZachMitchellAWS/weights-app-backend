"""Turning a template into a sendable message.

THE FOOTER IS INJECTED, NOT AUTHORED. Every content email must carry an unsubscribe link, and a
rule that depends on remembering to paste a block into each new template will eventually be
broken. So content emails get the footer here: at a `{{EMAIL_FOOTER}}` placeholder if the
template has one (to control placement), otherwise just before `</body>`. Transactional email
gets none, and an unused placeholder is simply removed.

RAW MIME, because the one-click unsubscribe headers (RFC 8058) are custom headers, and
`send_raw_email` is the API that takes them on every boto3 the Lambda runtime might ship.
"""

import html
import os
import time
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formataddr

import boto3

FOOTER_PLACEHOLDER = "{{EMAIL_FOOTER}}"

# RFC 5322's hard line limit, so headers are never folded. The default 78 makes Python fold the
# long List-Unsubscribe header — and a URL with no spaces can only be "folded" by MIME-encoding
# it (`=?utf-8?q?=3Chttps=3A…`), which mail providers do not read as a URL. Caught by a unit
# test; the symptom in the wild would be Gmail silently not offering one-click unsubscribe.
_POLICY = SMTP.clone(max_line_length=998)
SENDER_NAME = "Lift the Bull"

_s3 = None
# key -> (content, fetched_at). A short TTL rather than for-the-container's-life: a warm Lambda
# can live for hours, and an uploaded template fix should reach the next send, not tomorrow's.
_template_cache: dict[str, tuple[str, float]] = {}
TEMPLATE_CACHE_SECONDS = 300


def load_template(name: str, ext: str = "html") -> str:
    """A template from the bucket, cached for TEMPLATE_CACHE_SECONDS: an upload reaches sends within
    five minutes."""
    global _s3
    key = f"{name}.{ext}"
    cached = _template_cache.get(key)
    if cached and time.monotonic() - cached[1] < TEMPLATE_CACHE_SECONDS:
        return cached[0]
    if _s3 is None:
        _s3 = boto3.client("s3")
    body = _s3.get_object(Bucket=os.environ["TEMPLATES_BUCKET"], Key=key)["Body"]
    content = body.read().decode("utf-8")
    _template_cache[key] = (content, time.monotonic())
    return content


def load_text_template(name: str) -> str | None:
    """`<name>.txt`, the plain-text part, or None if the template has none. Optional: without
    one the message carries a one-line text part, as every email did before."""
    try:
        return load_template(name, "txt")
    except Exception:  # noqa: BLE001 - NoSuchKey and AccessDenied (missing key) both mean "none"
        return None


UNSUBSCRIBE_PLACEHOLDER = "{{UNSUBSCRIBE_URL}}"


def has_own_footer(template_html: str) -> bool:
    """A template that places `{{UNSUBSCRIBE_URL}}` itself has designed its own footer; injecting
    a second unsubscribe block under it would be a duplicate."""
    return UNSUBSCRIBE_PLACEHOLDER in template_html


def fill(template: str, variables: dict[str, str]) -> str:
    for name, value in variables.items():
        template = template.replace(f"{{{{{name}}}}}", str(value))
    return template


def footer_html(preferences_url: str, unsubscribe_note: str) -> str:
    """Matches the existing templates' dark footer: small, low-contrast, but plainly a link."""
    url = html.escape(preferences_url, quote=True)
    note = html.escape(unsubscribe_note)
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">'
        '<tr><td align="center" style="padding: 24px 16px 32px 16px;">'
        '<p style="margin: 0 0 6px 0; font-family: -apple-system, BlinkMacSystemFont, '
        "'Segoe UI', Roboto, sans-serif; font-size: 12px; line-height: 18px; "
        f'color: rgba(255,255,255,0.4);">{note}</p>'
        '<p style="margin: 0; font-family: -apple-system, BlinkMacSystemFont, '
        "'Segoe UI', Roboto, sans-serif; font-size: 12px; line-height: 18px;\">"
        f'<a href="{url}" style="color: rgba(255,255,255,0.6); text-decoration: underline;">'
        "Unsubscribe or manage email preferences</a></p>"
        "</td></tr></table>"
    )


def with_footer(body_html: str, footer: str | None) -> str:
    if footer is None:
        return body_html.replace(FOOTER_PLACEHOLDER, "")
    if FOOTER_PLACEHOLDER in body_html:
        return body_html.replace(FOOTER_PLACEHOLDER, footer)
    lower = body_html.lower()
    idx = lower.rfind("</body>")
    if idx == -1:
        return body_html + footer
    return body_html[:idx] + footer + body_html[idx:]


def build_message(*, sender: str, recipient: str, subject: str, body_html: str,
                  one_click_url: str | None, body_text: str | None = None) -> bytes:
    """A complete MIME message. `one_click_url` adds the RFC 8058 headers that make Gmail and
    Yahoo show their own "Unsubscribe" control — required of bulk senders since 2024."""
    msg = EmailMessage(policy=_POLICY)
    msg["From"] = formataddr((SENDER_NAME, sender))
    msg["To"] = recipient
    msg["Subject"] = subject
    if one_click_url:
        msg["List-Unsubscribe"] = f"<{one_click_url}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(body_text or "This email is best viewed in an HTML-capable email client.")
    msg.add_alternative(body_html, subtype="html")
    return msg.as_bytes(policy=_POLICY)
