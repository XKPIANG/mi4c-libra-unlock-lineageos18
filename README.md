# 小米 4c（Mi 4c / `libra`）免小米账号解锁 Bootloader + 刷入 LineageOS 18.1 + 免触控 ADB & Magisk Root 全流程攻略

> 针对已升级到 Android 7.0 / MIUI 10（`V10.1.1.0.NXKCNFI`）、**未解锁 BL、无小米账号绑定权限、甚至触摸屏已失灵**的小米 4c（`libra`，MSM8992），在 **macOS（无需 Windows / MiFlash）** 下完成：
>
> - **免账号、免等待 7 天**永久解锁 Bootloader；
> - 破解「6.1.7 解锁后升级 MIUI 10 底包必然重锁 BL」的死循环；
> - 通过原创 **QCDT v3 重打包工具**，让 2015 年的 `6.1.7 aboot` 直接点亮 **2026 年的 LineageOS 18.1（Android 11）** 与 **TWRP 3.7.0**；
> - 针对**触摸屏损坏设备**，全程免触控完成 **免授权 ADB 永久开启 + 简体中文切换 + Magisk v31.1 Root 授权**。

---

## 核心技术突破（为什么普通教程会失败）

1. **MIUI 10 的 `aboot` 每次开机都会校验小米官方解锁 Token 并强制重锁**
   - 反汇编 `V10.1.1.0.NXKCNFI` 的 `emmc_appsboot.mbn`（详见 [技术深度复盘](docs/TECHNICAL_DEEP_DIVE.md)）证实：它在开机初始化时恒定对 `devinfo + 0xe4` 处的 256 字节官方签名 Token 做 RSA 验签；无官方 Token 时会强制将 `is_unlocked` 覆写回 `0` 并拒绝启动第三方系统。
   - **解法**：底包（`sbl1`/`tz`/`rpm`/`hyp`/`pmic`/`sdi`/`modem`/`bluetooth`/`bk2`/`logo`）全部使用 **MIUI 10 官方固件**，**唯独 `aboot` / `abootbak` 保留 MIUI `6.1.7` 的 `emmc_appsboot.mbn`**（全套固件证书 `SW_ID` 回滚版本均为 `0`，无 Anti-Rollback）。
2. **6.1.7 `aboot` 引导 LineageOS 18.1 / TWRP 3.7.0 报 `FAILED (remote: 'dtb not found')`**
   - 现代 ROM/TWRP 使用 `Image.gz-dtb`（gzip 压缩内核 + 末尾附加 44 个 FDT，且 `ramdisk_addr = 0x01000000`）；而 2015 年的 6.1.7 Lollipop LK **不支持解压 ARM64 `Image.gz`，也不识别末尾附加的 64 位 FDT 链**。
   - **解法**：使用本仓库原创工具 [`scripts/repack_qcdt.py`](scripts/repack_qcdt.py)，零修改内核代码，将原装 `Image.gz-dtb` 无损拆包为 **未压缩 ARM64 `Image`（`ARMd`）+ `ramdisk_addr = 0x02000000` + 独立高通 `QCDT v3` `dt.img`（53 条完整条目）**。
3. **⚠️ 血泪红线：严禁对 MSM8992 老版 Firehose 发送 `<erase>` 命令！**
   - 2016 版 `prog_emmc_firehose_8992_ddr.mbn` 的 `<erase physical_partition_number="0" .../>` 存在致命固件级 Bug——会**忽略 `start_sector` 与 `num_partition_sectors`，直接整盘抹零整个 eMMC LUN 0**（包括 Primary/Backup GPT、`modemst1/2`、`fsg`、`persist` 等）。
   - **解法**：本仓库 [`scripts/fh_rebuild_and_flash.py`](scripts/fh_rebuild_and_flash.py) 全程**零 `<erase>` 命令**，仅通过 `<program>` 精确写入目标分区，天然保护 `modemst1/2`、`fsg`、`persist`（保 IMEI）；若不慎已被整盘抹零，也可通过 `--rebuild-gpt` 参数按本机实际容量自动重算 CRC32 重建 GPT 救砖。
4. **Sahara 9008 握手是一次性的**
   - 设备上电进 9008 后，仅在 USB 枚举完成时发送一次 48 字节 Sahara HELLO；任何自定义的 `pyusb` 探测若读走该包却不完成握手，设备即进入静默超时态，必须彻底断电重启。
   - **解法**：[`scripts/edl_sahara_connect.py`](scripts/edl_sahara_connect.py) 在 macOS 下通过纯只读 `ioreg` 监测 IOKit Object ID 变化，绝不提前触碰 USB 端点。

---

## 仓库文件结构

```text
.
├── README.md                          # 本文档：完整刷机、解锁与免触控配置教程
├── LICENSE                            # MIT License
├── docs/
│   └── TECHNICAL_DEEP_DIVE.md         # 二进制反汇编证据、Firehose Bug 分析与 QCDT 原理
└── scripts/
    ├── repack_qcdt.py                 # 将 Image.gz-dtb boot/TWRP 无损重打包为 6.1.7 QCDT v3 格式
    ├── edl_sahara_connect.py          # macOS 无侵入式 9008 监听 + 干净 Sahara v2 握手
    ├── fh_rebuild_and_flash.py        # 直连 Firehose 零 <erase> 安全刷机与逐扇区回读校验
    └── patch_adb_and_locale.py        # 离线修改 Android 11 protobuf 属性，零触控开 ADB 与中文
```

---

## 一、准备工作与资源下载

> 本仓库仅提供原创脚本与文档，不包含任何闭源官方固件或大型 ROM 镜像。请自行从以下官方/社区源下载并解压至本地工作目录（示例为 `work/`）：

| 资源 | 说明 | 参考来源 |
| --- | --- | --- |
| **MIUI 6.1.7 线刷包** | 提供免账号解锁的 `emmc_appsboot.mbn` 与 EDL loader `prog_emmc_firehose_8992_ddr.mbn` | `https://archive.org/download/Mi-4CUnbrick/libra_images_6.1.7_20151221.0000.11_5.1_cn_b09dac70a0.tgz` |
| **MIUI 10 官方线刷包** (`V10.1.1.0.NXKCNFI`) | 提供 Android 7.0+ 底层固件（`sbl1`/`tz`/`rpm`/`hyp`/`pmic`/`sdi`/`modem`/`BTFM`/`bk2`/`logo`/`cache.img`） | `https://cdnorg.d.miui.com/V10.1.1.0.NXKCNFI/libra_images_V10.1.1.0.NXKCNFI_20181009.0000.00_7.0_cn_24e34e7e33.tgz` |
| **LineageOS 18.1 (libra)** | 目标 ROM（Android 11 UNOFFICIAL），解包并用 `sdat2img` 转为 `system.img`、`vendor.img` + `boot.img` | `https://github.com/ximi-libra/libra_manifests/releases/tag/20260719` |
| **TWRP 3.7.0 (`cust_as_vendor`)** | 适配 `cust` 作为 `vendor` 的新版 TWRP（自带免授权 ADB） | `https://github.com/ximi-libra/twrp_device_xiaomi_libra/releases/tag/250426` |
| **Magisk 最新版 APK** | 通用稳定的 Root 方案（实测 `v31.1` 完美运行） | `https://github.com/topjohnwu/Magisk/releases/latest` |

### macOS 环境依赖

```bash
brew install android-platform-tools libusb
pip3 install pyusb
```

> **提示**：Homebrew 安装的 `android-platform-tools` 自带 `adb`、`fastboot` 以及支持 `-E android_sparse` 的 Android 版 `mke2fs`。

---

## 二、全流程操作步骤

### 步骤 1：重打包 LineageOS 18.1 内核与 TWRP（适配 6.1.7 `aboot`）

从 `lineage-18.1-*.zip` 解包出 `boot.img`，并用 `sdat2img` 将 `system.new.dat.br` / `vendor.new.dat.br` 转为原始 ext4 镜像 `system.img` 与 `vendor.img`，然后执行重打包：

```bash
python3 scripts/repack_qcdt.py --input work/los/boot.img --output work/los_boot_qcdt.img
python3 scripts/repack_qcdt.py --input work/twrp.img --output work/twrp_qcdt.img
```

输出镜像为 **未压缩 ARM64 `Image` + `raddr=0x02000000` + `QCDT v3`（53 条目）**，总大小约 38 MB / 48 MB（均小于 64 MB 分区上限）。

---

### 步骤 2：进入 9008 (EDL) 并完成干净的 Sahara 握手

1. 若手机原系统仍可进 Fastboot（`adb reboot bootloader`），可直接运行：
   ```bash
   fastboot oem edl
   ```
   若手机已在 9008 静默态，先启动监听脚本，再彻底断电重启（**先拔 USB → 断电池排线 5 秒 → 接回排线 → 插回 USB**）：
   ```bash
   DYLD_LIBRARY_PATH=/opt/homebrew/lib python3 scripts/edl_sahara_connect.py \
     --loader work/617/images/prog_emmc_firehose_8992_ddr.mbn
   ```
2. 看到 `[SUCCESS] Firehose loader loaded & eMMC initialized cleanly!` 即表示 Firehose 已常驻手机内存，**后续全程保持插着数据线，不要拔线**。

---

### 步骤 3：零 `<erase>` 直连 Firehose 刷入底包 + 6.1.7 `aboot` + LineageOS 18.1

> **重要**：默认命令绝不触碰 `modemst1` / `modemst2` / `fsg` / `fsc` / `persist`（完整保护 IMEI）。仅在整盘 GPT 意外损坏救砖时才追加 `--rebuild-gpt`。

```bash
DYLD_LIBRARY_PATH=/opt/homebrew/lib python3 scripts/fh_rebuild_and_flash.py \
  --dir-617 work/617/images \
  --dir-miui10 work/miui10/images \
  --boot work/los_boot_qcdt.img \
  --recovery work/twrp_qcdt.img \
  --vendor work/los/vendor.img \
  --system work/los/system.img \
  --work-dir work/tmp \
  --mke2fs /opt/homebrew/bin/mke2fs
```

脚本会自动完成：
- 读取本机精确 eMMC 扇区数（自动适配 16GB / 32GB）；
- 离线生成兼容 Linux 3.10 内核（`-O ^metadata_csum,^64bit,^orphan_file`）的空 Android Sparse ext4 `userdata` 镜像（因为 `libra` 的 `fstab.qcom` 中 `/data` 无 `formattable` 标记，不能只擦成全 0）；
- 刷入 MIUI 10 底层固件 + **6.1.7 `aboot`/`abootbak`** + LineageOS 18.1 + TWRP；
- 对关键分区逐扇区回读校验，100% 通过后发送真正的 Firehose `<power value="reset"/>`。

---

### 步骤 4：免账号解锁 Bootloader 并首次点亮 LineageOS 18.1

由于此时 BL 尚处于锁定态且 `boot` 为非官方签名镜像，重启后 6.1.7 `aboot` 会自动落入 **Fastboot 模式**（屏幕显示米兔 / Fastboot）：

```bash
fastboot devices
fastboot oem unlock
fastboot oem device-info   # 确认 Device unlocked: true
fastboot reboot
```

- `fastboot oem unlock` 会在 **0.003 秒**内免账号返回 `OKAY`；
- 重启后等待约 **2~3 分钟**，手机即可跳过蓝绿色弧线动画，顺利进入 **LineageOS 18.1** 桌面！

---

### 步骤 5：（触摸屏损坏适用）进 TWRP 零触控开启免授权 ADB、简体中文与 Magisk Root

1. 保持插着数据线，长按「**音量下 + 电源键**」约 10~15 秒进入 Fastboot，用电脑引导进入 TWRP（无需触控）：
   ```bash
   fastboot boot work/twrp_qcdt.img
   adb devices   # 约 6 秒后出现 <serial> recovery
   ```
2. 写入本机免授权 ADB 公钥、离线开启 `mtp,adb` 与简体中文（`zh-Hans-CN` / `Asia/Shanghai`）：
   ```bash
   mkdir -p work/cfg
   adb pull /data/property/persistent_properties work/cfg/persistent_properties
   adb pull /data/system/users/0/settings_global.xml work/cfg/settings_global.xml

   python3 scripts/patch_adb_and_locale.py \
     --props-in work/cfg/persistent_properties \
     --props-out work/cfg/persistent_properties.new \
     --global-in work/cfg/settings_global.xml \
     --global-out work/cfg/settings_global.xml.new \
     --locale zh-Hans-CN --timezone Asia/Shanghai

   adb push ~/.android/adbkey.pub /data/misc/adb/adb_keys
   adb push work/cfg/persistent_properties.new /data/property/persistent_properties
   adb push work/cfg/settings_global.xml.new /data/system/users/0/settings_global.xml

   adb shell '
     chown 1000:2000 /data/misc/adb/adb_keys && chmod 0640 /data/misc/adb/adb_keys
     chcon u:object_r:adb_keys_file:s0 /data/misc/adb/adb_keys
     chown 0:0 /data/property/persistent_properties && chmod 0600 /data/property/persistent_properties
     chcon u:object_r:property_data_file:s0 /data/property/persistent_properties
     chown 1000:1000 /data/system/users/0/settings_global.xml && chmod 0600 /data/system/users/0/settings_global.xml
     chcon u:object_r:system_data_file:s0 /data/system/users/0/settings_global.xml
     rm -f /data/system/users/0/settings_global.xml.fallback
     sync
   '
   ```
3. 在 TWRP 中刷入 Magisk（如 `v31.1`），并校验 `boot` 头保留 QCDT v3 格式：
   ```bash
   adb push work/Magisk.apk /tmp/Magisk.zip
   adb shell twrp install /tmp/Magisk.zip
   adb reboot
   ```
4. 重启后手机将直接以 **简体中文界面 + 免弹窗 ADB（`adb devices` 显示 `device`）** 启动完成：
   ```bash
   adb install -r work/Magisk.apk
   ```
5. **免触控完成 Magisk 环境修复与 `Shell` Root 授权**：
   - 使用 `adb shell am start -n com.topjohnwu.magisk/.ui.MainActivity` 打开 Magisk；
   - 配合 `adb shell uiautomator dump /sdcard/ui.xml` 查看按钮坐标与 `adb shell input tap X Y`：
     1. 若提示「需要修复运行环境」，依次点击「确定」→「直接安装（推荐）」→ 等待完成后重启；
     2. 重启后再次打开 Magisk → 底部「超级用户」→ 右下角「+（授予超级用户权限）」→ 点击选中 `Shell (com.android.shell)`；
   - 验收：
     ```bash
     adb shell su -c "id && magisk -v"
     # 预期输出:
     # uid=0(root) gid=0(root) groups=0(root) context=u:r:magisk:s0
     # 31.1:MAGISK:R
     ```

---

## 常见问题排查（避坑清单）

- **Q：为什么 `edl.py reset` 打印了 `streaming_client - Reset succeeded.` 但手机完全没重启？**
  - 当 Sahara HELLO 已被提前消费掉时，`bkerler/edl` 会回退到旧版 `streaming_client`，报一堆 `Pipe error` 后假报 `Reset succeeded.`。必须确保进入真正的 Firehose 模式再发送 `<power value="reset"/>`。
- **Q：能否直接刷 MIUI 10 的 `emmc_appsboot.mbn` 然后通过 EDL 改写 `devinfo` 解锁？**
  - **不能**。经反汇编证实，MIUI 10 的 `aboot` 在每次开机时都会用 RSA 公钥重新验签 `devinfo + 0xe4` 处的 256 字节官方解锁 Token，验签不通过会立刻把 `is_unlocked` 强制改回 `0`。
- **Q：刷了 `Magisk` 后会不会破坏 `6.1.7` 所需的 QCDT v3 `boot.img`？**
  - 实测 `Magisk v31.1` 的 `magiskboot` 会完整保留未压缩 `ARMd` 内核、`raddr = 0x02000000` 以及 16 MB 独立 `QCDT v3` 段，可以直接正常开机。

---

## 免责声明与致谢

- 刷机有风险，操作前请务必备份 `/sdcard` 个人数据以及 `modemst1` / `modemst2` / `fsg` / `persist` 等关键分区。本仓库仅供技术研究与老设备再生利用（如制作 USB 副屏、Linux/ADB 实验机等）。
- 感谢 XDA 社区、`ximi-libra` 维护者、LineageOS、TWRP 与 `topjohnwu/Magisk` 开源社区的长期贡献。
