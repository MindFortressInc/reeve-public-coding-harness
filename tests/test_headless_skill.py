"""launchd/headless-skill.sh exits with its child's real status.

It used to end on a `{ ... }` group whose last command is the `exit=$rc` echo,
so every fire -- a `timeout` kill (124), a crash, a non-zero from claude --
reported 0 to launchd. Pinned: the child's status is the script's status, the
EXIT trap still removes the lock, and a fire whose log cannot be opened is a
failure even with rc=0 exported.

Isolation: the REAL script runs under /bin/zsh with a sandbox HOME, and
`$HOME/.local/bin/claude` is a stub, so the real claude binary is never
reachable. The lock path is fixed by the script (/tmp/headless-skill-$NAME.lock),
so each test uses a uuid NAME and removes only that lock if a run leaves it.
"""
import os
import subprocess
import sys
import time
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import REPO_ROOT, HookSandbox

SCRIPT = os.path.join(REPO_ROOT, "launchd", "headless-skill.sh")
# The script runs `timeout` from its own fixed PATH: the real binary, since the
# point is the status timeout actually returns on a kill.
HAVE_TIMEOUT = any(os.access(os.path.join(d, "timeout"), os.X_OK)
                   for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"))
HAVE_ZSH = os.access("/bin/zsh", os.X_OK)

# `exec sleep` makes the sleeping process the one timeout signals, so SIGTERM
# ends it at once and the -k 60 never matters.
STUB = """#!/bin/sh
printf '%s\\n' "$*" >> "$STUB_CALLS"
case "$STUB_MODE" in
  ok)   echo "stub ok"; exit 0 ;;
  fail) echo "stub failing"; exit 1 ;;
  hang) exec sleep 5 ;;
esac
exit 99
"""


@unittest.skipUnless(HAVE_ZSH and HAVE_TIMEOUT, "needs /bin/zsh and `timeout`")
class HeadlessSkillExitTest(unittest.TestCase):
    def setUp(self):
        self.sbx = HookSandbox()
        self.addCleanup(self.sbx.close)
        localbin = os.path.join(self.sbx.home, ".local", "bin")
        os.makedirs(localbin)
        stub = os.path.join(localbin, "claude")
        with open(stub, "w") as fh:
            fh.write(STUB)
        os.chmod(stub, 0o755)
        self.calls = os.path.join(self.sbx.dir, "stub-calls")
        self.name = "test-%s" % uuid.uuid4().hex
        self.lock = "/tmp/headless-skill-%s.lock" % self.name
        self.log = os.path.join(self.sbx.claude, "logs", "headless-%s.log" % self.name)
        self.addCleanup(lambda: os.path.isdir(self.lock) and os.rmdir(self.lock))

    def run_script(self, mode, timeout_s="30", extra=None):
        env = self.sbx.env(dict({"STUB_MODE": mode, "STUB_CALLS": self.calls}, **(extra or {})))
        start = time.monotonic()
        p = subprocess.run(["/bin/zsh", SCRIPT, self.name, timeout_s, "/x"],
                           capture_output=True, text=True, env=env, timeout=60)
        return p, time.monotonic() - start

    def test_the_childs_status_is_the_scripts_status(self):
        for mode, timeout_s, want in (("ok", "30", 0), ("fail", "30", 1), ("hang", "1", 124)):
            with self.subTest(mode=mode):
                p, elapsed = self.run_script(mode, timeout_s)
                with open(self.log) as fh:
                    log = fh.read()
                self.assertEqual(p.returncode, want, log)
                self.assertIn("] exit=%d\n" % want, log)
                self.assertLess(elapsed, 30)
                self.assertFalse(os.path.exists(self.lock), "EXIT trap must remove the lock")

    def test_unwritable_log_exits_1_even_with_rc_0_exported(self):
        os.makedirs(self.log)  # the group's redirect fails, so the child never runs
        p, _ = self.run_script("ok", extra={"rc": "0"})
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertFalse(os.path.exists(self.calls))
        self.assertFalse(os.path.exists(self.lock))


if __name__ == "__main__":
    unittest.main()
