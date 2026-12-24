#!/usr/bin/env python3
"""
edl_sahara_connect.py — macOS 无侵入式高通 9008 (EDL) 监听与干净 Sahara v2 握手工具
核心原则：
  1. 绝不使用 pyusb 轮询探测 05c6:9008 端点（避免偷吃设备唯一的 48 字节 Sahara HELLO 包）
  2. 通过只读 ioreg 监测 QHSUSB__BULK 的 IOKit Object ID 变化，毫秒级触发原生 Sahara v2 握手
  3. 上传 Firehose loader 后先读空开机横幅，再只发一次 SkipStorageInit="0" 完成干净的 eMMC 初始化
     （避免某些 edl 客户端超时误发 SkipStorageInit="1" 导致 eMMC 句柄异常）

用法:
  DYLD_LIBRARY_PATH=/opt/homebrew/lib python3 edl_sahara_connect.py --loader /path/to/prog_emmc_firehose_8992_ddr.mbn
  (可选 --immediate 直接对当前刚上电的 9008 设备执行握手)
"""
import argparse
import re
import struct
import subprocess
import time
import usb.core
import usb.util


def get_qhsusb_id():
    """纯只读读取当前 QHSUSB__BULK 的 IOKit Object ID，不触碰任何 USB 端点。"""
    out = subprocess.check_output(
        ["ioreg", "-p", "IOUSB", "-l", "-w", "0"],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=5,
    )
    m = re.search(r"QHSUSB__BULK@\w+\s+<class\s+\w+,\s+id\s+(0x[0-9a-fA-F]+)", out)
    return m.group(1) if m else None


def sahara_upload_and_configure(loader_path: str):
    loader = open(loader_path, "rb").read()
    d = usb.core.find(idVendor=0x05C6, idProduct=0x9008)
    if d is None:
        raise RuntimeError("No Qualcomm 05c6:9008 device found!")

    d.set_configuration()
    usb.util.claim_interface(d, 0)
    try:
        # 1. 读取 Sahara HELLO (48 bytes)
        hello = bytes(d.read(0x81, 4096, timeout=3000))
        cmd, length, ver, min_ver, max_pkt, mode = struct.unpack_from("<6I", hello, 0)
        print(f"[Sahara] HELLO: cmd={cmd} len={length} ver={ver} mode={mode}")
        if cmd != 1:
            raise RuntimeError(f"Expected SAHARA_HELLO (1), got {cmd}")

        # 2. 回复 HELLO_RSP (mode=0: Image Transfer Pending)
        rsp = struct.pack("<12I", 2, 48, 2, 1, 0, 0, 0, 0, 0, 0, 0, 0)
        d.write(0x01, rsp, timeout=3000)

        # 3. 按需切片传输 Firehose loader
        chunks = 0
        while True:
            pkt = bytes(d.read(0x81, 4096, timeout=5000))
            pcmd, _ = struct.unpack_from("<2I", pkt, 0)
            if pcmd == 3:  # READ_DATA (32-bit)
                _, offset, dlen = struct.unpack_from("<3I", pkt, 8)
                d.write(0x01, loader[offset : offset + dlen], timeout=5000)
                chunks += 1
            elif pcmd == 4:  # END_IMAGE_TX
                img_id, status = struct.unpack_from("<2I", pkt, 8)
                print(f"[Sahara] END_IMAGE_TX: chunks={chunks} img_id={img_id} status={status}")
                if status != 0:
                    raise RuntimeError(f"Sahara END_IMAGE_TX failed with status={status}")
                break
            else:
                raise RuntimeError(f"Unexpected Sahara cmd {pcmd}")

        # 4. 发送 DONE 并等待 DONE_RSP
        d.write(0x01, struct.pack("<2I", 5, 8), timeout=3000)
        done_rsp = bytes(d.read(0x81, 4096, timeout=5000))
        print(f"[Sahara] DONE_RSP: {struct.unpack_from('<3I', done_rsp, 0)}")
        time.sleep(0.5)

        # 5. 先排空 Firehose 主动发出的启动横幅 XML
        for _ in range(8):
            try:
                banner = bytes(d.read(0x81, 16384, timeout=800)).decode("utf-8", "ignore").strip()
                if banner:
                    print("[Firehose Banner]", banner.replace("\n", " "))
            except usb.core.USBTimeoutError:
                break

        # 6. 发送一次标准的 SkipStorageInit="0" configure 并确认 ACK
        cfg_xml = (
            '<?xml version="1.0" ?><data><configure MemoryName="eMMC" Verbose="0" '
            'AlwaysValidate="0" MaxDigestTableSizeInBytes="8192" '
            'MaxPayloadSizeToTargetInBytes="1048576" ZlpAwareHost="1" SkipStorageInit="0" /></data>'
        )
        d.write(0x01, cfg_xml.encode(), timeout=3000)
        while True:
            r = bytes(d.read(0x81, 16384, timeout=15000)).decode("utf-8", "ignore").strip()
            print("[Firehose CFG]", r.replace("\n", " "))
            if "<response " in r:
                if 'value="ACK"' not in r:
                    raise RuntimeError(f"Firehose configure NAK: {r}")
                break

        # 7. 查询存储容量确认 eMMC 就绪
        d.write(0x01, b'<?xml version="1.0" ?><data><getstorageinfo physical_partition_number="0" /></data>', timeout=3000)
        while True:
            r = bytes(d.read(0x81, 16384, timeout=10000)).decode("utf-8", "ignore").strip()
            print("[StorageInfo]", r.replace("\n", " "))
            if "<response " in r:
                break
        print("\n[SUCCESS] Firehose loader loaded & eMMC initialized cleanly!")
    finally:
        usb.util.dispose_resources(d)


def main():
    ap = argparse.ArgumentParser(description="Non-intrusive macOS EDL Sahara listener & loader uploader")
    ap.add_argument("--loader", required=True, help="Path to prog_emmc_firehose_8992_ddr.mbn")
    ap.add_argument("--immediate", action="store_true", help="Connect immediately without waiting for USB replug")
    args = ap.parse_args()

    if args.immediate:
        sahara_upload_and_configure(args.loader)
        return

    old_id = get_qhsusb_id()
    print(f"[Wait] Current QHSUSB__BULK IOKit id = {old_id}. Waiting for power-cycle / USB replug...")
    while True:
        cur_id = get_qhsusb_id()
        if cur_id is not None and cur_id != old_id:
            print(f"[Detected] New QHSUSB__BULK id={cur_id}! Starting Sahara handshake...")
            sahara_upload_and_configure(args.loader)
            return
        elif cur_id is None and old_id is not None:
            print("[Wait] USB unplugged, waiting for plug-in...")
            old_id = None
        time.sleep(0.15)


if __name__ == "__main__":
    main()
