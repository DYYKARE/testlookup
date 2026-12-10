"""Run the ordinary Podman suite and the independently provisioned upgrade rehearsal."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from merge_upgrade import STAGES, merge, validate_manifest

HERE = Path(__file__).resolve().parent
VERDICTS = ("GO", "NO_GO", "CONDITIONAL_GO")


def run_tool(name, *args, env):
    return subprocess.run(
        [sys.executable, HERE / name, *args], env=env, cwd=HERE.parent
    ).returncode


def campaign(manifest, tier, out, repository):
    if out.exists():
        raise ValueError("Campaign output must be a fresh directory")
    ordinary_env = os.environ.copy()
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        ordinary_env.pop(key, None)
    common = [
        "--engine",
        "podman",
        "--manifest",
        manifest,
        "--tier",
        tier,
        "--out",
        out,
    ]
    if tier == "smoke":
        return run_tool("launch.py", *common, env=ordinary_env)

    with tempfile.TemporaryDirectory(prefix="testlookup-release-") as scratch:
        baseline = Path(scratch) / "verified-previous"
        rehearsal = Path(scratch) / "upgrade-rehearsal"
        operator_exit = run_tool(
            "upgrade_baseline.py",
            "--repository",
            repository,
            "--candidate",
            manifest,
            "--out",
            baseline,
            env=os.environ,
        )
        if operator_exit == 0:
            operator_exit = run_tool(
                "upgrade.py",
                "--target",
                "podman",
                "--repository",
                repository,
                "--candidate",
                manifest,
                "--previous",
                baseline / "release-manifest.json",
                "--baseline-provenance",
                baseline / "provenance.json",
                "--baseline-archive",
                baseline / "verified-images.zip",
                "--out",
                rehearsal,
                env=os.environ,
            )
            if operator_exit:
                proof_file = rehearsal / "upgrade-proof.json"
                try:
                    summary = json.loads(proof_file.read_bytes())
                    stages = [
                        s["name"] for s in summary["stages"] if s["name"] in STAGES
                    ]
                    stage = stages[-1] if stages else "preflight"
                    print(
                        f"Upgrade rehearsal stopped at {stage}. Verified cleanup: "
                        f"{summary.get('cleanup_verified') is True}.",
                        flush=True,
                    )
                except (OSError, ValueError, TypeError, KeyError):
                    print(
                        "Upgrade rehearsal did not produce a readable stage record.",
                        flush=True,
                    )
        suite_exit = run_tool("launch.py", *common, "--defer-upgrade", env=ordinary_env)
        return merge(
            out,
            rehearsal / "upgrade-results.json",
            manifest,
            baseline,
            "podman",
            suite_exit,
            operator_exit,
        )


def inspect_attempt(directory, candidate, manifest_hash, tier):
    try:
        report = json.loads((directory / "results.json").read_bytes())
    except FileNotFoundError:
        return None, "Campaign did not produce results.json."
    except (OSError, ValueError):
        return None, "Campaign report could not be read as JSON."
    if not isinstance(report, dict) or report.get("verdict") not in VERDICTS:
        return None, "Campaign report has an invalid verdict."

    verdict = report["verdict"]
    if (
        report.get("tier") != tier
        or report.get("target") != "ephemeral"
        or report.get("execution_backend") != "podman"
    ):
        return verdict, "Campaign target or tier differs from the request."
    if report.get("manifest_hash") != manifest_hash:
        return verdict, "Campaign report is bound to a different manifest."
    build = report.get("observed_build")
    if not isinstance(build, dict) or build.get("revision") != candidate["source_sha"]:
        return verdict, "Campaign did not verify the requested build revision."
    if report.get("images") != candidate["images"]:
        return verdict, "Campaign image identities differ from the manifest."
    cases = report.get("cases")
    if (
        not isinstance(cases, list)
        or not cases
        or any(
            not isinstance(case, dict)
            or not {"id", "priority", "status"} <= case.keys()
            for case in cases
        )
        or not isinstance(report.get("errors"), list)
    ):
        return verdict, "Campaign report lacks complete outcome fields."
    return verdict, None


def write_iterations(out, candidate, manifest_hash, tier, repeat, iterations):
    verdict = "IN_PROGRESS"
    if len(iterations) == repeat:
        verdict = (
            "GO" if all(row["status"] == "PASSED" for row in iterations) else "NO_GO"
        )
    result = {
        "schema_version": 1,
        "source_sha": candidate["source_sha"],
        "manifest_hash": manifest_hash,
        "tier": tier,
        "requested_iterations": repeat,
        "verdict": verdict,
        "iterations": iterations,
    }
    lines = [
        "# Repeated release verification",
        "",
        f"Candidate `{candidate['source_sha']}`",
        f"Manifest SHA-256 `{manifest_hash}`",
        f"Tier `{tier}`",
        f"**{verdict}** · {len(iterations)}/{repeat} campaigns recorded.",
        "",
        "| Campaign | Exit code | Release verdict | Status | Observation |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in iterations:
        exit_code = row["exit_code"] if row["exit_code"] is not None else "Unavailable"
        reported = row["verdict"] or "Unavailable"
        lines.append(
            f"| {row['run']} | {exit_code} | {reported} | {row['status']} | {row['reason']} |"
        )
    for filename, content in (
        ("summary.md", "\n".join(lines)),
        ("iterations.json", json.dumps(result, indent=2)),
    ):
        pending = out / (filename + ".tmp")
        pending.write_text(content + "\n", encoding="utf-8")
        pending.replace(out / filename)
    return verdict


def repeated_campaign(manifest, tier, out, repository, repeat):
    manifest_bytes = manifest.read_bytes()
    candidate = validate_manifest(json.loads(manifest_bytes))
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    out.mkdir(parents=True)
    iterations = []
    overall = write_iterations(out, candidate, manifest_hash, tier, repeat, iterations)
    with tempfile.TemporaryDirectory(prefix="testlookup-repeat-") as scratch:
        pinned_manifest = Path(scratch) / "release-manifest.json"
        pinned_manifest.write_bytes(manifest_bytes)
        for number in range(1, repeat + 1):
            directory = out / "iterations" / f"run-{number:02}"
            print(f"Starting release campaign {number}/{repeat}.", flush=True)
            process_error = None
            try:
                exit_code = campaign(pinned_manifest, tier, directory, repository)
            except subprocess.CalledProcessError as error:
                process_error = (
                    "Campaign subprocess stopped before returning a release decision."
                )
                exit_code = error.returncode
            except (OSError, subprocess.SubprocessError):
                process_error = "Campaign stopped before returning a release decision."
                exit_code = None
            except (json.JSONDecodeError, UnicodeError, KeyError, TypeError):
                # A malformed ordinary report can prevent the upgrade merge.
                _, process_error = inspect_attempt(
                    directory, candidate, manifest_hash, tier
                )
                if process_error is None:
                    raise
                exit_code = None
            verdict, evidence_error = inspect_attempt(
                directory, candidate, manifest_hash, tier
            )
            if process_error:
                status = "BLOCKED"
                reason = evidence_error or process_error
            elif evidence_error:
                status = "BLOCKED"
                reason = evidence_error
            elif exit_code != 0 or verdict != "GO":
                status = "FAILED"
                reason = "Campaign did not return a passing release decision."
            else:
                status = "PASSED"
                reason = "Campaign attested the requested build and manifest."
            iterations.append(
                {
                    "run": directory.name,
                    "exit_code": exit_code,
                    "verdict": verdict,
                    "status": status,
                    "reason": reason,
                }
            )
            overall = write_iterations(
                out, candidate, manifest_hash, tier, repeat, iterations
            )
    return 0 if overall == "GO" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument(
        "--tier", choices=("smoke", "regression", "full"), default="regression"
    )
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--repository", default="test-intelligence/testlookup")
    parser.add_argument("--repeat", type=int, choices=range(1, 4), default=1)
    args = parser.parse_args()
    inputs = (
        args.manifest.resolve(strict=True),
        args.tier,
        args.out.resolve(),
        args.repository,
    )
    if args.repeat == 1:
        return campaign(*inputs)
    return repeated_campaign(*inputs, args.repeat)


if __name__ == "__main__":
    raise SystemExit(main())
