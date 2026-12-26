"""An exported GIT_DIR must never reach a test fixture: it beats `git -C <tmp>`,
so a fixture's setup would commit into the repo it names."""
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import GIT_LOCATION, REPO_ROOT

PROBE = "import os; print(sorted(k for k in os.environ if k.startswith('GIT_') and k in %r))" % (GIT_LOCATION,)


class GitEnvIsolationTest(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ, **{k: "/nonexistent/decoy" for k in GIT_LOCATION})

    def test_importing_the_harness_drops_the_git_location_vars(self):
        p = subprocess.run([sys.executable, "-c", "import harness; " + PROBE],
                           cwd=os.path.join(REPO_ROOT, "tests"), env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertEqual("[]", p.stdout.strip())

    def test_run_tests_sh_drops_them_before_any_suite(self):
        with open(os.path.join(REPO_ROOT, "run-tests.sh")) as fh:
            body = fh.read()
        preamble = body[:body.index("\nrc=0\n")]
        p = subprocess.run(["bash", "-c", preamble + "\n" + 'exec python3 -c "$1"', "run-tests.sh", PROBE],
                           cwd=REPO_ROOT, env=self.env, capture_output=True, text=True)
        self.assertEqual(0, p.returncode, p.stderr)
        self.assertEqual("[]", p.stdout.strip().splitlines()[-1])


if __name__ == "__main__":
    unittest.main()
