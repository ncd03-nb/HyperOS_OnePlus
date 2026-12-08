#!/usr/bin/env python3
"""Versioned assembly and compatibility fixes shared by CLI and Actions."""
import argparse
import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from adbd_patch import derive_from_donor, patch_auth

PARTS = ('system', 'system_ext', 'product', 'vendor', 'odm')


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8', newline='\n')


def properties(path):
    if not path.is_file():
        return {}
    return dict(line.strip().split('=', 1) for line in path.read_text('utf-8').splitlines()
                if '=' in line and not line.lstrip().startswith('#'))


def set_props(path, values, strip_imports=False):
    lines = path.read_text('utf-8').splitlines() if path.exists() else []
    lines = [line for line in lines
             if line.split('=', 1)[0].strip() not in values
             and not (strip_imports and re.match(r'^\s*import\s', line))]
    write(path, '\n'.join(lines).rstrip() + '\n' +
          ''.join(f'{key}={value}\n' for key, value in values.items()))


def align_a14_arm64_abi(root):
    """Keep Xiaomi's fake32 lookup consistent with the Ace 3V arm64 base.

    SDK34 PackageAbiHelper tries the donor's ro.system ABI32 list even with
    fake32 disabled, then indexes the empty runtime ABI32 list for multiArch
    APKs. Do not advertise 32-bit support to work around that scan crash.
    """
    vendor = properties(root / 'vendor/build.prop')
    # Init loads ODM after vendor; Ace 3V's ODM profile overrides its ABI and
    # zygote settings. Validate the effective hardware properties.
    vendor.update(properties(root / 'odm/build.prop'))
    vendor.update(properties(root / 'odm/etc/build.prop'))
    if (vendor.get('ro.vendor.product.cpu.abilist') != 'arm64-v8a'
            or vendor.get('ro.vendor.product.cpu.abilist32', '')
            or vendor.get('ro.vendor.product.cpu.abilist64') != 'arm64-v8a'):
        raise ValueError('Ace 3V SDK34 ABI fix requires an arm64-only vendor base')
    values = {'ro.system.product.cpu.abilist': 'arm64-v8a',
              'ro.system.product.cpu.abilist32': '',
              'ro.system.product.cpu.abilist64': 'arm64-v8a'}
    path = root / 'system/system/build.prop'
    before = properties(path)
    set_props(path, values)
    return {'before': {key: before.get(key) for key in values}, 'after': values}


def install_a14_stock_gms(root, stock, profile):
    """Keep the SDK34 Google container, factory modules and GSF together."""
    if sdk(root) != 34:
        raise ValueError('Stock Google bundle fix requires SDK34')
    if not (root / 'product/priv-app/GmsCore/GmsCore.apk').is_file():
        return {'installed': False, 'reason': 'Donor has no GmsCore'}
    descriptor = json.loads((profile / 'google_stock.json').read_text('utf-8'))
    if descriptor['sdk'] != 34:
        raise ValueError('Google bundle profile SDK mismatch')
    if stock is None:
        raise ValueError('SDK34 GMS repair requires matching stock my_bigball')
    verified = []
    # Validate the complete bundle before modifying any donor files.
    for entry in descriptor['files']:
        source = stock / entry['source']
        if not source.is_file():
            raise ValueError('No verified SDK34 Google bundle file: ' + str(source))
        payload = None
        if 'apk_entry' in entry:
            # The factory container accepts loose modules in m/container. Keep
            # the signed APK intact and stage its own embedded module bytes.
            with zipfile.ZipFile(source) as archive:
                payload = archive.read(entry['apk_entry'])
            digest = hashlib.sha256(payload).hexdigest()
        else:
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
        if digest != entry['sha256']:
            raise ValueError('No verified SDK34 Google bundle file: ' + str(source))
        verified.append((entry, source, payload))
    prefixes = ('product/priv-app/GmsCore', 'product/priv-app/AndroidPlatformServices',
                'system_ext/priv-app/GoogleServicesFramework')
    metadata = {part: Metadata(root, part) for part in ('product', 'system_ext')}
    for prefix in prefixes:
        shutil.rmtree(root / prefix, ignore_errors=True)
        meta = metadata[prefix.split('/')[0]]
        for values in (meta.fs, meta.ctx):
            for key in list(values):
                if key == prefix or key.startswith(prefix + '/'):
                    del values[key]
    for entry, source, payload in verified:
        target = root / entry['target']
        target.parent.mkdir(parents=True, exist_ok=True)
        if payload is None:
            shutil.copy2(source, target)
        else:
            target.write_bytes(payload)
        part, relative = entry['target'].split('/', 1)
        meta = metadata[part]
        meta.pin(relative)
        parent = Path(relative).parent
        while str(parent) not in ('.', 'priv-app'):
            meta.pin(parent.as_posix(), mode='0755')
            parent = parent.parent
    for meta in metadata.values():
        meta.save()
    return {'installed': True, 'stock': descriptor['stock'],
            'gms_version': descriptor['gms_version'], 'gsf_version': descriptor['gsf_version'],
            'files': descriptor['files'], 'obsolete_standalone_sidecar_removed': True,
            'preinstalled_chimera_modules': sum('apk_entry' in entry for entry in descriptor['files']),
            'precompiled_app_cache_removed': True}


def install_a15_gms_factory_modules(root, profile):
    """Stage this verified SDK35 container's own signed modules for factory loading."""
    if sdk(root) != 35:
        raise ValueError('Factory GMS SDK35 layout is restricted to SDK35')
    descriptor = json.loads((profile / 'google_modules.json').read_text('utf-8'))
    if descriptor['sdk'] != 35:
        raise ValueError('Factory GMS profile SDK mismatch')
    apk = root / 'product/priv-app/GmsCore/GmsCore.apk'
    if not apk.is_file():
        return {'installed': False, 'reason': 'Donor has no product GmsCore'}
    digest = hashlib.sha256(apk.read_bytes()).hexdigest()
    if digest != descriptor['container_sha256']:
        return {'installed': False, 'reason': 'Unmatched GMS container; factory modules unchanged',
                'container_sha256': digest}
    verified, names = [], set()
    with zipfile.ZipFile(apk) as archive:
        entries = [info.filename for info in archive.infolist()
                   if info.filename.startswith('assets/chimera-modules/') and info.filename.endswith('.apk')]
        if sorted(entries) != sorted(entry['apk_entry'] for entry in descriptor['modules']):
            raise ValueError('SDK35 GMS embedded module list mismatch')
        for entry in descriptor['modules']:
            name = entry['apk_entry'].removeprefix('assets/chimera-modules/')
            if Path(name).name != name or name in names:
                raise ValueError('Invalid SDK35 GMS module filename')
            names.add(name)
            payload = archive.read(entry['apk_entry'])
            if hashlib.sha256(payload).hexdigest() != entry['sha256']:
                raise ValueError('SDK35 GMS embedded module hash mismatch: ' + name)
            verified.append((name, payload))
    if not verified:
        raise ValueError('SDK35 GMS factory module profile is empty')
    relative = 'product/priv-app/GmsCore/m/container'
    directory = root / relative
    if directory.is_symlink() or not directory.resolve().is_relative_to(root.resolve()):
        raise ValueError('SDK35 GMS factory module path escapes port tree')
    shutil.rmtree(directory, ignore_errors=True)
    meta = Metadata(root, 'product')
    for records in (meta.fs, meta.ctx):
        for key in list(records):
            if key == relative or key.startswith(relative + '/'):
                del records[key]
    directory.mkdir(parents=True, exist_ok=True)
    for parent in ('priv-app/GmsCore/m', 'priv-app/GmsCore/m/container'):
        meta.pin(parent, mode='0755')
    for name, payload in verified:
        (directory / name).write_bytes(payload)
        meta.pin('priv-app/GmsCore/m/container/' + name)
    meta.save()
    return {'installed': True, 'container_sha256': digest, 'gms_version': descriptor['gms_version'],
            'factory_directory': relative, 'modules': descriptor['modules'],
            'signed_container_unchanged': True, 'independent_modules_unchanged': True,
            'fresh_dsu_verified': False}


def sdk(root):
    for rel in ('system/system/build.prop', 'system_ext/etc/build.prop',
                'system_ext/build.prop', 'product/etc/build.prop'):
        props = properties(root / rel)
        for key in ('ro.build.version.sdk', 'ro.system.build.version.sdk',
                    'ro.system_ext.build.version.sdk', 'ro.product.build.version.sdk'):
            if props.get(key, '').isdigit():
                return int(props[key])
    raise ValueError(f'Cannot determine Android SDK from {root}')


def donor_name(root):
    features = root / 'product/etc/device_features'
    names = {path.stem for path in features.glob('*.xml')}
    product = properties(root / 'product/etc/build.prop').get('ro.product.product.name', '')
    if product in names:
        return product
    for rel in ('mi_ext/etc/build.prop', 'system/mi_ext/etc/build.prop',
                'product/etc/build.prop', 'system/system/build.prop'):
        props = properties(root / rel)
        value = props.get('ro.product.mod_device', '').removesuffix('_global')
        if value and re.fullmatch(r'[A-Za-z0-9_-]+', value):
            matches = [name for name in names if value == name or value.startswith(name + '_')]
            if matches:
                return max(matches, key=len)
            return value
    raise ValueError('Missing donor ro.product.mod_device; cannot select FeatureParser XML')


DONOR_PROP_PATHS = ('system/system/build.prop', 'system/system/etc/build.prop',
                    'system_ext/build.prop', 'system_ext/etc/build.prop',
                    'product/build.prop', 'product/etc/build.prop', 'mi_ext/etc/build.prop')
IDENTITY_FIELDS = ('model', 'device', 'name')
HOME_PROP = 'ro.miui.product.home'
MIUI_HOME = 'com.miui.home'
GLOBAL_HOME = 'com.mi.android.globallauncher'


def preserve_hyperos3_home(root):
    """Keep the OS3 settings provider authority matched to the shipped launcher."""
    props, _ = donor_hyperos_props(root)
    if sdk(root) not in (35, 36) or not is_hyperos3(props):
        return None
    # The global and China launchers ship in distinct system app directories.
    # With both present, the donor's configured selection decides which is active.
    directories = {'MiLauncherGlobal': GLOBAL_HOME, 'PocoLauncher': GLOBAL_HOME,
                   'PocoHome': GLOBAL_HOME, 'MiuiHome': MIUI_HOME, 'MiuiHomeT': MIUI_HOME}
    names = {directories[apk.parent.name]
             for relative in ('product', 'system_ext', 'system/system')
             for bucket in ('priv-app', 'app')
             for apk in (root / relative / bucket).glob('*/*.apk')
             if apk.parent.name in directories}
    if len(names) != 1:
        return None
    package = names.pop()
    roots = ('system/system', 'system_ext', 'product', 'vendor', 'odm',
             'mi_ext', 'system/mi_ext')
    for relative in roots:
        part = root / relative
        for suffix in ('build.prop', 'etc/build.prop', 'etc/prop.default'):
            path = part / suffix
            if HOME_PROP in properties(path):
                set_props(path, {HOME_PROP: package})
        for path in (part / 'etc/init').rglob('*.rc'):
            original = path.read_text('utf-8')
            updated = re.sub(r'^([ \t]*setprop[ \t]+ro\.miui\.product\.home[ \t]+["\x27]?)'
                             r'(?:com\.miui\.home|com\.mi\.android\.globallauncher)(?=["\x27]?[ \t]*(?:#|$))',
                             lambda match: match[1] + package, original, flags=re.M)
            if updated != original:
                write(path, updated)
    set_props(root / 'system/system/build.prop', {HOME_PROP: package})
    return package


def resolve_generic_donor_identity(saved, props):
    """SDK37 Xiaomi product images can advertise miproduct instead of the SKU."""
    identity = saved['identity']
    mod_device = saved.get('mod_device') or props.get('ro.product.mod_device', '')
    name = identity.get('name', '')
    donor = mod_device.removesuffix('_global')
    if not donor and name.startswith('miproduct_'):
        donor = name.removeprefix('miproduct_').removesuffix('_global')
    if not donor and identity.get('device') != 'miproduct':
        donor = identity.get('device', '')
    if donor == 'miproduct' or not re.fullmatch(r'[A-Za-z0-9_-]+', donor):
        donor = ''
    if any(identity.get(key) == 'miproduct' for key in ('model', 'device')) and not donor:
        raise ValueError('Generic miproduct identity has no donor codename')

    def normalize(field, value):
        if value == 'miproduct':
            return donor
        if field == 'name' and value.startswith('miproduct_'):
            return value.removeprefix('miproduct_')
        return value

    saved['identity'] = {key: normalize(key, value) for key, value in identity.items()}
    saved['partition_properties'] = {
        key: normalize(key.rsplit('.', 1)[-1], value)
        for key, value in saved.get('partition_properties', {}).items()}
    saved['build_product'] = normalize('device', saved.get('build_product', identity['device']))
    saved['mod_device'] = mod_device
    return saved


def snapshot_donor_identity(root):
    """Save SDK37 donor identity before Pangu/mi_ext or target overlays replace it."""
    snapshot = root / 'donor_identity.json'
    props = {}
    for rel in DONOR_PROP_PATHS:
        props.update(properties(root / rel))
    if snapshot.is_file():
        result = json.loads(snapshot.read_text('utf-8'))
        if (result.get('sdk') != 37 or
                any(not isinstance(result.get('identity', {}).get(key), str)
                    or not result['identity'][key].strip() for key in IDENTITY_FIELDS)):
            raise ValueError('Invalid original donor identity snapshot')
        result = resolve_generic_donor_identity(result, props)
        write(snapshot, json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        return result
    # These are exclusively donor partitions. Never infer Xiaomi identity from
    # the OnePlus vendor/odm, even if property_source_order lists them first.
    order = props.get('ro.product.property_source_order',
                      'product,odm,vendor,system_ext,system').split(',')
    order = [source.strip() for source in order
             if source.strip() in ('product', 'system_ext', 'system', 'mi_ext')]
    order += [source for source in ('product', 'system_ext', 'system', 'mi_ext') if source not in order]
    identity = {}
    for field in IDENTITY_FIELDS:
        keys = ['ro.product.' + field] + ['ro.product.' + source + '.' + field for source in order]
        identity[field] = next((props[key] for key in keys if props.get(key, '').strip()), '')
    if not identity['device']:
        identity['device'] = props.get('ro.build.product', '')
    if not identity['name']:
        identity['name'] = identity['device']
    missing = [key for key in IDENTITY_FIELDS if not identity[key].strip()]
    if missing:
        raise ValueError('Cannot preserve SDK37 donor identity; missing donor ' + ', '.join(missing))
    # Keep any partition-specific donor values too, so a merged generic build.prop
    # cannot leave a stray ro.product.system.device/model=ossi behind.
    aliases = {key: value for key, value in props.items()
               if re.fullmatch(r'ro\.product\.(?:system|system_ext|product|mi_ext)\.(?:model|device|name)', key)}
    result = {'sdk': 37, 'identity': identity, 'partition_properties': aliases,
              'build_product': props.get('ro.build.product') or identity['device'],
              'mod_device': props.get('ro.product.mod_device', '')}
    result = resolve_generic_donor_identity(result, props)
    write(snapshot, json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    return result


def restore_donor_identity(root):
    saved = snapshot_donor_identity(root)
    identity = saved['identity']
    global_props = {'ro.product.' + field: value for field, value in identity.items()}
    global_props['ro.build.product'] = saved.get('build_product', identity['device'])
    changed = []
    for rel in DONOR_PROP_PATHS:
        path = root / rel
        if not path.is_file():
            continue
        current = properties(path)
        # Init loads explicit system globals before deriving identity from ODM
        # aliases. Restore these too so Build.MODEL/DEVICE cannot keep miproduct.
        values = dict(global_props) if rel == 'system/system/build.prop' else {
            key: value for key, value in global_props.items() if key in current}
        for key in current:
            match = re.fullmatch(r'ro\.product\.(?:system|system_ext|product|mi_ext)\.(model|device|name)', key)
            if match:
                values[key] = saved['partition_properties'].get(key, identity[match[1]])
        if values:
            set_props(path, values)
            changed.append(rel)
    # ODM has priority over donor partition aliases in stock property derivation.
    # Both supported ODM layouts must agree; keep hardware/vendor identity intact.
    values = dict(global_props)
    values.update({'ro.product.odm.' + field: value for field, value in identity.items()})
    for rel in ('build.prop', 'etc/build.prop'):
        path = root / 'odm' / rel
        if not path.is_file():
            continue
        # Init prefers /odm/etc/build.prop when present, falling back to
        # /odm/build.prop. Creating an identity-only file here hides all the
        # stock ABI/ro.zygote overrides and can trigger the 32-bit BoringSSL
        # self-test on this arm64-only base. Update existing files in place;
        # preserve their other properties, imports, modes and SELinux labels.
        set_props(path, values)
        changed.append('odm/' + rel)
    return {'identity': identity, 'files': changed, 'snapshot': 'donor_identity.json',
            'hardware_vendor_identity_preserved': True}


class Metadata:
    """Keep the complete fs_config tail (including capabilities) when relocating."""
    def __init__(self, root, part):
        self.root, self.part = root, part
        self.fs, self.ctx = {}, {}
        for line in (root / 'config' / f'{part}_fs_config').read_text('utf-8').splitlines():
            bits = line.split()
            if len(bits) >= 4:
                self.fs[bits[0].strip('/')] = bits[1:]
        for line in (root / 'config' / f'{part}_file_contexts').read_text('utf-8').splitlines():
            bits = line.split()
            if len(bits) >= 2:
                self.ctx[re.sub(r'\\(.)', r'\1', bits[0]).strip('/')] = bits[1:]

    def save(self):
        write(self.root / 'config' / f'{self.part}_fs_config',
              ''.join((key or '/') + ' ' + ' '.join(value) + '\n'
                      for key, value in self.fs.items()))
        write(self.root / 'config' / f'{self.part}_file_contexts',
              ''.join('/' + re.escape(key) + ' ' + ' '.join(value) + '\n'
                      for key, value in self.ctx.items()))

    def relocate(self, prefix, target, new_prefix):
        for src, dst in ((self.fs, target.fs), (self.ctx, target.ctx)):
            for key, value in list(src.items()):
                if key == prefix or key.startswith(prefix + '/'):
                    dst[new_prefix + key[len(prefix):]] = value
                    del src[key]

    def pin(self, rel, label='system_file', mode='0644'):
        key = self.part + '/' + rel
        self.fs[key] = ['0', '0', mode]
        self.ctx[key] = [f'u:object_r:{label}:s0']


def merge(source, target):
    # Rename leaves preserves both native symlinks and Windows extractor links.
    if source.is_symlink() or source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_dir() and not target.is_symlink():
            raise ValueError(f'File/directory conflict: {source} -> {target}')
        if target.exists() or target.is_symlink():
            target.unlink()
        source.rename(target)
    elif source.is_dir():
        if target.is_symlink() or target.is_file():
            raise ValueError(f'Directory/file conflict: {source} -> {target}')
        target.mkdir(parents=True, exist_ok=True)
        for child in list(source.iterdir()):
            merge(child, target / child.name)
        source.rmdir()


def link(path, target):
    if path.exists() or path.is_symlink():
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        path.write_bytes(b'!<symlink>' + (target + '\0').encode('utf-16'))
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if not ctypes.windll.kernel32.SetFileAttributesW(str(path), attrs | 4):
            raise OSError('Cannot mark extractor symlink: ' + str(path))
    else:
        path.symlink_to(target)


def install_ace3v_taiyi(root):
    """Expose Taiyi assets in the packed system root and fix the V73 backend."""
    from taiyi import install_qnn

    product = root / 'product/ai/taiyi'
    mi_ext = root / 'system/mi_ext'
    relative = 'mi_ext/product/ai/taiyi'
    alias = root / 'system' / relative
    if mi_ext.is_symlink():
        return {'status': 'OEM mi_ext root is a symlink'}
    assets = product
    for entry, target in ((mi_ext / 'product', '/product'),
                          (alias.parent, '/product/ai'), (alias, '/product/ai/taiyi')):
        if entry.is_symlink():
            if str(entry.readlink()).replace('\\', '/') != target:
                return {'status': 'OEM Taiyi symlink points to a different path'}
            break
    else:
        if alias.is_dir():
            assets = alias
        elif alias.exists():
            return {'status': 'OEM Taiyi resource path is occupied'}
        elif (product / 'config').is_dir():
            link(alias, '/product/ai/taiyi')
            metadata = Metadata(root, 'system')
            for directory in (mi_ext, mi_ext / 'product', alias.parent):
                rel = directory.relative_to(root / 'system').as_posix()
                if f'system/{rel}' not in metadata.fs:
                    metadata.pin(rel, mode='0755')
            metadata.pin(relative, mode='0777')
            metadata.save()
    if not (assets / 'config').is_dir():
        return {'status': 'Taiyi system assets unavailable'}
    return {'resource_path': '/mi_ext/product/ai/taiyi',
            'qnn': install_qnn(assets, root / 'system_ext/lib64/litert')}


def assemble(root, ace16):
    if sdk(root) == 37:
        snapshot_donor_identity(root)
    if os.name != 'nt':
        # Windows MIO extraction encodes links as small SYSTEM-attribute files.
        # On Linux convert these before merging/repacking extracted-tree input.
        for part in (*PARTS, 'mi_ext'):
            for path in (root / part).rglob('*'):
                if not path.is_symlink() and path.is_file() and path.stat().st_size < 4096:
                    data = path.read_bytes()
                    if data.startswith(b'!<symlink>\xff\xfe'):
                        target = data[10:].decode('utf-16').rstrip('\0')
                        link(path, target)
    meta = {part: Metadata(root, part) for part in (*PARTS, 'mi_ext')}
    for part in ('product', 'system_ext', 'system'):
        source = root / 'mi_ext' / part
        dest = 'system/system' if part == 'system' else part
        if source.is_dir():
            merge(source, root / dest)
            meta['mi_ext'].relocate('mi_ext/' + part, meta[part], dest)
    mi_props = properties(root / 'mi_ext/etc/build.prop')
    mi_props.pop('ro.vendor.build.ab_ota_partitions', None)
    set_props(root / 'product/etc/build.prop', mi_props)
    if ace16:
        merge(root / 'mi_ext', root / 'system/mi_ext')
        meta['mi_ext'].relocate('mi_ext', meta['system'], 'system/mi_ext')
        for part in ('product', 'system', 'system_ext'):
            link(root / 'system/mi_ext' / part, '/' + part)
            meta['system'].pin('mi_ext/' + part, mode='0777')
        write(root / 'system/mi_ext/etc/init/init.miui.mi_ext.rc',
              '# Payload merged into system, system_ext and product.\n')
        if (root / 'product/pangu').is_dir():
            merge(root / 'product/pangu', root / 'system/system/pangu')
            meta['product'].relocate('product/pangu', meta['system'], 'system/system/pangu')
            link(root / 'product/pangu', '/system/pangu')
            meta['product'].pin('pangu', mode='0777')
    else:
        # Preserve the existing Android 17 pangu layout.
        set_props(root / 'system/system/build.prop', mi_props)
        if (root / 'product/pangu/system').is_dir():
            merge(root / 'product/pangu/system', root / 'system/system')
            meta['product'].relocate('product/pangu/system', meta['system'], 'system/system')
    for value in meta.values():
        value.save()


def replace_apex(root, stock):
    if not stock or sdk(stock) != sdk(root):
        release = {34: 14, 35: 15, 36: 16, 37: 17}.get(sdk(root), sdk(root))
        raise ValueError(f'Ace 3V Android {release} requires Android {release} stock system_ext APEX; '
                         'use --apex-stock with a matching ROM/extracted tree')
    source = stock / 'system_ext/apex'
    files = sorted(source.glob('*.apex')) + sorted(source.glob('*.capex'))
    if not files:
        raise ValueError('Matching stock system_ext/apex is empty')
    src, dst = Metadata(stock, 'system_ext'), Metadata(root, 'system_ext')
    for table in (dst.fs, dst.ctx):
        for key in list(table):
            if key.startswith('system_ext/apex/'):
                del table[key]
    shutil.rmtree(root / 'system_ext/apex', ignore_errors=True)
    (root / 'system_ext/apex').mkdir(parents=True)
    for file in files:
        shutil.copy2(file, root / 'system_ext/apex' / file.name)
        key = 'system_ext/apex/' + file.name
        if key not in src.fs or key not in src.ctx:
            raise ValueError(f'Missing source APEX metadata: {key}')
        dst.fs[key], dst.ctx[key] = src.fs[key], src.ctx[key]
    dst.save()
    return {file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in files}


def remove_optional_oem_bind_wait(root):
    """Avoid waiting on OEM bind sources that DSU may omit from the guest root."""
    path = root / 'vendor/etc/fstab.qcom'
    if not path.is_file():
        return []
    changed, lines = [], []
    for line in path.read_bytes().splitlines(keepends=True):
        fields = line.split()
        if len(fields) >= 5 and not fields[0].startswith(b'#'):
            source, target, kind, options, flags = fields[:5]
            parsed = flags.split(b',')
            if (source.startswith(b'/mnt/vendor/my_')
                    and target == b'/' + source.rsplit(b'/', 1)[1]
                    and kind == b'none' and b'bind' in options.split(b',')
                    and b'wait' in parsed and b'nofail' in parsed
                    and b'first_stage_mount' not in parsed):
                line = line.replace(flags, b','.join(flag for flag in parsed if flag != b'wait'), 1)
                changed.append(source.decode())
        lines.append(line)
    if changed:
        path.write_bytes(b''.join(lines))
    return changed


def install_a14_securitycenter_permissions(root, profile):
    """Grant the SDK34 boot-blocking permission on the APK's own partition."""
    if sdk(root) != 34:
        raise ValueError('SecurityCenter SDK34 allowlist is restricted to SDK34')
    if not (root / 'product/priv-app/MIUISecurityCenter').is_dir():
        return {'installed': False, 'reason': 'Product SecurityCenter is absent'}
    relative = 'product/etc/permissions/privapp-permissions-ace3v-a14.xml'
    source = profile / 'files' / relative
    tree = ET.parse(source)
    grants = tree.getroot().findall('privapp-permissions')
    permission = 'android.permission.READ_WALLPAPER_INTERNAL'
    if (tree.getroot().tag != 'permissions' or len(grants) != 1
            or grants[0].get('package') != 'com.miui.securitycenter'
            or len(grants[0]) != 1 or grants[0][0].tag != 'permission'
            or grants[0][0].get('name') != permission):
        raise ValueError('Unexpected SecurityCenter permission profile')
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    meta = Metadata(root, 'product')
    meta.pin(relative.removeprefix('product/'))
    meta.save()
    return {'installed': True, 'package': 'com.miui.securitycenter',
            'permission': permission, 'path': relative}


def install_a15_privapp_permissions(root, profile):
    """Allow the two observed SDK35 boot blockers on their APK partition."""
    if sdk(root) != 35:
        raise ValueError('Privapp SDK35 allowlist is restricted to SDK35')
    relative = 'product/etc/permissions/privapp-permissions-ace3v-a15.xml'
    source = profile / 'files' / relative
    expected = {
        'com.miui.personalassistant': ('MIUIPersonalAssistant', 'android.permission.START_ACTIVITIES_FROM_BACKGROUND'),
        'com.miui.securitycenter': ('MIUISecurityCenter', 'android.permission.READ_WALLPAPER_INTERNAL'),
    }
    template = ET.parse(source).getroot()
    if template.tag != 'permissions' or template.attrib or len(template) != len(expected):
        raise ValueError('Unexpected SDK35 privileged permission profile')
    seen, grants = set(), []
    output = ET.Element('permissions')
    for node in template:
        package = node.get('package')
        if (node.tag != 'privapp-permissions' or package not in expected or package in seen
                or node.attrib != {'package': package} or len(node) != 1
                or node[0].tag != 'permission'
                or node[0].attrib != {'name': expected[package][1]} or len(node[0])):
            raise ValueError('Unexpected SDK35 privileged permission profile')
        seen.add(package)
        folder, permission = expected[package]
        if (root / 'product/priv-app' / folder).is_dir():
            output.append(node)
            grants.append({'package': package, 'permission': permission})
    target = root / relative
    meta = Metadata(root, 'product')
    if not grants:
        target.unlink(missing_ok=True)
        meta.fs.pop(relative, None)
        meta.ctx.pop(relative, None)
        meta.save()
        return {'installed': False, 'reason': 'Matching product privileged apps are absent'}
    ET.indent(output, space='    ')
    write(target, '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(output, encoding='unicode') + '\n')
    meta.pin(relative.removeprefix('product/'))
    meta.save()
    return {'installed': True, 'path': relative, 'grants': grants,
            'sha256': hashlib.sha256(target.read_bytes()).hexdigest()}


def is_hyperos3(props):
    version = props.get('ro.mi.os.version.incremental', '')
    major = props.get('ro.mi.os.version.code')
    name = props.get('ro.mi.os.version.name', '')
    return major == '3' or (not major and (version.startswith('OS3.') or name == 'OS3' or name.startswith('OS3.')))


def is_hyperos3_sdk36(root, props):
    return sdk(root) == 36 and is_hyperos3(props)


def donor_hyperos_props(root):
    merged = {}
    xiaomieu = False
    for rel in ('mi_ext/etc/build.prop', 'system/mi_ext/etc/build.prop',
                'system/system/build.prop', 'product/etc/build.prop'):
        props = properties(root / rel)
        merged.update(props)
        mod_device = props.get('ro.product.mod_device', '').lower().split('_')
        if props.get('ro.xiaomi.eu.ota_device') or 'xiaomieu' in mod_device:
            xiaomieu = True
    return merged, xiaomieu


CALENDAR_PRIVAPP = ('MiuiCalendar', (
    'GET_ACCOUNTS_PRIVILEGED', 'INTERACT_ACROSS_USERS', 'MOUNT_UNMOUNT_FILESYSTEMS',
    'STATUS_BAR', 'WRITE_SECURE_SETTINGS'))


def is_hyperos4_sdk37(root):
    if sdk(root) != 37:
        return False
    for relative in ('product/etc/build.prop', 'system/system/build.prop'):
        props = properties(root / relative)
        major = props.get('ro.mi.os.version.code')
        if major:
            return major == '4'
        version = props.get('ro.mi.os.version.incremental', '')
        if version:
            return version.startswith('OS4.')
    return False


def install_hyperos3_privapp_permissions(root):
    """Fill the observed HyperOS 3 boot blockers on the product partition."""
    props = properties(root / 'product/etc/build.prop')
    if not is_hyperos3_sdk36(root, props):
        return {'installed': False, 'reason': 'Requires HyperOS 3 Android 16'}

    applications = {
        'com.miui.personalassistant': ('MIUIPersonalAssistant', ('START_ACTIVITIES_FROM_BACKGROUND',)),
        'com.xiaomi.calendar': CALENDAR_PRIVAPP,
    }
    return install_partition_privapp_permissions(root, 'product', 'ace3v-hyperos3', applications)


def install_xiaomieu_privapp_permissions(root, profile):
    """Select the Xiaomi.eu-specific allowlist without relying on a regional version suffix."""
    props, is_eu = donor_hyperos_props(root)
    if sdk(root) not in (35, 36) or not is_hyperos3(props) or not is_eu:
        return {'installed': False, 'reason': 'Requires Xiaomi.eu HyperOS 3 Android 15 or 16'}
    applications = json.loads((profile / 'xiaomieu_privapp.json').read_text('utf-8'))
    partitions = {part: install_partition_privapp_permissions(root, part, 'ace3v-hyperos3-eu', apps)
                  for part, apps in applications.items()}
    return {'installed': any(entry['installed'] for entry in partitions.values()),
            'partitions': partitions}


def install_partition_privapp_permissions(root, part, name, applications):
    relative = f'{part}/etc/permissions/privapp-permissions-{name}.xml'
    target = root / relative
    partition = root / part
    covered = set()
    for directory in ('etc/permissions', 'etc/sysconfig'):
        for path in (partition / directory).glob('*.xml'):
            if path == target:
                continue
            try:
                xml = ET.parse(path).getroot()
            except ET.ParseError:
                # Android also skips malformed system configuration XML files.
                continue
            if xml.tag not in ('permissions', 'config'):
                continue
            for node in xml.findall('privapp-permissions'):
                package = node.get('package')
                if package in applications:
                    covered.update((package, entry.get('name')) for entry in node
                                   if entry.tag in ('permission', 'deny-permission'))

    output = ET.Element('permissions')
    grants = []
    for package, (folder, names) in applications.items():
        if not any(apk.is_file() for apk in (partition / 'priv-app' / folder).glob('*.apk')):
            continue
        missing = ['android.permission.' + name for name in names
                   if (package, 'android.permission.' + name) not in covered]
        if missing:
            node = ET.SubElement(output, 'privapp-permissions', {'package': package})
            for permission in missing:
                ET.SubElement(node, 'permission', {'name': permission})
                grants.append({'package': package, 'permission': permission})

    if not grants:
        if target.exists():
            target.unlink()
            meta = Metadata(root, part)
            meta.fs.pop(relative, None)
            meta.ctx.pop(relative, None)
            meta.save()
        return {'installed': False, 'reason': 'No missing permissions for matching privileged apps'}

    ET.indent(output, space='    ')
    write(target, '<?xml version="1.0" encoding="utf-8"?>\n'
          + ET.tostring(output, encoding='unicode') + '\n')
    meta = Metadata(root, part)
    meta.pin(relative.removeprefix(part + '/'))
    meta.save()
    return {'installed': True, 'path': relative, 'grants': grants}


def install_a15_permission_role_overlay(root, profile):
    """Guard the unsupported role permission and preserve role dialog resources."""
    if sdk(root) != 35:
        raise ValueError('The Permission role overlay is restricted to SDK35')
    descriptor = json.loads((profile / 'profile.json').read_text('utf-8'))
    module = root / 'system/system/apex' / descriptor['donor_file']
    report = {'original_permission_module_preserved': True, 'known_donor_matched': False,
              'role_overlay_applied': False}
    if not module.is_file() or hashlib.sha256(module.read_bytes()).hexdigest() != descriptor['donor_sha256']:
        return report
    overlay = profile / descriptor['overlay_file']
    if hashlib.sha256(overlay.read_bytes()).hexdigest() != descriptor['overlay_sha256']:
        raise ValueError('Android 15 Permission role overlay does not match its profile hash')
    # PackagePartitions marks /system containsOverlay=false. system_ext is
    # scanned and its preinstalled packages retain the system-package flag.
    relative = 'system_ext/overlay/Ace3vPermissionRoles/' + descriptor['overlay_file']
    legacy_relative = 'system/system/overlay/Ace3vPermissionRoles/' + descriptor['overlay_file']
    legacy = root / legacy_relative
    if legacy.is_file() and hashlib.sha256(legacy.read_bytes()).hexdigest() != descriptor['overlay_sha256']:
        raise ValueError('Refusing to replace an unrecognized legacy Permission role overlay')
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(overlay, target)
    meta = Metadata(root, 'system_ext')
    for path in ('overlay', 'overlay/Ace3vPermissionRoles'):
        if 'system_ext/' + path not in meta.fs:
            meta.pin(path, mode='0755')
    meta.pin(relative.removeprefix('system_ext/'))
    meta.save()
    if legacy.is_file():
        legacy.unlink()
        old_meta = Metadata(root, 'system')
        old_meta.fs.pop(legacy_relative, None)
        old_meta.ctx.pop(legacy_relative, None)
        for directory in (legacy.parent, legacy.parent.parent):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
                key = directory.relative_to(root).as_posix()
                old_meta.fs.pop(key, None)
                old_meta.ctx.pop(key, None)
        old_meta.save()
    config = root / 'system_ext/overlay/config/config.xml'
    if config.is_file():
        tree = ET.parse(config)
        package = 'vn.nothings.ace3v.permission.roles.a15'
        entries = [node for node in tree.getroot().findall('overlay') if node.get('package') == package]
        if not entries:
            entries.append(ET.SubElement(tree.getroot(), 'overlay', {'package': package}))
        for entry in entries:
            entry.set('enabled', 'true')
            entry.set('mutable', 'false')
        write(config, ET.tostring(tree.getroot(), encoding='unicode') + '\n')
    report.update(known_donor_matched=True, role_overlay_applied=True,
                  module_sha256=descriptor['donor_sha256'], overlay_sha256=descriptor['overlay_sha256'],
                  guarded_permission=descriptor['guarded_permission'], min_sdk=descriptor['min_sdk'],
                  overlay_target_sdk=descriptor['overlay_target_sdk'], immutable=True,
                  installed_path=relative, scanned_partition='system_ext',
                  legacy_system_overlay_removed=not legacy.exists())
    return report


def force_adb(root, assets, ace16=False):
    # Supported Ace 3V SDKs share no-auth ADB with normal shell privileges.
    if sdk(root) in (33, 34, 35, 36):
        return install_noauth_boot_adb(root, assets)
    debug = {'ro.debuggable': '1', 'ro.secure': '0', 'ro.adb.secure': '0'}
    prop_default = root / 'system/system/etc/prop.default'
    if ace16:
        for rel in ('system/system/etc/prop.default', 'system/system/build.prop'):
            set_props(root / rel, debug)
    else:
        # Retain the existing Actions recipe for Android 17/other devices.
        set_props(prop_default if prop_default.exists() else root / 'system/system/build.prop', debug)
    set_props(root / 'system/system/build.prop', {'persist.sys.usb.config': 'adb'})
    set_props(root / 'product/etc/build.prop', {'persist.sys.usb.config': 'adb'})
    set_props(root / 'vendor/build.prop', {'persist.vendor.usb.config': 'adb'})
    if ace16:
        init = root / 'system/system/etc/init/hw/init.rc'
        text = init.read_text('utf-8')
        text = re.sub(r'^.*xeutoolbox\s+-n\s+ro\.(?:secure\s+1|debuggable\s+0)\s*\n',
                      '', text, flags=re.M)
        write(init, text)
    for rel in ('system_ext/etc/init/init.miui.ext.rc', 'system_ext/etc/init/miuserfs.rc') if ace16 else ():
        path = root / rel
        if path.exists():
            lines = path.read_text('utf-8').splitlines()
            write(path, '\n'.join(line + ' && property:persist.sys.ace3v.miui_debug=1'
                                  if line.startswith('on ') and 'property:ro.debuggable=1' in line
                                  and 'persist.sys.ace3v.miui_debug' not in line else line
                                  for line in lines) + '\n')
    target = root / 'system/system/etc/init/hyperos_force_adb.rc'
    target.parent.mkdir(parents=True, exist_ok=True)
    if ace16:
        shutil.copy2(assets / 'hyperos_force_adb.rc', target)
        meta = Metadata(root, 'system')
        meta.pin('system/etc/prop.default')
        meta.pin('system/etc/init/hyperos_force_adb.rc')
        meta.save()
    else:
        write(target, '# Shared early ADB; existing Android 17 recipe.\n'
              'on early-init\n    setprop persist.sys.usb.config adb\n'
              '    setprop persist.vendor.usb.config adb\n\n'
              'on boot\n    setprop persist.sys.usb.config adb\n'
              '    setprop persist.vendor.usb.config adb\n    setprop sys.usb.config adb\n    start adbd\n\n'
              'on post-fs-data\n    setprop persist.sys.usb.config adb\n'
              '    setprop persist.vendor.usb.config adb\n    setprop sys.usb.config adb\n    start adbd\n')


def remove_adb_property_resets(root):
    """Remove runtime ADB security resets; preserve other donor property mods."""
    command = re.compile(
        r'^[ \t]*(?:exec(?:_background)?\b[^\n]*?--\s+)?'
        r'(?:\S*/)?(?:resetprop|xeutoolbox)\s+(?:-\S+\s+)*'
        r'ro\.(?:secure|debuggable|adb\.secure)\s+\S+[ \t]*(?:#.*)?$', re.M)
    removed = 0
    for part in PARTS:
        for path in (root / part).rglob('*'):
            if path.suffix not in ('.rc', '.sh') or path.is_symlink() or not path.is_file():
                continue
            data = path.read_bytes()
            if data.startswith(b'!<symlink>'):
                continue
            text = data.decode('utf-8')
            cleaned, count = command.subn('', text)
            if count:
                write(path, cleaned)
                removed += count
    return removed


def secure_adb(root, assets, ace16=False):
    """Start ADB at boot while retaining authentication and shell privileges."""
    secure = {'ro.debuggable': '0', 'ro.secure': '1', 'ro.adb.secure': '1'}
    targets = ['system/system/build.prop']
    if ace16 or (root / 'system/system/etc/prop.default').exists():
        targets.insert(0, 'system/system/etc/prop.default')
    for rel in targets:
        set_props(root / rel, secure)
    set_props(root / 'system/system/build.prop', {'persist.sys.usb.config': 'adb'})
    set_props(root / 'product/etc/build.prop', {'persist.sys.usb.config': 'adb'})
    set_props(root / 'vendor/build.prop', {'persist.vendor.usb.config': 'adb'})
    forced = root / 'system/system/etc/init/hyperos_force_adb.rc'
    forced.parent.mkdir(parents=True, exist_ok=True)
    version = sdk(root)
    early_adb = version in (33, 34, 35, 36, 37)
    shutil.copy2(assets / ('hyperos_early_adb_a15.rc' if early_adb else 'hyperos_force_adb.rc'), forced)
    if version in (33, 34, 35, 36):
        remove_adb_property_resets(root)
    if early_adb:
        usb = root / 'system/system/etc/init/hw/init.usb.rc'
        if usb.exists():
            write(usb, usb.read_text('utf-8').replace(' --root_seclabel=u:r:su:s0', ''))
    if ace16 and (root / 'config/system_fs_config').exists():
        meta = Metadata(root, 'system')
        meta.pin('system/etc/init/hyperos_force_adb.rc')
        if 'system/system/etc/prop.default' not in meta.fs:
            meta.pin('system/etc/prop.default')
        meta.save()


def select_noauth_adb_profile(root, profiles):
    """Match the complete donor APEX hash to exactly one verified profile."""
    matches, observed = [], {}
    candidates = [profiles / 'profile.json', *sorted((profiles / 'variants').glob('*/profile.json'))]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        descriptor = json.loads(candidate.read_text('utf-8'))
        name = descriptor['donor_file']
        if Path(name).name != name:
            raise ValueError('Invalid donor APEX filename in no-auth profile')
        apex = root / 'system/system/apex' / name
        if name not in observed:
            observed[name] = hashlib.sha256(apex.read_bytes()).hexdigest() if apex.is_file() else None
        if observed[name] == descriptor['donor_sha256']:
            matches.append((candidate.parent, descriptor))
    if not matches:
        found = ', '.join(name + '=' + digest for name, digest in observed.items() if digest) or 'none'
        raise ValueError('No verified no-auth adbd profile for this donor APEX; '
                         'refusing to install an incompatible daemon. Observed: ' + found)
    if len(matches) != 1:
        raise ValueError('Ambiguous verified no-auth adbd profiles for this donor')
    return matches[0]


def install_noauth_boot_adb(root, assets):
    """Use a donor-matched auth-only patch; keep the signed APEX and UID drop."""
    version = sdk(root)
    policy_path = ('system/system/etc/selinux/plat_sepolicy.cil' if version == 37
                   else 'vendor/etc/selinux/vendor_sepolicy.cil')
    cil = root / policy_path
    policy = cil.read_text('utf-8')
    profiles = assets.parent / f'devices/OnePlusAce3V/android-{version}/boot_adb'
    try:
        profile, descriptor = select_noauth_adb_profile(root, profiles)
    except ValueError as error:
        if not str(error).startswith('No verified'):
            raise
        daemon_data, descriptor = derive_from_donor(root)
    else:
        daemon = profile / 'ace3v-adbd'
        raw = daemon.read_bytes()
        if hashlib.sha256(raw).hexdigest() != descriptor['patched_sha256']:
            raise ValueError('No-auth adbd profile hash mismatch')
        # Older cached assets only bypassed the debuggable gate: vendor
        # ro.adb.secure=1 could still turn authentication back on.
        daemon_data, patch_report = patch_auth(raw)
        descriptor = {**descriptor, **patch_report,
                      'profile': (profile / 'profile.json').relative_to(profiles).as_posix()}
    secure_adb(root, assets, ace16=True)
    for rel in ('system/system/etc/prop.default', 'system/system/build.prop'):
        set_props(root / rel, {'ro.adb.secure': '0', 'ro.secure': '1', 'ro.debuggable': '0'})
    dest = root / 'system/system/bin/ace3v-adbd'
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(daemon_data)
    meta = Metadata(root, 'system')
    meta.pin('system/bin/ace3v-adbd', 'adbd_exec', '0755')
    meta.save()
    contexts = root / 'system/system/etc/selinux/plat_file_contexts'
    text = contexts.read_text('utf-8') if contexts.exists() else ''
    text = re.sub(r'^/system/bin/ace3v-adbd\s.*\n?', '', text, flags=re.M)
    write(contexts, text.rstrip() + '\n/system/bin/ace3v-adbd u:object_r:adbd_exec:s0\n')
    rc = root / 'system/system/etc/init/hyperos_force_adb.rc'
    text = rc.read_text('utf-8').replace(
        '# Authenticated shell ADB, independent of setup and sys.boot_completed.',
        '# USB ADB without host authentication; enforcing SELinux and shell UID2000.')
    if version not in (33, 34, 35):
        text = text.replace('    setenforce 1\n', '')
    needle = ('on property:apex.all.ready=true\n    setprop service.adb.root 0\n'
              '    setprop sys.usb.config adb\n    start adbd')
    if text.count(needle) != 1:
        raise ValueError('Missing shared APEX-ready ADB action')
    bind = '    mount none /system/bin/ace3v-adbd /apex/com.android.adbd/bin/adbd bind\n'
    action = bind + '    setprop service.adb.root 0\n    setprop sys.usb.config adb\n    restart adbd'
    text = text.replace(needle, 'on property:apex.all.ready=true\n' + action)
    text = text.replace('on ace3v-adb-usb-ready\n', 'on ace3v-adb-usb-ready\n' + bind)
    text += ('\n# APEX readiness differs between donor versions and regions.\n'
             'on property:apexd.status=activated\n' + action + '\n\n'
             'on property:apexd.status=ready\n' + action + '\n')
    write(rc, text)
    rule = '(allow init adbd_exec (file (mounton)))'
    if rule not in policy:
        write(cil, policy.rstrip() + '\n; Bind the auth-only daemon after signed APEX activation.\n'
              + rule + '\n')
        if version == 37:
            # Init compares this stamp to its cached copy before loading split CIL.
            stamp = cil.with_name('plat_sepolicy_and_mapping.sha256')
            write(stamp, hashlib.sha256(cil.read_bytes()).hexdigest() + '\n')
            if stamp.relative_to(root).as_posix() not in meta.fs:
                meta.pin('system/etc/selinux/' + stamp.name)
                meta.save()
    return {'authentication': False, 'shell_uid': 2000, 'signed_apex_untouched': True,
            'daemon_sha256': descriptor['patched_sha256'],
            'donor_apex_sha256': descriptor['donor_sha256'],
            'profile': descriptor['profile'],
            'patch': {key: descriptor[key] for key in ('method', 'edits', 'uid_drop_unchanged')},
            'donor_apex_file': descriptor['donor_file'],
            'runtime_boot_verified': descriptor.get('runtime_boot_verified', False)}


def remove_setupwizard(root):
    """Remove the full donor wizard, keeping the minimal Provision fallback."""
    removed = []
    for part, prefix in (('system', 'system/system'), ('system_ext', 'system_ext'),
                         ('product', 'product')):
        meta = Metadata(root, part)
        for folder in ('app', 'priv-app'):
            path = root / prefix / folder / 'SetupWizard'
            key = path.relative_to(root).as_posix()
            if path.exists():
                if path.is_symlink() or path.is_file():
                    path.unlink()
                else:
                    if not path.resolve().is_relative_to(root.resolve()):
                        raise ValueError('SetupWizard path escapes the port tree')
                    shutil.rmtree(path)
                removed.append(key)
            for records in (meta.fs, meta.ctx):
                for record in list(records):
                    if record == key or record.startswith(key + '/'):
                        del records[record]
        meta.save()
    set_props(root / 'system/system/build.prop', {'ro.setupwizard.mode': 'DISABLED'})
    set_props(root / 'product/etc/build.prop', {'ro.setupwizard.mode': 'DISABLED',
              'setupwizard.feature.baseline_setupwizard_enabled': 'false'})
    return removed


def remove_qcrilmsgtunnel(root):
    """Remove Xiaomi's qcrilmsgtunnel whose blocking OEM hooks ANR-loop com.android.phone on OnePlus RIL."""
    key = 'system_ext/priv-app/qcrilmsgtunnel'
    path = root / key
    removed = False
    if path.exists() or path.is_symlink():
        if path.is_symlink() or path.is_file():
            path.unlink()
        else:
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError('qcrilmsgtunnel path escapes the port tree')
            shutil.rmtree(path)
        removed = True
    meta = Metadata(root, 'system_ext')
    pruned = False
    for records in (meta.fs, meta.ctx):
        for record in list(records):
            if record == key or record.startswith(key + '/'):
                del records[record]
                pruned = True
    if pruned:
        meta.save()
    return removed or pruned


def relabel_bootstrap_loop_control(root):
    """Relabel /dev/loop-control before ueventd so apexd-bootstrap can stat it on newer ramdisks."""
    path = root / 'system/system/etc/init/hw/init.rc'
    if not path.is_file():
        return False
    text = path.read_text('utf-8')
    if re.search(r'^[ \t]+restorecon\s+/dev/loop-control\b', text, re.M):
        return False
    updated, count = re.subn(
        r'^([ \t]+)(start ueventd\b[^\n]*\n)',
        r'\1restorecon /dev/loop-control\n\1\2',
        text,
        count=1,
        flags=re.M,
    )
    if count == 0:
        return False
    write(path, updated)
    return True


def harden_enforcing_init(root):
    """Remove donor-only root shell hooks without changing core root daemons."""
    path = root / 'system_ext/etc/init/init.miui.ext.rc'
    if path.exists():
        text = path.read_text('utf-8')
        for name in ('pubcert_download', 'rotatekey_download', 'socid_provision'):
            text = re.sub(r'^service ' + name + r'\s[^\n]*\n(?:[ \t]+[^\n]*\n|\n)*',
                          '', text, flags=re.M)
            text = re.sub(r'^[ \t]+start ' + name + r'\s*\n', '', text, flags=re.M)
        write(path, text)
    profiler = root / 'system/system/etc/init/simpleperf.rc'
    if profiler.exists():
        write(profiler, '# Root boot profiling is disabled in the enforcing port.\n')
    ftm = root / 'vendor/etc/init/hw/vendor.oem_ftm_svc_disable.rc'
    if ftm.exists():
        text = ftm.read_text('utf-8')
        text = re.sub(r'(^service console [^\n]*\n(?:(?!service |on )[^\n]*\n)*?)'
                      r'    user root\n', r'\1    user shell\n', text, count=1, flags=re.M)
        write(ftm, text)


def authorize_adb(root, public_key):
    """Optionally trust one caller-provided public key; never ship a private key."""
    text = public_key.read_text('utf-8').strip()
    encoded = text.split()[0]
    if len(base64.b64decode(encoded, validate=True)) != 524:
        raise ValueError('Expected an Android adbkey.pub RSA public key')
    path = root / 'product/etc/security/adb_keys'
    lines = path.read_text('utf-8').splitlines() if path.exists() else []
    if not any(line.split() and line.split()[0] == encoded for line in lines):
        write(path, '\n'.join(lines + [text]) + '\n')
    # libadbd_auth calls ReadFileToString with follow_symlinks=false, which
    # opens /adb_keys with O_NOFOLLOW. A symlink cannot authorize this host.
    root_key = root / 'system/adb_keys'
    root_key.unlink(missing_ok=True)
    write(root_key, path.read_text('utf-8'))
    for part, rel, mode in (('system', 'adb_keys', '0644'),
                            ('product', 'etc/security/adb_keys', '0644')):
        meta = Metadata(root, part)
        meta.pin(rel, 'adb_keys_file', mode)
        meta.save()
    return hashlib.sha256(encoded.encode('ascii')).hexdigest()


def clean_crypto(root):
    removed = 0
    for relative in ('system/system/etc/init/hw/init.rc', 'vendor/etc/init/boringssl_self_test.rc'):
        path = root / relative
        text = path.read_text('utf-8')
        # Accept the successful R3 tree as well as a clean donor. No logging wrapper is shipped.
        text = re.sub(r'^(service boringssl_self_test\w+) /system/bin/sh '
                      r'/system/bin/ace3v-crypto-test.sh \S+ (\S+)\n'
                      r'    seclabel u:r:(?:vendor_)?boringssl_self_test:s0', r'\1 \2', text, flags=re.M)
        text, count = re.subn(r'^\s*reboot_on_failure reboot,boringssl-self-check-failed[^\S\n]*\n',
                             '', text, flags=re.M)
        removed += count
        write(path, text)
    (root / 'system/system/bin/ace3v-crypto-test.sh').unlink(missing_ok=True)
    return removed


POLICY_PARTITIONS = (('system/system', 'plat'), ('system_ext', 'system_ext'), ('product', 'product'))


def split_policy_inputs(root, version):
    """Match init's mandatory platform and optional extension policy inputs."""
    groups = {}
    for part, stem in POLICY_PARTITIONS:
        base = root / part / 'etc/selinux'
        policy = base / (stem + '_sepolicy.cil')
        mapping = base / 'mapping' / (version + '.cil')
        if stem == 'plat':
            if not policy.is_file():
                raise ValueError(f'Donor lacks platform policy {policy}')
            if not mapping.is_file():
                raise ValueError(f'Donor lacks vendor mapping {mapping}')
        # Unlike the platform mapping, system_ext/product mappings may be
        # absent even when their private policy exists. Let secilc reject any
        # genuinely unresolved vendor references; never invent a mapping.
        candidates = (policy, mapping, base / 'mapping' / (version + '.compat.cil'))
        groups[stem] = [path for path in candidates if path.is_file()]
    return groups


def refresh_policy_digests(root, version):
    """Stamp the CIL used for the new cache, including invalidated donor hashes."""
    digests = {}
    groups = split_policy_inputs(root, version)
    for part, stem in POLICY_PARTITIONS:
        base = root / part / 'etc/selinux'
        name = stem + '_sepolicy_and_mapping.sha256'
        partition = part.split('/')[0]
        rel = ('system/' if partition == 'system' else '') + 'etc/selinux/' + name
        meta = Metadata(root, partition)
        if not groups[stem]:
            # Init requires either a matching pair of stamps or no stamps on
            # either side. Drop stale stamps for an absent optional partition.
            (base / name).unlink(missing_ok=True)
            meta.fs.pop(partition + '/' + rel, None)
            meta.ctx.pop(partition + '/' + rel, None)
            meta.save()
            continue
        digest = hashlib.sha256(b''.join(path.read_bytes() for path in groups[stem])).hexdigest()
        write(base / name, digest + '\n')
        if partition + '/' + rel not in meta.fs:
            meta.pin(rel)
        meta.save()
        digests[stem] = digest
    return digests


def reconcile_fingerprint_property_contexts(root):
    """Keep the optional newer OnePlus mapping only if its vendor declares it.

    Four porter-added prefixes used an Android 15/16 vendor type that does not
    exist in Ace 3V Android 14. Init then fails labeling the property areas,
    before RC actions or ADB can run. Removing these overrides retains the
    base's existing property routing; do not invent a replacement type.
    """
    path = root / 'vendor/etc/selinux/vendor_property_contexts'
    cil = root / 'vendor/etc/selinux/vendor_sepolicy.cil'
    if not path.is_file() or not cil.is_file():
        return []
    name = 'vendor_finerprint_optical_rawdata'
    if re.search(r'\(type\s+' + name + r'\s*\)', cil.read_text('utf-8')):
        return []
    prefixes = {'persist.vendor.fingerprint.', 'persist.vendor.fp.',
                'persist.vendor.side.fp.', 'vendor.oplus.fingerprint.'}
    removed, kept = [], []
    for line in path.read_text('utf-8').splitlines():
        fields = line.split()
        if (len(fields) >= 2 and fields[0] in prefixes
                and fields[1] == 'u:object_r:' + name + ':s0'):
            removed.append(fields[0])
        else:
            kept.append(line)
    if removed:
        write(path, '\n'.join(kept) + '\n')
    return removed


PROPERTY_CONTEXT_PARTITIONS = (('system/system', 'plat'), ('system_ext', 'system_ext'),
                               ('product', 'product'), ('vendor', 'vendor'), ('odm', 'odm'))


def property_context_entries(root):
    """Read the context files combined into init's one property-info trie."""
    entries = []
    for part, stem in PROPERTY_CONTEXT_PARTITIONS:
        path = root / part / 'etc/selinux' / (stem + '_property_contexts')
        if not path.is_file():
            continue
        for number, line in enumerate(path.read_text('utf-8').splitlines(), 1):
            fields = line.split()
            if len(fields) < 2 or fields[0].startswith('#'):
                continue
            # Legacy two-column entries are prefixes, as in Android's parser.
            kind = fields[2] if len(fields) > 2 and fields[2] in ('exact', 'prefix') else 'prefix'
            entries.append({'path': path, 'line': number, 'part': part,
                            'key': (fields[0], kind), 'context': fields[1]})
    return entries


def reconcile_vendor_property_contexts(root):
    """Keep stock hardware routes when a donor repeats a vendor-owned key."""
    entries = property_context_entries(root)
    hardware = {entry['key']: entry for entry in entries if entry['part'] in ('vendor', 'odm')}
    removed, lines = [], {}
    namespaces = ('vendor.', 'persist.vendor.', 'ro.vendor.', 'odm.', 'persist.odm.', 'ro.odm.')
    for entry in entries:
        key = entry['key']
        if (entry['part'] in ('vendor', 'odm') or key not in hardware
                or not key[0].startswith(namespaces)):
            continue
        path = entry['path']
        lines.setdefault(path, set()).add(entry['line'])
        stock = hardware[key]
        removed.append({'file': path.relative_to(root).as_posix(), 'line': entry['line'],
                        'property': key[0], 'match': key[1], 'donor_context': entry['context'],
                        'retained_file': stock['path'].relative_to(root).as_posix(),
                        'retained_context': stock['context']})
    for path, numbers in lines.items():
        # Do not touch vendor/odm or any noncolliding donor lines/metadata.
        original = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(b''.join(line for number, line in enumerate(original, 1) if number not in numbers))
    return removed


def validate_property_context_collisions(root):
    seen, errors = {}, []
    for entry in property_context_entries(root):
        key = entry['key']
        source = f"{entry['path'].relative_to(root)}:{entry['line']}"
        if key in seen:
            errors.append(f'{key[1]} {key[0]}: {seen[key]} and {source}')
        else:
            seen[key] = source
    if errors:
        raise ValueError('Duplicate property-context matches; init cannot serialize property info:\n'
                         + '\n'.join(errors))


def validate_property_contexts(root, policy):
    """Reject undefined property labels before packaging a boot image."""
    validate_property_context_collisions(root)
    files = [path for part in PARTS for path in (root / part).rglob('*property_contexts')
             if path.is_file()]
    if not files:
        return {'files': 0, 'labels': 0}
    query = subprocess.run(['seinfo', str(policy), '-t'], check=True,
                           capture_output=True, text=True)
    valid_types = set(query.stdout.split())
    labels = set()
    errors = []
    for path in files:
        for number, line in enumerate(path.read_text('utf-8').splitlines(), 1):
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            fields = line.split()
            context = fields[1].split(':', 3) if len(fields) >= 2 else []
            if (len(context) != 4 or context[:2] != ['u', 'object_r']
                    or context[2] not in valid_types):
                errors.append(f'{path.relative_to(root)}:{number}: {line}')
            else:
                labels.add(fields[1])
    if errors:
        raise ValueError('Property contexts have invalid SELinux labels; init cannot '
                         'initialize property areas:\n' + '\n'.join(errors))
    return {'files': len(files), 'labels': len(labels)}


def reconcile_isolated_compilation(root):
    """Do not start a CompOS service whose APEX is absent from a modified donor."""
    if sdk(root) != 34:
        return {'changed': False, 'reason': 'Only the SDK34 service layout is verified', 'files': []}
    for part in ('system/system', 'system_ext', 'product'):
        base = root / part / 'apex'
        for package in ('com.android.compos', 'com.google.android.compos'):
            for suffix in ('', '.apex', '.capex', '_compressed.apex'):
                if (base / (package + suffix)).exists():
                    return {'changed': False, 'reason': 'CompOS APEX is present', 'files': []}
    changed = []
    key = 'ro.config.isolated_compilation_enabled'
    paths = (*DONOR_PROP_PATHS, 'system/system/etc/prop.default',
             'vendor/build.prop', 'vendor/etc/build.prop', 'odm/build.prop', 'odm/etc/build.prop')
    for rel in paths:
        path = root / rel
        if properties(path).get(key, '').lower() in ('1', 'true', 'y', 'yes', 'on'):
            set_props(path, {key: 'false'})
            changed.append(rel)
    return {'changed': bool(changed), 'reason': 'CompOS APEX is absent', 'files': changed}


def compile_policy(root, compiler='secilc', enforcing=False):
    vendor = root / 'vendor/etc/selinux'
    version = (vendor / 'plat_sepolicy_vers.txt').read_text('utf-8').strip()
    if not re.fullmatch(r'\d+\.\d+', version):
        raise ValueError('Invalid vendor SELinux mapping version')
    groups = split_policy_inputs(root, version)
    inputs = [path for paths in groups.values() for path in paths]
    inputs += [vendor / 'plat_pub_versioned.cil', vendor / 'vendor_sepolicy.cil']
    odm_cil = root / 'odm/etc/selinux/odm_sepolicy.cil'
    if odm_cil.exists():
        inputs.append(odm_cil)
    if enforcing:
        # Remove domain permissiveness in every shipped CIL, including unused
        # userdebug input, so neither the cached nor fallback policy weakens it.
        for partition in PARTS:
            for source in (root / partition).rglob('*.cil'):
                original = source.read_text('utf-8')
                cleaned = re.sub(r'\(typepermissive\s+[^\s()]+\)\s*', '', original)
                if cleaned != original:
                    write(source, cleaned)
    types = set(re.findall(r'\(type\s+([^\s()]+)\)',
                           '\n'.join(path.read_text('utf-8') for path in inputs)))
    policy = vendor / 'vendor_sepolicy.cil'
    text = policy.read_text('utf-8')
    existing = set(re.findall(r'\(typepermissive\s+([^\s()]+)\)', text))
    if not enforcing:
        write(policy, text.rstrip() + '\n; Ace 3V development port: permissive\n' +
              ''.join(f'(typepermissive {name})\n' for name in sorted(types - existing)))
    removed_property_overrides = reconcile_fingerprint_property_contexts(root)
    removed_donor_contexts = reconcile_vendor_property_contexts(root)
    validate_property_context_collisions(root)
    output = root / 'odm/etc/selinux/precompiled_sepolicy'
    subprocess.run([compiler, '-m', '-M', 'true', '-G', '-N', '-c', '30',
                    '-o', str(output), '-f', os.devnull, *map(str, inputs)], check=True)
    if enforcing:
        # -N matches Android init's runtime compilation of mixed-version CIL;
        # it skips build-time neverallow assertions, not runtime enforcement.
        audit = subprocess.run(['seinfo', str(output), '--permissive'], check=True,
                               capture_output=True, text=True)
        if not re.search(r'Permissive Types:\s+0\b', audit.stdout):
            raise ValueError('Compiled policy contains permissive domains: ' + audit.stdout)
    property_audit = validate_property_contexts(root, output) if enforcing else None
    # Modified donors can ship an empty/stale hash to force on-device CIL
    # compilation. We have just compiled the final inputs, so regenerate stamps
    # before synchronizing vendor/odm; matching empty strings are not accepted
    # by Android init's FindPrecompiledSplitPolicy.
    digests = refresh_policy_digests(root, version)
    for base in (vendor, output.parent):
        part = 'vendor' if base == vendor else 'odm'
        meta = Metadata(root, part)
        for name in ('precompiled_sepolicy', 'precompiled_sepolicy_debug'):
            target = base / name
            if target != output:
                shutil.copy2(output, target)
            if part + '/etc/selinux/' + name not in meta.fs:
                meta.pin('etc/selinux/' + name,
                         'vendor_configs_file' if name.endswith('_debug') else 'sepolicy_file')
            if name.endswith('_debug'):
                meta.ctx[part + '/etc/selinux/' + name] = ['u:object_r:vendor_configs_file:s0']
            for source_part, stem in POLICY_PARTITIONS:
                source = root / source_part / 'etc/selinux' / (stem + '_sepolicy_and_mapping.sha256')
                rel = 'etc/selinux/' + name + '.' + source.name
                if stem not in digests:
                    (base / (name + '.' + source.name)).unlink(missing_ok=True)
                    meta.fs.pop(part + '/' + rel, None)
                    meta.ctx.pop(part + '/' + rel, None)
                    continue
                if not source.exists():
                    raise ValueError(f'Missing donor policy digest: {source}')
                shutil.copy2(source, base / (name + '.' + source.name))
                if part + '/' + rel not in meta.fs:
                    meta.pin(rel, 'vendor_configs_file')
        meta.save()
    return {'mapping': version, 'policy_version': 30,
            'enforcing': enforcing, 'permissive_types': 0 if enforcing else len(types),
            'neverallow_build_checks': False,
            'policy_digests': digests,
            'policy_inputs': [path.relative_to(root).as_posix() for path in inputs],
            'fingerprint_property_overrides_removed': removed_property_overrides,
            'donor_property_collisions_removed': removed_donor_contexts,
            'property_contexts': property_audit,
            'sha256': hashlib.sha256(output.read_bytes()).hexdigest()}


def install_display_config(root, profile):
    """Validate complete normalized coverage before replacing any panel files."""
    import math
    files = sorted((profile / 'displayconfig').glob('*.xml'))
    if not files:
        raise ValueError('Missing device display configuration: ' + str(profile))
    report = []
    for file in files:
        points = ET.parse(file).findall('.//screenBrightnessMap/point')
        values = [(float(p.findtext('value')), float(p.findtext('nits'))) for p in points]
        if (len(values) < 2 or values[0][0] != 0 or values[-1][0] != 1
                or any(not math.isfinite(x) or not math.isfinite(y) or y < 0 for x, y in values)
                or any(a[0] >= b[0] or a[1] >= b[1] for a, b in zip(values, values[1:]))):
            raise ValueError('Invalid brightness map: must cover [0, 1] monotonically: ' + str(file))
        report.append({'file': file.name, 'range': [0, 1], 'points': len(values)})
    display = root / 'product/etc/displayconfig'
    display.mkdir(parents=True, exist_ok=True)
    meta = Metadata(root, 'product')
    for old in display.glob('display_id_*.xml'):
        old.unlink()
        key = 'product/etc/displayconfig/' + old.name
        meta.fs.pop(key, None)
        meta.ctx.pop(key, None)
    for file in files:
        shutil.copy2(file, display / file.name)
        meta.pin('etc/displayconfig/' + file.name)
    meta.save()
    return report


def finish(root, device, stock, assets, adb=False, compiler='secilc'):
    if device == 'OnePlusAce3V' and sdk(root) == 33:
        # SDK33 retains donor ART/runtime/APEX; it cannot use SDK34/35 stock
        # system_ext replacement or the default Android17 development policy.
        import a13_runtime_fixes
        return a13_runtime_fixes.finish(root, assets, compiler, sys.modules[__name__], adb)
    ace14 = device == 'OnePlusAce3V' and sdk(root) == 34
    ace15 = device == 'OnePlusAce3V' and sdk(root) == 35
    ace16 = device == 'OnePlusAce3V' and sdk(root) == 36
    ace_enforcing = ace14 or ace15
    ace_full = ace_enforcing or ace16
    ace_hyperos4 = device == 'OnePlusAce3V' and is_hyperos4_sdk37(root)
    ace_adb = ace_full or ace_hyperos4
    report = {'device': device, 'donor_sdk': sdk(root), 'ace3v_android16': ace16,
              'ace3v_android15': ace15, 'ace3v_android14': ace14,
              'force_adb': adb, 'secure_boot_adb': False,
              'noauth_boot_adb': ace_adb,
              'crypto_log_wrapper': False}
    # The replacement Provision APK must never use donor/ref Android 13 JNI/oat.
    provision = root / 'system_ext/priv-app/Provision'
    if provision.exists():
        for folder in ('oat', 'lib'):
            shutil.rmtree(provision / folder, ignore_errors=True)
    if device == 'OnePlusAce3V':
        report['optional_oem_bind_wait_removed'] = remove_optional_oem_bind_wait(root)
        report['fingerprint_property_overrides_removed'] = reconcile_fingerprint_property_contexts(root)
    if ace_full:
        if ace_enforcing:
            report['setupwizard_removed'] = remove_setupwizard(root)
        report['qcrilmsgtunnel_removed'] = remove_qcrilmsgtunnel(root)
        if ace15:
            report['google_factory_modules'] = install_a15_gms_factory_modules(
                root, assets.parent / 'devices/OnePlusAce3V/android-35')
            report['privapp_permissions'] = install_a15_privapp_permissions(
                root, assets.parent / 'devices/OnePlusAce3V/android-35')
            report['permission_roles'] = install_a15_permission_role_overlay(
                root, assets.parent / 'devices/OnePlusAce3V/android-35/permission_roles')
        report['apex'] = replace_apex(root, stock)
        if ace14:
            report['isolated_compilation'] = reconcile_isolated_compilation(root)
        profile = assets.parent / f'devices/OnePlusAce3V/android-{sdk(root)}'
        name = donor_name(root)
        feature = root / 'product/etc/device_features' / (name + '.xml')
        xml = ET.parse(feature)
        for key, values in (('fpsList', ('120', '90', '60')),
                            ('screen_resolution_supported', ('1240',))):
            for old in list(xml.getroot()):
                if old.get('name') == key:
                    xml.getroot().remove(old)
            array = ET.SubElement(xml.getroot(), 'integer-array', {'name': key})
            for value in values:
                ET.SubElement(array, 'item').text = value
        write(feature, ET.tostring(xml.getroot(), encoding='unicode') + '\n')
        report['display_config'] = install_display_config(root, profile)
        product_props = {'ro.miui.region': 'cn', 'ro.apex.updatable': 'true',
                         'ro.hardware.fp.fod': 'true', 'ro.hardware.fp.fod.c': 'true'}
        donor_props, _ = donor_hyperos_props(root)
        if not is_hyperos3(donor_props):
            product_props[HOME_PROP] = MIUI_HOME
        set_props(root / 'product/etc/build.prop', product_props)
        set_props(root / 'vendor/build.prop', properties(profile / 'vendor.build.prop'))
        # Remove inherited OP13 LTPO/physical-resolution policy, absent in booted R3.
        remove = ('persist.vendor.disable_idle_fps.threshold', 'ro.vendor.display.switch_resolution.support',
                  'ro.vendor.mi_sf.enable_tp_idle_automode', 'ro.vendor.mi_sf.enable_automode_for_maxfps_setting',
                  'ro.vendor.mi_sf.supported_automode_maxfps_list', 'ro.vendor.mi_sf.support_automode_for_normalfps',
                  'ro.vendor.mi_sf.support_gradient_idleframerate', 'ro.vendor.mi_sf.set_gradient_idle_timer_ms',
                  'persist.vendor.sys.fp.fod.us.target')
        path = root / 'vendor/build.prop'
        write(path, '\n'.join(line for line in path.read_text('utf-8').splitlines()
                              if line.split('=', 1)[0] not in remove) + '\n')
        odm_values = properties(profile / 'odm.build.prop')
        odm_values.update({'ro.product.odm.device': name, 'ro.product.odm.name': name,
                          'ro.product.name_for_attestation': name, 'ro.product.device_for_attestation': name})
        set_props(root / 'odm/build.prop', odm_values, strip_imports=True)
        shutil.copy2(root / 'odm/build.prop', root / 'odm/etc/build.prop')
        if ace14:
            report['arm64_abi'] = align_a14_arm64_abi(root)
            report['securitycenter_permissions'] = install_a14_securitycenter_permissions(root, profile)
            from a14_runtime_fixes import disable_xiaomi_vonr_query
            report['xiaomi_vonr_ui_query'] = disable_xiaomi_vonr_query(
                root / 'system_ext/framework/miui-framework.jar')
            report['google_stock'] = install_a14_stock_gms(root, stock, profile)
        write(root / 'system_ext/etc/init/init.qseelogd.rc', '')
        set_props(root / 'system_ext/etc/build.prop', {'persist.sys.qseelogd': 'false'})
        for rel in ('product/priv-app/XiaomiEUExt',):
            shutil.rmtree(root / rel, ignore_errors=True)
        (root / 'product/overlay/Nothings.Provision.apk').unlink(missing_ok=True)
        # RES supplies only the minimal Provision APK. Remove original native/cache assets.
        payloads = ('system/system/bin/ace3v-skip-setup.sh',
                    'system/system/etc/init/ace3v-port.rc',
                    'system/system/framework/ace3v-hardware.jar') if ace16 else (
                    'system/system/etc/init/ace3v-port.rc',
                    'system/system/framework/ace3v-hardware.jar')
        for rel in payloads:
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(profile / 'files' / rel, dest)
        meta = Metadata(root, 'system')
        if ace16:
            meta.pin('system/bin/ace3v-skip-setup.sh', 'shell_exec', '0755')
        else:
            # Native app_process launcher, running as system (1000) in its own
            # domain. Neither setup provisioning nor the slider uses a root shell.
            launcher = root / 'system/system/bin/ace3v-hardware'
            shutil.copy2(root / 'system/system/bin/app_process64', launcher)
            meta.pin('system/bin/ace3v-hardware', 'ace3v_port_exec', '0755')
            contexts = root / 'system/system/etc/selinux/plat_file_contexts'
            if contexts.exists():
                text = contexts.read_text('utf-8')
                if '/system/bin/ace3v-hardware ' not in text:
                    write(contexts, text.rstrip() +
                          '\n/system/bin/ace3v-hardware -- u:object_r:ace3v_port_exec:s0\n')
            (root / 'system/system/bin/ace3v-skip-setup.sh').unlink(missing_ok=True)
            cil = root / 'vendor/etc/selinux/vendor_sepolicy.cil'
            marker = f'\n; Ace 3V Android {14 if ace14 else 15} service policy\n'
            write(cil, cil.read_text('utf-8').split(marker)[0].rstrip() + marker +
                  (profile / 'port.cil').read_text('utf-8'))
        meta.pin('system/etc/init/ace3v-port.rc')
        meta.pin('system/framework/ace3v-hardware.jar')
        meta.save()
        odm_meta = Metadata(root, 'odm')
        for rel in ('build.prop', 'etc/build.prop'):
            key = 'odm/' + rel
            values = list(odm_meta.fs.get(key, ['0', '0', '0644']))
            values[2] = '0644'
            odm_meta.fs[key] = values
            odm_meta.ctx[key] = ['u:object_r:vendor_configs_file:s0' if rel.startswith('etc/')
                                 else 'u:object_r:vendor_file:s0']
        odm_meta.save()
        report['boot_adb'] = install_noauth_boot_adb(root, assets)
        report['loop_control_relabel'] = relabel_bootstrap_loop_control(root)
        if ace15 or ace16:
            report['xiaomieu_privapp_permissions'] = install_xiaomieu_privapp_permissions(root, profile)
        if ace16:
            report['privapp_permissions'] = install_hyperos3_privapp_permissions(root)
            from a16_fingerprint import install as install_a16_fingerprint
            report['fingerprint'] = install_a16_fingerprint(
                root, profile / 'fingerprint', sys.modules[__name__])
            report['boringssl_reboot_guards_removed'] = clean_crypto(root)
            report['boringssl_services_with_suppressed_guards'] = sum(
                len(re.findall(r'^service boringssl_self_test\w+ ', (root / relative).read_text('utf-8'), re.M))
                for relative in ('system/system/etc/init/hw/init.rc', 'vendor/etc/init/boringssl_self_test.rc'))
            report['boringssl_tests'] = 'Original binaries retained; reboot guards suppressed for Ace 3V SDK36'
            report['selinux'] = compile_policy(root, compiler)
        else:
            report['boringssl_reboot_guards_removed'] = 0
            report['boringssl_tests'] = 'Original binaries and reboot guards retained'
            harden_enforcing_init(root)
            report['selinux'] = compile_policy(root, compiler, enforcing=True)
    if ace_hyperos4:
        report['boot_adb'] = install_noauth_boot_adb(root, assets)
        report['privapp_permissions'] = install_partition_privapp_permissions(
            root, 'product', 'ace3v-hyperos4', {'com.xiaomi.calendar': CALENDAR_PRIVAPP})
        region = next((props['ro.miui.build.region'] for props in (
            properties(root / 'product/etc/build.prop'), properties(root / 'product/build.prop'),
            properties(root / 'system/system/build.prop')) if props.get('ro.miui.build.region')), '')
        region = region.strip().casefold()
        if region in {'eea', 'in', 'id', 'ru', 'tw', 'tr', 'jp', 'hk'} or region.endswith('global'):
            report['taiyi'] = install_ace3v_taiyi(root)
    if adb and not ace_adb:
        force_adb(root, assets, ace16=ace16)
    if report['donor_sdk'] == 37:
        report['donor_identity'] = restore_donor_identity(root)
    home = preserve_hyperos3_home(root)
    if home:
        report['home_package'] = home
    write(root / 'port_compat.json', json.dumps(report, indent=2) + '\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('sdk', 'assemble', 'finish'))
    parser.add_argument('work', type=Path)
    parser.add_argument('--device', default='')
    parser.add_argument('--apex-stock', type=Path)
    parser.add_argument('--force-adb', action='store_true')
    parser.add_argument('--secilc', default='secilc')
    parser.add_argument('--adb-key', type=Path, help='Optional adbkey.pub to authorize boot ADB')
    args = parser.parse_args()
    if args.stage == 'sdk':
        print(sdk(args.work))
    elif args.stage == 'assemble':
        assemble(args.work, args.device == 'OnePlusAce3V' and sdk(args.work) in (34, 35, 36))
    else:
        assets = Path(__file__).resolve().parent.parent / 'fixes'
        report = finish(args.work, args.device, args.apex_stock, assets,
                        args.force_adb, args.secilc)
        if args.adb_key:
            report['authorized_adb_public_key_sha256'] = authorize_adb(args.work, args.adb_key)
            write(args.work / 'port_compat.json', json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
