### RedPanda AnyKernel3 Modular Installer Core
## Xiaomi rodin (MT6899) — atomic 2-phase boot / vendor_boot / vendor_dlkm install

rodin_log() {
  echo "[redpanda] $*" >&2;
}

rodin_print_banner() {
  local line;
  if [ -f "$AKHOME/banner" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      ui_print "$line";
    done < "$AKHOME/banner";
    ui_print " ";
  fi;
}

rodin_find_part() {
  local name="$1" p;
  for p in \
    "/dev/block/by-name/${name}${SLOT}" \
    "/dev/block/bootdevice/by-name/${name}${SLOT}" \
    "/dev/block/platform/soc/112b0000.ufshci/by-name/${name}${SLOT}" \
    "/dev/block/mapper/${name}${SLOT}"; do
    if [ -e "$p" ]; then
      echo "$p";
      return 0;
    fi;
  done;
  return 1;
}

rodin_init() {
  KERNEL_IMG="$AKHOME/Image.lz4";
  MOD_DIR="$AKHOME/modules";
  KOPOOL="$MOD_DIR/ko";
  META="$MOD_DIR/meta";
  AWK_MOD="$AKHOME/tools/rodin-modules.awk";
  WORK="$AKHOME/rodin_work";

  chmod 755 \
    "$AKHOME/tools/mkfs.erofs" \
    "$AKHOME/tools/magiskboot" \
    "$AKHOME/tools/lptools_static" \
    "$AKHOME/tools/httools_static" \
    "$AKHOME/tools/snapshotupdater_static" 2>/dev/null || true;

  IN_ANDROID=0;
  if ps 2>/dev/null | grep -q '[z]ygote' || ps -A 2>/dev/null | grep -q '[z]ygote'; then
    IN_ANDROID=1;
  fi;

  if [ "$IN_ANDROID" = "1" ]; then
    ENV_LABEL="Android";
  else
    ENV_LABEL="Recovery";
  fi;

  RAM_KB=$(awk '/^MemTotal:/ { print $2; exit }' /proc/meminfo 2>/dev/null);
  RAM_MIB=0;
  [ -n "$RAM_KB" ] && RAM_MIB=$((RAM_KB / 1024));

  rodin_print_banner;
  ui_print "  RedPanda Kernel | @Artecxyz";
  ui_print "  Codename : rodin";
  ui_print "  Version  : $KREL";
  ui_print "  Slot     : ${SLOT} | Mode: ${ENV_LABEL}";
  ui_print " ";
  ui_print "Installing...";
  rodin_log "release=$KREL slot=$SLOT env=$ENV_LABEL ram_mib=$RAM_MIB";

  local req;
  for req in "$KERNEL_IMG" "$AWK_MOD" "$META/ko_map.txt" "$META/deps.txt" "$META/vendor_dlkm.file_contexts"; do
    [ -f "$req" ] || abort "! Corrupt zip: missing $(basename "$req")";
  done;

  BOOT_BLK=$(rodin_find_part boot) || abort "! Cannot find boot${SLOT} partition";
  VBOOT_BLK=$(rodin_find_part vendor_boot) || abort "! Cannot find vendor_boot${SLOT} partition";
  VBMETA_BLK=$(rodin_find_part vbmeta) || VBMETA_BLK="";
  VBMETA_VENDOR_BLK=$(rodin_find_part vbmeta_vendor) || VBMETA_VENDOR_BLK="";

  VDLKM_BLK="/dev/block/mapper/vendor_dlkm${SLOT}";
  if [ ! -e "$VDLKM_BLK" ]; then
    rodin_log "Mapping vendor_dlkm${SLOT} from super...";
    lptools_static map "vendor_dlkm${SLOT}" >&2 || true;
  fi;
  [ -e "$VDLKM_BLK" ] || abort "! Cannot find or map /dev/block/mapper/vendor_dlkm${SLOT}";

  rm -rf "$WORK";
  mkdir -p \
    "$WORK/boot" \
    "$WORK/vboot" \
    "$WORK/vboot_tmp" \
    "$WORK/vboot_verify" \
    "$WORK/vd_orig" \
    "$WORK/vd_stage" \
    "$WORK/vd_meta";
}

# =========================================================================
# PHASE 1A: Repack boot.img (v4)
# =========================================================================
rodin_prepare_boot() {
  local rc part_sz new_sz;
  ui_print "- [1/4] Preparing boot...";

  dd if="$BOOT_BLK" of="$WORK/boot/boot.img" bs=1048576 2>/dev/null \
    || abort "! Failed reading $BOOT_BLK";
  part_sz=$(wc -c < "$WORK/boot/boot.img");

  cd "$WORK/boot";
  magiskboot unpack -n -h boot.img >&2;
  rc=$?;
  case "$rc" in 0|2) ;; *) abort "! magiskboot unpack boot${SLOT} failed (rc=$rc)";; esac;

  cp -f "$KERNEL_IMG" kernel || abort "! Failed copying Image.lz4";
  rm -f kernel_dtb;
  PATCHVBMETAFLAG=false magiskboot repack boot.img "$WORK/boot-new.img" >&2 \
    || abort "! magiskboot repack boot${SLOT} failed";

  [ -f "$WORK/boot-new.img" ] || abort "! boot-new.img missing after repack";
  new_sz=$(wc -c < "$WORK/boot-new.img");
  [ "$new_sz" -gt 1048576 ] || abort "! boot-new.img unexpectedly small ($new_sz B)";
  [ "$new_sz" -le "$part_sz" ] || abort "! boot-new.img ($new_sz B) exceeds partition ($part_sz B)";
  head -c 8 "$WORK/boot-new.img" | grep -q '^ANDROID!' || abort "! boot-new.img invalid ANDROID! magic";

  rodin_log "boot-new.img OK ($((new_sz / 1048576)) MiB / $((part_sz / 1048576)) MiB)";
  cd "$AKHOME";
}

# =========================================================================
# PHASE 1B: Repack vendor_boot.img (v4 multi-ramdisk, preserving DTB/recovery/fstab)
# =========================================================================
rodin_prepare_vendor_boot() {
  local rc part_sz new_sz frag_list f frag patched_frag had_recovery_frag;
  local cpio_src orig_ml orig_ml_rec mod_rel_dir dst_rel_dir dep_prefix orig_bl awk_rc fn mm vb_sum;
  ui_print "- [2/4] Preparing vendor_boot...";

  dd if="$VBOOT_BLK" of="$WORK/vboot/vendor_boot.img" bs=1048576 2>/dev/null \
    || abort "! Failed reading $VBOOT_BLK";
  part_sz=$(wc -c < "$WORK/vboot/vendor_boot.img");

  cd "$WORK/vboot";
  magiskboot unpack -n -h vendor_boot.img >&2;
  rc=$?;
  case "$rc" in 0|3) ;; *) abort "! magiskboot unpack vendor_boot${SLOT} failed (rc=$rc)";; esac;

  frag_list="";
  if [ -d vendor_ramdisk ]; then
    for f in vendor_ramdisk/*.cpio; do
      [ -f "$f" ] && frag_list="$frag_list $f";
    done;
  elif [ -f ramdisk.cpio ]; then
    frag_list="ramdisk.cpio";
  else
    abort "! No ramdisk fragment found inside vendor_boot${SLOT}";
  fi;

  patched_frag=0;
  had_recovery_frag=0;
  [ -f vendor_ramdisk/recovery.cpio ] && had_recovery_frag=1;

  for frag in $frag_list; do
    rm -rf "$WORK/vboot_tmp"/*;
    mkdir -p "$WORK/vboot_tmp/rd" "$WORK/vboot_tmp/meta";
    if magiskboot decompress "$WORK/vboot/$frag" "$WORK/vboot_tmp/frag.cpio" >&2 2>/dev/null; then
      cpio_src="$WORK/vboot_tmp/frag.cpio";
    else
      cp -f "$WORK/vboot/$frag" "$WORK/vboot_tmp/frag.cpio";
      cpio_src="$WORK/vboot_tmp/frag.cpio";
    fi;

    # Keep non-module fragments (e.g. recovery.cpio) bit-exact
    if ! cpio -t -F "$cpio_src" 2>/dev/null | grep -q '\.ko$'; then
      rodin_log "Keep verbatim: $frag (0 .ko)";
      continue;
    fi;

    patched_frag=$((patched_frag + 1));
    cd "$WORK/vboot_tmp/rd";
    EXTRACT_UNSAFE_SYMLINKS=1 cpio -d -i -F "$cpio_src" >&2 \
      || abort "! Failed extracting $frag";

    orig_ml=$(find lib/modules -maxdepth 2 -type f -name 'modules.load' 2>/dev/null | head -n1);
    if [ -z "$orig_ml" ]; then
      rodin_log "Warning: no modules.load in $frag, using fallback list";
      orig_ml="$META/fallback.load.ramdisk";
      orig_ml_rec="$META/fallback.load.recovery";
      mod_rel_dir="lib/modules";
    else
      mod_rel_dir=$(dirname "$orig_ml");
      orig_ml_rec="$mod_rel_dir/modules.load.recovery";
      [ -f "$orig_ml_rec" ] || orig_ml_rec="";
    fi;

    if [ "$mod_rel_dir" = "lib/modules" ]; then
      dst_rel_dir="lib/modules";
    else
      dst_rel_dir="lib/modules/$KREL";
    fi;
    dep_prefix="/$dst_rel_dir";

    orig_bl="";
    if [ -f "$mod_rel_dir/modules.blocklist" ]; then
      cp -f "$mod_rel_dir/modules.blocklist" "$WORK/vboot_tmp/modules.blocklist.orig";
      orig_bl="$WORK/vboot_tmp/modules.blocklist.orig";
    fi;

    awk -f "$AWK_MOD" \
      -v mode="ramdisk" \
      -v meta_dir="$META" \
      -v load_main="$orig_ml" \
      -v load_rec="$orig_ml_rec" \
      -v dep_prefix="$dep_prefix" \
      -v out_dir="$WORK/vboot_tmp/meta" </dev/null;
    awk_rc=$?;
    if [ "$awk_rc" != "0" ]; then
      if [ -f "$WORK/vboot_tmp/meta/missing.txt" ]; then
        ui_print "! Missing ramdisk modules:";
        while IFS= read -r mm; do ui_print "    - $mm"; done < "$WORK/vboot_tmp/meta/missing.txt";
      fi;
      abort "! Ramdisk module resolution failed (rc=$awk_rc). No partitions modified.";
    fi;

    rm -rf lib/modules;
    mkdir -p "$dst_rel_dir";
    while IFS= read -r fn; do
      [ -n "$fn" ] || continue;
      cp -f "$KOPOOL/$fn" "$dst_rel_dir/$fn" || abort "! Missing $fn in module pool";
    done < "$WORK/vboot_tmp/meta/copy_list.txt";

    cp -f "$WORK/vboot_tmp/meta/modules.load" "$dst_rel_dir/modules.load";
    [ -n "$orig_ml_rec" ] && cp -f "$WORK/vboot_tmp/meta/modules.load.recovery" "$dst_rel_dir/modules.load.recovery";
    cp -f "$WORK/vboot_tmp/meta/modules.dep" "$dst_rel_dir/modules.dep";
    cp -f "$WORK/vboot_tmp/meta/modules.alias" "$dst_rel_dir/modules.alias";
    cp -f "$WORK/vboot_tmp/meta/modules.softdep" "$dst_rel_dir/modules.softdep";
    [ -n "$orig_bl" ] && cp -f "$orig_bl" "$dst_rel_dir/modules.blocklist";

    chmod 755 lib lib/modules "$dst_rel_dir";
    chmod 644 "$dst_rel_dir"/*;

    (cd "$WORK/vboot_tmp/rd" && find . | sed 's|^\./||' | grep -v '^\.$' | sort | cpio -H newc -o > "$WORK/vboot/$frag") 2>/dev/null \
      || abort "! Failed repacking CPIO for $frag";

    vb_sum=$(cat "$WORK/vboot_tmp/meta/summary.txt" 2>/dev/null);
    rodin_log "Repacked $frag ($dst_rel_dir): $vb_sum";
  done;

  [ "$patched_frag" -gt 0 ] || abort "! No vendor_boot fragment contained .ko modules";

  cd "$WORK/vboot";
  PATCHVBMETAFLAG=false magiskboot repack vendor_boot.img "$WORK/vendor_boot-new.img" >&2 \
    || abort "! magiskboot repack vendor_boot${SLOT} failed";

  [ -f "$WORK/vendor_boot-new.img" ] || abort "! vendor_boot-new.img missing";
  new_sz=$(wc -c < "$WORK/vendor_boot-new.img");
  [ "$new_sz" -gt 1048576 ] || abort "! vendor_boot-new.img unexpectedly small ($new_sz B)";
  [ "$new_sz" -le "$part_sz" ] || abort "! vendor_boot-new.img ($new_sz B) exceeds partition ($part_sz B)";
  head -c 8 "$WORK/vendor_boot-new.img" | grep -q '^VNDRBOOT' || abort "! vendor_boot-new.img invalid VNDRBOOT magic";

  # Self-verify unpacked vendor_boot-new.img keeps DTB and recovery fragment intact
  cd "$WORK/vboot_verify";
  magiskboot unpack -n -h "$WORK/vendor_boot-new.img" >&2;
  rc=$?;
  case "$rc" in 0|3) ;; *) abort "! Self-verify unpack of vendor_boot-new.img failed (rc=$rc)";; esac;
  [ -f dtb ] || abort "! Self-verify failed: dtb missing in vendor_boot-new.img";
  if [ "$had_recovery_frag" = "1" ]; then
    [ -f vendor_ramdisk/recovery.cpio ] || abort "! Self-verify failed: recovery.cpio missing in vendor_boot-new.img";
  fi;

  rodin_log "vendor_boot-new.img OK ($((new_sz / 1048576)) MiB / $((part_sz / 1048576)) MiB, self-verified)";
  cd "$AKHOME";
}

# =========================================================================
# PHASE 1C: Build vendor_dlkm.img (EROFS -zlz4hc,9 + SELinux xattrs)
# =========================================================================
rodin_prepare_vendor_dlkm() {
  local vd_accessed vd_ml_src vd_bl_src vd_subdir live_ml live_dir mnt_ml mnt_dir;
  local vd_dep_prefix awk_rc fn mm erofs_magic vd_sum;
  ui_print "- [3/4] Building vendor_dlkm...";

  vd_accessed=0;
  vd_ml_src="";
  vd_bl_src="";
  vd_subdir="lib/modules";

  # Prefer reading directly from mounted /vendor_dlkm when available
  if [ -d /vendor_dlkm/lib/modules ] || [ -d /vendor_dlkm/etc ]; then
    live_ml=$(find /vendor_dlkm/lib/modules -maxdepth 2 -type f -name 'modules.load' 2>/dev/null | head -n1);
    if [ -n "$live_ml" ] && [ -r "$live_ml" ]; then
      vd_accessed=1;
      rodin_log "vendor_dlkm source: mounted /vendor_dlkm";
      [ -d /vendor_dlkm/etc ] && cp -af /vendor_dlkm/etc "$WORK/vd_orig/etc";
      cp -f "$live_ml" "$WORK/vd_orig/modules.load";
      vd_ml_src="$WORK/vd_orig/modules.load";
      live_dir=$(dirname "$live_ml");
      [ -f "$live_dir/modules.blocklist" ] && cp -f "$live_dir/modules.blocklist" "$WORK/vd_orig/modules.blocklist" && vd_bl_src="$WORK/vd_orig/modules.blocklist";
      if [ "$live_dir" != "/vendor_dlkm/lib/modules" ]; then
        vd_subdir="lib/modules/$KREL";
      fi;
    elif [ -d /vendor_dlkm/etc ] && [ -r /vendor_dlkm/etc ]; then
      vd_accessed=1;
      rodin_log "vendor_dlkm source: mounted /vendor_dlkm (no modules.load)";
      cp -af /vendor_dlkm/etc "$WORK/vd_orig/etc";
    fi;
  fi;

  # Otherwise mount vendor_dlkm read-only natively (avoids fsck.erofs hang on Android)
  if [ -z "$vd_ml_src" ]; then
    mkdir -p "$WORK/vd_mnt";
    if mount -t erofs -o ro "$VDLKM_BLK" "$WORK/vd_mnt" >&2 2>/dev/null; then
      vd_accessed=1;
      rodin_log "vendor_dlkm source: native erofs ro ($VDLKM_BLK)";
      [ ! -d "$WORK/vd_orig/etc" ] && [ -d "$WORK/vd_mnt/etc" ] && cp -af "$WORK/vd_mnt/etc" "$WORK/vd_orig/etc";
      mnt_ml=$(find "$WORK/vd_mnt/lib/modules" -maxdepth 2 -type f -name 'modules.load' 2>/dev/null | head -n1);
      if [ -n "$mnt_ml" ] && [ -r "$mnt_ml" ]; then
        cp -f "$mnt_ml" "$WORK/vd_orig/modules.load";
        vd_ml_src="$WORK/vd_orig/modules.load";
        mnt_dir=$(dirname "$mnt_ml");
        [ -f "$mnt_dir/modules.blocklist" ] && cp -f "$mnt_dir/modules.blocklist" "$WORK/vd_orig/modules.blocklist" && vd_bl_src="$WORK/vd_orig/modules.blocklist";
        if [ "$mnt_dir" != "$WORK/vd_mnt/lib/modules" ]; then
          vd_subdir="lib/modules/$KREL";
        fi;
      fi;
      umount "$WORK/vd_mnt" >&2 2>/dev/null || umount -l "$WORK/vd_mnt" >&2 2>/dev/null || true;
    fi;
  fi;

  [ "$vd_accessed" = "1" ] || abort "! Could not mount or read $VDLKM_BLK. No partitions modified.";

  if [ -z "$vd_ml_src" ]; then
    if [ -f "$META/fallback.load.vendor_dlkm" ]; then
      rodin_log "Warning: no modules.load in vendor_dlkm, using fallback list";
      vd_ml_src="$META/fallback.load.vendor_dlkm";
    else
      abort "! Could not read modules.load from $VDLKM_BLK. No partitions modified.";
    fi;
  fi;

  if [ -d "$WORK/vd_orig/etc" ]; then
    cp -af "$WORK/vd_orig/etc" "$WORK/vd_stage/etc";
  else
    rodin_log "Warning: /vendor_dlkm/etc missing in source, creating empty /etc";
    mkdir -p "$WORK/vd_stage/etc";
  fi;

  vd_dep_prefix="/vendor_dlkm/$vd_subdir";
  awk -f "$AWK_MOD" \
    -v mode="vendor_dlkm" \
    -v meta_dir="$META" \
    -v load_main="$vd_ml_src" \
    -v load_rec="" \
    -v dep_prefix="$vd_dep_prefix" \
    -v out_dir="$WORK/vd_meta" </dev/null;
  awk_rc=$?;
  if [ "$awk_rc" != "0" ]; then
    if [ -f "$WORK/vd_meta/missing.txt" ]; then
      ui_print "! Missing vendor_dlkm modules:";
      while IFS= read -r mm; do ui_print "    - $mm"; done < "$WORK/vd_meta/missing.txt";
    fi;
    abort "! vendor_dlkm module resolution failed (rc=$awk_rc). No partitions modified.";
  fi;

  mkdir -p "$WORK/vd_stage/$vd_subdir";
  while IFS= read -r fn; do
    [ -n "$fn" ] || continue;
    cp -f "$KOPOOL/$fn" "$WORK/vd_stage/$vd_subdir/$fn" || abort "! Missing $fn in module pool";
  done < "$WORK/vd_meta/copy_list.txt";

  cp -f "$WORK/vd_meta/modules.load" "$WORK/vd_stage/$vd_subdir/modules.load";
  cp -f "$WORK/vd_meta/modules.dep" "$WORK/vd_stage/$vd_subdir/modules.dep";
  cp -f "$WORK/vd_meta/modules.alias" "$WORK/vd_stage/$vd_subdir/modules.alias";
  cp -f "$WORK/vd_meta/modules.softdep" "$WORK/vd_stage/$vd_subdir/modules.softdep";
  [ -n "$vd_bl_src" ] && cp -f "$vd_bl_src" "$WORK/vd_stage/$vd_subdir/modules.blocklist";

  find "$WORK/vd_stage" -type d -exec chmod 755 {} \;
  find "$WORK/vd_stage" -type f -exec chmod 644 {} \;

  mkfs.erofs \
    --workers=4 \
    -zlz4hc,9 \
    -b 4096 \
    -T 1230768000 \
    --all-root \
    --mount-point=/vendor_dlkm \
    --file-contexts="$META/vendor_dlkm.file_contexts" \
    "$WORK/vendor_dlkm.img" \
    "$WORK/vd_stage" >&2 || abort "! mkfs.erofs failed. No partitions modified.";

  erofs_magic=$(dd if="$WORK/vendor_dlkm.img" bs=1 skip=1024 count=4 2>/dev/null | od -An -tx1 | tr -d ' \n');
  [ "$erofs_magic" = "e2e1f5e0" ] || abort "! Invalid EROFS superblock magic ($erofs_magic)";
  dd if="$WORK/vendor_dlkm.img" bs=4096 count=8 2>/dev/null | strings | grep -q 'u:object_r:vendor_file:s0' \
    || abort "! SELinux label vendor_file missing in vendor_dlkm.img";
  dd if="$WORK/vendor_dlkm.img" bs=4096 count=8 2>/dev/null | strings | grep -q 'u:object_r:vendor_configs_file:s0' \
    || abort "! SELinux label vendor_configs_file missing in vendor_dlkm.img";

  mkdir -p "$WORK/vd_verify";
  if mount -t erofs -o ro,loop "$WORK/vendor_dlkm.img" "$WORK/vd_verify" >&2 2>/dev/null; then
    [ -f "$WORK/vd_verify/$vd_subdir/modules.load" ] || { umount "$WORK/vd_verify" 2>/dev/null; abort "! Self-verify loop mount missing modules.load"; };
    [ -f "$WORK/vd_verify/$vd_subdir/modules.dep" ] || { umount "$WORK/vd_verify" 2>/dev/null; abort "! Self-verify loop mount missing modules.dep"; };
    umount "$WORK/vd_verify" 2>/dev/null || umount -l "$WORK/vd_verify" 2>/dev/null || true;
  fi;

  VD_NEW_SZ=$(wc -c < "$WORK/vendor_dlkm.img");
  vd_sum=$(cat "$WORK/vd_meta/summary.txt" 2>/dev/null);
  rodin_log "vendor_dlkm.img OK ($((VD_NEW_SZ / 1048576)) MiB EROFS, SELinux OK, $vd_sum)";

  # Free staging trees before flashing
  rm -rf "$WORK/vd_stage" "$WORK/vd_orig" "$WORK/vboot_tmp" "$WORK/vboot_verify";
  cd "$AKHOME";
}

# =========================================================================
# PHASE 2: Flash & SHA256-verify all 3 partitions (vendor_dlkm -> vendor_boot -> boot)
# =========================================================================
rodin_flash_and_verify() {
  local label="$1" img="$2" blk="$3" sz exp_sha got_sha;
  sz=$(wc -c < "$img");
  [ -n "$sz" ] && [ "$sz" -gt 0 ] || abort "! Invalid image size for ${label}";

  blockdev --setrw "$blk" 2>/dev/null || true;
  exp_sha=$(sha256sum "$img" | awk '{print $1}');
  dd if="$img" of="$blk" bs=4096 2>/dev/null \
    || abort "! Writing ${label} failed";
  sync;
  blockdev --flushbufs "$blk" 2>/dev/null || true;

  got_sha=$(head -c "$sz" "$blk" 2>/dev/null | sha256sum | awk '{print $1}');
  [ "$exp_sha" = "$got_sha" ] \
    || abort "! Read-back SHA256 mismatch on ${label} (exp=${exp_sha} got=${got_sha})";
  rodin_log "${label} flashed & SHA256 verified (${sz} B, ${exp_sha})";
}

rodin_flash_all() {
  local dm_verity_on avb_flags flag_byte target_vd_blk;

  # Check AVB / dm-verity on vbmeta
  dm_verity_on=0;
  avb_flags=$(httools_static disable-flags 2>/dev/null || echo "");
  if [ "$avb_flags" = "disabled" ]; then
    dm_verity_on=0;
    rodin_log "AVB: dm-verity disabled (vbmeta${SLOT} untouched)";
  elif [ "$avb_flags" = "enabled" ]; then
    dm_verity_on=1;
  elif [ -n "$VBMETA_BLK" ]; then
    flag_byte=$(dd if="$VBMETA_BLK" bs=1 skip=123 count=1 2>/dev/null | od -An -tu1 | tr -d ' \n');
    if [ -n "$flag_byte" ] && [ $((flag_byte & 1)) -eq 1 ]; then
      dm_verity_on=0;
      rodin_log "AVB: hashtree disabled (vbmeta${SLOT} flags=$flag_byte)";
    else
      dm_verity_on=1;
    fi;
  fi;

  if [ "$dm_verity_on" = "1" ]; then
    ui_print "- Patching vbmeta_vendor${SLOT}...";
    [ -n "$VBMETA_VENDOR_BLK" ] || abort "! dm-verity enabled but vbmeta_vendor${SLOT} not found";
    (cd "$AKHOME/tools" && httools_static patch vendor_dlkm "$WORK/vendor_dlkm.img" "$VBMETA_VENDOR_BLK") >&2 \
      || abort "! Failed patching vbmeta_vendor${SLOT}. No boot partitions modified.";
    rodin_log "vbmeta_vendor${SLOT} patched OK";
  fi;

  ui_print "- [4/4] Flashing & verifying slot ${SLOT}...";

  # Prepare vendor_dlkm target via lptools_static (safe in both Live Android & Recovery)
  target_vd_blk="";
  if [ -d /postinstall/tmp ] && [ "$SLOT_SELECT" = "inactive" ]; then
    snapshotupdater_static update vendor_dlkm "$VD_NEW_SZ" >&2 \
      || abort "! Resizing vendor_dlkm${SLOT} snapshot failed";
    target_vd_blk="$VDLKM_BLK";
  else
    lptools_static remove vendor_dlkm_ak3 >&2 2>/dev/null || true;
    lptools_static clear-cow >&2 2>/dev/null || true;
    if lptools_static create vendor_dlkm_ak3 "$VD_NEW_SZ" >&2; then
      lptools_static unmap vendor_dlkm_ak3 >&2 || abort "! Failed unmapping vendor_dlkm_ak3";
      lptools_static map vendor_dlkm_ak3 >&2 || abort "! Failed mapping vendor_dlkm_ak3";
      lptools_static replace vendor_dlkm_ak3 "vendor_dlkm${SLOT}" >&2 || abort "! Failed replacing vendor_dlkm${SLOT} in super";
      target_vd_blk="/dev/block/mapper/vendor_dlkm_ak3";
      rodin_log "Replaced vendor_dlkm${SLOT} via super (atomic swap)";
    else
      rodin_log "super free space tight, falling back to in-place resize";
      [ "$IN_ANDROID" = "1" ] && abort "! Not enough free space in super for live swap. Please flash from Recovery.";
      umount /vendor_dlkm 2>/dev/null || httools_static umount vendor_dlkm >&2 2>/dev/null || true;
      [ -e /dev/block/mapper/vendor_dlkm-verity ] && lptools_static unmap vendor_dlkm-verity >&2 || true;
      lptools_static unmap "vendor_dlkm${SLOT}" >&2 || abort "! Failed unmapping vendor_dlkm${SLOT}";
      lptools_static resize "vendor_dlkm${SLOT}" "$VD_NEW_SZ" >&2 || abort "! Failed resizing vendor_dlkm${SLOT}";
      lptools_static map "vendor_dlkm${SLOT}" >&2 || abort "! Failed remapping vendor_dlkm${SLOT}";
      target_vd_blk="$VDLKM_BLK";
    fi;
  fi;

  rodin_flash_and_verify "vendor_dlkm${SLOT}" "$WORK/vendor_dlkm.img" "$target_vd_blk";
  rodin_flash_and_verify "vendor_boot${SLOT}" "$WORK/vendor_boot-new.img" "$VBOOT_BLK";
  rodin_flash_and_verify "boot${SLOT}" "$WORK/boot-new.img" "$BOOT_BLK";

  ui_print " ";
  ui_print "All partitions verified. Please reboot.";
}
