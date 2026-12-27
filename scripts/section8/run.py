#!/usr/bin/env python3
"""Build and run the Polaris section 8 acceptance matrix on Linux or Windows."""

import argparse
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
from zipfile import ZipFile

FIXTURES = Path(__file__).resolve().with_name("fixtures")
REPO = FIXTURES.parents[2]
SNAPSHOT_SHA = "2324a44cdd2135a3a9a91b536b03e76f16a109f1239a838ac084f975e21e7d1d"
PROBES_SHA = "4c5724bde8609e7c86f015cf92e37106dc9eca9bc5262ed0a3be847f36ed1118"
DEPENDENCY_PINS = {
    "http": "9d71eee1f59ed1f21bfcdb20d56c5ada2ac03b1a",
    "compress": "7936199c42ebfc1ba60eff6b6c181a82defc2cb7",
    "tls": "2563f30157ccafd1cfe153c3caf99683253199e3",
}
SUCCESS = {
    "positive": "six permutations, middleware, nest, fallback, cross-packet conflict and empty routes",
    "protocol-positive": "field and protocol served",
    "fiber-positive": "polaris fiber served",
    "imports-positive": "imported handlers reached their own routes in all three calls",
}
CASES = (
    "positive", "missing-SpDb", "missing-SpClock", "duplicate-first",
    "duplicate-reverse", "protocol-positive", "protocol-missing-SpDb",
    "protocol-missing-SpClock", "field-missing-SpDb", "field-missing-SpClock",
    "fiber-positive", "fiber-capture", "imports-positive", "imports-duplicate",
)
RELEASE_GATES = ("d530-direct", "d530-generic", "d493-spawn", "d493-direct")
ERROR = re.compile(r"error: \[(E_[A-Z0-9_]+)\]")
NOTE = re.compile(r"static element declared here --> .*[/\\]([^/\\]+\.nv):(\d+):\d+")


def verified(path, sha):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError(f"Unexpected SHA-256 for {path}")
    return data


def apply_overlay(package, patch):
    # Prevent Git from finding a parent checkout when --out is inside a repo.
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(package.parent))
    subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"], cwd=package,
        env=env, input=patch, check=True,
    )


def prepare_package(args, package):
    if args.snapshot:
        with ZipFile(io.BytesIO(verified(args.snapshot, SNAPSHOT_SHA))) as snapshot:
            for name in snapshot.namelist():
                if name.startswith(("migrated-deps/", "src/")) or name in {
                    "nova.toml", "nova.lock.toml", "nova.override.toml"
                }:
                    snapshot.extract(name, package)
            if args.probe_archive:
                with tarfile.open(fileobj=io.BytesIO(verified(args.probe_archive, PROBES_SHA))) as probes:
                    patch = probes.extractfile("polaris-generic-new/generic-new.diff").read()
                apply_overlay(package, patch)
                route_source = snapshot.read("imports/zz_d528_routes.nv").decode("utf-8")
                start = route_source.index("fn add_marker")
                end = route_source.index("export fn routes", start)
                route_source = route_source[:start] + route_source[end:]
                route_source = route_source.replace("import http.{Method}", "export import http.{Method}")
                route_source = "\n".join(
                    line for line in route_source.splitlines()
                    if "ro marker Middleware" not in line and "router.use(marker)" not in line
                )
                (package / "src/zz_section8_preview.nv").write_text(
                    route_source.replace(".with_effects()", ".new()").replace("StaticHttp", "Http") + "\n",
                    encoding="utf-8",
                )
                return "snapshot preview and generic-new probe patch"

    revision = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{args.polaris_ref}^{{commit}}"],
        cwd=REPO, text=True,
    ).strip()
    tracked = subprocess.check_output(
        ["git", "archive", "--format=zip", revision, "src", "nova.toml", "nova.lock.toml"],
        cwd=REPO,
    )
    if (package / "src").is_dir():
        shutil.rmtree(package / "src")
    with ZipFile(io.BytesIO(tracked)) as source:
        source.extractall(package)
    for commit in args.overlay_commit:
        patch = subprocess.check_output(
            ["git", "show", "--format=", "--binary", commit, "--", "src"], cwd=REPO
        )
        if not patch:
            raise ValueError(f"No source patch in {commit}")
        apply_overlay(package, patch)
    return revision


def stage_dependency_archives(archives, package):
    overrides = ["[replace]"]
    for name, revision in DEPENDENCY_PINS.items():
        path = archives / f"{name}.zip"
        # Only use archives produced from the trusted dependency checkouts.
        # Git's ZIP comment identifies the commit; it is not a content hash.
        with ZipFile(path) as source:
            if source.comment != revision.encode("ascii"):
                raise ValueError(f"{path} must be a git archive of {revision}")
            source.extractall(package / "migrated-deps" / name)
        overrides.append(f'{name} = {{ path = "migrated-deps/{name}" }}')
    (package / "nova.override.toml").write_text(
        "\n".join(overrides) + "\n", encoding="utf-8"
    )


def prepare_application(root, package):
    app = root / "app"
    (app / "src").mkdir(parents=True)
    shutil.copyfile(FIXTURES / "nova.toml", app / "nova.toml")
    overrides = (package / "nova.override.toml").read_text(encoding="utf-8")
    overrides = overrides.replace('"migrated-deps/', '"../polaris/migrated-deps/')
    (app / "nova.override.toml").write_text(
        overrides + '\npolaris = { path = "../polaris" }\n', encoding="utf-8"
    )
    return app


def stage_fixture(app, probe, official_lock):
    module = app / "src/app"
    module.mkdir()
    if probe.startswith("imports-"):
        imported = FIXTURES / "imports"
        for name in ("main.nv", "users.nv"):
            shutil.copyfile(imported / name, module / name)
        admin = "admins-conflict.nv" if probe == "imports-duplicate" else "admins.nv"
        shutil.copyfile(imported / admin, module / "admins.nv")
    else:
        shutil.copyfile(FIXTURES / f"{probe}.nv", module / "main.nv")
    if official_lock:
        for path in module.glob("*.nv"):
            source = path.read_text(encoding="utf-8").replace("section8.app.", "polaris.app.")
            path.write_text(source, encoding="utf-8")
    return module


def run_command(command, directory, env, evidence, phase, timeout):
    with (evidence / f"{phase}.stdout").open("wb") as out:
        with (evidence / f"{phase}.stderr").open("wb") as err:
            return subprocess.run(
                command, cwd=directory, env=env, stdout=out, stderr=err, timeout=timeout
            ).returncode


def check_rejection(probe, diagnostics, module):
    codes = ERROR.findall(diagnostics)
    if probe.startswith("d530-"):
        code = "E_UNDECLARED_TRANSITIVE_EFFECT"
        effects = re.findall(
            rf"\[{code}\] call to `serve_once` requires effect `([^`]+)`",
            diagnostics,
        )
        if codes != [code, code] or sorted(effects) != ["SpClock", "SpDb"]:
            raise ValueError(f"Expected both missing effects at serve_once, got {codes} with {effects}")
        return len(effects)
    if "-missing-" in probe or probe.startswith("missing-"):
        effect = probe.rsplit("-", 1)[1]
        count = 6 if probe.startswith("missing-") else 1
        code = "E_UNDECLARED_TRANSITIVE_EFFECT"
        detail = rf"\[{code}\].*requires effect `{effect}`"
    elif probe.startswith("d493-"):
        count, code = 1, "E_FIBER_UNSAFE_CALL"
        detail = rf"\[{code}\].*Exclusive.*D493"
    elif probe == "fiber-capture":
        count, code = 1, "E_FIBER_UNSAFE_CALL"
        detail = rf"\[{code}\].*Exclusive"
    else:
        count = 3 if probe == "imports-duplicate" else 1
        code = "E_PACK_KEY_DUPLICATE"
        detail = rf"\[{code}\].*positions 1 and 2"

    if codes != [code] * count or len(re.findall(detail, diagnostics)) != count:
        raise ValueError(f"Expected {count} matching {code} errors, got {codes}")

    if code == "E_PACK_KEY_DUPLICATE":
        files = ("users.nv", "admins.nv") if count == 3 else ("main.nv",)
        # Oracle points at the function declaration.
        declarations = set()
        for file in files:
            lines = (module / file).read_text(encoding="utf-8").splitlines()
            for index, line in enumerate(lines, start=1):
                if re.match(r"(?:export )?fn (?:handler|sp_health|sp_duplicate)\(", line):
                    declarations.add((file, index))
        blocks = re.split(r"\[E_PACK_KEY_DUPLICATE\]", diagnostics)[1:]
        for block in blocks:
            notes = [(file, int(line)) for file, line in NOTE.findall(block)]
            if (block.count("first position supplied here") != 1
                    or len(notes) != 2 or set(notes) != declarations):
                raise ValueError(f"Expected both handler declarations, got {notes}")
    return count


def run_case(args, env, app, mode, probe, evidence):
    evidence.mkdir()
    temp = evidence / "tmp"
    temp.mkdir()
    case_env = dict(env, TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    module = stage_fixture(app, probe, args.official_lock)
    try:
        exe = evidence / ("probe.exe" if os.name == "nt" else "probe")
        command = [
            str(args.nova), "build", str(module / "main.nv"), "--strict-effects",
            "--mode", mode, "--toolchain", args.toolchain, "--keep-artifacts", "-o", str(exe),
        ]
        status = run_command(command, args.nova_root, case_env, evidence, "build", 600)
        generated = len(list(evidence.rglob("*.c")))
        if probe in SUCCESS:
            if status != 0 or generated == 0 or not exe.is_file():
                raise ValueError(f"Expected C generation and a linked binary, got exit={status} C_files={generated}")
            status = run_command([str(exe)], app, case_env, evidence, "run", 30)
            output = (evidence / "run.stdout").read_text(encoding="utf-8").strip()
            if status != 0 or output != SUCCESS[probe]:
                raise ValueError(f"Unexpected runtime result exit={status} stdout={output!r}")
            return f"PASS build=0 run=0 C_files={generated}"

        if status != 1 or generated != 0 or exe.exists():
            raise ValueError(f"Expected rejection before C generation, got exit={status} C_files={generated}")
        diagnostics = "\n".join(
            (evidence / f"build.{stream}").read_text(encoding="utf-8", errors="replace")
            for stream in ("stderr", "stdout")
        )
        count = check_rejection(probe, diagnostics, module)
        return f"PASS build=1 diagnostics={count} C_files=0"
    finally:
        shutil.rmtree(module)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Use a short, new output path on Windows, such as C:/p8. The Nova root "
               "must provide the stdlib, runtime sources and initialized libuv. "
               "The summary and per-case build and runtime logs are written under --out.",
    )
    for name in ("nova", "nova-root", "out"):
        parser.add_argument(f"--{name}", type=lambda path: Path(path).resolve(), required=True)
    deps = parser.add_mutually_exclusive_group(required=True)
    deps.add_argument("--snapshot", type=Path, help="Section 8 ZIP with migrated dependencies")
    deps.add_argument("--dependency-archives", type=Path, help="Directory with http.zip, compress.zip and tls.zip from the trusted pinned Git checkouts")
    deps.add_argument("--official-lock", action="store_true", help="Use the Polaris commit’s tracked manifest and lock directly")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--polaris-ref", help="Polaris commit with the public routes API")
    source.add_argument("--probe-archive", type=Path, help="Early preview overlay from generic-new-results")
    parser.add_argument("--overlay-commit", action="append", default=[], help="Apply a source commit to the temporary Polaris package using snapshot or Git archive dependencies")
    parser.add_argument(
        "--release-gates", action="store_true",
        help="Run the separate release-blocking D530 and D493 gates",
    )
    parser.add_argument("--case", action="append", choices=CASES + RELEASE_GATES)
    parser.add_argument("--mode", action="append", choices=("dev", "release"))
    parser.add_argument("--toolchain", choices=("auto", "clang", "msvc", "gcc"), default="auto")
    args = parser.parse_args()
    if not args.snapshot and not args.polaris_ref:
        parser.error("--official-lock and --dependency-archives require --polaris-ref")
    if args.overlay_commit and (args.official_lock or not args.polaris_ref):
        parser.error("--overlay-commit requires --polaris-ref with --snapshot or --dependency-archives")
    lane = RELEASE_GATES if args.release_gates else CASES
    if args.case and any(probe not in lane for probe in args.case):
        parser.error("--case must belong to the selected lane")
    args.out.mkdir(parents=True, exist_ok=False)
    env = dict(os.environ, NO_COLOR="1")
    failures = 0

    with tempfile.TemporaryDirectory(prefix="p8-", dir=args.out) as path:
        root = Path(path)
        package = root / "polaris"
        revision = prepare_package(args, package)
        if args.dependency_archives:
            stage_dependency_archives(args.dependency_archives, package)
        app = package if args.official_lock else prepare_application(root, package)
        lock = package / "nova.lock.toml"
        original_lock = lock.read_bytes()
        version = subprocess.check_output([str(args.nova), "--version"], cwd=args.nova_root, text=True).strip()
        with (args.out / "counts.log").open("w", encoding="utf-8") as summary:
            dependency_source = "tracked lock" if args.official_lock else "snapshot overrides"
            if args.dependency_archives:
                dependency_source = "git archive overrides (" + ", ".join(
                    f"{name}={revision}" for name, revision in DEPENDENCY_PINS.items()
                ) + ")"
            binary_sha = hashlib.sha256(args.nova.read_bytes()).hexdigest()
            for info in (
                "Lane: release-blocking D530/D493" if args.release_gates else "Lane: preliminary section 8",
                f"Polaris: {revision}", f"Dependencies: {dependency_source}",
                f"Oracle: {args.nova} ({version})", f"Oracle SHA-256: {binary_sha}",
                f"Toolchain: {args.toolchain}",
                f"Polaris overlay commits: {args.overlay_commit}",
            ):
                print(info, file=summary, flush=True)
            for mode in args.mode or ("dev", "release"):
                for probe in args.case or lane:
                    evidence = args.out / f"{mode}-{probe}"
                    try:
                        result = run_case(args, env, app, mode, probe, evidence)
                    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                        failures += 1
                        result = f"FAIL {exc} ({evidence})"
                    line = f"{mode} {probe} {result}"
                    print(line, flush=True)
                    print(line, file=summary, flush=True)
            if lock.read_bytes() != original_lock:
                failures += 1
                print("FAIL Oracle changed the tracked lock in the staged package", file=summary)
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
