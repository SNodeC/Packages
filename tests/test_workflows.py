import hashlib
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import chdir
from textwrap import dedent
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from build import base_setup
from common import Workflow, signature
from publish import check_plan


class WorkflowTests(unittest.TestCase):
    def test_build_callbacks_are_claim_and_final_report(self):
        steps = (ROOT / ".github/workflows/build.yml").read_text().splitlines()
        callbacks = [step.split("tools/common.py ", 1)[1] for step in steps if "tools/common.py " in step]
        self.assertEqual(callbacks, ["claim requests", "finished requests"])
        return None

    def setUp(self):
        build = Path("/tmp/codex/build/Packages/tests")
        build.mkdir(parents=True, exist_ok=True)
        temporary = self.enterContext(tempfile.TemporaryDirectory(dir=build))
        self.enterContext(chdir(temporary))
        self.enterContext(patch.dict(os.environ, CORECI_ORIGIN="https://core.example:8443",
                                    REQUEST_ID="req1", ATTEMPT="1", GITHUB_RUN_ID="42",
                                    GITHUB_RUN_ATTEMPT="1", CORECI_CALLBACK_SECRET="key"))
        return None

    def reply(self, workflow, document, **changes):
        stamp = str(int(time.time()) - changes.pop("age", 0))
        key = changes.pop("key", "key")
        signed = changes.pop("signed", True)
        grant = dict(workflow.owner, granted=True, document=document.decode(), document_sha256=hashlib.sha256(document).hexdigest())
        grant.update(changes)
        body = json.dumps(grant).encode()
        headers = {"X-CoreCI-Timestamp": stamp}
        if signed:
            headers["X-CoreCI-Signature-256"] = signature(key, stamp, body)
        return 200, headers, body

    def test_claim_binds_owner_and_exact_document_for_all_workflows(self):
        document = '{ "name": "Käse", "escaped": "\\n" }\n'.encode()
        for kind in ("requests", "publications", "restores"):
            workflow = Workflow(kind)
            reply = self.reply(workflow, document)
            with patch.object(workflow, "request", return_value=reply) as request:
                self.assertTrue(workflow.claim())
                self.assertTrue(workflow.claim())
            self.assertEqual(Path(".document").read_bytes(), document)
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args_list[0].args, ("/claim", dict(attempt=1, run_id=42, run_attempt=1)))
            self.assertEqual(request.call_args_list[1], request.call_args_list[0])
        return None

    def test_unsigned_forged_expired_mismatched_claims_fail_closed(self):
        document = b"{}"
        for changes in (dict(signed=False), dict(key="wrong"), dict(age=301), dict(id="wrong"),
                        dict(attempt=2), dict(run_id=43), dict(run_attempt=2), dict(granted=False)):
            with self.subTest(changes=changes):
                workflow = Workflow("requests")
                reply = self.reply(workflow, document, **changes)
                with patch.object(workflow, "request", return_value=reply) as request, self.assertRaises(ValueError):
                    workflow.claim()
                self.assertEqual(request.call_count, 1)
                self.assertFalse(Path(".document").exists())
        workflow = Workflow("publications")
        with patch.object(workflow, "request", return_value=self.reply(workflow, document, document_sha256=hashlib.sha256(b"{ }").hexdigest())), \
                self.assertRaisesRegex(ValueError, "document digest mismatch"):
            workflow.claim()
        self.assertFalse(Path(".document").exists())
        return None

    def test_duplicate_and_manual_rerun_end_successfully_without_work(self):
        for attempt in ("1", "2"):
            for kind in ("requests", "publications", "restores"):
                with patch.dict(os.environ, GITHUB_RUN_ATTEMPT=attempt):
                    workflow = Workflow(kind)
                    with patch.object(workflow, "request", return_value=(409, {}, b"")) as request:
                        self.assertFalse(workflow.claim())
                    self.assertEqual(request.call_count, 1)
        self.assertFalse(Path(".document").exists())
        return None

    def test_trusted_origin_is_required(self):
        for origin in ("", "http://host", "https://name:secret@host", "https://host/path", "https://host?query"):
            with patch.dict(os.environ, CORECI_ORIGIN=origin), self.assertRaises(ValueError):
                Workflow("requests")
        workflow = Workflow("requests")
        self.assertEqual(workflow.endpoint, "https://core.example:8443/api/v1/requests/req1")
        for name in ("build", "publish", "restore"):
            text = (ROOT / ".github" / "workflows" / (name + ".yml")).read_text()
            self.assertIn("vars.CORECI_ORIGIN", text)
            self.assertNotRegex(text, r"(?im)^\s+\w*url:\s*$")
        return None

    def test_publication_plan_identity_is_independent_of_attempt(self):
        plan = dict(publication="pub1", items=[], retirements=["a/path"])
        for attempt in (1, 2):
            check_plan(plan, Mock(owner=dict(id="pub1", attempt=attempt)))
        with self.assertRaisesRegex(ValueError, "wrong publication"):
            check_plan(plan, Mock(owner=dict(id="other", attempt=1)))
        return None

    def test_hmac_wire_vector(self):
        body = b"attempt=1&run_id=42&run_attempt=1&status=finished&outcome=failed"
        self.assertEqual(signature("key", "1000", body),
                         "sha256=2dedb11f5de80ec42c6fd166afdbab73b773e78a3f45ae6f63ed3355db10588f")
        return None

    def test_ci_contains_no_hard_coded_commit_sha(self):
        result = subprocess.run(
            ["git", "grep", "-IlE", "(^|[^[:xdigit:]])[[:xdigit:]]{40}([^[:xdigit:]]|$)", "--",
             ".github", "ci", "tools", "scripts", ":(exclude)**/tests/data/**"],
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        return None

    def test_no_project_policy_or_legacy_workflows(self):
        registry = json.loads((ROOT / "ci/registry.json").read_text())
        names = {repo.split("/")[1].lower() for repo in registry["repositories"]}
        paths = [*(ROOT / "tools").glob("*.py"), *(ROOT / "ci").glob("*.py"), *(ROOT / ".github").rglob("*.yml")]
        paths.append(ROOT / "ci/targets.json")
        for path in paths:
            text = path.read_text().lower()
            self.assertEqual([name for name in names if name in text], [], str(path))
        self.assertFalse((ROOT / ".github/workflows/wave.yml").exists())
        self.assertFalse((ROOT / ".github/workflows/chain.yml").exists())
        self.assertLessEqual(sum(len(path.read_text().splitlines()) for path in (ROOT / "tools").glob("*.py")), 1043)
        return None

    def test_distribution_browse_paths_cover_the_publishers_namespaces(self):
        validate = runpy.run_path(str(ROOT / "ci/generate_workflow_runners.py"))["validate_browse_paths"]
        catalog = json.loads((ROOT / "ci/targets.json").read_bytes())
        self.assertEqual(set(catalog["distribution_browse_paths"]), {t["distribution"] for t in catalog["targets"]})
        validate(catalog)

        targets = [dict(distribution="novel", family="rpm", release="edge", arch=arch) for arch in ("one", "two")]
        validate(dict(targets=targets))
        validate(dict(targets=targets, distribution_browse_paths={"novel": "rpm/novel"}))
        with self.assertRaises(ValueError):
            validate(dict(targets=targets + [dict(targets[0], distribution="other")], distribution_browse_paths={"novel": "rpm"}))
        for value in ("rpm/novel/edge/one", "rpm/nov", "rpm/other", "/rpm", "", ".", "../rpm", "rpm/..",
                      "rpm/.", "rpm//novel", "rpm/novel/", "rpm%2Fnovel", "rpm?query", "rpm#x", None, 1):
            with self.subTest(path=value), self.assertRaises(ValueError):
                validate(dict(targets=targets, distribution_browse_paths={"novel": value}))
        for mapping in ([], None, {"absent": "rpm/absent"}):
            with self.assertRaises(ValueError):
                validate(dict(targets=targets, distribution_browse_paths=mapping))

        return None

    def test_build_workflow_routes_match_the_catalog(self):
        generator = ROOT / "ci/generate_workflow_runners.py"
        subprocess.run([sys.executable, str(generator), "--check"], check=True)
        routes = runpy.run_path(str(generator))["routes"]
        runner = dict(runner_arch="RISCV64")
        target = dict(id="fixture-riscv64", runner="fixture-riscv")
        catalog = dict(runners={"fixture-riscv": runner}, targets=[target])
        self.assertIn("""fromJSON('{"fixture-riscv64":"fixture-riscv"}')[inputs.target] || 'ubuntu-24.04'""", routes(catalog))
        target["id"] = "invalid'target"
        with self.assertRaisesRegex(ValueError, "invalid catalog runner route"):
            routes(catalog)
        return None

    def test_unknown_target_reaches_final_report(self):
        target = dict(json.loads((ROOT / "ci/targets.json").read_text())["targets"][0], id="retired-target")
        Path("ci").mkdir()
        shutil.copy(ROOT / "ci/targets.json", "ci/targets.json")
        Path(".document").write_text(json.dumps(dict(contract="Y", target=target)))
        environment = dict(os.environ, BUILD_TARGET=target["id"], RUNNER_ARCH="X64", GITHUB_ENV="job.env")
        result = subprocess.run([sys.executable, ROOT / "tools/build.py"], env=environment, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown target", result.stderr.lower())
        self.assertFalse(Path("work").exists())
        job = dict(line.split("=", 1) for line in Path("job.env").read_text().splitlines())
        response = Mock(status=200, headers={}, read=lambda limit: b"")
        with patch.dict(os.environ, JOB_STATUS="failure", **job), patch.object(sys, "argv", ["common.py", "finished", "requests"]), \
                patch("urllib.request.OpenerDirector.open") as send:
            send.return_value.__enter__.return_value = response
            runpy.run_path(str(ROOT / "tools/common.py"), run_name="__main__")
        request = send.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/requests/req1/report"))
        fields = parse_qs(request.data.decode())
        self.assertEqual(fields["outcome"], ["failed"])
        self.assertEqual(fields["reason"], ["unknown target: retired-target"])
        return None

    def test_archive_keyring_is_verified_before_installation(self):
        catalog = json.loads((ROOT / "ci/targets.json").read_bytes())
        targets = [target for target in catalog["targets"] if target["distribution"] == "raspberrypios"]
        self.assertTrue(targets)
        fixture = Path("fixture")
        (fixture / "DEBIAN").mkdir(parents=True)
        (fixture / "DEBIAN/control").write_text(
            "Package: fixture-archive-keyring\nVersion: 1\nArchitecture: all\n"
            "Maintainer: Fixture <fixture@example.invalid>\nDescription: Archive keyring fixture\n"
        )
        (fixture / "fixture-keyring").write_text("fixture keyring\n")
        subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(fixture), "fixture.deb"],
                       check=True, capture_output=True)
        checksum = hashlib.sha256(Path("fixture.deb").read_bytes()).hexdigest()
        archive = "/tmp/archive-keyring.deb"
        download = "downloaded-keyring.deb"
        env = dict(os.environ, PATH=os.environ["PATH"] + ":/usr/sbin:/sbin")

        for target in targets:
            with self.subTest(target=target["id"]):
                setup = target["repository_setup"]
                before = setup.index(["dpkg", "-i", archive])
                verify = setup[before - 1].copy()
                self.assertEqual(verify[:2], ["sh", "-ec"])
                self.assertIn("sha256sum --check", verify[2])
                self.assertRegex(verify[-2], r"^[0-9a-f]{64}$")
                self.assertEqual(verify[-1], archive)
                setup = [*setup[:before - 1], verify, *setup[before:]]
                root = Path(target["id"]).resolve()
                root.mkdir()
                installed = root / "fixture-keyring"

                def container(*command):
                    if command[0] == "curl":
                        self.assertEqual(command[-2], archive)
                        shutil.copyfile("fixture.deb", download)
                    elif command[:3] == tuple(verify[:3]):
                        subprocess.run([*command[:-1], download], check=True, text=True, capture_output=True)
                    elif command == ("dpkg", "-i", archive):
                        subprocess.run(["dpkg", "--force-not-root", f"--root={root}", f"--log={root}/dpkg.log",
                                        "-i", download], check=True, capture_output=True, env=env)
                    return None

                with patch("build.docker", side_effect=container):
                    verify[-2] = "0" * 64
                    with self.assertRaises(subprocess.CalledProcessError) as error:
                        base_setup(dict(target, repository_setup=setup))
                    self.assertIn("archive keyring SHA256 verification failed", error.exception.stderr)
                    self.assertFalse(installed.exists())
                    verify[-2] = checksum
                    base_setup(dict(target, repository_setup=setup))
                    self.assertEqual(installed.read_text(), "fixture keyring\n")
        return None

    def test_claimed_restore_uses_target_and_lease_and_preserves_rollback_points(self):
        git = lambda *args: subprocess.run(["git", *args], check=True, text=True, capture_output=True).stdout.strip()
        git("init", "--bare", "remote.git")
        git("init", "actor")
        with chdir("actor"):
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "commit.gpgsign", "false")
            git("remote", "add", "origin", "../remote.git")
            snapshots = []
            for label in ("legacy", "protected", "head"):
                git("commit", "--allow-empty", "-m", label)
                snapshots.append(git("rev-parse", "HEAD"))
            for label, commit in zip(("pre-x", "p1", "p2"), snapshots):
                git("push", "origin", commit + ":refs/rollback/feed/" + label)
            git("push", "origin", "HEAD:refs/heads/feed")
            workflow = (ROOT / ".github/workflows/restore.yml").read_text()
            self.assertIn("run-name: ${{ inputs.title }}", workflow)
            self.assertIn("tools/common.py claim restores", workflow)
            script = compile(dedent(workflow.split("        run: |\n")[1]), "restore.yml", "exec")
            before = git("ls-remote", "origin", "refs/rollback/*")
            recorder = Mock()
            with patch("common.Workflow", return_value=recorder):
                for label, commit in zip(("pre-x", "pre-x", "p2"), (snapshots[0], snapshots[0], snapshots[2])):
                    Path(".document").write_text(json.dumps(dict(target=label, commit=commit)))
                    exec(script, {})
                    recorder.report.assert_called_with(outcome="restored", target=label, commit=commit)
                    self.assertEqual(git("ls-remote", "origin", "refs/heads/feed").split()[0], commit)
                Path(".document").write_text(json.dumps(dict(target="pre-x", commit=snapshots[1])))
                with self.assertRaisesRegex(ValueError, "rollback point moved"):
                    exec(script, {})
                recorder.report.assert_called_with(outcome="failed", reason="rollback point moved")
                Path(".document").write_text(json.dumps(dict(target="pre-x", commit=snapshots[0])))
                from common import run
                def race(*args, **kwargs):
                    if args[1] == "push":
                        git("push", "--force", "origin", snapshots[1] + ":refs/heads/feed")
                    return run(*args, **kwargs)
                recorder.reset_mock()
                with patch("common.run", side_effect=race), self.assertRaises(subprocess.CalledProcessError):
                    exec(script, {})
                recorder.report.assert_not_called()
            self.assertEqual(git("ls-remote", "origin", "refs/heads/feed").split()[0], snapshots[1])
            self.assertEqual(git("ls-remote", "origin", "refs/rollback/*"), before)
        return None
