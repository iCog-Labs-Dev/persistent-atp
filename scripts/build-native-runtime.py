#!/usr/bin/env python3
"""Cold-build the stable MORK FFI from checked sources and a reviewed Cargo lock."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from omegaclaw.deployment_manifest import load_manifest, sha256


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True, help="new directory; existing builds are never reused")
    parser.add_argument("--rust-alias", help="an installed alias with exactly the manifest's compiler identity")
    args = parser.parse_args(argv)
    root, destination = args.root.resolve(), args.destination.resolve()
    manifest = load_manifest(args.manifest, root=root)
    destination.mkdir(parents=True, exist_ok=False)
    report = {"format": "persistent-atp-native-build-v1", "passed": False,
        "manifest_sha256": sha256(args.manifest), "builder_sha256": sha256(__file__),
        "cold_target": True, "cargo_source_cache": "permitted; compiled target is new",
        "steps": [], "rustflags": manifest["native"]["rustflags"]}
    env = dict(os.environ)
    env.pop("CARGO_ENCODED_RUSTFLAGS", None)
    env["RUSTFLAGS"] = " ".join(manifest["native"]["rustflags"])
    env["CARGO_TARGET_DIR"] = str(destination / "target")

    def run(name, command, *, timeout=300, extra_env=None):
        print(json.dumps({"step": name, "state": "running"}), flush=True)
        started = time.monotonic()
        with (destination / (name + ".log")).open("w") as log:
            result = subprocess.run(command, cwd=root, env={**env, **(extra_env or {})},
                stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
        report["steps"].append({"step": name, "exit_code": result.returncode,
            "seconds": round(time.monotonic() - started, 2)})
        if result.returncode:
            diagnostic = (destination / (name + ".log")).read_text(errors="replace").splitlines()[-20:]
            raise RuntimeError(name + " failed:\n" + "\n".join(diagnostic))

    try:
        alias = args.rust_alias or manifest["native"]["rust_toolchain"]
        actual = subprocess.check_output(["rustc", "+" + alias, "--version"], text=True).strip()
        if actual != manifest["native"]["rustc_version"]:
            raise ValueError("installed Rust compiler differs from the runtime manifest")
        report["rustc_version"] = actual
        layout = {"mork": "MORK", "pathmap": "PathMap", "mork_ffi": "PeTTa/mork_ffi"}
        for name, relative in layout.items():
            source, checkout = manifest["sources"][name], destination / relative
            checkout.mkdir(parents=True)
            run(name + "-init", ["git", "init", "--quiet", str(checkout)])
            run(name + "-fetch", ["git", "-C", str(checkout), "fetch", "--depth=1", source["url"], source["revision"]])
            run(name + "-checkout", ["git", "-C", str(checkout), "checkout", "--quiet", "--detach", "FETCH_HEAD"])
            observed = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
            if observed != source["revision"]:
                raise ValueError("fetched native source revision differs from manifest")
        ffi = destination / layout["mork_ffi"]
        lock = root / manifest["native"]["cargo_lock"]["path"]
        (ffi / "Cargo.lock").write_bytes(lock.read_bytes())
        cargo = ["cargo", "+" + alias]
        run("cargo-build", [*cargo, "build", "--locked", "--release", "--manifest-path", str(ffi / "Cargo.toml")], timeout=1800)
        run("cargo-tests", [*cargo, "test", "--locked", "--manifest-path", str(ffi / "Cargo.toml")], timeout=1800)
        library = destination / "target/release/libmork_ffi.so"
        if not library.is_file():
            raise ValueError("native build did not produce the required shared library")
        run("native-python-tests", [sys.executable, str(root / "scripts/required-tests.py"),
            "--require", "mork/tests", "--require", "src/commit_gate/tests/test_gate_projection.py",
            "--report", str(destination / "native-coverage.json"), "--", "-q", "--tb=short",
            "mork/tests", "src/commit_gate/tests/test_gate_projection.py"],
            extra_env={"MORK_LIBRARY": str(library), "LD_PRELOAD": str(library),
                "PYTHON_DOTENV_DISABLED": "1", "PYTHONPATH": os.pathsep.join([
                    str(root / "src"), str(root), str(root / "packages/persistent-atp-client/src")])})
        report.update(passed=True, library=str(library), library_sha256=sha256(library))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        report["error"] = str(error)
    finally:
        (destination / "build-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, sort_keys=True), flush=True)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
