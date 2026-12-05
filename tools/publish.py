"""Publish the valid items of a claimed, frozen plan using one leased atomic push."""

import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from build import identity, unpack_sdk
from common import (COMMIT, DIGEST, FAMILIES, NAME, NATIVE_NAME, TRANSPORT_ERRORS, NoRedirect, Workflow,
                    capture, digest, fetch, matches, namespace, positive, read_json, require, retry, run, version, write_json)
from indices import index
from metadata import metadata


class ItemError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        return None


def index_group(target):
    return namespace(target), target["codename"] if target["family"] == "deb" else ""


def native(entry, target):
    return namespace(target), entry["name"], entry["version"], entry["arch"]


def api(path):
    origin = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    url = origin + "/repos/" + os.environ["GITHUB_REPOSITORY"] + "/actions/" + path
    request = Request(url, headers={"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                                   "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    return build_opener(NoRedirect()).open(request, timeout=30)


def artifact(item, destination):
    artifact_id = item["artifact_id"]
    zip_path = destination / "download.zip"
    with api(f"artifacts/{artifact_id}") as response:
        info = json.load(response)
    require(info["id"] == artifact_id and info["workflow_run"]["id"] == item["run_id"] and
            info["name"] == f'coreci-{item["request"]}-{item["attempt"]}', "artifact identity mismatch")
    if info["expired"]:
        raise ItemError("artifact-expired", "artifact expired")
    try:
        with api(f"artifacts/{artifact_id}/zip") as stream, zip_path.open("wb") as output:
            shutil.copyfileobj(stream, output)
    except HTTPError as error:
        if error.code == 302:
            location = error.headers["Location"]
            require(location.startswith("https://"), "invalid artifact download location")
            fetch(location, zip_path)
        elif error.code == 410:
            raise ItemError("artifact-expired", "artifact expired during download") from error
        else:
            raise
    require(digest(zip_path) == item["artifact_digest"], "artifact digest mismatch")
    control = {"manifest.json", "inventory.json"}
    with zipfile.ZipFile(zip_path) as archive:
        files = {entry.filename: entry for entry in archive.infolist()}
        require(len(files) == len(archive.infolist()) and control <= files.keys(), "invalid artifact contents")
        manifest = json.loads(archive.read("manifest.json"))
        require(manifest["unit"] == identity(item) and manifest["target"] == item["target"]["id"] and
                all(manifest[key] == item[key] for key in ("request", "attempt")), "manifest identity mismatch")
        checksums = manifest["files"]
        require(bool(checksums) and files.keys() == control | checksums.keys(), "artifact manifest contents mismatch")
        declared = json.loads(archive.read("inventory.json"))
        require(declared == item["inventory"] and len(declared) == len(checksums) and
                {entry["file"]: entry["sha256"] for entry in declared} == checksums,
                "artifact inventory does not match manifest and build report")
        for filename, checksum in checksums.items():
            mode = stat.S_IFMT(files[filename].external_attr >> 16)
            require(matches(NATIVE_NAME, filename) and filename.endswith("." + item["target"]["family"]) and
                    mode in (0, stat.S_IFREG) and matches(DIGEST, checksum), "unsafe artifact member")
            package = destination / filename
            with archive.open(filename) as source, package.open("wb") as output:
                shutil.copyfileobj(source, output)
            require(digest(package) == checksum, "package digest mismatch")
    return checksums


def check_plan(plan, workflow):
    require(plan["publication"] == workflow.owner["id"], "wrong publication")
    require(plan["items"] or plan["retirements"], "empty publication")
    seen = set()
    for item in plan["items"]:
        target = item["target"]
        require(matches(NAME, item["request"]) and item["request"] not in seen and
                all(positive(item[key]) for key in ("item", "attempt", "revision", "run_id", "artifact_id")) and
                all(matches(DIGEST, item[key]) for key in ("identity", "artifact_digest")), "invalid publication item")
        require(target["family"] in FAMILIES and all(matches(NAME, target[key]) for key in
                ("distribution", "release", "codename", "arch", "id")) and matches(NAME, item["package"]),
                "invalid publication target")
        seen.add(item["request"])
    return None


def remote_refs(*patterns):
    text = capture("git", "ls-remote", "--refs", "origin", *patterns)
    return {ref: commit for commit, ref in (line.split("\t") for line in text.splitlines())}


HEAD = "refs/heads/feed"
ROLLBACK = "refs/rollback/feed/"


def stream_tree(feed, head):
    feed.mkdir()
    with subprocess.Popen(["git", "archive", head], stdout=subprocess.PIPE) as process, process.stdout as stream, \
            tarfile.open(fileobj=stream, mode="r|", ignore_zeros=True) as archive:
        archive.extractall(feed, filter="data")
        require(process.wait() == 0, "cannot stream feed tree")
    return None


def prepare_push(feed, plan, refs, workspace):
    publication = plan["publication"]
    environment = dict(os.environ, GIT_DIR=str(Path(".git").resolve()), GIT_WORK_TREE=str(feed),
                       GIT_INDEX_FILE=str(workspace / "index"), GIT_AUTHOR_NAME="github-actions[bot]",
                       GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com",
                       GIT_COMMITTER_NAME="github-actions[bot]",
                       GIT_COMMITTER_EMAIL="41898282+github-actions[bot]@users.noreply.github.com")
    run("git", "add", "--", ".", cwd=feed, env=environment)
    tree = capture("git", "write-tree", env=environment)
    commit = capture("git", "commit-tree", tree, "-p", refs[HEAD], "-m", f"Publish {publication}", env=environment)
    updates = {HEAD: commit, ROLLBACK + publication: commit}
    if ROLLBACK + "first-y" not in refs:
        updates[ROLLBACK + "first-y"] = commit
    rotate = plan["rotate"]
    if rotate is not None:
        name = rotate["name"]
        require(matches(NAME, name) and name not in ("first-y", "pre-x", publication) and
                refs.get(ROLLBACK + name) == rotate["commit"] and matches(COMMIT, rotate["commit"]), "rollback point moved")
        updates[ROLLBACK + name] = ""
    leases = [f"--force-with-lease={ref}:{refs.get(ref, '')}" for ref in updates if ref != HEAD]
    return commit, ["git", "-c", f"core.hooksPath={Path(__file__).resolve().parent / 'hooks'}", "-c",
                    "coreci.feedHead=" + refs[HEAD], "push", "--atomic", *leases, "origin", *[f"{value}:{ref}" for ref, value in updates.items()]]


def load_ledger(feed):
    data = read_json(feed / "publications.json")
    if isinstance(data, list):
        data = {"legacy": data}
    if "result" not in data:
        entries = [dict(entry, legacy=True) for entry in data.get("entries", [])]
        for old in data.get("legacy", []):
            if old["target"]["family"] != "deb":
                entries.append(dict(old["unit"], legacy=True, target=old["target"],
                                    inventory=[dict(path=path) for path in old["files"]]))
        data = dict(entries=entries, by_hash=data.get("by_hash", {}))
    return data


def signers(workspace):
    files = {}
    for name, variable in (("gpg", "PACKAGES_GPG_PRIVATE_KEY"), ("usign", "OPENWRT_USIGN_PRIVATE_KEY"),
                           ("apk", "OPENWRT_APK_PRIVATE_KEY")):
        path = workspace / (name + ".key")
        path.touch(mode=0o600)
        path.write_text(os.environ.pop(variable))
        files[name] = path
    home = workspace / "gnupg"
    home.mkdir(mode=0o700)

    def gpg(*args):
        result = capture("gpg", "--batch", "--yes", "--homedir", str(home), *args)
        return result

    gpg("--import", str(files["gpg"]))
    pairs = gpg("--with-colons", "--list-secret-keys").splitlines()
    fingerprint = next(line.split(":")[9] for line in pairs if line.startswith("fpr:"))
    return files, gpg, home, fingerprint


def place(feed, item, source, checksums, known, apk, home, fingerprint):
    target = item["target"]
    family = target["family"]
    space = namespace(target)
    inventory, pending, identities = [], [], set()
    for filename, checksum in sorted(checksums.items()):
        try:
            record = metadata(family, source / filename, apk=apk)
        except subprocess.CalledProcessError as error:
            raise ItemError("artifact-invalid", "cannot read native package metadata") from error
        require(record["version"] == version(item, target), "native artifact version mismatch")
        require(record["arch"] in {target["arch"], "all", "noarch"}, "native artifact architecture mismatch")
        token = native(record, target)
        require(token not in identities, "duplicate split identity")
        identities.add(token)
        previous = known.get(token)
        if previous:
            if previous["sha256"] != checksum:
                raise ItemError("immutable-conflict", "different original digest for native identity")
            inventory.append(previous)
        else:
            path = space / filename
            if family == "deb":
                path = space / "pool/main" / item["package"] / target["id"] / filename
            payload = source / filename
            if family == "rpm":
                run("rpmsign", "--define", "_gpg_name " + fingerprint, "--define", "_gpg_path " + str(home),
                    "--addsign", str(payload))
            record.update(path=path.as_posix(), sha256=checksum, served_sha256=digest(payload))
            if (feed / path).exists():
                raise ItemError("immutable-conflict", "native filename already present in namespace")
            pending.append((payload, record))
            inventory.append(record)
    if "prior_served" in item and item["prior_served"] != {r["path"]: r["served_sha256"] for r in inventory}:
        raise ItemError("served-digest-changed", "served bytes differ from the previously published revision")
    for payload, record in pending:
        path = feed / record["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        payload.replace(path)
        known[native(record, target)] = record
    return inventory, bool(pending)


def prepare(plan, workspace, refs):
    feed = workspace / "feed"
    stream_tree(feed, refs[HEAD])
    ledger = load_ledger(feed)
    require(ledger.get("result", {}).get("publication") == plan["predecessor"], "ledger predecessor mismatch")
    first = refs.get(ROLLBACK + "first-y")
    cleanup = first and time.time() >= int(capture("git", "show", "-s", "--format=%ct", first)) + 30 * 86400
    files, gpg, home, fingerprint = signers(workspace)
    touched = {index_group(item["target"]): item["target"] for item in plan["items"]}
    expired = {(row["item"], row["revision"]): set(row["paths"]) for row in plan["retirements"]}
    retained = []
    for entry in ledger["entries"]:
        paths = {record["path"] for record in entry["inventory"]}
        key = (entry.get("item"), entry.get("revision"))
        if key in expired:
            require(expired.pop(key) == paths, "retirement inventory mismatch")
            touched[index_group(entry["target"])] = entry["target"]
        elif entry.get("legacy") and cleanup:
            touched[index_group(entry["target"])] = entry["target"]
        else:
            retained.append(entry)
    require(not expired, "unknown retired output")
    tools = workspace / "openwrt"
    if any(target["family"] in {"ipk", "apk"} for target in touched.values()):
        catalog = read_json("ci/targets.json")
        sdk = next((target for target in catalog["targets"] if target["id"] == catalog.get("apk_signing_sdk")), None)
        require(sdk and sdk["family"] == "apk" and "sdk" in sdk, "catalog apk_signing_sdk must name an apk target with an SDK")
        unpack_sdk(sdk, tools)
    tools /= "staging_dir/host/bin"
    apk = str(tools / "apk")
    known = {native(record, entry["target"]): record for entry in retained if not entry.get("legacy")
             for record in entry["inventory"]}
    old_paths = {record["path"] for entry in ledger["entries"] for record in entry["inventory"]}
    old_paths.update(path for history in ledger["by_hash"].values() for gen in history for path in gen["paths"])
    ledger["entries"] = retained
    results = []
    for number, item in enumerate(plan["items"]):
        result = dict(request=item["request"], inventory=[])
        source = workspace / f"artifact-{number}"
        source.mkdir()
        try:
            checksums = retry(lambda: artifact(item, source), lambda code: code in (404, 429) or code >= 500)
            inventory, added = place(feed, item, source, checksums, known, apk, home, fingerprint)
            entry = {key: item[key] for key in ("item", "package", "version", "revision", "target", "identity")}
            if not any(old.get("item") == item["item"] and old["revision"] == item["revision"] for old in retained):
                retained.append(dict(entry, inventory=inventory))
            result.update(outcome="published" if added else "already published", inventory=inventory)
        except TRANSPORT_ERRORS as error:
            detail = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
            result.update(outcome="failed", reason=f"artifact download failed ({detail})", failure="artifact-unavailable")
        except (ValueError, TypeError, KeyError, RuntimeError, zipfile.BadZipFile, tarfile.TarError, StopIteration) as error:
            result.update(outcome="failed", reason=str(error), failure=getattr(error, "code", "artifact-invalid"))
        results.append(result)
    for target in touched.values():
        if target["family"] == "deb":
            index(feed, ledger, target, fingerprint, tools, gpg, files)
    live = {record["path"] for entry in ledger["entries"] for record in entry["inventory"]}
    live.update(path for history in ledger["by_hash"].values() for gen in history for path in gen["paths"])
    for path in old_paths - live:
        (feed / path).unlink()
    for target in touched.values():
        if target["family"] != "deb":
            index(feed, ledger, target, fingerprint, tools, gpg, files)
    if cleanup:
        for directory in ("apt/dists", "apt/pool"):
            shutil.rmtree(feed / directory, ignore_errors=True)
        (feed / "apt/SOURCES.md").unlink(missing_ok=True)
    elif (feed / "apt/dists").is_dir():
        shutil.copyfile("ci/legacy-apt.md", feed / "apt/SOURCES.md")
    result = dict(publication=plan["publication"], items=results, retirements=plan["retirements"])
    shutil.copytree("keys", feed / "keys", dirs_exist_ok=True)
    write_json(feed / "publications.json", dict(ledger, result=result))
    return result


def publish(plan, workflow, workspace):
    publication = plan["publication"]
    refs = remote_refs(HEAD, ROLLBACK + "*")
    commit = refs.get(ROLLBACK + publication)
    try:
        run("git", "fetch", "--no-tags", "--filter=blob:none", "--depth=1", "origin", *({commit} if commit else set(refs.values())))
        if commit:
            result = json.loads(capture("git", "show", commit + ":publications.json"))["result"]
            require(result["publication"] == publication, "rollback result mismatch")
            for item in result["items"]:
                if item["outcome"] == "published":
                    item["outcome"] = "already published"
        else:
            result = prepare(plan, workspace, refs)
            commit, command = prepare_push(workspace / "feed", plan, refs, workspace)
    except Exception as error:
        if ROLLBACK + publication not in refs:
            workflow.report(outcome="failed", failure="writer-failure", reason=str(error))
        raise
    if ROLLBACK + publication not in refs:
        run(*command)
    workflow.report(outcome="published", commit=commit, result=json.dumps(result, separators=(",", ":")))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        outcomes = {row["request"]: row["outcome"] for row in result["items"]}
        with Path(summary).open("a", encoding="utf-8") as report:
            print("| Repository | Release | Distribution | Platform release | Architecture | Request | Outcome |\n|---|---|---|---|---|---|---|", file=report)
            for item in plan["items"]:
                target = item["target"]
                print(f'| {item.get("repository", item["package"])} | {item["version"]} | {target["distribution"]} | '
                      f'{target["release"]} | {target["arch"]} | {item["request"]} | {outcomes[item["request"]]} |', file=report)
    return None


if __name__ == "__main__":
    workflow = Workflow("publications")
    plan = read_json(".document")
    check_plan(plan, workflow)
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as directory:
        publish(plan, workflow, Path(directory))
