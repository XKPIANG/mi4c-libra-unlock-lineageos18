# 技术深度复盘：小米 4c (`libra` / MSM8992) 底层逆向与排坑记录

本文记录了在不依赖小米官方解锁服务器与 Windows 工具的前提下，将小米 4c 从 MIUI 10 (Android 7.0) 免账号刷入 LineageOS 18.1 (Android 11) + TWRP 3.7.0 + Magisk v31.1 过程中发现的四个关键底层机制与逆向证据。

---

## 一、MIUI 10 `emmc_appsboot.mbn` 开机强制重锁机制（ARM32 反汇编实锤）

对比两个版本的 `emmc_appsboot.mbn`（ELF32 ARMv7，代码段加载基址 `0x0f000000`）：

| 版本 | 文件大小 | `SW_ID` 证书 | `oem unlock` 逻辑 | 开机 `read_device_info` 逻辑 |
| --- | --- | --- | --- | --- |
| **MIUI 6.1.7** | 481,220 B | `0000000000000009` | 直接设 `is_unlocked = 1`，写回 `devinfo` | 校验 `"ANDROID-BOOT!"` 后直接 `memcpy(..., 96)`，**无 Token 校验** |
| **MIUI 10 (`V10.1.1.0`)** | 529,272 B | `0000000000000009` | 校验官方 Token 后写入 `devinfo + 0xe4`（256 B） | **每次开机强制调用 `0xf009774` 验签 Token，失败即覆写 `is_unlocked = 0`！** |

### MIUI 10 开机初始化反汇编关键片段 (`0xf029de0`)

```asm
f029e00: bl      0xf02505c        ; 恒返回 r0 = 1
f029e30: bl      0xf028f90        ; 从 devinfo 分区读取结构体到 r4
f029e44: bl      0xf034210        ; memcmp(r4, "ANDROID-BOOT!", 13)
f029e50: mov     r1, #256
f029e54: add     r0, r4, #228     ; +0xe4: 256 字节官方签名 Token
f029e58: bl      0xf009774        ; Base64 解码 + RSA 公钥验签小米官方 Token
f029e5c: cmp     r0, #0
f029e64: moveq   r3, #1           ; 验签通过 -> is_unlocked = 1, is_unlock_critical = 1
f029e68: movne   r3, #0           ; 验签失败 -> 强行置 0 重锁！
f029e6c: str     r3, [r4, #0x10]  ; device.is_unlocked
f029e70: str     r3, [r4, #0xe0]  ; device.is_unlock_critical
f029e74: bl      0xf0299e4        ; write_device_info 写回存储！
```

### 结论

- 任何“先用 6.1.7 解锁，再刷完整 MIUI 10 底包（含 `emmc_appsboot.mbn`）”的操作，都会在首次开机时被 `0xf029de0` 自动重新锁死。
- 检查 6.1.7 与 MIUI 10 全部底层固件（`sbl1`/`tz`/`rpm`/`hyp`/`pmic`/`sdi`/`emmc_appsboot`）的 X.509 证书 `SW_ID` 字段，高 32 位防回滚版本均为 `00000000`（无 Anti-Rollback）。因此可以安全采用 **MIUI 10 其余底层固件 + 6.1.7 `emmc_appsboot.mbn`** 的混搭架构。

---

## 二、2016 版 MSM8992 Firehose `<erase>` 整盘抹零核弹 Bug

在分析 6.1.7 附带的 `prog_emmc_firehose_8992_ddr.mbn`（Build date: `Jan 6 2016 @ 22:05:45`）时，实测发生过如下现象：

1. 使用标准客户端执行单分区擦除命令（发送标准 XML `<erase SECTOR_SIZE_IN_BYTES="512" num_partition_sectors="131072" physical_partition_number="0" start_sector="655360"/>`）；
2. 之后对 `LBA 1`（Primary GPT）、`LBA 34`（`sbl1`）、`LBA 22578`（`aboot`）、`LBA 131072`（`modemst1`）、`LBA 262144`（`fsg`）、`LBA 917504`（`persist`）、`LBA 1048576`（`system`）以及盘尾 `Backup GPT` 进行 `<read>` 和 `<getsha256digest>` 校验，**全盘全部返回纯 `0x00`**！
3. 查看该 loader 内部字符串证实：
   ```text
   In handleErase
   Calling storage_device_erase(%d)
   Calling hotplug_dev_erase(%lld)
   ```
   该早期版本 Firehose 的 `handleErase` **完全忽略 `start_sector` 与 `num_partition_sectors`**，直接对整个 `physical_partition_number`（整颗 eMMC LUN 0）调用了 `hotplug_dev_erase`！

### 避坑铁律

- 对老款高通 Firehose 加载器，**绝对不要发送 `<erase>` XML 命令**（也不要执行 `edl.py e <partition>`）；
- 若需清空某分区，应改用 `<program>` 写入对应大小的零数据或合法空文件系统镜像；
- 若设备已被误擦全盘，只要 eMMC 硬件读写仍健康，可先通过 `<getstorageinfo physical_partition_number="0"/>` 获取 `num_partition_sectors`（如 16GB 版为 `30777344`），严格按官方 `patch0.xml` 规则重算 Primary/Backup GPT 的 `LastUsableLBA`、`BackupLBA`、`PartitionEntryLBA` 以及 Header/Entries CRC32 后写回即可完全救活。

---

## 三、6.1.7 `aboot` 引导新版 `boot.img` 报 `dtb not found` 的根因与解法

对比 MIUI 6.1.7 与 LineageOS 18.1 / TWRP 3.7.0 的 `boot.img` 头部参数：

| 镜像 | 内核格式 | `kernel_size` | `ramdisk_addr` | `dt_size` | 6.1.7 LK 能否启动 |
| --- | --- | --- | --- | --- | --- |
| **MIUI 6.1.7 `boot.img`** | 未压缩 ARM64 `Image` (`ARMd`) | 28,806,272 B | `0x02000000` | 16,039,936 B (`QCDT v3`, 53 entries) | ✅ |
| **LOS 18.1 原装 `boot.img`** | `Image.gz` (10.6 MB) + 44 附加 FDT (16.0 MB) | 26,672,437 B | `0x01000000` | `0` | ❌ `FAILED (remote: 'dtb not found')` |
| **TWRP 3.7.0 原装 `twrp.img`** | `Image.gz` + 44 附加 FDT | 26,222,573 B | `0x01000000` | `0` | ❌ `FAILED (remote: 'dtb not found')` |
| **重打包 `los_boot_qcdt.img`** | 未压缩 ARM64 `Image` (`ARMd`) | 22,989,304 B | `0x02000000` | 16,113,664 B (`QCDT v3`, 53 entries) | ✅ **直接点亮开机** |

### 三个关键转换点（[`scripts/repack_qcdt.py`](../scripts/repack_qcdt.py)）

1. **解压内核**：6.1.7 LK 没有内置 ARM64 `gzip` 解压代码，必须使用解压后的原始 `Image`（偏移 `0x38` 处为 `ARMd` 魔数）；
2. **修正 `ramdisk_addr`**：解压后的内核约 22 MB（加载于 `0x00008000` 至 `~0x01600000`），若保留原 `raddr = 0x01000000`（16 MB 处），内核会直接踩坏 ramdisk；必须改为与 6.1.7 一致的 `0x02000000`（32 MB 处）；
3. **重构 `QCDT v3` 表**：利用 `zlib.decompressobj(16 + MAX_WBITS)` 精准切分 `gzip` 流末尾的 `unused_data`，顺序提取全部 44 个原装 FDT（`0xd00dfeed`），解析每个 FDT 根节点的 `qcom,msm-id`、`qcom,board-id`、`qcom,pmic-id` 属性并展开笛卡尔积（恰好生成与 6.1.7 原厂一致的 **53 条 40 字节 QCDT v3 记录**）。

---

## 四、Android 11 无触控设备离线开启免授权 ADB 与中文的原理

查看 LineageOS 18.1 `vendor.img` 内的 `fstab.qcom` 可发现：
- `/data` 挂载参数为 `wait,check,encryptable=/dev/block/bootdevice/by-name/bk1`，**不含 `formattable`**，且 Linux 3.10.108 内核不支持新版 `mke2fs` 默认开启的 `metadata_csum`、`64bit`、`orphan_file` 特性，因此离线构造空 ext4 时必须显式关闭这三个特性（`-O ^metadata_csum,^64bit,^orphan_file -E android_sparse`）。
- Android 11 的持久属性存储于 `/data/property/persistent_properties`，采用标准 Protobuf 重复消息格式：
  ```protobuf
  message PersistentProperties {
    message PersistentPropertyRecord {
      optional string name = 1;  // tag 0x0a
      optional string value = 2; // tag 0x12
    }
    repeated PersistentPropertyRecord properties = 1; // tag 0x0a
  }
  ```
- 在 TWRP 中同步修补 `persistent_properties`（设置 `persist.sys.usb.config=mtp,adb`、`persist.sys.locale=zh-Hans-CN`、`persist.sys.timezone=Asia/Shanghai`）、`settings_global.xml`（开启 `adb_enabled=1`、`adb_allowed_connection_time=0`）并写入 `/data/misc/adb/adb_keys`（注意修复属主 `1000:2000`、权限 `0640` 与 SELinux 上下文 `u:object_r:adb_keys_file:s0`），即可实现开机零触控自动上线免授权 ADB 与简体中文界面。
