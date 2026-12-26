#!/usr/bin/env python3
"""
Generate a ready-to-use AOSP prebuilt kernel repository for Xiaomi rodin (MT6899)
Linux 6.18 LTS, drop-in compatible with android_device_xiaomi_rodin-kernel
(Image.lz4, dtb/mt6899.dtb, dtbo.img, kernel-uapi-headers.tar.gz, modules/*.ko,
4 filtered modules.load.* files, build-info.txt, and README.md).
"""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile

RODIN_BUILTIN_EXTRA_ALIASES = {"diag"}  # tipc_diag alias in kernel/module/main.c

REX_BASE_URL = "https://raw.githubusercontent.com/rexprjkt/android_device_xiaomi_rodin-kernel/17.0"

REX_STATIC_ASSETS = {
    "dtb/mt6899.dtb": f"{REX_BASE_URL}/dtb/mt6899.dtb",
    "dtbo.img": f"{REX_BASE_URL}/dtbo.img",
    "kernel-uapi-headers.tar.gz": f"{REX_BASE_URL}/kernel-uapi-headers.tar.gz",
}

REX_LOAD_LISTS = [
    "modules.load.vendor_ramdisk",
    "modules.load.recovery",
    "modules.load.vendor",
    "modules.load.system",
]


def norm_mod(name: str) -> str:
    base = os.path.basename(name.strip())
    if base.endswith(".ko"):
        base = base[:-3]
    return base.replace("-", "_")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def fetch_cached(url: str, dest: str) -> str:
    if os.path.isfile(dest) and os.path.getsize(dest) > 0:
        return dest
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    req = urllib.request.Request(url, headers={"User-Agent": "rodin-prebuilt-builder"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as wf:
        shutil.copyfileobj(r, wf)
    os.replace(tmp, dest)
    return dest


def load_inputs(args, work_dir: str):
    if args.artifacts_zip:
        art_dir = os.path.join(work_dir, "art")
        with zipfile.ZipFile(args.artifacts_zip) as zf:
            zf.extractall(art_dir)
        krel = open(os.path.join(art_dir, "include/config/kernel.release")).read().strip()
        image_lz4 = os.path.join(art_dir, "arch/arm64/boot/Image.lz4")
        resolved_cfg = os.path.join(art_dir, "resolved.config")
        mod_tar = os.path.join(art_dir, "rodin-6.18-modules.tar.gz")
        mod_stage = os.path.join(work_dir, "mod_stage")
        os.makedirs(mod_stage, exist_ok=True)
        with tarfile.open(mod_tar, "r:gz") as tf:
            members = [
                m for m in tf.getmembers()
                if not m.issym() or os.path.basename(m.name) not in ("build", "source")
            ]
            tf.extractall(mod_stage, members=members, filter="fully_trusted")
        mod_root = os.path.join(mod_stage, "lib/modules", krel)
    else:
        krel = open(args.kernel_release).read().strip()
        image_lz4 = args.image_lz4
        resolved_cfg = args.resolved_config
        mod_root = os.path.join(args.mod_stage, "lib/modules", krel)

    # Validate Image.lz4 legacy magic (02214c18 required by MT6899 LK)
    with open(image_lz4, "rb") as f:
        magic = f.read(4).hex()
    if magic != "02214c18":
        raise RuntimeError(f"Image.lz4 magic {magic} is not LZ4 legacy (02214c18)")

    # Collect stripped .ko modules
    kos = {}
    for dp, _, fns in os.walk(mod_root):
        for fn in fns:
            if fn.endswith(".ko"):
                full = os.path.join(dp, fn)
                rel = os.path.relpath(full, mod_root)
                is_vendor = ("MTK_kernel_device_modules" in rel) or ("MTK_kernel_modules" in rel)
                nm = norm_mod(fn)
                if nm in kos:
                    raise RuntimeError(f"Duplicate module name {nm}: {kos[nm]['rel']} vs {rel}")
                kos[nm] = {"fn": fn, "path": full, "rel": rel, "is_vendor": is_vendor}

    # Built-in modules
    builtin = set(RODIN_BUILTIN_EXTRA_ALIASES)
    bi_path = os.path.join(mod_root, "modules.builtin")
    if os.path.isfile(bi_path):
        for line in open(bi_path):
            b = os.path.basename(line.strip())
            if b.endswith(".ko"):
                builtin.add(norm_mod(b))

    # Drop list
    drops = set()
    rcfg_text = open(resolved_cfg).read()
    m = re.search(r'^CONFIG_RODIN_BLOB_DROP_LIST="([^"]*)"', rcfg_text, re.M)
    if m:
        for tok in re.split(r"[\s,]+", m.group(1).strip()):
            if tok:
                drops.add(norm_mod(tok))

    # Parse modules.dep and verify zero circular dependencies
    deps = {}
    for line in open(os.path.join(mod_root, "modules.dep")):
        if ":" not in line:
            continue
        lhs, rhs = line.split(":", 1)
        lname = norm_mod(lhs.strip())
        rnames = [norm_mod(x) for x in rhs.split() if x.endswith(".ko")]
        deps[lname] = rnames

    color = {}

    def dfs(u):
        color[u] = 1
        for v in deps.get(u, []):
            if color.get(v, 0) == 1:
                raise RuntimeError(f"Circular module dependency: {u} -> {v}")
            if color.get(v, 0) == 0:
                dfs(v)
        color[u] = 2

    for k in deps:
        if color.get(k, 0) == 0:
            dfs(k)

    return {
        "krel": krel,
        "image_lz4": image_lz4,
        "kos": kos,
        "builtin": builtin,
        "drops": drops,
        "deps": deps,
    }


def compute_closure(seeds, kos, deps):
    vis = set()
    stack = [s for s in seeds if s in kos]
    while stack:
        u = stack.pop()
        if u in vis:
            continue
        vis.add(u)
        for d in deps.get(u, []):
            if d in kos and d not in vis:
                stack.append(d)
    return vis


def build_load_list_with_deps(raw_lines, kos, builtin, drops, deps, already_provided=None):
    """
    Filter stock modules.load entries against 6.18 modules and insert any missing
    transitive dependencies right before the first module that needs them.
    """
    if already_provided is None:
        already_provided = set()

    kept_seeds = []
    seen = set()
    missing = []

    for line in raw_lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        nm = norm_mod(s)
        if not nm or nm in seen:
            continue
        seen.add(nm)
        if nm in kos:
            kept_seeds.append(nm)
        elif nm in builtin or nm in drops:
            continue
        else:
            missing.append(nm)

    if missing:
        raise RuntimeError(f"Unresolved required 6.18 modules: {', '.join(sorted(missing))}")

    emitted = set()
    result = []

    def emit_dep_first(nm, in_seed_set):
        if nm in emitted or nm in already_provided:
            return
        for d in deps.get(nm, []):
            if d in kos and d not in emitted and d not in already_provided:
                # Only auto-insert non-seed dependencies ahead of their consumer
                if d not in in_seed_set:
                    emit_dep_first(d, in_seed_set)
        emitted.add(nm)
        result.append(nm)

    seed_set = set(kept_seeds)
    for nm in kept_seeds:
        for d in deps.get(nm, []):
            if d in kos and d not in seed_set and d not in already_provided:
                emit_dep_first(d, seed_set)
        if nm not in emitted:
            emitted.add(nm)
            result.append(nm)

    # Final verification: every transitive dependency of result is in result | already_provided
    cl = compute_closure(result, kos, deps)
    uncovered = cl - set(result) - already_provided
    if uncovered:
        raise RuntimeError(f"Internal error: uncovered deps {sorted(uncovered)}")

    return [kos[nm]["fn"] for nm in result], set(result)


def render_readme(krel: str, mod_count: int, counts: dict, repo_org: str) -> str:
    kver = krel.split("-", 1)[0]
    return f"""# device_xiaomi_rodin-kernel-6.18

Prebuilt **Linux 6.18 LTS** kernel (`{krel}`) for **Redmi Turbo 4 / POCO X7 Pro** (`rodin`, MediaTek MT6899 / Dimensity 8400-Ultra), ready to drop into AOSP / LineageOS / Halcyon device trees without compiling the kernel from source.

Built from:
- Kernel: [{repo_org}/kernel_common-6.18](https://github.com/{repo_org}/kernel_common-6.18) (`main`)
- Device modules: [{repo_org}/MTK_kernel_device_modules](https://github.com/{repo_org}/MTK_kernel_device_modules) (`bsp-rodin-c-oss`)
- Tech modules: [{repo_org}/MTK_kernel_modules](https://github.com/{repo_org}/MTK_kernel_modules) (`bsp-rodin-c-oss`)

See [`build-info.txt`](build-info.txt) for exact commit SHAs, toolchain versions, and checksums.

## What's inside

| Path | Description |
|---|---|
| `Image.lz4` | Linux {kver} LTS kernel image (`LZ4 legacy`, 4K page size) |
| `dtb/mt6899.dtb` | MediaTek MT6899 SoC device tree blob |
| `dtbo.img` | Xiaomi `rodin` device tree overlay image |
| `kernel-uapi-headers.tar.gz` | Vendor-compatible kernel UAPI headers archive |
| `modules/*.ko` | {mod_count} stripped 6.18 loadable `.ko` modules (zero circular dependencies) |
| `modules/modules.load.vendor_ramdisk` | Early-boot `vendor_boot` ramdisk load list ({counts['modules.load.vendor_ramdisk']} modules, closure-complete) |
| `modules/modules.load.recovery` | Recovery ramdisk load list ({counts['modules.load.recovery']} modules, closure-complete) |
| `modules/modules.load.vendor` | `vendor_dlkm` load list ({counts['modules.load.vendor']} modules, closure-complete) |
| `modules/modules.load.system` | `system_dlkm` load list ({counts['modules.load.system']} module; other GKI modules are built in) |
| `build-info.txt` | Kernel release, source commits, toolchain versions, module counts, and SHA256 |

## How to use in a `rodin` device tree

Drop this repository into `device/xiaomi/rodin-kernel` (replacing the 6.6 prebuilt kernel repo) and wire it in `BoardConfig.mk`:

```make
KERNEL_PATH := device/xiaomi/rodin-kernel

TARGET_PREBUILT_KERNEL := $(KERNEL_PATH)/Image.lz4
TARGET_PREBUILT_DTB := $(KERNEL_PATH)/dtb/mt6899.dtb
BOARD_PREBUILT_DTBOIMAGE := $(KERNEL_PATH)/dtbo.img

BOARD_VENDOR_RAMDISK_KERNEL_MODULES_LOAD := $(strip $(shell cat $(KERNEL_PATH)/modules/modules.load.vendor_ramdisk))
BOARD_VENDOR_RAMDISK_KERNEL_MODULES := $(addprefix $(KERNEL_PATH)/modules/, $(BOARD_VENDOR_RAMDISK_KERNEL_MODULES_LOAD))
BOARD_VENDOR_RAMDISK_RECOVERY_KERNEL_MODULES_LOAD := $(strip $(shell cat $(KERNEL_PATH)/modules/modules.load.recovery))

BOARD_VENDOR_KERNEL_MODULES_LOAD := $(strip $(shell cat $(KERNEL_PATH)/modules/modules.load.vendor))
BOARD_VENDOR_KERNEL_MODULES := $(filter-out $(BOARD_VENDOR_RAMDISK_KERNEL_MODULES), $(wildcard $(KERNEL_PATH)/modules/*.ko))

BOARD_SYSTEM_KERNEL_MODULES_LOAD := $(strip $(shell cat $(KERNEL_PATH)/modules/modules.load.system))
BOARD_SYSTEM_KERNEL_MODULES := $(addprefix $(KERNEL_PATH)/modules/, $(BOARD_SYSTEM_KERNEL_MODULES_LOAD))
```

## Notes

- **Do not mix 6.18 kernel images with 6.6 modules**: `boot`, `vendor_boot`, and `vendor_dlkm` must all be built from this exact prebuilt release.
- Most GKI modules (`zram`, `zsmalloc`, `cfg80211`, etc.) are compiled built-in (`=y`) in 6.18 with `CONFIG_RODIN_BUILTIN_SKIP=y`, leaving only `gzvm.ko` in `modules.load.system`.
- Includes `CONFIG_RUST=y` (native Rust `/dev/ashmem`), `CONFIG_BBG=y` (Baseband-Guard LSM), and `CONFIG_UBSAN_TRAP=y`.

## License

The Linux kernel and its loadable modules are licensed under **GPL-2.0**. Full source code is linked above.
"""


def main():
    ap = argparse.ArgumentParser(description="Build rodin 6.18 prebuilt kernel repository tree")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--artifacts-zip", help="Path to RedPanda-*-rodin-artifacts .zip")
    src.add_argument("--mod-stage", help="Path to staged modules directory")
    ap.add_argument("--image-lz4", help="Path to Image.lz4 (when using --mod-stage)")
    ap.add_argument("--kernel-release", help="Path to kernel.release (when using --mod-stage)")
    ap.add_argument("--resolved-config", help="Path to resolved.config (when using --mod-stage)")
    ap.add_argument("--out-dir", help="Output directory for prebuilt repo contents")
    ap.add_argument("--out-tar", help="Optional output .tar.gz archive of the prebuilt repo")
    ap.add_argument("--cache-dir", default=os.path.expanduser("~/.cache/rodin-prebuilt"), help="Cache dir for stock DTB/DTBO/UAPI assets")
    ap.add_argument("--repo-org", default="tukangbecak2030", help="GitHub org/user shown in README links")
    ap.add_argument("--kernel-commit", default="", help="Kernel source git SHA")
    ap.add_argument("--devmod-commit", default="", help="MTK_kernel_device_modules git SHA")
    ap.add_argument("--kmod-commit", default="", help="MTK_kernel_modules git SHA")
    ap.add_argument("--clang-ver", default="clang-r614150", help="Clang version string")
    ap.add_argument("--rust-ver", default="1.98.1", help="Rust version string")
    ap.add_argument("--ak3-zip", default="", help="Optional AnyKernel3 zip path to record SHA256 in build-info.txt")
    args = ap.parse_args()

    if not (args.out_dir or args.out_tar):
        ap.error("Specify at least one of --out-dir or --out-tar")
    if args.mod_stage and not (args.image_lz4 and args.kernel_release and args.resolved_config):
        ap.error("--mod-stage requires --image-lz4, --kernel-release, and --resolved-config")

    work = tempfile.mkdtemp(prefix="rodin_prebuilt_")
    try:
        print("[1/4] Loading 6.18 Image.lz4, modules, and depmod graph...")
        data = load_inputs(args, work)
        krel = data["krel"]
        kos = data["kos"]
        deps = data["deps"]

        print("[2/4] Fetching cached rodin DTB, DTBO, UAPI headers, and baseline load lists...")
        asset_paths = {}
        for rel, url in REX_STATIC_ASSETS.items():
            asset_paths[rel] = fetch_cached(url, os.path.join(args.cache_dir, rel))

        # Validate FDT magic on mt6899.dtb and DTBO magic on dtbo.img
        if open(asset_paths["dtb/mt6899.dtb"], "rb").read(4).hex() != "d00dfeed":
            raise RuntimeError("dtb/mt6899.dtb failed FDT magic check (expected d00dfeed)")
        if open(asset_paths["dtbo.img"], "rb").read(4).hex() != "d7b7ab1e":
            raise RuntimeError("dtbo.img failed DTBO magic check (expected d7b7ab1e)")

        raw_lists = {}
        for ml in REX_LOAD_LISTS:
            p = fetch_cached(f"{REX_BASE_URL}/modules/{ml}", os.path.join(args.cache_dir, "modules", ml))
            raw_lists[ml] = open(p, encoding="utf-8").read().splitlines()

        print("[3/4] Filtering 4 modules.load.* files with full 6.18 transitive dependency closure...")
        vr_files, vr_set = build_load_list_with_deps(
            raw_lists["modules.load.vendor_ramdisk"], kos, data["builtin"], data["drops"], deps
        )
        rec_files, rec_set = build_load_list_with_deps(
            raw_lists["modules.load.recovery"], kos, data["builtin"], data["drops"], deps
        )
        vd_files, vd_set = build_load_list_with_deps(
            raw_lists["modules.load.vendor"], kos, data["builtin"], data["drops"], deps,
            already_provided=vr_set,
        )
        sys_files, sys_set = build_load_list_with_deps(
            raw_lists["modules.load.system"], kos, data["builtin"], data["drops"], deps
        )

        # Include all vendor .ko modules plus transitive deps of all 4 load lists (skips unused KUnit tests)
        all_vendor = {nm for nm, info in kos.items() if info["is_vendor"]}
        all_needed = compute_closure(all_vendor | vr_set | rec_set | vd_set | sys_set, kos, deps)

        stage = args.out_dir if args.out_dir else os.path.join(work, "prebuilt")
        if os.path.exists(stage):
            # Preserve .git if updating an existing checkout
            for item in os.listdir(stage):
                if item == ".git":
                    continue
                p = os.path.join(stage, item)
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
        os.makedirs(os.path.join(stage, "dtb"), exist_ok=True)
        os.makedirs(os.path.join(stage, "modules"), exist_ok=True)

        # Copy kernel & static platform assets
        img_dst = os.path.join(stage, "Image.lz4")
        shutil.copy2(data["image_lz4"], img_dst)
        os.chmod(img_dst, 0o644)

        for rel, src_p in asset_paths.items():
            dst_p = os.path.join(stage, rel)
            shutil.copy2(src_p, dst_p)
            os.chmod(dst_p, 0o644)

        # Copy stripped .ko modules flat into modules/
        for nm in sorted(all_needed):
            info = kos[nm]
            dst_ko = os.path.join(stage, "modules", info["fn"])
            shutil.copy2(info["path"], dst_ko)
            os.chmod(dst_ko, 0o644)

        # Write 4 filtered modules.load.* files
        load_map = {
            "modules.load.vendor_ramdisk": vr_files,
            "modules.load.recovery": rec_files,
            "modules.load.vendor": vd_files,
            "modules.load.system": sys_files,
        }
        counts = {}
        for ml, entries in load_map.items():
            counts[ml] = len(entries)
            with open(os.path.join(stage, "modules", ml), "w", encoding="utf-8", newline="\n") as f:
                for fn in entries:
                    if not os.path.isfile(os.path.join(stage, "modules", fn)):
                        raise RuntimeError(f"{ml} references missing module {fn}")
                    f.write(fn + "\n")

        # Write build-info.txt
        kcommit = args.kernel_commit
        if not kcommit:
            m = re.search(r"-g([0-9a-f]{7,40})", krel)
            if m:
                kcommit = m.group(1)

        info_lines = [
            f"release={krel}",
            f"clang={args.clang_ver}",
            f"rust={args.rust_ver}",
            f"modules={len(all_needed)}",
            f"vendor_ramdisk_modules={counts['modules.load.vendor_ramdisk']}",
            f"recovery_modules={counts['modules.load.recovery']}",
            f"vendor_modules={counts['modules.load.vendor']}",
            f"system_modules={counts['modules.load.system']}",
            f"kernel_commit={kcommit or 'unknown'}",
            f"devmod_commit={args.devmod_commit or 'unknown'}",
            f"kmod_commit={args.kmod_commit or 'unknown'}",
            f"image_lz4_sha256={sha256_file(img_dst)}",
        ]
        if args.ak3_zip and os.path.isfile(args.ak3_zip):
            info_lines.append(f"ak3_zip_sha256={sha256_file(args.ak3_zip)}")
        open(os.path.join(stage, "build-info.txt"), "w", encoding="utf-8", newline="\n").write("\n".join(info_lines) + "\n")

        # Write README.md
        readme = render_readme(krel, len(all_needed), counts, args.repo_org)
        open(os.path.join(stage, "README.md"), "w", encoding="utf-8", newline="\n").write(readme)

        print("[4/4] Verification summary:")
        print(f"      release         : {krel}")
        print(f"      total .ko       : {len(all_needed)}")
        for ml, cnt in counts.items():
            print(f"      {ml:28s}: {cnt}")

        if args.out_tar:
            os.makedirs(os.path.dirname(os.path.abspath(args.out_tar)), exist_ok=True)
            with tarfile.open(args.out_tar, "w:gz") as tf:
                for item in sorted(os.listdir(stage)):
                    if item == ".git":
                        continue
                    tf.add(os.path.join(stage, item), arcname=item)
            tsz = os.path.getsize(args.out_tar)
            print(f"      archive         : {args.out_tar} ({tsz/1048576:.2f} MiB)")

        if args.out_dir:
            print(f"      output dir      : {stage}")
        print("DONE!")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
