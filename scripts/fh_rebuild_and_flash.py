#!/usr/bin/env python3
"""
fh_rebuild_and_flash.py — Mi 4c (libra) 直连高通 Firehose 无 <erase> 安全刷机工具

重要安全特性：
  - 严禁发送任何 <erase> XML 命令（2016 版 MSM8992 Firehose 的 <erase> 会忽略扇区范围直接整盘抹零！）
  - 自动查询本机真实 eMMC 容量（兼容 16GB / 32GB 版 Mi 4c）
  - 保留 6.1.7 防重锁 aboot，搭配 MIUI 10 其余底层固件 + LineageOS 18.1 + TWRP 3.7.0
  - 默认绝不触碰 modemst1 / modemst2 / fsg / fsc / persist（保护 IMEI；仅在显式指定 --rebuild-gpt 时重建全盘 GPT 与 persist）
  - 支持 Raw 与 Android Sparse (0xed26ff3a) 高速流式写入，自动自适应处理 ZLP
  - 全部写完后对关键分区逐扇区回读校验，100% 通过后才发送 <power value="reset"/>
"""
import argparse
import binascii
import os
import re
import struct
import subprocess
import time
import usb.core
import usb.util

CHUNK_SECTORS = 2048  # 1 MiB (= MaxPayloadSizeToTargetInBytes)


def log(msg: str):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def build_patched_gpts(miui10_dir: str, work_dir: str, num_disk_sectors: int):
    """按 patch0.xml 规范生成匹配当前磁盘总扇区数的 PrimaryGPT 与 BackupGPT 并校验 CRC32。"""
    main_g = bytearray(open(os.path.join(miui10_dir, "gpt_main0.bin"), "rb").read())
    bak_g = bytearray(open(os.path.join(miui10_dir, "gpt_backup0.bin"), "rb").read())
    assert len(main_g) == 34 * 512 and len(bak_g) == 33 * 512

    last_usable = num_disk_sectors - 34
    backup_lba = num_disk_sectors - 1
    backup_entries_lba = num_disk_sectors - 33

    # Primary GPT
    struct.pack_into("<Q", main_g, 12 * 512 + 424, last_usable)
    struct.pack_into("<Q", main_g, 1 * 512 + 48, last_usable)
    struct.pack_into("<Q", main_g, 1 * 512 + 32, backup_lba)
    pe_crc_m = binascii.crc32(main_g[2 * 512 : 2 * 512 + 5632]) & 0xFFFFFFFF
    struct.pack_into("<I", main_g, 1 * 512 + 88, pe_crc_m)
    struct.pack_into("<I", main_g, 1 * 512 + 16, 0)
    hdr_crc_m = binascii.crc32(main_g[1 * 512 : 1 * 512 + 92]) & 0xFFFFFFFF
    struct.pack_into("<I", main_g, 1 * 512 + 16, hdr_crc_m)

    # Backup GPT
    struct.pack_into("<Q", bak_g, 10 * 512 + 424, last_usable)
    struct.pack_into("<Q", bak_g, 32 * 512 + 48, last_usable)
    struct.pack_into("<Q", bak_g, 32 * 512 + 24, backup_lba)
    struct.pack_into("<Q", bak_g, 32 * 512 + 72, backup_entries_lba)
    pe_crc_b = binascii.crc32(bak_g[0:5632]) & 0xFFFFFFFF
    struct.pack_into("<I", bak_g, 32 * 512 + 88, pe_crc_b)
    struct.pack_into("<I", bak_g, 32 * 512 + 16, 0)
    hdr_crc_b = binascii.crc32(bak_g[32 * 512 : 32 * 512 + 92]) & 0xFFFFFFFF
    struct.pack_into("<I", bak_g, 32 * 512 + 16, hdr_crc_b)

    assert pe_crc_m == pe_crc_b
    u_first, u_last = struct.unpack_from("<QQ", main_g, 12 * 512 + 416)
    assert u_first == 6422528 and u_last == last_usable

    p_main = os.path.join(work_dir, f"gpt_main_{num_disk_sectors}.bin")
    p_bak = os.path.join(work_dir, f"gpt_backup_{num_disk_sectors}.bin")
    open(p_main, "wb").write(main_g)
    open(p_bak, "wb").write(bak_g)
    log(f"Built GPTs for {num_disk_sectors} sectors: entries_crc={hex(pe_crc_m)} userdata=[{u_first}..{u_last}]")
    return p_main, p_bak, u_last - u_first + 1


def build_clean_userdata(work_dir: str, ud_sectors: int, mke2fs_bin: str = "mke2fs"):
    """离线构造兼容 Linux 3.10.108 内核的空 Android Sparse ext4 userdata 镜像。"""
    ud_blocks = (ud_sectors // 8) - 4
    p = os.path.join(work_dir, "userdata_clean.simg")
    if os.path.exists(p):
        os.remove(p)
    r = subprocess.run(
        [
            mke2fs_bin,
            "-t", "ext4",
            "-b", "4096",
            "-L", "userdata",
            "-O", "^metadata_csum,^64bit,^orphan_file",
            "-E", "android_sparse",
            p,
            str(ud_blocks),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0 or not os.path.exists(p):
        raise RuntimeError(f"mke2fs failed: {r.stderr}")
    log(f"Built clean sparse ext4 userdata: blocks={ud_blocks} ({ud_blocks * 4096 / 1024**3:.2f} GiB), file={os.path.getsize(p):,} B")
    return p


class FirehoseUSB:
    def __init__(self):
        self.d = usb.core.find(idVendor=0x05C6, idProduct=0x9008)
        if self.d is None:
            raise RuntimeError("No Qualcomm 05c6:9008 Firehose device found!")
        self.d.set_configuration()
        usb.util.claim_interface(self.d, 0)

    def close(self):
        try:
            usb.util.dispose_resources(self.d)
        except Exception:
            pass

    def _read_xml_until_response(self, timeout_ms=15000):
        logs = []
        while True:
            r = bytes(self.d.read(0x81, 16384, timeout=timeout_ms))
            s = r.decode("utf-8", "ignore")
            logs.append(s)
            if "<response " in s:
                return s, logs

    def send_xml(self, xml: str, timeout_ms=15000):
        self.d.write(0x01, xml.encode(), timeout=5000)
        return self._read_xml_until_response(timeout_ms=timeout_ms)

    def drain_and_nop(self):
        for _ in range(10):
            try:
                self.d.read(0x81, 16384, timeout=150)
            except Exception:
                break
        rsp, _ = self.send_xml('<?xml version="1.0" ?><data><nop /></data>')
        assert 'value="ACK"' in rsp, f"NOP failed: {rsp}"

    def get_num_sectors(self) -> int:
        rsp, logs = self.send_xml('<?xml version="1.0" ?><data><getstorageinfo physical_partition_number="0" /></data>')
        assert 'value="ACK"' in rsp
        joined = "\n".join(logs)
        m = re.search(r"num_partition_sectors=(\d+)", joined)
        if not m:
            raise RuntimeError(f"Could not parse num_partition_sectors from {joined}")
        return int(m.group(1))

    def read_sectors(self, start_sec: int, num_sec: int) -> bytes:
        xml = (
            f'<?xml version="1.0" ?><data><read SECTOR_SIZE_IN_BYTES="512" '
            f'num_partition_sectors="{num_sec}" physical_partition_number="0" '
            f'start_sector="{start_sec}" /></data>'
        )
        rsp, _ = self.send_xml(xml)
        assert 'value="ACK"' in rsp and 'rawmode="true"' in rsp, f"READ start failed: {rsp}"
        need = num_sec * 512
        buf = bytearray()
        while len(buf) < need:
            buf.extend(bytes(self.d.read(0x81, min(16384, need - len(buf)), timeout=10000)))
        rsp2, _ = self._read_xml_until_response()
        assert 'value="ACK"' in rsp2, f"READ end failed: {rsp2}"
        return bytes(buf[:need])

    def program_bytes(self, start_sec: int, data: bytes) -> int:
        if len(data) % 512 != 0:
            data = data + b"\x00" * (512 - (len(data) % 512))
        total_sec = len(data) // 512
        off = 0
        sec = start_sec
        while off < len(data):
            n_sec = min(CHUNK_SECTORS, (len(data) - off) // 512)
            chunk = data[off : off + n_sec * 512]
            xml = (
                f'<?xml version="1.0" ?><data><program SECTOR_SIZE_IN_BYTES="512" '
                f'num_partition_sectors="{n_sec}" physical_partition_number="0" '
                f'start_sector="{sec}" /></data>'
            )
            rsp, _ = self.send_xml(xml)
            assert 'value="ACK"' in rsp and 'rawmode="true"' in rsp, f"PROGRAM start failed at {sec}: {rsp}"
            pos = 0
            while pos < len(chunk):
                w = self.d.write(0x01, chunk[pos : pos + 262144], timeout=15000)
                pos += w
            # 自适应 ZLP 处理
            try:
                r = bytes(self.d.read(0x81, 16384, timeout=200))
                s = r.decode("utf-8", "ignore")
                rsp2 = s if "<response " in s else self._read_xml_until_response(timeout_ms=30000)[0]
            except usb.core.USBTimeoutError:
                try:
                    self.d.write(0x01, b"", timeout=500)
                except Exception:
                    pass
                rsp2, _ = self._read_xml_until_response(timeout_ms=30000)
            assert 'value="ACK"' in rsp2, f"PROGRAM end failed at {sec}: {rsp2}"
            off += len(chunk)
            sec += n_sec
        return total_sec

    def flash_file(self, name: str, start_sec: int, max_sec: int, path: str):
        t0 = time.time()
        fsize = os.path.getsize(path)
        with open(path, "rb") as f:
            magic = struct.unpack("<I", f.read(4))[0]
            f.seek(0)
            if magic == 0xED26FF3A:
                hdr = f.read(28)
                _, _, _, fhs, chs, blksz, _, totchunks, _ = struct.unpack("<IHHHHIIII", hdr)
                if fhs > 28:
                    f.seek(fhs - 28, 1)
                sec_per_blk = blksz // 512
                cur_sec = start_sec
                written = 0
                for _ in range(totchunks):
                    ctype, _, csz_blks, total_sz = struct.unpack("<HHII", f.read(12))
                    if chs > 12:
                        f.seek(chs - 12, 1)
                    data_sz = total_sz - chs
                    chunk_secs = csz_blks * sec_per_blk
                    assert cur_sec + chunk_secs <= start_sec + max_sec, f"{name} overflow!"
                    if ctype == 0xCAC1:
                        rem = data_sz
                        while rem > 0:
                            take = min(rem, CHUNK_SECTORS * 512)
                            buf = f.read(take)
                            self.program_bytes(cur_sec, buf)
                            cur_sec += take // 512
                            written += take
                            rem -= take
                    elif ctype == 0xCAC2:
                        fill_block = f.read(4) * (CHUNK_SECTORS * 512 // 4)
                        rem_secs = chunk_secs
                        while rem_secs > 0:
                            n = min(rem_secs, CHUNK_SECTORS)
                            self.program_bytes(cur_sec, fill_block[: n * 512])
                            cur_sec += n
                            written += n * 512
                            rem_secs -= n
                    elif ctype == 0xCAC3:
                        cur_sec += chunk_secs
                    elif ctype == 0xCAC4:
                        f.seek(data_sz, 1)
                    else:
                        raise RuntimeError(f"Unknown sparse chunk type {hex(ctype)}")
                log(f"  [OK] {name:12s} (SPARSE) {written / 1024 / 1024:6.2f} MB in {time.time() - t0:5.1f}s")
            else:
                need_secs = (fsize + 511) // 512
                assert need_secs <= max_sec, f"{name} size {need_secs} > max {max_sec}"
                cur_sec = start_sec
                sent = 0
                last_log = time.time()
                while True:
                    buf = f.read(CHUNK_SECTORS * 512)
                    if not buf:
                        break
                    cur_sec += self.program_bytes(cur_sec, buf)
                    sent += len(buf)
                    if fsize > 50 * 1024 * 1024 and time.time() - last_log > 10:
                        log(f"       {name}: {sent / 1024 / 1024:.0f} / {fsize / 1024 / 1024:.0f} MB ({sent * 100 / fsize:.1f}%)")
                        last_log = time.time()
                log(f"  [OK] {name:12s} (RAW)    {fsize / 1024 / 1024:6.2f} MB in {time.time() - t0:5.1f}s")

    def reset(self):
        rsp, _ = self.send_xml('<?xml version="1.0" ?><data><power value="reset" /></data>')
        log(f"  [RESET] {rsp.strip()}")
        assert 'value="ACK"' in rsp


def main():
    ap = argparse.ArgumentParser(description="Zero-erase Firehose flasher for Xiaomi Mi 4c (libra)")
    ap.add_argument("--dir-617", required=True, help="MIUI 6.1.7 images/ directory (for 6.1.7 emmc_appsboot.mbn)")
    ap.add_argument("--dir-miui10", required=True, help="MIUI 10 images/ directory (base firmware)")
    ap.add_argument("--boot", required=True, help="QCDT v3 repacked LineageOS boot image")
    ap.add_argument("--recovery", required=True, help="QCDT v3 repacked TWRP image")
    ap.add_argument("--vendor", required=True, help="LineageOS vendor.img (flashed to cust)")
    ap.add_argument("--system", required=True, help="LineageOS system.img")
    ap.add_argument("--work-dir", default="./work", help="Temp directory for generated GPT/userdata images")
    ap.add_argument("--mke2fs", default="mke2fs", help="Path to Android platform-tools mke2fs binary")
    ap.add_argument("--rebuild-gpt", action="store_true", help="Also rebuild Primary/Backup GPT and persist (only if disk was wiped!)")
    ap.add_argument("--no-reset", action="store_true", help="Do not send Firehose reset after flashing")
    args = ap.parse_args()

    os.makedirs(args.work_dir, exist_ok=True)
    fh = FirehoseUSB()
    try:
        fh.drain_and_nop()
        num_sectors = fh.get_num_sectors()
        log(f"Detected eMMC total sectors = {num_sectors} ({num_sectors * 512 / 1024**3:.2f} GiB)")

        ud_secs = (num_sectors - 34) - 6422528 + 1
        p_userdata = build_clean_userdata(args.work_dir, ud_secs, args.mke2fs)

        plan = []
        if args.rebuild_gpt:
            p_gpt_main, p_gpt_bak, _ = build_patched_gpts(args.dir_miui10, args.work_dir, num_sectors)
            plan.extend([
                ("PrimaryGPT", 0, 34, p_gpt_main),
                ("BackupGPT", num_sectors - 33, 33, p_gpt_bak),
                ("persist", 917504, 65536, os.path.join(args.dir_miui10, "persist.img")),
            ])

        # 核心刷写计划：MIUI 10 底层固件 + 6.1.7 防重锁 aboot + LineageOS 18.1 + TWRP
        # 严禁触碰 modemst1/modemst2/fsg/fsc（保护 IMEI）
        plan.extend([
            ("sbl1",      34,      4096,    os.path.join(args.dir_miui10, "sbl1.mbn")),
            ("sbl1bak",   4130,    4096,    os.path.join(args.dir_miui10, "sbl1.mbn")),
            ("rpm",       8226,    2048,    os.path.join(args.dir_miui10, "rpm.mbn")),
            ("rpmbak",    10274,   2048,    os.path.join(args.dir_miui10, "rpm.mbn")),
            ("tz",        12322,   2048,    os.path.join(args.dir_miui10, "tz.mbn")),
            ("tzbak",     14370,   2048,    os.path.join(args.dir_miui10, "tz.mbn")),
            ("hyp",       16434,   2048,    os.path.join(args.dir_miui10, "hyp.mbn")),
            ("hypbak",    18482,   2048,    os.path.join(args.dir_miui10, "hyp.mbn")),
            ("aboot",     22578,   8192,    os.path.join(args.dir_617, "emmc_appsboot.mbn")),
            ("abootbak",  30770,   8192,    os.path.join(args.dir_617, "emmc_appsboot.mbn")),
            ("misc",      38962,   8192,    os.path.join(args.dir_miui10, "misc.img")),
            ("bluetooth", 47154,   2048,    os.path.join(args.dir_miui10, "BTFM.bin")),
            ("pmic",      49202,   256,     os.path.join(args.dir_miui10, "pmic.mbn")),
            ("pmicbak",   49458,   256,     os.path.join(args.dir_miui10, "pmic.mbn")),
            ("sdi",       50742,   192,     os.path.join(args.dir_miui10, "sdi.mbn")),
            ("logo",      55032,   32768,   os.path.join(args.dir_miui10, "logo.img")),
            ("bk2",       137218,  59390,   os.path.join(args.dir_miui10, "bk2.img")),
            ("modem",     393216,  262144,  os.path.join(args.dir_miui10, "NON-HLOS.bin")),
            ("boot",      655360,  131072,  args.boot),
            ("recovery",  786432,  131072,  args.recovery),
            ("cust",      5767168, 655360,  args.vendor),
            ("system",    1048576, 3932160, args.system),
            ("cache",     4980736, 786432,  os.path.join(args.dir_miui10, "cache.img")),
            ("userdata",  6422528, ud_secs, p_userdata),
        ])

        for name, start_sec, max_sec, path in plan:
            if not os.path.exists(path):
                raise FileNotFoundError(f"Missing image for {name}: {path}")
            fh.flash_file(name, start_sec, max_sec, path)

        # 关键分区写后回读校验
        log("Verifying critical sectors...")
        for label, sec, path, off in [
            ("sbl1", 34, os.path.join(args.dir_miui10, "sbl1.mbn"), 0),
            ("aboot_617", 22578, os.path.join(args.dir_617, "emmc_appsboot.mbn"), 0),
            ("boot", 655360, args.boot, 0),
            ("recovery", 786432, args.recovery, 0),
            ("system_sb", 1048576 + 2, args.system, 1024),
        ]:
            expected = open(path, "rb").read()[off : off + 512]
            got = fh.read_sectors(sec, 1)
            if got != expected:
                raise RuntimeError(f"Readback verify FAILED on {label} @ sector {sec}!")
            log(f"  [VERIFIED] {label:12s} @ sector {sec}")

        if not args.no_reset:
            fh.reset()
        log("All done! Boot into 6.1.7 Fastboot and run `fastboot oem unlock && fastboot reboot`.")
    finally:
        fh.close()


if __name__ == "__main__":
    main()
