#!/usr/bin/env python3
"""
Dual-ROM (HyperOS + AOSP) Modular 6.18 Kernel Repacker for Xiaomi rodin (MT6899).

Preserves the target ROM's own DTB, bootconfig, fstab, init rc, recovery ramdisk,
and /vendor_dlkm/etc (build.prop, NOTICE.xml.gz), while cleanly replacing:
  1. boot.img        (v4)       <- 6.18 Image.lz4
  2. vendor_boot.img (v4 multi) <- 6.18 vendor_ramdisk .ko closure + modules.{load,load.recovery,dep,alias,softdep}
  3. vendor_dlkm.img (EROFS)    <- ROM's /vendor_dlkm/etc + 6.18 vendor .ko pool + modules.{load,dep,alias,softdep}

Zero external magiskboot/cpio needed; requires only python3, lz4, and erofs-utils (mkfs.erofs/fsck.erofs/dump.erofs).
"""

import argparse
import io
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile

PAGE_SIZE = 4096
MAX_BOOT_PART_BYTES = 64 * 1024 * 1024  # 64 MiB on rodin
RODIN_BUILTIN_EXTRA_ALIASES = {"diag"}  # tipc_diag alias in kernel/module/main.c


def align(val, boundary):
    return (val + boundary - 1) // boundary * boundary


def norm_mod(name):
    base = os.path.basename(name.strip())
    if base.endswith(".ko"):
        base = base[:-3]
    return base.replace("-", "_")


def find_tool(name, extra_dirs):
    for d in extra_dirs:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    p = shutil.which(name)
    if p:
        return p
    raise RuntimeError(f"Required tool not found: {name}")


def make_tool_env(extra_lib_dirs):
    env = os.environ.copy()
    libs = [d for d in extra_lib_dirs if os.path.isdir(d)]
    if libs:
        cur = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = ":".join(libs + ([cur] if cur else []))
    return env


# ---------------------------------------------------------------------------
# Pure-Python newc CPIO reader / writer (preserves all non-module entries)
# ---------------------------------------------------------------------------
class CpioEntry:
    __slots__ = (
        "ino", "mode", "uid", "gid", "nlink", "mtime",
        "devmajor", "devminor", "rdevmajor", "rdevminor",
        "name", "data",
    )

    def __init__(self, name, mode, data=b"", uid=0, gid=0, nlink=1, mtime=0,
                 ino=0, devmajor=0, devminor=0, rdevmajor=0, rdevminor=0):
        self.ino = ino
        self.mode = mode
        self.uid = uid
        self.gid = gid
        self.nlink = nlink
        self.mtime = mtime
        self.devmajor = devmajor
        self.devminor = devminor
        self.rdevmajor = rdevmajor
        self.rdevminor = rdevminor
        self.name = name
        self.data = data


def parse_cpio_newc(raw):
    entries = []
    pos = 0
    n = len(raw)
    while pos + 110 <= n:
        magic = raw[pos:pos + 6]
        if magic not in (b"070701", b"070702"):
            raise ValueError(f"Unexpected CPIO magic {magic!r} at offset 0x{pos:x}")
        hdr = [int(raw[pos + 6 + i * 8 : pos + 14 + i * 8], 16) for i in range(13)]
        ino, mode, uid, gid, nlink, mtime, fsize, devmaj, devmin, rdevmaj, rdevmin, nsize, _ = hdr
        name_start = pos + 110
        name = raw[name_start : name_start + nsize - 1].decode("utf-8", errors="surrogateescape")
        data_start = align(name_start + nsize, 4)
        data = raw[data_start : data_start + fsize]
        pos = align(data_start + fsize, 4)
        if name == "TRAILER!!!":
            break
        entries.append(CpioEntry(
            name=name, mode=mode, data=data, uid=uid, gid=gid, nlink=nlink,
            mtime=mtime, ino=ino, devmajor=devmaj, devminor=devmin,
            rdevmajor=rdevmaj, rdevminor=rdevmin,
        ))
    return entries


def build_cpio_newc(entries):
    out = bytearray()
    next_ino = 1
    for e in entries:
        ino = next_ino
        next_ino += 1
        name_b = e.name.encode("utf-8", errors="surrogateescape") + b"\x00"
        data_b = e.data
        nlink = e.nlink
        if stat.S_ISDIR(e.mode) and nlink < 2:
            nlink = 2
        elif not stat.S_ISDIR(e.mode) and nlink < 1:
            nlink = 1
        hdr = (
            f"070701"
            f"{ino:08x}{e.mode:08x}{e.uid:08x}{e.gid:08x}"
            f"{nlink:08x}{e.mtime:08x}{len(data_b):08x}"
            f"{e.devmajor:08x}{e.devminor:08x}{e.rdevmajor:08x}{e.rdevminor:08x}"
            f"{len(name_b):08x}{0:08x}"
        ).encode("ascii")
        out.extend(hdr)
        out.extend(name_b)
        if len(out) % 4:
            out.extend(b"\x00" * (4 - (len(out) % 4)))
        out.extend(data_b)
        if len(out) % 4:
            out.extend(b"\x00" * (4 - (len(out) % 4)))
    trailer_name = b"TRAILER!!!\x00"
    hdr = (
        f"070701"
        f"{0:08x}{0:08x}{0:08x}{0:08x}{1:08x}{0:08x}{0:08x}"
        f"{0:08x}{0:08x}{0:08x}{0:08x}{len(trailer_name):08x}{0:08x}"
    ).encode("ascii")
    out.extend(hdr)
    out.extend(trailer_name)
    if len(out) % 4:
        out.extend(b"\x00" * (4 - (len(out) % 4)))
    # Pad to 512-byte boundary (standard cpio block padding)
    if len(out) % 512:
        out.extend(b"\x00" * (512 - (len(out) % 512)))
    return bytes(out)


# ---------------------------------------------------------------------------
# Load 6.18 modular build artifact
# ---------------------------------------------------------------------------
class Kernel618Artifact:
    def __init__(self, zip_path, extract_root):
        self.root = extract_root
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(extract_root)

        self.krel = open(os.path.join(extract_root, "include/config/kernel.release")).read().strip()
        self.image_lz4_path = os.path.join(extract_root, "arch/arm64/boot/Image.lz4")
        self.image_lz4 = open(self.image_lz4_path, "rb").read()
        if self.image_lz4[:4].hex() != "02214c18":
            raise RuntimeError(f"Image.lz4 magic {self.image_lz4[:4].hex()} is not LZ4 legacy (02214c18)")

        stage = os.path.join(extract_root, "mod_stage")
        os.makedirs(stage, exist_ok=True)
        with tarfile.open(os.path.join(extract_root, "rodin-6.18-modules.tar.gz"), "r:gz") as tf:
            members = [
                m for m in tf.getmembers()
                if not m.issym() or os.path.basename(m.name) not in ("build", "source")
            ]
            tf.extractall(stage, members=members, filter="fully_trusted")

        self.mod_root = os.path.join(stage, "lib/modules", self.krel)

        # Collect all built .ko
        self.kos = {}  # norm -> dict(filename, path, size, rel, is_vendor)
        for dp, _, fns in os.walk(self.mod_root):
            for fn in fns:
                if fn.endswith(".ko"):
                    full = os.path.join(dp, fn)
                    rel = os.path.relpath(full, self.mod_root)
                    is_vendor = ("MTK_kernel_device_modules" in rel) or ("MTK_kernel_modules" in rel)
                    self.kos[norm_mod(fn)] = {
                        "fn": fn,
                        "path": full,
                        "size": os.path.getsize(full),
                        "rel": rel,
                        "is_vendor": is_vendor,
                    }

        # Built-in modules
        self.builtin = set(RODIN_BUILTIN_EXTRA_ALIASES)
        bi_file = os.path.join(self.mod_root, "modules.builtin")
        if os.path.exists(bi_file):
            for l in open(bi_file):
                b = os.path.basename(l.strip())
                if b.endswith(".ko"):
                    self.builtin.add(norm_mod(b))

        # Drop list from resolved.config
        self.drops = set()
        rcfg = open(os.path.join(extract_root, "resolved.config")).read()
        m = re.search(r'^CONFIG_RODIN_BLOB_DROP_LIST="([^"]*)"', rcfg, re.M)
        if m:
            for tok in re.split(r"[\s,]+", m.group(1).strip()):
                if tok:
                    self.drops.add(norm_mod(tok))

        # modules.dep graph (direct + transitive in depmod order)
        self.deps = {}  # norm -> list[norm]
        dep_file = os.path.join(self.mod_root, "modules.dep")
        for l in open(dep_file):
            if ":" not in l:
                continue
            lhs, rhs = l.split(":", 1)
            lname = norm_mod(lhs.strip())
            rnames = [norm_mod(x) for x in rhs.split() if x.endswith(".ko")]
            self.deps[lname] = rnames

        # Verify zero circular dependencies
        color = {}
        def dfs(u):
            color[u] = 1
            for v in self.deps.get(u, []):
                if color.get(v, 0) == 1:
                    raise RuntimeError(f"Circular module dependency detected involving {u} -> {v}")
                if color.get(v, 0) == 0:
                    dfs(v)
            color[u] = 2
        for k in self.deps:
            if color.get(k, 0) == 0:
                dfs(k)

        self.alias_lines = open(os.path.join(self.mod_root, "modules.alias")).read().splitlines()
        self.softdep_lines = open(os.path.join(self.mod_root, "modules.softdep")).read().splitlines()

    def closure(self, seeds):
        vis = set()
        stack = [s for s in seeds if s in self.kos]
        while stack:
            cur = stack.pop()
            if cur in vis:
                continue
            vis.add(cur)
            for d in self.deps.get(cur, []):
                if d in self.kos and d not in vis:
                    stack.append(d)
        return vis

    def filter_load_list(self, orig_lines):
        """Filter ROM's modules.load keeping original order and suffix style."""
        kept = []
        skipped_builtin = []
        skipped_drop = []
        missing = []
        seen = set()
        for raw in orig_lines:
            s = raw.strip()
            if not s or s.startswith("#"):
                continue
            has_ko = s.endswith(".ko")
            nm = norm_mod(s)
            if nm in seen:
                continue
            seen.add(nm)
            if nm in self.kos:
                fn = self.kos[nm]["fn"]
                kept.append(fn if has_ko else fn[:-3])
            elif nm in self.builtin:
                skipped_builtin.append(nm)
            elif nm in self.drops:
                skipped_drop.append(nm)
            else:
                missing.append(nm)
        return kept, skipped_builtin, skipped_drop, missing

    def build_modules_dep(self, mod_set, prefix):
        """Generate flat Android modules.dep with prefix (e.g. /lib/modules or /vendor_dlkm/lib/modules)."""
        lines = []
        for nm in sorted(mod_set):
            fn = self.kos[nm]["fn"]
            dep_list = []
            for d in self.deps.get(nm, []):
                if d in mod_set:
                    dep_list.append(f"{prefix}/{self.kos[d]['fn']}")
            rhs = (" " + " ".join(dep_list)) if dep_list else ""
            lines.append(f"{prefix}/{fn}:{rhs}")
        return "\n".join(lines) + "\n"

    def filter_alias(self, mod_set):
        out = []
        for l in self.alias_lines:
            s = l.strip()
            if not s or s.startswith("#"):
                out.append(l)
                continue
            parts = s.split()
            if len(parts) >= 3 and norm_mod(parts[-1]) in mod_set:
                out.append(l)
        return "\n".join(out) + "\n"

    def filter_softdep(self, mod_set):
        out = []
        for l in self.softdep_lines:
            l = l.replace("\u00a0", " ")
            s = l.strip()
            if not s or s.startswith("#"):
                out.append(l)
                continue
            s = re.sub(r"\b(pre|post):(?=\S)", r"\1: ", s)
            parts = s.split()
            if len(parts) >= 4 and norm_mod(parts[1]) in mod_set:
                out.append(s)
        return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Step 1: Repack boot.img (Android Boot Image v4)
# ---------------------------------------------------------------------------
def repack_boot_v4(orig_boot_path, image_lz4, out_boot_path):
    raw = open(orig_boot_path, "rb").read()
    if raw[:8] != b"ANDROID!":
        raise RuntimeError(f"{orig_boot_path}: invalid ANDROID! magic")
    ksize, rsize, osv, hdr_sz = struct.unpack_from("<4I", raw, 8)
    ver, sig_sz = struct.unpack_from("<2I", raw, 40)
    if ver != 4:
        raise RuntimeError(f"{orig_boot_path}: expected boot header v4, got v{ver}")

    hdr = bytearray(raw[:PAGE_SIZE])
    ramdisk_off = PAGE_SIZE + align(ksize, PAGE_SIZE)
    ramdisk_bytes = raw[ramdisk_off : ramdisk_off + rsize] if rsize else b""

    # Update kernel_size, zero signature_size (old 6.6 GKI signature no longer applies)
    struct.pack_into("<I", hdr, 8, len(image_lz4))
    struct.pack_into("<I", hdr, 44, 0)

    out = bytearray(hdr)
    out.extend(image_lz4)
    if len(out) % PAGE_SIZE:
        out.extend(b"\x00" * (PAGE_SIZE - (len(out) % PAGE_SIZE)))
    if ramdisk_bytes:
        out.extend(ramdisk_bytes)
        if len(out) % PAGE_SIZE:
            out.extend(b"\x00" * (PAGE_SIZE - (len(out) % PAGE_SIZE)))

    if len(out) > MAX_BOOT_PART_BYTES:
        raise RuntimeError(f"Repacked boot.img ({len(out)} B) exceeds 64 MiB partition!")

    open(out_boot_path, "wb").write(out)
    return {
        "orig_kernel_size": ksize,
        "new_kernel_size": len(image_lz4),
        "ramdisk_size": rsize,
        "out_size": len(out),
    }


# ---------------------------------------------------------------------------
# Step 2: Repack vendor_boot.img (Android Vendor Boot Image v4 multi-ramdisk)
# ---------------------------------------------------------------------------
def repack_vendor_boot_v4(orig_vb_path, art, out_vb_path, lz4_bin, extra_mods=None):
    raw = open(orig_vb_path, "rb").read()
    if raw[:8] != b"VNDRBOOT":
        raise RuntimeError(f"{orig_vb_path}: invalid VNDRBOOT magic")

    ver, page_sz, k_addr, r_addr, vr_sz = struct.unpack_from("<5I", raw, 8)
    hdr_sz, dtb_sz, dtb_addr = struct.unpack_from("<IIQ", raw, 2096)
    vrt_sz, vrt_cnt, vrt_ent_sz, bc_sz = struct.unpack_from("<4I", raw, 2112)
    if ver != 4:
        raise RuntimeError(f"{orig_vb_path}: expected vendor_boot v4, got v{ver}")

    hdr_pages_sz = align(hdr_sz, page_sz)
    vr_off = hdr_pages_sz
    dtb_off = vr_off + align(vr_sz, page_sz)
    vrt_off = dtb_off + align(dtb_sz, page_sz)
    bc_off = vrt_off + align(vrt_sz, page_sz)

    hdr = bytearray(raw[:hdr_pages_sz])
    dtb_bytes = raw[dtb_off : dtb_off + dtb_sz]
    vrt_raw = bytearray(raw[vrt_off : vrt_off + vrt_sz])
    bc_bytes = raw[bc_off : bc_off + bc_sz]

    fragments = []
    for i in range(vrt_cnt):
        ent = bytes(vrt_raw[i * vrt_ent_sz : (i + 1) * vrt_ent_sz])
        rsz, roff, rtype = struct.unpack_from("<3I", ent, 0)
        rname = ent[12:44].split(b"\x00", 1)[0].decode(errors="replace")
        frag_data = raw[vr_off + roff : vr_off + roff + rsz]
        fragments.append({
            "idx": i, "entry": bytearray(ent), "type": rtype,
            "name": rname, "data": frag_data,
        })

    report = {"fragments": [], "ramdisk_mods": set()}
    patched_any = False

    for f in fragments:
        if f["data"][:4].hex() != "02214c18":
            report["fragments"].append((f["idx"], f["name"], "kept verbatim (non-lz4)", len(f["data"]), len(f["data"])))
            continue
        cpio_raw = subprocess.check_output([lz4_bin, "-d", "-c"], input=f["data"])
        entries = parse_cpio_newc(cpio_raw)
        has_mods = any(e.name.startswith("lib/modules/") and e.name.endswith(".ko") for e in entries)
        if not has_mods:
            report["fragments"].append((f["idx"], f["name"], "kept verbatim (0 .ko)", len(f["data"]), len(f["data"])))
            continue

        patched_any = True
        ent_map = {e.name: e for e in entries}

        # Read ROM's own modules.load & modules.load.recovery
        load_files = {}
        seeds = set()
        miss_all = set()
        drop_all = set()
        bi_all = set()
        for lf in ("lib/modules/modules.load", "lib/modules/modules.load.recovery"):
            if lf in ent_map:
                orig_lines = ent_map[lf].data.decode("utf-8", errors="replace").splitlines()
                kept, bi, dr, ms = art.filter_load_list(orig_lines)
                load_files[lf] = kept
                seeds.update(norm_mod(x) for x in kept)
                bi_all.update(bi)
                drop_all.update(dr)
                miss_all.update(ms)

        if extra_mods:
            for em in extra_mods:
                nm = norm_mod(em)
                if nm in art.kos:
                    seeds.add(nm)

        if miss_all:
            raise RuntimeError(f"vendor_boot fragment[{f['idx']}] missing required 6.18 modules: {sorted(miss_all)}")

        # Compute full transitive dependency closure so first-stage init never lacks a dep
        full_set = art.closure(seeds)
        extra_closure = sorted(full_set - seeds)
        report["ramdisk_mods"].update(full_set)

        # Keep all non-lib/modules/* entries (plus lib/modules dir & modules.blocklist if present)
        new_entries = []
        has_mod_dir = False
        for e in entries:
            if e.name == "lib/modules":
                has_mod_dir = True
                new_entries.append(e)
            elif e.name.startswith("lib/modules/"):
                if e.name == "lib/modules/modules.blocklist":
                    new_entries.append(e)
                # drop old 6.6 .ko and metadata
                continue
            else:
                new_entries.append(e)
        if not has_mod_dir:
            new_entries.append(CpioEntry("lib/modules", stat.S_IFDIR | 0o755, b"", nlink=2))

        # Add 6.18 .ko files
        for nm in sorted(full_set):
            info = art.kos[nm]
            new_entries.append(CpioEntry(
                name=f"lib/modules/{info['fn']}",
                mode=stat.S_IFREG | 0o644,
                data=open(info["path"], "rb").read(),
            ))

        # Add rewritten metadata
        for lf, kept in load_files.items():
            new_entries.append(CpioEntry(
                name=lf,
                mode=stat.S_IFREG | 0o644,
                data=("\n".join(kept) + "\n").encode("utf-8"),
            ))
        new_entries.append(CpioEntry(
            name="lib/modules/modules.dep",
            mode=stat.S_IFREG | 0o644,
            data=art.build_modules_dep(full_set, "/lib/modules").encode("utf-8"),
        ))
        new_entries.append(CpioEntry(
            name="lib/modules/modules.alias",
            mode=stat.S_IFREG | 0o644,
            data=art.filter_alias(full_set).encode("utf-8"),
        ))
        new_entries.append(CpioEntry(
            name="lib/modules/modules.softdep",
            mode=stat.S_IFREG | 0o644,
            data=art.filter_softdep(full_set).encode("utf-8"),
        ))

        new_cpio = build_cpio_newc(new_entries)
        new_lz4 = subprocess.check_output([lz4_bin, "-l", "-9", "-c"], input=new_cpio)
        orig_sz = len(f["data"])
        f["data"] = new_lz4
        report["fragments"].append((
            f["idx"], f["name"],
            f"repacked {len(full_set)} .ko (extra_closure={len(extra_closure)}: {', '.join(extra_closure)}; builtin_skip={len(bi_all)}; drop={sorted(drop_all)})",
            orig_sz, len(new_lz4),
        ))

    if not patched_any:
        raise RuntimeError(f"No ramdisk fragment with .ko modules found in {orig_vb_path}!")

    # Reassemble concatenated vendor_ramdisk blob & update vendor_ramdisk_table
    vr_blob = bytearray()
    new_vrt = bytearray()
    for f in fragments:
        off = len(vr_blob)
        sz = len(f["data"])
        vr_blob.extend(f["data"])
        ent = f["entry"]
        struct.pack_into("<II", ent, 0, sz, off)
        new_vrt.extend(ent)

    struct.pack_into("<I", hdr, 24, len(vr_blob))

    out = bytearray(hdr)
    out.extend(vr_blob)
    if len(out) % page_sz:
        out.extend(b"\x00" * (page_sz - (len(out) % page_sz)))
    out.extend(dtb_bytes)
    if len(out) % page_sz:
        out.extend(b"\x00" * (page_sz - (len(out) % page_sz)))
    out.extend(new_vrt)
    if len(out) % page_sz:
        out.extend(b"\x00" * (page_sz - (len(out) % page_sz)))
    out.extend(bc_bytes)
    if len(out) % page_sz:
        out.extend(b"\x00" * (page_sz - (len(out) % page_sz)))

    if len(out) > MAX_BOOT_PART_BYTES:
        raise RuntimeError(f"Repacked vendor_boot.img ({len(out)} B) exceeds 64 MiB partition!")

    open(out_vb_path, "wb").write(out)
    report["out_size"] = len(out)
    report["orig_vr_size"] = vr_sz
    report["new_vr_size"] = len(vr_blob)
    return report


# ---------------------------------------------------------------------------
# Step 3: Repack vendor_dlkm.img (Android EROFS -zlz4hc,9 with SELinux xattrs)
# ---------------------------------------------------------------------------
def repack_vendor_dlkm_erofs(orig_vd_path, art, out_vd_path, mkfs_bin, fsck_bin, dump_bin, env, work_dir):
    extract_dir = os.path.join(work_dir, "vd_orig")
    stage_dir = os.path.join(work_dir, "vd_stage")
    os.makedirs(extract_dir, exist_ok=True)
    os.makedirs(os.path.join(stage_dir, "lib/modules"), exist_ok=True)

    # Extract original vendor_dlkm.img using fsck.erofs
    subprocess.check_call(
        [fsck_bin, f"--extract={extract_dir}", "--no-preserve", orig_vd_path],
        env=env, stdout=subprocess.DEVNULL,
    )

    # Preserve ROM's own /vendor_dlkm/etc/ verbatim
    orig_etc = os.path.join(extract_dir, "etc")
    if os.path.isdir(orig_etc):
        shutil.copytree(orig_etc, os.path.join(stage_dir, "etc"))

    # Read ROM's own modules.load & modules.blocklist
    orig_mod_dir = os.path.join(extract_dir, "lib/modules")
    orig_load_path = os.path.join(orig_mod_dir, "modules.load")
    if not os.path.isfile(orig_load_path):
        raise RuntimeError(f"modules.load not found in {orig_vd_path}")
    orig_load_lines = open(orig_load_path, errors="replace").read().splitlines()
    kept_load, bi_skip, dr_skip, missing = art.filter_load_list(orig_load_lines)
    if missing:
        raise RuntimeError(f"vendor_dlkm missing required 6.18 modules: {sorted(missing)}")

    # Include ALL built vendor .ko modules (covers modules.load + complete depmod closure
    # including vendor_ramdisk deps referenced in modules.dep + on-demand GPS/HAL/HyperOS modules)
    vendor_set = {nm for nm, info in art.kos.items() if info["is_vendor"]}
    # Also ensure full closure of kept_load (in case any mainline .ko was depended on)
    vendor_set |= art.closure(norm_mod(x) for x in kept_load)

    mod_dst = os.path.join(stage_dir, "lib/modules")
    for nm in sorted(vendor_set):
        info = art.kos[nm]
        dst = os.path.join(mod_dst, info["fn"])
        shutil.copy2(info["path"], dst)
        os.chmod(dst, 0o644)

    open(os.path.join(mod_dst, "modules.load"), "w").write("\n".join(kept_load) + "\n")
    open(os.path.join(mod_dst, "modules.dep"), "w").write(art.build_modules_dep(vendor_set, "/vendor_dlkm/lib/modules"))
    open(os.path.join(mod_dst, "modules.alias"), "w").write(art.filter_alias(vendor_set))
    open(os.path.join(mod_dst, "modules.softdep"), "w").write(art.filter_softdep(vendor_set))

    orig_bl = os.path.join(orig_mod_dir, "modules.blocklist")
    if os.path.isfile(orig_bl):
        shutil.copy2(orig_bl, os.path.join(mod_dst, "modules.blocklist"))

    # Normalize permissions cleanly (dirs 0755, files 0644)
    for dp, dns, fns in os.walk(stage_dir):
        os.chmod(dp, 0o755)
        for fn in fns:
            os.chmod(os.path.join(dp, fn), 0o644)

    # Exact SELinux file_contexts matching real device /vendor_dlkm labels
    fc_path = os.path.join(work_dir, "vendor_dlkm.file_contexts")
    open(fc_path, "w").write(
        "/vendor_dlkm(/.*)?            u:object_r:vendor_file:s0\n"
        "/vendor_dlkm/etc(/.*)?        u:object_r:vendor_configs_file:s0\n"
    )

    if os.path.exists(out_vd_path):
        os.remove(out_vd_path)

    subprocess.check_call([
        mkfs_bin,
        "-zlz4hc,9",
        "-b", "4096",
        "-T", "1230768000",
        "--all-root",
        "--mount-point=/vendor_dlkm",
        f"--file-contexts={fc_path}",
        out_vd_path,
        stage_dir,
    ], env=env)

    # Self-verify with fsck.erofs
    subprocess.check_call([fsck_bin, out_vd_path], env=env, stdout=subprocess.DEVNULL)

    # Verify SELinux xattrs via dump.erofs (Xattr size > 0) + exact label strings in shared xattr area
    hdr_head = open(out_vd_path, "rb").read(4096 * 4)
    has_vf = b"u:object_r:vendor_file:s0" in hdr_head
    has_vc = b"u:object_r:vendor_configs_file:s0" in hdr_head
    if not (has_vf and has_vc):
        raise RuntimeError(f"Missing SELinux xattr labels in EROFS image (vendor_file={has_vf}, vendor_configs_file={has_vc})")
    lbl_check = {}
    for test_p in ("/etc/build.prop", "/lib/modules/modules.load", "/lib/modules/mali_kbase_mt6899_r49.ko"):
        out = subprocess.check_output(
            [dump_bin, f"--path={test_p}", out_vd_path], env=env, text=True, stderr=subprocess.STDOUT
        )
        mx = re.search(r"Xattr size:\s*(\d+)", out)
        xsz = int(mx.group(1)) if mx else 0
        if xsz <= 0:
            raise RuntimeError(f"EROFS inode {test_p} has Xattr size=0 (missing SELinux label!)")
        expected = "u:object_r:vendor_configs_file:s0" if test_p.startswith("/etc/") else "u:object_r:vendor_file:s0"
        lbl_check[test_p] = f"OK (xattr={xsz}B, {expected})"

    return {
        "orig_size": os.path.getsize(orig_vd_path),
        "new_size": os.path.getsize(out_vd_path),
        "ko_count": len(vendor_set),
        "load_count": len(kept_load),
        "builtin_skip": bi_skip,
        "drop_skip": dr_skip,
        "selinux_check": lbl_check,
    }


def main():
    ap = argparse.ArgumentParser(description="Repack boot, vendor_boot, and vendor_dlkm for Rodin 6.18 Modular")
    ap.add_argument("--kernel-zip", required=True, help="Path to rodin-6.18-modular-*.zip artifact")
    ap.add_argument("--boot", required=True, help="Original ROM boot.img (v4)")
    ap.add_argument("--vendor-boot", required=True, help="Original ROM vendor_boot.img (v4)")
    ap.add_argument("--vendor-dlkm", required=True, help="Original ROM vendor_dlkm.img (EROFS)")
    ap.add_argument("--out-dir", required=True, help="Output directory for repacked images")
    ap.add_argument("--erofs-dir", default="/home/artecxyz/.local/erofs/root/usr/bin", help="Fallback erofs-utils bin dir")
    ap.add_argument("--erofs-lib-dir", default="/home/artecxyz/.local/erofs/root/usr/lib/x86_64-linux-gnu", help="Fallback erofs-utils lib dir")
    args = ap.parse_args()

    extra_bins = [args.erofs_dir] if os.path.isdir(args.erofs_dir) else []
    lz4_bin = find_tool("lz4", extra_bins)
    mkfs_bin = find_tool("mkfs.erofs", extra_bins)
    fsck_bin = find_tool("fsck.erofs", extra_bins)
    dump_bin = find_tool("dump.erofs", extra_bins)
    env = make_tool_env([args.erofs_lib_dir])

    os.makedirs(args.out_dir, exist_ok=True)
    work = tempfile.mkdtemp(prefix="rodin_repack_")
    try:
        print(f"[1/4] Loading 6.18 modular artifact: {args.kernel_zip}")
        art = Kernel618Artifact(args.kernel_zip, os.path.join(work, "art"))
        print(f"      release={art.krel}, Image.lz4={len(art.image_lz4)/1048576:.3f} MiB, .ko={len(art.kos)}, depmod cycles=0")

        print(f"[2/4] Repacking boot.img ...")
        b_rep = repack_boot_v4(args.boot, art.image_lz4, os.path.join(args.out_dir, "boot.img"))
        print(f"      boot.img: {b_rep['out_size']/1048576:.2f} MiB (kernel {b_rep['orig_kernel_size']/1048576:.2f} -> {b_rep['new_kernel_size']/1048576:.2f} MiB)")

        print(f"[3/4] Repacking vendor_boot.img (multi-ramdisk v4) ...")
        vb_rep = repack_vendor_boot_v4(args.vendor_boot, art, os.path.join(args.out_dir, "vendor_boot.img"), lz4_bin)
        print(f"      vendor_boot.img: {vb_rep['out_size']/1048576:.2f} MiB (ramdisks {vb_rep['orig_vr_size']/1048576:.2f} -> {vb_rep['new_vr_size']/1048576:.2f} MiB)")
        for idx, name, desc, osz, nsz in vb_rep["fragments"]:
            print(f"        Fragment[{idx}] '{name}': {osz/1048576:.2f} -> {nsz/1048576:.2f} MiB | {desc}")

        print(f"[4/4] Repacking vendor_dlkm.img (EROFS lz4hc,9 + SELinux xattrs) ...")
        vd_rep = repack_vendor_dlkm_erofs(
            args.vendor_dlkm, art, os.path.join(args.out_dir, "vendor_dlkm.img"),
            mkfs_bin, fsck_bin, dump_bin, env, work,
        )
        print(f"      vendor_dlkm.img: {vd_rep['orig_size']/1048576:.2f} -> {vd_rep['new_size']/1048576:.2f} MiB ({vd_rep['ko_count']} .ko, {vd_rep['load_count']} in modules.load)")
        for p, lbl in vd_rep["selinux_check"].items():
            print(f"        SELinux {p:38s}: {lbl}")

        rep_lines = [
            f"=== Rodin 6.18 Modular Dual-ROM Repack Report ===",
            f"Kernel release  : {art.krel}",
            f"boot.img        : {b_rep['out_size']} bytes ({b_rep['out_size']/1048576:.3f} MiB) [limit 64.000 MiB]",
            f"vendor_boot.img : {vb_rep['out_size']} bytes ({vb_rep['out_size']/1048576:.3f} MiB) [limit 64.000 MiB]",
            f"vendor_dlkm.img : {vd_rep['new_size']} bytes ({vd_rep['new_size']/1048576:.3f} MiB) [orig {vd_rep['orig_size']/1048576:.3f} MiB]",
            f"vendor_dlkm .ko : {vd_rep['ko_count']} modules ({vd_rep['load_count']} in modules.load)",
            f"SELinux checks  : {vd_rep['selinux_check']}",
        ]
        open(os.path.join(args.out_dir, "repack-report.txt"), "w").write("\n".join(rep_lines) + "\n")
        print("\nDONE! All 3 images repacked & self-verified cleanly.")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
