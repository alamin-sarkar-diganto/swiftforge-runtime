#!/usr/bin/env python3
"""Verify swiftforge-runtime-*.tar.gz without an arm64 device.

Checks (all on the x86_64 host, nothing is executed from the rootfs):
  1. GNU tar re-extracts cleanly; key files exist with exec bits.
  2. Android-extractor simulation: a faithful re-implementation of the app's
     extractTarGz (Storage.kt) -- ustar + GNU 'L' longname + pax path,
     symlink/hardlink handling, exec-bit-only modes, traversal guard --
     extracts the archive and the result is checked the same way.
     This catches long symlink targets (>100 chars, truncated by the app),
     hardlink copy blow-up, and missing exec bits before a phone does.
  3. ELF architecture of key binaries + every .node native module (file/readelf).
  4. DT_NEEDED closure: every needed soname of every ELF in the rootfs must
     exist in the guest library dirs or the binary's RUNPATH (guest paths).
  5. Symlink scan: broken symlinks when absolute targets are resolved
     inside the rootfs (as PRoot would).
Writes verify-results.json next to this script. Exit 1 on hard failures.
"""
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TAR = Path(sys.argv[1]) if len(sys.argv) > 1 else \
    HERE / "swiftforge-runtime-debian13-arm64-v1.tar.gz"
WORK = HERE / "work"
KEY_FILES = [
    "usr/bin/bash", "usr/bin/git", "usr/bin/curl", "usr/bin/python3.13",
    "usr/bin/rg", "usr/bin/jq", "usr/bin/ssh", "usr/bin/openssl",
    "usr/local/node/bin/node", "usr/local/bin/pi", "usr/local/bin/node",
    "etc/ssl/certs/ca-certificates.crt", "etc/passwd",
    "etc/apt/sources.list.d/debian.sources",
    "usr/share/keyrings/debian-archive-keyring.gpg",
    "usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1",
    "usr/lib/aarch64-linux-gnu/libc.so.6",
    "usr/lib/aarch64-linux-gnu/libssl.so.3",
    "usr/lib/aarch64-linux-gnu/libstdc++.so.6",
]
EXEC_FILES = [f for f in KEY_FILES if f.startswith(("usr/bin/", "usr/local/"))]
LIB_DIRS = ["lib/aarch64-linux-gnu", "usr/lib/aarch64-linux-gnu",
            "lib", "usr/lib", "usr/local/lib"]

results = {"tar": str(TAR), "failures": [], "warnings": []}
def fail(msg):
    results["failures"].append(msg)
    print("FAIL:", msg)
def warn(msg):
    results["warnings"].append(msg)
    print("WARN:", msg)
def ok(msg):
    print("ok:", msg)

def human(n):
    for unit in ["B", "KB", "MB", "GB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} TB"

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

def check_rootfs(root: Path, label: str):
    info = {}
    missing = [f for f in KEY_FILES
               if not (root / f).exists() and not (root / f).is_symlink()]
    # follow symlinks with guest-absolute resolution
    def guest_exists(rel):
        p = root / rel
        seen = 0
        while p.is_symlink() and seen < 20:
            t = os.readlink(p)
            p = (root / t.lstrip("/")) if t.startswith("/") else (p.parent / t)
            p = Path(os.path.normpath(p))
            seen += 1
        return p.exists()
    missing = [f for f in KEY_FILES if not guest_exists(f)]
    if missing:
        fail(f"[{label}] key files missing: {missing}")
    else:
        ok(f"[{label}] all {len(KEY_FILES)} key files present")
    not_exec = []
    for f in EXEC_FILES:
        p = root / f
        # resolve guest symlink chain to the real file for the exec bit
        seen = 0
        while p.is_symlink() and seen < 20:
            t = os.readlink(p)
            p = (root / t.lstrip("/")) if t.startswith("/") else (p.parent / t)
            p = Path(os.path.normpath(p))
            seen += 1
        if p.exists() and not os.access(p, os.X_OK):
            not_exec.append(f)
    if not_exec:
        fail(f"[{label}] not executable: {not_exec}")
    else:
        ok(f"[{label}] key binaries executable")
    info["bytes"] = dir_bytes(root)
    counts = {"files": 0, "symlinks": 0, "dirs": 0}
    for r, d, f in os.walk(root):
        counts["dirs"] += len([x for x in d if not (Path(r) / x).is_symlink()])
        counts["symlinks"] += len([x for x in d if (Path(r) / x).is_symlink()])
        for name in f:
            if (Path(r) / name).is_symlink():
                counts["symlinks"] += 1
            else:
                counts["files"] += 1
    info["counts"] = counts
    ok(f"[{label}] extracted {human(info['bytes'])} counts={counts}")
    return info

# ---------------------------------------------------------- android sim
def safe_resolve(dest: Path, rel: str):
    """Mirror Kotlin safeResolve: canonicalFile (resolves symlinks in the
    existing prefix) must stay inside dest."""
    target = Path(os.path.realpath(dest / rel))
    root = Path(os.path.realpath(dest))
    if target == root or str(target).startswith(str(root) + os.sep):
        return dest / rel  # keep lexical path for creation, like File(base, rel)
    return None

def android_extract(tar_gz: Path, dest: Path):
    """Faithful port of extractTarGz in Storage.kt. Returns (count, stats)."""
    dest.mkdir(parents=True, exist_ok=True)
    stats = {"long_link_targets": [], "skipped_types": {}, "symlinks": 0,
             "hardlink_copies": 0, "hardlink_copy_bytes": 0, "dirs": 0}
    count = 0
    long_name = None
    with gzip.open(tar_gz, "rb") as tar:
        while True:
            header = tar.read(512)
            if len(header) < 512 or header == b"\x00" * 512:
                break
            def s(off, ln):
                return header[off:off + ln].decode("utf-8", "replace").rstrip("\x00 ")
            name = s(0, 100)
            prefix = s(345, 155)
            if prefix:
                name = f"{prefix}/{name}"
            size_s = s(124, 12).strip()
            size = int(size_s, 8) if size_s else 0
            mode_s = s(100, 8).strip()
            mode = int(mode_s, 8) if mode_s else 0
            typ = chr(header[156])
            link = s(157, 100)
            blocks = (size + 511) // 512
            if typ == "L":
                data = tar.read(blocks * 512)
                long_name = data[:size].decode("utf-8", "replace").rstrip("\x00")
            elif typ in ("x", "g"):
                data = tar.read(blocks * 512)
                m = re.search(r"path=([^\n]+)", data[:size].decode("utf-8", "replace"))
                if m:
                    long_name = m.group(1)
            elif typ == "5":
                rel = long_name or name; long_name = None
                t = safe_resolve(dest, rel)
                if t is not None:
                    t.mkdir(parents=True, exist_ok=True)
                    stats["dirs"] += 1
                tar.read(blocks * 512)
            elif typ == "2":
                rel = long_name or name; long_name = None
                if len(link) >= 100:
                    stats["long_link_targets"].append((rel, link))
                t = safe_resolve(dest, rel)
                if t is not None and link:
                    try:
                        t.parent.mkdir(parents=True, exist_ok=True)
                        if t.exists() or t.is_symlink():
                            t.unlink()
                        os.symlink(link, t)
                        stats["symlinks"] += 1
                    except OSError:
                        pass
                tar.read(blocks * 512)
            elif typ == "1":
                rel = long_name or name; long_name = None
                if len(link) >= 100:
                    stats["long_link_targets"].append((rel, link))
                t = safe_resolve(dest, rel)
                src = safe_resolve(dest, link)
                if t is not None and src is not None and src.is_file():
                    t.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, t)
                    stats["hardlink_copies"] += 1
                    stats["hardlink_copy_bytes"] += t.stat().st_size
                    count += 1
                tar.read(blocks * 512)
            elif typ in ("0", "\x00"):
                rel = long_name or name; long_name = None
                t = safe_resolve(dest, rel)
                if t is None:
                    tar.read(blocks * 512)
                else:
                    t.parent.mkdir(parents=True, exist_ok=True)
                    remaining = size
                    with open(t, "wb") as out:
                        while remaining > 0:
                            chunk = tar.read(min(65536, remaining))
                            if not chunk:
                                break
                            out.write(chunk)
                            remaining -= len(chunk)
                    pad = blocks * 512 - size
                    if pad > 0:
                        tar.read(pad)
                    if mode & 0o111:
                        os.chmod(t, 0o755)
                    count += 1
            else:
                long_name = None
                stats["skipped_types"][typ] = stats["skipped_types"].get(typ, 0) + 1
                tar.read(blocks * 512)
    return count, stats

# ---------------------------------------------------------- ELF checks
def elf_info(path: Path):
    """Return (machine, needed[], runpath) or None if not ELF."""
    try:
        with open(path, "rb") as f:
            magic = f.read(20)
    except OSError:
        return None
    if len(magic) < 20 or magic[:4] != b"\x7fELF":
        return None
    machine = int.from_bytes(magic[18:20], "little")
    needed, runpath = [], ""
    r = subprocess.run(["readelf", "-d", str(path)], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        m = re.search(r"\(NEEDED\).*\[(.+)\]", line)
        if m:
            needed.append(m.group(1))
        m = re.search(r"\((?:RUNPATH|RPATH)\).*\[(.+)\]", line)
        if m:
            runpath = m.group(1)
    return machine, needed, runpath

def elf_checks(root: Path):
    # library sonames available in guest dirs
    sonames = set()
    for d in LIB_DIRS:
        p = root / d
        if p.is_dir():
            for entry in p.iterdir():
                sonames.add(entry.name)
    # also any .so anywhere (dlopen-by-path libs) for reference
    all_so = set()
    elf_files = []
    for r, dirs, files in os.walk(root):
        for name in files:
            p = Path(r) / name
            if p.is_symlink():
                continue
            if ".so" in name:
                all_so.add(name)
            info = elf_info(p)
            if info:
                elf_files.append((p, info))
    wrong_arch = []
    missing_needed = {}
    for p, (machine, needed, runpath) in elf_files:
        rel = str(p.relative_to(root))
        if machine != 183:  # EM_AARCH64
            wrong_arch.append((rel, machine))
        run_dirs = []
        for rp in runpath.split(":"):
            rp = rp.replace("$ORIGIN", "/" + str(p.parent.relative_to(root)))
            rp = rp.replace("${ORIGIN}", "/" + str(p.parent.relative_to(root)))
            if rp.startswith("/"):
                run_dirs.append(root / rp.lstrip("/"))
        for need in needed:
            if need in sonames:
                continue
            if any((d / need).exists() for d in run_dirs):
                continue
            # sibling dir (dlopen modules next to their libs)
            if (p.parent / need).exists():
                continue
            missing_needed.setdefault(need, []).append(rel)
    results["elf_count"] = len(elf_files)
    ok(f"ELF files scanned: {len(elf_files)}")
    if wrong_arch:
        fail(f"non-aarch64 ELF files: {wrong_arch[:20]}")
    else:
        ok("all ELF files are aarch64 (EM_AARCH64)")
    if missing_needed:
        for need, users in sorted(missing_needed.items()):
            warn(f"DT_NEEDED {need} not in guest lib dirs; used by "
                 f"{len(users)} file(s), e.g. {users[:3]}")
        results["missing_needed"] = {k: v[:5] for k, v in missing_needed.items()}
    else:
        ok("DT_NEEDED closure complete in guest lib dirs")
    # key binaries via `file`
    file_out = {}
    for f in ("usr/bin/bash", "usr/local/node/bin/node", "usr/bin/python3.13",
              "usr/bin/git", "usr/bin/curl"):
        r = subprocess.run(["file", "-b", str(root / f)],
                           capture_output=True, text=True)
        file_out[f] = r.stdout.strip()
        print(f"  file {f}: {file_out[f]}")
    results["file_key_binaries"] = file_out
    node_native = [str(p.relative_to(root)) for p, _ in elf_files
                   if p.suffix == ".node"]
    results["native_node_modules"] = node_native
    ok(f"native .node modules: {len(node_native)} {node_native[:10]}")

def symlink_scan(root: Path):
    broken = []
    total = 0
    for r, dirs, files in os.walk(root):
        for name in dirs + files:
            p = Path(r) / name
            if not p.is_symlink():
                continue
            total += 1
            target = os.readlink(p)
            if target.startswith("/"):
                resolved = Path(os.path.normpath(root / target.lstrip("/")))
            else:
                resolved = Path(os.path.normpath(p.parent / target))
            # chase guest-absolute links in the chain
            seen = 0
            cur = resolved
            while cur.is_symlink() and seen < 20:
                t = os.readlink(cur)
                cur = Path(os.path.normpath(
                    (root / t.lstrip("/")) if t.startswith("/")
                    else (cur.parent / t)))
                seen += 1
            if not cur.exists():
                broken.append((str(p.relative_to(root)), target))
    results["symlink_total"] = total
    results["broken_symlinks"] = broken[:50]
    results["broken_symlink_count"] = len(broken)
    if broken:
        warn(f"broken symlinks (guest-resolved): {len(broken)}/{total}, "
             f"e.g. {broken[:10]}")
    else:
        ok(f"all {total} symlinks resolve inside rootfs")

def main():
    if not TAR.exists():
        fail(f"archive not found: {TAR}")
        print(json.dumps(results, indent=2))
        return 1
    results["compressed_bytes"] = TAR.stat().st_size
    ok(f"archive {TAR.name}: {human(TAR.stat().st_size)}")
    # gzip integrity
    r = subprocess.run(["gzip", "-t", str(TAR)], capture_output=True, text=True)
    if r.returncode != 0:
        fail(f"gzip -t failed: {r.stderr[-500:]}")
    else:
        ok("gzip -t passed")
    # tar listing stats: long link names / entry types
    listing = subprocess.run(["tar", "-tvzf", str(TAR)],
                             capture_output=True, text=True)
    if listing.returncode != 0:
        fail(f"tar listing failed: {listing.stderr[-500:]}")
    entries = listing.stdout.splitlines()
    results["tar_entries"] = len(entries)
    ok(f"tar entries: {len(entries)}")
    long_links = []
    for line in entries:
        if " -> " in line:
            target = line.split(" -> ", 1)[1]
            if len(target) >= 100:
                long_links.append(line)
    if long_links:
        fail(f"symlink targets >=100 chars (app truncates): {long_links[:5]}")
    else:
        ok("no symlink target >=100 chars")
    # 1) GNU tar extract
    gnu_dir = WORK / "verify-gnu"
    if gnu_dir.exists():
        shutil.rmtree(gnu_dir)
    gnu_dir.mkdir(parents=True)
    r = subprocess.run(["tar", "-xzf", str(TAR), "-C", str(gnu_dir),
                        "--numeric-owner"], capture_output=True, text=True)
    if r.returncode != 0:
        fail(f"GNU tar extract failed: {r.stderr[-1000:]}")
    else:
        ok("GNU tar extract clean")
        results["gnu_extract"] = check_rootfs(gnu_dir, "gnu")
        elf_checks(gnu_dir)
        symlink_scan(gnu_dir)
    # 2) Android extractor simulation
    sim_dir = WORK / "verify-android-sim"
    if sim_dir.exists():
        shutil.rmtree(sim_dir)
    count, stats = android_extract(TAR, sim_dir)
    results["android_sim"] = {"count": count, **stats}
    ok(f"android-sim extracted count={count} stats={stats}")
    if stats["long_link_targets"]:
        fail(f"android-sim long link targets: {stats['long_link_targets'][:5]}")
    if stats["skipped_types"]:
        warn(f"android-sim skipped entry types: {stats['skipped_types']}")
    results["android_sim_extract"] = check_rootfs(sim_dir, "android-sim")
    print()
    print(f"FAILURES: {len(results['failures'])}  WARNINGS: {len(results['warnings'])}")
    (HERE / "verify-results.json").write_text(json.dumps(results, indent=2) + "\n")
    return 1 if results["failures"] else 0

if __name__ == "__main__":
    sys.exit(main())
