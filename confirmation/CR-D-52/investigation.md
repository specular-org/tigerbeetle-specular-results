# CR-D-52: investigation record (evidence only)

Source under test: commit aea893f0298328321d57015d84717082358c2d2d. All `src/` lines are of that commit.

## 1. The code

`src/stdx/io/darwin.zig:1126-1131`

    fn fs_sync(fd: fd_t) !void {
        // TODO: This is of dubious safety - it's _not_ safe to fall back on posix.fsync unless it's
        // known at startup that the disk (eg, an external disk on a Mac) doesn't support
        // F_FULLFSYNC.
        _ = posix.fcntl(fd, posix.F.FULLFSYNC, 1) catch return posix.fsync(fd);
    }

- `catch` takes every error. `stdx.posix.fcntl` (`src/stdx/posix.zig:303-321`) could not tell "not supported" from "failed"
  either: EIO, ENXIO, ENOSPC, ETIMEDOUT, ENOTSUP and ENOTTY all become `error.Unexpected` (`:318`).
- `unexpected_errno` logs at level error (`src/stdx/stdx.zig:1029-1040`). That line is the only trace of the failure.
- EBADF and EINVAL are not hidden: they are `unreachable` in the wrapper (`posix.zig:310,312`), a panic in ReleaseSafe.

### Callers (all of them) and who acts on the result

| Caller | Used for | What an error is meant to do |
|---|---|---|
| `IO.write`, dsync, `darwin.zig:852-854` | WAL prepares and headers, superblock, client replies (`Zone.dsync`, `src/vsr.zig:203`) | `storage.zig:432` `@panic("latent sector error: ...")` |
| `IO.fsync`, `darwin.zig:505-507` | grid flush at a checkpoint (`replica.zig:5146`, `storage.zig:495`), end of format (`replica_format.zig:225`), AOF (`aof.zig:213`) | `storage.zig:503` `@panic("fsync failure")`, `aof.zig:224` `@panic("aof fsync failure")` |
| `open_data_file`, `darwin.zig:1109` | the data file, before it is read | open fails |
| `open_data_file`, `darwin.zig:1114` | its directory | open fails |

So the contract of every consumer is to stop. The fallback takes the error away before any of them sees it.

### From the hidden error to the client

`journal.write_prepare` -> WAL prepare write -> WAL header write (`journal.zig:1851,1907`) -> `dirty.clear`, `faulty.clear`
(`journal.zig:1952-1953`) -> `write_prepare_callback` -> `send_prepare_ok` (`replica.zig:11292-11298`) -> commit -> reply.
A replica that says prepare_ok promises that the op is durable.

## 2. Can F_FULLFSYNC fail with an I/O error on macOS, and does plain fsync hide it?

### Reported by others from Macs (`evidence/peers/field/`, read on 2026-12-24)

| Source | What was seen | Limits |
|---|---|---|
| [MacFabric/iSCSI-NVMe-TCP@5f06e28, docs/open-questions.md:974-986](https://github.com/MacFabric/iSCSI-NVMe-TCP/blob/5f06e2813503ce540ee71ccabe3a43e5ecac3362/docs/open-questions.md#L974-L986), measured 2026-11-09 | macOS 27.2, **APFS**: a write plus `F_FULLFSYNC` returned **EIO** when the device under it stopped answering. macOS 26.7.2, a file on an FSKit volume: `write` succeeded, `F_FULLFSYNC` returned **EIO** | Under APFS the I/Os that failed were two reads, not the flush command. With the older disk image engine (`hdiutil`) the disk image layer swallowed the error, and F_FULLFSYNC returned success |
| [bogusyogi/rightkit@395389e](https://github.com/bogusyogi/rightkit/commit/395389e28fb6b1edf947542155a9b2305a8afbaa), 2026-10-09, CHANGELOG 0.3.2 | bare `F_FULLFSYNC` "failed hard with `EIO` on some external volumes under parallel writes where Node's `fsync` succeeded" | Node tries F_FULLFSYNC, F_BARRIERFSYNC, fsync (libuv `src/unix/fs.c:182-186`). One of the last two succeeded; the report does not say which. File system, drive and macOS version not stated. Nobody checked whether data was lost |
| [Bombich Software, 2026-07-07](https://bombich.com/blog/2026/07/07/disk-not-ejected-properly) | kernel log of a drive that dropped off: `(apfs) tx_flush:1194: disk9 xid 3893 sync/barrier failed: 6` | APFS learns of a failed drive flush (6 = ENXIO). This was its own transaction flush, not a caller's F_FULLFSYNC |

In these reports a failed drive flush reaches APFS, APFS returns a device error from F_FULLFSYNC, and EIO from F_FULLFSYNC is
followed by a weaker sync that succeeds. They are three separate reports by other people, and none is about TigerBeetle. No single
report shows all of it: a failed flush command, EIO from F_FULLFSYNC, and success from plain fsync on the same APFS volume.

"Not supported" is a different matter, and also real, so the fallback is needed for it: ENOTTY (exFAT on macOS 13.0,
bitcoin/bitcoin#26650, fixed in 13.1 according to chrisle/rbxport#1212; facebook/rocksdb#10757) and ENOTSUP (SMB, golang/go#64215).

Not usable: shin315/quota-station#75 (404; a search engine summarises it as "os error 5"), threads on discussions.apple.com with
`sync/barrier failed: 5` (they redirect to the support page now), chrisle/rbxport#525 (suspects EIO, the errno was not recorded).

### Apple's published sources

Read in `evidence/apple-src/`, main of 2026-12-24: xnu f6217f891ac0, hfs d1bac2f062e6, msdosfs c9f076c4e7c1,
IOStorageFamily 7edb88fbae29, smb a4320c1ed655 (its main is of 2021):

| Layer | Evidence | Result |
|---|---|---|
| fcntl | `kern_descrip.c:3872-3893`: `error = VNOP_IOCTL(vp, cmd, ...)` | the error of the file system is returned as it is |
| block layer | `IOMediaBSDClient.cpp:1827-1840,1843-1871`: `error = errnoFromReturn(media->synchronize(...))` | a failed drive flush becomes an errno |
| errno | `IOService.cpp:8363` ff. | I/O error EIO, no device ENXIO, not responding EBUSY, timeout ETIMEDOUT, unsupported ENOTSUP |
| APFS | closed source | known only from the reports above |
| FAT, kernel driver ([replaced by a user-space driver in macOS 14](https://eclecticlight.co/2024/06/26/how-file-systems-can-change-in-sequoia-with-fskit/)) | `msdosfs_vnops.c:2937-2958` | F_FULLFSYNC = fsync, then DKIOCSYNCHRONIZECACHE; **the error of the flush is returned** |
| | `msdosfs_vnops.c:1116-1164` | plain fsync never sends the flush, so it **cannot see that error** |
| | `msdosfs_vnops.c:2980-3015` has no allocate operation, the default returns ENOTSUP (`vfs_init.c:136-139`) | `tigerbeetle format` fails there (`darwin.zig:1103,1183`); only a data file that was copied there could run |
| FAT, user space (macOS 14 and later) | `msdos_appex/FATVolume.m:1821-1864,2110-2190` | can preallocate. How F_FULLFSYNC gets there is not published: **not verified** |
| HFS+ | `hfs_vnops.c:3231-3241` ignores the result of `hfs_flush`; `hfs_metasync_all` (`:3300-3327`) always returns 0 | **the kernel hides the failure itself**, TigerBeetle gets success |
| SMB | `smbfs_vnops.c:5724-5726`: ENOTSUP; plain fsync sends a flush to the server and returns its error (`:5225-5230`) | the fallback is right there and hides nothing |

Manual pages: fsync(2) "will flush all data from the host to the drive", "the drive itself may not physically write the data
to the platters for quite some time"; "Applications, such as databases, that require a strict ordering of writes should use
F_FULLFSYNC". fcntl(2) F_FULLFSYNC "Does the same thing as fsync(2) then asks the drive to flush all buffered data".

SQLite's comment says that a failure on a local file system "shouldn't be possible"; the reports and the FAT driver above
contradict that.

## 3. Trigger scenario

1. A TigerBeetle replica runs on macOS; its data file is on a volume where F_FULLFSYNC returns the failure (section 2: EIO was
   reported for APFS and for an external volume).
2. The drive accepts writes into its volatile cache, but fails the cache flush command.
3. A client sends a transfer. pwrite succeeds, F_FULLFSYNC returns EIO, plain fsync returns 0.
4. The replica acknowledges the transfer.
5. The drive loses its cache: power cut, or the drive gives up on the sectors that it could not write.

No harm if a later flush succeeds before 5 and the drive still has the sectors.

## 4. Safeguards

- A panic on any flush error exists in every consumer (section 1). It does not fire: it never gets the error.
- Replication: other replicas repair a lost WAL entry. Measured in the reproduction: it does (one faulty disk, the others up),
  but not when the replica that lost the entry is needed for the quorum of the next view.
- WAL recovery tells corrupted entries (faulty, repaired, not nacked; `replica.zig:813-823,7016-7032`). An entry that never
  reached the medium leaves the old, valid content behind, so there is nothing to detect.

## 5. What the developers know

- `0beae75f6` (2021-08-03) and `87eeb3d09` (2021-08-05): the fallback appears, "Try to use F_FULLFSYNC over fsync() when possible".
- PR #66 (merged 2022-02-18): "Darwin's fsync() syscall does not flush past the disk cache. We must use F_FULLFSYNC instead."
- PR #2090 (merged 2024-07-10): fs_sync after each write. "This does kill performance on macOS [...] but let's get correct first."
- `57f7eceaa` (PR #2615, merged 2024-12-31): adds the TODO quoted above. Neither the description nor the review mentions it.
- The same line is on upstream main on 2026-12-24.
- `docs/internals/HACKING.md:5-6`: "While at the moment only Linux is supported for production deployments, TigerBeetle also works
  on Windows and MacOS." macOS binaries are released (`docs/operating/installing.md:38-39`).
- `docs/concepts/safety.md:73-76`: "Handling fsync failures correctly is particularly hard. TigerBeetle assumes that its disk
  _will_ fail". `docs/ARCHITECTURE.md:81-83` covers data that is found corrupted although fsync returned 0. Neither says that a
  reported failure may be ignored.
- Tests: none for fs_sync, F_FULLFSYNC or a failed flush.
- Linux, for comparison: a failed fsync is reported (`linux.zig:552-570`) and `storage.zig:503` panics.

## 6. Prior reports

Searched on 2026-12-24 in tigerbeetle/tigerbeetle, issues and PRs in every state: F_FULLFSYNC, FULLFSYNC, fullfsync, fs_sync,
"dubious safety", fsync darwin, fsync macos, fsync fallback, fsync failure, fsync error, fcntl fsync, macos durability, darwin
durability, macOS data loss, external disk mac, O_DSYNC darwin, fsync swallow error, disk cache flush macOS, fsyncgate,
F_BARRIERFSYNC, darwin.zig fsync EIO, ENOTSUP fsync, mac fsync, darwin.zig TODO, and a web search. Read (the descriptions, and every
comment and review that mentions fsync, flush, fallback or durability): #60, #66, #2090, #2368, #2615, #3904, #3970. #3970 is another macOS flush bug (a callback during state sync). Raw answers:
`evidence/github/`. `specular findings lookup` (fs_sync, F_FULLFSYNC, darwin.zig): no record. No issue, PR, CVE or advisory
reports this defect. Limits: GitHub code search and private channels were not searched.

**PARTIALLY KNOWN**: the TODO at `darwin.zig:1127-1129` names the hazard. New: which errors are hidden, that the panics of all
callers are bypassed, and the consequences (acknowledged transfers lost, WALCorrupt, loss in a cluster of 3).

## 7. How others handle it

Report any failure: RocksDB, etcd, Bitcoin Core, PostgreSQL (fsync_writethrough). Fall back only for ENOTSUP: Go
(`internal/poll/fd_fsync_darwin.go`). Fall back for any error: SQLite, LevelDB. Fixed the same pattern in 2026:
clice-io/kotatsu#269, C0drMan0o0o/sediment-kv#26, freeunitorg/freeunit#529. Sources: `evidence/peers/`.
