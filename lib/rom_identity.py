"""Read stock device identity and name the output from the untouched donor."""

import argparse
import json
from pathlib import Path
import re
import unicodedata

from port_compat import DONOR_PROP_PATHS, properties


GENERIC = {'android', 'aosp', 'generic', 'miproduct', 'ossi', 'unknown', 'none', 'null'}
BRANDS = {'oneplus': 'OnePlus', '一加': 'OnePlus', 'oppo': 'OPPO',
          'realme': 'realme', '真我': 'realme'}
NAME_PARTS = ('my_product', 'my_manifest', 'my_stock', 'odm', 'vendor',
              'system_ext', 'product', 'system')
HARDWARE_PARTS = ('odm', 'vendor', 'my_manifest', 'my_product', 'my_stock',
                  'system_ext', 'product', 'system')
VERSION = re.compile(r'(?:OS|V)\d+(?:\.\d+){2,4}(?:\.[A-Z0-9]+)?\b', re.I)


def identifier(value):
    return bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', value)
                and value.casefold() not in GENERIC)


def market_name(value):
    value = ' '.join(value.split())
    for prefix, brand in BRANDS.items():
        if value.casefold().startswith(prefix):
            suffix = value[len(prefix):].strip()
            return f'{brand} {suffix}' if suffix else brand
    return value


def stock_identity(db, root):
    def pick(keys, parts=(), accept=bool, transform=str):
        for key in keys:
            candidates = db.get(key, ())
            if parts:
                rank = {part: index for index, part in enumerate(parts)}
                candidates = sorted(candidates, key=lambda item: rank.get(
                    item[1].relative_to(root).parts[0], len(parts)))
            for raw, path in candidates:
                value = transform(raw.strip('"'))
                if accept(value):
                    return {'value': value, 'source': f'{path.relative_to(root).as_posix()}:{key}',
                            'confidence': 'high'}
        return None

    model = pick(('ro.product.odm.model', 'ro.product.vendor.model', 'ro.product.model',
                  'ro.product.system.model', 'ro.product.product.model'), HARDWARE_PARTS, identifier)
    device = pick(('ro.product.odm.device', 'ro.product.vendor.device', 'ro.product.device',
                   'ro.product.system.device', 'ro.product.product.device', 'ro.build.product'),
                  HARDWARE_PARTS, identifier)
    brand = pick(('ro.oplus.image.system_ext.brand', 'ro.product.odm.brand',
                  'ro.product.vendor.brand', 'ro.product.brand', 'ro.product.system.brand',
                  'ro.product.product.brand'), NAME_PARTS, bool,
                 lambda raw: BRANDS.get(raw.casefold(), ''))
    model_values = {item['value'].casefold() for item in (model, device) if item}

    def is_marketing_name(value):
        name = value.casefold()
        return (name not in (model_values | GENERIC | set(BRANDS))
                and len(value) <= 120 and any(char.isalnum() for char in value)
                and not re.fullmatch(r'(?:RMX|CPH|P[A-Z]{2}|OPD)\d{3,5}', value, re.I))

    market = pick(('ro.vendor.oplus.market.enname', 'ro.vendor.realme.market.enname',
                   'ro.product.odm.marketname', 'ro.vendor.oplus.market.name',
                   'ro.vendor.realme.market.name', 'ro.product.marketname',
                   'ro.product.vendor.marketname', 'ro.product.product.marketname'),
                  NAME_PARTS, is_marketing_name, market_name)
    if not brand and market:
        brand = next((dict(market, value=label) for label in BRANDS.values()
                      if market['value'].startswith(label + ' ')), None)
    return {'model': model, 'device': device, 'brand': brand, 'market_name': market}


def read_profile(path):
    return dict((key.strip(), value.strip()) for line in path.read_text('utf-8').splitlines()
                if not line.lstrip().startswith('#')
                for key, separator, value in (line.partition('='),) if separator)


def select_profile(identity, directory, override=None):
    profiles = {conf.parent.name: read_profile(conf)
                for conf in sorted(directory.glob('*/device.conf')) if conf.parent.name != '_template'}
    if override:
        if override not in profiles:
            raise ValueError(f'Unknown device profile: {override}')
        return override, profiles[override]
    model_keys = ('model', 'match_models')
    device_keys = ('match_devices',) if identity['model'] else ('match_devices', *model_keys)
    for field, keys in (('model', model_keys), ('device', device_keys)):
        item = identity[field]
        if not item:
            continue
        field_value = item['value'].casefold()
        matches = [name for name, profile in profiles.items()
                   if any(field_value == alias.strip().casefold() for key in keys
                          for alias in profile.get(key, '').split(','))]
        if len(matches) > 1:
            raise ValueError(f'Ambiguous device profile for {item["value"]}: {", ".join(matches)}')
        if matches:
            return matches[0], profiles[matches[0]]
    return '', {}


def donor_info(root, sdk):
    # Product/mi_ext contain Xiaomi release identity, while system properties
    # may only contain an AOSP incremental or a generic SSI codename.
    paths = ('mi_ext/build.prop',) + tuple(reversed(DONOR_PROP_PATHS))
    rows = [properties(root / path) for path in paths]

    def values(*keys):
        return (row[key] for key in keys for row in rows if row.get(key))

    version = next((match[0].upper() for value in values('ro.mi.os.version.incremental',
                    'ro.product.build.version.incremental', 'ro.build.version.incremental',
                    'ro.system.build.version.incremental') if (match := VERSION.search(value))), '')
    codename = ''
    for value in values('ro.product.mod_device', 'ro.product.product.device', 'ro.product.device',
                        'ro.product.product.name', 'ro.product.system.device', 'ro.build.product'):
        value = value.lower().removeprefix('miproduct_')
        value = re.sub(r'_(?:(?:eea|in|id|ru|tw|tr|jp|hk)_)?global$', '', value)
        if identifier(value):
            codename = value
            break
    android = next((value for value in values('ro.build.version.release',
                    'ro.system.build.version.release', 'ro.product.build.version.release')
                    if re.fullmatch(r'\d+(?:\.\d+)*', value)), '')
    family = 'MIUI' if version.startswith('V') or (not version and sdk == 33) else 'HyperOS'
    return {'family': family, 'version': version, 'codename': codename,
            'android': android or str(sdk - 20), 'sdk': sdk}


def ascii_slug(text, limit):
    text = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')
    return re.sub(r'[^A-Za-z0-9]+', '', text)[:limit]


def output_name(target, donor, override=''):
    if override:
        if override.lower().endswith('.zip'):
            override = override[:-4]
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,159}', override):
            raise ValueError('--name must be a plain basename (letters, numbers, dots, hyphens or underscores)')
        return override
    name = ascii_slug(target['name'], 48)
    if name.casefold() in {ascii_slug(target[key], 48).casefold() for key in ('model', 'device')}:
        name = ''
    parts = (donor['family'], name, target['model'] or target['device'] or 'UnknownDevice',
             donor['codename'] or 'UnknownDonor', donor['version'] or 'UnknownVersion',
             'A' + donor['android'], 'Port')
    return '_'.join(part for part in parts if part)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work', type=Path)
    parser.add_argument('info', type=Path)
    parser.add_argument('--sdk', type=int, required=True)
    parser.add_argument('--name', default='')
    args = parser.parse_args()
    try:
        target = json.loads((args.info / 'stock_probe.json').read_text('utf-8'))['target']
        donor = donor_info(args.work, args.sdk)
        name = output_name(target, donor, args.name)
    except (OSError, ValueError) as error:
        parser.exit(1, f'ROM identity error: {error}\n')
    (args.info / 'donor_identity.json').write_text(json.dumps(donor, indent=2) + '\n', 'utf-8')
    (args.info / 'donor_code.txt').write_text(donor['codename'] + '\n', 'utf-8')
    version = donor['version'] or donor['family']
    (args.info / 'rom_version.txt').write_text(f'{version} / Android {donor["android"]}\n', 'utf-8')
    print(name)


if __name__ == '__main__':
    main()
