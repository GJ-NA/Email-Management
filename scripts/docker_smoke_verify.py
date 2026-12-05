#!/usr/bin/env python3
"""End-to-end smoke test against a live Docker container running Gunicorn."""

from __future__ import annotations

import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.request


BASE_URL = os.environ.get("SMOKE_BASE_URL", "http://127.0.0.1:5000").rstrip("/")
PASSWORD = os.environ.get("SMOKE_LOGIN_PASSWORD", "SmokeTestStrong#2026")
MODE = sys.argv[1] if len(sys.argv) > 1 else "full"
TOKEN_OUT_PATH = os.environ.get("SMOKE_SHARE_TOKEN_FILE", "/tmp/smoke_share_token.txt")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def make_opener(cookie_jar: http.cookiejar.CookieJar | None = None):
    handlers = [NoRedirect()]
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    return urllib.request.build_opener(*handlers)


def request(
    opener,
    method: str,
    path: str,
    *,
    json_body=None,
    headers: dict[str, str] | None = None,
):
    url = f"{BASE_URL}{path}"
    req_headers = dict(headers or {})
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()


def run_full_smoke() -> None:
    anon = make_opener()
    jar = http.cookiejar.CookieJar()
    authed = make_opener(jar)

    # 1. Login page & security headers
    status, hdrs, body = request(anon, "GET", "/login")
    assert status == 200, f"GET /login expected 200, got {status}"
    assert hdrs.get("x-content-type-options") == "nosniff", hdrs
    assert hdrs.get("x-frame-options") == "DENY", hdrs
    assert hdrs.get("referrer-policy") == "no-referrer", hdrs
    assert "default-src 'self'" in hdrs.get("content-security-policy", ""), hdrs
    assert "no-store" in hdrs.get("cache-control", ""), hdrs
    print("[PASS] 1. GET /login + full security headers")

    # 2. Anonymous index redirects to /login
    status, hdrs, _ = request(anon, "GET", "/")
    assert status == 302 and "/login" in hdrs.get("location", ""), (status, hdrs)
    print("[PASS] 2. Anonymous / redirects to /login")

    # 3. Wrong login fails, valid login succeeds & sets session cookie
    status, _, raw = request(authed, "POST", "/login", json_body={"password": "wrong-password"})
    assert status == 200 and json.loads(raw)["success"] is False, (status, raw)
    status, _, raw = request(authed, "POST", "/login", json_body={"password": PASSWORD})
    assert status == 200 and json.loads(raw)["success"] is True, (status, raw)
    assert len(jar) > 0, "Expected session cookie after login"
    print("[PASS] 3. POST /login authentication & session cookie")

    # 4. CSRF token & workbench HTML/CSS/DOMPurify 3.5.1
    status, _, raw = request(authed, "GET", "/api/csrf-token")
    assert status == 200, status
    csrf_payload = json.loads(raw)
    csrf_token = csrf_payload.get("csrf_token") or ""
    assert csrf_token and csrf_payload.get("csrf_disabled") is False, csrf_payload
    csrf_headers = {"X-CSRFToken": csrf_token}

    status, _, idx_body = request(authed, "GET", "/")
    assert status == 200 and b"purify.min.js" in idx_body, status
    status, _, css_body = request(authed, "GET", "/assets/index.css")
    assert status == 200 and len(css_body) > 1000, status
    status, _, purify_body = request(authed, "GET", "/static/js/vendor/purify.min.js")
    assert status == 200 and b"3.5.1" in purify_body, status
    print("[PASS] 4. CSRF token + workbench assets + DOMPurify 3.5.1")

    # 5. CSRF enforcement + SSRF private proxy blocking + valid group creation
    status, _, raw = request(authed, "POST", "/api/groups", json_body={"name": "no-csrf-grp"})
    assert status == 400 and json.loads(raw).get("csrf_error") is True, (status, raw)

    status, _, raw = request(
        authed,
        "POST",
        "/api/groups",
        json_body={"name": "ssrf-grp", "proxy_url": "http://127.0.0.1:7890"},
        headers=csrf_headers,
    )
    assert status == 400 and json.loads(raw)["success"] is False, (status, raw)

    status, _, raw = request(
        authed,
        "POST",
        "/api/groups",
        json_body={"name": "DockerSmokeGroup", "color": "#0284c7"},
        headers=csrf_headers,
    )
    group_data = json.loads(raw)
    assert status == 200 and group_data["success"] is True, (status, group_data)
    group_id = group_data["group_id"]
    print(f"[PASS] 5. CSRF enforced, SSRF blocked, created group id={group_id}")

    # 6. Add account into host-mounted SQLite DB
    status, _, raw = request(
        authed,
        "POST",
        "/api/accounts",
        json_body={
            "account_string": "smoke-user@outlook.com----pass123----smoke-client-id----smoke-refresh-token",
            "group_id": group_id,
            "provider": "outlook",
        },
        headers=csrf_headers,
    )
    add_data = json.loads(raw)
    assert status == 200 and add_data["success"] is True and add_data["added_count"] == 1, (status, add_data)

    status, _, raw = request(authed, "GET", f"/api/accounts?group_id={group_id}")
    accounts_data = json.loads(raw)
    assert status == 200 and len(accounts_data["accounts"]) == 1, (status, accounts_data)
    account_id = accounts_data["accounts"][0]["id"]
    print(f"[PASS] 6. Account persisted in mounted SQLite DB (id={account_id})")

    # 7. Share link creation, anonymous access, and IMAP ID validation
    status, _, raw = request(
        authed,
        "POST",
        "/api/email-shares",
        json_body={"account_id": account_id, "duration_minutes": 60},
        headers=csrf_headers,
    )
    share_data = json.loads(raw)
    assert status == 200 and share_data["success"] is True, (status, share_data)
    share_token = share_data["share"]["share_url"].rstrip("/").split("/")[-1]
    with open(TOKEN_OUT_PATH, "w", encoding="utf-8") as fh:
        fh.write(share_token)

    status, hdrs, share_html = request(anon, "GET", f"/share/email/{share_token}")
    assert status == 200 and b"shareEmailList" in share_html and "no-store" in hdrs.get("cache-control", ""), status
    status, _, raw = request(anon, "GET", f"/api/share/email/{share_token}/status")
    assert status == 200 and json.loads(raw)["email"] == "smoke-user@outlook.com", (status, raw)
    status, _, _ = request(anon, "GET", f"/api/share/email/{share_token}/email/1%20BODY[TEXT]?folder=inbox&method=imap")
    assert status == 400, f"Expected 400 on malicious IMAP id, got {status}"
    print("[PASS] 7. Share link page/API + invalid message ID rejection")

    # 8. GET CSRF-sensitive endpoints blocked (405); POST SSE ticket works
    for path in ("/logout", "/api/accounts/refresh-all", "/api/accounts/refresh-failed-stream", "/api/accounts/trigger-scheduled-refresh"):
        status, _, _ = request(authed, "GET", path)
        assert status == 405, f"GET {path} expected 405, got {status}"

    status, _, raw = request(authed, "POST", "/api/accounts/refresh-all", headers=csrf_headers)
    init_data = json.loads(raw)
    assert status == 200 and init_data["success"] is True and init_data["stream_url"].startswith("/api/accounts/refresh-stream/"), (status, init_data)
    print("[PASS] 8. GET logout/refresh blocked (405) + POST refresh ticket works")

    # 9. Export secondary verify + POST export + one-time token consumption
    status, _, raw = request(
        authed,
        "POST",
        "/api/export/verify",
        json_body={"password": PASSWORD},
        headers=csrf_headers,
    )
    verify_token = json.loads(raw)["verify_token"]
    status, _, export_txt = request(
        authed,
        "POST",
        "/api/accounts/export",
        json_body={"verify_token": verify_token},
        headers=csrf_headers,
    )
    assert status == 200 and b"smoke-user@outlook.com" in export_txt, (status, export_txt)
    status, _, _ = request(
        authed,
        "POST",
        "/api/accounts/export",
        json_body={"verify_token": verify_token},
        headers=csrf_headers,
    )
    assert status == 401, f"Reused verify_token expected 401, got {status}"
    print("[PASS] 9. Export secondary verification & one-time POST export")

    # 10. External API default CORS closed + query redaction probe
    status, hdrs, _ = request(
        anon,
        "GET",
        "/api/external/accounts?api_key=SmokeSecretLeakProbe999",
        headers={"Origin": "https://evil.example"},
    )
    assert status == 403 and "access-control-allow-origin" not in hdrs, (status, hdrs)
    print("[PASS] 10. External API CORS closed by default & key probe logged")

    # 11. POST /logout invalidates session
    status, _, raw = request(
        authed,
        "POST",
        "/logout",
        headers={**csrf_headers, "Accept": "application/json"},
    )
    assert status == 200 and json.loads(raw)["success"] is True, (status, raw)
    status, _, _ = request(authed, "GET", "/api/groups")
    assert status == 401, f"Expected 401 after logout, got {status}"
    print("[PASS] 11. POST /logout invalidates session")


def run_restart_persistence_check() -> None:
    jar = http.cookiejar.CookieJar()
    authed = make_opener(jar)
    status, _, raw = request(authed, "POST", "/login", json_body={"password": PASSWORD})
    assert status == 200 and json.loads(raw)["success"] is True, (status, raw)

    status, _, raw = request(authed, "GET", "/api/groups")
    groups = json.loads(raw).get("groups", [])
    assert any(g.get("name") == "DockerSmokeGroup" for g in groups), groups

    status, _, raw = request(authed, "GET", "/api/accounts")
    accounts = json.loads(raw).get("accounts", [])
    assert any(a.get("email") == "smoke-user@outlook.com" for a in accounts), accounts
    print("[PASS] 12. Data persisted cleanly across container restart")


if __name__ == "__main__":
    if MODE == "persistence":
        run_restart_persistence_check()
    else:
        run_full_smoke()
