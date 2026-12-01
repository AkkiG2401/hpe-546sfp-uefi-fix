#!/usr/bin/env python3
"""Patch HPE's ConnectX-3 Pro firmware so its UEFI driver stops hanging the boot with

    ASSERT [Mlx] .../MdePkg/Library/BaseLib/CheckSum.c(46): Buffer != ((void *) 0)

Input : HPE firmware image fw-ConnectX3Pro-full-rel-2_42_5044-<part>-...-UEFI-14.11.48-FlexBoot-3.4.754.bin
        (from HPE's firmware-nic-mellanox-ethernet-only-1.0.20 package). Nothing else is accepted.
Output: the same image with a 21-byte fix in the UEFI driver, recompressed, both CRCs updated.
This script only writes a file. Flashing is a separate, manual mstflint step (see README).
"""
import argparse
import hashlib
import struct
import sys

try:
    import uefi_firmware.efi_compressor as ec
except ImportError:
    sys.exit("missing dependency: pip install uefi_firmware")

# Accepted inputs: HPE image sha256 -> (adapter, sha256 of the output this script produced in testing)
KNOWN_IMAGES = {
    "6e44d3a8178b7ecc7ccf6184bf40ae047091b5dcf9fce551504ff11c2d08eaa5":
        ("779793-B21 HPE Ethernet 10G 2-port 546SFP+ (tested on hardware)",
         "b4f50f2412b85b7bd434ebfa7e21fc5788ceff4352b043b79930bedcb8fe490c"),
    "c49a02e99484fbed76dea3d54539fd2fb63307314a719e59f14f02d6569e5ef5":
        ("779799-B21 HPE Ethernet 10G 2-port 546FLR-SFP+ (same driver, NOT tested on hardware)",
         None),
}
DRIVER_SHA = "feae1d3a0acac74002ebcb9b0967bffbbd34d4f8a6c7bbc724d94ad7eb5651cc"          # UEFI 14.11.48, decompressed
PATCHED_DRIVER_SHA = "4da2ec41469c2a39b6228270633074c38d6525b5bbac10ef974869cf5f956450"

# PxeUpdate() at 0x543f: zero two locals (one of them twice) -> zero them once, then return if the !PXE pointer is NULL.
#   old: mov dword [rbp-0x14],0 / mov dword [rbp-0x18],0 / mov dword [rbp-0x14],0
#   new: xor eax,eax / mov [rbp-0x14],eax / mov [rbp-0x18],eax / test rcx,rcx / je 0x54ed (function epilogue) / 4x nop
PATCH_OFF = 0x544C                      # file offset == RVA in this driver; no relocations in this range
PATCH_OLD = bytes.fromhex("c745ec00000000" "c745e800000000" "c745ec00000000")
PATCH_NEW = bytes.fromhex("31c0" "8945ec" "8945e8" "4885c9" "0f84") + struct.pack("<i", 0x54ED - 0x545D) + b"\x90" * 4

ROM_SECTION_TYPE = 5                    # FS2 section header: type, size (dwords), param, next-section pointer
IMG_CRC_OFF = 0x20                      # full-image CRC lives in the low 16 bits of this big-endian dword


def crc16(data):
    """Mellanox FS2 CRC-16 (poly 0x100b) over big-endian dwords, as in mstflint's Crc16."""
    c = 0xFFFF
    for (o,) in struct.iter_unpack(">I", data):
        for _ in range(32):
            c = ((((c << 1) | (o >> 31)) ^ 0x100B) if c & 0x8000 else ((c << 1) | (o >> 31))) & 0xFFFF
            o = (o << 1) & 0xFFFFFFFF
    for _ in range(16):
        c = (((c << 1) ^ 0x100B) if c & 0x8000 else (c << 1)) & 0xFFFF
    return c ^ 0xFFFF


def full_image_crc(img):
    t = bytearray(img)
    struct.pack_into(">H", t, IMG_CRC_OFF + 2, 0xFFFF)   # mstflint UpdateFullImageCRC: field = 0xffff while summing
    return crc16(bytes(t))


def find_rom_section(img):
    hits = [p for p in range(0, len(img) - 20, 4)
            if struct.unpack_from(">I", img, p)[0] == ROM_SECTION_TYPE and img[p + 16:p + 18] == b"\x55\xaa"]
    if len(hits) != 1:
        sys.exit(f"expected exactly one ROM section, found {len(hits)}")
    start = hits[0]
    rom_len = struct.unpack_from(">I", img, start + 4)[0] * 4
    return start, start + 16, rom_len                       # section start, ROM data start, ROM length


def find_efi_image(rom):
    off = 0
    while rom[off:off + 2] == b"\x55\xaa":
        pcir = off + struct.unpack_from("<H", rom, off + 0x18)[0]
        ilen = struct.unpack_from("<H", rom, pcir + 0x10)[0] * 512
        if rom[pcir + 0x14] == 3:                            # code type 3 = UEFI
            if struct.unpack_from("<H", rom, off + 0x0C)[0] != 1:
                sys.exit("UEFI image is not EFI-compressed; unexpected layout")
            return off, ilen, struct.unpack_from("<H", rom, off + 0x16)[0]
        if rom[pcir + 0x15] & 0x80:
            break
        off += ilen
    sys.exit("no UEFI image found in the option ROM")


def patch(img):
    sec, rom_off, rom_len = find_rom_section(img)
    crc_off = rom_off + rom_len
    if crc16(img[sec:crc_off]) != struct.unpack_from(">I", img, crc_off)[0] & 0xFFFF:
        sys.exit("ROM section CRC of the input does not verify")
    rom = bytearray(img[rom_off:crc_off])
    efi, ilen, hdr = find_efi_image(rom)
    comp = bytes(rom[efi + hdr:efi + ilen])
    drv = bytearray(ec.EfiDecompress(comp, len(comp)))
    if hashlib.sha256(drv).hexdigest() != DRIVER_SHA:
        sys.exit("UEFI driver is not the known 14.11.48 build; refusing to patch")
    if drv[PATCH_OFF:PATCH_OFF + len(PATCH_OLD)] != PATCH_OLD:
        sys.exit("patch site bytes differ from expected")
    drv[PATCH_OFF:PATCH_OFF + len(PATCH_OLD)] = PATCH_NEW
    if hashlib.sha256(drv).hexdigest() != PATCHED_DRIVER_SHA:
        sys.exit("patched driver hash mismatch")
    new_comp = ec.EfiCompress(bytes(drv), len(drv))
    if ec.EfiDecompress(new_comp, len(new_comp)) != bytes(drv):
        sys.exit("recompression round-trip failed")
    room = ilen - hdr
    if len(new_comp) > room:
        sys.exit(f"recompressed driver ({len(new_comp)} B) does not fit the ROM slot ({room} B)")
    rom[efi + hdr:efi + ilen] = new_comp + b"\x00" * (room - len(new_comp))

    out = bytearray(img)
    out[rom_off:crc_off] = rom
    old_crc_dw = struct.unpack_from(">I", out, crc_off)[0]
    struct.pack_into(">I", out, crc_off, (old_crc_dw & 0xFFFF0000) | crc16(bytes(out[sec:crc_off])))
    struct.pack_into(">H", out, IMG_CRC_OFF + 2, full_image_crc(out))
    return bytes(out), len(new_comp), room


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image", help="HPE fw-ConnectX3Pro-full-rel-2_42_5044-*.bin")
    ap.add_argument("-o", "--output", help="where to write the patched image (omit for a dry run)")
    a = ap.parse_args()

    img = open(a.image, "rb").read()
    sha = hashlib.sha256(img).hexdigest()
    if sha not in KNOWN_IMAGES:
        sys.exit(f"unknown input image (sha256 {sha}); only HPE 2.42.5044 images for 779793-B21/779799-B21 are supported")
    name, tested_out = KNOWN_IMAGES[sha]
    if struct.unpack_from(">H", img, IMG_CRC_OFF + 2)[0] != full_image_crc(img):
        sys.exit("input full-image CRC does not verify")
    print(f"input : {name}")

    out, used, room = patch(img)
    assert struct.unpack_from(">H", out, IMG_CRC_OFF + 2)[0] == full_image_crc(out)
    out_sha = hashlib.sha256(out).hexdigest()
    print(f"driver: patched and recompressed ({used} of {room} bytes)")
    print(f"output sha256: {out_sha}")
    if tested_out:
        print("        identical to the image tested on hardware" if out_sha == tested_out else
              "        differs from the tested image (likely another uefi_firmware compressor version); CRCs and driver still verified")

    if not a.output:
        print("dry run: nothing written (use -o FILE)")
        return
    with open(a.output, "wb") as f:
        f.write(out)
    print(f"wrote {a.output}\nnext: mstflint -i {a.output} verify   (then back up and burn, see README)")


if __name__ == "__main__":
    main()
