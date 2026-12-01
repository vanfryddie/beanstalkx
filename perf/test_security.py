"""Sign-in in production: what a review found, and that it stays fixed.

1. The manual login (type a login, pick a role — admin included) was live
   wherever the ALB's signed header was absent, so anyone reaching the
   instance directly could sign in as anyone.
2. Sessions were signed with the literal "dev-secret-change-me" unless
   SECRET_KEY was set, and a session carries the login and role.
3. The ALB token's signature was checked, but not which load balancer
   signed it — every ALB in a region signs with the same key.
4. Switching site checked only that the site existed.

Production settings are read when the app is imported, so each case runs
in a process of its own with its own environment.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
fails = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  " + str(detail)) if detail and not cond else ""))
    if not cond:
        fails.append(name)


def run(code, **env):
    e = {k: v for k, v in os.environ.items() if k not in ("RDS_HOSTNAME", "LDIS_ENV", "LDIS_ALB_ARN", "SECRET_KEY",
                                                           "RDS_PASSWORD", "LDIS_ALLOW_MANUAL_LOGIN")}
    e.update(env)
    out = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {ROOT!r})\n" + code],
                         capture_output=True, text=True, env=e, cwd=ROOT)
    lines = [ln for ln in out.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        print(out.stderr[-2000:])
        return {}
    return json.loads(lines[-1])


PROD = {"LDIS_ENV": "production", "RDS_PASSWORD": "a-database-password",
        "LDIS_ALB_ARN": "arn:aws:elasticloadbalancing:eu-west-1:111:loadbalancer/app/ldis/abc"}

LOGIN = """
import json, application as A
c = A.application.test_client()
r = c.post("/", data={"login_id": "intruder", "role": "admin"})
with c.session_transaction() as s:
    after_post = s.get("login")
page = A.application.test_client().get("/").get_data(as_text=True)
c2 = A.application.test_client()
with c2.session_transaction() as s:
    s["login"], s["role"], s["auth_source"] = "intruder", "admin", "manual"
r2 = c2.get("/overview")
with c2.session_transaction() as s:
    kept = s.get("login")
print(json.dumps({"post": r.status_code, "after_post": after_post, "form": 'name="login_id"' in page,
                  "kept": kept, "secret": A.application.secret_key, "warnings": A.SECURITY_WARNINGS}))
"""

print("1. Local development is unchanged")
dev = run(LOGIN)
check("the manual login still signs someone in", dev.get("after_post") == "intruder" and dev.get("form"), dev)

print("\n2. Production: the manual login is off")
prod = run(LOGIN, **PROD)
check("the form is not offered", prod.get("form") is False, prod)
check("a posted login is refused and signs nobody in", prod.get("after_post") is None, prod)
check("a manual session from before is cleared on its next request", prod.get("kept") is None, prod)
check("it can be turned back on deliberately, and the page then warns admins",
      run(LOGIN, LDIS_ALLOW_MANUAL_LOGIN="1", **PROD).get("after_post") == "intruder"
      and any("manual login is switched on" in w for w in run(LOGIN, LDIS_ALLOW_MANUAL_LOGIN="1", **PROD).get("warnings", [])))

print("\n3. Production: the session key")
check("it is never the development default", prod.get("secret") not in (None, "dev-secret-change-me"))
again = run(LOGIN, **PROD)
check("derived from the database password, it is the same in every worker and after a restart",
      again.get("secret") == prod.get("secret"))
check("SECRET_KEY wins when it is set", run(LOGIN, SECRET_KEY="set-in-eb", **PROD).get("secret") == "set-in-eb")
check("and an admin is told to set it", any("SECRET_KEY is not set" in w for w in prod.get("warnings", [])))

print("\n4. Which load balancer signed the token")
SIGNER = """
import json, jwt, time, oidc_auth as O
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
key = ec.generate_private_key(ec.SECP256R1())
O._get_alb_public_key = lambda kid: key.public_key()
def token(signer, kid="abc-123"):
    return jwt.encode({"sub": "someone", "exp": int(time.time()) + 60}, key, algorithm="ES256",
                      headers={"kid": kid, "signer": signer})
ours = O.EXPECTED_SIGNER
print(json.dumps({"ours": bool(O.decode_oidc_header(token(ours))),
                  "theirs": bool(O.decode_oidc_header(token("arn:aws:elasticloadbalancing:eu-west-1:999:loadbalancer/app/evil/x"))),
                  "bad_kid": bool(O.decode_oidc_header(token(ours, kid="../../evil")))}))
"""
sig = run(SIGNER, **PROD)
check("a token signed by this site's load balancer is accepted", sig.get("ours") is True, sig)
check("one signed by any other load balancer is refused", sig.get("theirs") is False, sig)
check("a key id that is not AWS's shape is refused before it reaches a URL", sig.get("bad_kid") is False, sig)

print("\n5. Switching site needs a role there")
SITES = """
import json, db, application as A
db.init_global_db()
if not db.get_site("ZQ85"):
    db.create_site("ZQ85", "Security scratch", "EU", "test")
db.set_current_site("ZQ85"); db.init_db()
conn = db.get_db(); conn.execute("DELETE FROM user_roles WHERE login = ?", ("zqvisitor",)); conn.commit(); conn.close()
db.set_current_site("SCN2")
c = A.application.test_client()
with c.session_transaction() as s:
    s["login"], s["role"], s["auth_source"] = "zqvisitor", "am", "manual"
r = c.post("/site/switch", data={"site_code": "ZQ85"}, follow_redirects=True)
with c.session_transaction() as s:
    refused = s.get("site") != "ZQ85"
with A.application.test_request_context("/"):
    from flask import session
    session["ldap_groups"] = []
    db.set_current_site("SCN2")
    allowed_before = A._may_use_site("zqvisitor", "ZQ85")
    site_after = db.get_current_site()
db.set_current_site("ZQ85")
db.set_user_role("zqvisitor", "am", assigned_by="test")
db.set_current_site("SCN2")
with A.application.test_request_context("/"):
    from flask import session
    session["ldap_groups"] = []
    allowed_after = A._may_use_site("zqvisitor", "ZQ85")
db.set_current_site("ZQ85")
conn = db.get_db(); conn.execute("DELETE FROM user_roles WHERE login = ?", ("zqvisitor",)); conn.commit(); conn.close()
db.set_current_site("SCN2")
print(json.dumps({"refused": refused, "allowed_before": allowed_before, "allowed_after": allowed_after,
                  "site_after": site_after, "message": "no role at ZQ85" in r.get_data(as_text=True)}))
"""
st = run(SITES)
check("someone with no role at a site cannot switch to it, and is told why", st.get("refused") and st.get("message")
      and st.get("allowed_before") is False, st)
check("with a role there, they can", st.get("allowed_after") is True, st)
check("and checking puts the request's own site back", st.get("site_after") == "SCN2", st)

print("\n" + "=" * 62)
if fails:
    print(f"{len(fails)} SECURITY CHECK(S) FAILED")
    for name in fails:
        print("  -", name)
    sys.exit(1)
print("ALL SECURITY CHECKS PASSED")
