"""Execute one frozen build request in its catalog environment."""

import io
import json
import os
import shutil
import subprocess
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path

from common import (COMMIT, DIGEST, FAMILIES, NAME, NATIVE_NAME, digest, fetch, matches, positive, read_json,
                    namespace, release, require, resolved_packages, run, version, write_json)
from metadata import metadata

WORK = Path("work")
CONTAINER = "package-build"
SDK = "/work/sdk"
TOOLS = SDK + "/staging_dir/host/bin/"
OPENWRT = {"ipk", "apk"}


def docker(*args, **kwargs):
    return run("docker", "exec", CONTAINER, *args, **kwargs)


def builder(*args):
    docker("runuser", "-u", "builder", "--", *args)
    return None


def identity(unit):
    return {key: unit[key] for key in ("package", "version", "revision")}


def check_request(inputs):
    target = inputs["target"]
    require(inputs["contract"] in ("Y", "Y-check-1"), "invalid build contract")
    require(target["family"] in FAMILIES and matches(r"[^\s@]+@sha256:[0-9a-f]{64}", target["image"]),
            "invalid build environment")
    require(all(matches(NAME, target[key]) for key in ("id", "codename", "distribution", "release", "arch")),
            "invalid target")
    catalog = read_json("ci/targets.json")
    placement = next((entry for entry in catalog["targets"] if entry["id"] == target["id"]), None)
    require(target["id"] == os.environ["BUILD_TARGET"], "wrong build target")
    if placement is None:
        reason = "unknown target: " + target["id"]
        with open(os.environ["GITHUB_ENV"], "a") as job:
            job.write("BUILD_FAILURE_REASON=" + reason + "\n")
        raise ValueError(reason)
    require(os.environ["RUNNER_ARCH"] == catalog["runners"][placement["runner"]]["runner_arch"], "wrong runner architecture")
    seen = set()
    for unit in [*inputs["closure"], inputs]:
        package = unit["package"]
        require(matches(NAME, package) and package not in seen and positive(unit["revision"]), "invalid package or revision")
        require(matches(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", unit["version"]), "invalid release")
        repo = unit["repository"]
        require(matches(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", repo) and
                all(matches(COMMIT, unit[key]) for key in ("commit", "ci_commit")), "invalid repository or commit")
        require(all(binding["package"] in seen for binding in unit.get("bindings", [])), "closure is not topological")
        seen.add(package)
    return dict(inputs, target=dict(target, runner=placement["runner"], emulated=placement["emulated"]))


def install(family, packages):
    if packages:
        require(all(isinstance(p, str) and p and not p.startswith("-") for p in packages), "invalid package argument")
        if family == "rpm":
            docker("dnf", "install", "-y", "--allowerasing", *packages)
        else:
            docker("env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", *packages)
    return None


def checkout(unit):
    package = unit["package"]
    repo = "https://github.com/" + unit["repository"] + ".git"
    git = ("git", "-C", str(WORK / "source" / package))
    run("git", "init", "-q", git[2])
    run(*git, "fetch", "--depth=1", repo, unit["commit"])
    run(*git, "checkout", "--detach", "FETCH_HEAD")
    run(*git, "submodule", "update", "--init", "--recursive", "--depth=1")
    run(*git, "fetch", "--depth=1", repo, unit["ci_commit"])
    ci = WORK / "ci" / package
    ci.mkdir(parents=True)
    archive = run(*git, "archive", unit["ci_commit"] + ":ci", capture_output=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as files:
        files.extractall(ci, filter="data")
    return None


def base_setup(target):
    family = target["family"]
    if family == "rpm":
        install(family, ["ca-certificates", "git", "jq", "rpm-build", "gnupg2", "file", "shadow-utils", "util-linux"])
    else:
        docker("apt-get", "update")
        install(family, ["ca-certificates", "curl", "git", "jq", "gnupg", "dpkg-dev", "file", "passwd", "util-linux"])
    for command in target.get("repository_setup", []):
        docker(*command)
    install(family, target.get("host_packages", []))
    docker("useradd", "--uid", str(os.getuid()), "--create-home", "builder")
    return None


def unpack_sdk(target, directory):
    sdk = target["sdk"]
    archive = Path(os.environ.get("SDK_ARCHIVE", directory.with_suffix(".tar.zst")))
    if not archive.is_file() or digest(archive) != sdk["sha256"]:
        partial = archive.with_suffix(".partial")
        for _ in range(2):
            length = subprocess.check_output([Path(__file__).with_name("download-sdk"), partial], input=sdk["url"] + "\n", text=True).strip()
            if (not length or partial.stat().st_size == int(length)) and digest(partial) == sdk["sha256"]:
                partial.replace(archive)
                break
            partial.unlink()
            print("SDK length or SHA-256 mismatch", flush=True)
        else:
            raise ValueError("SDK verification failed twice")
    directory.mkdir()
    run("tar", "--zstd", "-xf", str(archive), "-C", str(directory), "--strip-components=1")
    if "SDK_ARCHIVE" not in os.environ:
        archive.unlink()
    return None


def openwrt_setup(target):
    directory = WORK / "sdk"
    unpack_sdk(target, directory)
    for package in target["sdk"].get("runtime_bootstrap", []):
        path = WORK / Path(package["url"]).name
        fetch(package["url"], path)
        require(digest(path) == package["sha256"], "runtime bootstrap SHA256 mismatch")
    (directory / ".config").write_text("CONFIG_ALL_NONSHARED=n\nCONFIG_ALL_KMODS=n\nCONFIG_SIGNED_PACKAGES=n\n")
    return None


def native(entry, target):
    return namespace(target), entry["name"], entry["version"], entry["arch"]


def validate_native(item, record, identities):
    target = item["target"]
    require(record["version"] == version(item, target), "native artifact version mismatch")
    require(record["arch"] in {target["arch"], "all", "noarch"}, "native artifact architecture mismatch")
    token = native(record, target)
    require(token not in identities, "duplicate split identity")
    identities.add(token)
    return token


def validate_manifest(item, manifest, declared, files):
    control = {"manifest.json", "inventory.json"}
    require(manifest["unit"] == identity(item) and manifest["target"] == item["target"]["id"] and
            all(manifest[key] == item[key] for key in ("request", "attempt")), "manifest identity mismatch")
    checksums = manifest["files"]
    require(bool(checksums) and files == control | checksums.keys(), "artifact manifest contents mismatch")
    require(declared == item["inventory"] and len(declared) == len(checksums) and
            {entry["file"]: entry["sha256"] for entry in declared} == checksums,
            "artifact inventory does not match manifest and build report")
    for filename, checksum in checksums.items():
        require(matches(NATIVE_NAME, filename) and filename.endswith("." + item["target"]["family"]) and
                matches(DIGEST, checksum), "unsafe artifact member")
    return checksums


def package_outputs(package, family):
    outputs = sorted((WORK / "output" / package).glob("*." + family))
    require(outputs and all(output.is_file() and not output.is_symlink() for output in outputs),
            "missing or invalid hook output")
    return outputs


def exact_dependencies(inputs):
    target = inputs["target"]
    family = target["family"]
    native = family not in OPENWRT
    base = "https://raw.githubusercontent.com/" + os.environ["GITHUB_REPOSITORY"] + "/feed"
    locked = WORK / "locked"
    locked.mkdir()
    packages = {}
    for binding in inputs["closure"]:
        require(bool(binding["inventory"]), "missing binding inventory")
        for entry in binding["inventory"]:
            name = entry["name"]
            path = entry["path"]
            checksum = entry["served_sha256"]
            require(matches(NATIVE_NAME, name) and matches(DIGEST, checksum) and
                    all(matches(NATIVE_NAME, part) for part in path.split("/")) and
                    path.endswith("." + family) and name not in packages, "invalid inventory")
            local = locked / Path(path).name
            require(not local.exists(), "duplicate inventory filename")
            fetch(base + "/" + path, local)
            require(digest(local) == checksum, "served package digest mismatch")
            packages[name] = entry, "/work/locked/" + local.name
    paths = [path for _, path in packages.values()]
    if native and paths:
        install(family, paths)
    elif paths:
        openwrt_install(target, paths)
    for name, (entry, _) in packages.items():
        if family == "deb":
            command = ("dpkg-query", "-W", "-f=${Version}\t${Architecture}", name + ":" + entry["arch"])
        elif family == "rpm":
            command = ("rpm", "-q", "--qf", "%{VERSION}-%{RELEASE}\t%{ARCH}", name + "." + entry["arch"])
        elif family == "ipk":
            command = (TOOLS + "opkg", "-f", "/work/opkg.conf", "--offline-root", "/work/root", "status", name)
        else:
            command = (TOOLS + "apk", "--root", "/work/root", "query", "--installed",
                       "--fields", "name,version,arch", "--format", "json", name)
        installed = docker(*command, capture_output=True, text=True).stdout
        if native:
            valid = installed.strip() == entry["version"] + "\t" + entry["arch"]
        elif family == "ipk":
            valid = (f'Version: {entry["version"]}\n' in installed and
                     f'Architecture: {entry["arch"]}\n' in installed and " installed" in installed)
        else:
            valid = dict(name=name, version=entry["version"], arch=entry["arch"]) in json.loads(installed)
        require(valid, f"installed identity mismatch: {name}")
    return None


def openwrt_install(target, paths):
    # The offline root records exact package-manager state. SDK development staging is done by the recipes.
    (WORK / ("root/tmp" if target["family"] == "ipk" else "root")).mkdir(parents=True, exist_ok=True)
    repos = target["sdk"]["runtime_repositories"]
    if target["family"] == "ipk":
        feeds = "".join(f"src/gz release{i} {url}\n" for i, url in enumerate(repos))
        (WORK / "opkg.conf").write_text(f'arch all 1\narch {target["arch"]} 10\ndest root /\n' + feeds)
        opkg = (TOOLS + "opkg", "-f", "/work/opkg.conf", "--offline-root", "/work/root")
        docker(*opkg, "update")
        bootstrap = ["/work/" + Path(package["url"]).name for package in target["sdk"].get("runtime_bootstrap", [])]
        docker(*opkg, "install", *bootstrap, *paths)
    else:
        (WORK / "apk-repositories").write_text("\n".join(repos) + "\n")
        docker(TOOLS + "apk", "--root", "/work/root", "--arch", target["arch"], "--initdb", "--allow-untrusted",
               "--repositories-file", "/work/apk-repositories", "add", "--force-non-repository", "--no-scripts", *paths)
    return None


def hook(unit, target, action, dependencies):
    package = unit["package"]
    args = ["env", "SOURCE_DIR=/work/source/" + package, "CI_DIR=/work/ci/" + package,
            "DEPENDENCIES_JSON=" + json.dumps(dependencies), "OUTPUT_DIR=/work/output/" + package,
            "SDK_DIR=" + SDK, "TARGET_JSON=" + json.dumps(target),
            "PACKAGE_VERSION=" + unit["version"], "PACKAGE_RELEASE=" + release(unit, target)]
    candidate = (WORK / "ci" / package / action.removeprefix("ci/")).resolve()
    require(action.startswith("ci/") and candidate.is_file() and
            candidate.is_relative_to((WORK / "ci" / package).resolve()), "invalid hook path")
    builder(*args, "sh", "/work/ci/" + package + "/" + action.removeprefix("ci/"))
    return None


@contextmanager
def container(target):
    WORK.mkdir()
    (WORK / "output").mkdir()
    if target["emulated"]:
        run("sudo", "apt-get", "update")
        run("sudo", "apt-get", "install", "-y", "qemu-user-static", "binfmt-support")
        run("sudo", "update-binfmts", "--enable")
    run("docker", "run", "--rm", "-d", "--name", CONTAINER, "--platform", target["platform"],
        "-v", str(WORK.resolve()) + ":/work", target["image"], "sleep", "infinity")
    try:
        base_setup(target)
        yield
    finally:
        subprocess.run(["docker", "rm", "-f", CONTAINER], check=False)
    return None


def build(inputs):
    start = time.monotonic()
    target = inputs["target"]
    family = target["family"]
    root = inputs["package"]
    closure = inputs["closure"]
    declarations = {}
    packages = {unit["package"]: unit for unit in closure}
    dependencies = {}

    def declare(unit):
        package = unit["package"]
        repo = unit["repository"]
        path = WORK / (package + ".json")
        fetch(f'https://raw.githubusercontent.com/{repo}/{unit["ci_commit"]}/ci/packages.json', path)
        declared = read_json(path)
        require(declared["schema"] == 2 and declared["package"] == package, "frozen declaration mismatch")
        declarations[package] = declared
        dependencies[package] = [identity(packages[item["package"]]) for item in declared["depends_on"]]
        return None

    with container(target):
        declare(inputs)
        if family in OPENWRT:
            openwrt_setup(target)
            for unit in [*closure, inputs]:
                package = unit["package"]
                if package != root:
                    declare(unit)
                checkout(unit)
                hook(unit, target, declarations[package]["build"]["openwrt_register"], dependencies[package])
            feeds = {p for declared in declarations.values() for p in resolved_packages(declared, target)}
            builder("sh", "-ec", 'cd /work/sdk; ./scripts/feeds update -a; ./scripts/feeds install "$@"', "sh", *sorted(feeds))
            staging = time.monotonic()
            exact_dependencies(inputs)
            for unit in closure:
                package = unit["package"]
                hook(unit, target, declarations[package]["build"]["openwrt"], dependencies[package])
        else:
            install(family, resolved_packages(declarations[root], target))
            staging = time.monotonic()
            exact_dependencies(inputs)
            checkout(inputs)
        compiling = time.monotonic()
        hook(inputs, target, declarations[root]["build"]["openwrt" if family in OPENWRT else family], dependencies[root])
        timings = dict(setup=round(staging - start), staging=round(compiling - staging), build=round(time.monotonic() - compiling))
        outputs = package_outputs(root, family)
        verify = inputs.get("contract") == "Y-check-1"
        if verify:
            # A hook may keep its unpacked build tree beside the split packages.
            require(all(not entry.is_symlink() and (entry in outputs or entry.is_dir())
                        for entry in outputs[0].parent.iterdir()), "unexpected hook output")
        if family in OPENWRT:
            openwrt_install(target, ["/" + str(output) for output in outputs])
        artifact = Path("artifact")
        artifact.mkdir()
        inventory, identities = [], set()
        for output in outputs:
            checksum = digest(output)
            record = metadata(family, output, in_container=docker, apk=TOOLS + "apk")
            if verify:
                validate_native(inputs, record, identities)
            record.update(file=output.name, sha256=checksum)
            inventory.append(record)
            shutil.copyfile(output, artifact / output.name)
        write_json(artifact / "inventory.json", inventory)
        write_json(artifact / "manifest.json", dict(unit=identity(inputs), target=target["id"],
                   request=os.environ["REQUEST_ID"], attempt=int(os.environ["ATTEMPT"]), timings=timings,
                   files={entry["file"]: entry["sha256"] for entry in inventory}))
        if verify:
            require(len({r["name"] for r in inventory}) == len(inventory), "duplicate split name")
            item = dict(inputs, inventory=inventory, request=os.environ["REQUEST_ID"], attempt=int(os.environ["ATTEMPT"]))
            staged = list(artifact.iterdir())
            require(all(f.is_file() and not f.is_symlink() for f in staged), "unsafe staged file")
            files = {f.name for f in staged}
            checksums = validate_manifest(item, read_json(artifact / "manifest.json"), read_json(artifact / "inventory.json"), files)
            require(all(digest(artifact / name) == value for name, value in checksums.items()), "package digest mismatch")
    return None


if __name__ == "__main__":
    build(check_request(read_json(".document")))
