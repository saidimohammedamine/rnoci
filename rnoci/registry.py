"""A small client for the registry that the gateway stands in front of."""

import base64
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

from rnoci.common import NAME

HEADERS_TO_KEEP = {"content-type", "content-length", "docker-content-digest", "location",
                   "link", "oci-subject", "oci-filters-applied"}

NO_ACCESS = json.dumps({"errors": [{"code": "DENIED", "message":
    "the registry does not allow this for the gateway's account, check its login and permissions"}]}).encode()


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Harbor can redirect a download to other storage. Do not send the password there."""

    def redirect_request(self, request, file, code, message, headers, new_url):
        redirected = super().redirect_request(request, file, code, message, headers, new_url)
        old_host = urllib.parse.urlsplit(request.full_url).netloc
        new_host = urllib.parse.urlsplit(new_url).netloc
        if redirected and new_host != old_host:
            redirected.remove_header("Authorization")
        return redirected


class Registry:
    """Works without a login, with a password, or with the tokens that Harbor uses."""

    def __init__(self, url, user=None, password=None, ca_file=None):
        self.url = url.rstrip("/")
        self.password_header = None
        if user:
            credentials = f"{user}:{password or ''}".encode()
            self.password_header = "Basic " + base64.b64encode(credentials).decode()
        self.logins = {}                     # (repository, read or write) -> Authorization header

        tls = ssl.create_default_context(cafile=ca_file)
        self.browser = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), SafeRedirect(), urllib.request.HTTPSHandler(context=tls))

    def request(self, method, url, headers=None, body=None, length=None, limit=None):
        """Send one request and return (status, headers, body). Logs in when the registry asks."""
        if url.startswith("/"):
            url = self.url + url
        login = self._login_key(method, url)

        answer = self._send(method, url, headers, body, length, limit, login)
        status, answer_headers, _ = answer
        if status == 401:
            self.logins[login] = self._log_in(answer_headers.get("www-authenticate", ""))
            if self.logins[login]:
                answer = self._send(method, url, headers, body, length, limit, login)
            if answer[0] == 401:
                # Docker would take a 401 as a question about its own login, and it has none here.
                return 403, {"content-type": "application/json"}, NO_ACCESS
        return answer

    def upload_blob(self, repo, digest, path):
        status, headers, body = self.request("POST", f"/v2/{repo}/blobs/uploads/", body=b"")
        if status != 202:
            return status, headers, body

        location = urllib.parse.urljoin(self.url + "/", headers["location"])
        separator = "&" if "?" in location else "?"
        location += separator + urllib.parse.urlencode({"digest": digest})
        with open(path, "rb") as file:
            return self.request("PUT", location, {"Content-Type": "application/octet-stream"},
                                body=file, length=os.path.getsize(path))

    def _send(self, method, url, headers, body, length, limit, login):
        if hasattr(body, "seek"):
            body.seek(0)                     # a second try starts at the beginning of the file
        request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        if length is not None:
            request.add_header("Content-Length", str(length))
        if self.logins.get(login):
            request.add_header("Authorization", self.logins[login])

        try:
            response = self.browser.open(request, timeout=300)
        except urllib.error.HTTPError as error:
            response = error                 # 404 and friends are answers too
        with response:
            if response.status == 401:
                return 401, {"www-authenticate": response.headers.get("WWW-Authenticate", "")}, b""
            kept = {name.lower(): value for name, value in response.headers.items()
                    if name.lower() in HEADERS_TO_KEEP}
            if method == "HEAD":
                return response.status, kept, b""
            data = response.read(limit + 1 if limit else None)
            if limit and len(data) > limit:
                return 502, {}, b"the registry sent more than was asked for"
            return response.status, kept, data

    @staticmethod
    def _login_key(method, url):
        repo = re.search(rf"/v2/({NAME})/(?:blobs|manifests|tags|referrers)/", url)
        access = "read" if method in ("GET", "HEAD") else "write"
        return (repo.group(1) if repo else "", access)

    def _log_in(self, challenge):
        """Turn the registry's WWW-Authenticate header into an Authorization header."""
        scheme, _, rest = challenge.partition(" ")
        if scheme.lower() == "basic":
            return self.password_header
        if scheme.lower() != "bearer":
            return None

        fields = dict(re.findall(r'(\w+)="([^"]*)"', rest))
        if "realm" not in fields:
            return None
        query = {name: fields[name] for name in ("service", "scope") if name in fields}
        request = urllib.request.Request(fields["realm"] + "?" + urllib.parse.urlencode(query))
        if self.password_header:
            request.add_header("Authorization", self.password_header)
        try:
            with self.browser.open(request, timeout=30) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                return None                  # wrong user or password
            raise
        return "Bearer " + (answer.get("token") or answer["access_token"])
