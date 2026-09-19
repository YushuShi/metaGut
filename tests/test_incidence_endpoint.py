import unittest

from scripts import incidence_endpoint
from scripts import monthly_evidence_update as monthly


class IncidenceEndpointPromptTests(unittest.TestCase):
    def test_rule_requires_first_diagnosis_and_rejects_death_or_recurrence(self):
        rule = incidence_endpoint.PROMPT_RULE.casefold()
        for phrase in ("first diagnosis", "time from diagnosis", "death", "recurrence",
                       "s2-wrong-outcome"):
            self.assertIn(phrase, rule)

    def test_rule_is_bound_to_all_screening_stages(self):
        marker = "modeled failure event"
        self.assertIn(marker, monthly.FIRST_SCREEN_INSTRUCTIONS)
        self.assertIn(marker, monthly.SECOND_SCREEN_INSTRUCTIONS)
        self.assertIn(marker, monthly.FULL_TEXT_INSTRUCTIONS)


if __name__ == "__main__":
    unittest.main()
