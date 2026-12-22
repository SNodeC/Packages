import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
import zipfile
from contextlib import chdir
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import build
import publish as publisher
from common import capture, digest, read_json, write_json

CATALOG = {item["id"]: item for item in json.loads((ROOT / "ci/targets.json").read_text())["targets"]}
DEB = CATALOG["debian-trixie-amd64"]
RPM = CATALOG["fedora-44-x86_64"]
IPK = CATALOG["openwrt-24.10-x86_64"]


def command(*args):
    result = subprocess.run(args, text=True, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return result.stdout.strip()


def item(name, revision, target=DEB):
    result = dict(item=sum(name.encode()), package=name, version="1.0.0", revision=revision, request=f"{name}-{revision}",
                  target=target, identity="a" * 64, artifact_id=5, artifact_digest="b" * 64,
                  attempt=1, run_id=42, repo="fixture/" + name, commit="a" * 40,
                  ci_commit="b" * 40, bindings=[], closure=[])
    return result


def make_deb(directory, name, revision, dependency=""):
    package = directory / "package"
    (package / "DEBIAN").mkdir(parents=True)
    control = (f"Package: {name}\nVersion: 1.0.0-{revision}~trixie\nArchitecture: amd64\n"
               "Maintainer: Fixture <fixture@example.invalid>\nDescription: Feed fixture\n")
    if dependency:
        control += "Depends: " + dependency + "\n"
    (package / "DEBIAN/control").write_text(control)
    (package / "payload").write_text(f"{name} {revision}\n")
    path = directory / f"{name}_1.0.0-{revision}~trixie_amd64.deb"
    command("dpkg-deb", "--build", "--root-owner-group", str(package), str(path))
    return path


def make_rpm(directory, revision):
    spec = directory / "example.spec"
    spec.write_text(f"Name: fixture\nVersion: 1.0.0\nRelease: {revision}.fc44\n"
                    "Summary: Feed fixture\nLicense: MIT\nBuildArch: noarch\n"
                    "%description\nFixture\n%install\nmkdir -p %{buildroot}/usr/share/fixture\n"
                    "%files\n%dir /usr/share/fixture\n")
    command("rpmbuild", "--define", "_topdir " + str(directory), "-bb", str(spec))
    result = next((directory / "RPMS").glob(f"noarch/*-{revision}.fc44.noarch.rpm"))
    return result


def make_ipk(path):
    control = b"Package: fixture\nVersion: 1.0.0-r1\nArchitecture: x86_64\nDepends: runtime\n"
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w:gz") as archive:
        member = tarfile.TarInfo("./control")
        member.size = len(control)
        archive.addfile(member, io.BytesIO(control))
    with tarfile.open(path, "w:gz") as archive:
        member = tarfile.TarInfo("./control.tar.gz")
        member.size = len(inner.getvalue())
        archive.addfile(member, io.BytesIO(inner.getvalue()))
    return None


class PublisherTests(unittest.TestCase):
    def setUp(self):
        root = Path("/tmp/codex/build/Packages/tests")
        root.mkdir(parents=True, exist_ok=True)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))
        self.enterContext(chdir(self.root))
        self.enterContext(patch.dict(os.environ, GITHUB_REPOSITORY="Fixture/Packages",
                                    FIXTURE="publisher"))
        self.workflow = Mock()
        return None

    def initialize_feed(self, legacy):
        command("git", "init", "--bare", "remote.git")
        command("git", "init", "-q", "actor")
        self.enterContext(chdir("actor"))
        command("git", "config", "user.name", "Fixture")
        command("git", "config", "user.email", "fixture@example.invalid")
        command("git", "config", "commit.gpgsign", "false")
        command("git", "remote", "add", "origin", "../remote.git")
        old = Path("apt/dists/trixie")
        old.mkdir(parents=True)
        (old / "InRelease").write_bytes(b"legacy metadata\x00")
        old_pool = Path("apt/pool")
        old_pool.mkdir()
        (old_pool / "fixture").write_bytes(b"legacy payload\x00")
        write_json("publications.json", legacy)
        command("git", "add", ".")
        command("git", "commit", "-qm", "old feed")
        commit = command("git", "rev-parse", "HEAD")
        command("git", "push", "origin", "HEAD:refs/heads/feed",
                "HEAD:refs/rollback/feed/pre-x")
        command("git", "commit", "--allow-empty", "-qm", "old unrelated snapshot")
        Path("keys").mkdir()
        shutil.copytree(ROOT / "ci", "ci")
        return commit

    def signing_key(self):
        signing = self.root / "fixture-key"
        signing.mkdir(mode=0o700)
        home = str(signing)
        command("gpg", "--homedir", home, "--batch", "--pinentry-mode", "loopback", "--passphrase", "",
                "--quick-generate-key", "Fixture <fixture@example.invalid>", "rsa2048", "sign", "0")
        self.addCleanup(command, "gpgconf", "--homedir", home, "--kill", "gpg-agent")
        command("gpg", "--homedir", home, "--batch", "--output", str(self.root / "pub.gpg"), "--export")
        command("gpg", "--homedir", home, "--batch", "--armor", "--output", str(self.root / "pub.asc"), "--export")
        private = command("gpg", "--homedir", home, "--batch", "--armor", "--export-secret-keys")
        return private

    def plan(self, label, expected, items, **changes):
        ledger = json.loads(command("git", "show", expected + ":publications.json"))
        predecessor = ledger.get("result", {}).get("publication") if isinstance(ledger, dict) else None
        result = dict(publication=label, items=items, retirements=[], rotate=None, predecessor=predecessor)
        if label in ("p4", "p5", "p6"):
            name = "p" + str(int(label[1:]) - 3)
            ref = publisher.ROLLBACK + name
            result["rotate"] = dict(name=name, commit=publisher.remote_refs(ref)[ref])
        result.update(changes)
        return result

    def execute_plan(self, plan, artifacts, private):
        workspace = self.root / plan["publication"]
        workspace.mkdir()

        def copy(item, directory):
            source = artifacts[item["request"]]
            if source is None:
                raise ValueError("malformed manifest")
            shutil.copyfile(source, directory / source.name)
            return {source.name: digest(source)}

        self.addCleanup(command, "gpgconf", "--homedir", str(workspace / "gnupg"), "--kill", "gpg-agent")
        with patch.dict(os.environ, PACKAGES_GPG_PRIVATE_KEY=private,
                        OPENWRT_USIGN_PRIVATE_KEY="fixture", OPENWRT_APK_PRIVATE_KEY="fixture"), \
                patch("publish.artifact", side_effect=copy):
            publisher.publish(plan, self.workflow, workspace)
        head = publisher.remote_refs("refs/heads/feed")["refs/heads/feed"]
        return workspace / "feed", head

    def test_unknown_deb_repository_builds_and_publishes_from_its_own_ci(self):
        head = self.initialize_feed([])
        repo = self.root / "unknown"
        shutil.copytree(ROOT / "tests/fixtures/unknown-deb", repo)
        git = lambda *args: command("git", "-C", str(repo), *args)
        git("init", "-q")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "commit.gpgsign", "false")
        (repo / "payload.txt").write_text("tagged fixture source\n")
        git("add", "payload.txt")
        git("commit", "-qm", "source release")
        source = git("rev-parse", "HEAD")
        git("tag", "v1.0.0", source)
        (repo / "payload.txt").write_text("newer default branch source\n")
        git("add", ".")
        git("commit", "-qm", "default branch declaration and hook")
        ci = git("rev-parse", "HEAD")
        request = dict(item("fixture-unknown", 1), request="b.1", repository="unregistered/unknown-deb", commit=source,
                       ci_commit=ci, contract="Y")
        real_subprocess = subprocess.run

        def fixture_command(args, **kwargs):
            if tuple(args[:2]) == ("docker", "exec"):
                arguments = args[7:] if args[3] == "runuser" else args[3:]
                args = [arg.replace("/work/", str(Path("work").resolve()) + "/") for arg in arguments]
                result = real_subprocess(args, **kwargs)
            elif args[0] == "docker":
                self.assertIn(args[1], ("run", "rm"))
                result = subprocess.CompletedProcess(args, 0)
            else:
                args = [str(repo) if arg == "https://github.com/unregistered/unknown-deb.git" else arg for arg in args]
                result = real_subprocess(args, **kwargs)
            return result

        def fixture_declaration(url, path):
            self.assertEqual(url, f"https://raw.githubusercontent.com/unregistered/unknown-deb/{ci}/ci/packages.json")
            path.write_text(git("show", f"{ci}:ci/packages.json"))
            return None

        with patch.dict(os.environ, REQUEST_ID="b.1", ATTEMPT="1", RUNNER_ARCH="X64", BUILD_TARGET=request["target"]["id"]), \
                patch("build.subprocess.run", side_effect=fixture_command), patch("build.fetch", side_effect=fixture_declaration), \
                patch("build.base_setup"), patch("build.install") as install:
            before = command("git", "ls-remote", "origin")
            check = self.root / "verification"
            check.mkdir()
            shutil.copytree("ci", check / "ci")
            with chdir(check):
                build.build(build.check_request(dict(request, contract="Y-check-1")))
                evidence = read_json("artifact/inventory.json")
                self.assertEqual(len(evidence), 1)
                self.assertEqual(evidence[0]["version"], "1.0.0-1~trixie")
                self.assertEqual(evidence[0]["sha256"], digest(Path("artifact") / evidence[0]["file"]))
                self.assertFalse(Path("feed").exists())
            self.assertEqual(command("git", "ls-remote", "origin"), before)
            install.assert_called_once_with("deb", ["fixture-amd64-tool"])
            install.reset_mock()
            build.build(build.check_request(request))
        install.assert_called_once_with("deb", ["fixture-amd64-tool"])
        artifact = next(Path("artifact").glob("*.deb"))
        command("dpkg-deb", "-x", str(artifact), str(self.root / "unpacked"))
        self.assertEqual((self.root / "unpacked/usr/share/fixture-unknown/payload.txt").read_text(), "tagged fixture source\n")
        request["repo"] = request["repository"]
        request["inventory"] = read_json("artifact/inventory.json")
        feed, committed = self.execute_plan(self.plan("p.1", head, [request]), {"b.1": artifact}, self.signing_key())
        self.assertNotEqual(committed, head)
        ledger = read_json(feed / "publications.json")
        self.assertEqual(ledger["result"]["items"][0]["outcome"], "published")
        entry, = ledger["entries"]
        self.assertEqual(entry["identity"], request["identity"])
        package, = entry["inventory"]
        self.assertEqual(digest(feed / package["path"]), digest(artifact))
        return None

    def test_openwrt_publication_requires_explicit_signing_sdk(self):
        head = self.initialize_feed([])
        catalog = read_json("ci/targets.json")
        catalog.pop("apk_signing_sdk")
        write_json(Path("ci/targets.json"), catalog)
        workspace = self.root / "unconfigured-sdk"
        workspace.mkdir()
        plan = self.plan("p.1", head, [item("fixture", 1, IPK)])
        with patch("publish.signers", return_value=({}, Mock(), workspace, "fixture")), \
                patch("publish.unpack_sdk") as unpack, self.assertRaisesRegex(ValueError, "catalog apk_signing_sdk"):
            publisher.publish(plan, self.workflow, workspace)
        unpack.assert_not_called()
        self.assertEqual(publisher.remote_refs("refs/heads/feed")["refs/heads/feed"], head)
        return None

    def test_openwrt_publication_reports_served_bytes(self):
        head = self.initialize_feed([])
        artifact = self.root / "fixture_1.0.0-r1_x86_64.ipk"
        make_ipk(artifact)
        request = dict(item("fixture", 1, IPK), openwrt_register="ci/hooks/recipe.sh")
        plan = self.plan("p.1", head, [request])
        with patch("publish.unpack_sdk") as unpack, patch("publish.index"):
            feed, _ = self.execute_plan(plan, {request["request"]: artifact}, self.signing_key())
        self.assertEqual(unpack.call_args.args[0]["id"], read_json("ci/targets.json")["apk_signing_sdk"])
        ledger = read_json(feed / "publications.json")
        self.assertEqual(ledger["result"]["items"][0]["outcome"], "published")
        self.assertEqual(ledger["entries"][0]["inventory"][0]["served_sha256"], digest(artifact))
        return None

    def test_atomic_push_legacy_apt_final_report_by_hash_and_retired_payloads(self):
        expected = self.initialize_feed([])
        self.enterContext(patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"))
        for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            os.environ.pop(key, None)
        command("git", "config", "--unset", "user.name")
        command("git", "config", "--unset", "user.email")
        command("git", "config", "user.useConfigOnly", "true")
        private = self.signing_key()
        paths = {}
        for revision in range(1, 6):
            directory = self.root / f"package-{revision}"
            directory.mkdir()
            paths[f"fixture-{revision}"] = make_deb(directory, "fixture", revision, "runtime (= 1.0.0-1~trixie)")
        directory = self.root / "runtime"
        directory.mkdir()
        paths["runtime-1"] = make_deb(directory, "runtime", 1)
        paths["malformed-1"] = None
        plan = self.plan("p1", expected, [item("fixture", 1), item("runtime", 1), item("malformed", 1)])
        feed, expected = self.execute_plan(plan, paths, private)
        self.assertEqual(command("git", "show", "-s", "--format=%an|%cn", expected),
                         "github-actions[bot]|github-actions[bot]")
        refs = publisher.remote_refs("refs/rollback/feed/*")
        self.assertEqual(refs["refs/rollback/feed/first-y"], expected)
        self.assertIn("refs/rollback/feed/pre-x", refs)
        self.assertEqual(refs["refs/rollback/feed/p1"], expected)
        ledger = read_json(feed / "publications.json")
        self.assertEqual(ledger["result"]["publication"], plan["publication"])
        self.assertEqual([r["outcome"] for r in ledger["result"]["items"]], ["published", "published", "failed"])
        index = "apt/debian/dists/trixie/main/binary-amd64"
        first_hash = digest(feed / index / "Packages")
        old_path = ledger["entries"][0]["inventory"][0]["path"]
        legacy_tree = command("git", "rev-parse", refs["refs/rollback/feed/pre-x"] + ":apt/dists")
        for revision in range(2, 6):
            plan = self.plan("p" + str(revision), expected, [item("fixture", revision)])
            if revision == 3:
                plan["retirements"] = [dict(item=item("fixture", 1)["item"], revision=1, paths=[old_path])]
            predecessor = expected
            feed, expected = self.execute_plan(plan, paths, private)
            if revision == 3:
                ledger = read_json(feed / "publications.json")
                self.assertNotIn("fixture-1", [r["request"] for r in ledger["result"]["items"]])
                self.assertTrue((feed / index / "by-hash/SHA256" / first_hash).is_file())
                self.assertTrue((feed / old_path).is_file())
                current = (feed / index / "Packages").read_text()
                self.assertNotIn(Path(old_path).name, current)
            self.assertEqual(command("git", "cat-file", "-p", expected).splitlines()[1], "parent " + predecessor)
            self.assertEqual(command("git", "rev-parse", expected + ":apt/dists"), legacy_tree)
            self.assertEqual((feed / "apt/pool/fixture").read_bytes(), b"legacy payload\x00")
        self.assertFalse((feed / old_path).exists())
        self.assertFalse((feed / index / "by-hash/SHA256" / first_hash).exists())
        self.assertIn("Package: runtime", (feed / index / "Packages").read_text())
        self.assertIn("/apt/debian trixie main", (feed / "apt/SOURCES.md").read_text())
        release = feed / "apt/debian/dists/trixie"
        text = (release / "Release").read_text()
        self.assertIn("Origin: Fixture/Packages\nLabel: SNode.C\nSuite: trixie\nCodename: trixie\n", text)
        self.assertNotIn("MD5Sum", text)
        command("gpgv", "--keyring", str(self.root / "pub.gpg"), str(release / "Release.gpg"), str(release / "Release"))
        command("gpgv", "--keyring", str(self.root / "pub.gpg"), str(release / "InRelease"))
        self.assertEqual(len(list((feed / index / "by-hash/SHA256").iterdir())), 6)
        with patch("publish.time.time", return_value=time.time() + 31 * 86400):
            retired, _ = self.execute_plan(self.plan("p6", expected, [], retirements=[dict(item=item("runtime", 1)["item"], revision=1, paths=[ledger["entries"][0]["inventory"][0]["path"]])]), {}, private)
        self.assertEqual(set(publisher.remote_refs("refs/rollback/feed/*")), {
            "refs/rollback/feed/" + label for label in ("pre-x", "first-y", "p4", "p5", "p6")})
        self.assertEqual(read_json(retired / "publications.json")["result"]["publication"], "p6")
        self.assertFalse((retired / "apt/dists").exists())
        self.assertFalse((retired / "apt/pool").exists())
        self.assertFalse((retired / "apt/SOURCES.md").exists())
        self.assertTrue((retired / index / "Packages").exists())
        return None

    def test_retiring_one_of_two_owners_preserves_the_shared_split(self):
        head = self.initialize_feed([])
        key = self.signing_key()
        package = make_deb(self.root, "common", 1)
        owners = [item("first", 1), item("second", 1)]
        feed, head = self.execute_plan(self.plan("p1", head, owners), {o["request"]: package for o in owners}, key)
        entries = read_json(feed / "publications.json")["entries"]
        path = entries[0]["inventory"][0]["path"]
        retired = dict(item=owners[0]["item"], revision=1, paths=[path])
        feed, _ = self.execute_plan(self.plan("p2", head, [], retirements=[retired]), {}, key)
        remaining, = read_json(feed / "publications.json")["entries"]
        self.assertEqual(remaining["item"], owners[1]["item"])
        self.assertEqual(digest(feed / path), digest(package))
        return None

    def test_changed_served_bytes_exclude_only_republished_item(self):
        head = self.initialize_feed([])
        bad, good = item("older", 1), item("sibling", 1)
        bad["prior_served"] = {"original/path": "e" * 64}
        artifacts = {}
        for owner in (bad, good):
            directory = self.root / owner["package"]
            directory.mkdir()
            artifacts[owner["request"]] = make_deb(directory, owner["package"], 1)
        feed, _ = self.execute_plan(self.plan("p1", head, [bad, good]), artifacts, self.signing_key())
        first, second = read_json(feed / "publications.json")["result"]["items"]
        self.assertEqual((first["failure"], second["outcome"]), ("served-digest-changed", "published"))
        self.assertEqual(list(feed.rglob(artifacts[bad["request"]].name)), [])
        return None

    def test_namespace_collision_is_quarantined_and_rpm_digest_records_signing(self):
        expected = self.initialize_feed([])
        private = self.signing_key()
        directory = self.root / "rpm"
        directory.mkdir()
        first = make_rpm(directory, 1)
        second = make_rpm(directory, 2)
        packages = {"fixture-1": first, "fixture-2": second}
        feed, expected = self.execute_plan(self.plan("r1", expected, [item("fixture", 1, RPM)]), packages, private)
        record = read_json(feed / "publications.json")["entries"][0]["inventory"][0]
        self.assertEqual(record["sha256"], digest(first))
        self.assertNotEqual(record["sha256"], record["served_sha256"])
        self.assertEqual(record["served_sha256"], digest(feed / record["path"]))
        rpm_db = self.root / "rpmdb"
        command("rpm", "--define", "_keyringpath " + str(rpm_db), "--dbpath", str(rpm_db),
                "--import", str(self.root / "pub.asc"))
        self.assertIn("digests signatures OK", command("rpmkeys", "--define", "_keyringpath " + str(rpm_db),
                                                      "--dbpath", str(rpm_db), "--checksig", str(feed / record["path"])))
        duplicate = dict(item("fixture", 1, RPM), request="duplicate")
        packages["duplicate"] = first
        conflict = self.root / first.name
        shutil.copyfile(first, conflict)
        with conflict.open("ab") as output:
            output.write(b"modified original digest")
        packages["fixture-1"] = conflict
        feed, _ = self.execute_plan(self.plan("r2", expected, [item("fixture", 1, RPM), duplicate,
                                    item("fixture", 2, RPM)]), packages, private)
        receipts = read_json(feed / "publications.json")["result"]["items"]
        self.assertEqual(receipts[0]["failure"], "immutable-conflict")
        self.assertEqual(receipts[1]["outcome"], "already published")
        self.assertEqual(receipts[2]["outcome"], "published")
        return None

    def test_legacy_payloads_remain_in_native_indices(self):
        expected = self.initialize_feed([])
        date = int(command("git", "show", "-s", "--format=%ct", expected))
        feed = self.root / "input"
        rpm = feed / "rpm/fedora/44/x86_64"
        ipk = feed / "openwrt/24.10/x86_64"
        rpm.mkdir(parents=True)
        ipk.mkdir(parents=True)
        rpm_source = make_rpm(self.root, 1)
        rpm_path = rpm / rpm_source.name
        shutil.copyfile(rpm_source, rpm_path)
        ipk_path = ipk / "fixture_1.0.0-r1_x86_64.ipk"
        make_ipk(ipk_path)
        legacy = [dict(unit=dict(package="fixture", version="1.0.0", revision=1), target=target,
                       files={path.relative_to(feed).as_posix(): "old"}) for target, path in ((RPM, rpm_path), (IPK, ipk_path))]
        write_json(feed / "publications.json", legacy)
        ledger = publisher.load_ledger(feed)
        self.assertTrue(all(entry["legacy"] for entry in ledger["entries"]))
        self.assertEqual({entry["inventory"][0]["path"] for entry in ledger["entries"]},
                         {path.relative_to(feed).as_posix() for path in (rpm_path, ipk_path)})
        publisher.index(feed, ledger, RPM, "fixture", self.root, Mock(), {})
        location = ET.parse(rpm / "repodata/repomd.xml").find(".//{*}data[@type='primary']/{*}location")
        primary = rpm / location.attrib["href"]
        contents = (gzip.decompress(primary.read_bytes()) if primary.suffix == ".gz"
                    else subprocess.check_output(["zstd", "-dc", str(primary)]))
        self.assertIn(rpm_path.name.encode(), contents)
        with patch("indices.run") as signer:
            key = self.root / "usign.key"
            publisher.index(feed, ledger, IPK, "fixture", self.root, Mock(), {"usign": key})
        self.assertIn(ipk_path.name, (ipk / "Packages").read_text())
        self.assertEqual(gzip.decompress((ipk / "Packages.gz").read_bytes()), (ipk / "Packages").read_bytes())
        signer.assert_called_once_with(str(self.root / "usign"), "-S", "-s", str(key),
                                       "-m", str(ipk / "Packages"), "-x", str(ipk / "Packages.sig"))
        return None

    def test_lost_final_report_replays_committed_result_without_downloading_or_pushing(self):
        expected = self.initialize_feed([])
        plan = self.plan("p1", expected, [item("fixture", 1)])
        self.workflow.report.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.execute_plan(plan, {"fixture-1": make_deb(self.root, "fixture", 1)}, self.signing_key())
        refs = publisher.remote_refs("refs/*")
        self.workflow.report.side_effect = None
        with patch("publish.prepare") as prepare, patch("publish.prepare_push") as push:
            publisher.publish(plan, self.workflow, self.root)
        prepare.assert_not_called()
        push.assert_not_called()
        report = self.workflow.report.call_args.kwargs
        self.assertEqual(report["commit"], refs["refs/rollback/feed/p1"])
        self.assertEqual(json.loads(report["result"])["items"][0]["outcome"], "already published")
        self.assertEqual(publisher.remote_refs("refs/*"), refs)
        return None

    def test_local_commit_failure_and_uncertain_ref_lookup_have_distinct_reports(self):
        head = self.initialize_feed([])
        plan = self.plan("p1", head, [])
        with patch("publish.prepare") as prepare, patch("publish.prepare_push", side_effect=OSError("cannot write index")):
            with self.assertRaises(OSError):
                publisher.publish(plan, self.workflow, self.root)
            prepare.assert_called_once()
        self.workflow.report.assert_called_once_with(outcome="failed", failure="writer-failure", reason="cannot write index")
        self.workflow.report.reset_mock()
        with patch("publish.remote_refs", side_effect=OSError("remote timeout")):
            with self.assertRaises(OSError):
                publisher.publish(plan, self.workflow, self.root)
        self.workflow.report.assert_not_called()
        return None

    def test_rotation_uses_only_the_reserved_ref_and_expected_commit(self):
        commit = self.initialize_feed([])
        workspace = self.root / "rotation"
        feed = workspace / "feed"
        feed.mkdir(parents=True)
        for name in ("first-y", "one", "two", "three"):
            command("git", "push", "origin", commit + ":" + publisher.ROLLBACK + name)
        refs = publisher.remote_refs("refs/*")
        for name, expected in (("pre-x", commit), ("first-y", commit), ("two", "0" * 40)):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "rollback point moved"):
                publisher.prepare_push(feed, dict(publication="next", rotate=dict(name=name, commit=expected)), refs, workspace)
        _, push = publisher.prepare_push(feed, dict(publication="next", rotate=None), refs, workspace)
        publisher.run(*push)
        after = publisher.remote_refs("refs/rollback/feed/*")
        for ref in (publisher.ROLLBACK + name for name in ("pre-x", "first-y", "one", "two", "three")):
            self.assertEqual(after[ref], refs[ref])
        return None

    def test_late_writer_cannot_publish_over_a_newer_ledger(self):
        old = self.initialize_feed([])
        plan = self.plan("late", old, [])
        refs = publisher.remote_refs("refs/*")
        late = self.root / "late-work"
        feed = late / "feed"
        feed.mkdir(parents=True)
        _, delayed = publisher.prepare_push(feed, plan, refs, late)
        # Another complete publication wins while the old process holds its prepared commit.
        _, current = self.execute_plan(self.plan("newer", old, []), {}, self.signing_key())
        with self.assertRaises(subprocess.CalledProcessError):
            publisher.run(*delayed)
        retry = self.root / "late-retry"
        retry.mkdir()
        with self.assertRaisesRegex(ValueError, "ledger predecessor mismatch"):
            publisher.publish(plan, self.workflow, retry)
        self.assertEqual(publisher.remote_refs(publisher.HEAD)[publisher.HEAD], current)
        self.assertEqual(publisher.remote_refs(publisher.ROLLBACK + "late"), {})
        return None

    def test_actual_lease_rejects_racing_head_without_creating_or_deleting_refs(self):
        expected = self.initialize_feed([])
        workspace = self.root / "push"
        workspace.mkdir()
        feed = workspace / "feed"
        feed.mkdir()
        (feed / "payload").write_text("new")
        new_head = capture("git", "rev-parse", "HEAD")
        before = publisher.remote_refs("refs/rollback/feed/*")

        def advance(*args):
            command("git", "push", "origin", "HEAD:refs/heads/feed")
            return None

        refs = publisher.remote_refs("refs/*")
        advance()
        with self.assertRaises(subprocess.CalledProcessError):
            _, push = publisher.prepare_push(feed, dict(publication="p1", rotate=None), refs, workspace)
            publisher.run(*push)
        self.assertEqual(publisher.remote_refs("refs/heads/feed")["refs/heads/feed"], new_head)
        self.assertEqual(publisher.remote_refs("refs/rollback/feed/*"), before)
        return None

    def test_zip_verification_checks_digest_names_and_manifest(self):
        package = b"content"
        request = item("fixture", 1)
        filename = "fixture_1.0.0-1~trixie_amd64.deb"
        members = {filename: package}
        import hashlib

        manifest = dict(unit=dict(package="fixture", version="1.0.0", revision=1), request=request["request"],
                        attempt=1, target=DEB["id"], files={filename: hashlib.sha256(package).hexdigest()})
        inventory = [dict(file=filename, sha256=manifest["files"][filename])]
        members["inventory.json"] = json.dumps(inventory).encode()
        members["manifest.json"] = json.dumps(manifest).encode()
        for number, extra in enumerate(({}, {"../escape.deb": b"bad"})):
            target = Path(f"artifact-{number}")
            target.mkdir()
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as output:
                for name, contents in (members | extra).items():
                    output.writestr(name, contents)
            request.update(inventory=inventory, artifact_digest=hashlib.sha256(archive.getvalue()).hexdigest())
            facts = dict(id=5, workflow_run=dict(id=42), name=f'coreci-{request["request"]}-1', expired=False)
            archive.seek(0)
            with patch("publish.api", side_effect=[io.BytesIO(json.dumps(facts).encode()), archive]):
                if extra:
                    with self.assertRaisesRegex(ValueError, "manifest contents"):
                        publisher.artifact(request, target)
                else:
                    self.assertEqual(publisher.artifact(request, target), manifest["files"])
                    self.assertEqual((target / filename).read_bytes(), package)
        return None

    def test_artifact_lookup_404_does_not_prove_expiry(self):
        request = item("fixture", 1)
        missing = HTTPError("https://api.github.com/artifacts/5", 404, "not found", {}, None)
        with patch("publish.api", side_effect=missing) as api:
            with self.assertRaises(HTTPError) as raised:
                publisher.artifact(request, self.root)
        self.assertEqual(raised.exception.code, 404)
        raised.exception.close()
        api.assert_called_once_with("artifacts/5")
        return None

    def test_unavailable_artifact_does_not_hold_healthy_item(self):
        previous = self.initialize_feed([])
        good, bad = item("good", 1), item("unavailable", 1)
        package = make_deb(self.root, "good", 1)
        workspace = self.root / "partial"
        workspace.mkdir()

        def download(request, destination):
            if request["request"] == bad["request"]:
                raise HTTPError("https://api.github.com/artifacts/5", 503, "unavailable", {}, None)
            shutil.copyfile(package, destination / package.name)
            return {package.name: digest(package)}

        private = self.signing_key()
        self.addCleanup(command, "gpgconf", "--homedir", str(workspace / "gnupg"), "--kill", "gpg-agent")
        with patch.dict(os.environ, PACKAGES_GPG_PRIVATE_KEY=private,
                        OPENWRT_USIGN_PRIVATE_KEY="fixture", OPENWRT_APK_PRIVATE_KEY="fixture"), \
                patch("publish.artifact", side_effect=download) as fetch, patch("publish.time.sleep") as sleep:
            publisher.publish(self.plan("partial", previous, [bad, good]), self.workflow, workspace)
        receipts = {record["request"]: record for record in read_json(workspace / "feed/publications.json")["result"]["items"]}
        self.assertEqual(receipts[bad["request"]]["failure"], "artifact-unavailable")
        self.assertEqual(receipts[good["request"]]["outcome"], "published")
        self.assertEqual(fetch.call_count, 5)
        self.assertEqual(sleep.call_count, 3)
        return None
