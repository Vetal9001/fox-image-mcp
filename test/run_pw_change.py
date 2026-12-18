#!/usr/bin/env python3
"""Password-change revocation test. Phase 1: sign in with the current OWNER_PASSWORD and save tokens.
Restart wrangler dev with a different OWNER_PASSWORD (same local state). Phase 2: old access and refresh
tokens must stop working; sign-in with the new password must work. Usage: run_pw_change.py 1|2"""
import json, os, sys
sys.argv_phase = sys.argv[1]
import importlib.util
here = os.path.dirname(__file__)
spec = importlib.util.spec_from_file_location("t", os.path.join(here, "oauth_helpers.py")); h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
st = "/tmp/pw_change_state.json"
if sys.argv[1] == "1":
    cid, at, rt = h.login()
    s, r = h.rpc_tok(at)
    print("phase1 token works:", s == 200)
    json.dump({"cid": cid, "at": at, "rt": rt}, open(st, "w"))
else:
    d = json.load(open(st))
    s1, _ = h.rpc_tok(d["at"])
    s2, t = h.token({"grant_type": "refresh_token", "refresh_token": d["rt"], "client_id": d["cid"]})
    cid, at, rt = h.login()
    s3, _ = h.rpc_tok(at)
    res = [("old access token -> 401 after password change", s1 == 401, s1),
           ("old refresh token -> rejected after password change", s2 in (400, 401), s2),
           ("sign-in with the new password works", s3 == 200, s3)]
    for n, ok, det in res: print(("PASS " if ok else "FAIL ") + n, det)
    out = os.path.join(here, "results.json"); R = json.load(open(out))
    R["results"] += [{"group": "password-change", "test": n, "pass": ok, "detail": str(det)} for n, ok, det in res]
    json.dump(R, open(out, "w"), indent=1)
