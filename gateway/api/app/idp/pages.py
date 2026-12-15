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
html,body{margin:0;min-height:100%}
body{font-family:Inter,system-ui,-apple-system,"Segoe UI",sans-serif;background:#141B2B;color:#E6EBF2;
min-height:100vh;display:grid;grid-template-columns:1fr}
@media (min-width:1024px){body{grid-template-columns:minmax(0,1.1fr) minmax(0,520px)}}
.story{display:none;position:relative;overflow:hidden;background:#0A0E17;color:#fff;padding:48px;
flex-direction:column;justify-content:space-between}
@media (min-width:1024px){.story{display:flex}}
.story .arc{position:absolute;top:4%;left:58%;width:140vh;height:140vh;border-radius:50%;
border:1px solid rgba(255,255,255,.09);pointer-events:none}
.story .arc::after{content:"";position:absolute;inset:-1px;border-radius:50%;border:1.5px solid transparent;
border-top-color:rgba(110,168,255,.85);animation:orbit 16s linear .5s infinite}
@keyframes orbit{to{transform:rotate(-360deg)}}
@media (prefers-reduced-motion:reduce){.story .arc::after{animation:none}}
.brand{display:flex;align-items:center;gap:12px;position:relative}
.mark{width:40px;height:40px;flex:none;display:block}
.brand strong{display:block;font-size:16px;font-weight:600;color:#fff}
.brand span{display:block;font-size:11px;letter-spacing:.18em;text-transform:uppercase;color:#8A97AB;margin-top:3px}
.statement{position:relative;max-width:640px}
.statement h2{font-family:Fraunces,"Iowan Old Style","Palatino Linotype",Georgia,"Times New Roman",serif;
font-weight:500;font-size:clamp(56px,6vw,80px);line-height:1.04;letter-spacing:-.02em;margin:0;color:#fff}
.statement h2 i{font-style:normal;color:#4F86F7}
.statement p{margin:32px 0 0;max-width:440px;font-size:17px;line-height:1.6;color:rgba(255,255,255,.55)}
.story footer{position:relative;font-size:13px;color:rgba(255,255,255,.35)}
main{display:flex;align-items:center;justify-content:center;padding:48px 32px}
.panel{width:100%;max-width:384px;display:flex;flex-direction:column;gap:22px}
.panel>.brand{margin-bottom:18px}
@media (min-width:1024px){.panel>.brand{display:none}}
h1{font-size:28px;font-weight:600;letter-spacing:-.01em;margin:0;color:#fff}
h2{font-size:15px;font-weight:600;margin:0;color:#fff}
p{margin:0;font-size:15px;line-height:1.55;color:#94A3B8}
.lead{margin-top:-12px}
section{display:flex;flex-direction:column;gap:12px}
form{display:flex;flex-direction:column;gap:18px}
label{display:flex;flex-direction:column;gap:8px;font-size:14px;font-weight:500;color:#CBD5E1}
input:not([type=hidden]){width:100%;min-height:48px;border:1px solid #2E3A50;border-radius:8px;
padding:0 14px;font:inherit;font-size:15px;color:#F1F5F9;background:#1E2738}
input:not([type=hidden])::placeholder{color:#64748B}
input.code{font-family:"IBM Plex Mono",ui-monospace,Menlo,monospace;font-size:20px;letter-spacing:.12em}
input:focus{outline:2px solid #4F86F7;outline-offset:1px;border-color:#4F86F7}
button,.button{min-height:48px;border:0;border-radius:8px;background:#4F86F7;color:#fff;font:inherit;
font-size:15px;font-weight:600;cursor:pointer;display:flex;align-items:center;justify-content:center;
gap:8px;text-decoration:none}
button:hover,button:focus,.button:hover,.button:focus{background:#3B73E6}
button.go::after{content:"\\2192";font-weight:400}
button.second{background:transparent;color:#E6EBF2;border:1px solid #2E3A50}
button.second:hover,button.second:focus{background:#1E2738}
button:focus-visible,a:focus-visible{outline:2px solid #9DB8E8;outline-offset:2px}
a.link{min-height:44px;display:flex;align-items:center;font-size:14px;font-weight:600;color:#7EA6FA}
.qr{align-self:center;line-height:0;border-radius:10px;overflow:hidden;background:#fff;padding:6px}
.qr svg{width:212px;height:212px}
.mono{font-family:"IBM Plex Mono",ui-monospace,Menlo,monospace;font-size:14px;color:#F1F5F9;
background:#1E2738;border:1px solid #2E3A50;border-radius:8px;padding:12px 14px;margin:0;
overflow-wrap:anywhere;user-select:all}
ul.mono{list-style:none;display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px 16px}
.alert{border-radius:8px;background:rgba(240,68,56,.12);border:1px solid rgba(240,68,56,.35);
color:#FDA29B;padding:12px 14px;font-size:14px;font-weight:500}
.fine{font-size:12px;line-height:1.5;color:#64748B;border-top:1px solid #222C3E;padding-top:18px}
"""


_MARK_PATH = "M21.12931719098772 35.2191637311663H37.029610857282364L37.10018493652343 38.60112993512835H21.00445574079241ZM24.858709978376115 49.48544546944755Q24.858709978376115 50.16943751743862 24.389143022809712 50.584718758719305Q23.919576067243305 51.0 22.904442487444197 51.0H14.300163399832588Q13.306743774414063 51.0 12.826319841657366 50.58743321010044Q12.345895908900669 50.17486642020089 12.345895908900669 49.490874372209824Q12.345895908900669 48.97516505650112 12.592894417898995 48.63045458112444Q12.83989292689732 48.28574410574777 13.469605887276785 47.93289027622768L14.197044067382812 47.57460423060826Q15.05475603376116 47.102322823660714 15.527039097377232 46.36675619942801Q15.999322160993303 45.631189575195314 16.558462698800223 43.81805698939732L24.39194362095424 19.269935389927458Q24.8262260219029 17.880234026227683 24.67693947928292 17.24509713309152Q24.527652936662946 16.609960239955356 23.555938982282363 16.219107404436386Q22.795938982282365 15.898825334821431 22.489225027901785 15.497115522112168Q22.182511073521205 15.095405709402904 22.182511073521205 14.5036967250279Q22.182511073521205 13.797990722656252 22.679220886230468 13.398995361328126Q23.17593069893973 13.0 24.18563537597656 13.0H39.49950980050223Q40.51464338030134 13.0 40.99235286167689 13.398995361328126Q41.470062343052454 13.797990722656252 41.470062343052454 14.498267822265625Q41.470062343052454 15.133404715401788 41.149777788434704 15.5269720023019Q40.82949323381696 15.920539289202011 40.17263410295759 16.175679495675226Q39.4614892578125 16.45253365652902 39.33120304652623 16.924815063476565Q39.20091683523995 17.39709647042411 39.53748561314174 18.450230712890622L47.930108729771206 44.32835065569196Q48.4295329938616 45.89719421386719 48.907248273577004 46.638188084193644Q49.38496355329241 47.37918195452009 50.18839643205915 47.68317897251674Q51.07324959891183 48.09031685965402 51.36367684500558 48.4703127179827Q51.65410409109933 48.850308576311384 51.65410409109933 49.48544546944755Q51.65410409109933 50.16943751743862 51.16825125558036 50.584718758719305Q50.68239842006139 51.0 49.67269374302455 51.0H36.50848092215402Q35.48792009626116 51.0 35.01292423793248 50.584718758719305Q34.5379283796038 50.16943751743862 34.5379283796038 49.48544546944755Q34.5379283796038 48.89916538783482 34.84464067731585 48.549026009695865Q35.151352975027905 48.19888663155692 35.808207135881695 47.93289027622768L37.02422834123884 47.56374973842076Q37.72451372419084 47.286895577566966 37.67023049490792 46.77932630266462Q37.615947265624996 46.27175702776228 37.25223397391183 45.104619140625L28.43075735909598 17.00624032156808L29.45675040108817 16.31139212472098L20.890418962751113 43.26977922712054Q20.494135567801337 44.523771275111606 20.494135567801337 45.30276663643973Q20.494135567801337 46.081761997767856 20.979990059988836 46.597472141810826Q21.46584455217634 47.113182285853796 22.52440935407366 47.60717599051339L23.60471627371652 47.97631818498884Q24.201857474190845 48.24774344308036 24.53028372628348 48.57073996407645Q24.858709978376115 48.893736485072544 24.858709978376115 49.48544546944755Z"

#: The favicon, the same mark as the portal's. Served at /idp/icon.svg so the pages'
#: policy admits it as 'self' and nothing else.
ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="12" fill="#0F1845"/>'
    f'<path d="{_MARK_PATH}" fill="#4FC3F7"/></svg>'
)

_BRAND = f"""<div class="brand"><svg class="mark" viewBox="0 0 64 64" aria-hidden="true">
<rect width="64" height="64" rx="12" fill="#0F1845"/><path d="{_MARK_PATH}" fill="#4FC3F7"/></svg>
<div><strong>AequorOS Portal</strong><span>Banking Supervision</span></div></div>"""

#: The brand panel, shown beside the form on wide screens. Decorative only: the form
#: carries everything a supervisor needs, so it is hidden from assistive technology.
_STORY = f"""<aside class="story" aria-hidden="true">
<div class="arc"></div>
{_BRAND}
<div class="statement"><h2>Received<i>.</i><br>Verified<i>.</i><br>On record<i>.</i></h2>
<p>Licensed institutions file every regulatory return through one published API. Supervisors
review, query and accept them with a complete evidence trail.</p></div>
<footer>AequorOS · Regulatory reporting infrastructure</footer>
</aside>"""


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
<link rel="icon" href="icon.svg" type="image/svg+xml">
<title>{html.escape(title)} · {PORTAL_NAME}</title><style>{_STYLE}</style></head><body>
{_STORY}
<main><div class="panel">
{_BRAND}
<h1>{html.escape(title)}</h1>
{alert}
{body}
</div></main><script>{_SCRIPT}</script></body></html>"""
    response = HTMLResponse(page, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    # A form's redirect is held to form-action as well, so the registered return origin
    # (already checked against the provider's redirect prefixes) is admitted beside 'self'.
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
        f"script-src 'sha256-{_SCRIPT_HASH}'; "
        f"form-action 'self' {return_origin}; "
        "frame-ancestors 'none'; base-uri 'none'"
    )
    return response


def password_page(
    hidden: dict[str, str], *, email: str, error: str | None, status: int
) -> HTMLResponse:
    body = f"""<p class="lead">Use your AequorOS Portal account.</p>
<form method="post" action="authorize" autocomplete="on">{_hidden(hidden)}
<label>Email<input type="email" name="email" value="{html.escape(email)}" required
autocomplete="username" autofocus maxlength="200"></label>
<label>Password<input type="password" name="password" required
autocomplete="current-password" maxlength="1024"></label>
<button class="go" type="submit">Sign in</button>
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
