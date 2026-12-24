#!/usr/bin/env python3
"""
repack_qcdt.py — 无损重打包 Android boot.img / recovery.img（如 LineageOS 18.1 / TWRP 3.7.0）
为 Xiaomi Mi 4c (libra) MIUI 6.1.7 LK (Lollipop aboot) 原生支持的格式：
  1. 解压 Image.gz-dtb 中的 gzip 压缩内核 -> 纯未压缩 ARM64 Linux Image (magic: b'ARMd')
  2. 将 ramdisk 加载地址调整为 0x02000000（防止 ~22MB 未压缩内核覆盖位于 0x01000000 的 ramdisk）
  3. 从内核末尾提取原装全部 FDT (DTB)，解析 qcom,msm-id / qcom,board-id / qcom,pmic-id，
     按高通 dtbTool 规范打包为独立 QCDT v3 dt.img 段

用法:
  python3 repack_qcdt.py --input boot.img --output boot_qcdt.img
  python3 repack_qcdt.py --input twrp.img --output twrp_qcdt.img
"""
import argparse
import hashlib
import os
import struct
import zlib


def align(val: int, page_size: int) -> int:
    return (val + page_size - 1) & ~(page_size - 1)


def parse_fdt_root_props(fdt: bytes) -> dict:
    """纯 Python FDT 解析器：提取根节点 '/' 的 qcom,msm-id / qcom,board-id / qcom,pmic-id。"""
    magic, totalsize, off_dt_struct, off_dt_strings = struct.unpack_from(">4I", fdt, 0)
    if magic != 0xD00DFEED:
        raise ValueError(f"Invalid FDT magic: {hex(magic)}")

    pos = off_dt_struct
    depth = 0
    props = {}
    while pos < totalsize:
        tok = struct.unpack_from(">I", fdt, pos)[0]
        pos += 4
        if tok == 1:  # FDT_BEGIN_NODE
            end = fdt.index(b"\x00", pos)
            pos = (end + 4) & ~3
            depth += 1
            if depth > 1:
                break
        elif tok == 2:  # FDT_END_NODE
            depth -= 1
            if depth == 0:
                break
        elif tok == 3:  # FDT_PROP
            plen, nameoff = struct.unpack_from(">II", fdt, pos)
            pos += 8
            val = fdt[pos : pos + plen]
            pos = (pos + plen + 3) & ~3
            if depth == 1:
                nend = fdt.index(b"\x00", off_dt_strings + nameoff)
                pname = fdt[off_dt_strings + nameoff : nend].decode("ascii", "ignore")
                if pname in ("qcom,msm-id", "qcom,board-id", "qcom,pmic-id"):
                    props[pname] = struct.unpack(f">{plen // 4}I", val)
        elif tok == 4:  # FDT_NOP
            pass
        elif tok == 9:  # FDT_END
            break
        else:
            break
    return props


def build_qcdt_v3(fdt_list: list, page_size: int = 4096):
    """按高通 QCDT v3 格式（每条记录 40 字节）打包全部 FDT。"""
    entries = []
    for idx, fdt in enumerate(fdt_list):
        props = parse_fdt_root_props(fdt)
        msm = props.get("qcom,msm-id", ())
        brd = props.get("qcom,board-id", ())
        pmic = props.get("qcom,pmic-id", (0, 0, 0, 0))

        msm_pairs = [(msm[i], msm[i + 1]) for i in range(0, len(msm) - 1, 2)] or [(0, 0)]
        brd_pairs = [(brd[i], brd[i + 1]) for i in range(0, len(brd) - 1, 2)] or [(0, 0)]
        pmic_quads = [
            tuple(pmic[i : i + 4]) for i in range(0, len(pmic), 4) if len(pmic[i : i + 4]) == 4
        ] or [(0, 0, 0, 0)]

        for plat_id, soc_rev in msm_pairs:
            for var_id, sub_id in brd_pairs:
                for p0, p1, p2, p3 in pmic_quads:
                    entries.append((plat_id, var_id, sub_id, soc_rev, p0, p1, p2, p3, idx))

    hdr_size = align(12 + len(entries) * 40 + 4, page_size)
    fdt_offsets = []
    cur = hdr_size
    for fdt in fdt_list:
        asize = align(len(fdt), page_size)
        fdt_offsets.append((cur, asize))
        cur += asize

    out = bytearray(cur)
    struct.pack_into("<4sII", out, 0, b"QCDT", 3, len(entries))
    off = 12
    for plat_id, var_id, sub_id, soc_rev, p0, p1, p2, p3, idx in entries:
        foff, fsize = fdt_offsets[idx]
        struct.pack_into(
            "<10I", out, off, plat_id, var_id, sub_id, soc_rev, p0, p1, p2, p3, foff, fsize
        )
        off += 40
    struct.pack_into("<I", out, off, 0)
    for idx, fdt in enumerate(fdt_list):
        foff, _ = fdt_offsets[idx]
        out[foff : foff + len(fdt)] = fdt

    return bytes(out), len(entries)


def extract_kernel_and_fdts(kdata: bytes):
    """解压 Image.gz 并从末尾提取全部附加 FDT blob。"""
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    uncomp_kernel = dec.decompress(kdata)
    if uncomp_kernel[56:60] != b"ARMd":
        raise RuntimeError("Decompressed kernel does not have ARM64 'ARMd' magic!")
    tail = dec.unused_data
    fdts = []
    pos = 0
    while pos + 8 <= len(tail):
        if tail[pos : pos + 4] == b"\xd0\x0d\xfe\xed":
            tsize = struct.unpack_from(">I", tail, pos + 4)[0]
            fdts.append(tail[pos : pos + tsize])
            pos += tsize
        else:
            pos += 1
    if not fdts:
        raise RuntimeError("No appended FDT blobs found after gzip kernel stream!")
    return uncomp_kernel, fdts


def repack_boot_image(in_path: str, out_path: str, custom_kernel_dtb: str = None):
    raw = open(in_path, "rb").read()
    magic, ksz, kaddr, rsz, raddr, ssz, saddr, tags, pgsz, dt_sz, _ = struct.unpack_from(
        "<8s10I", raw, 0
    )
    if magic != b"ANDROID!":
        raise RuntimeError(f"Not a valid Android boot image: {magic!r}")

    name = raw[48:64]
    cmdline = raw[64:576]
    extra_cmdline = raw[608:1632]

    k_off = pgsz
    r_off = k_off + align(ksz, pgsz)
    s_off = r_off + align(rsz, pgsz)

    kdata = open(custom_kernel_dtb, "rb").read() if custom_kernel_dtb else raw[k_off : k_off + ksz]
    rdata = raw[r_off : r_off + rsz]
    sdata = raw[s_off : s_off + ssz]

    uncomp_kernel, fdts = extract_kernel_and_fdts(kdata)
    dt_img, entry_cnt = build_qcdt_v3(fdts, pgsz)

    # 与 MIUI 6.1.7 官方 boot.img 内存布局保持一致
    new_kaddr = 0x00008000
    new_raddr = 0x02000000
    new_saddr = 0x00F00000
    new_tags = 0x00000100

    sha = hashlib.sha1()
    for part in (uncomp_kernel, rdata, sdata, dt_img):
        sha.update(part)
        sha.update(struct.pack("<I", len(part)))
    img_id = sha.digest() + b"\x00" * 12

    hdr = bytearray(pgsz)
    struct.pack_into(
        "<8s10I",
        hdr,
        0,
        b"ANDROID!",
        len(uncomp_kernel),
        new_kaddr,
        len(rdata),
        new_raddr,
        len(sdata),
        new_saddr,
        new_tags,
        pgsz,
        len(dt_img),
        0,
    )
    hdr[48:64] = name
    hdr[64:576] = cmdline
    hdr[576:608] = img_id
    hdr[608:1632] = extra_cmdline

    def pad(buf: bytes) -> bytes:
        rem = len(buf) % pgsz
        return buf if rem == 0 else buf + b"\x00" * (pgsz - rem)

    out_bytes = bytes(hdr) + pad(uncomp_kernel) + pad(rdata) + pad(sdata) + pad(dt_img)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(out_bytes)

    print(f"[OK] {in_path} -> {out_path}")
    print(
        f"     uncompressed ARM64 Image: {len(uncomp_kernel):,} B | ramdisk: {len(rdata):,} B | "
        f"QCDT v3: {len(dt_img):,} B ({len(fdts)} FDTs, {entry_cnt} entries)"
    )
    print(f"     total: {len(out_bytes) / 1024 / 1024:.2f} MB | raddr: {hex(new_raddr)}")


def main():
    ap = argparse.ArgumentParser(
        description="Repack appended Image.gz-dtb boot/recovery image into Mi 4c 6.1.7 LK QCDT v3 format"
    )
    ap.add_argument("-i", "--input", required=True, help="Source boot.img or twrp.img")
    ap.add_argument("-o", "--output", required=True, help="Output QCDT v3 image path")
    ap.add_argument(
        "-k",
        "--kernel-dtb",
        default=None,
        help="Optional replacement Image.gz-dtb file (e.g. from AnyKernel3 zip)",
    )
    args = ap.parse_args()
    repack_boot_image(args.input, args.output, args.kernel_dtb)


if __name__ == "__main__":
    main()
