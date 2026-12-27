#!/usr/bin/env python3
"""Build SwiftForge runtime bundle: Debian 13 (trixie) slim arm64 rootfs
+ shared Node 22 + Python/pip/venv + git/curl + utilities + Pi preinstalled.

Real build, no emulation available on the x86_64 host:
  * Base rootfs = official library/debian:trixie-slim arm64 layer from Docker Hub
    (anonymous registry token, layer digest verified).
  * Extra packages = arm64 .debs from deb.debian.org (trixie / trixie-updates /
    trixie-security), dependency-resolved from the Packages indexes, SHA-256
    verified against the index, extracted (maintainer scripts do NOT run;
    the important side effects are reproduced manually and documented).
  * Node = official nodejs.org linux-arm64 tarball, SHASUMS256 verified.
  * Pi = npm install --ignore-scripts --os=linux --cpu=arm64, pinned version.

Output: swiftforge-runtime-debian13-arm64-v1.tar.gz (+ .sha256, MANIFEST.json,
BUNDLE_REPORT.md) in this directory. Rootfs at archive root (./usr, ./bin, ...).
"""
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK = HERE / "work"
CACHE = WORK / "cache"
ROOTFS = WORK / "rootfs"
OUT_TAR = HERE / "swiftforge-runtime-debian13-arm64-v1.tar.gz"
BUNDLE_VERSION = "v1"
NODE_VERSION = "22.24.0"
PI_PACKAGE = "@earendil-works/pi-coding-agent"
PI_VERSION = "1.12.0"
DEBIAN_SUITES = [
    # (suite, repo base url)
    ("trixie", "https://deb.debian.org/debian"),
    ("trixie-updates", "https://deb.debian.org/debian"),
    ("trixie-security", "https://deb.debian.org/debian-security"),
]
WANTED = [
    "python3", "python3-pip", "python3-venv",
    "git", "curl", "wget", "ca-certificates", "openssl",
    "ripgrep", "fd-find", "jq", "less", "nano", "procps",
    "unzip", "zip", "xz-utils", "zstd", "file", "tree",
    "openssh-client", "make", "patch", "sqlite3", "rsync",
    "tzdata", "bash-completion", "gawk", "bc", "tmux",
    "libstdc++6",  # Node needs libstdc++.so.6 / libgcc_s.so.1; slim may lack it
    "libxcb1",     # Pi pi-tui linux-arm64 native module needs libxcb.so.1
]
# Never download these even if a dependency asks (docs / service machinery that
# cannot work under PRoot). Their absence is recorded; dpkg status still lists
# the depending package, so apt inside the guest sees dependencies satisfied
# only if we also fake-install them -- we do NOT fake: see SKIP handling below.
SKIP_PACKAGES = set()  # filled only if resolver proves a doc-only dep; see report

log_lines = []
def log(msg):
    print(msg, flush=True)
    log_lines.append(str(msg))

def run(cmd, **kw):
    shown = [re.sub(r"Bearer \S+", "Bearer <redacted>", str(c)) for c in cmd]
    log("+ " + " ".join(shown))
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kw)

def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def download(url: str, dest: Path, sha256: str | None = None, headers=None):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        if sha256 is None or sha256_file(dest) == sha256:
            return dest
        dest.unlink()
    tmp = dest.with_suffix(dest.suffix + ".part")
    cmd = ["curl", "-fsSL", "--retry", "3", "--retry-delay", "2",
           "-o", str(tmp)]
    for h in headers or []:
        cmd += ["-H", h]
    cmd.append(url)
    run(cmd)
    if sha256 and sha256_file(tmp) != sha256:
        raise SystemExit(f"SHA256 mismatch for {url}")
    tmp.rename(dest)
    return dest

def dir_bytes(p: Path) -> int:
    total = 0
    for root, dirs, files in os.walk(p):
        for name in files:
            fp = Path(root) / name
            try:
                if not fp.is_symlink():
                    total += fp.stat().st_size
            except OSError:
                pass
    return total

def human(n):
    for unit in ["B", "KB", "MB", "GB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} TB"

# ---------------------------------------------------------------- base image
def fetch_base():
    info = {}
    token_file = CACHE / "docker-token.json"
    # Token is short-lived; always fetch fresh, never persist it.
    out = run(["curl", "-fsSL",
               "https://auth.docker.io/token?service=registry.docker.io"
               "&scope=repository:library/debian:pull"]).stdout
    token = json.loads(out)["token"]
    auth = [f"Authorization: Bearer {token}"]
    accept = ("Accept: application/vnd.oci.image.index.v1+json,"
              "application/vnd.docker.distribution.manifest.list.v2+json,"
              "application/vnd.oci.image.manifest.v1+json,"
              "application/vnd.docker.distribution.manifest.v2+json")
    idx_path = WORK / "debian-index.json"
    run(["curl", "-fsSL", "-H", auth[0], "-H", accept, "-o", str(idx_path),
         "https://registry-1.docker.io/v2/library/debian/manifests/trixie-slim"])
    index = json.loads(idx_path.read_text())
    arm = [m for m in index["manifests"]
           if m.get("platform", {}).get("architecture") == "arm64"
           and m.get("platform", {}).get("os") == "linux"]
    if not arm:
        raise SystemExit("no arm64 manifest in debian:trixie-slim index")
    digest = arm[0]["digest"]
    info["image"] = "library/debian:trixie-slim"
    info["arm64_manifest_digest"] = digest
    man_path = WORK / "debian-manifest.json"
    run(["curl", "-fsSL", "-H", auth[0], "-H", accept, "-o", str(man_path),
         f"https://registry-1.docker.io/v2/library/debian/manifests/{digest}"])
    manifest = json.loads(man_path.read_text())
    cfg_digest = manifest["config"]["digest"]
    cfg_path = CACHE / f"debian-config-{cfg_digest.split(':')[1][:16]}.json"
    download(f"https://registry-1.docker.io/v2/library/debian/blobs/{cfg_digest}",
             cfg_path, sha256=cfg_digest.split(":")[1], headers=auth)
    config = json.loads(cfg_path.read_text())
    info["image_created"] = config.get("created")
    info["image_config_arch"] = config.get("architecture")
    info["layers"] = []
    if ROOTFS.exists():
        shutil.rmtree(ROOTFS)
    ROOTFS.mkdir(parents=True)
    for layer in manifest["layers"]:
        d = layer["digest"]
        blob = CACHE / f"debian-layer-{d.split(':')[1][:16]}.tar.gz"
        download(f"https://registry-1.docker.io/v2/library/debian/blobs/{d}",
                 blob, sha256=d.split(":")[1], headers=auth)
        info["layers"].append({"digest": d, "size": layer.get("size"),
                               "mediaType": layer.get("mediaType")})
        extract_tar(blob, ROOTFS)
    log(f"base rootfs extracted: {human(dir_bytes(ROOTFS))}")
    return info

def safe_member_path(name: str):
    # Normalize ./usr/bin -> usr/bin ; reject absolute / traversal.
    parts = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    return "/".join(parts)

def extract_tar(archive: Path, dest: Path, file_list=None, overwrites=None):
    """Extract a tar (any compression tarfile knows) preserving symlinks,
    hardlinks, modes, owners. Device/fifo nodes are skipped (Android app
    extractor skips them too; PRoot binds /dev). Whiteouts are honoured."""
    skipped_special = []
    with tarfile.open(archive, "r:*") as tf:
        for m in tf:
            rel = safe_member_path(m.name)
            if rel is None or rel == "":
                continue
            base = os.path.basename(rel)
            if base.startswith(".wh."):
                target = dest / os.path.dirname(rel) / base[4:]
                if target.is_symlink() or target.is_file():
                    target.unlink()
                elif target.is_dir():
                    shutil.rmtree(target)
                continue
            path = dest / rel
            if file_list is not None:
                file_list.append("/" + rel + ("/" if m.isdir() else ""))
            if m.isdir():
                if path.is_symlink():
                    continue  # usrmerge symlink dir; keep it
                if path.exists() and not path.is_dir():
                    path.unlink()
                path.mkdir(parents=True, exist_ok=True)
                os.chmod(path, m.mode & 0o7777)
            elif m.issym():
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.is_dir() and not path.is_symlink():
                    if any(path.iterdir()):
                        log(f"  WARN symlink over non-empty dir skipped: {rel}")
                        continue
                    path.rmdir()
                elif path.exists() or path.is_symlink():
                    path.unlink()
                os.symlink(m.linkname, path)
            elif m.islnk():
                src_rel = safe_member_path(m.linkname)
                src = dest / src_rel if src_rel else None
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.exists() or path.is_symlink():
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
                if src is not None and src.exists() and not src.is_symlink():
                    os.link(src, path)
                elif src is not None and src.is_symlink():
                    os.symlink(os.readlink(src), path)
                else:
                    log(f"  WARN hardlink source missing: {rel} -> {m.linkname}")
            elif m.isfile():
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
                elif path.exists() and overwrites is not None:
                    overwrites.append(rel)
                src = tf.extractfile(m)
                with open(path, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                os.chmod(path, m.mode & 0o7777)
                try:
                    os.utime(path, (m.mtime, m.mtime))
                except OSError:
                    pass
            else:
                skipped_special.append(rel)
            try:
                if not path.is_symlink():
                    os.chown(path, m.uid, m.gid)
            except OSError:
                pass
    if skipped_special:
        log(f"  skipped special files ({len(skipped_special)}): {skipped_special[:10]}")
    return skipped_special

# ---------------------------------------------------------------- dpkg status
def parse_stanzas(text: str):
    stanzas, cur, last_key = [], {}, None
    for line in text.splitlines():
        if line.strip() == "":
            if cur:
                stanzas.append(cur)
            cur, last_key = {}, None
            continue
        if line[0] in " \t" and last_key:
            cur[last_key] += "\n" + line
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            cur[k.strip()] = v.strip()
            last_key = k.strip()
    if cur:
        stanzas.append(cur)
    return stanzas

def base_installed():
    status = ROOTFS / "var/lib/dpkg/status"
    installed = {}
    if status.exists():
        for st in parse_stanzas(status.read_text(errors="replace")):
            if st.get("Status", "").endswith("installed"):
                installed[st["Package"]] = st
    return installed

# ---------------------------------------------------------------- resolver
_cmp_cache = {}
def ver_cmp(a, b):
    key = (a, b)
    if key not in _cmp_cache:
        r = subprocess.run(["dpkg", "--compare-versions", a, "gt", b])
        if r.returncode == 0:
            _cmp_cache[key] = 1
        else:
            r = subprocess.run(["dpkg", "--compare-versions", a, "lt", b])
            _cmp_cache[key] = -1 if r.returncode == 0 else 0
    return _cmp_cache[key]

def ver_satisfies(version, op, wanted):
    if not op:
        return True
    c = ver_cmp(version, wanted)
    return {"<<": c < 0, "<=": c <= 0, "=": c == 0,
            ">=": c >= 0, ">>": c > 0, "<": c <= 0, ">": c >= 0}[op]

def parse_depends(field: str):
    """Return list of alternative-groups: [[(name, op, version), ...], ...]"""
    groups = []
    for group in field.split(","):
        group = group.strip()
        if not group:
            continue
        alts = []
        for alt in group.split("|"):
            alt = alt.strip()
            alt = re.sub(r"\[.*?\]", "", alt).strip()      # arch restrictions
            alt = re.sub(r"<.*?>", "", alt).strip()        # build profiles
            m = re.match(r"^([A-Za-z0-9.+-]+)(?::[A-Za-z0-9-]+)?\s*"
                         r"(?:\(\s*(<<|<=|=|>=|>>|<|>)\s*([^)]+)\))?$", alt)
            if m:
                alts.append((m.group(1), m.group(2),
                             m.group(3).strip() if m.group(3) else None))
            else:
                log(f"  WARN unparsed dependency: {alt!r}")
        if alts:
            groups.append(alts)
    return groups

def fetch_indexes():
    index = {}      # name -> best record
    provides = {}   # virtual -> [real names]
    for suite, base in DEBIAN_SUITES:
        url = f"{base}/dists/{suite}/main/binary-arm64/Packages.xz"
        dest = CACHE / f"Packages-{suite}-arm64.xz"
        # Indexes change; refetch each build (few MB).
        run(["curl", "-fsSL", "-o", str(dest), url])
        text = subprocess.run(["xz", "-dc", str(dest)], check=True,
                              capture_output=True, text=True).stdout
        count = 0
        for st in parse_stanzas(text):
            name = st.get("Package")
            if not name:
                continue
            count += 1
            st["_suite"] = suite
            st["_base"] = base
            cur = index.get(name)
            if cur is None or ver_cmp(st["Version"], cur["Version"]) > 0:
                index[name] = st
            for prov in parse_depends(st.get("Provides", "")):
                for pname, _, _ in prov:
                    provides.setdefault(pname, [])
                    if name not in provides[pname]:
                        provides[pname].append(name)
        log(f"index {suite}: {count} packages")
    log(f"merged index: {len(index)} package names")
    return index, provides

def resolve(wanted, index, provides, installed):
    selected = {}   # name -> index record to download
    queue = [(w, None, None) for w in wanted]
    problems = []
    def known_version(name):
        if name in selected:
            return selected[name]["Version"]
        if name in installed:
            return installed[name].get("Version")
        return None
    while queue:
        name, op, ver = queue.pop(0)
        kv = known_version(name)
        if kv is not None and ver_satisfies(kv, op, ver):
            continue
        if name in SKIP_PACKAGES:
            problems.append(f"skipped dependency {name}")
            continue
        rec = index.get(name)
        if rec is None:
            # virtual package: pick a provider (prefer already-known, else first)
            cands = provides.get(name, [])
            chosen = None
            for c in cands:
                if known_version(c) is not None:
                    chosen = c
                    break
            if chosen is None and cands:
                # Prefer small/known providers over exotic ones.
                pref = ["mawk", "gawk", "perl", "libcurl3-gnutls",
                        "ca-certificates", "nano", "less"]
                chosen = next((p for p in pref if p in cands), sorted(cands)[0])
            if chosen is None:
                problems.append(f"no candidate for {name} ({op} {ver})")
                continue
            queue.insert(0, (chosen, None, None))
            continue
        if not ver_satisfies(rec["Version"], op, ver):
            problems.append(
                f"{name} candidate {rec['Version']} does not satisfy {op} {ver} "
                f"(installed: {kv})")
            continue
        if name in selected:
            continue
        selected[name] = rec
        for field in ("Pre-Depends", "Depends"):
            for group in parse_depends(rec.get(field, "")):
                # satisfied already?
                sat = False
                for an, aop, aver in group:
                    av = known_version(an)
                    if av is not None and ver_satisfies(av, aop, aver):
                        sat = True
                        break
                    # virtual satisfied by a provider we know?
                    for prov in provides.get(an, []):
                        pv = known_version(prov)
                        if pv is not None and aop is None:
                            sat = True
                            break
                if sat:
                    continue
                # queue first alternative that exists (real or virtual)
                pick = None
                for an, aop, aver in group:
                    if an in index or an in provides:
                        pick = (an, aop, aver)
                        break
                if pick is None:
                    problems.append(f"{name}: no alternative in {group}")
                else:
                    queue.append(pick)
    return selected, problems

def topo_order(selected):
    """Dependencies before dependents (best effort)."""
    order, seen, temp = [], set(), set()
    def visit(name):
        if name in seen or name in temp or name not in selected:
            return
        temp.add(name)
        rec = selected[name]
        for field in ("Pre-Depends", "Depends"):
            for group in parse_depends(rec.get(field, "")):
                for an, _, _ in group:
                    if an in selected:
                        visit(an)
                        break
        temp.discard(name)
        seen.add(name)
        order.append(name)
    for n in sorted(selected):
        visit(n)
    return order

# ---------------------------------------------------------------- packages
def install_packages(selected, installed):
    deb_dir = CACHE / "debs"
    deb_dir.mkdir(parents=True, exist_ok=True)
    def fetch(name):
        rec = selected[name]
        fname = Path(rec["Filename"]).name
        dest = deb_dir / fname
        download(f"{rec['_base']}/{rec['Filename']}", dest,
                 sha256=rec.get("SHA256"))
        return name, dest
    debs = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for name, dest in ex.map(fetch, sorted(selected)):
            debs[name] = dest
    log(f"downloaded {len(debs)} debs, "
        f"{human(sum(d.stat().st_size for d in debs.values()))} total")

    info_dir = ROOTFS / "var/lib/dpkg/info"
    info_dir.mkdir(parents=True, exist_ok=True)
    status_stanzas = dict(installed)  # name -> stanza dict
    order = topo_order(selected)
    for name in order:
        rec = selected[name]
        deb = debs[name]
        # control metadata
        ctrl_dir = WORK / "control" / name
        if ctrl_dir.exists():
            shutil.rmtree(ctrl_dir)
        ctrl_dir.mkdir(parents=True)
        run(["dpkg-deb", "-e", str(deb), str(ctrl_dir)])
        control = parse_stanzas((ctrl_dir / "control").read_text(errors="replace"))[0]
        # filesystem tar
        fs_tar = WORK / "fs.tar"
        with open(fs_tar, "wb") as out:
            subprocess.run(["dpkg-deb", "--fsys-tarfile", str(deb)],
                           check=True, stdout=out)
        file_list, overwrites = [], []
        extract_tar(fs_tar, ROOTFS, file_list=file_list, overwrites=overwrites)
        if overwrites:
            log(f"  {name}: overwrote {len(overwrites)} existing files "
                f"(e.g. {overwrites[:3]})")
        # dpkg bookkeeping so apt/dpkg inside the guest work
        (info_dir / f"{name}.list").write_text("\n".join(sorted(set(file_list))) + "\n")
        for extra in ("md5sums", "conffiles", "triggers", "shlibs", "symbols"):
            src = ctrl_dir / extra
            if src.exists():
                shutil.copy2(src, info_dir / f"{name}.{extra}")
        stanza = {k: v for k, v in control.items()}
        stanza["Status"] = "install ok installed"
        # Keep a stable field order: Package, Status, then the rest.
        ordered = {"Package": stanza.pop("Package"), "Status": stanza.pop("Status")}
        ordered.update(stanza)
        status_stanzas[name] = ordered
    # write merged status
    status_path = ROOTFS / "var/lib/dpkg/status"
    chunks = []
    for name in sorted(status_stanzas):
        st = status_stanzas[name]
        lines = []
        for k, v in st.items():
            if k.startswith("_"):
                continue
            lines.append(f"{k}: {v}")
        chunks.append("\n".join(lines))
    status_path.write_text("\n\n".join(chunks) + "\n")
    # dpkg available / arch files
    (ROOTFS / "var/lib/dpkg/arch").write_text("arm64\nall\n")
    avail = ROOTFS / "var/lib/dpkg/available"
    if not avail.exists():
        avail.write_text("")
    log(f"dpkg status: {len(status_stanzas)} packages installed")
    return debs

# ---------------------------------------------------------------- node + pi
def install_node():
    base = f"https://nodejs.org/dist/v{NODE_VERSION}"
    sums = CACHE / f"SHASUMS256-v{NODE_VERSION}.txt"
    download(f"{base}/SHASUMS256.txt", sums)
    want = None
    for line in sums.read_text().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"node-v{NODE_VERSION}-linux-arm64.tar.xz":
            want = parts[0]
    if not want:
        raise SystemExit("node tarball not in SHASUMS256")
    tarball = CACHE / f"node-v{NODE_VERSION}-linux-arm64.tar.xz"
    download(f"{base}/node-v{NODE_VERSION}-linux-arm64.tar.xz", tarball, sha256=want)
    log(f"node tarball verified sha256={want[:16]}… {human(tarball.stat().st_size)}")
    dest = ROOTFS / "usr/local/node"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    tmp = WORK / "node-extract"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir()
    extract_tar(tarball, tmp)
    inner = next(tmp.iterdir())
    for child in inner.iterdir():
        shutil.move(str(child), str(dest / child.name))
    shutil.rmtree(tmp)
    bindir = ROOTFS / "usr/local/bin"
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in ("node", "npm", "npx", "corepack"):
        link = bindir / tool
        if link.exists() or link.is_symlink():
            link.unlink()
        os.symlink(f"/usr/local/node/bin/{tool}", link)
    return {"version": NODE_VERSION, "tarball_sha256": want,
            "tarball_bytes": tarball.stat().st_size}

def install_pi():
    dest = ROOTFS / "usr/local/agents/pi"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    env = dict(os.environ)
    env["npm_config_cache"] = str(WORK / "npm-cache")
    env["npm_config_audit"] = "false"
    env["npm_config_fund"] = "false"
    cmd = ["npm", "install", "--prefix", str(dest),
           "--ignore-scripts", "--omit=dev",
           "--os=linux", "--cpu=arm64", "--libc=glibc",
           "--no-audit", "--no-fund",
           f"{PI_PACKAGE}@{PI_VERSION}"]
    log("+ " + " ".join(cmd))
    r = subprocess.run(cmd, text=True, capture_output=True, env=env)
    log(r.stdout.strip()[-2000:])
    if r.returncode != 0:
        log("PI INSTALL FAILED:\n" + r.stderr.strip()[-4000:])
        return {"status": "failed", "version": PI_VERSION,
                "error_tail": r.stderr.strip()[-2000:]}
    pkg_json = dest / "node_modules/@earendil-works/pi-coding-agent/package.json"
    pkg = json.loads(pkg_json.read_text())
    bin_entry = pkg.get("bin", {})
    if isinstance(bin_entry, str):
        bin_entry = {"pi": bin_entry}
    cli_rel = bin_entry.get("pi", "dist/bundle/cli.js")
    cli = dest / "node_modules/@earendil-works/pi-coding-agent" / cli_rel
    wrapper = ROOTFS / "usr/local/bin/pi"
    wrapper.write_text(
        "#!/bin/sh\n"
        "# Pi (preinstalled) on the shared Node runtime.\n"
        f'exec /usr/local/bin/node "/usr/local/agents/pi/node_modules/'
        f'@earendil-works/pi-coding-agent/{cli_rel}" "$@"\n')
    os.chmod(wrapper, 0o755)
    if cli.exists():
        os.chmod(cli, 0o755)
    # remove npm's bin symlinks dir duplication? keep node_modules/.bin
    return {"status": "installed", "version": pkg.get("version"),
            "bin_entry": cli_rel, "cli_exists": cli.exists()}

# ---------------------------------------------------------------- guest config
def write_file(rel, content, mode=0o644):
    p = ROOTFS / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_symlink():
        p.unlink()
    p.write_text(content)
    os.chmod(p, mode)
    return p

def ensure_symlink(rel, target):
    p = ROOTFS / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_dir() and not p.is_symlink():
        if any(p.iterdir()):
            log(f"  WARN cannot symlink over non-empty dir {rel}")
            return
        p.rmdir()
    elif p.exists() or p.is_symlink():
        p.unlink()
    os.symlink(target, p)

def guest_config():
    # users: root + agent(1000)
    passwd = (ROOTFS / "etc/passwd").read_text() if (ROOTFS / "etc/passwd").exists() else ""
    lines = [l for l in passwd.splitlines() if l and not l.startswith(("root:", "agent:"))]
    lines.insert(0, "root:x:0:0:root:/root:/bin/bash")
    lines.append("agent:x:1000:1000:SwiftForge Agent:/home/agent:/bin/bash")
    write_file("etc/passwd", "\n".join(lines) + "\n")
    group = (ROOTFS / "etc/group").read_text() if (ROOTFS / "etc/group").exists() else ""
    glines = [l for l in group.splitlines() if l and not l.startswith(("root:", "agent:"))]
    glines.insert(0, "root:x:0:")
    glines.append("agent:x:1000:")
    write_file("etc/group", "\n".join(glines) + "\n")
    write_file("etc/shadow", "root:*:20000:0:99999:7:::\nagent:*:20000:0:99999:7:::\n", 0o640)
    write_file("etc/gshadow", "root:*::\nagent:*::\n", 0o640)
    write_file("etc/hostname", "swiftforge\n")
    write_file("etc/hosts",
               "127.0.0.1 localhost swiftforge\n::1 localhost ip6-localhost ip6-loopback\n")
    # Placeholder DNS; PRoot/app may bind a real resolv.conf over this.
    write_file("etc/resolv.conf",
               "# SwiftForge placeholder DNS (app/PRoot may bind over this file)\n"
               "nameserver 1.1.1.1\nnameserver 8.8.8.8\n")
    write_file("etc/nsswitch.conf",
               "passwd: files\ngroup: files\nshadow: files\nhosts: files dns\n"
               "networks: files\nprotocols: db files\nservices: db files\n"
               "ethers: db files\nrpc: db files\nnetgroup: nis\n")
    # apt sources (deb822) + keyring check
    keyring = ROOTFS / "usr/share/keyrings/debian-archive-keyring.gpg"
    log(f"debian-archive-keyring present: {keyring.exists()}")
    write_file("etc/apt/sources.list.d/debian.sources",
               "Types: deb\n"
               "URIs: http://deb.debian.org/debian\n"
               "Suites: trixie trixie-updates\n"
               "Components: main\n"
               "Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg\n\n"
               "Types: deb\n"
               "URIs: http://deb.debian.org/debian-security\n"
               "Suites: trixie-security\n"
               "Components: main\n"
               "Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg\n")
    write_file("etc/apt/sources.list", "# see sources.list.d/debian.sources\n")
    # Docker slim apt config: keep dpkg path-excludes (docs stay out on guest
    # apt installs), drop docker-clean (it deletes apt lists after every
    # install, forcing a re-download on a phone connection).
    for name in ("docker-clean",):
        p = ROOTFS / "etc/apt/apt.conf.d" / name
        if p.exists():
            p.unlink()
            log(f"removed apt config {name}")
    for p in sorted((ROOTFS / "etc/dpkg/dpkg.cfg.d").glob("*")) if (ROOTFS / "etc/dpkg/dpkg.cfg.d").exists() else []:
        log(f"dpkg cfg kept: {p.name}")
    # profile
    write_file("etc/profile.d/swiftforge.sh",
               "# SwiftForge runtime environment\n"
               "export PATH=/usr/local/bin:/usr/local/node/bin:/usr/local/sbin:"
               "/usr/sbin:/usr/bin:/sbin:/bin\n"
               "export LANG=C.UTF-8\n"
               "export LC_ALL=C.UTF-8\n"
               "export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt\n"
               "export SSL_CERT_DIR=/etc/ssl/certs\n"
               "export NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt\n"
               "export REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt\n"
               "export EDITOR=nano\n"
               "export PAGER=less\n"
               "export TERM=${TERM:-xterm-256color}\n"
               "export DEBIAN_FRONTEND=noninteractive\n")
    profile = ROOTFS / "etc/profile"
    if profile.exists():
        text = profile.read_text()
        if "swiftforge" not in text:
            profile.write_text(text + "\n# SwiftForge: profile.d is sourced by bash login shells;\n"
                               "[ -f /etc/profile.d/swiftforge.sh ] && . /etc/profile.d/swiftforge.sh\n")
    bashrc = ("# SwiftForge\n"
              "[ -f /etc/profile.d/swiftforge.sh ] && . /etc/profile.d/swiftforge.sh\n"
              "alias ll='ls -la'\n")
    write_file("home/agent/.bashrc", bashrc)
    write_file("root/.bashrc", bashrc)
    write_file("home/agent/.profile", bashrc)
    write_file("root/.profile", bashrc)
    # git system config (workspace bind mounts trip dubious-ownership checks)
    write_file("etc/gitconfig",
               "[init]\n\tdefaultBranch = main\n"
               "[safe]\n\tdirectory = *\n"
               "[core]\n\tautocrlf = false\n")
    # ssh: accept-new host keys (first connect in a sandbox)
    write_file("etc/ssh/ssh_config.d/10-swiftforge.conf",
               "Host *\n    StrictHostKeyChecking accept-new\n")
    # directories the guest / PRoot expects
    for d in ("dev/pts", "dev/shm", "proc", "sys", "run", "tmp", "var/tmp",
              "mnt", "media", "workspace", "home/agent/workspace",
              "home/agent/.cache", "home/agent/.config", "home/agent/.local/bin",
              "root/.cache", "var/log", "var/cache/apt/archives/partial",
              "var/lib/apt/lists/partial", "usr/local/share/swiftforge"):
        (ROOTFS / d).mkdir(parents=True, exist_ok=True)
    os.chmod(ROOTFS / "tmp", 0o1777)
    os.chmod(ROOTFS / "var/tmp", 0o1777)
    # alternatives / convenience symlinks (maintainer scripts never ran)
    def first_existing(*rels):
        for r in rels:
            if (ROOTFS / r).exists() or (ROOTFS / r).is_symlink():
                return r
        return None
    py = first_existing("usr/bin/python3.13", "usr/bin/python3")
    if py:
        ensure_symlink("usr/bin/python3", "/usr/bin/python3.13")
        ensure_symlink("usr/local/bin/python", "/usr/bin/python3")
        ensure_symlink("usr/local/bin/python3", "/usr/bin/python3")
    pip = first_existing("usr/bin/pip3", "usr/bin/pip")
    if pip:
        ensure_symlink("usr/bin/pip", "/usr/bin/pip3")
        ensure_symlink("usr/local/bin/pip", "/usr/bin/pip3")
        ensure_symlink("usr/local/bin/pip3", "/usr/bin/pip3")
    if (ROOTFS / "usr/bin/nano").exists():
        ensure_symlink("usr/bin/editor", "/usr/bin/nano")
        ensure_symlink("etc/alternatives/editor", "/usr/bin/nano")
    if (ROOTFS / "usr/bin/fdfind").exists():
        ensure_symlink("usr/local/bin/fd", "/usr/bin/fdfind")
    if (ROOTFS / "usr/bin/gawk").exists():
        ensure_symlink("etc/alternatives/awk", "/usr/bin/gawk")
        # /usr/bin/awk may already point at /etc/alternatives/awk
        awk = ROOTFS / "usr/bin/awk"
        if not (awk.is_symlink() and "alternatives" in os.readlink(awk)):
            ensure_symlink("usr/bin/awk", "/etc/alternatives/awk")
    # Some prebuilt arm64 binaries use /lib64/ld-linux-aarch64.so.1
    if not (ROOTFS / "lib64").exists() and not (ROOTFS / "lib64").is_symlink():
        os.symlink("usr/lib", ROOTFS / "lib64")
    # /bin/sh -> dash is in base; make sure bash exists at /bin/bash (usrmerge)
    log(f"bin -> {os.readlink(ROOTFS/'bin') if (ROOTFS/'bin').is_symlink() else 'dir'}; "
        f"usr/bin/bash exists: {(ROOTFS/'usr/bin/bash').exists()}")

def ca_certificates_fixup():
    """Reproduce update-ca-certificates: bundle + .pem links + hash links."""
    src_root = ROOTFS / "usr/share/ca-certificates"
    certs = sorted(src_root.rglob("*.crt")) if src_root.exists() else []
    if not certs:
        log("WARN no CA certs found in usr/share/ca-certificates")
        return {"count": 0}
    ssl_dir = ROOTFS / "etc/ssl/certs"
    ssl_dir.mkdir(parents=True, exist_ok=True)
    # clean stale generated links
    for p in ssl_dir.iterdir():
        if p.is_symlink():
            p.unlink()
    bundle_parts, conf_lines = [], []
    hash_counts = {}
    for cert in certs:
        rel = cert.relative_to(src_root)
        conf_lines.append(str(rel))
        data = cert.read_bytes()
        bundle_parts.append(data if data.endswith(b"\n") else data + b"\n")
        pem_name = cert.stem + ".pem"
        link = ssl_dir / pem_name
        if link.exists() or link.is_symlink():
            link.unlink()
        os.symlink(f"/usr/share/ca-certificates/{rel}", link)
        # subject hash symlink (openssl rehash style)
        r = subprocess.run(["openssl", "x509", "-hash", "-noout", "-in", str(cert)],
                           capture_output=True, text=True)
        h = r.stdout.strip()
        if h:
            n = hash_counts.get(h, 0)
            hash_counts[h] = n + 1
            hlink = ssl_dir / f"{h}.{n}"
            if hlink.exists() or hlink.is_symlink():
                hlink.unlink()
            os.symlink(pem_name, hlink)
    bundle = ssl_dir / "ca-certificates.crt"
    if bundle.is_symlink():
        bundle.unlink()
    bundle.write_bytes(b"".join(bundle_parts))
    write_file("etc/ca-certificates.conf", "\n".join(conf_lines) + "\n")
    log(f"CA bundle: {len(certs)} certs, {human(bundle.stat().st_size)}")
    return {"count": len(certs), "bundle_bytes": bundle.stat().st_size}

def ld_cache_fixup():
    """Host ldconfig is x86_64; generating an aarch64 cache with it is unsafe.
    Remove the stale base cache (it does not list newly added libs) and rely
    on glibc's compiled-in default search dirs. Verify those dirs are really
    compiled into the guest loader by scanning its strings."""
    loader = None
    for cand in ("usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1",
                 "lib/ld-linux-aarch64.so.1"):
        p = ROOTFS / cand
        if p.exists():
            loader = p.resolve() if p.is_symlink() else p
            # resolve() may escape rootfs for absolute symlinks; handle manually
            if p.is_symlink() and os.readlink(p).startswith("/"):
                loader = ROOTFS / os.readlink(p).lstrip("/")
            break
    strings_found = []
    if loader and loader.exists():
        data = loader.read_bytes()
        for s in (b"/lib/aarch64-linux-gnu", b"/usr/lib/aarch64-linux-gnu",
                  b"/lib", b"/usr/lib", b"ld.so.cache"):
            if s in data:
                strings_found.append(s.decode())
    removed = []
    for rel in ("etc/ld.so.cache", "var/cache/ldconfig/aux-cache"):
        p = ROOTFS / rel
        if p.exists() or p.is_symlink():
            p.unlink()
            removed.append(rel)
    write_file("etc/ld.so.conf.d/swiftforge.conf", "/usr/local/lib\n")
    conf = []
    confdir = ROOTFS / "etc/ld.so.conf.d"
    if confdir.exists():
        for p in sorted(confdir.glob("*.conf")):
            conf.append(f"{p.name}: {p.read_text(errors='replace').strip()}")
    log(f"ld loader: {loader}, default-dir strings: {strings_found}, "
        f"removed stale cache: {removed}")
    return {"loader": str(loader.relative_to(ROOTFS)) if loader else None,
            "loader_default_dir_strings": strings_found,
            "removed_stale_cache": removed, "ld_so_conf_d": conf}

# ---------------------------------------------------------------- trim
def trim():
    before = dir_bytes(ROOTFS)
    removed = {}
    def rm(rel, keep_copyright=False):
        p = ROOTFS / rel
        if not p.exists() and not p.is_symlink():
            return
        size = dir_bytes(p) if p.is_dir() and not p.is_symlink() else (
            p.stat().st_size if p.exists() and not p.is_symlink() else 0)
        if keep_copyright and p.is_dir():
            freed = 0
            for root, dirs, files in os.walk(p):
                for f in files:
                    if f != "copyright":
                        fp = Path(root) / f
                        freed += fp.stat().st_size if not fp.is_symlink() else 0
                        fp.unlink()
            # prune empty dirs
            for root, dirs, files in os.walk(p, topdown=False):
                for d in dirs:
                    try:
                        (Path(root) / d).rmdir()
                    except OSError:
                        pass
            removed[rel] = freed
            return
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
        removed[rel] = size
    # docs / man / locales -- NEVER ssl, certs, libc, openssl, .so, terminfo,
    # zoneinfo, gconv, keyrings.
    rm("usr/share/man"); rm("usr/share/info"); rm("usr/share/gtk-doc")
    rm("usr/share/help"); rm("usr/share/lintian"); rm("usr/share/locale")
    rm("usr/share/i18n"); rm("usr/share/doc", keep_copyright=True)
    rm("usr/share/gitweb")
    rm("usr/lib/locale/locale-archive")
    # python test/idle/turtle (stdlib proper stays, incl. ensurepip/venv/ssl)
    for rel in ("usr/lib/python3.13/test", "usr/lib/python3.13/idlelib",
                "usr/lib/python3.13/turtledemo",
                "usr/lib/python3.13/lib2to3/tests",
                "usr/lib/python3.13/ctypes/test",
                "usr/lib/python3.13/distutils/tests",
                "usr/lib/python3.13/unittest/test",
                "usr/lib/python3.13/sqlite3/test",
                "usr/lib/python3.13/tkinter"):
        rm(rel)
    # perl pod/docs
    for p in ROOTFS.glob("usr/share/perl/*/pod"):
        rm(str(p.relative_to(ROOTFS)))
    rm("usr/share/perl5/pod")
    # node docs/man
    rm("usr/local/node/share/doc"); rm("usr/local/node/share/man")
    rm("usr/local/node/lib/node_modules/npm/docs")
    rm("usr/local/node/lib/node_modules/npm/man")
    rm("usr/local/node/lib/node_modules/corepack/dist/corepack.js.map")
    # apt lists / caches
    for p in (ROOTFS / "var/lib/apt/lists").glob("*") if (ROOTFS / "var/lib/apt/lists").exists() else []:
        if p.is_file():
            rm(str(p.relative_to(ROOTFS)))
    for p in (ROOTFS / "var/cache/apt").glob("*.bin") if (ROOTFS / "var/cache/apt").exists() else []:
        rm(str(p.relative_to(ROOTFS)))
    for p in (ROOTFS / "var/cache/apt/archives").glob("*.deb") if (ROOTFS / "var/cache/apt/archives").exists() else []:
        rm(str(p.relative_to(ROOTFS)))
    rm("var/log/dpkg.log"); rm("var/log/apt")
    # __pycache__ / .pyc everywhere
    pyc_bytes = pyc_count = 0
    for root, dirs, files in os.walk(ROOTFS):
        if "__pycache__" in dirs:
            d = Path(root) / "__pycache__"
            pyc_bytes += dir_bytes(d)
            pyc_count += 1
            shutil.rmtree(d)
            dirs.remove("__pycache__")
        for f in files:
            if f.endswith((".pyc", ".pyo")):
                fp = Path(root) / f
                pyc_bytes += fp.stat().st_size
                fp.unlink()
    removed["__pycache__+*.pyc"] = pyc_bytes
    # source maps in pi / node_modules (runtime does not need them)
    map_bytes = map_count = 0
    agents = ROOTFS / "usr/local/agents"
    if agents.exists():
        for p in agents.rglob("*.map"):
            map_bytes += p.stat().st_size
            map_count += 1
            p.unlink()
    removed[f"pi source maps x{map_count}"] = map_bytes
    # Pi ships native prebuilds for other platforms; keep linux-arm64 only.
    plat_bytes = 0
    if agents.exists():
        for p in sorted(agents.rglob("*"), reverse=True):
            if p.is_dir() and not p.is_symlink() and (
                    p.name.startswith(("darwin", "win32"))
                    or p.name in ("linux-x64", "linux-arm", "linux-ia32")) and (
                    "native" in p.parts or "prebuilds" in p.parts):
                plat_bytes += dir_bytes(p)
                shutil.rmtree(p)
    removed["pi non-linux-arm64 native prebuilds"] = plat_bytes
    # Symlinks left dangling by doc/man trim (alternatives man pages, doc rst).
    dangling = 0
    for base in ("etc/alternatives", "usr/share/doc"):
        bp = ROOTFS / base
        if not bp.exists():
            continue
        for root, dirs, files in os.walk(bp):
            for name in dirs + files:
                p = Path(root) / name
                if not p.is_symlink():
                    continue
                t = os.readlink(p)
                resolved = Path(os.path.normpath(
                    (ROOTFS / t.lstrip("/")) if t.startswith("/")
                    else (p.parent / t)))
                if not resolved.exists() and not resolved.is_symlink():
                    p.unlink()
                    dangling += 1
    removed[f"dangling doc/man symlinks x{dangling}"] = 0
    log(f"removed {dangling} dangling doc/man symlinks")
    after = dir_bytes(ROOTFS)
    log(f"trim: {human(before)} -> {human(after)} "
        f"(freed {human(before - after)})")
    for k, v in sorted(removed.items(), key=lambda kv: -kv[1]):
        if v:
            log(f"  trimmed {k}: {human(v)}")
    return {"before": before, "after": after,
            "removed": {k: v for k, v in removed.items() if v}}

def hardlinks_to_symlinks():
    """Android extractor copies hardlink content, so a hardlinked git-core
    (100+ links to the git binary) would explode extracted size on the phone.
    Convert every hardlink group to one real file + relative symlinks."""
    groups = {}
    for root, dirs, files in os.walk(ROOTFS):
        for f in files:
            p = Path(root) / f
            if p.is_symlink():
                continue
            st = p.stat()
            if st.st_nlink > 1:
                groups.setdefault((st.st_dev, st.st_ino), []).append(p)
    converted = 0
    saved = 0
    examples = []
    for paths in groups.values():
        if len(paths) < 2:
            continue
        # canonical: shortest path, prefer usr/bin
        paths.sort(key=lambda p: (0 if "/usr/bin/" in str(p) else 1, len(str(p))))
        canon = paths[0]
        size = canon.stat().st_size
        for p in paths[1:]:
            rel_target = os.path.relpath(canon, p.parent)
            p.unlink()
            os.symlink(rel_target, p)
            converted += 1
            saved += size
            if len(examples) < 8:
                examples.append(f"{p.relative_to(ROOTFS)} -> {rel_target}")
    log(f"hardlinks converted to symlinks: {converted} "
        f"(avoided ~{human(saved)} of copied content on Android extract)")
    return {"converted": converted, "avoided_copy_bytes": saved,
            "examples": examples}

def component_sizes():
    comps = {
        "usr/local/node": "Node + npm/npx/corepack",
        "usr/local/agents/pi": "Pi",
        "usr/lib/python3.13": "Python stdlib",
        "usr/lib/python3": "Python dist-packages (pip/setuptools/wheel)",
        "usr/lib/git-core": "git-core",
        "usr/share/ca-certificates": "CA certs source",
        "etc/ssl": "OpenSSL config + CA bundle",
        "usr/lib/aarch64-linux-gnu": "shared libraries",
        "usr/bin": "usr/bin binaries",
        "usr/share": "usr/share (after trim)",
        "var/lib/dpkg": "dpkg database",
    }
    out = {}
    for rel, label in comps.items():
        p = ROOTFS / rel
        out[rel] = {"label": label, "bytes": dir_bytes(p) if p.exists() else 0}
    return out

def make_tar():
    if OUT_TAR.exists():
        OUT_TAR.unlink()
    # GNU format: long file names use 'L' entries (app extractor handles them).
    # Symlink targets are checked <=100 chars in verify (extractor truncates
    # longer link names; GNU 'K' long-link entries are NOT handled by the app).
    cmd = (f"tar --format=gnu --sort=name --numeric-owner --owner=0 --group=0 "
           f"-cf - -C {ROOTFS} . | gzip -9 -n > {OUT_TAR}")
    log("+ " + cmd)
    r = subprocess.run(["bash", "-c", cmd], text=True, capture_output=True)
    if r.returncode != 0:
        raise SystemExit(f"tar failed: {r.stderr[-2000:]}")
    if r.stderr.strip():
        log("tar stderr: " + r.stderr.strip()[-1000:])
    sha = sha256_file(OUT_TAR)
    (HERE / (OUT_TAR.name + ".sha256")).write_text(f"{sha}  {OUT_TAR.name}\n")
    log(f"archive: {OUT_TAR.name} {human(OUT_TAR.stat().st_size)} sha256={sha}")
    return sha

def count_files(root: Path):
    files = symlinks = dirs = 0
    for r, d, f in os.walk(root):
        dirs += len(d)
        for name in f:
            if (Path(r) / name).is_symlink():
                symlinks += 1
            else:
                files += 1
        # symlinked dirs appear in d
        for name in list(d):
            if (Path(r) / name).is_symlink():
                symlinks += 1
                dirs -= 1
    return {"files": files, "symlinks": symlinks, "dirs": dirs}

def main():
    plan_only = "--plan-only" in sys.argv
    WORK.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    base_info = fetch_base()
    installed = base_installed()
    log(f"base packages installed: {len(installed)}")
    for probe in ("bash", "coreutils", "libc6", "apt", "dpkg", "ca-certificates",
                  "curl", "git", "python3", "libstdc++6", "openssl", "perl-base",
                  "debian-archive-keyring", "tzdata"):
        st = installed.get(probe)
        log(f"  base {probe}: {st['Version'] if st else 'NOT in slim'}")
    index, provides = fetch_indexes()
    selected, problems = resolve(WANTED, index, provides, installed)
    log(f"resolver: {len(selected)} packages to download")
    total_dl = sum(int(r.get("Size", 0)) for r in selected.values())
    total_inst = sum(int(r.get("Installed-Size", 0)) * 1024 for r in selected.values())
    for name in sorted(selected):
        r = selected[name]
        log(f"  {name} {r['Version']} [{r['_suite']}] "
            f"dl {human(int(r.get('Size',0)))} inst {human(int(r.get('Installed-Size',0))*1024)}")
    log(f"resolver totals: download {human(total_dl)}, "
        f"installed-size sum {human(total_inst)}")
    if problems:
        log("RESOLVER PROBLEMS:")
        for p in problems:
            log("  " + p)
    if plan_only:
        log("plan-only: stopping before package install")
        return
    if problems:
        raise SystemExit("resolver problems, refusing to build a broken bundle")

    base_bytes = dir_bytes(ROOTFS)
    install_packages(selected, installed)
    after_pkgs = dir_bytes(ROOTFS)
    log(f"after packages: {human(after_pkgs)} (+{human(after_pkgs-base_bytes)})")
    node_info = install_node()
    after_node = dir_bytes(ROOTFS)
    log(f"after node: {human(after_node)} (+{human(after_node-after_pkgs)})")
    pi_info = install_pi()
    after_pi = dir_bytes(ROOTFS)
    log(f"after pi: {human(after_pi)} (+{human(after_pi-after_node)}) pi={pi_info}")
    guest_config()
    ca_info = ca_certificates_fixup()
    ld_info = ld_cache_fixup()
    trim_info = trim()
    hl_info = hardlinks_to_symlinks()
    comps = component_sizes()
    counts = count_files(ROOTFS)
    extracted = dir_bytes(ROOTFS)
    # version marker inside rootfs
    pkg_versions = {n: selected[n]["Version"] for n in sorted(selected)}
    write_file("etc/swiftforge-runtime-release",
               f"SWIFTFORGE_RUNTIME_VERSION={BUNDLE_VERSION}\n"
               f"DEBIAN=13 (trixie) slim arm64\n"
               f"NODE={NODE_VERSION}\n"
               f"PI={pi_info.get('version')} status={pi_info.get('status')}\n"
               f"BUILT_UTC={started}\n")
    manifest = {
        "bundle": OUT_TAR.name,
        "bundle_version": BUNDLE_VERSION,
        "built_utc": started,
        "arch": "arm64 (aarch64)",
        "base_image": base_info,
        "node": node_info,
        "pi": {**pi_info, "package": PI_PACKAGE},
        "ca_certificates": ca_info,
        "ld": ld_info,
        "packages_downloaded": pkg_versions,
        "packages_in_base": {n: installed[n].get("Version") for n in sorted(installed)},
        "wanted": WANTED,
        "component_sizes_bytes": comps,
        "trim": trim_info,
        "hardlinks": hl_info,
        "rootfs_counts": counts,
        "extracted_bytes": extracted,
    }
    write_file("usr/local/share/swiftforge/runtime-manifest.json",
               json.dumps(manifest, indent=2) + "\n")
    # External manifest is authoritative: recount now that the internal
    # manifest copy + release file exist inside the rootfs.
    manifest["rootfs_counts"] = count_files(ROOTFS)
    manifest["extracted_bytes"] = dir_bytes(ROOTFS)
    manifest["internal_manifest_note"] = (
        "usr/local/share/swiftforge/runtime-manifest.json inside the rootfs "
        "predates final archive fields (sha256/compressed/recount)")
    sha = make_tar()
    manifest["compressed_bytes"] = OUT_TAR.stat().st_size
    manifest["sha256"] = sha
    manifest["archive_layout"] = "rootfs at archive root (./usr, ./bin, ...), GNU tar, gzip -9"
    (HERE / "MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n")
    (WORK / "build-manifest-partial.json").write_text(json.dumps(manifest, indent=2))
    log(f"DONE extracted={human(extracted)} compressed={human(OUT_TAR.stat().st_size)} "
        f"files={counts} sha256={sha}")

if __name__ == "__main__":
    main()
