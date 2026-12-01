# HPE 546SFP+ / 546FLR-SFP+ UEFI boot hang fix

**The bug:** HPE's final firmware for the ConnectX-3 Pro adapters (2.42.5044, UEFI driver 14.11.48) can hang the server at the moment the OS loader hands over to the kernel, showing:

```
ASSERT [Mlx] /images/development/mohammedt/uefi_edk2_X64/MdePkg/Library/BaseLib/CheckSum.c(46): Buffer != ((void *) 0)
```

**What this repo does:** it provides a script that takes HPE's own firmware image and fixes the bug with a 21-byte change in the UEFI driver. The output is a firmware image you burn with `mstflint`.

**What it doesn't contain:** no firmware. You download HPE's package yourself and the script patches it locally.

## Symptoms

- The server completes POST, the boot loader starts the OS (seen on Proxmox VE with systemd-boot, and reported on Proxmox VE 8.4), then the screen shows the `ASSERT [Mlx]` line above and the machine stops. Nothing reaches the OS, so there's no network and no logs.
- If the OS graphics driver has already taken the console, the remote console (iLO) may just be black.
- It persists across warm and cold reboots once triggered.
- The same assert has been reported on a DL360 Gen11 ([Proxmox forum thread](https://forum.proxmox.com/threads/proxmox-fails-to-boot-after-loading-initial-ramdisk-hpe-dl360-gen11.170228/)).

## Affected firmware

| Adapter | HPE part | PSID | Firmware | UEFI driver | Status |
|---|---|---|---|---|---|
| HPE Ethernet 10G 2-port 546SFP+ | 779793-B21 | `HP_1200111023` | 2.42.5044 | 14.11.48 | fixed and tested on hardware |
| HPE Ethernet 10G 2-port 546FLR-SFP+ | 779799-B21 | `HP_2240110004` | 2.42.5044 | 14.11.48 | same driver binary, patched image verifies, **not tested on hardware** |

HPE stopped shipping firmware for these adapters, so 2.42.5044 is final and no official fix will come.

## Root cause

The adapter's UEFI driver publishes a UNDI `!PXE` structure (a global pointer, allocated the first time a port installs its network interface). Teardown at `ExitBootServices` loops over every port and calls an uninstall routine. That routine always calls `PxeUpdate(global_pxe)`, which recomputes the structure's checksum, **without checking the pointer**.

When no port ever installed its interface (for example, network boot disabled on both ports), the global is still NULL. `PxeUpdate` then writes to address 7 and asks `CalculateSum8()` to checksum address 0. The driver is built with edk2 debug asserts enabled, so `ASSERT(Buffer != NULL)` fires and dead-loops the machine. A release build would have silently scribbled on low memory instead.

Addresses in the decompressed driver (sha256 `feae1d3a…5651cc`):

| Address | Function |
|---|---|
| `0x2363` | Teardown loop over ports |
| `0x557d` | Per-port uninstall: clears the port slot, then calls `PxeUpdate(*0x813c0)` |
| `0x543f` | `PxeUpdate`: updates the interface count at `+7` and the checksum at `+5` |
| `0x2b57e` | `CalculateSum8`, which holds the assert |

## The fix

`PxeUpdate` now returns immediately when its argument is NULL: with no structure, there is nothing to update. The function's prologue zeroed one local variable twice. The patch rewrites those 21 bytes to zero both locals once, followed by `test rcx,rcx; je <epilogue>`. Nothing moves, no relocations are touched, and the rest of the firmware is HPE's original.

The script then:
1. recompresses the driver (EFI compression);
2. checks the result fits the original ROM slot;
3. puts it back into the option ROM;
4. recomputes the FS2 ROM-section CRC and the full-image CRC, using the same algorithm as `mstflint`.

Safety checks: it only accepts the two known HPE images (by sha256), and it verifies the driver hash before and after patching, and the decompression round trip.

## Usage

You need Linux, Python 3 and `pip install uefi_firmware`.

**1. Get HPE's package** (`firmware-nic-mellanox-ethernet-only-1.0.20-3.1`, sha256 `5802afa911c0a7a2bec0776bf2cbcb4db0508ac3f5399d9e8c142f434a982d17`) and unpack it:

```sh
curl -fLO https://downloads.hpe.com/pub/softlib2/software1/sc-linux-fw/p1182272498/v248611/firmware-nic-mellanox-ethernet-only-1.0.20-3.1.x86_64.rpm
sha256sum firmware-nic-mellanox-ethernet-only-1.0.20-3.1.x86_64.rpm
mkdir pkg && cd pkg && rpm2cpio ../firmware-nic-mellanox-ethernet-only-1.0.20-3.1.x86_64.rpm | cpio -idm && cd ..
FW=$(find pkg -name 'fw-ConnectX3Pro-full-rel-2_42_5044-779793-B21*.bin')   # 779799-B21 for the 546FLR-SFP+
MF=$(find pkg -name mstflint -type f)   # HPE bundles mstflint 4.16, which handles ConnectX-3 Pro;
                                        # recent distro mstflint (e.g. 4.31) can segfault on these cards
```

**2. Build the patched image:**

```sh
python3 cx3pro_uefi_fix.py "$FW" -o cx3pro_fixed.bin
$MF -i cx3pro_fixed.bin verify
```

**3. Check the card and back up its flash.** Use your card's PCI address from `lspci | grep -i mellanox`; `0000:12:00.0` below is an example.

```sh
$MF -d 0000:12:00.0 query        # expect FW 2.42.5044, UEFI 14.11.48, PSID HP_1200111023 (or HP_2240110004)
$MF -d 0000:12:00.0 ri card_backup.bin
```

**4. Burn the patched image.** The burn is fail-safe and keeps the card's own MACs, GUIDs and VPD.

```sh
$MF -d 0000:12:00.0 -i cx3pro_fixed.bin burn
$MF -d 0000:12:00.0 verify
```

**5. Reboot, then test.** If you had disabled the slot's option ROM as a workaround, you can re-enable it.

**Rollback:** burn HPE's untouched image (`$MF -d <bdf> -i "$FW" burn`) or your backup.

## Workaround without flashing

Disable the adapter's option ROM. In RBSU, the path is System Configuration > BIOS/Platform Configuration > PCIe Device Configuration > the slot > Option ROM = Disabled. Through Redfish, set the BIOS attribute `PciSlot<N>OptionROM=Disabled`.

Linux and other OS drivers don't use the option ROM, so networking is unaffected; only network boot from the card is lost. The catch: a BIOS reset to defaults turns the option ROM back on and brings the hang back. That's the reason this patch exists.

## Tested on

HPE ProLiant DL380 Gen10, System ROM U30 3.70, Proxmox VE 9.3 (kernel 7.0), 546SFP+ (779793-B21) in PCIe slot 1, option ROM enabled.

## Disclaimer

This is not affiliated with or endorsed by HPE or NVIDIA/Mellanox. Flashing modified firmware is at your own risk: it is unsupported, and a bad flash can make an adapter unusable. Keep a backup.

The firmware stays HPE's and NVIDIA's property and is not included here. Only the script in this repository is covered by the MIT licence.
