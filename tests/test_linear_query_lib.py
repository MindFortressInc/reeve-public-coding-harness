"""Tests for hooks/lib/linear-query.sh, the shared Linear transport.

The lib is SOURCED by branch-name-gate.sh, collision-check.sh,
linear-startwork.sh and reconcile-ticket.sh. Pinned here:
  * sourcing it defines functions only: no globals, no `exit`, no change to the
    caller's shell options;
  * linear_query sends {query} alone, or {query, variables} when given them,
    with the key in a --config file and never in curl's argv;
  * each caller keeps its own policy when the lib is missing (a partial vendor
    of hooks/): the branch gate fails open, collision-check reports DEGRADED.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import CURL_CAPTURE_SHIM, REAL_HOOKS

LIB = os.path.join(REAL_HOOKS, "lib", "linear-query.sh")
CALLERS = ["branch-name-gate.sh", "collision-check.sh",
           "linear-startwork.sh", "reconcile-ticket.sh"]


class LinearQueryLibTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lq-test-")
        self.bin = os.path.join(self.dir, "bin")
        os.makedirs(self.bin)
        self.cap = os.path.join(self.dir, "capture")
        open(self.cap, "w").close()
        shim = os.path.join(self.bin, "curl")
        with open(shim, "w") as fh:
            fh.write(CURL_CAPTURE_SHIM)
        os.chmod(shim, 0o755)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _bash(self, script, extra_env=None):
        env = {"PATH": self.bin + os.pathsep + os.environ["PATH"],
               "HOME": self.dir, "CURL_CAPTURE_FILE": self.cap}
        env.update(extra_env or {})
        return subprocess.run(["bash", "-c", script, "_", LIB],
                              capture_output=True, text=True, env=env)

    def _bodies(self):
        """The JSON bodies curl was handed via -d, in call order."""
        out = []
        with open(self.cap) as fh:
            for line in fh:
                if " -d " in line:
                    out.append(json.loads(line.split(" -d ", 1)[1]))
        return out

    def test_sourcing_leaves_caller_options_and_variables_alone(self):
        p = self._bash(
            'set -euo pipefail; o1=$-; p1=$(set -o | grep pipefail)\n'
            'v1=$(compgen -v | sort)\n'
            '. "$1"\n'
            'v2=$(compgen -v | grep -vx v1 | sort)\n'
            '[ "$o1" = "$-" ] || { echo "opts changed: $o1 -> $-"; exit 9; }\n'
            '[ "$p1" = "$(set -o | grep pipefail)" ] || { echo pipefail; exit 9; }\n'
            'new=$(comm -13 <(echo "$v1") <(echo "$v2") | grep -vx -e o1 -e p1 || true)\n'
            '[ -z "$new" ] || { echo "globals: $new"; exit 9; }\n'
            'declare -F linear_key linear_query linear_issue_query >/dev/null\n'
            'echo still-running')
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("still-running", p.stdout)

    def test_a_failed_request_returns_to_the_caller(self):
        # curl absent from PATH: the function fails, the caller's shell lives on.
        os.remove(os.path.join(self.bin, "curl"))
        p = self._bash('. "$1"; PATH=/nonexistent linear_query k "query { x }"; '
                       'echo "rc=$?"')
        self.assertIn("rc=", p.stdout)
        self.assertNotIn("rc=0", p.stdout)

    def test_query_without_variables_sends_query_only(self):
        p = self._bash('. "$1"; linear_query KEY123 "query { viewer { id } }"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self._bodies(), [{"query": "query { viewer { id } }"}])

    def test_mutation_variables_are_sent_as_variables(self):
        p = self._bash(
            '. "$1"; linear_query KEY123 \'mutation($id: String!) { x(id: $id) }\' '
            '"$(jq -n --arg id abc \'{id:$id}\')"')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self._bodies(), [{
            "query": "mutation($id: String!) { x(id: $id) }",
            "variables": {"id": "abc"}}])

    def test_key_reaches_auth_header_but_not_argv(self):
        self._bash('. "$1"; linear_query SECRETKEY "query { x }"')
        with open(self.cap) as fh:
            lines = fh.read().splitlines()
        argv = [ln for ln in lines if " -d " in ln]
        self.assertTrue(argv)
        self.assertNotIn("SECRETKEY", argv[0])
        self.assertIn('header = "Authorization: SECRETKEY"', lines)
        self.assertIn("--max-time 8", argv[0])

    def test_key_env_var_wins_over_the_key_file(self):
        kf = os.path.join(self.dir, "creds.json")
        with open(kf, "w") as fh:
            json.dump({"env": {"LINEAR_API_KEY": "lin_from_file"}}, fh)
        p = self._bash('. "$1"; echo "key=$(linear_key)"',
                       {"LINEAR_API_KEY": "lin_from_env", "LINEAR_KEY_FILE": kf})
        self.assertIn("key=lin_from_env", p.stdout)
        p = self._bash('. "$1"; echo "key=$(linear_key)"')
        self.assertEqual(p.stdout.strip(), "key=")

    def test_issue_query_without_a_team_sends_nothing(self):
        p = self._bash('. "$1"; linear_issue_query KEY 42 "identifier"; echo "rc=$?"')
        self.assertIn("rc=1", p.stdout)
        self.assertEqual(self._bodies(), [])

    def test_issue_query_honours_team_api_and_key_file_overrides(self):
        kf = os.path.join(self.dir, "creds.json")
        with open(kf, "w") as fh:
            json.dump({"env": {"LINEAR_API_KEY": "lin_from_file"}}, fh)
        p = self._bash(
            '. "$1"; k=$(linear_key); echo "key=$k"; '
            'linear_issue_query "$k" 42 "identifier branchName"',
            {"LINEAR_DEV_TEAM_ID": "TEAM-X", "LINEAR_API_URL": "https://x.test/gql",
             "LINEAR_KEY_FILE": kf})
        self.assertIn("key=lin_from_file", p.stdout)
        with open(self.cap) as fh:
            captured = fh.read()
        self.assertIn("https://x.test/gql", captured)
        self.assertIn('header = "Authorization: lin_from_file"', captured)
        (body,) = self._bodies()
        self.assertEqual(body["query"],
                         'query { issues(filter: { number: { eq: 42 }, team: { id: '
                         '{ eq: "TEAM-X" } } }) { nodes { identifier branchName } } }')

    def test_no_caller_hand_rolls_the_transport_any_more(self):
        for name in CALLERS:
            with open(os.path.join(REAL_HOOKS, name)) as fh:
                src = fh.read()
            with self.subTest(hook=name):
                self.assertNotIn("api.linear.app", src)
                self.assertNotIn("jq -r '.env.LINEAR_API_KEY", src)
                self.assertIn("lib/linear-query.sh", src)


class MissingLibPolicyTest(unittest.TestCase):
    """A hooks/ copy without lib/: each caller keeps its own failure policy."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lq-nolib-")
        self.hooks = os.path.join(self.dir, "hooks")
        os.makedirs(self.hooks)
        for name in CALLERS + ["shell-code-only.sh"]:
            shutil.copy(os.path.join(REAL_HOOKS, name), self.hooks)
        self.bin = os.path.join(self.dir, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "curl"), "w") as fh:
            fh.write("#!/bin/bash\necho CURL-CALLED >&2\n"
                     "echo '{\"data\":{\"issues\":{\"nodes\":[{\"branchName\":\"x\"}]}}}'\n")
        os.chmod(os.path.join(self.bin, "curl"), 0o755)
        self.env = {"PATH": self.bin + os.pathsep + os.environ["PATH"], "HOME": self.dir,
                    "LINEAR_API_KEY": "k", "LINEAR_DEV_TEAM_ID": "team"}

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_branch_gate_fails_open_without_the_lib(self):
        payload = json.dumps({"tool_input": {"command": "git checkout -b me/dev-1-off-slug"},
                              "cwd": self.dir})
        p = subprocess.run(["bash", os.path.join(self.hooks, "branch-name-gate.sh")],
                           input=payload, capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "")  # no deny
        self.assertNotIn("CURL-CALLED", p.stderr)

    def test_branch_gate_keeps_its_token_floor_without_the_lib(self):
        payload = json.dumps({"tool_input": {"command": "git checkout -b me/no-token"},
                              "cwd": self.dir})
        p = subprocess.run(["bash", os.path.join(self.hooks, "branch-name-gate.sh")],
                           input=payload, capture_output=True, text=True, env=self.env)
        self.assertIn('"permissionDecision":"deny"', p.stdout.replace(" ", ""))

    def test_collision_check_degrades_without_the_lib(self):
        roots = os.path.join(self.dir, "clones")
        os.makedirs(roots)
        env = dict(self.env, COLLISION_CHECK_ROOTS=roots, COLLISION_CHECK_SKIP_REMOTE="1",
                   COLLISION_CHECK_SELF_DIR=self.dir, COLLISION_CHECK_PR_CACHE_DIR="",
                   COLLISION_CHECK_OWN_ORGS="acme", COLLISION_CHECK_SKIP_PRS="1")
        with open(os.path.join(self.bin, "gh"), "w") as fh:
            fh.write("#!/bin/bash\nexit 0\n")
        os.chmod(os.path.join(self.bin, "gh"), 0o755)
        p = subprocess.run(["bash", os.path.join(self.hooks, "collision-check.sh"), "dev-9999"],
                           capture_output=True, text=True, env=env)
        out = p.stdout + p.stderr
        self.assertEqual(p.returncode, 3, out)
        self.assertIn("linear-query.sh not found", out)
        self.assertNotIn("CLEAR", out)


if __name__ == "__main__":
    unittest.main()
