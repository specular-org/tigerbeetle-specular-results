# How the assets in `scratch/` were made

Used by `repro/test_bugCR-D-56_statsd_host_offline_abort.py`. No root, nothing installed on the machine: packages are
unpacked into `scratch/noble_root` and run through `scratch/bin/nrun`.

1. **TigerBeetle binaries**, from a private clone of commit aea893f0298328321d57015d84717082358c2d2d (`scratch/tbgit`):

       zig build install -Drelease -Dtarget=x86_64-macos -Dgit-commit=aea893f0298328321d57015d84717082358c2d2d

   - `/tb/tigerbeetle` in the guest: unmodified, release (sha256 5e1cae7773fd…, `scratch/out_rel`)
   - `/tb/tigerbeetle-debug`: unmodified, without `-Drelease` (17374a365adc…, `scratch/out_mac`)
   - `/tb/tigerbeetle-fix`: `suggested-fix.patch` applied, release (ddbb70ba9727…, `scratch/out_fix`)
2. **QEMU 8.2.2** and tools: Ubuntu 24.04 packages, resolved with `resolve_debs.py`, SHA-256 checked, unpacked with `dpkg-deb -x`.
   (Ubuntu 22.04's QEMU 6.2 has no AVX2 under TCG, which TigerBeetle's x86_64 build needs.)
3. **Guest**: PureDarwin 2026.12.1 minimal image and the kernel from its `v2026.12.1-kernel-fix` release, both SHA-256 checked.
   The kernel reports `Darwin Kernel Version 25.5.0 … xnu-12377.121.6~1/RELEASE_X86_64`, which is Apple's open source XNU.
   The image was grown to 4 GiB, the kernel replaced with `mcopy`, the binaries added with `debugfs`: `scratch/pd_work/guest2.img`.
4. **Data file**: a 3 GiB HFS+ volume (`mkfs.hfsplus -v TBDATA`), then inside the guest
   `tigerbeetle format --cluster=0 --replica=0 --replica-count=1 --development 0_0.tigerbeetle`: `scratch/pd_work/data.hfs`.
   (The image's ext4 root lacks `F_PREALLOCATE`, which `format` needs, hence the separate volume.)

Every trial opens these images with `snapshot=on`, so a trial cannot change them.

Kernel-only probes: `probe/send_probe.c` (connected UDP/TCP socket, prints what `send` returns) and `probe/rt.c`
(adds a reject route), cross-compiled with `zig cc -target x86_64-macos`.
