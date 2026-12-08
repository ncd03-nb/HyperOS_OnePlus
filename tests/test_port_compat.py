import base64
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import hashlib
import json
import xml.etree.ElementTree as ET
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
import port_compat as port
import erofs_config


class HyperOS3HomeTests(unittest.TestCase):
    def test_regional_launcher_matches_provider_on_android_15_and_16(self):
        for sdk in (35, 36):
            for folder, package in (('MiLauncherGlobal', port.GLOBAL_HOME), ('MiuiHome', port.MIUI_HOME)):
                with self.subTest(sdk=sdk, folder=folder), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    system = root / 'system/system/build.prop'
                    product = root / 'product/etc/build.prop'
                    init = root / 'system_ext/etc/init/init.miui.ext.rc'
                    port.write(system, f'ro.build.version.sdk={sdk}\n')
                    port.write(product, 'ro.mi.os.version.incremental=OS3.0.1.0\nro.miui.product.home=com.miui.home\n')
                    port.write(init, 'on boot\n    setprop ro.miui.product.home "com.miui.home"\n')
                    port.write(root / f'product/priv-app/{folder}/{folder}.apk', 'fixture')
                    self.assertEqual(port.preserve_hyperos3_home(root), package)
                    self.assertEqual(port.properties(system)[port.HOME_PROP], package)
                    self.assertEqual(port.properties(product)[port.HOME_PROP], package)
                    self.assertIn(f'setprop {port.HOME_PROP} "{package}"', init.read_text())


def fixture(root, sdk=36):
    for part in (*port.PARTS, 'mi_ext'):
        (root / part).mkdir(parents=True)
    files = {
        'system/system/build.prop': f'ro.build.version.sdk={sdk}\n',
        'system/system/bin/app_process64': 'fixture ELF',
        'system/system/etc/selinux/plat_seapp_contexts':
            'user=_app isPrivApp=true name=com.google.android.permissioncontroller domain=permissioncontroller_app type=privapp_data_file levelFrom=all\n'
            'user=_app seinfo=platform isPrivApp=true name=com.android.permissioncontroller domain=permissioncontroller_app type=privapp_data_file levelFrom=all\n'
            'user=_app seinfo=platform domain=platform_app type=app_data_file levelFrom=user\n',
        'system/system/apex/com.google.android.permission_compressed.apex': 'donor permission',
        'system/system/apex/com.google.android.adbd_compressed.apex': 'donor adbd fixture',
        'system/system/apex/com.android.adbd.capex': 'donor adbd SDK34 fixture',
        'product/etc/build.prop': f'ro.product.build.version.sdk={sdk}\n',
        'product/priv-app/MIUISecurityCenter/MIUISecurityCenter.apk': 'donor SecurityCenter',
        'mi_ext/etc/build.prop': 'ro.product.mod_device=peridot\nro.mi.os.version.name=OS3.0\n',
        'mi_ext/system/bin/moved-service': 'executable',
        'mi_ext/system_ext/lib64/moved.so': 'library',
        'mi_ext/product/etc/device_features/peridot.xml': '<features><bool name="donor_flag">true</bool></features>',
        'product/pangu/system/bin/helper': 'pangu',
        'system/system/etc/init/hw/init.rc': ''.join(
            f'service {name} {binary}\n    oneshot\n    reboot_on_failure reboot,boringssl-self-check-failed\n'
            for name, binary in (('boringssl_self_test64', '/system/bin/boringssl_self_test64'),
                                 ('boringssl_self_test_apex64', '/apex/com.android.conscrypt/bin/boringssl_self_test64')))
            + 'on boot\n    exec -- /system/bin/xeutoolbox -n ro.debuggable 0\n',
        'vendor/etc/init/boringssl_self_test.rc': 'service boringssl_self_test64_vendor /vendor/bin/boringssl_self_test64\n    oneshot\n    reboot_on_failure reboot,boringssl-self-check-failed\n',
        'vendor/etc/selinux/vendor_sepolicy.cil': '(type fixture)\n',
        'system_ext/etc/init/miuserfs.rc': 'on property:ro.debuggable=1\n    start miuserfs\n',
        'system_ext/etc/build.prop': f'ro.system_ext.build.version.sdk={sdk}\n',
        'vendor/build.prop': 'ro.product.vendor.device=OP5CFBL1\n'
            'ro.vendor.product.cpu.abilist=arm64-v8a\n'
            'ro.vendor.product.cpu.abilist32=\n'
            'ro.vendor.product.cpu.abilist64=arm64-v8a\n',
        'odm/build.prop': 'import /my_manifest/build.prop\nro.product.odm.model=PJF110\n',
        'odm/etc/build.prop': 'stock',
        'system_ext/priv-app/Provision/Provision.apk': 'old APK',
        'system_ext/priv-app/Provision/oat/arm64/Provision.odex': 'stale',
        'system_ext/priv-app/Provision/lib/arm64/libnative-jni.so': 'stale',
        'system_ext/apex/com.android.art.compatible.apex': 'donor',
    }
    for rel, value in files.items():
        port.write(root / rel, value)
    port.set_props(root / 'product/etc/build.prop', {
        'ro.product.product.model': '24069PC21G',
        'ro.product.product.device': 'peridot', 'ro.product.product.name': 'peridot_global'})
    if sdk in (36, 37):
        for name in ('com.google.android.adbd_compressed.apex', 'com.android.adbd.capex'):
            (root / 'system/system/apex' / name).unlink()
        daemon = root / 'system/system/apex/com.android.adbd/bin/adbd'
        daemon.parent.mkdir(parents=True)
        shutil.copy2(REPO / 'devices/OnePlusAce3V/android-35/boot_adb/ace3v-adbd', daemon)
    for part in (*port.PARTS, 'mi_ext'):
        paths = [root / part, *(root / part).rglob('*')]
        port.write(root / 'config' / (part + '_fs_config'), '/ 0 0 0755\n' + ''.join(
            f'{path.relative_to(root).as_posix()} 0 0 {"0755" if path.is_dir() else "0644"}\n'
            for path in paths))
        port.write(root / 'config' / (part + '_file_contexts'), '/ u:object_r:system_file:s0\n' + ''.join(
            '/' + re.escape(path.relative_to(root).as_posix()) + ' u:object_r:system_file:s0\n'
            for path in paths))
    meta = port.Metadata(root, 'mi_ext')
    meta.fs['mi_ext/system/bin/moved-service'] = ['1000', '2000', '0750', 'capabilities=0x400']
    meta.ctx['mi_ext/system/bin/moved-service'] = ['u:object_r:custom_exec:s0']
    meta.save()


class PortFlowTests(unittest.TestCase):
    def test_missing_compos_disables_donor_service_flag_without_altering_virt_apex(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '34'})
        path = self.root / 'system_ext/etc/build.prop'
        port.set_props(path, {'ro.config.isolated_compilation_enabled': 'true', 'ro.fixture': 'keep'})
        virt = self.root / 'system/system/apex/com.android.virt.apex'
        port.write(virt, 'signed donor virtualization APEX')
        result = port.reconcile_isolated_compilation(self.root)
        self.assertTrue(result['changed'])
        self.assertEqual(result['files'], ['system_ext/etc/build.prop'])
        self.assertEqual(port.properties(path)['ro.config.isolated_compilation_enabled'], 'false')
        self.assertEqual(port.properties(path)['ro.fixture'], 'keep')
        self.assertEqual(virt.read_text(), 'signed donor virtualization APEX')
        self.assertFalse(port.reconcile_isolated_compilation(self.root)['changed'])

    def test_present_compos_preserves_service_flag_for_supported_apex_layouts(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '34'})
        path = self.root / 'system_ext/etc/build.prop'
        port.set_props(path, {'ro.config.isolated_compilation_enabled': 'true'})
        before = path.read_bytes()
        for name in ('com.android.compos.apex', 'com.android.compos.capex',
                     'com.google.android.compos_compressed.apex', 'com.android.compos'):
            with self.subTest(name=name):
                apex = self.root / 'system/system/apex' / name
                if name == 'com.android.compos':
                    apex.mkdir()
                else:
                    port.write(apex, 'signed CompOS APEX')
                self.assertFalse(port.reconcile_isolated_compilation(self.root)['changed'])
                self.assertEqual(path.read_bytes(), before)
                if apex.is_dir():
                    apex.rmdir()
                else:
                    apex.unlink()

    def test_missing_compos_does_not_add_a_flag_to_donors_without_it(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '34'})
        path = self.root / 'system_ext/etc/build.prop'
        before = path.read_bytes()
        self.assertFalse(port.reconcile_isolated_compilation(self.root)['changed'])
        self.assertEqual(path.read_bytes(), before)

    def test_compos_guard_does_not_change_newer_android_module_layouts(self):
        path = self.root / 'system_ext/etc/build.prop'
        port.set_props(path, {'ro.config.isolated_compilation_enabled': 'true'})
        before = path.read_bytes()
        self.assertFalse(port.reconcile_isolated_compilation(self.root)['changed'])
        self.assertEqual(path.read_bytes(), before)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'work'
        fixture(self.root)

    def a15_assets(self, sdk=35):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': str(sdk)})
        repository = Path(self.tmp.name) / 'repository'
        shutil.copytree(REPO / 'fixes', repository / 'fixes', dirs_exist_ok=True)
        profile = repository / f'devices/OnePlusAce3V/android-{sdk}'
        shutil.copytree(REPO / f'devices/OnePlusAce3V/android-{sdk}', profile, dirs_exist_ok=True)
        apex_dir = self.root / 'system/system/apex'
        shutil.rmtree(apex_dir / 'com.android.adbd', ignore_errors=True)
        port.write(apex_dir / 'com.google.android.adbd_compressed.apex', 'donor adbd fixture')
        port.write(apex_dir / 'com.android.adbd.capex', 'donor adbd SDK34 fixture')
        descriptor_path = profile / 'boot_adb/profile.json'
        descriptor = json.loads(descriptor_path.read_text())
        descriptor['donor_sha256'] = hashlib.sha256(
            (self.root / 'system/system/apex' / descriptor['donor_file']).read_bytes()).hexdigest()
        port.write(descriptor_path, json.dumps(descriptor))
        return repository / 'fixes'

    def test_all_ace3v_sdk_flows_remove_optional_bind_wait(self):
        for sdk in (34, 35, 36, 37):
            with self.subTest(sdk=sdk):
                self.root = Path(self.tmp.name) / ('sdk' + str(sdk))
                fixture(self.root, sdk)
                port.assemble(self.root, sdk in (34, 35, 36))
                stock = Path(self.tmp.name) / ('stock' + str(sdk))
                fixture(stock, sdk)
                assets = self.a15_assets(sdk) if sdk in (34, 35) else REPO / 'fixes'
                fstab = self.root / 'vendor/etc/fstab.qcom'
                port.write(fstab, '/mnt/vendor/my_product /my_product none ro,bind wait,nofail\n'
                           '/dev/block/userdata /data f2fs rw wait,check,formattable\n')
                port.write(self.root / 'vendor/etc/selinux/vendor_sepolicy.cil', '(type fixture)\n')
                module = self.root / 'system/system/apex/com.google.android.permission_compressed.apex'
                original = module.read_bytes()
                port.set_props(self.root / 'system/system/build.prop', {
                    'ro.system.product.cpu.abilist': 'arm64-v8a,armeabi-v7a,armeabi',
                    'ro.system.product.cpu.abilist32': 'armeabi-v7a,armeabi',
                    'ro.system.product.cpu.abilist64': 'arm64-v8a'})
                with patch.object(port, 'compile_policy', return_value={'permissive_types': 0}):
                    report = port.finish(self.root, 'OnePlusAce3V', stock, assets)
                self.assertEqual(report['optional_oem_bind_wait_removed'], ['/mnt/vendor/my_product'])
                self.assertIn('none ro,bind nofail\n', fstab.read_text())
                self.assertIn('f2fs rw wait,check,formattable', fstab.read_text())
                if sdk in (34, 35, 36):
                    panel = port.properties(self.root / 'vendor/build.prop')
                    self.assertEqual(panel['ro.vendor.mi_sf.ltpo.support'], 'false')
                    self.assertEqual(panel['ro.vendor.display.idle_default_fps.support'], 'false')
                    self.assertEqual(panel['ro.vendor.display.primary_idle_refresh_rate'], '60')
                    self.assertEqual(panel['ro.vendor.display.dynamic_refresh_rate'], '120,90,60')
                if sdk == 34:
                    self.assertTrue(report['ace3v_android14'])
                    self.assertTrue(report['noauth_boot_adb'])
                    self.assertNotIn('permission_roles', report)
                    self.assertEqual(module.read_bytes(), original)
                    self.assertFalse((self.root / 'system_ext/overlay/Ace3vPermissionRoles').exists())
                    props = port.properties(self.root / 'system/system/build.prop')
                    self.assertEqual(props['ro.system.product.cpu.abilist'], 'arm64-v8a')
                    self.assertEqual(props['ro.system.product.cpu.abilist32'], '')
                    self.assertEqual(props['ro.system.product.cpu.abilist64'], 'arm64-v8a')
                    self.assertIn('arm64_abi', report)
                    grant = self.root / report['securitycenter_permissions']['path']
                    self.assertTrue(report['securitycenter_permissions']['installed'])
                    self.assertIn('android.permission.READ_WALLPAPER_INTERNAL', grant.read_text())
                    self.assertEqual(port.Metadata(self.root, 'product').fs[
                        'product/etc/permissions/privapp-permissions-ace3v-a14.xml'], ['0', '0', '0644'])
                else:
                    self.assertEqual(port.properties(self.root / 'system/system/build.prop')[
                        'ro.system.product.cpu.abilist32'], 'armeabi-v7a,armeabi')
                    self.assertNotIn('arm64_abi', report)
                    self.assertNotIn('securitycenter_permissions', report)

    def test_a14_securitycenter_allowlist_keeps_apk_and_enforcement(self):
        port.set_props(self.root / 'system/system/build.prop', {
            'ro.build.version.sdk': '34', 'ro.control_privapp_permissions': 'enforce'})
        profile = REPO / 'devices/OnePlusAce3V/android-34'
        apk = self.root / 'product/priv-app/MIUISecurityCenter/MIUISecurityCenter.apk'
        original = apk.read_bytes()
        for _ in range(2):
            result = port.install_a14_securitycenter_permissions(self.root, profile)
            self.assertTrue(result['installed'])
        self.assertEqual(apk.read_bytes(), original)
        self.assertEqual(port.properties(self.root / 'system/system/build.prop')[
            'ro.control_privapp_permissions'], 'enforce')
        self.assertEqual(port.Metadata(self.root, 'product').ctx[result['path']],
                         ['u:object_r:system_file:s0'])
        shutil.rmtree(apk.parent)
        self.assertFalse(port.install_a14_securitycenter_permissions(self.root, profile)['installed'])
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '35'})
        with self.assertRaisesRegex(ValueError, 'restricted to SDK34'):
            port.install_a14_securitycenter_permissions(self.root, profile)

    def test_a15_privapp_allowlist_repairs_observed_boot_crash_without_weakening_policy(self):
        port.set_props(self.root / 'system/system/build.prop', {
            'ro.build.version.sdk': '35', 'ro.control_privapp_permissions': 'enforce'})
        port.write(self.root / 'product/priv-app/MIUIPersonalAssistant/MIUIPersonalAssistant.apk', 'donor assistant')
        profile = REPO / 'devices/OnePlusAce3V/android-35'
        apks = list((self.root / 'product/priv-app').rglob('*.apk'))
        before = {apk: apk.read_bytes() for apk in apks}
        for _ in range(2):
            result = port.install_a15_privapp_permissions(self.root, profile)
        expected = {'com.miui.personalassistant': 'android.permission.START_ACTIVITIES_FROM_BACKGROUND',
                    'com.miui.securitycenter': 'android.permission.READ_WALLPAPER_INTERNAL'}
        xml = ET.parse(self.root / result['path']).getroot()
        self.assertEqual({node.get('package'): node[0].get('name') for node in xml}, expected)
        self.assertTrue(all(len(node) == 1 for node in xml))
        self.assertEqual({apk: apk.read_bytes() for apk in apks}, before)
        self.assertEqual(port.properties(self.root / 'system/system/build.prop')[
            'ro.control_privapp_permissions'], 'enforce')
        meta = port.Metadata(self.root, 'product')
        self.assertEqual(meta.fs[result['path']], ['0', '0', '0644'])
        self.assertEqual(meta.ctx[result['path']], ['u:object_r:system_file:s0'])

    def test_a15_privapp_allowlist_only_grants_present_product_apps_and_cleans_stale_output(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '35'})
        profile = REPO / 'devices/OnePlusAce3V/android-35'
        result = port.install_a15_privapp_permissions(self.root, profile)
        self.assertEqual(result['grants'], [{'package': 'com.miui.securitycenter',
                          'permission': 'android.permission.READ_WALLPAPER_INTERNAL'}])
        shutil.rmtree(self.root / 'product/priv-app/MIUISecurityCenter')
        port.write(self.root / 'system_ext/priv-app/MIUISecurityCenter/MIUISecurityCenter.apk', 'other partition')
        self.assertFalse(port.install_a15_privapp_permissions(self.root, profile)['installed'])
        self.assertFalse((self.root / result['path']).exists())
        self.assertNotIn(result['path'], port.Metadata(self.root, 'product').fs)
        self.assertNotIn(result['path'], port.Metadata(self.root, 'product').ctx)
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '34'})
        with self.assertRaisesRegex(ValueError, 'restricted to SDK35'):
            port.install_a15_privapp_permissions(self.root, profile)

    def test_a15_privapp_allowlist_rejects_unexpected_grants_before_changing_tree(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '35'})
        profile = Path(self.tmp.name) / 'bad-profile'
        relative = 'product/etc/permissions/privapp-permissions-ace3v-a15.xml'
        text = (REPO / 'devices/OnePlusAce3V/android-35/files' / relative).read_text()
        port.write(profile / 'files' / relative, text.replace('READ_WALLPAPER_INTERNAL', 'MASTER_CLEAR'))
        metadata = (self.root / 'config/product_fs_config').read_bytes()
        with self.assertRaisesRegex(ValueError, 'Unexpected SDK35'):
            port.install_a15_privapp_permissions(self.root, profile)
        self.assertFalse((self.root / relative).exists())
        self.assertEqual((self.root / 'config/product_fs_config').read_bytes(), metadata)

    def test_hyperos3_privapp_allowlist_across_regions_preserves_existing_decisions(self):
        product = self.root / 'product'
        props = product / 'etc/build.prop'
        port.set_props(self.root / 'system/system/build.prop', {
            'ro.build.version.sdk': '36', 'ro.control_privapp_permissions': 'enforce'})
        for folder in ('MIUIPersonalAssistant', 'MiuiCalendar'):
            port.write(product / 'priv-app' / folder / 'renamed-variant.apk', 'stub')

        for region in ('WOCTWXM', 'WMCMIXM'):
            with self.subTest(region=region):
                port.set_props(props, {'ro.mi.os.version.incremental': 'OS3.0.303.0.' + region + ' | port'})
                report = port.install_hyperos3_privapp_permissions(self.root)
                self.assertEqual(len(report['grants']), 6)
                target = self.root / report['path']
                meta = port.Metadata(self.root, 'product')
                self.assertEqual(meta.fs[report['path']], ['0', '0', '0644'])
                self.assertEqual(meta.ctx[report['path']], ['u:object_r:system_file:s0'])

        config = product / 'etc/sysconfig/permissions-existing.xml'
        existing = ('<config><privapp-permissions package="com.xiaomi.calendar">'
                    '<permission name="android.permission.STATUS_BAR"/>'
                    '<deny-permission name="android.permission.WRITE_SECURE_SETTINGS"/>'
                    '</privapp-permissions></config>')
        port.write(config, existing)
        report = port.install_hyperos3_privapp_permissions(self.root)
        granted = {entry['permission'] for entry in report['grants']}
        self.assertEqual(len(granted), 4)
        self.assertNotIn('android.permission.STATUS_BAR', granted)
        self.assertNotIn('android.permission.WRITE_SECURE_SETTINGS', granted)
        self.assertEqual(config.read_text(), existing)
        self.assertEqual(port.properties(self.root / 'system/system/build.prop')[
            'ro.control_privapp_permissions'], 'enforce')

        shutil.rmtree(product / 'priv-app/MIUIPersonalAssistant')
        shutil.rmtree(product / 'priv-app/MiuiCalendar')
        self.assertFalse(port.install_hyperos3_privapp_permissions(self.root)['installed'])
        self.assertFalse(target.exists())
        self.assertNotIn(report['path'], port.Metadata(self.root, 'product').fs)

    def test_xiaomieu_privapp_profile_is_separate_and_partition_scoped(self):
        stock = Path(self.tmp.name) / 'stock'
        fixture(stock, 36)
        profile = REPO / 'devices/OnePlusAce3V/android-36'
        applications = json.loads((profile / 'xiaomieu_privapp.json').read_text())
        for flavor in ('cn', 'xiaomieu'):
            with self.subTest(flavor=flavor):
                root = Path(self.tmp.name) / flavor
                fixture(root, 36)
                port.assemble(root, True)
                props = {'ro.mi.os.version.incremental': 'OS3.0.310.0.WMCCNXM'}
                if flavor == 'xiaomieu':
                    props['ro.product.mod_device'] = 'another_xiaomieu_global'
                port.set_props(root / 'product/etc/build.prop', props)
                for part, apps in applications.items():
                    for folder, _ in apps.values():
                        port.write(root / part / 'priv-app' / folder / 'source.apk', 'preloaded')

                with patch.object(port, 'compile_policy', return_value={}):
                    report = port.finish(root, 'OnePlusAce3V', stock, REPO / 'fixes')
                eu = report['xiaomieu_privapp_permissions']
                for part, count in (('product', 68), ('system_ext', 1)):
                    target = root / part / 'etc/permissions/privapp-permissions-ace3v-hyperos3-eu.xml'
                    self.assertEqual(target.exists(), flavor == 'xiaomieu')
                    if flavor == 'xiaomieu':
                        grants = eu['partitions'][part]['grants']
                        self.assertEqual(len(grants), count)
                        self.assertEqual({entry['package'] for entry in grants}, set(applications[part]))
                        meta = port.Metadata(root, part)
                        relative = target.relative_to(root).as_posix()
                        self.assertEqual(meta.fs[relative], ['0', '0', '0644'])
                        self.assertEqual(meta.ctx[relative], ['u:object_r:system_file:s0'])
                    else:
                        self.assertFalse(eu['installed'])

    def test_xiaomieu_a15_hyperos3_privapp_detects_system_build_prop_and_scopes_to_eu(self):
        stock = Path(self.tmp.name) / 'stock15_eu'
        fixture(stock, 35)
        profile = REPO / 'devices/OnePlusAce3V/android-35'
        applications = json.loads((profile / 'xiaomieu_privapp.json').read_text())
        for flavor in ('cn', 'xiaomieu_os2', 'xiaomieu_os3'):
            with self.subTest(flavor=flavor):
                root = Path(self.tmp.name) / ('eu15_' + flavor)
                fixture(root, 35)
                self.root = root
                assets = self.a15_assets(35)
                port.assemble(root, True)
                product_props = {'ro.mi.os.version.incremental': 'OS3.0.3.0.VLTCNXM | palaziks',
                                 'ro.mi.os.version.code': '3'}
                if flavor == 'xiaomieu_os2':
                    product_props = {'ro.mi.os.version.incremental': 'OS2.0.219.0.VLTCNXM',
                                     'ro.mi.os.version.code': '2'}
                port.set_props(root / 'product/etc/build.prop', product_props)
                if flavor in ('xiaomieu_os2', 'xiaomieu_os3'):
                    port.set_props(root / 'system/system/build.prop', {
                        'ro.xiaomi.eu.ota_device': 'MAYFLY',
                        'ro.product.mod_device': 'mayfly_xiaomieu_global'})
                for part, apps in applications.items():
                    for folder, _ in apps.values():
                        port.write(root / part / 'priv-app' / folder / 'source.apk', 'preloaded')

                with patch.object(port, 'compile_policy', return_value={'permissive_types': 0}):
                    report = port.finish(root, 'OnePlusAce3V', stock, assets)
                eu = report['xiaomieu_privapp_permissions']
                target = root / 'product/etc/permissions/privapp-permissions-ace3v-hyperos3-eu.xml'
                if flavor == 'xiaomieu_os3':
                    self.assertTrue(eu['installed'])
                    self.assertTrue(target.is_file())
                    grants = eu['partitions']['product']['grants']
                    self.assertEqual(len(grants), 59)
                    self.assertEqual({entry['package'] for entry in grants}, set(applications['product']))
                    meta = port.Metadata(root, 'product')
                    relative = target.relative_to(root).as_posix()
                    self.assertEqual(meta.fs[relative], ['0', '0', '0644'])
                    self.assertEqual(meta.ctx[relative], ['u:object_r:system_file:s0'])

                    port.write(root / 'product/etc/permissions/existing.xml',
                               '<permissions><privapp-permissions package="com.xiaomi.aicr">'
                               '<permission name="android.permission.DUMP"/>'
                               '</privapp-permissions></permissions>')
                    rerun = port.install_xiaomieu_privapp_permissions(root, profile)
                    rerun_grants = rerun['partitions']['product']['grants']
                    self.assertEqual(len(rerun_grants), 58)
                    self.assertNotIn('com.xiaomi.aicr', {entry['package'] for entry in rerun_grants})
                else:
                    self.assertFalse(eu['installed'])
                    self.assertFalse(target.exists())

    def test_relabel_bootstrap_loop_control_inserts_before_ueventd_and_is_idempotent(self):
        init = self.root / 'system/system/etc/init/hw/init.rc'
        port.write(init, 'on early-init\n    start ueventd\n    exec_start apexd-bootstrap\n')
        self.assertTrue(port.relabel_bootstrap_loop_control(self.root))
        expected = ('on early-init\n    restorecon /dev/loop-control\n'
                    '    start ueventd\n    exec_start apexd-bootstrap\n')
        self.assertEqual(init.read_text(), expected)
        first = init.read_bytes()
        self.assertFalse(port.relabel_bootstrap_loop_control(self.root))
        self.assertEqual(init.read_bytes(), first)

        root35 = Path(self.tmp.name) / 'loop35'
        fixture(root35, 35)
        self.root = root35
        assets35 = self.a15_assets(35)
        init35 = root35 / 'system/system/etc/init/hw/init.rc'
        port.write(init35, init35.read_text() + '\non early-init\n    start ueventd\n')
        port.assemble(root35, True)
        stock35 = Path(self.tmp.name) / 'stock35_loop'
        fixture(stock35, 35)
        with patch.object(port, 'compile_policy', return_value={'permissive_types': 0}):
            report35 = port.finish(root35, 'OnePlusAce3V', stock35, assets35)
        self.assertTrue(report35['loop_control_relabel'])
        self.assertIn('    restorecon /dev/loop-control\n    start ueventd\n', init35.read_text())

        root37 = Path(self.tmp.name) / 'loop37'
        fixture(root37, 37)
        init37 = root37 / 'system/system/etc/init/hw/init.rc'
        port.write(init37, init37.read_text() + '\non early-init\n    start ueventd\n')
        before37 = init37.read_bytes()
        port.assemble(root37, False)
        port.finish(root37, 'OnePlusAce3V', None, REPO / 'fixes')
        self.assertEqual(init37.read_bytes(), before37)

    def test_a14_abi_alignment_is_idempotent_and_rejects_other_hardware(self):
        path = self.root / 'system/system/build.prop'
        port.align_a14_arm64_abi(self.root)
        first = path.read_bytes()
        port.align_a14_arm64_abi(self.root)
        self.assertEqual(path.read_bytes(), first)
        port.set_props(self.root / 'vendor/build.prop', {
            'ro.vendor.product.cpu.abilist32': 'armeabi-v7a'})
        with self.assertRaisesRegex(ValueError, 'arm64-only vendor'):
            port.align_a14_arm64_abi(self.root)
        self.assertEqual(path.read_bytes(), first)
        port.set_props(self.root / 'odm/build.prop', {
            'ro.vendor.product.cpu.abilist': 'arm64-v8a',
            'ro.vendor.product.cpu.abilist32': '',
            'ro.zygote': 'zygote64'})
        port.align_a14_arm64_abi(self.root)
        self.assertEqual(path.read_bytes(), first)

    def test_a15_setup_removal_cleans_metadata_and_preserves_provision(self):
        paths = ('system/system/app/SetupWizard', 'system_ext/priv-app/SetupWizard',
                 'product/priv-app/SetupWizard')
        for relative in paths:
            port.write(self.root / relative / 'SetupWizard.apk', 'wizard')
            part = relative.split('/')[0]
            meta = port.Metadata(self.root, part)
            meta.pin(relative[len(part) + 1:], mode='0755')
            meta.pin(relative[len(part) + 1:] + '/SetupWizard.apk')
            meta.save()
        provision = self.root / 'system_ext/priv-app/Provision/Provision.apk'
        original = provision.read_bytes()
        self.assertEqual(set(port.remove_setupwizard(self.root)), set(paths))
        self.assertEqual(port.remove_setupwizard(self.root), [])
        self.assertEqual(provision.read_bytes(), original)
        for relative in paths:
            self.assertFalse((self.root / relative).exists())
            meta = port.Metadata(self.root, relative.split('/')[0])
            self.assertFalse(any(key == relative or key.startswith(relative + '/')
                                 for records in (meta.fs, meta.ctx) for key in records))

    def test_ace3v_removes_qcrilmsgtunnel_and_prunes_metadata_keeping_qcrilhook(self):
        tunnel = self.root / 'system_ext/priv-app/qcrilmsgtunnel'
        port.write(tunnel / 'qcrilmsgtunnel.apk', 'donor qcrilmsgtunnel')
        port.write(tunnel / 'oat/arm64/qcrilmsgtunnel.odex', 'stale odex')
        meta = port.Metadata(self.root, 'system_ext')
        for rel, mode in (('priv-app/qcrilmsgtunnel', '0755'),
                          ('priv-app/qcrilmsgtunnel/qcrilmsgtunnel.apk', '0644'),
                          ('priv-app/qcrilmsgtunnel/oat', '0755'),
                          ('priv-app/qcrilmsgtunnel/oat/arm64', '0755'),
                          ('priv-app/qcrilmsgtunnel/oat/arm64/qcrilmsgtunnel.odex', '0644')):
            meta.pin(rel, mode=mode)
        meta.save()
        qcrilhook_xml = self.root / 'system_ext/etc/permissions/qcrilhook.xml'
        qcrilhook_jar = self.root / 'system_ext/framework/qcrilhook.jar'
        port.write(qcrilhook_xml, '<permissions><library name="com.qualcomm.qcrilhook"/></permissions>\n')
        port.write(qcrilhook_jar, 'jar bytes')

        self.assertTrue(port.remove_qcrilmsgtunnel(self.root))
        self.assertFalse(tunnel.exists())
        updated_meta = port.Metadata(self.root, 'system_ext')
        prefix = 'system_ext/priv-app/qcrilmsgtunnel'
        self.assertFalse(any(key == prefix or key.startswith(prefix + '/')
                             for records in (updated_meta.fs, updated_meta.ctx) for key in records))
        self.assertTrue(qcrilhook_xml.is_file())
        self.assertTrue(qcrilhook_jar.is_file())
        self.assertFalse(port.remove_qcrilmsgtunnel(self.root))

        port.write(tunnel / 'qcrilmsgtunnel.apk', 'donor qcrilmsgtunnel')
        port.assemble(self.root, True)
        stock = Path(self.tmp.name) / 'stock_qcril'
        fixture(stock)
        with patch.object(port, 'compile_policy', return_value={'compiled': True}):
            report = port.finish(self.root, 'OnePlusAce3V', stock, REPO / 'fixes')
        self.assertTrue(report['qcrilmsgtunnel_removed'])
        self.assertFalse(tunnel.exists())

        script = (REPO / 'port.sh').read_text('utf-8')
        self.assertIn('\nrm -rf "$SYSEXT/priv-app/qcrilmsgtunnel"\n', script)
        self.assertNotIn('[ "$ACE_FULL" -eq 1 ] || rm -rf "$SYSEXT/priv-app/qcrilmsgtunnel"', script)

    def test_noauth_adb_rejects_unknown_donor_or_tampered_asset_before_changes(self):
        assets = self.a15_assets()
        profile = assets.parent / 'devices/OnePlusAce3V/android-35/boot_adb'
        before = (self.root / 'system/system/build.prop').read_bytes()
        apex = self.root / 'system/system/apex/com.google.android.adbd_compressed.apex'
        original = apex.read_bytes()
        apex.write_bytes(b'unknown donor')
        with self.assertRaisesRegex(ValueError, 'Expected exactly one'):
            port.install_noauth_boot_adb(self.root, assets)
        apex.write_bytes(original)
        (profile / 'ace3v-adbd').write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'profile hash'):
            port.install_noauth_boot_adb(self.root, assets)
        self.assertEqual((self.root / 'system/system/build.prop').read_bytes(), before)
        self.assertFalse((self.root / 'system/system/bin/ace3v-adbd').exists())

    def test_optional_oem_bind_wait_does_not_change_required_mounts(self):
        path = self.root / 'vendor/etc/fstab.qcom'
        original = (
            b'/mnt/vendor/my_product\t/my_product none ro,bind wait,nofail\r\n'
            b'/mnt/vendor/my_region /my_region none ro,bind nofail,wait\r\n'
            b'my_product /mnt/vendor/my_product erofs ro wait,logical,first_stage_mount\r\n'
            b'/dev/block/userdata /data f2fs rw wait,check,formattable\r\n'
            b'/mnt/vendor/my_carrier /my_carrier none ro,bind wait\r\n'
            b'/mnt/vendor/my_stock /my_stock none ro,bind wait,nofail,first_stage_mount\r\n'
            b'/mnt/vendor/other /other none ro,bind wait,nofail\r\n')
        path.write_bytes(original)
        self.assertEqual(port.remove_optional_oem_bind_wait(self.root),
                         ['/mnt/vendor/my_product', '/mnt/vendor/my_region'])
        expected = original.replace(b'ro,bind wait,nofail\r\n', b'ro,bind nofail\r\n', 1)
        expected = expected.replace(b'ro,bind nofail,wait\r\n', b'ro,bind nofail\r\n', 1)
        self.assertEqual(path.read_bytes(), expected)
        self.assertEqual(port.remove_optional_oem_bind_wait(self.root), [])
        self.assertEqual(path.read_bytes(), expected)

    def test_optional_oem_bind_wait_absent_fstab_is_untouched(self):
        self.assertEqual(port.remove_optional_oem_bind_wait(self.root), [])
        self.assertFalse((self.root / 'vendor/etc/fstab.qcom').exists())

    def test_regional_donor_selects_existing_feature_without_rewriting_mod_device(self):
        port.set_props(self.root / 'mi_ext/etc/build.prop', {'ro.product.mod_device': 'mondrian_tw_global'})
        port.set_props(self.root / 'product/etc/build.prop', {'ro.product.product.name': 'mondrian'})
        port.write(self.root / 'mi_ext/product/etc/device_features/mondrian.xml', '<features/>')
        port.assemble(self.root, True)
        self.assertEqual(port.donor_name(self.root), 'mondrian')
        self.assertEqual(port.properties(self.root / 'product/etc/build.prop')['ro.product.mod_device'], 'mondrian_tw_global')

    def role_profile(self):
        profile = Path(self.tmp.name) / 'roles_profile'
        shutil.copytree(REPO / 'devices/OnePlusAce3V/android-35/permission_roles', profile)
        descriptor = json.loads((profile / 'profile.json').read_text())
        donor = self.root / 'system/system/apex/com.google.android.permission_compressed.apex'
        descriptor['donor_sha256'] = hashlib.sha256(donor.read_bytes()).hexdigest()
        port.write(profile / 'profile.json', json.dumps(descriptor))
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '35'})
        return profile

    def test_a15_role_overlay_preserves_module_security_and_metadata(self):
        profile = self.role_profile()
        donor = self.root / 'system/system/apex/com.google.android.permission_compressed.apex'
        seapp = self.root / 'system/system/etc/selinux/plat_seapp_contexts'
        init = self.root / 'system/system/etc/init/hw/init.rc'
        before = [file.read_bytes() for file in (donor, seapp, init)]
        original_metadata = port.Metadata(self.root, 'system_ext')
        original_system = (self.root / 'config/system_fs_config').read_bytes()
        config = self.root / 'system_ext/overlay/config/config.xml'
        port.write(config, '<config><overlay package="another.overlay" enabled="false" mutable="true"/></config>')
        report = port.install_a15_permission_role_overlay(self.root, profile)
        self.assertTrue(report['role_overlay_applied'])
        self.assertEqual(report['min_sdk'], 37)
        self.assertEqual(report['overlay_target_sdk'], 28)
        self.assertEqual([file.read_bytes() for file in (donor, seapp, init)], before)
        self.assertEqual(report['scanned_partition'], 'system_ext')
        self.assertEqual((self.root / 'config/system_fs_config').read_bytes(), original_system)
        self.assertFalse((self.root / 'system/system/overlay').exists())
        meta = port.Metadata(self.root, 'system_ext')
        key = 'system_ext/overlay/Ace3vPermissionRoles/Ace3vPermissionRoles.apk'
        self.assertEqual(meta.fs[key], ['0', '0', '0644'])
        self.assertEqual(meta.ctx[key], ['u:object_r:system_file:s0'])
        for table, current in ((original_metadata.fs, meta.fs), (original_metadata.ctx, meta.ctx)):
            for key, value in table.items():
                self.assertEqual(current[key], value)
        self.assertIn('package="another.overlay" enabled="false" mutable="true"', config.read_text())
        self.assertIn('enabled="true" mutable="false"', config.read_text())

    def test_a15_role_overlay_migrates_known_r6_file_without_removing_other_files(self):
        profile = self.role_profile()
        legacy = self.root / 'system/system/overlay/Ace3vPermissionRoles/Ace3vPermissionRoles.apk'
        legacy.parent.mkdir(parents=True)
        shutil.copy2(profile / 'Ace3vPermissionRoles.apk', legacy)
        other = legacy.parent.parent / 'another.apk'
        other.write_bytes(b'preserved overlay')
        meta = port.Metadata(self.root, 'system')
        meta.pin('system/overlay', mode='0755')
        meta.pin('system/overlay/Ace3vPermissionRoles', mode='0755')
        meta.pin('system/overlay/Ace3vPermissionRoles/Ace3vPermissionRoles.apk')
        meta.save()
        report = port.install_a15_permission_role_overlay(self.root, profile)
        self.assertFalse(legacy.exists())
        self.assertFalse(legacy.parent.exists())
        self.assertEqual(other.read_bytes(), b'preserved overlay')
        self.assertNotIn(legacy.relative_to(self.root).as_posix(), port.Metadata(self.root, 'system').fs)
        self.assertEqual((self.root / report['installed_path']).read_bytes(),
                         (profile / 'Ace3vPermissionRoles.apk').read_bytes())
        # With no partition config, the signed immutable manifest remains the default.
        self.assertFalse((self.root / 'system_ext/overlay/config/config.xml').exists())

    def test_a15_role_overlay_unknown_donor_is_untouched(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '35'})
        before = (self.root / 'config/system_fs_config').read_bytes()
        report = port.install_a15_permission_role_overlay(
            self.root, REPO / 'devices/OnePlusAce3V/android-35/permission_roles')
        self.assertFalse(report['role_overlay_applied'])
        self.assertEqual((self.root / 'config/system_fs_config').read_bytes(), before)
        self.assertFalse((self.root / 'system/system/overlay').exists())
        self.assertFalse((self.root / 'system_ext/overlay').exists())

    def test_a15_role_overlay_tampered_asset_is_rejected_before_changes(self):
        profile = self.role_profile()
        (profile / 'Ace3vPermissionRoles.apk').write_bytes(b'tampered')
        before = (self.root / 'config/system_fs_config').read_bytes()
        with self.assertRaisesRegex(ValueError, 'profile hash'):
            port.install_a15_permission_role_overlay(self.root, profile)
        self.assertEqual((self.root / 'config/system_fs_config').read_bytes(), before)
        self.assertFalse((self.root / 'system/system/overlay').exists())
        self.assertFalse((self.root / 'system_ext/overlay').exists())

    def test_android15_keeps_enforcing_secure_shell_even_with_legacy_force_flag(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '35'})
        port.write(self.root / 'vendor/etc/selinux/vendor_sepolicy.cil', '(type vendor_fixture)\n')
        port.write(self.root / 'system/system/etc/init/hw/init.usb.rc',
                   'service adbd /system/bin/adbd --root_seclabel=u:r:su:s0\n    user root\n')
        port.assemble(self.root, True)
        stock = Path(self.tmp.name) / 'stock15'
        fixture(stock, 35)
        def compile_check(*args, **kwargs):
            self.assertIn('(allow init adbd_exec (file (mounton)))',
                          (self.root / 'vendor/etc/selinux/vendor_sepolicy.cil').read_text())
            return {'permissive_types': 0}
        with patch.object(port, 'compile_policy', side_effect=compile_check) as compile_mock:
            report = port.finish(self.root, 'OnePlusAce3V', stock, self.a15_assets(), adb=True)
        compile_mock.assert_called_once_with(self.root, 'secilc', enforcing=True)
        self.assertTrue(report['force_adb'])
        self.assertFalse(report['secure_boot_adb'])
        self.assertTrue(report['noauth_boot_adb'])
        self.assertTrue(report['permission_roles']['original_permission_module_preserved'])
        self.assertTrue((self.root / 'system/system/apex/com.google.android.permission_compressed.apex').exists())
        props = port.properties(self.root / 'system/system/etc/prop.default')
        self.assertEqual([props[k] for k in ('ro.debuggable', 'ro.secure', 'ro.adb.secure')], ['0', '1', '0'])
        init = (self.root / 'system/system/etc/init/ace3v-port.rc').read_text()
        self.assertIn('user system', init)
        self.assertIn('seclabel u:r:ace3v_port:s0', init)
        self.assertNotIn('user root', init)
        self.assertNotIn('u:r:shell:s0', init)
        self.assertFalse((self.root / 'system/system/bin/ace3v-skip-setup.sh').exists())
        self.assertIn('reboot_on_failure', (self.root / 'system/system/etc/init/hw/init.rc').read_text())
        self.assertNotIn('--root_seclabel', (self.root / 'system/system/etc/init/hw/init.usb.rc').read_text())

    def test_android15_removes_runtime_security_resets_and_starts_before_setup(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '35'})
        path = self.root / 'system/system/etc/init/hw/init.rc'
        retained = '    exec -- /system_ext/xbin/xeutoolbox -n ro.vendor.display.panel device-panel\n'
        port.write(path, 'on post-fs-data\n'
                   '    exec u:r:init:s0 root root -- /system_ext/xbin/xeutoolbox -n ro.secure 1\n'
                   '    exec -- /system/bin/resetprop -n ro.debuggable 0\n'
                   '    exec -- /system_ext/xbin/xeutoolbox -n ro.secureboot.lockstate locked\n' + retained)
        script = self.root / 'vendor/bin/example.sh'
        port.write(script, '#!/system/bin/sh\nresetprop ro.secure 0\nresetprop -n ro.debuggable 1\n')
        alias = self.root / 'vendor/bin/example-link.sh'
        port.link(alias, '/vendor/bin/example.sh')
        port.secure_adb(self.root, REPO / 'fixes', ace16=True)
        self.assertEqual(path.read_text(), 'on post-fs-data\n\n\n'
                         '    exec -- /system_ext/xbin/xeutoolbox -n ro.secureboot.lockstate locked\n' + retained)
        self.assertNotIn('resetprop', script.read_text())
        self.assertTrue(alias.is_symlink() if os.name != 'nt' else alias.read_bytes().startswith(b'!<symlink>'))
        self.assertEqual(port.remove_adb_property_resets(self.root), 0)
        rc = (self.root / 'system/system/etc/init/hyperos_force_adb.rc').read_text()
        for trigger in ('apex.all.ready=true', 'init.svc.bootanim=running', 'on zygote-start'):
            self.assertIn(trigger, rc)
        self.assertNotIn('setprop sys.usb.ffs.ready', rc)
        self.assertNotIn('setprop sys.usb.config none', rc)
        self.assertIn('setprop service.adb.root 0', rc)
        self.assertIn('setenforce 1', rc)
        blocks = re.split(r'(?m)^on ', rc)
        bind = next(block for block in blocks if 'write /config/usb_gadget/g1/UDC' in block)
        self.assertIn('property:sys.usb.ffs.ready=1', bind.splitlines()[0])
        self.assertIn('property:sys.usb.config=adb', bind.splitlines()[0])
        self.assertIn('property:sys.usb.configfs=1', bind.splitlines()[0])
        self.assertEqual(port.properties(self.root / 'system/system/etc/prop.default')['ro.secure'], '1')

    def test_android15_preserves_toolbuild_boot_resets_and_removes_only_adb_security(self):
        values = [('boot.vbmeta.device_state', 'locked'), ('boot.verifiedbootstate', 'green'),
                  ('secureboot.lockstate', 'locked'), ('boot.flash.locked', '1'),
                  ('secure', '1'), ('debuggable', '0'), ('boot.vbmeta.avb_version', '1.3'),
                  ('boot.vbmeta.hash_alg', 'sha256'), ('boot.vbmeta.size', '8192'),
                  ('boot.vbmeta.digest', 'donor-digest'), ('secure', '1'),
                  ('debuggable', '0'), ('boot.flash.locked', '1')]
        path = self.root / 'system/system/etc/init/hw/init.rc'
        hardware = '    exec -- /system_ext/xbin/xeutoolbox -n ro.boot.hardware qcom\n'
        port.write(path, 'on post-fs-data\n' + ''.join(
            f'    exec u:r:init:s0 root root -- /system_ext/xbin/xeutoolbox -n ro.{key} {value}\n'
            for key, value in values) + hardware)
        self.assertEqual(port.remove_adb_property_resets(self.root), 4)
        expected = 'on post-fs-data\n' + ''.join(
            '\n' if key in ('secure', 'debuggable') else
            f'    exec u:r:init:s0 root root -- /system_ext/xbin/xeutoolbox -n ro.{key} {value}\n'
            for key, value in values) + hardware
        self.assertEqual(path.read_text(), expected)
        self.assertEqual(port.remove_adb_property_resets(self.root), 0)

    def test_adb_public_key_is_regular_file_readable_without_following_symlinks(self):
        # Test transport/storage, not RSA verification; no personal key fixture.
        encoded = base64.b64encode(bytes(524)).decode('ascii')
        public_key = Path(self.tmp.name) / 'test-adbkey.pub'
        port.write(public_key, encoded + ' test-host\n')
        key = self.root / 'system/adb_keys'
        port.link(key, '/product/etc/security/adb_keys')
        for _ in range(2):
            port.authorize_adb(self.root, public_key)
        self.assertFalse(key.is_symlink())
        self.assertFalse(key.read_bytes().startswith(b'!<symlink>'))
        self.assertEqual(key.read_text(), encoded + ' test-host\n')
        self.assertEqual(key.read_bytes(), (self.root / 'product/etc/security/adb_keys').read_bytes())
        meta = port.Metadata(self.root, 'system')
        self.assertEqual(meta.fs['system/adb_keys'], ['0', '0', '0644'])
        self.assertEqual(meta.ctx['system/adb_keys'], ['u:object_r:adb_keys_file:s0'])
        if os.name != 'nt':
            fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                self.assertEqual(os.read(fd, 4096), key.read_bytes())
            finally:
                os.close(fd)

    def test_android15_restarts_adbd_only_after_vendor_gadget_event(self):
        rc = (REPO / 'fixes/hyperos_early_adb_a15.rc').read_text()
        actions = {}
        for block in re.split(r'(?m)^on ', rc)[1:]:
            lines = block.splitlines()
            actions[lines[0]] = [line.strip() for line in lines[1:] if line.startswith('    ')]
        # Init queues the named event behind every vendor zygote-start action.
        self.assertIn('trigger ace3v-adb-usb-ready', actions['zygote-start'])
        self.assertNotIn('restart adbd', actions['zygote-start'])
        ready = actions['ace3v-adb-usb-ready']
        self.assertLess(ready.index('setprop service.adb.root 0'), ready.index('restart adbd'))
        self.assertLess(ready.index('restart adbd'), ready.index('trigger ace3v-adb-bind'))
        self.assertEqual(sum(action.count('restart adbd') for action in actions.values()), 1)

    def test_android15_noauth_keeps_apex_privileges_and_metadata(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '35'})
        port.write(self.root / 'vendor/etc/selinux/vendor_sepolicy.cil', '(type fixture)\n')
        assets = self.a15_assets()
        apex = self.root / 'system/system/apex/com.google.android.adbd_compressed.apex'
        original = apex.read_bytes()
        for _ in range(2):
            port.force_adb(self.root, assets)
        props = port.properties(self.root / 'system/system/etc/prop.default')
        self.assertEqual(props['ro.adb.secure'], '0')
        self.assertEqual(props['ro.secure'], '1')
        self.assertEqual(props['ro.debuggable'], '0')
        self.assertEqual(apex.read_bytes(), original)
        meta = port.Metadata(self.root, 'system')
        self.assertEqual(meta.fs['system/system/bin/ace3v-adbd'], ['0', '0', '0755'])
        self.assertEqual(meta.ctx['system/system/bin/ace3v-adbd'], ['u:object_r:adbd_exec:s0'])
        rc = (self.root / 'system/system/etc/init/hyperos_force_adb.rc').read_text()
        self.assertEqual(rc.count('mount none /system/bin/ace3v-adbd /apex/com.android.adbd/bin/adbd bind'), 4)
        self.assertNotIn('setprop service.adb.root 1', rc)
        self.assertEqual((self.root / 'vendor/etc/selinux/vendor_sepolicy.cil').read_text().count(
            '(allow init adbd_exec (file (mounton)))'), 1)

    def test_android15_removes_donor_root_shell_service_but_keeps_root_daemon(self):
        init = self.root / 'system_ext/etc/init/init.miui.ext.rc'
        port.write(init, 'service pubcert_download /system/bin/sh /system_ext/bin/init.rootpub.sh\n'
                   '    user root\n    seclabel u:r:shell:s0\n\n'
                   'on property:odm.security.rootpub.trigger=1\n    start pubcert_download\n\n'
                   'service fdpp /system_ext/bin/fdpp daemon\n    user root\n')
        port.harden_enforcing_init(self.root)
        self.assertNotIn('pubcert_download', init.read_text())
        self.assertIn('service fdpp', init.read_text())
        self.assertIn('user root', init.read_text())

    def test_android16_relocation_keeps_capabilities_context_and_full_pangu(self):
        port.assemble(self.root, True)
        meta = port.Metadata(self.root, 'system')
        self.assertEqual(meta.fs['system/system/bin/moved-service'], ['1000', '2000', '0750', 'capabilities=0x400'])
        self.assertEqual(meta.ctx['system/system/bin/moved-service'], ['u:object_r:custom_exec:s0'])
        self.assertTrue((self.root / 'system_ext/lib64/moved.so').is_file())
        self.assertTrue((self.root / 'system/system/pangu/system/bin/helper').is_file())
        self.assertTrue((self.root / 'system/mi_ext/etc/build.prop').is_file())
        if os.name != 'nt':
            self.assertEqual(os.readlink(self.root / 'product/pangu'), '/system/pangu')

    def test_android17_keeps_legacy_pangu_and_crypto_guards(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '37'})
        original = (self.root / 'system/system/etc/init/hw/init.rc').read_bytes()
        port.assemble(self.root, False)
        result = port.finish(self.root, 'OnePlusAce3V', None, REPO / 'fixes')
        self.assertFalse(result['ace3v_android16'])
        self.assertEqual((self.root / 'system/system/etc/init/hw/init.rc').read_bytes(), original)
        self.assertTrue((self.root / 'system/system/bin/helper').is_file())
        self.assertTrue((self.root / 'mi_ext/etc/build.prop').is_file())
        self.assertFalse((self.root / 'system/system/etc/init/ace3v-port.rc').exists())

    def test_android17_preserves_donor_identity_through_pangu_and_odm_overrides(self):
        for device in ('OnePlusAce3V', 'OnePlus13', 'Auto-PJF110'):
            with self.subTest(device=device):
                root = Path(self.tmp.name) / device
                fixture(root, 37)
                port.set_props(root / 'product/etc/build.prop', {
                    'ro.product.product.model': 'Xiaomi 17 Ultra',
                    'ro.product.product.device': 'nezha',
                    'ro.product.product.name': 'nezha_global'})
                port.write(root / 'product/pangu/system/build.prop',
                           'ro.build.version.sdk=37\nro.product.model=ossi\n'
                           'ro.product.device=ossi\nro.product.name=ossi\n'
                           'ro.product.system.model=ossi\nro.product.system.device=ossi\n')
                port.set_props(root / 'odm/build.prop', {
                    'ro.product.odm.model': 'ossi', 'ro.product.odm.device': 'ossi',
                    'ro.product.odm.name': 'ossi', 'ro.vendor.oplus.hardware': 'keep'})
                vendor_before = (root / 'vendor/build.prop').read_bytes()
                port.assemble(root, False)
                odm_metadata_before = (root / 'config/odm_file_contexts').read_bytes()
                self.assertEqual(port.properties(root / 'system/system/build.prop')['ro.product.model'], 'ossi')
                report = port.finish(root, device, None, REPO / 'fixes')
                expected = {'model': 'Xiaomi 17 Ultra', 'device': 'nezha', 'name': 'nezha_global'}
                self.assertEqual(report['donor_identity']['identity'], expected)
                for rel in ('system/system/build.prop', 'odm/build.prop', 'odm/etc/build.prop'):
                    props = port.properties(root / rel)
                    for field, value in expected.items():
                        self.assertEqual(props['ro.product.' + field], value)
                        if rel.startswith('odm/'):
                            self.assertEqual(props['ro.product.odm.' + field], value)
                    self.assertEqual(props['ro.build.product'], 'nezha')
                self.assertEqual(port.properties(root / 'system/system/build.prop')['ro.product.system.device'], 'nezha')
                self.assertEqual(port.properties(root / 'odm/build.prop')['ro.vendor.oplus.hardware'], 'keep')
                self.assertEqual((root / 'vendor/build.prop').read_bytes(), vendor_before)
                self.assertEqual(port.properties(root / 'product/etc/build.prop')['ro.product.mod_device'], 'peridot')
                meta = port.Metadata(root, 'odm')
                self.assertEqual(meta.fs['odm/etc/build.prop'], ['0', '0', '0644'])
                self.assertEqual((root / 'config/odm_file_contexts').read_bytes(), odm_metadata_before)
                before = (root / 'odm/build.prop').read_bytes()
                port.restore_donor_identity(root)
                self.assertEqual((root / 'odm/build.prop').read_bytes(), before)

    def test_android17_identity_does_not_shadow_root_odm_abi_with_new_etc_file(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '37'})
        (self.root / 'odm/etc/build.prop').unlink()
        port.set_props(self.root / 'vendor/build.prop', {
            'ro.zygote': 'zygote64_32',
            'ro.vendor.product.cpu.abilist32': 'armeabi-v7a,armeabi'})
        overrides = {'ro.zygote': 'zygote64', 'ro.vendor.product.cpu.abilist32': '',
                     'ro.vendor.product.cpu.abilist': 'arm64-v8a'}
        port.set_props(self.root / 'odm/build.prop', overrides)
        configs = {suffix: (self.root / ('config/odm_' + suffix)).read_bytes()
                   for suffix in ('fs_config', 'file_contexts')}
        port.assemble(self.root, False)
        port.finish(self.root, 'OnePlusAce3V', None, REPO / 'fixes')
        self.assertFalse((self.root / 'odm/etc/build.prop').exists())
        effective = port.properties(self.root / 'vendor/build.prop')
        selected = self.root / 'odm/etc/build.prop'
        if not selected.exists():
            selected = self.root / 'odm/build.prop'
        effective.update(port.properties(selected))
        for key, value in overrides.items():
            self.assertEqual(effective[key], value)
        self.assertEqual(effective['ro.product.model'], '24069PC21G')
        for suffix, data in configs.items():
            self.assertEqual((self.root / ('config/odm_' + suffix)).read_bytes(), data)

    def test_android17_identity_preserves_existing_etc_only_odm_properties_and_imports(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '37'})
        (self.root / 'odm/build.prop').unlink()
        path = self.root / 'odm/etc/build.prop'
        port.write(path, 'import /odm/etc/hardware.prop\nro.zygote=zygote64\n'
                   'ro.vendor.product.cpu.abilist32=\nro.vendor.fixture=keep\n')
        port.snapshot_donor_identity(self.root)
        port.restore_donor_identity(self.root)
        self.assertFalse((self.root / 'odm/build.prop').exists())
        props = port.properties(path)
        self.assertEqual(props['ro.zygote'], 'zygote64')
        self.assertEqual(props['ro.vendor.product.cpu.abilist32'], '')
        self.assertEqual(props['ro.vendor.fixture'], 'keep')
        self.assertEqual(props['ro.product.model'], '24069PC21G')
        self.assertIn('import /odm/etc/hardware.prop\n', path.read_text())

    def test_donor_identity_uses_explicit_values_and_regional_product_name(self):
        port.set_props(self.root / 'system/system/build.prop', {
            'ro.build.version.sdk': '37', 'ro.product.model': 'Xiaomi 17',
            'ro.product.device': 'pudding', 'ro.product.name': 'pudding_eea',
            'ro.build.product': 'pudding_internal',
            'ro.product.property_source_order': 'odm,vendor,system,product,system_ext'})
        result = port.snapshot_donor_identity(self.root)
        self.assertEqual(result['identity'], {
            'model': 'Xiaomi 17', 'device': 'pudding', 'name': 'pudding_eea'})
        port.restore_donor_identity(self.root)
        self.assertEqual(port.properties(self.root / 'system/system/build.prop')['ro.build.product'],
                         'pudding_internal')

    def test_donor_identity_honors_donor_source_order_without_stock_fallback(self):
        port.set_props(self.root / 'system/system/build.prop', {
            'ro.build.version.sdk': '37', 'ro.product.system.model': 'Donor System Model',
            'ro.product.system.device': 'donor_system', 'ro.product.system.name': 'donor_system_global',
            'ro.product.property_source_order': 'odm,vendor,system,product,system_ext'})
        result = port.snapshot_donor_identity(self.root)
        self.assertEqual(result['identity'], {
            'model': 'Donor System Model', 'device': 'donor_system', 'name': 'donor_system_global'})

    def test_missing_donor_model_fails_before_merging_instead_of_using_oneplus(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '37'})
        product = self.root / 'product/etc/build.prop'
        port.write(product, product.read_text().replace('ro.product.product.model=24069PC21G\n', ''))
        before = (self.root / 'system/system/build.prop').read_bytes()
        with self.assertRaisesRegex(ValueError, 'missing donor model'):
            port.assemble(self.root, False)
        self.assertEqual((self.root / 'system/system/build.prop').read_bytes(), before)
        self.assertFalse((self.root / 'donor_identity.json').exists())

    def test_android17_generic_miproduct_uses_actual_donor_codename(self):
        port.set_props(self.root / 'system/system/build.prop', {
            'ro.build.version.sdk': '37', 'ro.product.model': 'miproduct',
            'ro.product.device': 'miproduct', 'ro.product.name': 'miproduct_annibale',
            'ro.build.product': 'miproduct'})
        port.set_props(self.root / 'mi_ext/etc/build.prop', {'ro.product.mod_device': 'annibale'})
        port.set_props(self.root / 'product/etc/build.prop', {
            'ro.product.product.model': 'miproduct', 'ro.product.product.device': 'miproduct',
            'ro.product.product.name': 'miproduct_annibale'})
        port.assemble(self.root, False)
        result = port.finish(self.root, 'OnePlusAce3V', None, REPO / 'fixes')
        self.assertEqual(result['donor_identity']['identity'], dict.fromkeys(port.IDENTITY_FIELDS, 'annibale'))
        system = port.properties(self.root / 'system/system/build.prop')
        for key in ('ro.product.model', 'ro.product.device', 'ro.product.name', 'ro.build.product'):
            self.assertEqual(system[key], 'annibale', key)
        product = port.properties(self.root / 'product/etc/build.prop')
        for field in port.IDENTITY_FIELDS:
            self.assertEqual(product['ro.product.product.' + field], 'annibale')
        for rel in ('system/system/build.prop', 'product/etc/build.prop', 'odm/build.prop'):
            props = port.properties(self.root / rel)
            for key, value in props.items():
                if re.fullmatch(r'ro\.product\.(?:(?:odm|product)\.)?(model|device|name)|ro.build.product', key):
                    self.assertEqual(value, 'annibale', key)

    def test_generic_product_name_preserves_region_without_replacing_real_model(self):
        saved = {'identity': {'model': 'Xiaomi donor model', 'device': 'miproduct',
                              'name': 'miproduct_annibale_global'},
                 'partition_properties': {}, 'build_product': 'miproduct'}
        result = port.resolve_generic_donor_identity(saved, {'ro.product.mod_device': 'annibale_global'})
        self.assertEqual(result['identity'], {'model': 'Xiaomi donor model', 'device': 'annibale',
                                              'name': 'annibale_global'})
        self.assertEqual(result['build_product'], 'annibale')
        with self.assertRaisesRegex(ValueError, 'no donor codename'):
            port.resolve_generic_donor_identity({'identity': dict.fromkeys(port.IDENTITY_FIELDS, 'miproduct')}, {})

    def test_android16_identity_policy_is_unchanged(self):
        port.assemble(self.root, True)
        self.assertFalse((self.root / 'donor_identity.json').exists())

    def test_wrong_android_apex_is_rejected(self):
        stock = Path(self.tmp.name) / 'stock17'
        fixture(stock, 37)
        with self.assertRaisesRegex(ValueError, 'Android 16 stock'):
            port.replace_apex(self.root, stock)

    def test_android17_forced_adb_keeps_crypto_guards_and_miui_branches(self):
        port.set_props(self.root / 'system/system/build.prop', {'ro.build.version.sdk': '37'})
        branch = (self.root / 'system_ext/etc/init/miuserfs.rc').read_bytes()
        init = (self.root / 'system/system/etc/init/hw/init.rc').read_bytes()
        port.write(self.root / 'system/system/etc/prop.default', 'ro.debuggable=0\n')
        port.finish(self.root, 'OnePlusAce3V', None, REPO / 'fixes', adb=True)
        self.assertIn('reboot_on_failure', (self.root / 'system/system/etc/init/hw/init.rc').read_text())
        self.assertEqual((self.root / 'system_ext/etc/init/miuserfs.rc').read_bytes(), branch)
        self.assertEqual((self.root / 'system/system/etc/init/hw/init.rc').read_bytes(), init)
        self.assertEqual(port.properties(self.root / 'system/system/etc/prop.default')['ro.debuggable'], '1')

    def test_hyperos4_uses_early_shell_adb_and_calendar_allowlist_by_default(self):
        root = Path(self.tmp.name) / 'hyperos4'
        fixture(root, 37)
        port.set_props(root / 'product/etc/build.prop', {
            'ro.mi.os.version.incremental': 'OS4.0.2.0.XPKEUXM | port',
            'ro.miui.build.region': 'eea'})
        (root / 'product/ai/taiyi/config').mkdir(parents=True)
        original_apex = root / 'system/system/apex/com.android.adbd/bin/adbd'
        original_apex_bytes = original_apex.read_bytes()
        vendor_policy = root / 'vendor/etc/selinux/vendor_sepolicy.cil'
        vendor_policy_bytes = vendor_policy.read_bytes()
        platform_policy = root / 'system/system/etc/selinux/plat_sepolicy.cil'
        port.write(platform_policy, '(type fixture)\n')
        stamp = platform_policy.with_name('plat_sepolicy_and_mapping.sha256')
        port.write(stamp, 'old cache hash\n')
        usb = root / 'system/system/etc/init/hw/init.usb.rc'
        port.write(usb, 'service adbd /system/bin/adbd --root_seclabel=u:r:su:s0\n')
        port.write(root / 'product/priv-app/MiuiCalendar/MiuiCalendar.apk', 'calendar')
        port.write(root / 'product/etc/permissions/existing.xml',
                   '<permissions><privapp-permissions package="com.xiaomi.calendar">'
                   '<permission name="android.permission.STATUS_BAR"/>'
                   '</privapp-permissions></permissions>')

        report = port.finish(root, 'OnePlusAce3V', None, REPO / 'fixes')

        self.assertEqual(report['taiyi']['resource_path'], '/mi_ext/product/ai/taiyi')
        self.assertEqual(report['taiyi']['qnn'], 'OEM QNN archive absent')
        self.assertTrue(report['noauth_boot_adb'])
        self.assertFalse(report['force_adb'])
        self.assertFalse(report['boot_adb']['authentication'])
        self.assertEqual(report['boot_adb']['shell_uid'], 2000)
        self.assertEqual(original_apex.read_bytes(), original_apex_bytes)
        self.assertEqual(vendor_policy.read_bytes(), vendor_policy_bytes)
        self.assertIn('(allow init adbd_exec (file (mounton)))', platform_policy.read_text())
        self.assertNotIn('typepermissive', platform_policy.read_text())
        self.assertNotEqual(stamp.read_text(), 'old cache hash\n')
        self.assertNotIn('--root_seclabel', usb.read_text())
        rc = (root / 'system/system/etc/init/hyperos_force_adb.rc').read_text()
        self.assertIn('on property:init.svc.bootanim=running', rc)
        self.assertIn('on zygote-start', rc)
        self.assertIn('/apex/com.android.adbd/bin/adbd bind', rc)
        self.assertNotIn('setenforce', rc)
        self.assertEqual(port.properties(root / 'system/system/etc/prop.default'),
                         {'ro.debuggable': '0', 'ro.secure': '1', 'ro.adb.secure': '0'})
        meta = port.Metadata(root, 'system')
        self.assertEqual(meta.fs['system/system/etc/prop.default'], ['0', '0', '0644'])
        self.assertEqual(meta.ctx['system/system/bin/ace3v-adbd'], ['u:object_r:adbd_exec:s0'])
        allowlist = report['privapp_permissions']
        target = ET.parse(root / allowlist['path']).getroot()
        self.assertEqual(target[0].get('package'), 'com.xiaomi.calendar')
        self.assertEqual({grant.get('name') for grant in target[0]}, {
            'android.permission.GET_ACCOUNTS_PRIVILEGED', 'android.permission.INTERACT_ACROSS_USERS',
            'android.permission.MOUNT_UNMOUNT_FILESYSTEMS', 'android.permission.WRITE_SECURE_SETTINGS'})

    def test_apex_source_metadata_replaces_donor_metadata(self):
        stock = Path(self.tmp.name) / 'stock'
        fixture(stock)
        (stock / 'system_ext/apex/com.android.art.compatible.apex').unlink()
        apex = stock / 'system_ext/apex/com.android.compos.apex'
        port.write(apex, 'stock compos')
        meta = port.Metadata(stock, 'system_ext')
        meta.pin('apex/com.android.compos.apex', 'apex_test_file', '0640')
        meta.save()
        port.replace_apex(self.root, stock)
        self.assertFalse((self.root / 'system_ext/apex/com.android.art.compatible.apex').exists())
        self.assertEqual(port.Metadata(self.root, 'system_ext').fs['system_ext/apex/com.android.compos.apex'], ['0', '0', '0640'])

    def test_clean_finish_has_secure_adb_and_original_crypto_services(self):
        port.assemble(self.root, True)
        stock = Path(self.tmp.name) / 'stock'
        fixture(stock)
        shutil.copy2(REPO / 'RES/system_ext/priv-app/Provision/Provision.apk',
                     self.root / 'system_ext/priv-app/Provision/Provision.apk')
        with patch.object(port, 'compile_policy', return_value={'compiled': True}):
            result = port.finish(self.root, 'OnePlusAce3V', stock, REPO / 'fixes')
        self.assertEqual(result['boringssl_reboot_guards_removed'], 3)
        init = (self.root / 'system/system/etc/init/hw/init.rc').read_text()
        self.assertIn('service boringssl_self_test64 /system/bin/boringssl_self_test64', init)
        self.assertNotIn('reboot_on_failure', init)
        self.assertNotIn('ace3v-crypto-test', init)
        self.assertNotIn('xeutoolbox -n ro.debuggable 0', init)
        self.assertFalse((self.root / 'system_ext/priv-app/Provision/oat').exists())
        self.assertFalse((self.root / 'system_ext/priv-app/Provision/lib').exists())
        expected = {'ro.debuggable': '0', 'ro.secure': '1', 'ro.adb.secure': '0'}
        self.assertEqual({key: port.properties(self.root / 'system/system/etc/prop.default')[key]
                          for key in expected}, expected)
        self.assertEqual({key: port.properties(self.root / 'system/system/build.prop')[key]
                          for key in expected}, expected)
        self.assertFalse(result['force_adb'])
        self.assertFalse(result['secure_boot_adb'])
        self.assertTrue(result['noauth_boot_adb'])
        self.assertTrue((self.root / 'system/system/etc/init/hyperos_force_adb.rc').is_file())
        self.assertEqual(port.properties(self.root / 'system/system/build.prop')['persist.sys.usb.config'], 'adb')
        self.assertIn('on property:ro.debuggable=1', (self.root / 'system_ext/etc/init/miuserfs.rc').read_text())
        self.assertIn('donor_flag', (self.root / 'product/etc/device_features/peridot.xml').read_text())
        script = self.root / 'system/system/bin/ace3v-skip-setup.sh'
        self.assertNotIn(b'\r', script.read_bytes())
        self.assertEqual(port.Metadata(self.root, 'system').fs['system/system/bin/ace3v-skip-setup.sh'][2], '0755')

    def test_android16_flag_preserves_noauth_shell_privileges(self):
        port.assemble(self.root, True)
        stock = Path(self.tmp.name) / 'stock'
        fixture(stock)
        with patch.object(port, 'compile_policy', return_value={'compiled': True}):
            result = port.finish(self.root, 'OnePlusAce3V', stock, REPO / 'fixes', adb=True)
        props = port.properties(self.root / 'system/system/etc/prop.default')
        self.assertEqual(props['ro.debuggable'], '0')
        self.assertEqual(props['ro.secure'], '1')
        self.assertEqual(props['ro.adb.secure'], '0')
        self.assertTrue(result['force_adb'])
        self.assertFalse(result['secure_boot_adb'])
        self.assertTrue((self.root / 'system/system/etc/init/hyperos_force_adb.rc').is_file())

    def test_logging_wrapper_is_removed_without_removing_test(self):
        init = self.root / 'system/system/etc/init/hw/init.rc'
        port.write(init, 'service boringssl_self_test64 /system/bin/sh /system/bin/ace3v-crypto-test.sh boringssl_self_test64 /system/bin/boringssl_self_test64\n    seclabel u:r:boringssl_self_test:s0\n    oneshot\n')
        port.clean_crypto(self.root)
        self.assertEqual(init.read_text(), 'service boringssl_self_test64 /system/bin/boringssl_self_test64\n    oneshot\n')

    @unittest.skipIf(os.name == 'nt', 'native Linux symlinks')
    def test_windows_extractor_symlinks_are_converted_on_linux(self):
        encoded = self.root / 'mi_ext/system/bin/encoded-link'
        encoded.write_bytes(b'!<symlink>' + ('/system/bin/sh\0').encode('utf-16'))
        port.assemble(self.root, True)
        self.assertEqual(os.readlink(self.root / 'system/system/bin/encoded-link'), '/system/bin/sh')

    @unittest.skipIf(os.name == 'nt', 'native Linux symlinks')
    def test_repacked_inode_keeps_uid_gid_mode_capabilities_and_selinux(self):
        port.assemble(self.root, True)
        generated = self.root / 'system/system/etc/init/generated.rc'
        port.write(generated, 'on boot\n    setprop test.fixture 1\n')
        generated.chmod(0o777)  # Simulate Windows/DrvFS host mode.
        erofs_config.sync_config(str(self.root), 'system')
        image = Path(self.tmp.name) / 'system.img'
        tools = REPO / 'bin/Linux/x86_64'
        subprocess.run([str(tools / 'mkfs.erofs'), '-zlz4hc,0', '--mount-point=/system',
                        '--product-out=' + str(self.root),
                        '--fs-config-file=' + str(self.root / 'config/system_fs_config'),
                        '--file-contexts=' + str(self.root / 'config/system_file_contexts'),
                        str(image), str(self.root / 'system')], check=True, capture_output=True)
        extracted = Path(self.tmp.name) / 'roundtrip'
        subprocess.run([str(tools / 'extract.erofs'), '-i', str(image), '-x', '--only-cfg',
                        '-s', '-f', '-o', str(extracted)], check=True, capture_output=True)
        actual = port.Metadata(extracted, 'system')
        self.assertEqual(actual.fs['system/system/bin/moved-service'], ['1000', '2000', '0750', 'capabilities=0x400'])
        self.assertEqual(actual.ctx['system/system/bin/moved-service'], ['u:object_r:custom_exec:s0'])
        self.assertEqual(actual.fs['system/system/etc/init/generated.rc'][2], '0644')

    def test_context_override_keeps_existing_owner_and_capabilities(self):
        port.assemble(self.root, True)
        erofs_config.set_context(str(self.root), 'system', 'system/bin/moved-service', 'updated_exec', '0750')
        meta = port.Metadata(self.root, 'system')
        self.assertEqual(meta.fs['system/system/bin/moved-service'], ['1000', '2000', '0750', 'capabilities=0x400'])
        self.assertEqual(meta.ctx['system/system/bin/moved-service'], ['u:object_r:updated_exec:s0'])

    @unittest.skipIf(os.name == 'nt', 'native Linux symlinks')
    def test_sync_preserves_metadata_and_does_not_dereference_absolute_link(self):
        port.assemble(self.root, True)
        erofs_config.sync_config(str(self.root), 'system')
        meta = port.Metadata(self.root, 'system')
        self.assertEqual(meta.fs['system/system/bin/moved-service'], ['1000', '2000', '0750', 'capabilities=0x400'])
        self.assertEqual(meta.fs['system/mi_ext/system'][2], '0777')
        self.assertEqual(meta.ctx['system/system/bin/moved-service'], ['u:object_r:custom_exec:s0'])


if __name__ == '__main__':
    unittest.main()
