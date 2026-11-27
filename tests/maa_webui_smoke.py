import http.cookiejar
import json
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPCookieProcessor


base = sys.argv[1].rstrip("/")
cookies = http.cookiejar.CookieJar()
client = build_opener(HTTPCookieProcessor(cookies))


def call(path, method="GET", body=None, expected=200):
    headers = {"Origin": base}
    token = next((cookie.value for cookie in cookies if cookie.name == "mc_csrf"), None)
    if token:
        headers["X-CSRF-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = Request(base + path, data=data, headers=headers, method=method)
    try:
        response = client.open(request, timeout=5)
    except HTTPError as exc:
        response = exc
    with response:
        assert response.code == expected, (path, response.code, response.read())
        return response.read()


for attempt in range(30):
    try:
        assert b'<div id="app">' in call("/")
        break
    except (URLError, ConnectionResetError):
        if attempt == 29:
            raise
        time.sleep(1)

path = "/api/v1/admin/automation"
assert json.loads(call("/api/v1/setup"))["required"]
call(path, expected=401)
call("/api/v1/setup", "POST", {"username": "maa-smoke", "password": "local-smoke-test-only"})
rule = json.loads(call(path))
assert rule["enabled"] is False
rule.update(daily_at="06:30", protect_containers=["backup"])
assert json.loads(call(path, "PUT", rule)) == rule
assert json.loads(call(path)) == rule
call(path + "/run", "POST", expected=409)
call(path + "/log", expected=503)
print("MAA WebUI smoke passed: static page, authentication, rule persistence, disconnected SSH responses")
