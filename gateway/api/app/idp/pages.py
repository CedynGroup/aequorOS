"""The identity provider's pages: plain server-rendered HTML, no external resource.

The one script stops a double click from submitting a form twice, which would spend the
code and then report it as already used. The content security policy admits it by hash and
nothing else; every page works without it.
"""

from __future__ import annotations

import base64
import hashlib
import html
from urllib.parse import urlsplit

import segno
from fastapi.responses import HTMLResponse

from app.idp.totp import grouped, provisioning_uri, secret_text

PORTAL_NAME = "AequorOS Portal"

_SCRIPT = (
    "let sent=false;"
    "document.addEventListener('submit',e=>{if(sent)e.preventDefault();sent=true});"
    "addEventListener('pageshow',()=>{sent=false});"
)
_SCRIPT_HASH = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode("ascii")

_STYLE = """
*{box-sizing:border-box}
body{margin:0;font-family:Inter,system-ui,-apple-system,Segoe UI,sans-serif;background:#F4F6F8;
color:#0E1726;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:48px 16px}
main{width:100%;max-width:420px;background:#FFFFFF;border:1px solid #DDE2E8;border-radius:14px;
padding:36px 32px;display:flex;flex-direction:column;gap:22px}
.brand{display:flex;align-items:center;gap:12px}
.mark{width:40px;height:40px;border-radius:9px;background:#2B54D6;color:#fff;font-weight:700;
display:flex;align-items:center;justify-content:center;font-size:18px}
.brand strong{display:block;font-size:15px}.brand span{font-size:13px;color:#5B6676}
h1{font-size:24px;font-weight:600;margin:0}
h2{font-size:15px;font-weight:600;margin:0}
p{margin:0;font-size:14px;line-height:1.5;color:#4B5565}
section{display:flex;flex-direction:column;gap:12px}
form{display:flex;flex-direction:column;gap:16px}
label{display:flex;flex-direction:column;gap:6px;font-size:13px;font-weight:600;color:#344054}
input:not([type=hidden]){width:100%;min-height:44px;border:1px solid #7A8696;border-radius:8px;
padding:0 12px;font:inherit;font-size:15px;color:#0E1726;background:#fff}
input.code{font-family:"IBM Plex Mono",ui-monospace,Menlo,monospace;font-size:20px;letter-spacing:.12em}
input:focus{outline:2px solid #1F4FD1;outline-offset:1px;border-color:#1F4FD1}
button,.button{min-height:48px;border:0;border-radius:8px;background:#1F4FD1;color:#fff;font:inherit;
font-size:15px;font-weight:600;cursor:pointer;display:flex;align-items:center;justify-content:center;
text-decoration:none}
button:hover,button:focus,.button:hover,.button:focus{background:#1A43B3}
button.second{background:#fff;color:#1F4FD1;border:1px solid #7A8696}
button.second:hover,button.second:focus{background:#F4F6F8}
button:focus-visible,a:focus-visible{outline:2px solid #1F4FD1;outline-offset:2px}
a.link{min-height:44px;display:flex;align-items:center;font-size:14px;font-weight:600;color:#1F4FD1}
.qr{align-self:center;line-height:0;border:1px solid #DDE2E8;border-radius:8px;overflow:hidden}
.qr svg{width:212px;height:212px}
.mono{font-family:"IBM Plex Mono",ui-monospace,Menlo,monospace;font-size:14px;color:#0E1726;
background:#F4F6F8;border-radius:8px;padding:12px 14px;margin:0;overflow-wrap:anywhere;user-select:all}
ul.mono{list-style:none;display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px 16px}
.alert{border-radius:8px;background:#FDECEC;color:#B42318;padding:12px 14px;font-size:14px;font-weight:500}
.fine{font-size:12px;color:#5B6676;border-top:1px solid #EEF1F4;padding-top:16px}
"""


def origin_of(uri: str) -> str:
    parts = urlsplit(uri)
    return f"{parts.scheme}://{parts.netloc}"


def _hidden(fields: dict[str, str]) -> str:
    return "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in fields.items()
    )


def _respond(
    title: str, body: str, *, error: str | None, status: int, return_origin: str
) -> HTMLResponse:
    alert = f'<p class="alert" role="alert">{html.escape(error)}</p>' if error else ""
    page = f"""<!doctype html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>{html.escape(title)} · {PORTAL_NAME}</title><style>{_STYLE}</style></head><body><main>
<div class="brand"><div class="mark" aria-hidden="true">A</div>
<div><strong>{PORTAL_NAME}</strong><span>Banking Supervision</span></div></div>
<h1>{html.escape(title)}</h1>
{alert}
{body}
</main><script>{_SCRIPT}</script></body></html>"""
    response = HTMLResponse(page, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    # A form's redirect is held to form-action as well, so the registered return origin
    # (already checked against the provider's redirect prefixes) is admitted beside 'self'.
    response.headers["Content-Security-Policy"] = (
        f"default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{_SCRIPT_HASH}'; "
        f"form-action 'self' {return_origin}; "
        "frame-ancestors 'none'; base-uri 'none'"
    )
    return response


def password_page(
    hidden: dict[str, str], *, email: str, error: str | None, status: int
) -> HTMLResponse:
    body = f"""<form method="post" action="authorize" autocomplete="on">{_hidden(hidden)}
<label>Email<input type="email" name="email" value="{html.escape(email)}" required
autocomplete="username" autofocus maxlength="200"></label>
<label>Password<input type="password" name="password" required
autocomplete="current-password" maxlength="1024"></label>
<button type="submit">Sign in</button>
</form>
<p class="fine">Restricted system. Every sign-in and action is recorded in a tamper-evident
audit log.</p>"""
    return _respond(
        "Sign in", body, error=error, status=status, return_origin=origin_of(hidden["redirect_uri"])
    )


_CODE_FIELD = """<label>6-digit code<input class="code" type="text" name="code" required autofocus
inputmode="numeric" autocomplete="one-time-code" pattern="[0-9 ]{6,9}" maxlength="9"
title="The 6 digits shown in your authenticator app"></label>"""


def set_up_page(
    csrf: str,
    secret: bytes,
    *,
    email: str,
    return_origin: str,
    error: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    uri = provisioning_uri(secret, account=email, issuer=PORTAL_NAME)
    qr = segno.make(uri, error="m", micro=False).svg_inline(
        border=4, dark="#0F1E36", light="#FFFFFF", omitsize=True
    )
    qr = qr.replace("<svg ", '<svg role="img" aria-label="QR code for your authenticator app" ', 1)
    body = f"""<p>Signing in needs a code from an authenticator app on your phone, as well as your
password. You set it up once.</p>
<section><h2>1. Add the portal to your authenticator app</h2>
<p>Scan this QR code with the app.</p>
<div class="qr">{qr}</div>
<p>If you cannot scan it, enter this key in the app. Choose a time-based key.</p>
<p class="mono">{html.escape(grouped(secret_text(secret)))}</p></section>
<section><h2>2. Enter the code the app shows</h2>
<form method="post" action="second-step" autocomplete="off">{_hidden({"csrf": csrf})}
{_CODE_FIELD.replace(" autofocus", "")}
<button type="submit">Confirm</button></form></section>"""
    return _respond(
        "Set up your authenticator",
        body,
        error=error,
        status=status,
        return_origin=return_origin,
    )


def verify_page(
    csrf: str,
    *,
    recovery: bool,
    return_origin: str,
    error: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    if recovery:
        title = "Use a recovery code"
        body = f"""<p>Enter one of the recovery codes you saved when you set up your authenticator.
Each works once.</p>
<form method="post" action="second-step" autocomplete="off">
{_hidden({"csrf": csrf, "method": "recovery_code"})}
<label>Recovery code<input class="code" type="text" name="code" required autofocus
autocapitalize="characters" spellcheck="false" autocomplete="off" maxlength="40"></label>
<button type="submit">Sign in</button></form>
<a class="link" href="second-step">Use your authenticator app instead</a>
<p class="fine">If you have no recovery codes left, ask your administrator to reset your
authenticator.</p>"""
    else:
        title = "Enter your code"
        body = f"""<p>Open your authenticator app and enter the code it shows for {PORTAL_NAME}.</p>
<form method="post" action="second-step">{_hidden({"csrf": csrf, "method": "totp"})}
{_CODE_FIELD}
<button type="submit">Sign in</button></form>
<a class="link" href="second-step?method=recovery_code">Use a recovery code instead</a>"""
    return _respond(title, body, error=error, status=status, return_origin=return_origin)


def recovery_codes_page(csrf: str, codes: list[str], *, return_origin: str) -> HTMLResponse:
    items = "".join(f"<li>{html.escape(code)}</li>" for code in codes)
    body = f"""<p>Your authenticator is set up. If you ever lose your phone, each of these codes
signs you in once.</p>
<ul class="mono" aria-label="Recovery codes">{items}</ul>
<p>Keep them somewhere safe and apart from your phone. They are not shown again.</p>
<form method="post" action="second-step">{_hidden({"csrf": csrf})}
<button type="submit">I have saved these codes</button></form>"""
    return _respond(
        "Save your recovery codes", body, error=None, status=200, return_origin=return_origin
    )


def recovered_page(csrf: str, codes_left: int, *, return_origin: str) -> HTMLResponse:
    if codes_left == 0:
        left = (
            "That was your last recovery code. Set up a new authenticator now: without one you "
            "will need your administrator to sign in again."
        )
    else:
        plural = "code" if codes_left == 1 else "codes"
        left = (
            f"You have {codes_left} recovery {plural} left. If you no longer have your phone, "
            "set up a new authenticator. That also gives you new recovery codes."
        )
    body = f"""<p>{left}</p>
<form method="post" action="second-step">{_hidden({"csrf": csrf})}
<button type="submit" name="action" value="replace">Set up a new authenticator</button>
<button class="second" type="submit" name="action" value="continue">Continue to the portal</button>
</form>"""
    return _respond(
        "Recovery code accepted", body, error=None, status=200, return_origin=return_origin
    )


def stopped_page(title: str, message: str, *, portal_origin: str, status: int) -> HTMLResponse:
    """The sign-in cannot go on from here. The portal starts a new one."""
    body = f"""<p>{html.escape(message)}</p>
<a class="button" href="{html.escape(portal_origin)}/">Start again</a>"""
    return _respond(title, body, error=None, status=status, return_origin=portal_origin)
