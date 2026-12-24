#!/usr/bin/env python3
"""
patch_adb_and_locale.py — 针对触摸屏损坏设备的零触控配置离线修补工具
配合 TWRP 免授权 ADB 使用：
  1. 解析并更新 Android 11 protobuf 格式的 /data/property/persistent_properties
     设置 persist.sys.usb.config=mtp,adb、persist.sys.locale、persist.sys.timezone
  2. 更新 /data/system/users/0/settings_global.xml
     启用 adb_enabled=1、development_settings_enabled=1、adb_allowed_connection_time=0

用法:
  python3 patch_adb_and_locale.py \
    --props-in persistent_properties --props-out persistent_properties.new \
    --global-in settings_global.xml --global-out settings_global.xml.new \
    --locale zh-Hans-CN --timezone Asia/Shanghai
"""
import argparse
import re


def read_varint(b: bytes, i: int):
    val, shift = 0, 0
    while True:
        c = b[i]
        i += 1
        val |= (c & 0x7F) << shift
        if not (c & 0x80):
            return val, i
        shift += 7


def encode_varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def parse_persistent_properties(data: bytes):
    props = {}
    order = []
    i = 0
    while i < len(data):
        tag, i = read_varint(data, i)
        if tag != 0x0A:
            raise ValueError(f"Unexpected protobuf tag {hex(tag)} at offset {i - 1}")
        ln, i = read_varint(data, i)
        rec = data[i : i + ln]
        i += ln
        j = 0
        k = v = ""
        while j < len(rec):
            t2, j = read_varint(rec, j)
            l2, j = read_varint(rec, j)
            s = rec[j : j + l2].decode("utf-8")
            j += l2
            if t2 == 0x0A:
                k = s
            elif t2 == 0x12:
                v = s
        if k not in props:
            order.append(k)
        props[k] = v
    return order, props


def dump_persistent_properties(order: list, props: dict) -> bytes:
    out = bytearray()
    for k in order:
        kb = k.encode("utf-8")
        vb = props[k].encode("utf-8")
        rec = b"\x0a" + encode_varint(len(kb)) + kb + b"\x12" + encode_varint(len(vb)) + vb
        out += b"\x0a" + encode_varint(len(rec)) + rec
    return bytes(out)


def patch_global_settings(xml_text: str) -> str:
    xml_text = re.sub(r'(name="adb_enabled"[^>]*value=")0(")', r"\g<1>1\g<2>", xml_text)
    ids = [int(x) for x in re.findall(r' id="(\d+)"', xml_text)]
    nid = (max(ids) + 1) if ids else 100
    for name, val in [
        ("adb_enabled", "1"),
        ("development_settings_enabled", "1"),
        ("adb_allowed_connection_time", "0"),
    ]:
        if f'name="{name}"' in xml_text:
            xml_text = re.sub(
                rf'(name="{name}"[^>]*value=")[^"]*(")', rf"\g<1>{val}\g<2>", xml_text
            )
        else:
            entry = f'  <setting id="{nid}" name="{name}" value="{val}" package="android" />\n'
            xml_text = xml_text.replace("</settings>", entry + "</settings>")
            nid += 1
    return xml_text


def main():
    ap = argparse.ArgumentParser(description="Offline patch Android 11 persistent_properties & settings_global.xml")
    ap.add_argument("--props-in", required=True)
    ap.add_argument("--props-out", required=True)
    ap.add_argument("--global-in", required=True)
    ap.add_argument("--global-out", required=True)
    ap.add_argument("--usb-config", default="mtp,adb")
    ap.add_argument("--locale", default="zh-Hans-CN")
    ap.add_argument("--timezone", default="Asia/Shanghai")
    args = ap.parse_args()

    raw = open(args.props_in, "rb").read()
    order, props = parse_persistent_properties(raw)
    updates = {
        "persist.sys.usb.config": args.usb_config,
        "persist.sys.locale": args.locale,
        "persist.sys.timezone": args.timezone,
    }
    for k, v in updates.items():
        if k not in props:
            order.append(k)
        props[k] = v

    new_raw = dump_persistent_properties(order, props)
    # Round-trip sanity check
    _, verify = parse_persistent_properties(new_raw)
    for k, v in updates.items():
        assert verify[k] == v
    open(args.props_out, "wb").write(new_raw)

    xml_in = open(args.global_in, "r", encoding="utf-8").read()
    xml_out = patch_global_settings(xml_in)
    assert 'name="adb_enabled" value="1"' in xml_out
    open(args.global_out, "w", encoding="utf-8").write(xml_out)

    print(f"[OK] Patched persistent_properties ({len(new_raw)} B) and settings_global.xml")


if __name__ == "__main__":
    main()
