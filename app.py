from __future__ import annotations

import json
import configparser
import os
import re
import shutil
import subprocess
import webbrowser
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_file
from werkzeug.serving import make_server


ROOT = Path(__file__).resolve().parent
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
SETTINGS_FILE = CONFIG_HOME / "igloo" / "settings.json"


def default_archive_dir() -> Path:
    configured = os.environ.get("APP_ARCHIVE_HOME")
    return Path(configured).expanduser().resolve() if configured else (ROOT / "archives").resolve()


def load_archive_dir() -> Path:
    try:
        value = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get("archive_dir")
        if isinstance(value, str) and value.strip():
            return Path(value).expanduser().resolve()
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return default_archive_dir()


DATA_DIR = load_archive_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)
app = Flask(__name__)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
SETTINGS_LOCK = threading.Lock()


def run_command(args: list[str], timeout: int = 180, cwd: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, text=True, capture_output=True, timeout=timeout, check=False, cwd=cwd, env=env)


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def linux_ready() -> bool:
    return os.name == "posix" and Path("/etc/os-release").exists()


def os_metadata() -> dict:
    values: dict[str, str] = {}
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key] = value.strip().strip('"')
    except OSError:
        pass
    return {"id": values.get("ID", "unknown").lower(), "name": values.get("PRETTY_NAME", values.get("NAME", "Unknown OS")), "version": values.get("VERSION_ID", "unknown"), "architecture": os.uname().machine if hasattr(os, "uname") else "unknown"}


def get_installed_apps() -> list[dict]:
    items: list[dict] = []
    if linux_ready() and command_exists("dpkg-query"):
        result = run_command(["dpkg-query", "-W", "-f=${binary:Package}\t${Version}\t${db:Status-Status}\t${binary:Summary}\n"])
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                fields = line.split("\t", 3)
                if len(fields) == 4 and fields[2] == "installed":
                    items.append({"id": fields[0], "name": fields[0], "version": fields[1], "description": fields[3], "source": "apt", "kind": "package", "installed": True})
    if linux_ready() and command_exists("snap"):
        result = run_command(["snap", "list", "--unicode=never"], timeout=30)
        if result.returncode == 0:
            for line in result.stdout.splitlines()[1:]:
                fields = line.split(maxsplit=5)
                if len(fields) >= 4:
                    notes = fields[5].lower() if len(fields) > 5 else ""
                    items.append({"id": fields[0], "name": fields[0], "version": fields[1], "description": f"Snap package · {fields[3]}", "source": "snap", "kind": "package", "installed": True, "channel": fields[3], "revision": fields[2], "confinement": "classic" if "classic" in notes else "strict"})
    if linux_ready() and command_exists("flatpak"):
        for scope in ("user", "system"):
            result = run_command(["flatpak", "list", f"--{scope}", "--app", "--columns=application,name,version,branch,origin,description,arch"], timeout=30)
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    fields = line.split("\t")
                    if len(fields) >= 5 and fields[0]:
                        items.append({"id": fields[0], "name": fields[1] or fields[0], "version": fields[2], "branch": fields[3], "remote": fields[4], "description": fields[5] if len(fields) > 5 else "", "architecture": fields[6] if len(fields) > 6 else "", "installation": scope, "source": "flatpak", "kind": "application", "installed": True})
    return sorted(items, key=lambda x: (x["source"], x["name"].lower()))


def apt_candidate_version(package: str) -> str:
    result = run_command(["apt-cache", "policy", package], timeout=20)
    match = re.search(r"^\s*Candidate:\s*(\S+)", result.stdout, re.MULTILINE)
    return match.group(1) if match and match.group(1) != "(none)" else ""


def apt_package_info(package: str) -> dict | None:
    if not linux_ready() or not command_exists("apt-cache") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:-]*", package):
        return None
    version = apt_candidate_version(package)
    if not version:
        return None
    result = run_command(["apt-cache", "show", "--no-all-versions", package], timeout=20)
    description = ""
    for line in result.stdout.splitlines():
        if line.startswith("Description:"):
            description = line.partition(":")[2].strip()
            break
    return {"id": package, "name": description or package, "version": version, "description": description, "source": "apt", "kind": "package", "installed": False}


def search_apt_apps(query: str, limit: int = 30) -> list[dict]:
    if not linux_ready() or not command_exists("apt-cache") or len(query.strip()) < 2:
        return []
    result = run_command(["apt-cache", "search", "--names-only", re.escape(query.strip())], timeout=30)
    installed = {item["id"] for item in get_installed_apps() if item["source"] == "apt"}
    found: list[dict] = []
    seen: set[str] = set()
    for line in result.stdout.splitlines():
        package, separator, description = line.partition(" - ")
        package = package.strip()
        if not separator or package in seen or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:-]*", package):
            continue
        version = apt_candidate_version(package)
        if not version:
            continue
        seen.add(package)
        found.append({"id": package, "name": description.strip() or package, "version": version, "description": description.strip(), "source": "apt", "kind": "package", "installed": package in installed})
        if len(found) >= limit:
            break
    return found


def search_snap_apps(query: str, limit: int = 30) -> list[dict]:
    if not linux_ready() or not command_exists("snap") or len(query.strip()) < 2:
        return []
    result = run_command(["snap", "find", "--unicode=never", query.strip()], timeout=60)
    if result.returncode != 0:
        return []
    installed = {item["id"] for item in get_installed_apps() if item["source"] == "snap"}
    found: list[dict] = []
    for line in result.stdout.splitlines()[1:]:
        fields = line.split(maxsplit=6)
        if len(fields) < 7 or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", fields[0]):
            continue
        channel = fields[3]
        notes = fields[5].lower()
        found.append({"id": fields[0], "name": fields[6].strip() or fields[0], "version": fields[1], "description": fields[6].strip(), "source": "snap", "kind": "package", "installed": fields[0] in installed, "channel": channel, "revision": fields[2], "confinement": "classic" if "classic" in notes else "strict"})
        if len(found) >= limit:
            break
    return found


def flatpak_remote_rows() -> list[tuple[str, str, str]]:
    if not linux_ready() or not command_exists("flatpak"):
        return []
    rows: list[tuple[str, str, str]] = []
    for scope in ("user", "system"):
        result = run_command(["flatpak", "remotes", f"--{scope}", "--columns=name,url"], timeout=30)
        if result.returncode == 0:
            rows.extend((parts[0], parts[1], scope) for line in result.stdout.splitlines() if len(parts := line.split("\t", 1)) == 2)
    return rows


def search_flatpak_apps(query: str, limit: int = 30) -> list[dict]:
    if not linux_ready() or not command_exists("flatpak") or len(query.strip()) < 2:
        return []
    installed = {item["id"] for item in get_installed_apps() if item["source"] == "flatpak"}
    found: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    needle = query.casefold()
    for remote, _url, scope in flatpak_remote_rows():
        result = run_command(["flatpak", "remote-ls", f"--{scope}", "--app", "--columns=application,name,description,branch,version,arch", remote], timeout=90)
        if result.returncode != 0:
            continue
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) < 6 or not fields[0]:
                continue
            app_id, name, description, branch, version, architecture = fields[:6]
            if needle not in " ".join((app_id, name, description)).casefold():
                continue
            key = (app_id, remote, branch)
            if key in seen:
                continue
            seen.add(key)
            found.append({"id": app_id, "name": name or app_id, "description": description, "branch": branch or "stable", "version": version, "architecture": architecture, "remote": remote, "installation": scope, "source": "flatpak", "kind": "application", "installed": app_id in installed})
            if len(found) >= limit:
                return found
    return found


def flatpak_package_info(app_id: str) -> dict | None:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", app_id):
        return None
    for item in search_flatpak_apps(app_id, limit=100):
        if item["id"] == app_id:
            return item
    return None


def snap_package_info(package: str) -> dict | None:
    if not linux_ready() or not command_exists("snap") or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", package):
        return None
    result = run_command(["snap", "info", "--verbose", "--unicode=never", package], timeout=60)
    if result.returncode != 0:
        return None
    summary = ""
    version = "Store version"
    channel = "latest/stable"
    revision = ""
    confinement = "strict"
    for line in result.stdout.splitlines():
        if line.startswith("summary:"):
            summary = line.partition(":")[2].strip()
        if line.startswith("confinement:") and line.partition(":")[2].strip() == "classic":
            confinement = "classic"
        if line.startswith("notes:") and "classic" in line.partition(":")[2].lower():
            confinement = "classic"
        match = re.match(r"^\s*latest/stable:\s+(\S+)", line)
        if match:
            version = match.group(1)
            revision_match = re.search(r"\((\d+)\)", line)
            revision = revision_match.group(1) if revision_match else ""
    return {"id": package, "name": summary or package, "version": version, "description": summary, "source": "snap", "kind": "package", "installed": False, "channel": channel, "revision": revision, "confinement": confinement}


def apt_dependency_names(package: str) -> list[str]:
    """Resolve the installed dependency closure using apt's metadata."""
    found: list[str] = []
    visited: set[str] = set()
    queue = [package]
    while queue and len(visited) < 1500:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)
        result = run_command(["apt-cache", "depends", current], timeout=30)
        for line in result.stdout.splitlines():
            value = line.strip()
            if value.startswith(("Depends:", "PreDepends:")):
                dep = value.split(":", 1)[1].strip().split()[0]
                dep = dep.split("[", 1)[0].strip()
                # apt-cache can show virtual alternatives, keep concrete package names only.
                if dep and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:-]*", dep) and dep not in visited:
                    queue.append(dep)
    return sorted(visited)


def save_manifest(directory: Path, payload: dict, readme: str) -> None:
    (directory / "archive.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    (directory / "README.txt").write_text(readme, encoding="utf-8")


def archive_apt(job_id: str, item: dict, directory: Path) -> None:
    package = item["id"]
    if not linux_ready() or not command_exists("apt-cache") or not command_exists("apt-get"):
        raise RuntimeError("APT archiving is available on Debian and Ubuntu Linux only.")
    update_job(job_id, progress=5, stage="analyzing", message="Checking the app and its dependencies")
    dependencies = apt_dependency_names(package)
    app_dir = directory / "staging-app"
    dependencies_dir = directory / "staging-dependencies"
    app_dir.mkdir(parents=True, exist_ok=True)
    dependencies_dir.mkdir(parents=True, exist_ok=True)
    versions: dict[str, str] = {}
    missing: list[str] = []
    for i, dep in enumerate(dependencies):
        version = apt_candidate_version(dep)
        if not version:
            query = run_command(["dpkg-query", "-W", "-f=${Version}", dep], timeout=15)
            version = query.stdout.strip() if query.returncode == 0 else ""
        versions[dep] = version
        spec = f"{dep}={version}" if version else dep
        is_app = dep == package
        download_dir = app_dir if is_app else dependencies_dir
        download = run_command(["apt-get", "download", spec], timeout=120, cwd=download_dir)
        if download.returncode != 0:
            missing.append(spec)
            with (directory / "download-notes.txt").open("a", encoding="utf-8") as notes:
                notes.write(f"Could not download {spec}: {(download.stderr or download.stdout).strip()}\n")
        update_job(job_id, progress=10 + int(65 * (i + 1) / max(1, len(dependencies))), stage="downloading", current=i + 1, total=len(dependencies), message=f"Downloading package {i + 1} of {len(dependencies)}")

    app_files = sorted(app_dir.glob("*.deb"))
    dependency_files = sorted(dependencies_dir.glob("*.deb"))
    if not app_files:
        raise RuntimeError(f"Could not download the selected app package {package}. Check repository access and installed package versions.")
    if missing:
        raise RuntimeError(f"Could not download {len(missing)} required package(s), so Igloo did not create an incomplete bundle. See download-notes.txt for details.")

    host = os_metadata()
    package_architecture = host["architecture"]
    if command_exists("dpkg-deb"):
        field = run_command(["dpkg-deb", "-f", str(app_files[0]), "Architecture"], timeout=15)
        if field.returncode == 0 and field.stdout.strip():
            package_architecture = field.stdout.strip()
    version = versions.get(package, item.get("version", ""))
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", package).strip("._") or "application"
    safe_version = re.sub(r"[^A-Za-z0-9_.-]+", "_", version).strip("._") or "version-unknown"
    bundle_name = f"{safe_name}-{safe_version}-{package_architecture}.zip"
    bundle_path = directory / bundle_name
    app_file = app_files[0]
    install_command = f"sudo apt install ./{app_file.name}"
    if dependency_files:
        install_command += " ./dependencies/*.deb"
    update_job(job_id, progress=80, stage="packaging", message="Packing the app, dependencies and install guide")
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        bundle.write(app_file, app_file.name)
        bundle.writestr("dependencies/", "")
        for dependency_file in dependency_files:
            bundle.write(dependency_file, f"dependencies/{dependency_file.name}")

    manifest = {
        "id": job_id,
        "name": item.get("description") or item["name"],
        "package_name": package,
        "description": item.get("description", ""),
        "source": "apt",
        "package_manager": "apt",
        "version": version,
        "architecture": package_architecture,
        "host_architecture": host["architecture"],
        "created": datetime.now(timezone.utc).isoformat(),
        "os": host,
        "dependencies": [{"name": name, "version": versions[name]} for name in dependencies if name != package],
        "files": 1 + len(dependency_files),
        "archive_file": bundle_name,
        "app_file": app_file.name,
    }
    readme = (
        f"Igloo package bundle\n\nApplication: {manifest['name']}\nPackage: {package}\nVersion: {version}\n"
        f"Package architecture: {package_architecture}\nLinux distribution: {host['name']}\nLinux version: {host['version']}\n"
        f"Host architecture: {host['architecture']}\nCreated: {manifest['created']}\n\n"
        f"Contents\n./{app_file.name}\n./dependencies/ ({len(dependency_files)} package files)\n./archive.json\n\n"
        "Install after extracting this ZIP on a compatible Debian or Ubuntu system:\n"
        f"{install_command}\n\n"
        "The bundle includes required Depends and Pre-Depends. Optional recommended packages are not included.\n"
    )
    save_manifest(directory, manifest, readme)
    with zipfile.ZipFile(bundle_path, "a", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        bundle.write(directory / "archive.json", "archive.json")
        bundle.writestr("README.txt", readme)
    shutil.rmtree(app_dir, ignore_errors=True)
    shutil.rmtree(dependencies_dir, ignore_errors=True)
    update_job(job_id, progress=100, stage="complete", message=f"Created {bundle_name} with the app and {len(dependency_files)} dependencies", state="done", archive=manifest)


def snap_base_name(package: str) -> str:
    info = run_command(["snap", "info", "--verbose", "--unicode=never", package], timeout=60)
    snap_type = "app"
    for line in info.stdout.splitlines():
        match = re.match(r"^\s*base:\s*([a-z0-9][a-z0-9-]*)\s*$", line)
        if match:
            return match.group(1)
        type_match = re.match(r"^\s*type:\s*([a-z0-9-]+)\s*$", line)
        if type_match:
            snap_type = type_match.group(1)
    if info.returncode != 0:
        raise RuntimeError("Could not inspect the snap base dependency.")
    return "" if snap_type == "base" else "core"


def snap_download(package: str, directory: Path, channel: str) -> tuple[Path, Path]:
    result = run_command(["snap", "download", f"--channel={channel}", package], timeout=900, cwd=directory)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip() or f"Could not download snap {package}.")
    snap_files = sorted(directory.glob("*.snap"))
    assertion_files = sorted(directory.glob("*.assert"))
    if not snap_files or not assertion_files:
        raise RuntimeError(f"Snap Store did not provide both the package and its signed assertion for {package}.")
    return snap_files[-1], assertion_files[-1]


def flatpak_remote_config(remote: str, scope: str) -> dict[str, str]:
    if scope == "user":
        data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")).expanduser()
        config_path = Path(os.environ.get("FLATPAK_USER_DIR", data_home / "flatpak")) / "repo" / "config"
    else:
        system_dir = Path(os.environ.get("FLATPAK_SYSTEM_DIR", "/var/lib/flatpak"))
        config_path = system_dir / "repo" / "config"
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read(config_path, encoding="utf-8")
    except (OSError, configparser.Error):
        return {}
    for section in config.sections():
        if section.startswith('remote "') and section.endswith('"') and section[8:-1] == remote:
            return {key: value for key, value in config.items(section)}
    return {}


def archive_snap(job_id: str, item: dict, directory: Path) -> None:
    if not linux_ready() or not command_exists("snap"):
        raise RuntimeError("Snap archiving is available on Linux with snapd installed.")
    package = item["id"]
    channel = item.get("channel") or "latest/stable"
    staging_app = directory / "staging-app"
    staging_dependencies = directory / "staging-dependencies"
    staging_app.mkdir(parents=True, exist_ok=True)
    staging_dependencies.mkdir(parents=True, exist_ok=True)
    update_job(job_id, progress=12, stage="downloading", message="Downloading the snap and its signed store assertion")
    app_snap, app_assertion = snap_download(package, staging_app, channel)
    base = snap_base_name(package)
    dependency_files: list[Path] = []
    if base:
        update_job(job_id, progress=55, stage="downloading", message=f"Downloading the required {base} base snap")
        base_snap, base_assertion = snap_download(base, staging_dependencies, "latest/stable")
        dependency_files = [base_snap, base_assertion]
    host = os_metadata()
    revision_match = re.search(r"_(\d+)\.snap$", app_snap.name)
    revision = revision_match.group(1) if revision_match else "unknown"
    version = item.get("version") or "Store version"
    store_info = run_command(["snap", "info", "--unicode=never", package], timeout=60)
    channel_match = re.search(r"^\s*" + re.escape(channel) + r":\s+(\S+)", store_info.stdout, re.MULTILINE)
    if channel_match:
        version = channel_match.group(1)
    confinement = item.get("confinement", "strict")
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", package).strip("._") or "snap"
    safe_version = re.sub(r"[^A-Za-z0-9_.-]+", "_", version).strip("._") or "version-unknown"
    bundle_name = f"{safe_name}-{safe_version}-{host['architecture']}.zip"
    bundle_path = directory / bundle_name
    update_job(job_id, progress=82, stage="packaging", message="Packing the snap, assertions and install guide")
    manifest = {
        "id": job_id,
        "name": item.get("name") or package,
        "package_name": package,
        "source": "snap",
        "package_manager": "snap",
        "version": version,
        "revision": revision,
        "channel": channel,
        "base": base,
        "confinement": confinement,
        "architecture": host["architecture"],
        "created": datetime.now(timezone.utc).isoformat(),
        "os": host,
        "dependencies": [base] if base else [],
        "files": 2 + len(dependency_files),
        "archive_file": bundle_name,
        "app_file": app_snap.name,
    }
    readme_lines = [
        "Igloo Snap bundle",
        "",
        f"Application: {manifest['name']}",
        f"Snap name: {package}",
        f"Store version: {version}",
        f"Revision: {revision}",
        f"Channel: {channel}",
        f"Architecture: {host['architecture']}",
        f"Linux distribution: {host['name']}",
        f"Linux version: {host['version']}",
        f"Base dependency: {base or 'None detected'}",
        f"Created: {manifest['created']}",
        "",
        "Contents",
        f"./{app_snap.name}",
        f"./{app_assertion.name}",
    ]
    for path in dependency_files:
        readme_lines.append(f"./dependencies/{path.name}")
    readme_lines.extend(["", "Install on a compatible Linux system with snapd installed:"])
    for path in dependency_files:
        if path.suffix == ".assert":
            readme_lines.append(f"sudo snap ack ./dependencies/{path.name}")
    for path in dependency_files:
        if path.suffix == ".snap":
            readme_lines.append(f"sudo snap install ./dependencies/{path.name}")
    install_suffix = " --classic" if confinement == "classic" else ""
    readme_lines.extend([f"sudo snap ack ./{app_assertion.name}", f"sudo snap install ./{app_snap.name}{install_suffix}", ""])
    readme = "\n".join(readme_lines)
    save_manifest(directory, manifest, readme)
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        bundle.write(app_snap, app_snap.name)
        bundle.write(app_assertion, app_assertion.name)
        bundle.write(directory / "archive.json", "archive.json")
        bundle.writestr("README.txt", readme)
        for path in dependency_files:
            bundle.write(path, f"dependencies/{path.name}")
    shutil.rmtree(staging_app, ignore_errors=True)
    shutil.rmtree(staging_dependencies, ignore_errors=True)
    update_job(job_id, progress=100, stage="complete", message=f"Created {bundle_name} with the snap and signed assertion", state="done", archive=manifest)


def archive_flatpak(job_id: str, item: dict, directory: Path) -> None:
    if not linux_ready() or not command_exists("flatpak"):
        raise RuntimeError("Flatpak archiving requires Flatpak to be installed on Linux.")
    remote = item.get("remote", "")
    scope = item.get("installation", "user")
    remote_row = next((row for row in flatpak_remote_rows() if row[0] == remote and row[2] == scope), None)
    if not remote_row:
        raise RuntimeError("The Flatpak remote for this app is no longer configured. Refresh the catalog and try again.")
    remote_url = remote_row[1]
    source_config = flatpak_remote_config(remote, scope)
    if not remote_url:
        raise RuntimeError("Could not read the URL for the configured Flatpak remote.")
    app_id = item["id"]
    branch = item.get("branch") or "stable"
    architecture = item.get("architecture") or os_metadata()["architecture"]
    ref = f"app/{app_id}/{architecture}/{branch}"
    staging = directory / "staging-flatpak"
    flatpak_user_dir = staging / "user-installation"
    flatpak_user_dir.mkdir(parents=True, exist_ok=True)
    flatpak_env = os.environ.copy()
    flatpak_env["FLATPAK_USER_DIR"] = str(flatpak_user_dir)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", app_id).strip("._") or "flatpak-app"
    portable_remote = f"igloo-{safe_name.lower()}"
    update_job(job_id, progress=8, stage="analyzing", message="Preparing the Flatpak app and runtime bundle")
    key_data = source_config.get("gpgkey", "").strip()
    verified = source_config.get("gpg-verify", "true").lower() in {"true", "1", "yes"}
    if verified and not key_data:
        raise RuntimeError("The Flatpak remote is signed but its trusted key could not be read from its local configuration.")
    collection_id = source_config.get("collection-id", "").strip()
    remote_config_path = staging / "source.flatpakrepo"
    remote_config_lines = ["[Flatpak Repo]", f"Title={remote}", f"Url={remote_url}"]
    if collection_id:
        remote_config_lines.append(f"CollectionID={collection_id}")
    if key_data:
        remote_config_lines.append(f"GPGKey={''.join(key_data.split())}")
    remote_config_path.write_text("\n".join(remote_config_lines) + "\n", encoding="utf-8")
    add_remote_args = ["flatpak", "remote-add", "--user", "--if-not-exists"]
    if not verified:
        add_remote_args.append("--no-gpg-verify")
    add_remote_args.extend(["--from", portable_remote, str(remote_config_path)])
    added_remote = run_command(add_remote_args, timeout=120, env=flatpak_env)
    if added_remote.returncode != 0:
        raise RuntimeError((added_remote.stderr or added_remote.stdout).strip() or f"Could not prepare Flatpak remote {remote} for the isolated download.")
    download = run_command(["flatpak", "install", "--user", "--assumeyes", "--noninteractive", portable_remote, ref], timeout=1800, env=flatpak_env)
    if download.returncode != 0:
        raise RuntimeError((download.stderr or download.stdout).strip() or f"Could not download Flatpak app {app_id}.")
    update_job(job_id, progress=64, stage="packaging", message="Collecting the app and runtime files into a portable repository")
    export_dir = staging / "export"
    create = run_command(["flatpak", "create-usb", "--user", str(export_dir), ref], timeout=1800, env=flatpak_env)
    if create.returncode != 0:
        raise RuntimeError((create.stderr or create.stdout).strip() or f"Could not build a portable Flatpak repository for {app_id}.")
    repo_source = export_dir / ".ostree" / "repo"
    if not repo_source.is_dir():
        raise RuntimeError("Flatpak did not create the portable repository for this app.")
    host = os_metadata()
    version = item.get("version") or "Store version"
    safe_version = re.sub(r"[^A-Za-z0-9_.-]+", "_", version).strip("._") or "version-unknown"
    bundle_name = f"{safe_name}-{safe_version}-{architecture}.zip"
    bundle_path = directory / bundle_name
    archive_ref = f"{app_id}/{architecture}/{branch}"
    flatpakrepo_name = f"{safe_name}.flatpakrepo"
    remote_title = " ".join(str(item.get("name") or app_id).split())
    flatpakrepo_lines = ["[Flatpak Repo]", f"Title={remote_title}", f"Url={remote_url}"]
    if collection_id:
        flatpakrepo_lines.append(f"CollectionID={collection_id}")
    if key_data:
        flatpakrepo_lines.append(f"GPGKey={''.join(key_data.split())}")
    flatpakrepo_path = directory / flatpakrepo_name
    flatpakrepo_path.write_text("\n".join(flatpakrepo_lines) + "\n", encoding="utf-8")
    manifest = {
        "id": job_id,
        "name": item.get("name") or app_id,
        "package_name": app_id,
        "source": "flatpak",
        "package_manager": "flatpak",
        "version": version,
        "branch": branch,
        "remote": remote,
        "collection_id": collection_id,
        "architecture": architecture,
        "created": datetime.now(timezone.utc).isoformat(),
        "os": host,
        "files": sum(1 for path in repo_source.rglob("*") if path.is_file()),
        "archive_file": bundle_name,
        "app_file": flatpakrepo_name,
        "remote_file": flatpakrepo_name,
    }
    readme = (
        "Igloo Flatpak bundle\n\n"
        f"Application: {manifest['name']}\nFlatpak ID: {app_id}\nVersion: {version}\nBranch: {branch}\n"
        f"Architecture: {architecture}\nLinux distribution: {host['name']}\nLinux version: {host['version']}\n"
        f"Source remote: {remote or 'configured Flatpak remote'}\nCreated: {manifest['created']}\n\n"
        "Contents\n./dependencies/flatpak-repository/ contains the app, runtimes, and repository metadata.\n"
        f"./{flatpakrepo_name} contains the trusted source details.\n./archive.json contains the archive details.\n\n"
        "Install on a compatible Linux system with Flatpak installed:\n"
        "1. Extract this ZIP.\n"
        f"2. Add the source: flatpak remote-add --user --if-not-exists igloo-archive ./{flatpakrepo_name}\n"
        f"3. Install from the included repository: flatpak install --user --sideload-repo=./dependencies/flatpak-repository {portable_remote} {archive_ref}\n"
        "\nThe included repository supplies the app and its runtime dependencies. A source remote with no collection ID may still need an internet connection.\n"
    )
    save_manifest(directory, manifest, readme)
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for path in repo_source.rglob("*"):
            if path.is_file() and not path.is_symlink():
                bundle.write(path, f"dependencies/flatpak-repository/{path.relative_to(repo_source).as_posix()}")
        bundle.write(directory / "archive.json", "archive.json")
        bundle.write(flatpakrepo_path, flatpakrepo_name)
        bundle.writestr("README.txt", readme)
    flatpakrepo_path.unlink(missing_ok=True)
    shutil.rmtree(staging, ignore_errors=True)
    update_job(job_id, progress=100, stage="complete", message=f"Created {bundle_name} with the Flatpak app and runtime repository", state="done", archive=manifest)


def update_job(job_id: str, **values) -> None:
    with JOBS_LOCK:
        JOBS[job_id].update(values)


def run_archive(job_id: str, item: dict) -> None:
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", item["id"]).strip("._") or "application"
    host = os_metadata()
    with SETTINGS_LOCK:
        archive_root = DATA_DIR
    directory = archive_root / item["source"] / host["id"] / host["version"] / f"{safe_name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    directory.mkdir(parents=True, exist_ok=False)
    update_job(job_id, directory=str(directory))
    try:
        {"apt": archive_apt, "snap": archive_snap, "flatpak": archive_flatpak}[item["source"]](job_id, item, directory)
    except Exception as exc:
        for temporary_path in (directory / "staging-app", directory / "staging-dependencies", directory / "staging-flatpak"):
            if temporary_path.is_dir():
                shutil.rmtree(temporary_path, ignore_errors=True)
        for bundle_path in directory.glob("*.zip"):
            bundle_path.unlink(missing_ok=True)
        for remote_file in directory.glob("*.flatpakrepo"):
            remote_file.unlink(missing_ok=True)
        (directory / "archive.json").unlink(missing_ok=True)
        (directory / "README.txt").unlink(missing_ok=True)
        update_job(job_id, state="error", message=str(exc), progress=0)
        (directory / "error.txt").write_text(str(exc), encoding="utf-8")


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/status")
def status():
    return jsonify({"platform": "linux", "host": os_metadata(), "apt": linux_ready() and command_exists("apt-get"), "snap": linux_ready() and command_exists("snap"), "flatpak": linux_ready() and command_exists("flatpak"), "archive_dir": str(DATA_DIR), "default_archive_dir": str(default_archive_dir())})


@app.post("/api/settings/archive-location")
def update_archive_location():
    data = request.get_json(silent=True) or {}
    with SETTINGS_LOCK:
        return apply_archive_location(data)


def apply_archive_location(data: dict):
    global DATA_DIR
    use_default = bool(data.get("use_default"))
    raw_path = str(data.get("path", "")).strip()
    if not use_default and not raw_path:
        return jsonify({"error": "Choose a folder path."}), 400

    with JOBS_LOCK:
        if any(job.get("state") == "running" for job in JOBS.values()):
            return jsonify({"error": "Wait for the current archive to finish before changing its location."}), 409

    selected = default_archive_dir() if use_default else Path(raw_path).expanduser()
    if not selected.is_absolute():
        selected = ROOT / selected
    selected = selected.resolve()
    try:
        selected.mkdir(parents=True, exist_ok=True)
        if not selected.is_dir() or not os.access(selected, os.W_OK):
            return jsonify({"error": "Igloo cannot write to that folder."}), 400
        if use_default:
            SETTINGS_FILE.unlink(missing_ok=True)
        else:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            temporary_settings = SETTINGS_FILE.with_suffix(".tmp")
            temporary_settings.write_text(json.dumps({"archive_dir": str(selected)}, indent=2), encoding="utf-8")
            temporary_settings.replace(SETTINGS_FILE)
    except OSError as exc:
        return jsonify({"error": f"Could not use that folder: {exc}"}), 400

    DATA_DIR = selected
    return jsonify({"archive_dir": str(DATA_DIR), "default_archive_dir": str(default_archive_dir())})


@app.get("/api/apps")
def apps():
    return jsonify(get_installed_apps())


@app.get("/api/catalog")
def catalog():
    query = request.args.get("q", "").strip()
    source = request.args.get("source", "apt")
    if source not in {"apt", "snap", "flatpak", "all"}:
        return jsonify([])
    results = []
    if source in {"apt", "all"}:
        results.extend(search_apt_apps(query))
    if source in {"snap", "all"}:
        results.extend(search_snap_apps(query))
    if source in {"flatpak", "all"}:
        results.extend(search_flatpak_apps(query))
    return jsonify(results)


@app.get("/api/archives")
def archives():
    result = []
    for manifest_path in DATA_DIR.rglob("archive.json"):
        try:
            entry = json.loads(manifest_path.read_text(encoding="utf-8"))
            entry["path"] = str(manifest_path.parent)
            result.append(entry)
        except (OSError, json.JSONDecodeError):
            continue
    return jsonify(sorted(result, key=lambda x: x.get("created", ""), reverse=True))


@app.get("/api/archives/<archive_id>/download")
def download_archive(archive_id: str):
    for manifest_path in DATA_DIR.rglob("archive.json"):
        try:
            entry = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        archive_name = entry.get("archive_file")
        if entry.get("id") != archive_id or not isinstance(archive_name, str) or Path(archive_name).name != archive_name:
            continue
        bundle_path = manifest_path.parent / archive_name
        if bundle_path.is_file():
            return send_file(bundle_path, as_attachment=True, download_name=archive_name)
        break
    return jsonify({"error": "Archive ZIP not found."}), 404


@app.post("/api/archive")
def create_archive():
    data = request.get_json(silent=True) or {}
    item_id, source = data.get("id"), data.get("source")
    if not item_id or source not in {"apt", "snap", "flatpak"}:
        return jsonify({"error": "Choose an available APT, Snap, or Flatpak package."}), 400
    item = next((x for x in get_installed_apps() if x["id"] == item_id and x["source"] == source), None)
    if not item and source == "apt":
        item = apt_package_info(item_id)
    if not item and source == "snap":
        item = snap_package_info(item_id)
    if not item and source == "flatpak":
        item = flatpak_package_info(item_id)
    if not item:
        return jsonify({"error": "That app is not available from the configured Linux package sources."}), 404
    job_id = uuid.uuid4().hex[:12]
    with SETTINGS_LOCK:
        with JOBS_LOCK:
            JOBS[job_id] = {"id": job_id, "state": "running", "progress": 2, "stage": "preparing", "message": "Preparing archive"}
        threading.Thread(target=run_archive, args=(job_id, item), daemon=True).start()
    return jsonify({"id": job_id}), 202


@app.get("/api/jobs/<job_id>")
def job(job_id):
    with JOBS_LOCK:
        value = JOBS.get(job_id)
    return (jsonify(value), 200) if value else (jsonify({"error": "Job not found"}), 404)


if __name__ == "__main__":
    if not linux_ready():
        raise SystemExit("Igloo requires Linux. Start it with ./start.sh on a Linux system.")
    try:
        preferred_port = int(os.environ.get("PORT", "8765"))
    except ValueError:
        preferred_port = 8765
    if not 1 <= preferred_port <= 65535:
        preferred_port = 8765

    server = None
    for candidate_port in (*range(preferred_port, 65536), 0):
        try:
            server = make_server("127.0.0.1", candidate_port, app, threaded=True)
            break
        except OSError:
            continue

    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}"
    print(f"Igloo is ready at {url}", flush=True)
    threading.Timer(0.5, lambda: webbrowser.open(url, new=2)).start()
    server.serve_forever()

