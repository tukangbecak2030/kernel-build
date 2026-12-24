# Pure POSIX / BusyBox awk module resolver & depmod metadata builder
# for Xiaomi rodin 6.18 Modular Dual-ROM (HyperOS + AOSP) AnyKernel3.
#
# Required -v variables:
#   mode       : "ramdisk" or "vendor_dlkm"
#   meta_dir   : directory containing ko_map.txt, builtin.txt, drop.txt, deps.txt,
#                modules.alias.all, modules.softdep.all
#   load_main  : path to target ROM's modules.load
#   load_rec   : path to target ROM's modules.load.recovery (or "")
#   dep_prefix : prefix for modules.dep entries (e.g. /lib/modules or /vendor_dlkm/lib/modules)
#   out_dir    : output directory

function norm(s) {
    sub(/^.*\//, "", s)
    sub(/\.ko$/, "", s)
    gsub(/-/, "_", s)
    return s
}

function trim(s) {
    sub(/^[ \t\r\n]+/, "", s)
    sub(/[ \t\r\n]+$/, "", s)
    return s
}

function shellsort(arr, n,    gap, i, j, tmp) {
    gap = int(n / 2)
    while (gap > 0) {
        for (i = gap + 1; i <= n; i++) {
            tmp = arr[i]
            j = i
            while (j > gap && arr[j - gap] > tmp) {
                arr[j] = arr[j - gap]
                j -= gap
            }
            arr[j] = tmp
        }
        gap = int(gap / 2)
    }
}

function filter_load_file(in_path, out_path,    line, s, has_ko, nm, fn, out_name, seen, cnt) {
    cnt = 0
    printf "" > out_path
    while ((getline line < in_path) > 0) {
        s = trim(line)
        if (s == "" || substr(s, 1, 1) == "#")
            continue
        has_ko = (s ~ /\.ko$/) ? 1 : 0
        nm = norm(s)
        if (nm == "" || (nm in seen))
            continue
        seen[nm] = 1
        if (nm in ko_fn) {
            fn = ko_fn[nm]
            if (has_ko) {
                out_name = fn
            } else {
                out_name = fn
                sub(/\.ko$/, "", out_name)
            }
            print out_name >> out_path
            seeds[nm] = 1
            cnt++
        } else if (nm in is_builtin) {
            bi_skip[nm] = 1
        } else if (nm in is_drop) {
            dr_skip[nm] = 1
        } else {
            missing[nm] = 1
        }
    }
    close(in_path)
    close(out_path)
    return cnt
}

BEGIN {
    if (mode != "ramdisk" && mode != "vendor_dlkm") {
        print "ERROR: invalid mode=" mode > "/dev/stderr"
        exit 1
    }

    # 1. Load ko_map.txt: <norm> <filename> <is_vendor>
    f = meta_dir "/ko_map.txt"
    while ((getline line < f) > 0) {
        n = split(line, a, /[ \t]+/)
        if (n >= 3) {
            ko_fn[a[1]] = a[2]
            ko_vendor[a[1]] = (a[3] + 0)
        }
    }
    close(f)

    # 2. Load builtin.txt
    f = meta_dir "/builtin.txt"
    while ((getline line < f) > 0) {
        s = trim(line)
        if (s != "") is_builtin[s] = 1
    }
    close(f)

    # 3. Load drop.txt
    f = meta_dir "/drop.txt"
    while ((getline line < f) > 0) {
        s = trim(line)
        if (s != "") is_drop[s] = 1
    }
    close(f)

    # 4. Load deps.txt: <norm> <dep1> <dep2> ...
    f = meta_dir "/deps.txt"
    while ((getline line < f) > 0) {
        n = split(line, a, /[ \t]+/)
        if (n >= 1 && a[1] != "") {
            dep_cnt[a[1]] = n - 1
            for (i = 2; i <= n; i++) {
                dep[a[1], i - 1] = a[i]
            }
        }
    }
    close(f)

    # 5. Filter ROM's modules.load (and optional modules.load.recovery)
    kept_main = filter_load_file(load_main, out_dir "/modules.load")
    kept_rec = 0
    if (load_rec != "") {
        kept_rec = filter_load_file(load_rec, out_dir "/modules.load.recovery")
    }

    # Fail closed if any non-builtin, non-dropped module is missing
    miss_cnt = 0
    for (nm in missing) {
        miss_arr[++miss_cnt] = nm
    }
    if (miss_cnt > 0) {
        shellsort(miss_arr, miss_cnt)
        mf = out_dir "/missing.txt"
        printf "" > mf
        for (i = 1; i <= miss_cnt; i++) {
            print miss_arr[i] >> mf
        }
        close(mf)
        print "ERROR: missing " miss_cnt " required 6.18 module(s)" > "/dev/stderr"
        exit 2
    }

    # 6. Compute module set + full transitive dependency closure
    if (mode == "vendor_dlkm") {
        for (nm in ko_fn) {
            if (ko_vendor[nm] == 1) {
                full[nm] = 1
            }
        }
    }
    for (nm in seeds) {
        if (nm in ko_fn) {
            full[nm] = 1
        }
    }

    changed = 1
    while (changed) {
        changed = 0
        for (nm in full) {
            dc = dep_cnt[nm] + 0
            for (i = 1; i <= dc; i++) {
                d = dep[nm, i]
                if ((d in ko_fn) && !(d in full)) {
                    full[d] = 1
                    changed = 1
                }
            }
        }
    }

    # 7. Sort full set by normalized name
    full_cnt = 0
    for (nm in full) {
        full_arr[++full_cnt] = nm
    }
    shellsort(full_arr, full_cnt)

    # 8. Write copy_list.txt & modules.dep
    cf = out_dir "/copy_list.txt"
    df = out_dir "/modules.dep"
    printf "" > cf
    printf "" > df
    for (i = 1; i <= full_cnt; i++) {
        nm = full_arr[i]
        fn = ko_fn[nm]
        print fn >> cf

        rhs = ""
        dc = dep_cnt[nm] + 0
        for (j = 1; j <= dc; j++) {
            d = dep[nm, j]
            if (d in full) {
                rhs = rhs " " dep_prefix "/" ko_fn[d]
            }
        }
        print dep_prefix "/" fn ":" rhs >> df
    }
    close(cf)
    close(df)

    # 9. Filter modules.alias
    in_al = meta_dir "/modules.alias.all"
    out_al = out_dir "/modules.alias"
    printf "" > out_al
    while ((getline line < in_al) > 0) {
        s = trim(line)
        if (s == "" || substr(s, 1, 1) == "#") {
            print line >> out_al
            continue
        }
        n = split(s, a, /[ \t]+/)
        if (n >= 3 && (norm(a[n]) in full)) {
            print line >> out_al
        }
    }
    close(in_al)
    close(out_al)

    # 10. Filter & normalize modules.softdep (Android libmodprobe requires >= 4 fields)
    in_sd = meta_dir "/modules.softdep.all"
    out_sd = out_dir "/modules.softdep"
    printf "" > out_sd
    while ((getline line < in_sd) > 0) {
        gsub(/\xc2\xa0/, " ", line)
        s = trim(line)
        if (s == "" || substr(s, 1, 1) == "#") {
            print line >> out_sd
            continue
        }
        gsub(/pre:/, "pre: ", s)
        gsub(/post:/, "post: ", s)
        gsub(/[ \t]+/, " ", s)
        n = split(s, a, /[ \t]+/)
        if (n >= 4 && (norm(a[2]) in full)) {
            print s >> out_sd
        }
    }
    close(in_sd)
    close(out_sd)

    # 11. Write human-readable summary
    bi_cnt = 0; for (nm in bi_skip) bi_cnt++
    dr_cnt = 0; for (nm in dr_skip) dr_cnt++
    seed_cnt = 0; for (nm in seeds) seed_cnt++
    sf = out_dir "/summary.txt"
    print "kos=" full_cnt " load=" kept_main " rec=" kept_rec " seeds=" seed_cnt " builtin_skip=" bi_cnt " drop_skip=" dr_cnt > sf
    close(sf)
}
