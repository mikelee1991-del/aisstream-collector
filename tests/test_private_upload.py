"""Private-repo live upload guards. Fake gh only; no network."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import collect_aisstream as collector  # noqa: E402

FISH = "mikelee1991-del/FishScraper"
THIS_REPO = "mikelee1991-del/aisstream-collector"
TOKEN = "ghp_test_upload_token_do_not_leak"
POSITION_MARKERS = ("33.75", "-118.25", "latitude", "longitude")


def _row() -> dict:
    return {
        "mmsi": 367621160,
        "base_date_time": "2026-11-12T22:01:00+00:00",
        "longitude": -118.25,
        "latitude": 33.75,
        "sog": 8.0,
        "cog": 180.0,
        "heading": 180.0,
        "vessel_name": "FREEDOM",
        "call_sign": None,
        "vessel_type": None,
        "status": None,
        "length": None,
        "width": None,
        "draft": None,
        "transceiver": None,
        "vessel_name_norm": "FREEDOM",
        "report_boat_name": "Freedom",
        "date": "2026-11-12",
        "ais_source": "aisstream",
    }


class PrivateUploadTests(unittest.TestCase):
    def _tmpdir(self):
        class _Dir:
            def __enter__(self):
                self._tmp = tempfile.TemporaryDirectory()
                return Path(self._tmp.__enter__())

            def __exit__(self, exc_type, exc, tb):
                return self._tmp.__exit__(exc_type, exc, tb)

        return _Dir()

    def _shard_dir(self, out: Path) -> Path:
        collector.flush_day_buffers({"2026-11-12": [_row()]}, out, "111")
        status = out / "status.json"
        status.write_text('{"status": "ok", "kept": 1}\n')
        return status

    def _fake_gh(
        self,
        out: Path,
        *,
        visibility: str = "private",
        api_fail: bool = False,
        upload_fail: bool = False,
        view_fail: bool = False,
    ) -> tuple[Path, Path]:
        log = out / "gh.log"
        bindir = out / "bin"
        bindir.mkdir()
        fake_gh = bindir / "gh"
        if visibility == "private":
            api_body = '{"private": true, "visibility": "private"}'
        elif visibility == "public":
            api_body = '{"private": false, "visibility": "public"}'
        elif visibility == "garbage":
            api_body = "not-json"
        else:
            api_body = "{}"
        fake_gh.write_text(
            "#!/bin/bash\n"
            f'{{ printf "CMD"; for arg in "$@"; do printf " %s" "$arg"; done; printf "\\n"; }} >> "{log}"\n'
            'if [ "$1" = "-R" ]; then shift 2; fi\n'
            'if [ "$1" = "api" ]; then\n'
            + ("  exit 1\n" if api_fail else f'  printf "%s\\n" \'{api_body}\'\n  exit 0\n')
            + "fi\n"
            'if [ "$1" = "release" ] && [ "$2" = "view" ]; then\n'
            + ("  exit 1\n" if view_fail else "  exit 0\n")
            + "fi\n"
            'if [ "$1" = "release" ] && [ "$2" = "create" ]; then exit 0; fi\n'
            'if [ "$1" = "release" ] && [ "$2" = "upload" ]; then\n'
            + ("  exit 1\n" if upload_fail else "  exit 0\n")
            + "fi\n"
            "exit 1\n"
        )
        fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IEXEC)
        return bindir, log

    def _env(self, bindir: Path | None = None, **overrides: str | None) -> dict[str, str]:
        env = os.environ.copy()
        env.pop("UPLOAD_DRY_RUN", None)
        env.pop("GITHUB_RUN_ID", None)
        env["LIVE_REPO"] = FISH
        env["GH_TOKEN"] = TOKEN
        env["GITHUB_REPOSITORY"] = THIS_REPO
        env["GITHUB_TOKEN"] = "built-in-github-token-must-not-be-used"
        env["PATH"] = (
            (str(bindir) + os.pathsep if bindir is not None else "")
            + env.get("PATH", "")
        )
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def _run(self, out: Path, status: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(ROOT / "scripts" / "upload_live_shards.sh"), str(out), str(status)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )

    def _assert_no_secrets_or_positions(self, proc: subprocess.CompletedProcess[str]) -> None:
        blob = proc.stdout + proc.stderr
        self.assertNotIn(TOKEN, blob)
        self.assertNotIn("built-in-github-token-must-not-be-used", blob)
        for marker in POSITION_MARKERS:
            self.assertNotIn(marker, blob)

    def test_missing_token_fails_with_no_upload(self) -> None:
        with self._tmpdir() as out:
            status = self._shard_dir(out)
            bindir, log = self._fake_gh(out)
            env = self._env(bindir, GH_TOKEN=None)
            proc = self._run(out, status, env)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("GH_TOKEN", proc.stderr)
            self.assertNotIn("LIVE_REPO", proc.stderr)
            self.assertFalse(log.exists())
            self._assert_no_secrets_or_positions(proc)

    def test_github_token_is_not_a_fallback(self) -> None:
        with self._tmpdir() as out:
            status = self._shard_dir(out)
            bindir, log = self._fake_gh(out)
            env = self._env(bindir, GH_TOKEN="")
            proc = self._run(out, status, env)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("GH_TOKEN", proc.stderr)
            self.assertFalse(log.exists())
            self._assert_no_secrets_or_positions(proc)

    def test_missing_live_repo_fails(self) -> None:
        with self._tmpdir() as out:
            status = self._shard_dir(out)
            bindir, log = self._fake_gh(out)
            env = self._env(bindir, LIVE_REPO=None)
            proc = self._run(out, status, env)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("LIVE_REPO", proc.stderr)
            self.assertNotIn("GH_TOKEN", proc.stderr)
            self.assertFalse(log.exists())
            self._assert_no_secrets_or_positions(proc)

    def test_live_repo_equal_to_this_repo_fails(self) -> None:
        with self._tmpdir() as out:
            status = self._shard_dir(out)
            bindir, log = self._fake_gh(out)
            env = self._env(bindir, LIVE_REPO="MikeLee1991-Del/AISSTREAM-COLLECTOR")
            proc = self._run(out, status, env)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("LIVE_REPO", proc.stderr)
            self.assertFalse(log.exists())
            self._assert_no_secrets_or_positions(proc)

    def test_public_target_fails(self) -> None:
        with self._tmpdir() as out:
            status = self._shard_dir(out)
            bindir, log = self._fake_gh(out, visibility="public")
            proc = self._run(out, status, self._env(bindir))
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("public", proc.stderr)
            recorded = log.read_text() if log.exists() else ""
            self.assertNotIn("release upload", recorded)
            self._assert_no_secrets_or_positions(proc)

    def test_unreadable_visibility_fails(self) -> None:
        with self._tmpdir() as out:
            status = self._shard_dir(out)
            bindir, log = self._fake_gh(out, api_fail=True)
            proc = self._run(out, status, self._env(bindir))
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("visibility", proc.stderr)
            recorded = log.read_text() if log.exists() else ""
            self.assertNotIn("release upload", recorded)
            self._assert_no_secrets_or_positions(proc)

        with self._tmpdir() as out:
            status = self._shard_dir(out)
            bindir, log = self._fake_gh(out, visibility="garbage")
            proc = self._run(out, status, self._env(bindir))
            self.assertNotEqual(proc.returncode, 0)
            recorded = log.read_text() if log.exists() else ""
            self.assertNotIn("release upload", recorded)
            self._assert_no_secrets_or_positions(proc)

    def test_success_passes_dash_r_to_fishscraper_on_every_release_call(self) -> None:
        with self._tmpdir() as out:
            status = self._shard_dir(out)
            bindir, log = self._fake_gh(out, view_fail=True)
            proc = self._run(out, status, self._env(bindir))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            recorded = log.read_text()
            release_lines = [
                line for line in recorded.splitlines() if " release " in f" {line} "
            ]
            self.assertTrue(release_lines)
            for line in release_lines:
                self.assertIn(f"-R {FISH}", line)
                self.assertNotIn(THIS_REPO, line)
            self.assertTrue(any(" release view " in line for line in release_lines))
            self.assertTrue(any(" release create " in line for line in release_lines))
            self.assertTrue(any(" release upload " in line for line in release_lines))
            self.assertIn(f"api repos/{FISH}", recorded)
            self.assertIn("uploaded live-111-ais_2026-11-12.parquet", proc.stdout)
            self.assertIn("uploaded status.json", proc.stdout)
            self._assert_no_secrets_or_positions(proc)

    def test_failed_final_upload_fails(self) -> None:
        with self._tmpdir() as out:
            status = self._shard_dir(out)
            bindir, _log = self._fake_gh(out, upload_fail=True)
            proc = self._run(out, status, self._env(bindir))
            self.assertNotEqual(proc.returncode, 0)
            self._assert_no_secrets_or_positions(proc)

    def test_preflight_requires_token_and_private_repo(self) -> None:
        with self._tmpdir() as out:
            bindir, log = self._fake_gh(out)
            env = self._env(bindir, GH_TOKEN=None)
            proc = subprocess.run(
                ["bash", str(ROOT / "scripts" / "upload_live_shards.sh"), "--preflight"],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(log.exists())

            env = self._env(bindir)
            proc = subprocess.run(
                ["bash", str(ROOT / "scripts" / "upload_live_shards.sh"), "--preflight"],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            recorded = log.read_text()
            self.assertIn(f"-R {FISH} release view aisstream-live", recorded)
            self._assert_no_secrets_or_positions(proc)


class WorkflowContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = (ROOT / ".github" / "workflows" / "aisstream-collect.yml").read_text()
        self.upload = (ROOT / "scripts" / "upload_live_shards.sh").read_text()
        self.start = (ROOT / "scripts" / "start_background_uploader.sh").read_text()

    def test_permissions_and_secret_names(self) -> None:
        self.assertIn("permissions:\n  contents: read\n", self.workflow)
        self.assertNotIn("contents: write", self.workflow)
        self.assertIn("LIVE_REPO: mikelee1991-del/FishScraper", self.workflow)
        self.assertIn("secrets.FISHSCRAPER_RELEASE_WRITE_TOKEN", self.workflow)
        self.assertNotIn("secrets.GITHUB_TOKEN", self.workflow)
        self.assertIn("AISSTREAM_API_KEY", self.workflow)

    def test_token_only_on_upload_steps(self) -> None:
        collect_block = self.workflow.split("- name: Collect live AIS", 1)[1]
        collect_block = collect_block.split("- name: Upload live shards", 1)[0]
        self.assertNotIn("GH_TOKEN", collect_block)
        self.assertNotIn("FISHSCRAPER_RELEASE_WRITE_TOKEN", collect_block)
        self.assertIn("AISSTREAM_API_KEY", collect_block)
        for step in (
            "Preflight private live release",
            "Start background uploader",
            "Upload live shards",
            "Upload live shards to Release",
        ):
            self.assertIn(step, self.workflow)
        self.assertIn("continue-on-error: true", self.workflow)
        final = self.workflow.split("- name: Upload live shards to Release", 1)[1]
        self.assertNotIn("continue-on-error", final)
        self.assertIn("always()", final)
        self.assertIn("FISHSCRAPER_RELEASE_WRITE_TOKEN", final)

    def test_schedules_and_upload_cadence_unchanged(self) -> None:
        for cron in (
            'cron: "17 5 * * *"',
            'cron: "17 9 * * *"',
            'cron: "17 13 * * *"',
            'cron: "17 17 * * *"',
            'cron: "17 21 * * *"',
        ):
            self.assertIn(cron, self.workflow)
        self.assertIn("sleep 180", self.start)
        self.assertIn("live-<run-id>-", self.workflow)
        self.assertNotIn("upload-artifact", self.workflow)
        self.assertNotIn("actions/cache", self.workflow)
        self.assertNotIn("gh release delete", self.upload)
        self.assertNotIn("gh release delete", self.workflow)

    def test_upload_script_never_defaults_to_this_repo_or_builtin_token(self) -> None:
        self.assertIn('gh -R "$LIVE_REPO" "$@"', self.upload)
        self.assertIn("unset GITHUB_TOKEN", self.upload)
        self.assertNotIn("LIVE_REPO:-$GITHUB_REPOSITORY", self.upload)
        self.assertNotIn("GH_TOKEN:-$GITHUB_TOKEN", self.upload)
        self.assertNotIn("${GITHUB_TOKEN}", self.upload)


class PublicLogTests(unittest.TestCase):
    def test_skipped_mmsi_warning_omits_identifiers(self) -> None:
        fleet = collector.FleetFilter(
            accepted_names={},
            mmsi_to_report_boat={123: "Too Short", 366855060: "New Del Mar"},
            mmsi_allowlist={-1, 1_000_000_000},
        )
        from io import StringIO
        from unittest.mock import patch

        buf = StringIO()
        with patch("sys.stdout", buf):
            self.assertEqual(fleet.subscribe_mmsis(), ["366855060"])
        text = buf.getvalue()
        self.assertIn("skipping 3 MMSI(s) that are not 9 digits", text)
        self.assertNotIn("123", text)
        self.assertNotIn("-1", text)
        self.assertNotIn("1000000000", text)
        self.assertNotIn("366855060", text)

    def test_safe_error_summary_omits_payload_and_coordinates(self) -> None:
        err = RuntimeError(
            "wss://stream.aisstream.io/v0/stream APIKey=secret-key "
            "MMSI=367621160 latitude=33.75 longitude=-118.25"
        )
        summary = collector.safe_error_summary(err)
        self.assertEqual(summary, "RuntimeError")
        self.assertNotIn("secret-key", summary)
        self.assertNotIn("367621160", summary)
        self.assertNotIn("33.75", summary)
        rate = collector.safe_error_summary(RuntimeError("HTTP 429 too many"))
        self.assertIn("rate limit", rate)
        self.assertNotIn("429", rate)

    def test_status_json_drops_position_and_secret_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.json"
            payload = collector.write_status(
                path,
                status="ok",
                kept=2,
                latitude=33.75,
                longitude=-118.25,
                mmsi=367621160,
                api_key="secret-key",
                token=TOKEN,
            )
        for banned in ("latitude", "longitude", "mmsi", "api_key", "token"):
            self.assertNotIn(banned, payload)
        self.assertNotIn("secret-key", str(payload))
        self.assertNotIn(TOKEN, str(payload))
        self.assertNotIn("33.75", str(payload))
        self.assertNotIn("-118.25", str(payload))
        self.assertEqual(payload["kept"], 2)

    def test_collector_source_does_not_print_raw_provider_payloads(self) -> None:
        source = (ROOT / "scripts" / "collect_aisstream.py").read_text()
        self.assertNotIn('print("aisstream error:", msg', source)
        self.assertNotIn('print(f"  aisstream error: {msg}"', source)
        self.assertNotIn("websocket error: {exc}", source)
        self.assertNotIn('",".join(sub["FiltersShipMMSI"])', source)
        self.assertIn("safe_error_summary", source)

    def test_live_position_files_are_gitignored(self) -> None:
        gitignore = (ROOT / ".gitignore").read_text()
        self.assertIn("data/", gitignore)
        self.assertIn("docs/data/", gitignore)
        self.assertIn("*.parquet", gitignore)
        workflow = (ROOT / ".github" / "workflows" / "aisstream-collect.yml").read_text()
        self.assertNotRegex(workflow, r"(?m)^\s+git add\b")
        self.assertNotIn("upload-artifact", workflow)


if __name__ == "__main__":
    unittest.main()
