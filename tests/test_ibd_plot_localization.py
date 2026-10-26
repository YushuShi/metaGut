"""The additive IBD summary labels are complete in every supported plot locale."""
import json
import unittest
from pathlib import Path

from nonmalignant_disease_config import IBD_DISEASES
from scripts import plot_localization as labels


ROOT = Path(__file__).resolve().parents[1]


class IbdPlotLocalizationTests(unittest.TestCase):
    def test_new_ibd_exposures_pass_strict_localization(self):
        labels.validate_localizations(
            ROOT, exposures=['boron','mind_diet','whey_protein'],
            diseases=IBD_DISEASES, categories=['Minerals & Trace Elements','Diet','Other'],
            locales=labels.supported_languages(ROOT))
        self.assertEqual(labels.exposure_label(ROOT,'mind_diet','en'),'MIND Diet')
        for locale in labels.supported_languages(ROOT):
            for exposure in ('boron','mind_diet','whey_protein'):
                self.assertTrue(labels.exposure_label(ROOT,exposure,locale))

    def test_existing_browser_boron_and_mind_translations_are_preserved(self):
        catalog=json.loads((ROOT/'static/i18n-translations.json').read_text())
        for slug,name in [('boron','Boron'),('mind_diet','MIND diet')]:
            for locale in labels.supported_languages(ROOT):
                if locale != 'en':
                    self.assertEqual(labels.exposure_label(ROOT,slug,locale),catalog[name][locale])
        self.assertEqual(labels.exposure_label(ROOT,'whey_protein','zh-CN'),'乳清蛋白')
        self.assertEqual(labels.exposure_label(ROOT,'whey_protein','es'),'Proteína de suero de leche')
        self.assertEqual(labels.exposure_label(ROOT,'whey_protein','fr'),'Protéine de lactosérum')


if __name__=='__main__':
    unittest.main()
