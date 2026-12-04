"""The public recipient-route projection (go-live EDD D3). ONE source of truth for the edge and the listener.

Every regex is anchored, uses only RE2-safe syntax (Cloudflare Tunnel ingress is Go regexp: no lookahead) and is applied
by BOTH the tunnel ingress and the nginx listener. `anchor` is a literal that must appear in
backend/dealroom_sign/recipient_proxy.py: the drift test fails if the proxy drops a route this list still serves, and
fails if the proxy gains a path literal this list does not cover (or OMITTED does not name).
Methods and per-route authorization stay in Send; the edge only decides what is reachable at all.
"""
SEG = r"[A-Za-z0-9_@-][A-Za-z0-9_.@-]*"       # a path segment never starts with '.', so '.' and '..' cannot match
TOKEN = r"[A-Za-z0-9_-]+"

# The seven procedures Send authorises (recipient_proxy.RPC); a drift test keeps this list equal to it. Batches join them with ','.
TRPC_NAMES = ["envelope.field.sign", "field.removeSignedFieldWithToken", "recipient.completeDocumentWithToken",
              "recipient.rejectDocumentWithToken", "envelope.signingStatus", "envelope.item.getManyByToken", "envelope.attachment.find"]
_TRPC = "(" + "|".join(n.replace(".", r"\.") for n in TRPC_NAMES) + ")"

PROJECTION = [
    {"name": "entry",       "regex": r"^/s/[A-Za-z0-9_-]{43}(/enter)?$",                       "anchor": "/s/([A-Za-z0-9_-]{43})(/enter)?"},
    {"name": "access",      "regex": r"^/s/access$",                                            "anchor": "'/s/access'"},
    {"name": "nda_handoff", "regex": r"^/s/nda/" + TOKEN + r"$",                                "anchor": "'/s/nda/'"},
    {"name": "session",     "regex": r"^/s/session/(context|consent|original|download|sign)$",  "anchor": "'/s/session/context'"},
    {"name": "return",      "regex": r"^/s/return/[0-9a-fA-F-]{36}$",                           "anchor": "'/s/return/'"},
    {"name": "s_assets",    "regex": r"^/s/assets/(entry\.js|(fds|dealroom)/(" + SEG + r"/)*" + SEG + r"\.(css|js|woff2?|svg))$", "anchor": "'/s/assets/entry.js'"},
    {"name": "logo",        "regex": r"^/(chief|signing)/tenant-logo$|^/chief/sign-tenant-logo$", "anchor": "'/chief/tenant-logo'"},
    {"name": "disclosure",  "regex": r"^/articles/signature-disclosure$",                       "anchor": "'/articles/signature-disclosure'"},
    {"name": "sign_page",   "regex": r"^/sign/" + TOKEN + r"(/(complete|waiting|rejected|expired))?(\.data)?$", "anchor": "/sign/([^/]+?)"},
    {"name": "trpc",        "regex": r"^/api/trpc/" + _TRPC + r"(," + _TRPC + r")*$",             "anchor": "'/api/trpc/'"},
    {"name": "file_item",   "regex": r"^/api/files/token/[^/]+/envelopeItem/[^/]+(/download/original)?$", "anchor": "/api/files/token/([^/]+)/envelopeItem/"},
    {"name": "file_pdf",    "regex": r"^/api/files/token/[^/]+/envelope/[^/]+/envelopeItem/[^/]+/dataId/[^/]+/(initial|current)/item\.pdf$", "anchor": "/dataId/([^/]+)/(initial|current)/item"},
    {"name": "team_logo",   "regex": r"^/api/branding/logo/team/[0-9]+$",                       "anchor": "/api/branding/logo/team/"},
    {"name": "session_json", "regex": r"^/api/auth/session-json$",                              "anchor": "'/api/auth/session-json'"},
    {"name": "manifest",    "regex": r"^/__manifest$",                                          "anchor": "'/__manifest'"},
    {"name": "static",      "regex": r"^/(assets|static|fonts)/(" + SEG + r"/)*" + SEG + r"$", "anchor": "/(assets|static|fonts|chief)/"},
    # /chief/ is Sign's branding/static family: only asset-typed leaves, never an arbitrary path (A4 phone traces may add exact files).
    {"name": "chief_assets", "regex": r"^/chief/(" + SEG + r"/)*" + SEG + r"\.(css|js|png|svg|woff2?)$", "anchor": "/(assets|static|fonts|chief)/"},
]

# Paths the proxy serves that are deliberately NOT public in this launch (link-only: no email-code issuer exists).
OMITTED = {"/s/session/code/verify"}

# For the probe and the drift test: reachable vs never reachable.
ALLOWED_SAMPLES = [
    "/s/" + "A" * 43, "/s/" + "A" * 43 + "/enter", "/s/access", "/s/nda/abc_DEF-123", "/s/session/context",
    "/s/session/download", "/s/assets/entry.js", "/s/assets/fds/css/app.css", "/sign/tok_en-1", "/sign/tok_en-1/complete",
    "/sign/tok_en-1.data", "/api/trpc/envelope.field.sign", "/api/trpc/envelope.signingStatus,envelope.item.getManyByToken", "/api/files/token/t/envelopeItem/i",
    "/api/files/token/t/envelopeItem/i/download/original", "/api/files/token/t/envelope/e/envelopeItem/i/dataId/d/current/item.pdf",
    "/api/branding/logo/team/12", "/api/auth/session-json", "/__manifest", "/assets/app-1.js", "/fonts/inter.woff2",
    "/chief/tenant-logo", "/signing/tenant-logo", "/chief/app.css", "/articles/signature-disclosure",
]
DENIED_SAMPLES = [
    "/", "/admin/", "/api/v1/token/", "/signing/", "/signing/room/x", "/view/x", "/api/v1/dealroom-sign/envelopes/",
    "/mcp", "/api/v2/envelope", "/api/jobs/x", "/signup", "/t/team", "/report/x", "/s/session/code/verify", "/s/nda/",
    "/s/" + "A" * 42, "/s/" + "A" * 44, "/s/x/y/z", "/s/session/other", "/api/trpc/", "/api/auth/session", "/api/files/token/t",
    "/assets/.hidden", "/chief/", "/chief/anything", "/chief/x/y", "/api/trpc/evil.proc", "/api/trpc/envelope.signingStatus,evil", "/api/files/token/t/envelopeItem/i/download/signed", "/api/files/token/t/envelopeItem/i/download/pending", "/assets/../etc/passwd", "/assets//x", "/s/assets/fds/x.html", "/s/assets/other/x.css", "/sign/",
    "/__manifest/x", "/mailpit/", "/api/branding/logo/team/x", "/sign/a/b/c",
]
