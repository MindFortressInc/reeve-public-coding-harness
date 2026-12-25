"""One rule sheet for writing less code, named by every prompt that writes code."""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SHEET = "playbooks/lean.md"
CODE_WRITING_PROMPTS = {
    "commands/PRlaunch.md": 3,  # the trim phase, the deep-review fix step and the CR CLI fix step
    "playbooks/deep-review/publish-and-fix.md": 1,
    "playbooks/deep-review/consolidation-detail.md": 1,
}


class LeanSheet(unittest.TestCase):
    def test_sheet_is_short_and_keeps_the_licence(self):
        text = (ROOT / SHEET).read_text()
        self.assertLess(len(text.splitlines()), 80)
        self.assertIn("Copyright (c) 2026 DietrichGebert", text)
        self.assertIn("Permission is hereby granted", text)

    def test_never_cut_wins_over_the_trim_steps(self):
        never_cut = (ROOT / SHEET).read_text().split("## Never cut", 1)[1]
        self.assertIn("overrides everything above", never_cut)

    def test_trimming_covers_what_the_first_trims_broke(self):
        # Early trims absorbed stacked children, broke a child PR, and cut a privacy fix that only a
        # second reader caught.
        trimming = (ROOT / SHEET).read_text().split("## Trimming a PR", 1)[1].split("## Never cut", 1)[0]
        for needle in ("every ticket the PR now ships", "open stacked children", "ruled FIXED",
                       "someone who didn't trim"):
            with self.subTest(needle):
                self.assertIn(needle, trimming)

    def test_every_code_writing_prompt_names_the_sheet(self):
        for path, uses in CODE_WRITING_PROMPTS.items():
            with self.subTest(path):
                self.assertGreaterEqual((ROOT / path).read_text().count(SHEET), uses)


if __name__ == "__main__":
    unittest.main()
