from pathlib import Path
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
from probe_unpacked import make_conf, probe
from rom_identity import donor_info, output_name, select_profile


class ROMIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def put(self, relative, contents):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding='utf-8')

    def test_realme_marketing_name_from_stock_manifest(self):
        self.put('odm/etc/build.prop', 'ro.product.odm.model=RMX5011\nro.product.odm.device=REFixture\n')
        self.put('vendor/build.prop', 'ro.product.vendor.model=REFERENCE\n'
                 'ro.product.vendor.brand=OPPO\nro.vendor.oplus.market.enname=RMX5011\n')
        self.put('my_manifest/etc/build.prop', 'ro.oplus.image.system_ext.brand=realme\n'
                 'ro.vendor.realme.market.enname=realme Test Pro+\n')
        result = probe(self.root, REPO / 'devices')
        self.assertEqual(result['target'], {'name': 'realme Test Pro+', 'model': 'RMX5011',
                         'device': 'REFixture', 'brand': 'realme', 'profile': '', 'status': 'Experimental'})
        self.assertIn('my_manifest/etc/build.prop:', result['identity']['market_name']['source'])
        config = make_conf(result)
        self.assertIn('camera_source=donor', config)
        self.assertNotIn('fod_location=522,2413', config)
        self.assertNotIn('miui_resolution=1440,3168,480', config)

    def test_stock_odm_selects_oneplus_profile_even_with_generic_or_stale_vendor(self):
        self.put('vendor/build.prop', 'ro.product.vendor.model=PJZ110\nro.product.vendor.device=generic\n')
        self.put('odm/build.prop', 'ro.product.odm.model=pjf110\nro.product.odm.device=OP5CFBL1\n'
                 'ro.product.odm.brand=oneplus\nro.product.odm.marketname=一加 Ace 3V\n')
        result = probe(self.root, REPO / 'devices')
        self.assertEqual(result['target']['profile'], 'OnePlusAce3V')
        self.assertEqual(result['target']['model'], 'pjf110')
        self.assertEqual(result['target']['device'], 'OP5CFBL1')
        self.assertEqual(result['target']['name'], 'OnePlus Ace 3V')

    def test_exact_hardware_alias_selects_profile_when_model_is_missing(self):
        self.put('vendor/build.prop', 'ro.product.vendor.model=ossi\nro.product.vendor.device=OP5CFBL1\n')
        target = probe(self.root, REPO / 'devices')['target']
        self.assertEqual(target['profile'], 'OnePlusAce3V')
        self.assertEqual(target['model'], 'PJF110')

    def test_oppo_filename_keeps_stock_model_and_donor_region_build(self):
        self.put('vendor/etc/build.prop', 'ro.product.vendor.model=CPH9999\n'
                 'ro.product.vendor.brand=oppo\nro.product.vendor.device=OPFixture\n'
                 'ro.vendor.oplus.market.name=OPPO Find Test\n')
        target = probe(self.root, REPO / 'devices')['target']
        self.put('product/etc/build.prop', 'ro.product.product.device=ossi\n'
                 'ro.mi.os.version.incremental=OS4.0.6.0.XPKMIXM | Toolbuild\n')
        self.put('mi_ext/etc/build.prop', 'ro.product.mod_device=annibale_eea_global\n')
        donor = donor_info(self.root, 37)
        self.assertEqual(output_name(target, donor), 'HyperOS_OPPOFindTest_CPH9999_annibale_OS4.0.6.0.XPKMIXM_A17_Port')
        self.assertEqual(output_name(target, donor, 'my_custom-port'), 'my_custom-port')
        self.assertEqual(output_name(target, donor, 'my_custom-port.zip'), 'my_custom-port')
        with self.assertRaisesRegex(ValueError, 'plain basename'):
            output_name(target, donor, '../out')

    def test_unknown_model_and_miui_version_still_get_valid_name(self):
        self.put('odm/build.prop', 'ro.product.odm.model=RMX9999\n')
        target = probe(self.root, REPO / 'devices')['target']
        self.put('system/system/build.prop', 'ro.build.version.incremental=V14.0.27.0.TMRCNXM\n'
                 'ro.product.system.device=marble\n')
        self.assertEqual(output_name(target, donor_info(self.root, 33)),
                         'MIUI_RMX9999_marble_V14.0.27.0.TMRCNXM_A13_Port')

    def test_ambiguous_match_requires_explicit_profile(self):
        for name in ('first', 'second'):
            self.put(f'devices/{name}/device.conf', 'match_models=RMX9999\n')
        profiles = self.root / 'devices'
        identity = {'model': {'value': 'rmx9999'}, 'device': None}
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            select_profile(identity, profiles)
        self.assertEqual(select_profile(identity, profiles, 'second')[0], 'second')


if __name__ == '__main__':
    unittest.main()
