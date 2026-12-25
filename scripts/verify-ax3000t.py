#!/usr/bin/env python3
"""Validate resolved options before compiling and installed packages afterwards."""
import argparse
import json
import re
import subprocess
import tarfile
from pathlib import Path

DEVICE = 'TARGET_DEVICE_mediatek_filogic_DEVICE_'
BOARD = 'xiaomi_mi-router-ax3000t-mtkuboot'
BOARDS = (BOARD, BOARD + '-an8855')
REQUIRED = '''kmod-mt_wifi kmod-conninfra kmod-warp mtwifi-cfg luci-app-mtwifi-cfg
luci-app-passwall luci-i18n-passwall-zh-cn xray-core sing-box smartdns
gawk grep sed coreutils-sort adblock-fast luci-app-adblock-fast
luci-i18n-adblock-fast-zh-cn luci-ssl-openssl luci-theme-bootstrap luci-theme-argon'''.split()
OPTIONS = '''TARGET_mediatek_filogic TARGET_ROOTFS_INITRAMFS MTK_FIRST_IF_MT7981
MTK_CONNINFRA_APSOC_MT7981 PACKAGE_luci-app-passwall_Nftables_Transparent_Proxy
PACKAGE_luci-app-passwall_INCLUDE_SingBox SING_BOX_BUILD_QUIC SING_BOX_BUILD_UTLS
PACKAGE_libustream-openssl'''.split()
BLOCKED = set('''luci-app-passwall2 kmod-mt7915e kmod-mt7981-firmware mt7981-wo-firmware
wpad-openssl luci-app-wol etherwake wol luci-proto-wireguard wireguard-tools kmod-wireguard'''.split())
RECIPES = {
    'dnsmasq-full': 'package/network/services/dnsmasq',
    'luci-app-passwall': 'feeds/passwall_luci/luci-app-passwall',
    'xray-core': 'feeds/passwall_packages/xray-core',
    'sing-box': 'feeds/passwall_packages/sing-box',
    'smartdns': 'feeds/passwall_packages/smartdns',
}


def samba(name):
    return name == 'luci-app-samba4' or name.startswith(('luci-i18n-samba4', 'samba4'))


def verify_packages(names):
    missing = sorted(set(REQUIRED) - names)
    unexpected = sorted(name for name in names if name in BLOCKED or samba(name))
    if missing or unexpected:
        raise ValueError(f'Missing packages: {missing}; unexpected packages: {unexpected}')


def verify_config(lines):
    enabled, modules = [], set()
    for line in lines:
        option, _, value = line.partition('=')
        if option.startswith('CONFIG_') and value == 'y':
            enabled.append(option.removeprefix('CONFIG_'))
        if option.startswith('CONFIG_PACKAGE_') and value == 'm':
            modules.add(option.removeprefix('CONFIG_PACKAGE_'))
    devices = {key.removeprefix(DEVICE) for key in enabled if key.startswith(DEVICE)}
    if devices != set(BOARDS):
        raise ValueError(f'Unexpected devices: {sorted(devices)}')
    missing = sorted(set(OPTIONS) - set(enabled))
    if missing:
        raise ValueError(f'Missing options: {missing}')
    names = {key.removeprefix('PACKAGE_') for key in enabled if key.startswith('PACKAGE_')}
    verify_packages(names)
    # Platform defaults may be modules, but Samba must be entirely disabled.
    if any(map(samba, modules)):
        raise ValueError('Samba4 modules must be disabled')
    if names & {'luci-ssl', 'libustream-mbedtls', 'libustream-wolfssl'}:
        raise ValueError('Conflicting HTTPS backend')


def verify_manifest(lines, root=Path('.')):
    versions = {}
    for line in lines:
        fields = line.split()
        if not fields:
            continue
        if len(fields) < 3 or fields[0] in versions:
            raise ValueError(f'Invalid or duplicate manifest entry: {line}')
        versions[fields[0]] = fields[2]
    verify_packages(set(versions))
    tls = [name for name in versions if name.startswith(
        ('libustream-openssl', 'libustream-mbedtls', 'libustream-wolfssl'))]
    if len(tls) != 1 or not tls[0].startswith('libustream-openssl'):
        raise ValueError(f'Unexpected libustream backends: {tls}')
    for name, folder in RECIPES.items():
        recipe = root / folder / 'Makefile'
        values = dict(line.split(':=', 1) for line in recipe.read_text().splitlines() if ':=' in line)
        key = 'PKG_UPSTREAM_VERSION' if name == 'dnsmasq-full' else 'PKG_VERSION'
        if not values.get(key) or not values.get('PKG_RELEASE'):
            raise ValueError(f'Missing version or release: {recipe}')
        expected = values[key] + '-r' + values['PKG_RELEASE']
        if versions.get(name) != expected:
            raise ValueError(f'{name}: expected {expected}, installed {versions.get(name)}')


def verify_layout(dts):
    source = re.sub(r'/\*.*?\*/|//[^\n]*', '', dts, flags=re.S)
    ubi = re.search(r'partition@600000\s*\{([^{}]+)\}', source)
    if not ubi or not re.search(r'label\s*=\s*"ubi"\s*;', ubi[1]) or not re.search(
            r'reg\s*=\s*<\s*0x600000\s+0x7000000\s*>\s*;', ubi[1]):
        raise ValueError('Expected MTK U-Boot UBI at 0x600000, size 112 MiB')


def verify_images(factory, upgrade, metadata, board):
    size = factory.stat().st_size
    block = 128 * 1024
    if not 0 < size <= 112 * 1024 * 1024 or size % block:
        raise ValueError(f'Invalid UBI size: {size}')
    with factory.open('rb') as stream:
        for offset in range(0, size, block):
            stream.seek(offset)
            if stream.read(4) != b'UBI#':
                raise ValueError(f'Invalid UBI erase block at {offset}')
    supported_devices = metadata.get('new_supported_devices') or metadata.get('supported_devices')
    if metadata.get('version', {}).get('board') != board or supported_devices != [board.replace('_', ',')]:
        raise ValueError(f'Unexpected sysupgrade device metadata for {board}')
    prefix = f'sysupgrade-{board}/'
    with tarfile.open(upgrade, 'r:') as archive:
        for name in ('CONTROL', 'kernel', 'root'):
            members = [m for m in archive if m.name == prefix + name]
            if len(members) != 1 or not members[0].isfile() or not members[0].size:
                raise ValueError(f'Invalid sysupgrade member: {name}')
            if name == 'CONTROL' and archive.extractfile(members[0]).read(256).strip() != f'BOARD={board}'.encode():
                raise ValueError('Unexpected sysupgrade CONTROL')
    print(f'{board}: factory {size} bytes, sysupgrade {upgrade.stat().st_size} bytes')


def verify_target(target):
    for board in BOARDS:
        factory, = target.glob(f'*{board}-squashfs-factory.bin')
        upgrade, = target.glob(f'*{board}-squashfs-sysupgrade.bin')
        metadata = subprocess.check_output(['staging_dir/host/bin/fwtool', '-i', '-', upgrade])
        verify_images(factory, upgrade, json.loads(metadata), board)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['config', 'firmware'])
    if parser.parse_args().stage == 'config':
        verify_layout(Path('target/linux/mediatek/dts/mt7981b-xiaomi-mi-router-ax3000t-mtkuboot.dts').read_text())
        verify_config(Path('.config').read_text().splitlines())
    else:
        target = Path('bin/targets/mediatek/filogic')
        verify_target(target)
        manifests = list(target.glob('*.manifest'))
        if len(manifests) != 1:
            raise ValueError(f'Expected exactly one manifest: {manifests}')
        verify_manifest(manifests[0].read_text().splitlines())
