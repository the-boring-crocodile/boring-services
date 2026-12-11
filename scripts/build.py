#!/usr/bin/env python3
"""Build offline, hash-locked install sets for the services; no deployment.

For each selected service, OUT/<service>/ receives the service wheel, every
dependency wheel its requirements.lock pins for the target (Linux or Windows
x86_64, one CPython version), requirements.txt (the lock plus the service
wheel's own hash), SHA256SUMS and, for Linux, its Dockerfile with the matching
base image. Pond Common comes from --common-wheels. Requires uv (PATH or $UV).
Output must not exist; source copies keep setuptools clutter out of the tree.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _develop import load  # noqa: E402  (artifact and develop are loaded by build(), after its preflight)

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ("knowledge", "canvas", "sourcecache-d365", "fishmarket", "mcp-ferry")
DOCKERFILE = {"fishmarket": "fishmarket/deploy/Dockerfile"}
WINDOWS_PLATFORMS = ("win_amd64",)
TENDER = "mcp-tender"
PACKAGES = (*SERVICES, TENDER)

def run(*args, **kw):
    return subprocess.run(args, cwd=ROOT, check=True, capture_output=True, text=True, **kw).stdout


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def preflight(services, common_wheels):
    """Every input is checked before the output directory exists."""
    if common_wheels is None or not common_wheels.is_dir():
        raise FileNotFoundError(f"Common wheels directory missing: {common_wheels}")
    for service in services:
        if not (ROOT / service / "requirements.lock").is_file():
            raise FileNotFoundError(f"{service}/requirements.lock missing (scripts/lock.py)")
    return {"services": list(services)}


def build(out, target, services=SERVICES, python_version="3.14", common_wheels=None, python_image=None):
    if out.exists():
        raise SystemExit("output already exists; choose a new versioned directory")
    inputs = preflight(services, common_wheels)
    artifact, develop = load(common_wheels)
    platforms = develop.LINUX_PLATFORMS if target == "linux" else WINDOWS_PLATFORMS
    tool = develop.uv()
    out.mkdir(parents=True)
    image = python_image or f"python:{python_version}-slim"
    record = {"inputs": inputs, "target": target, "python": python_version, "uv": run(tool, "--version").strip(),
              "build_constraints_sha256": digest(ROOT / "scripts/build-constraints.txt"),
              "commit": run("git", "rev-parse", "HEAD").strip(),
              "dirty": bool(run("git", "status", "--porcelain").strip()), "services": {}}
    with tempfile.TemporaryDirectory(prefix="boring-services-build-") as temp:
        temp = Path(temp)
        run(tool, "venv", "--quiet", "--seed", str(temp / "pip"))
        tender_wheel = (build_wheel(develop, tool, temp, TENDER)
                        if "mcp-ferry" in services or TENDER in services else None)
        for service in services:
            root, dest = ROOT / service, out / service
            dest.mkdir()
            wheel = tender_wheel if service == TENDER else build_wheel(develop, tool, temp, service)
            own = dest / wheel.name
            shutil.copyfile(wheel, own)
            command = [str(temp / "pip/bin/python"), "-m", "pip", "download", "--quiet", "--no-deps",
                       "--require-hashes", "--only-binary=:all:", "--python-version", python_version,
                       "--implementation", "cp", "--find-links", str(common_wheels),
                       "--dest", str(dest), "-r", str(develop.target_lock(
                           temp / "pip/bin/python", root / "requirements.lock", temp / f"{service}.lock",
                           python_version, {"linux": "linux", "windows": "win32"}[target]))]
            for platform in platforms:
                command += ["--platform", platform]
            run(*command)
            lock = (root / "requirements.lock").read_text()
            local = [own]
            if service == "mcp-ferry":
                local.append(dest / tender_wheel.name)
                shutil.copyfile(tender_wheel, local[-1])
            for path in local:
                name, version = path.name.split("-")[:2]
                lock += f"{name.replace('_', '-')}=={version} \\\n    --hash=sha256:{digest(path)}\n"
            (dest / "requirements.txt").write_text(lock)
            if target == "linux" and service != TENDER:
                dockerfile = (ROOT / DOCKERFILE.get(service, f"{service}/Dockerfile")).read_text()
                dockerfile = re.sub(r"(?m)^ARG PYTHON_IMAGE=.*$", f"ARG PYTHON_IMAGE={image}", dockerfile, count=1)
                (dest / "Dockerfile").write_text(dockerfile)
            wheels = {p.name: digest(p) for p in sorted(dest.glob("*.whl"))}
            (dest / "SHA256SUMS").write_text("".join(f"{h}  {n}\n" for n, h in wheels.items()))
            record["services"][service] = {"wheel": own.name, "requirements_sha256": digest(dest / "requirements.txt"),
                                           "wheels": wheels}
    (out / "MANIFEST.json").write_text(json.dumps(record, indent=2) + "\n")
    for service in services:
        if service == TENDER:
            print(tender_artifact(out, record))
        elif service == "fishmarket" and target == "windows":
            print(fishmarket_windows_artifact(out, record))
        elif target == "linux":
            print(release_artifact(artifact, out, service, record))
    print(json.dumps({"target": target, "python": python_version, "services": list(record["services"])}))
    return record


def build_wheel(develop, tool, temp, service):
    copy = develop.package(ROOT, temp / f"src-{service}", service)
    wheel_dir = temp / f"wheel-{service}"
    run(tool, "build", "--build-constraint", str(ROOT / "scripts/build-constraints.txt"),
        "--wheel", "--out-dir", str(wheel_dir), str(copy),
        env=dict(os.environ, SOURCE_DATE_EPOCH=run("git", "log", "-1", "--format=%ct").strip()))
    wheel, = wheel_dir.glob("*.whl")
    return wheel


DEPLOY = {  # what each service's deploy needs to know (RELEASE.json)
    "knowledge": {"module": "boring_knowledge",
                  "data": {"file": "state/notebook.db", "query": "SELECT value FROM meta WHERE key = 'schema'"},
                  "data_generation": 3, "upgrades_from": 1},
    "canvas": {"module": "boring_canvas"},
    "fishmarket": {"module": "boring_fishmarket"},
    "sourcecache-d365": {"module": "boring_sourcecache_d365"},
    "mcp-ferry": {"module": "boring_mcp_ferry"},
}


INSTALL = {  # services that install themselves (deploy/install.py): the release's install/ files
    "canvas": {"compose.yaml": "canvas/deploy/compose.yaml", "canvas-admin": "canvas/deploy/canvas-admin"},
    "knowledge": {"compose.yaml": "knowledge/deploy/compose.yaml"},
    "fishmarket": {"compose.yaml": "fishmarket/deploy/compose.yaml"},
    "sourcecache-d365": {"compose.yaml": "sourcecache-d365/deploy/compose.yaml"},
    "mcp-ferry": {"compose.yaml": "mcp-ferry/deploy/compose.yaml"},
}


def tender_artifact(out, record):
    dest = out / TENDER
    version = record["services"][TENDER]["wheel"].split("-")[1]
    artifact = out / "artifacts" / f"boring-mcp-tender-{version}-{record['target']}-x86_64.zip"
    files = {f"wheels/{path.name}": path for path in dest.iterdir() if path.is_file()}
    files.update({name: ROOT / TENDER / name for name in ("README.md", "LICENSE", "COPYING.md")})
    files.update({f"install/{path.name}": path for path in (ROOT / TENDER / "install").iterdir() if path.is_file()})
    files["MANIFEST.json"] = out / "MANIFEST.json"
    return write_zip(artifact, files)


def fishmarket_windows_artifact(out, record):
    service = "fishmarket"
    version = record["services"][service]["wheel"].split("-")[1]
    artifact = out / "artifacts" / f"boring-fishmarket-{version}-windows-x86_64.zip"
    files = {f"wheels/{path.name}": path for path in (out / service).iterdir() if path.is_file()}
    files.update({name: ROOT / service / name for name in ("LICENSE", "COPYING.md")})
    files["INSTALL.md"] = ROOT / "INSTALL-FISHMARKET-WINDOWS.md"
    files["fishmarket/README.md"] = ROOT / service / "README.md"
    for name in ("CONFIGURATION.md", "fishmarket.svg", "fishmarket-dark.svg"):
        files[f"docs/{name}"] = ROOT / "docs" / name
    files.update({f"examples/{path.name}": path for path in (ROOT / "examples").iterdir() if path.is_file()})
    return write_zip(artifact, files)


def write_zip(artifact, files):
    artifact.parent.mkdir(exist_ok=True)
    stamp = time.gmtime(int(run("git", "log", "-1", "--format=%ct").strip()))[:6]
    with zipfile.ZipFile(artifact, "x") as archive:
        for name, path in sorted(files.items()):
            info = zipfile.ZipInfo(name, stamp)
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
    return artifact


def release_artifact(artifact, out, service, record):
    """OUT/boring-<service>-<version>-linux-x86_64.tar.gz: the install set as the
    image's build context, plus the deploy (boring-deploy from the Common wheels)
    and, for a service that installs itself, its install steps and templates."""
    dest = out / service
    version = record["services"][service]["wheel"].split("-")[1]
    files = {f"image/{p.name}": p for p in sorted(dest.iterdir()) if p.is_file()}
    files.update({f"install/{name}": ROOT / source for name, source in INSTALL.get(service, {}).items()})
    files.update({name: ROOT / name for name in ("LICENSE", "COPYING.md")})
    if service == "mcp-ferry":
        files["deploy.d/ferry_config.py"] = ROOT / "mcp-ferry/src/boring_mcp_ferry/config.py"
    extra = dict(DEPLOY[service])
    release = {"component": f"boring-{service}", "version": version, "runtime": "docker",
               "default_home": f"/opt/boring-{service}", "image": f"boring-{service}",
               "context": "image", "commit": record["commit"], **extra}
    install = ROOT / "deploy" / "install.py" if service in INSTALL else None
    return artifact.assemble(out / "artifacts", release, ROOT / "deploy" / "steps.py", files, install=install)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--target", choices=["linux", "windows"], required=True)
    parser.add_argument("--service", choices=PACKAGES, action="append", help="Build selected packages; default all services")
    parser.add_argument("--python-version", choices=["3.12", "3.13", "3.14"], default="3.14")
    parser.add_argument("--common-wheels", type=Path, required=True, help="Pond Common release wheels")
    parser.add_argument("--python-image", help="Linux base image (pin it by digest for deployments); "
                                               "default python:<version>-slim")
    args = parser.parse_args()
    build(args.out.resolve(), args.target, tuple(args.service) if args.service else SERVICES,
          args.python_version, args.common_wheels.resolve(), args.python_image)
