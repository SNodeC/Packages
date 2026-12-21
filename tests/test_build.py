import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import build
from common import digest, matches, resolved_packages, write_json


def target(id):
    targets = json.loads((ROOT / "ci/targets.json").read_text())["targets"]
    result = next(target for target in targets if target["id"] == id)
    return result


def unit(package, **fields):
    result = dict(package=package, version="1.2.3", revision=4, commit="a" * 40, ci_commit="b" * 40, **fields)
    return result


class BuildTests(unittest.TestCase):
    def setUp(self):
        root = Path("/tmp/codex/build/Packages/tests")
        root.mkdir(parents=True, exist_ok=True)
        temporary = self.enterContext(tempfile.TemporaryDirectory(dir=root))
        self.enterContext(chdir(temporary))
        self.enterContext(patch.dict(os.environ, GITHUB_REPOSITORY="fixture/packages",
                                    REQUEST_ID="b.1", ATTEMPT="1", RUNNER_ARCH="X64", BUILD_TARGET="debian-trixie-amd64"))
        return None

    def test_sdk_transfers_and_verified_cache(self):
        for mode, expected in (("range", [None, "bytes=3-"]), ("ignore", [None, "bytes=3-", None]),
                               ("digest", [None, None]), ("bad-twice", [None, None]), ("cached", [])):
            with self.subTest(mode=mode):
                requests = []

                class Handler(BaseHTTPRequestHandler):
                    def do_GET(self):
                        offset = self.headers.get("Range")
                        requests.append(offset)
                        resumed = mode == "range" and offset == "bytes=3-"
                        self.send_response(206 if resumed else 200)
                        if resumed:
                            self.send_header("Content-Range", "bytes 3-7/8")
                        self.send_header("Content-Length", "5" if resumed else "8")
                        self.end_headers()
                        body = b"plete" if resumed else b"complete"
                        if mode in ("range", "ignore") and len(requests) == 1:
                            body = body[:3]
                        elif mode == "bad-twice" or (mode == "digest" and len(requests) == 1):
                            body = b"badbytes"
                        self.wfile.write(body)
                        return None

                    def log_message(self, *args):
                        return None

                logs = []

                def transfer(command, **options):
                    result = subprocess.run(command, **options, capture_output=True, check=True)
                    logs.extend(result.stderr.splitlines())
                    return result.stdout

                archive = Path(mode + ".tar.zst")
                if mode == "cached":
                    archive.write_bytes(b"complete")
                with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                    thread = Thread(target=server.serve_forever)
                    thread.start()
                    try:
                        sdk = dict(url=f"http://127.0.0.1:{server.server_port}/sdk?signature=private",
                                   sha256=hashlib.sha256(b"complete").hexdigest())
                        with patch.dict(os.environ, SDK_ARCHIVE=str(archive)), patch("build.run") as unpack, \
                                patch("build.subprocess.check_output", side_effect=transfer):
                            if mode == "bad-twice":
                                with self.assertRaisesRegex(ValueError, "SDK verification failed"):
                                    build.unpack_sdk({"sdk": sdk}, Path(mode))
                                self.assertFalse(archive.exists())
                                unpack.assert_not_called()
                            else:
                                build.unpack_sdk({"sdk": sdk}, Path(mode))
                                self.assertEqual(archive.read_bytes(), b"complete")
                                unpack.assert_called_once()
                    finally:
                        server.shutdown()
                        thread.join()
                self.assertEqual(requests, expected)
                self.assertEqual(len(logs), len(requests))
                for line in logs:
                    self.assertRegex(line, r"^SDK attempt 127\.0\.0\.1/sdk offset=\d+ bytes=\d+ seconds=[.0-9]+ http=\d+ curl=\d+$")
                if mode == "range":
                    self.assertIn("offset=0 bytes=3 ", logs[0])
                    self.assertIn("offset=3 bytes=5 ", logs[1])
        return None

    def test_selectors_match_distribution_release_and_optional_architecture(self):
        declaration = dict(build_dependencies={"rpm": ["native"], "rpm@rocky-9": ["compiler"],
                                               "rpm@rocky-9-x86_64": ["x86"], "deb@debian-trixie-amd64": ["amd64"],
                                               "openwrt@openwrt-24.10-aarch64_cortex-a53": ["extra"]})
        for id, expected in (("rocky-9-x86_64", ["native", "compiler", "x86"]), ("rocky-9-aarch64", ["native", "compiler"]),
                             ("rocky-10-x86_64", ["native"]), ("debian-trixie-amd64", ["amd64"]),
                             ("debian-trixie-arm64", []), ("openwrt-24.10-aarch64_cortex-a53", ["extra"]),
                             ("openwrt-24.10-x86_64", []), ("openwrt-25.12-x86_64", [])):
            self.assertEqual(resolved_packages(declaration, target(id)), expected)
        return None

    def test_request_validation_rejects_mismatching_owner_environment_and_closure(self):
        Path("ci").mkdir()
        (Path("ci") / "targets.json").write_bytes((ROOT / "ci/targets.json").read_bytes())
        work = unit("fixture", repository="owner/fixture", target=target("debian-trixie-amd64"), contract="Y",
                    closure=[unit("lib", repository="owner/lib", bindings=[])])
        self.assertEqual(build.check_request(work), work)
        self.assertEqual(build.check_request(dict(work, contract="Y-check-1"))["contract"], "Y-check-1")
        with patch.dict(os.environ, RUNNER_ARCH="ARM64"), self.assertRaisesRegex(ValueError, "runner"):
            build.check_request(work)
        with patch.dict(os.environ, BUILD_TARGET="another-target"), self.assertRaisesRegex(ValueError, "target"):
            build.check_request(work)
        for key, value in (("contract", "Xv2"), ("commit", "main"), ("repository", "owner/../invalid")):
            with self.assertRaises(ValueError):
                build.check_request(dict(work, **{key: value}))
        work["closure"][0]["bindings"] = [dict(package="later")]
        with self.assertRaisesRegex(ValueError, "topological"):
            build.check_request(work)
        return None

    def test_runner_label_and_architecture_come_from_the_catalog(self):
        Path("ci").mkdir()
        catalog = json.loads((ROOT / "ci/targets.json").read_bytes())
        write_json(Path("ci/targets.json"), catalog)
        frozen = dict(target("debian-trixie-armhf"), runner="ubuntu-24.04-arm", emulated=False)
        inputs = unit("fixture", repository="owner/fixture", target=frozen, contract="Y", closure=[])
        with patch.dict(os.environ, REQUEST_ID="arm.1", RUNNER_ARCH="X64", BUILD_TARGET=frozen["id"]):
            result = build.check_request(inputs)
        self.assertEqual(result["target"], dict(frozen, runner="ubuntu-24.04", emulated=True))
        self.assertFalse(inputs["target"]["emulated"])
        self.assertEqual(result["revision"], inputs["revision"])
        return None

    def test_catalog_environment_is_content_addressed(self):
        targets = json.loads((ROOT / "ci/targets.json").read_text())["targets"]
        for item in targets:
            self.assertTrue(matches(r"[^@]+@sha256:[0-9a-f]{64}", item["image"]))
            if item["family"] in ("ipk", "apk"):
                sdk = item["sdk"]
                self.assertTrue(matches(r"[0-9a-f]{64}", sdk["sha256"]))
                self.assertNotIn("feeds", sdk)
                self.assertEqual(sum("/kmods/" in repo for repo in sdk["runtime_repositories"]), 1, item["id"])
                if item["family"] == "ipk":
                    bootstrap = sdk["runtime_bootstrap"]
                    self.assertEqual({Path(entry["url"]).name.split("_")[0] for entry in bootstrap}, {"kernel", "libc"})
                    self.assertTrue(all(matches(r"[0-9a-f]{64}", entry["sha256"]) for entry in bootstrap))
        return None

    def test_exact_inventory_uses_single_feed_and_verifies_each_split(self):
        Path("work").mkdir()
        content = b"package"
        Path("payload").write_bytes(content)
        checksum = digest("payload")
        paths = [f"apt/debian/pool/lib/{name}_1.2.3-4~trixie_all.deb" for name in ("lib", "lib-dev")]
        inventory = [dict(name=name, path=path, served_sha256=checksum, version="1.2.3-4~trixie", arch="all")
                     for name, path in zip(("lib", "lib-dev"), paths)]
        inputs = dict(target=target("debian-trixie-amd64"), closure=[dict(inventory=inventory)])

        def download(url, path):
            path.write_bytes(content)
            return None

        with patch("build.fetch", side_effect=download) as fetch, patch("build.install") as install, \
                patch("build.docker", return_value=Mock(stdout="1.2.3-4~trixie\tall")) as docker:
            build.exact_dependencies(inputs)
        self.assertEqual([call.args[0] for call in fetch.call_args_list],
                         ["https://raw.githubusercontent.com/fixture/packages/feed/" + path for path in paths])
        install.assert_called_once_with("deb", ["/work/locked/" + Path(path).name for path in paths])
        self.assertEqual([call.args[-1] for call in docker.call_args_list], ["lib:all", "lib-dev:all"])
        for path in Path("work/locked").iterdir():
            path.unlink()
        Path("work/locked").rmdir()
        with patch("build.fetch", side_effect=download), patch("build.install"), \
                patch("build.docker", return_value=Mock(stdout="1.2.3-3~trixie\tall")), \
                self.assertRaisesRegex(ValueError, "installed identity mismatch"):
            build.exact_dependencies(inputs)
        return None

    def test_checkout_at_source_and_ci_commit_independently(self):
        work = Path("fixture")
        (work / "ci").mkdir(parents=True)
        git = lambda *args: subprocess.run(["git", "-C", str(work), *args], check=True, text=True,
                                            capture_output=True).stdout.strip()
        git("init", "-q")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "commit.gpgsign", "false")
        (work / "payload").write_text("tag source")
        (work / "ci/build.sh").write_text("old build Hook")
        git("add", ".")
        git("commit", "-qm", "source")
        source = git("rev-parse", "HEAD")
        (work / "payload").write_text("new source")
        (work / "ci/build.sh").write_text("new build hook")
        git("commit", "-qam", "ci change")
        ci = git("rev-parse", "HEAD")
        real_run = build.run

        def local_run(*args, **kwargs):
            arguments = [str(work.resolve()) if str(arg).startswith("https://github.com/") else arg for arg in args]
            result = real_run(*arguments, **kwargs)
            return result

        with patch("build.run", side_effect=local_run):
            build.checkout(dict(package="fixture", repository="owner/fixture", commit=source, ci_commit=ci))
        self.assertEqual(Path("work/source/fixture/payload").read_text(), "tag source")
        self.assertEqual(Path("work/ci/fixture/build.sh").read_text(), "new build hook")
        return None

    def test_ipk_install_creates_its_offline_root_lock_directory(self):
        paths = ["/work/locked/lib_1.0.0-r1_x86_64.ipk"]
        release = target("openwrt-24.10-x86_64")
        bootstrap = ["/work/" + Path(entry["url"]).name for entry in release["sdk"]["runtime_bootstrap"]]
        operations = []

        def opkg(*arguments):
            self.assertTrue(Path("work/root/tmp").is_dir())
            self.assertEqual(arguments[3:5], ("--offline-root", "/work/root"))
            operations.append(arguments[5:])
            return None

        with patch("build.docker", side_effect=opkg):
            build.openwrt_install(release, paths)
        self.assertEqual(operations, [("update",), ("install", *bootstrap, *paths)])
        return None

    def test_openwrt_uses_verified_sdk_feed_configuration(self):
        target_data = target("openwrt-25.12-x86_64")
        shipped = "src-git packages https://example.test/packages.git^" + "e" * 40 + "\n"

        def unpack(_, directory):
            directory.mkdir(parents=True)
            (directory / "feeds.conf.default").write_text(shipped)
            return None

        with patch("build.unpack_sdk", side_effect=unpack):
            build.openwrt_setup(target_data)
        self.assertEqual(Path("work/sdk/feeds.conf.default").read_text(), shipped)
        self.assertFalse(Path("work/sdk/feeds.conf").exists())
        return None

    def test_runtime_bootstrap_rejects_an_unverified_package(self):
        release = target("openwrt-24.10-x86_64")

        def unpack(_, directory):
            directory.mkdir(parents=True)
            return None

        def download(_, path):
            path.write_bytes(b"wrong bootstrap package")
            return None

        with patch("build.unpack_sdk", side_effect=unpack), patch("build.fetch", side_effect=download), \
                self.assertRaisesRegex(ValueError, "runtime bootstrap SHA256 mismatch"):
            build.openwrt_setup(release)
        self.assertFalse(Path("work/sdk/feeds.conf").exists())
        return None

    def test_openwrt_registers_complete_closure_before_resolving_feeds_in_one_sdk(self):
        library = unit("lib", repository="owner/lib", bindings=[])
        middleware = unit("mid", repository="owner/mid", bindings=[dict(package="lib")])
        app = unit("app", repository="owner/app", closure=[library, middleware], target=target("openwrt-25.12-x86_64"))
        graph = {"lib": [], "mid": ["lib"], "app": ["mid"]}

        def download(url, path):
            name = path.stem
            write_json(path, dict(schema=2, package=name, depends_on=[dict(package=p) for p in graph[name]],
                                  build_dependencies=dict(openwrt=["dependency"]),
                                  build=dict(openwrt="ci/package/build.sh", openwrt_register=f"ci/hooks/{name}-register.sh")))
            return None

        def invoke(unit, target, action, dependencies):
            trace.append((unit["package"], action, [item["package"] for item in dependencies]))
            if action.endswith("/build.sh"):
                output = Path("work/output") / unit["package"]
                output.mkdir()
                (output / (unit["package"] + ".apk")).write_bytes(unit["package"].encode())
            return None

        trace = []
        with patch("build.fetch", side_effect=download), patch("build.hook", side_effect=invoke), \
                patch("build.run"), patch("build.base_setup"), patch("build.openwrt_setup") as sdk, \
                patch("build.builder", side_effect=lambda *args: trace.append("resolve feeds")), \
                patch("build.checkout"), patch("build.exact_dependencies", side_effect=lambda _: trace.append("install")), \
                patch("build.openwrt_install", side_effect=lambda *_: trace.append("validate output")), \
                patch("build.subprocess.run"), patch("build.metadata", return_value={"name": "app"}):
            build.build(app)
        sdk.assert_called_once_with(app["target"])
        self.assertEqual(trace, [("lib", "ci/hooks/lib-register.sh", []), ("mid", "ci/hooks/mid-register.sh", ["lib"]),
                                ("app", "ci/hooks/app-register.sh", ["mid"]),
                                "resolve feeds", "install", ("lib", "ci/package/build.sh", []),
                                ("mid", "ci/package/build.sh", ["lib"]), ("app", "ci/package/build.sh", ["mid"]),
                                "validate output"])
        self.assertEqual(list(Path("artifact").glob("*.apk")), [Path("artifact/app.apk")])
        return None

    def test_check_files_manifest_and_native_split_validation(self):
        for name in ("debian-trixie-amd64", "fedora-43-x86_64", "openwrt-24.10-x86_64", "openwrt-25.12-x86_64"):
            env = target(name)
            family = env["family"]
            request = unit("lib", target=env, contract="Y-check-1", closure=[], repository="owner/lib")

            def fetch(url, path):
                self.assertIn(request["ci_commit"], url)
                write_json(path, dict(schema=2, package="lib", depends_on=[], build={
                    family: "ci/build", "openwrt_register": "ci/register", "openwrt": "ci/build"}))
                return None

            def hook(item, destination, action, dependencies):
                self.assertEqual(item["commit"], request["commit"])
                if action == "ci/build":
                    if fault == "hook":
                        raise ValueError("hook failure")
                    output = Path("work/output/lib")
                    output.mkdir()
                    package = output / ("lib." + family)
                    if fault == "symlink":
                        package.symlink_to("../../lib.json")
                    elif fault == "directory":
                        package.mkdir()
                    else:
                        package.write_bytes(b"fixture")
                    if fault == "extra":
                        (output / "extra").write_text("extra")
                    if fault == "split":
                        (output / ("duplicate." + family)).write_bytes(b"second")
                return None

            def metadata(*args, **kwargs):
                return dict(name="lib", version="wrong" if fault == "version" else build.version(request, env),
                            arch="wrong" if fault == "arch" else env["arch"])

            def write(path, data):
                if fault == "inventory" and path.name == "inventory.json":
                    data = []
                if fault == "manifest" and path.name == "manifest.json":
                    data["files"] = {}
                write_json(path, data)
                return None

            for fault in ("", "hook", "extra", "directory", "symlink", "version", "arch", "split", "manifest", "inventory", "checksum"):
                directory = Path(name + "-" + fault)
                directory.mkdir()
                with self.subTest(target=name, fault=fault), chdir(directory), patch("build.fetch", side_effect=fetch), \
                        patch("build.run"), patch("build.base_setup"), patch("build.openwrt_setup"), patch("build.install"), \
                        patch("build.checkout"), patch("build.exact_dependencies"), patch("build.openwrt_install"), \
                        patch("build.builder"), patch("build.hook", side_effect=hook), patch("build.subprocess.run"), \
                        patch("build.metadata", side_effect=metadata), patch("build.write_json", side_effect=write):
                    if fault == "checksum":
                        with patch("build.shutil.copyfile", side_effect=lambda src,dst: dst.write_bytes(b"corrupt")), \
                                self.assertRaisesRegex(ValueError, "digest mismatch"):
                            build.build(request)
                    elif fault:
                        with self.assertRaises(ValueError):
                            build.build(request)
                    else:
                        build.build(request)
                        inventory = json.loads(Path("artifact/inventory.json").read_text())
                        self.assertEqual(inventory[0]["version"], build.version(request, env))
                        self.assertEqual(inventory[0]["sha256"], digest(Path("artifact/lib." + family)))
                    self.assertFalse(Path("feed").exists())
        return None

    def test_signed_check_proof_requires_upload_and_success(self):
        import runpy
        from common import signature
        from urllib.parse import parse_qs

        Path("artifact").mkdir()
        write_json(Path("artifact/manifest.json"), {"timings": {}})
        write_json(Path("artifact/inventory.json"), [{"name": "lib"}])
        for contract, status, artifact in (("Y", "success", "5"), ("Y-check-1", "success", "5"),
                                           ("Y-check-1", "failure", "5"), ("Y-check-1", "success", "")):
            write_json(Path(".document"), dict(contract=contract))
            with patch.dict(os.environ, CORECI_ORIGIN="https://fixture.invalid", GITHUB_RUN_ID="11", GITHUB_RUN_ATTEMPT="1",
                            CORECI_CALLBACK_SECRET="fixture", JOB_STATUS=status, ARTIFACT_ID=artifact,
                            ARTIFACT_DIGEST="a"*64, UPLOAD_STARTED="1"), patch("urllib.request.build_opener") as opener, \
                    patch.object(sys, "argv", ["common.py", "finished", "requests"]):
                response = opener.return_value.open.return_value.__enter__.return_value
                response.status, response.headers, response.read.return_value = 200, {}, b""
                runpy.run_path(str(ROOT / "tools/common.py"), run_name="__main__")
                call = opener.return_value.open.call_args.args[0]
                self.assertEqual(call.headers["X-coreci-signature-256"],
                                 signature("fixture", call.headers["X-coreci-timestamp"], call.data))
                body = parse_qs(call.data.decode())
                built = status == "success" and bool(artifact)
                self.assertEqual(body["outcome"], ["built" if built else "failed"])
                self.assertEqual(body.get("verification"), [contract] if built and contract != "Y" else None)
        return None
