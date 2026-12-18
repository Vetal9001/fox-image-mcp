"""Minimal OAuth helpers for run_pw_change.py (reads OWNER_PASSWORD from .dev.vars at call time)."""
import base64, hashlib, json, os, re, urllib.parse as up, urllib.request as ur, urllib.error as ue
B = os.environ.get("BASE", "http://localhost:8787"); RED = "https://claude.ai/api/mcp/auth_callback"
class NR(ur.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None
op = ur.build_opener(NR)
def http(m, p, body=None, h=None):
    try:
        r = op.open(ur.Request(B + p, data=body.encode() if isinstance(body, str) else body, method=m, headers=h or {}), timeout=60); return r.status, dict(r.headers), r.read()
    except ue.HTTPError as e: return e.code, dict(e.headers), e.read()
def pw():
    return dict(l.strip().split("=", 1) for l in open(os.path.join(os.path.dirname(__file__), "..", ".dev.vars")) if "=" in l)["OWNER_PASSWORD"]
def token(form):
    s, _, b = http("POST", "/oauth/token", up.urlencode(form), {"content-type": "application/x-www-form-urlencoded"}); return s, json.loads(b or b"{}")
def rpc_tok(at):
    s, _, b = http("POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}), {"content-type": "application/json", "Authorization": "Bearer " + at}); return s, b
def login():
    s, _, b = http("POST", "/oauth/register", json.dumps({"redirect_uris": [RED], "client_name": "Claude", "token_endpoint_auth_method": "none"}), {"content-type": "application/json"})
    cid = json.loads(b)["client_id"]
    ver = base64.urlsafe_b64encode(os.urandom(40)).decode().rstrip("="); ch = base64.urlsafe_b64encode(hashlib.sha256(ver.encode()).digest()).decode().rstrip("=")
    q = up.urlencode({"response_type": "code", "client_id": cid, "redirect_uri": RED, "state": "s", "scope": "mcp", "code_challenge": ch, "code_challenge_method": "S256", "resource": B + "/mcp"})
    s, hd, b = http("GET", "/authorize?" + q)
    handle = re.search(rb'name="handle" value="([^"]+)"', b).group(1).decode()
    cookie = "; ".join(v.split(";")[0] for k, v in hd.items() if k.lower() == "set-cookie")
    s, hd, _ = http("POST", "/authorize", up.urlencode({"handle": handle, "decision": "approve", "password": pw()}), {"content-type": "application/x-www-form-urlencoded", "cookie": cookie})
    code = up.parse_qs(up.urlparse(hd["Location"]).query)["code"][0]
    s, t = token({"grant_type": "authorization_code", "code": code, "redirect_uri": RED, "client_id": cid, "code_verifier": ver, "resource": B + "/mcp"})
    return cid, t["access_token"], t["refresh_token"]
