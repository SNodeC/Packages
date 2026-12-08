"""Signed workflow documents, workflow callbacks, and package identities."""

import hashlib
import hmac
import json
import os
import re
import subprocess
import time
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

NAME = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}"
NATIVE_NAME = r"[A-Za-z0-9_][A-Za-z0-9_.+~-]{0,239}"
COMMIT = r"[0-9a-f]{40}"
DIGEST = r"[0-9a-f]{64}"
FAMILIES = {"deb", "rpm", "ipk", "apk"}
TRANSPORT_ERRORS = (URLError, TimeoutError, ConnectionError, IncompleteRead)


def require(condition, message):
    if not condition:
        raise ValueError(message)
    return None


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def positive(value):
    return type(value) is int and value > 0


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def capture(*args, **kwargs):
    return run(*args, capture_output=True, text=True, **kwargs).stdout.strip()


def digest(path):
    with Path(path).open("rb") as stream:
        value = hashlib.file_digest(stream, "sha256").hexdigest()
    return value


def read_json(path):
    return json.loads(Path(path).read_bytes())


def write_json(path, data):
    Path(path).write_text(json.dumps(data, separators=(",", ":")) + "\n")
    return None


def fetch(url, destination, *, sdk=False):
    with Path(destination).open("wb") as stream:
        started = time.monotonic()
        try:
            with urlopen(url, timeout=120 if sdk else 60) as response:
                for block in iter(lambda: response.read1(1024 * 1024), b""):
                    stream.write(block)
        finally:
            if sdk:
                uri = urlsplit(url)
                print(f"SDK attempt {uri.hostname}{uri.path} {time.monotonic() - started:.2f}s {stream.tell()} bytes", flush=True)
    return None


def retry(operation, transient):
    for delay in (1, 4, 16, None):
        try:
            result = operation()
        except TRANSPORT_ERRORS as error:
            if delay is None or (isinstance(error, HTTPError) and not transient(error.code)):
                raise
            time.sleep(delay)
        else:
            break
    return result


def resolved_packages(declaration, target):
    family = "openwrt" if target["family"] in ("ipk", "apk") else target["family"]
    lists = declaration.get("build_dependencies", {})
    selector = f'{family}@{target["distribution"]}-{target["release"]}'
    return lists.get(family, []) + lists.get(selector, []) + lists.get(f'{selector}-{target["arch"]}', [])


def release(unit, target):
    value = str(unit["revision"])
    if target["family"] == "deb":
        value += "~" + target["codename"]
    elif target["family"] == "rpm":
        value += "." + target["disttag"]
    return value


def version(unit, target):
    marker = "-r" if target["family"] in ("ipk", "apk") else "-"
    return unit["version"] + marker + release(unit, target)


def namespace(target):
    family = target["family"]
    distribution, release, arch = (target[key] for key in ("distribution", "release", "arch"))
    native = {"deb": ("apt", distribution), "rpm": ("rpm", distribution, release, arch)}
    return Path(*native.get(family, ("openwrt", release, arch)))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        return None


def signature(secret, timestamp, body):
    return "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body,
                                hashlib.sha256).hexdigest()


DOCUMENT_LIMIT = 32 * 1024 * 1024


class Workflow:
    def __init__(self, kind):
        origin = os.environ.get("CORECI_ORIGIN", "")
        uri = urlsplit(origin)
        require(uri.scheme == "https" and uri.hostname and uri.netloc and
                not (uri.username or uri.password or uri.query or uri.fragment) and
                origin.rstrip("/") == f"https://{uri.netloc}", "invalid CORECI_ORIGIN")
        identity = os.environ["REQUEST_ID"]
        require(matches(NAME, identity), "invalid workflow id")
        self.owner = dict(id=identity, attempt=int(os.environ["ATTEMPT"]),
                          run_id=int(os.environ["GITHUB_RUN_ID"]),
                          run_attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]))
        require(all(value > 0 for key, value in self.owner.items() if key != "id"), "invalid attempt or run id")
        self.endpoint = origin.rstrip("/") + f"/api/v1/{kind}/{identity}"
        self.secret = os.environ["CORECI_CALLBACK_SECRET"]
        require(bool(self.secret), "missing callback secret")
        self.http = build_opener(NoRedirect())
        return None

    def request(self, path, fields):
        body = urlencode(fields).encode()
        stamp = str(int(time.time()))
        headers = {"Content-Type": "application/x-www-form-urlencoded", "X-CoreCI-Timestamp": stamp,
                   "X-CoreCI-Signature-256": signature(self.secret, stamp, body)}
        # A JSON string can double the size of the original UTF-8 JSON document.
        limit = 2 * DOCUMENT_LIMIT + 1024 if path == "/claim" else DOCUMENT_LIMIT
        request = Request(self.endpoint + path, body, headers)

        def exchange():
            with self.http.open(request, timeout=30) as response:
                reply = response.status, response.headers, response.read(limit + 1)
            return reply

        try:
            result = retry(exchange, lambda code: code == 503)
        except HTTPError as error:
            if error.code != 409 or path != "/claim":
                raise
            error.close()
            result = 409, {}, b""
        require(len(result[2]) <= limit, "scheduler response exceeds size limit")
        return result

    def claim(self):
        status, headers, body = self.request("/claim", {k: v for k, v in self.owner.items() if k != "id"})
        accepted = status == 200
        if accepted:
            stamp = headers.get("X-CoreCI-Timestamp", "")
            require(matches(r"[0-9]{1,12}", stamp) and abs(time.time() - int(stamp)) <= 300,
                    "claim timestamp is missing or outside the allowed window")
            signed = headers.get("X-CoreCI-Signature-256", "")
            require(hmac.compare_digest(signed, signature(self.secret, stamp, body)), "invalid claim signature")
            grant = json.loads(body)
            require(all(type(grant.get(k)) is type(v) and grant[k] == v for k, v in self.owner.items()) and
                    grant.get("granted") is True and matches(DIGEST, grant.get("document_sha256")),
                    "invalid claim grant")
            require(isinstance(grant.get("document"), str), "missing frozen document")
            document = grant["document"].encode("utf-8")
            require(len(document) <= DOCUMENT_LIMIT and hashlib.sha256(document).hexdigest() == grant["document_sha256"],
                    "document digest mismatch")
            Path(".document").write_bytes(document)
        else:
            require(status == 409, "claim was rejected")
            print("claim 409; no work")
        return accepted

    def report(self, **fields):
        code, _, _ = self.request("/report", dict(self.owner, status="finished", **fields))
        require(code == 200, "report rejected")
        return None


if __name__ == "__main__":
    import sys

    action, kind = sys.argv[1:]
    workflow = Workflow(kind)
    if action == "claim":
        accepted = workflow.claim()
        with open(os.environ["GITHUB_OUTPUT"], "a") as job:
            job.write("accepted=" + str(accepted).lower() + "\n")
    elif action == "finished":
        status = os.environ["JOB_STATUS"]
        kind = "cancelled" if status == "cancelled" else "workflow failed"
        artifact = os.environ.get("ARTIFACT_ID", "")
        checksum = os.environ.get("ARTIFACT_DIGEST", "")
        if status == "success" and artifact:
            require(matches(DIGEST, checksum), "missing artifact digest")
            timings = dict(read_json("artifact/manifest.json")["timings"], upload=int(time.time()) - int(os.environ["UPLOAD_STARTED"]))
            workflow.report(outcome="built", artifact_id=artifact,
                            artifact_digest=checksum, inventory=Path("artifact/inventory.json").read_text(), timings=json.dumps(timings))
        else:
            workflow.report(outcome="failed", reason=kind)
    else:
        raise ValueError("unknown workflow action")
