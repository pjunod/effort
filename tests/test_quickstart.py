"""Smoke test the public CLI using a fresh home and an independent Git checkout."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import sys
import unittest

SOURCE = Path(__file__).resolve().parents[1]


class QuickStart(unittest.TestCase):
    def test_launch_agent_preserves_custom_home(self):
        with tempfile.TemporaryDirectory(prefix="custom home ") as tmp:
            env = {"HOME": tmp, "PATH": os.environ["PATH"], "EFFORT_HOME": tmp}
            plan = subprocess.check_output([sys.executable, "-B", str(SOURCE / "install_ui.py"), "--dry-run"],
                                           env=env, text=True)
            variables = json.loads(plan)["configuration"]["EnvironmentVariables"]
            self.assertEqual(Path(variables["EFFORT_HOME"]), Path(tmp).resolve())
            self.assertIn(str(Path(tmp).resolve() / "bin"), variables["PATH"].split(os.pathsep))

    def test_continue_in_a_second_process(self):
        with tempfile.TemporaryDirectory(prefix="effort demo ") as tmp:
            root = Path(tmp).resolve()
            env = {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": tmp,
                   "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1"}

            def run(*args, data=None, ok=True):
                result = subprocess.run(args, cwd=root, env=env, text=True, capture_output=True,
                                        input=json.dumps(data) if data else None, timeout=30)
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                return result.stdout

            cli = str(SOURCE / "effort")
            run("git", "init", "-q")
            run("git", "-c", "user.name=Example", "-c", "user.email=test@example.org",
                "commit", "--allow-empty", "-qm", "Initial commit")
            run(cli, "status")
            home = root / ".local/share/effort"
            self.assertTrue((home / "state/efforts/registry.sqlite3").is_file())
            self.assertIn("Checkpoint", run(cli, "protocol"))
            (home / "projects.json").write_text(json.dumps({
                "mail": {"label": "Mail service", "repositories": ["mail-api"]}
            }))
            self.assertIn("Mail service", run(cli, "classification", "catalog"))
            run(cli, "create", "--agent", "codex", "--session", "a", "--op-id", "demo",
                "--data", "-", data={"title": "Test restart", "request": "Restart a task",
                "outcome": "Preserve state", "criteria": ["Can resume"], "work": ["Run test"],
                "classification": {"project": "mail"}, "next": "Check resume"})
            record = json.loads(run(cli, "resume", "--workspace", tmp, "--json"))["effort"]
            run(cli, "handoff", record["id"], "--expect-revision", str(record["revision"]),
                "--agent", "codex", "--session", "a", "--op-id", "pass", "--data", "-",
                data={"summary": "Tested", "next": "Review progress", "processes": []})
            self.assertIn("Review progress", run(cli, "resume", "--workspace", tmp))
            env["EFFORT_HOME"] = str(root / "missing mount")
            run(cli, "status", ok=False)
            self.assertFalse(Path(env["EFFORT_HOME"]).exists())


if __name__ == "__main__":
    unittest.main()
