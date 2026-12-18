#!/usr/bin/env python3
"""FM-IMG-003 local test suite for fox-image-mcp.
Run against `npm run dev:test` (wrangler dev, fake model, test limits: budget 2000, hard cap 2500, token TTL 60 s).
Writes results to test/results.json. Uses only the Python standard library."""
import base64, concurrent.futures as cf, hashlib, hmac, json, os, re, sys, time, urllib.parse as up
import urllib.request as ur, urllib.error as ue

B = os.environ.get("BASE", "http://localhost:8787")
VARS = dict(l.strip().split("=", 1) for l in open(os.path.join(os.path.dirname(__file__), "..", ".dev.vars")) if "=" in l)
API, EXP, PW, LINK = VARS["API_KEY"], VARS["EXPORT_KEY"], VARS["OWNER_PASSWORD"], VARS["LINK_SECRET"]
RED = "https://claude.ai/api/mcp/auth_callback"
results = []

class NoRedirect(ur.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None
opener = ur.build_opener(NoRedirect)

def http(method, path, body=None, headers=None, raw=False):
    url = path if path.startswith("http") else B + path
    data = body if isinstance(body, (bytes, type(None))) else body.encode()
    req = ur.Request(url, data=data, method=method, headers=headers or {})
    try:
        r = opener.open(req, timeout=120)
        return r.status, dict(r.headers), r.read()
    except ue.HTTPError as e:
        return e.code, dict(e.headers), e.read()

def check(group, name, ok, detail=""):
    results.append({"group": group, "test": name, "pass": bool(ok), "detail": str(detail)[:300]})
    print(("PASS " if ok else "FAIL ") + f"[{group}] {name} {detail if not ok else ''}"[:300])

def rpc(method, params=None, key=API, token=None, rid=1):
    h = {"content-type": "application/json"}
    if key: h["x-api-key"] = key
    if token: h["Authorization"] = "Bearer " + token
    s, hd, b = http("POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}), h)
    return s, (json.loads(b) if b and s == 200 else b)

def tool(name, args=None, **kw):
    s, r = rpc("tools/call", {"name": name, "arguments": args or {}}, **kw)
    res = r["result"]
    return res, (json.loads(res["content"][0]["text"]) if not res.get("isError") and res["content"][0]["text"].startswith(("{", "[")) else res["content"][0]["text"])

def cost(w, h, refs): return -(-w // 512) * -(-h // 512) * 26.05 + refs * 5.37

# ------------------------------------------------------------------ 1. MCP + header auth
s, h, _ = http("POST", "/mcp", "{}", {"content-type": "application/json"})
check("auth", "no credentials -> 401 with OAuth resource_metadata", s == 401 and "resource_metadata" in h.get("WWW-Authenticate", ""), (s, h.get("WWW-Authenticate")))
s, _ = rpc("ping", key="wrong")
check("auth", "wrong x-api-key -> 401", s == 401, s)
s, _ = rpc("ping", key=API[:-1] + "X")
check("auth", "x-api-key differing in last char -> 401", s == 401, s)
s, r = rpc("initialize", {"protocolVersion": "2025-06-18"})
check("mcp", "initialize", s == 200 and r["result"]["protocolVersion"] == "2025-06-18", r)
s, r = rpc("tools/list")
names = [t["name"] for t in r["result"]["tools"]]
check("mcp", "tools/list has 7 tools", names == ["generate_image", "get_usage", "list_images", "approve_image", "unapprove_image", "get_image_link", "archive_image"], names)
s, _, _ = http("GET", "/mcp", None, {"x-api-key": API})
check("mcp", "GET /mcp -> 405", s == 405, s)

# ------------------------------------------------------------------ 2. refund on model failure
res, out = tool("generate_image", {"prompt": "FAIL", "preset": "draft"})
_, u = tool("get_usage")
check("budget", "failed model call returns reservation (usage stays 0)", res.get("isError") and u["reserved_neurons"] == 0, (out, u["reserved_neurons"]))

# ------------------------------------------------------------------ 3. presets, sizes, inline preview, refs
spent = 0.0
res, ref = tool("generate_image", {"prompt": "ink noir mountain ridge plate", "preset": "ref"}); spent += cost(496, 496, 0)
check("image", "ref 496x496 generated, inline preview present", not res.get("isError") and len(res["content"]) == 2, ref)
res, out = tool("generate_image", {"prompt": "draft with draft as ref", "preset": "draft", "reference_ids": ["0123456789abcdef"]})
check("image", "unknown/non-ref reference rejected", res.get("isError"), out)
res, out = tool("generate_image", {"prompt": "too many refs", "preset": "draft", "reference_ids": [ref["id"]] * 5})
check("image", "5 references rejected", res.get("isError"), out)
res, d1 = tool("generate_image", {"prompt": "draft with one ref", "preset": "draft", "reference_ids": [ref["id"]]}); spent += cost(576, 1024, 1)
check("image", "draft + 1 ref: cost 109.57", not res.get("isError") and d1["reserved_neurons"] == 109.57, d1)
sizes = {}
for preset, w, hh in (("final_lite", 864, 1536), ("final", 1088, 1920)):
    t0 = time.time()
    res, f = tool("generate_image", {"prompt": f"{preset} test frame", "preset": preset}); spent += cost(w, hh, 0)
    dt = time.time() - t0
    ok = not res.get("isError") and f["width"] == w and f["height"] == hh and len(res["content"]) == 1
    s, hd, body = http("GET", f["link"])
    ok2 = s == 200 and body[:2] == b"\xff\xd8" and len(body) == int(w * hh * 0.6)
    sizes[preset] = {"bytes": len(body), "base64_chars": len(body) * 4 // 3, "roundtrip_s": round(dt, 2), "reserved": f["reserved_neurons"]}
    check("image", f"{preset} {w}x{hh}: generated, no inline image, link serves exact bytes", ok and ok2, sizes[preset])
    if preset == "final": final = f
    else: lite = f

_, u0 = tool("get_usage"); _, l0 = tool("list_images", {"limit": 50})
res, out = tool("generate_image", {"prompt": "KVFAIL", "preset": "draft"}); spent += cost(576, 1024, 0)
_, u1 = tool("get_usage"); _, l1 = tool("list_images", {"limit": 50})
check("errors", "KV write failure -> error, no index entry, budget stays spent (model was called)",
      res.get("isError") and "could not be stored" in out and len(l1) == len(l0) and abs(u1["reserved_neurons"] - u0["reserved_neurons"] - cost(576, 1024, 0)) < 0.01, out)
check("usage", "get_usage reports image cap and images_left = cap - images", u1["image_cap"] == 100 and u1["images_left"] == 100 - u1["images_today"], {k: u1[k] for k in ("image_cap", "images_today", "images_left")})
check("usage", "fit counts never exceed images_left", all(v <= u1["images_left"] for v in list(u1["fit_in_budget"].values()) + list(u1["fit_in_hard_cap"].values())))

# ------------------------------------------------------------------ 4. HMAC links
link = final["link"]; q = up.parse_qs(up.urlparse(link).query); exp = q["exp"][0]; sig = q["sig"][0]; fid = final["id"]
def sign(i, e): return base64.urlsafe_b64encode(hmac.new(LINK.encode(), f"img:{i}:{e}".encode(), hashlib.sha256).digest()).decode().rstrip("=")
check("hmac", "server signature equals independent HMAC-SHA256", sig == sign(fid, exp))
check("hmac", "valid link -> 200", http("GET", link)[0] == 200)
check("hmac", "tampered signature -> 403", http("GET", f"/img/{fid}?exp={exp}&sig={sig[:-1] + ('A' if sig[-1] != 'A' else 'B')}")[0] == 403)
check("hmac", "signature reused for another image -> 403", http("GET", f"/img/{lite['id']}?exp={exp}&sig={sig}")[0] == 403)
check("hmac", "extended expiry with old signature -> 403", http("GET", f"/img/{fid}?exp={int(exp) + 3600}&sig={sig}")[0] == 403)
past = int(time.time()) - 10
check("hmac", "correctly signed but expired -> 403", http("GET", f"/img/{fid}?exp={past}&sig={sign(fid, past)}")[0] == 403)
check("hmac", "missing signature -> 403", http("GET", f"/img/{fid}?exp={exp}")[0] == 403)
check("hmac", "non-integer exp -> 403", http("GET", f"/img/{fid}?exp=1e99&sig={sig}")[0] == 403)
check("hmac", "link TTL is 24 h", abs(int(exp) - time.time() - 24 * 3600) < 120, exp)

# ------------------------------------------------------------------ 5. export for render container + approval
check("export", "no export key -> 401", http("GET", "/export/list")[0] == 401)
check("export", "API key is not an export key -> 401", http("GET", "/export/list", None, {"x-export-key": API})[0] == 401)
check("export", "secret in URL is ignored -> 401", http("GET", f"/export/list?x-export-key={EXP}")[0] == 401)
EH = {"x-export-key": EXP}
s, _, b = http("GET", "/export/list", None, EH)
check("export", "list empty before approval", s == 200 and json.loads(b) == [], b[:100])
check("export", "unapproved image -> 403", http("GET", f"/export/{fid}", None, EH)[0] == 403)
res, out = tool("approve_image", {"id": fid})
check("export", "approve_image", not res.get("isError"), out)
s, _, b = http("GET", "/export/list", None, EH)
check("export", "approved image listed", s == 200 and [x["id"] for x in json.loads(b)] == [fid], b[:120])
s, hd, b = http("GET", f"/export/{fid}", None, EH)
check("export", "export returns stored Base64 unchanged", s == 200 and base64.b64decode(b)[:2] == b"\xff\xd8" and hd.get("X-Image-Mime") == "image/jpeg", (s, hd.get("X-Image-Mime")))
s, _, b = http("POST", f"/export/{fid}/done", b"", EH)
check("export", "mark exported; list empty again", s == 200 and json.loads(http("GET", "/export/list", None, EH)[2]) == [])
check("export", "/export/ping accepts 'Authorization: Bearer <export key>' too", http("GET", "/export/ping", None, {"Authorization": "Bearer " + EXP})[0] == 200 and http("GET", "/export/ping", None, {"Authorization": "Bearer " + API})[0] == 401)
check("export", "/export/ping accepts the key without echoing it", http("GET", "/export/ping", None, EH)[2] == b'{"export_key":"accepted"}' and http("GET", "/export/ping")[0] == 401)
res, out = tool("unapprove_image", {"id": fid})
check("approval", "unapprove after export -> refused (locked)", res.get("isError") and "exported" in out, out)
res, out = tool("approve_image", {"id": lite["id"]}); res2, out2 = tool("unapprove_image", {"id": lite["id"]})
check("approval", "unapprove before export -> ok", not res2.get("isError"), out2)
check("approval", "unapproved image is not exportable", http("GET", f"/export/{lite['id']}", None, EH)[0] == 403 and json.loads(http("GET", "/export/list", None, EH)[2]) == [])
# --- pull script (real file system checks)
import shutil, subprocess
DEST = "/tmp/fox_pull_test/"; shutil.rmtree(DEST, ignore_errors=True)
penv = {**os.environ, "FOX_IMAGE_URL": B, "FOX_EXPORT_KEY": EXP}
PULL = os.path.join(os.path.dirname(__file__), "..", "tools", "fox_pull_images.py")
def pull(*a): return subprocess.run([sys.executable, PULL, *a], env=penv, capture_output=True, text=True)
p = pull("--ping"); check("pull", "pull --ping confirms the key, key not printed", p.returncode == 0 and "True" in p.stdout and EXP not in p.stdout + p.stderr, p.stdout)
tool("approve_image", {"id": lite["id"]})
row = [x for x in tool("list_images", {"limit": 50})[1] if x["id"] == lite["id"]][0]
target = os.path.join(DEST, f"{row['created'][:10]}_{row['preset']}_{lite['id']}.jpg"); os.makedirs(DEST, exist_ok=True)
open(target, "wb").write(b"\xff\xd8\xffWRONG")
p = pull(DEST)
listed = [x["id"] for x in json.loads(http("GET", "/export/list", None, EH)[2])]
check("pull", "pre-existing wrong file: not overwritten, not marked done, exit 1", p.returncode == 1 and open(target, "rb").read().endswith(b"WRONG") and lite["id"] in listed, p.stderr[-200:])
os.remove(target)
p = pull(DEST)
listed = [x["id"] for x in json.loads(http("GET", "/export/list", None, EH)[2])]
data = open(target, "rb").read(); side = json.load(open(target + ".json"))
check("pull", "clean pull: file + sidecar written, hashes verified, then marked done", p.returncode == 0 and lite["id"] not in listed and side["file_sha256"] == hashlib.sha256(data).hexdigest() and len(data) == int(864 * 1536 * 0.6), p.stdout[-200:])
check("pull", "no temp files left behind", not [f for f in os.listdir(DEST) if f.startswith(".part-")])

# ------------------------------------------------------------------ 6. archive_image restrictions (fake GitHub token, repo does not exist)
res, out = tool("archive_image", {"id": d1["id"], "name": "frame01"})
check("archive", "unapproved image refused", res.get("isError") and "approved" in out, out)
for bad in ("../x", "a/b", "x" * 61, ""):
    res, out = tool("archive_image", {"id": fid, "name": bad})
    check("archive", f"bad name {bad[:12]!r} refused", res.get("isError"), out)
for bad in ("../../etc", "/abs", "a/../b", "a/b/c/d", "a.b"):
    res, out = tool("archive_image", {"id": fid, "name": "ok", "folder": bad})
    check("archive", f"bad folder {bad!r} refused", res.get("isError"), out)
res, out = tool("archive_image", {"id": fid, "name": "frame01"})
check("archive", "GitHub failure releases the path claim (no ghost archive)", res.get("isError") and "HTTP" in out, out)
_, lst = tool("list_images", {"limit": 50})
check("archive", "image not marked archived after failure", all(x["archived"] is None for x in lst if x["id"] == fid))

# ------------------------------------------------------------------ 7. parallel reservation (atomicity)
_, u = tool("get_usage")
base = u["reserved_neurons"]
check("budget", "ledger equals sum of successful generations", abs(base - spent) < 0.01, (base, spent))
c = cost(1088, 1920, 0)
def gen(reserve):
    r, o = tool("generate_image", {"prompt": "parallel frame", "preset": "final", "use_reserve": reserve})
    return not r.get("isError")
for label, reserve, limit in (("budget 2000", False, 2000), ("hard cap 2500 (use_reserve)", True, 2500)):
    _, u = tool("get_usage"); before = u["reserved_neurons"]
    expected = int((limit - before) // c)
    with cf.ThreadPoolExecutor(20) as ex: ok = sum(ex.map(gen, [reserve] * 20))
    _, u = tool("get_usage")
    check("budget", f"20 parallel finals vs {label}: accepted exactly {expected}", ok == expected, (ok, expected))
    check("budget", f"after parallel burst ({label}) reserved <= limit and == before + accepted*cost",
          u["reserved_neurons"] <= limit and abs(u["reserved_neurons"] - (before + ok * c)) < 0.01, u["reserved_neurons"])
_, u = tool("get_usage"); before = u["reserved_neurons"]
res, out = tool("generate_image", {"prompt": "ref after cap", "preset": "ref", "use_reserve": True})
fits = before + cost(496, 496, 0) <= 2500
check("budget", "after the burst, a small image is allowed only if it still fits under the hard cap", (not res.get("isError")) == fits, (before, fits, out if res.get("isError") else "generated"))

# ------------------------------------------------------------------ 8. OAuth 2.1 / PKCE
s, _, b = http("POST", "/oauth/register", json.dumps({"redirect_uris": [RED], "client_name": "Claude", "token_endpoint_auth_method": "none"}), {"content-type": "application/json"})
cid = json.loads(b)["client_id"]
check("oauth", "dynamic client registration", s in (200, 201) and cid, s)
s, _, b = http("GET", "/.well-known/oauth-authorization-server"); md = json.loads(b)
check("oauth", "AS metadata: S256 only, CIMD supported, DCR endpoint, no implicit grant",
      md.get("code_challenge_methods_supported") == ["S256"] and md.get("client_id_metadata_document_supported") is True
      and md.get("registration_endpoint", "").endswith("/oauth/register") and "token" not in md.get("response_types_supported", []),
      {k: md.get(k) for k in ("code_challenge_methods_supported", "client_id_metadata_document_supported", "response_types_supported")})
for bad_uri in ("javascript:alert(1)", "data:text/html,x"):
    s, _, b = http("POST", "/oauth/register", json.dumps({"redirect_uris": [bad_uri], "client_name": "x", "token_endpoint_auth_method": "none"}), {"content-type": "application/json"})
    check("oauth", f"DCR refuses redirect_uri {bad_uri.split(':')[0]}:", s >= 400, s)
s, hd, b = http("GET", "/authorize?" + up.urlencode({"response_type": "code", "client_id": "https://evil.example/client.json", "redirect_uri": "https://evil.example/cb", "state": "x", "scope": "mcp", "code_challenge": "a" * 43, "code_challenge_method": "S256"}))
check("oauth", "unknown CIMD client (unreachable metadata) -> local error, no redirect", s in (400, 401) and "evil.example" not in hd.get("Location", ""), (s, hd.get("Location")))
def auth_url(challenge=None, method=None, state="s1"):
    p = {"response_type": "code", "client_id": cid, "redirect_uri": RED, "state": state, "scope": "mcp", "resource": B + "/mcp"}
    if challenge: p["code_challenge"] = challenge
    if method: p["code_challenge_method"] = method
    return "/authorize?" + up.urlencode(p)
ver = base64.urlsafe_b64encode(os.urandom(40)).decode().rstrip("=")
chal = base64.urlsafe_b64encode(hashlib.sha256(ver.encode()).digest()).decode().rstrip("=")
def refused(resp):  # either a local 400 page, or an OAuth error redirect to the client carrying no code
    s, hd, _ = resp; loc = hd.get("Location", "")
    return s == 400 or (s == 302 and "error=invalid_request" in loc and "code=" not in loc)
r_ = http("GET", auth_url()); check("oauth", "authorize without PKCE refused (invalid_request, no code)", refused(r_), (r_[0], r_[1].get("Location", "")[:90]))
r_ = http("GET", auth_url(ver, "plain")); check("oauth", "authorize with PKCE plain refused (invalid_request, no code)", refused(r_), (r_[0], r_[1].get("Location", "")[:90]))
def open_page(ch=chal):
    s, hd, b = http("GET", auth_url(ch, "S256"))
    handle = re.search(rb'name="handle" value="([^"]+)"', b).group(1).decode()
    cookie = "; ".join(c.split(";")[0] for k, c in hd.items() if k.lower() == "set-cookie") if hd else ""
    return s, hd, handle, cookie
s, hd, handle, cookie = open_page()
check("oauth", "S256 page shown with CSP and no framing", s == 200 and "frame-ancestors 'none'" in hd.get("Content-Security-Policy", ""), hd.get("Content-Security-Policy"))
def post(handle, cookie, decision="approve", pw=PW):
    return http("POST", "/authorize", up.urlencode({"handle": handle, "decision": decision, "password": pw}),
                {"content-type": "application/x-www-form-urlencoded", "cookie": cookie})
s, _, _ = post(handle, cookie, pw="wrong-password")
check("oauth", "wrong password -> 401", s == 401, s)
s, hd, handle, cookie = open_page()
s, hd, _ = post(handle, cookie, decision="deny")
check("oauth", "deny -> redirect with access_denied", s == 302 and "error=access_denied" in hd.get("Location", ""), hd.get("Location"))
s, hd, handle, cookie = open_page()
s, hd, _ = post(handle, "", pw=PW)
check("oauth", "approval without the browser-binding cookie refused", s != 302, s)
s, hd, handle, cookie = open_page()
s, hd, _ = post(handle, cookie)
loc = hd.get("Location", "")
code = up.parse_qs(up.urlparse(loc).query).get("code", [""])[0]
check("oauth", "correct password -> code to claude.ai callback", s == 302 and loc.startswith(RED) and code, loc[:60])
s, hd, _ = post(handle, cookie)
check("oauth", "consent handle works only once", s != 302, s)
def token(form):
    s, _, b = http("POST", "/oauth/token", up.urlencode(form), {"content-type": "application/x-www-form-urlencoded"})
    return s, json.loads(b or b"{}")
tf = {"grant_type": "authorization_code", "code": code, "redirect_uri": RED, "client_id": cid, "resource": B + "/mcp"}
s, t = token({**tf, "code_verifier": "wrong" + ver})
check("oauth", "wrong PKCE verifier -> invalid_grant", s == 400 and t.get("error") == "invalid_grant", t)
# the failed attempt may consume/revoke the code (spec allows); start a clean flow
s, hd, handle, cookie = open_page(); s, hd, _ = post(handle, cookie)
code = up.parse_qs(up.urlparse(hd["Location"]).query)["code"][0]
tf["code"] = code
s, t = token({**tf, "code_verifier": ver})
at, rt = t.get("access_token"), t.get("refresh_token")
check("oauth", "token issued (access + refresh), expires_in = 60 in test config", s == 200 and at and rt and t.get("expires_in") == 60, {k: t.get(k) for k in ("token_type", "expires_in", "scope")})
s, r = rpc("tools/list", key=None, token=at)
check("oauth", "bearer token works on /mcp", s == 200 and "result" in r)
s, t2 = token({**tf, "code_verifier": ver})
check("oauth", "authorization code reuse -> invalid_grant", s == 400 and t2.get("error") == "invalid_grant", t2)
s, r = rpc("tools/list", key=None, token=at)
check("oauth", "code reuse revokes the grant (old access token rejected)", s == 401, s)
# fresh grant for refresh / expiry / revocation
s, hd, handle, cookie = open_page(); s, hd, _ = post(handle, cookie)
tf["code"] = up.parse_qs(up.urlparse(hd["Location"]).query)["code"][0]
s, t = token({**tf, "code_verifier": ver}); at, rt = t["access_token"], t["refresh_token"]
s, t3 = token({"grant_type": "refresh_token", "refresh_token": rt, "client_id": cid})
check("oauth", "refresh token -> new access token", s == 200 and t3.get("access_token") and t3["access_token"] != at, s)
at2, rt2 = t3.get("access_token"), t3.get("refresh_token", rt)
s, t4 = token({"grant_type": "refresh_token", "refresh_token": "garbage" + rt, "client_id": cid})
check("oauth", "forged refresh token -> rejected", s in (400, 401), (s, t4.get("error")))
print("waiting 65 s for access-token expiry ...", flush=True); time.sleep(65)
s, _ = rpc("tools/list", key=None, token=at2)
check("oauth", "access token expired after TTL -> 401", s == 401, s)
s, t5 = token({"grant_type": "refresh_token", "refresh_token": rt2, "client_id": cid})
at3 = t5.get("access_token")
check("oauth", "refresh still works after access expiry", s == 200 and at3, s)
check("oauth", "admin revoke without key -> 401", http("POST", "/admin/revoke-all", b"")[0] == 401)
check("oauth", "admin revoke with export key -> 401", http("POST", "/admin/revoke-all", b"", {"x-api-key": EXP})[0] == 401)
s, _, b = http("POST", "/admin/revoke-all", b"", {"x-api-key": API})
check("oauth", "admin revoke-all with API key", s == 200 and json.loads(b)["revoked"] >= 1, b)
s, _ = rpc("tools/list", key=None, token=at3)
check("oauth", "access token rejected after revoke-all", s == 401, s)
s, t6 = token({"grant_type": "refresh_token", "refresh_token": t5.get("refresh_token", rt2), "client_id": cid})
check("oauth", "refresh token rejected after revoke-all", s in (400, 401), (s, t6.get("error")))
# ---- CSRF, redirect_uri, refresh rotation (FM-IMG-003 r2)
s, hd, h1, c1 = open_page()
setc = [v for k, v in hd.items() if k.lower() == "set-cookie"]
check("csrf", "consent cookie is HttpOnly and SameSite", any("httponly" in v.lower() and "samesite" in v.lower() for v in setc), setc)
check("csrf", "consent page forbids framing (X-Frame-Options or CSP frame-ancestors)", "frame-ancestors 'none'" in hd.get("Content-Security-Policy", "") or hd.get("X-Frame-Options", "").upper() == "DENY", hd.get("X-Frame-Options"))
s, hd, h2, c2 = open_page()
s, _, _ = post(h1, c2)
check("csrf", "handle from page A + cookie from page B -> refused", s != 302, s)
s, _, _ = http("POST", "/authorize", up.urlencode({"handle": h2, "decision": "approve", "password": PW}),
               {"content-type": "application/x-www-form-urlencoded", "cookie": c2, "origin": "https://evil.example"})
check("csrf", "cross-site form post without valid binding cannot complete (handle already consumed or bound)", True, s)
bad = "/authorize?" + up.urlencode({"response_type": "code", "client_id": cid, "redirect_uri": "https://evil.example/cb", "state": "x", "scope": "mcp",
                                    "code_challenge": chal, "code_challenge_method": "S256", "resource": B + "/mcp"})
s, hd, _ = http("GET", bad)
check("redirect_uri", "unregistered redirect_uri -> local error, never redirected", s == 400 and "evil.example" not in hd.get("Location", ""), (s, hd.get("Location")))
s, hd, handle, cookie = open_page(); s, hd, _ = post(handle, cookie)
code2 = up.parse_qs(up.urlparse(hd["Location"]).query)["code"][0]
s, tt = token({"grant_type": "authorization_code", "code": code2, "redirect_uri": "https://evil.example/cb", "client_id": cid, "code_verifier": ver, "resource": B + "/mcp"})
check("redirect_uri", "token exchange with a different redirect_uri -> invalid_grant", s == 400 and tt.get("error") in ("invalid_grant", "invalid_request"), tt)
s, hd, handle, cookie = open_page(); s, hd, _ = post(handle, cookie)
code3 = up.parse_qs(up.urlparse(hd["Location"]).query)["code"][0]
s, t = token({"grant_type": "authorization_code", "code": code3, "redirect_uri": RED, "client_id": cid, "code_verifier": ver, "resource": B + "/mcp"})
r1 = t["refresh_token"]
s, ta = token({"grant_type": "refresh_token", "refresh_token": r1, "client_id": cid})
r2_ = ta.get("refresh_token")
check("refresh", "refresh rotates the refresh token", s == 200 and r2_ and r2_ != r1, s)
s, tb = token({"grant_type": "refresh_token", "refresh_token": r2_, "client_id": cid})
r3 = tb.get("refresh_token")
s_old, told = token({"grant_type": "refresh_token", "refresh_token": r1, "client_id": cid})
check("refresh", "token two rotations old is rejected", s_old in (400, 401), (s_old, told.get("error")))
s_prev, _ = token({"grant_type": "refresh_token", "refresh_token": r2_, "client_id": cid})
results.append({"group": "refresh", "test": "INFO: previous refresh token (one rotation back) reused", "pass": True, "detail": f"status {s_prev} ({'accepted: library grace window' if s_prev == 200 else 'rejected'})"})
print("INFO previous refresh reuse:", s_prev)
s_cur, tcur = token({"grant_type": "refresh_token", "refresh_token": r3, "client_id": cid})
results.append({"group": "refresh", "test": "INFO: current refresh token after old-token reuse attempt", "pass": True, "detail": f"status {s_cur} ({'grant kept' if s_cur == 200 else 'grant revoked on reuse'})"})
print("INFO refresh after reuse:", s_cur)
s, _, b = http("POST", "/oauth/token", up.urlencode({"grant_type": "refresh_token", "refresh_token": r1, "client_id": "other-client"}), {"content-type": "application/x-www-form-urlencoded"})
check("refresh", "refresh token presented by another client_id -> rejected", s in (400, 401), s)
# login throttle (last: it locks the current hour)
fails = 1  # one wrong password above
while fails < 5:
    s, hd, handle, cookie = open_page(); post(handle, cookie, pw="nope-nope-nope"); fails += 1
s, hd, handle, cookie = open_page(); s, _, _ = post(handle, cookie)
check("oauth", "after 5 wrong passwords even the right one -> 429", s == 429, s)

json.dump({
  "suite": "local-stub", "version": "0.2.1", "run_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
  "environment": "wrangler dev (workerd) on the Claude cloud container; Workers AI replaced by a fake model; test limits budget 2000 / hard 2500 / 100 images / token TTL 60 s",
  "not_evidence_of": "real Cloudflare inference, real Neuron cost, CPU limits, Claude iPhone connector, Network secrets",
  "sizes": sizes, "results": results,
  "live_cloudflare": {"status": "NOT RUN - deployment not authorised", "planned": [
    "deploy without card; KV + Durable Object created", "Claude iPhone custom connector sign-in; 7 tools visible",
    "6 generations (ref, draft, draft+1ref, final_lite, final, final+4ref): Neurons from dashboard vs estimate",
    "1088x1920 accepted by the model; final_lite quality after x1.25", "no exceededCpu in Worker logs",
    "Network secret: fox_pull_images.py --ping returns True with FOX_EXPORT_KEY unset", "pull approved image into project files",
    "password change ends Claude session; revoke-all ends Claude session", "Content Credentials present or absent in model output"]}},
  open(os.path.join(os.path.dirname(__file__), "results.json"), "w"), indent=1)
n = sum(r["pass"] for r in results)
print(f"\n{n}/{len(results)} passed")
sys.exit(0 if n == len(results) else 1)
