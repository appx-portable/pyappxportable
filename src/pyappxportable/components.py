"""Install native-backed managed projections for package-local WinRT metadata."""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path, PureWindowsPath
from typing import List, Optional
from xml.etree import ElementTree

from pyappxportable.downloads import download_verified, release_sha256, release_url
from pyappxportable.errors import InstallError
from pyappxportable.manifest import local_name
from pyappxportable.pe import pe_info
from pyappxportable.runtime import replace_file

TOOLS_ASSET = "appx-portable-winrt-tools.zip"
INTEROP_ASSEMBLY = "AppxPortable.WinRT.Interop.dll"
# Built by the release against the whole Windows SDK; games reference them by name.
RUNTIME_ASSEMBLIES = ("System.Runtime.WindowsRuntime.dll", "Windows.dll")
# Releases since 2026-11-02 also ship the CLR-redirected XAML structs' facade.
XAML_FACADE = "System.Runtime.WindowsRuntime.UI.Xaml.dll"
PREBUILT = sorted(RUNTIME_ASSEMBLIES + (INTEROP_ASSEMBLY,))
PREBUILT_SETS = (PREBUILT, sorted(RUNTIME_ASSEMBLIES + (INTEROP_ASSEMBLY, XAML_FACADE)))
STAGED_RECORD = "staged.json"


class ComponentToolFailure(InstallError):
    """The projection tool rejected an input; reason is its last diagnostic line."""

    def __init__(self, output: str, code: int):
        super().__init__("Component projection failed: " + output[-6000:])
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        self.reason = lines[-1] if lines else f"exit {code}"


def project_each(metadata, output, project) -> set:
    """Project each component; skip, by name, one the tools cannot express."""
    skipped = set()
    for source in metadata:
        try:
            project(source)
        except ComponentToolFailure as error:
            (output / (source.stem + ".dll")).unlink(missing_ok=True)
            skipped.add(source.stem + ".dll")
            print(
                f"Warning: skipped the {source.stem} component projection; "
                f"the game fails only if it uses {source.stem}: {error.reason}"
            )
    return skipped


def package_path(root: Path, parts) -> Optional[Path]:
    """Resolve Windows package spelling on a case-sensitive host, without ambiguity."""
    path = root
    for part in parts:
        if not path.is_dir():
            return None
        matches = [
            entry
            for entry in path.iterdir()
            if entry.name.casefold() == part.casefold()
        ]
        if len(matches) > 1:
            raise InstallError(f"Component path is ambiguous: {path / part}")
        if not matches:
            return None
        path = matches[0]
        if root not in path.resolve().parents:
            raise InstallError(f"Component path escapes package: {path}")
    return path


def discover_components(game: Path) -> List[Path]:
    """Find native servers with matching WinMDs; never replace the server DLL."""
    root = game.resolve()
    try:
        manifest = ElementTree.parse(game / "AppxManifest.xml")
    except (OSError, ElementTree.ParseError) as error:
        raise InstallError(f"Cannot read component manifest: {error}") from error
    found = {}
    for server in manifest.iter():
        if local_name(server) != "InProcessServer":
            continue
        paths = [e.text or "" for e in server if local_name(e) == "Path"]
        if len(paths) != 1:
            raise InstallError("Component server must declare one Path.")
        relative = PureWindowsPath(paths[0])
        if (
            not relative.parts
            or relative.anchor
            or ".." in relative.parts
            or any(":" in part for part in relative.parts)
        ):
            raise InstallError(f"Component path escapes package: {paths[0]}")
        native = package_path(root, relative.parts)
        if native is None or not native.is_file():
            continue
        metadata = package_path(
            root, native.relative_to(root).with_suffix(".winmd").parts
        )
        if metadata is None or not metadata.is_file():
            continue
        if pe_info(native).managed:
            continue
        key = metadata.stem.casefold()
        if key in found and found[key] != metadata:
            raise InstallError(
                f"Component projection name is ambiguous: {metadata.stem}"
            )
        found[key] = metadata
    add_unlisted_components(root, found)
    return sorted(found.values())


def add_unlisted_components(root: Path, found: dict) -> None:
    """Interface-only components (Unity's BridgeInterface) declare no class.

    The manifest omits them; their metadata still sits beside the native DLL.
    """
    for metadata in root.iterdir():
        if metadata.suffix.casefold() != ".winmd" or not metadata.is_file():
            continue
        native = package_path(root, (metadata.stem + ".dll",))
        key = metadata.stem.casefold()
        if key in found or native is None or not native.is_file():
            continue
        if not pe_info(native).managed:
            found[key] = metadata


def dependency_order(metadata) -> list:
    """Components after the ones they reference, as (source, dependencies).

    A WinMD names each assembly it references in its string heap.
    """
    contents = {source: source.read_bytes() for source in metadata}
    depends = {
        source: [
            other
            for other in metadata
            if other != source and b"\0" + other.stem.encode() + b"\0" in data
        ]
        for source, data in contents.items()
    }
    ordered, visiting = [], set()

    def visit(source):
        if source in ordered:
            return
        if source in visiting:
            raise InstallError(f"Component references form a cycle: {source.stem}")
        visiting.add(source)
        for other in depends[source]:
            visit(other)
        visiting.discard(source)
        ordered.append(source)

    for source in sorted(metadata):
        visit(source)
    return [(source, depends[source]) for source in ordered]


def tool_archive(tag: Optional[str], build: Optional[Path]) -> bytes:
    """Read local tools or a SHA-256-verified asset from the chosen release."""
    if build is not None and (build / TOOLS_ASSET).is_file():
        return (build / TOOLS_ASSET).read_bytes()
    if not tag:
        raise InstallError(
            f"Build is missing component projection tools: {TOOLS_ASSET}."
        )
    sha256 = release_sha256(tag, TOOLS_ASSET)
    if sha256 is None:
        raise InstallError(
            f"Release {tag} has no component projection tools ({TOOLS_ASSET})."
        )
    return download_verified(release_url(tag, TOOLS_ASSET), sha256)


def unpack_tools(data: bytes, destination: Path) -> dict:
    """Validate the complete tool manifest before writing any source files."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            manifest = json.loads(archive.read("tools.json"))
            schema = manifest["schema"]
            interop_sources = manifest.get("interop", [])
            prebuilt = manifest.get("prebuilt", [])
            if schema >= 2 and not interop_sources:
                raise ValueError("tool manifest is missing its shared interop contract")
            if (schema == 3) != (sorted(prebuilt) in PREBUILT_SETS):
                raise ValueError(
                    "tool manifest prebuilt assemblies do not match its schema"
                )
            if schema == 1 and interop_sources:
                raise ValueError(
                    "legacy tool manifest cannot declare an interop contract"
                )
            names = (
                manifest["generator"]
                + manifest["runtime"]
                + interop_sources
                + prebuilt
                + ["LICENSE"]
            )
            if (  # pylint: disable=too-many-boolean-expressions
                schema not in (1, 2, 3)
                or len(names) != len(set(names))
                or not manifest["generator"]
                or not manifest["runtime"]
                or set(archive.namelist()) != set(names + ["tools.json"])
                or len(archive.namelist()) != len(names) + 1
            ):
                raise ValueError("unsupported or incomplete tool manifest")
            files = {}
            for name in names:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9.]*", name):
                    raise ValueError(f"unsafe source filename: {name}")
                files[name] = archive.read(name)
                if hashlib.sha256(files[name]).hexdigest() != manifest["sha256"][name]:
                    raise ValueError(f"digest mismatch: {name}")
            for name, content in files.items():
                (destination / name).write_bytes(content)
            return manifest
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
        raise InstallError(f"Invalid component projection tools: {error}") from error


def mono_directory(wine: Path) -> Path:
    """Detect the compiler, reference assemblies and Cecil belonging to this Wine."""
    engine = wine.resolve().parent.parent
    roots = [engine / "share/wine/mono", engine / "lib/wine/mono"]
    candidates = [
        path
        for root in roots
        for path in root.glob("*/lib/mono")
        if (path / "4.5/mcs.exe").is_file()
        and (path / "4.8-api/mscorlib.dll").is_file()
    ]
    if len(candidates) != 1:
        raise InstallError(
            f"Cannot identify one Wine Mono compiler and .NET 4.8 references for {wine}."
        )
    return candidates[0]


def component_commands(
    windows, work: Path, source: Path, manifest: dict, references=()
):
    """Generator and compiler arguments projecting one component.

    It projects against the shipped Windows.dll and the projections of the
    components it references.
    """
    generated = work / (source.stem + ".generated.cs")
    shipped = [windows(work / "Windows.dll")] + [windows(r) for r in references]
    generator = [
        windows(work / "generator.exe"),
        "--component",
        windows(source),
        windows(generated),
    ]
    for reference in shipped:
        generator += ["--reference", reference]
    compiler = (
        [
            "/target:library",
            "/define:APPX_PORTABLE_INTEROP",
            "/r:" + windows(work / INTEROP_ASSEMBLY),
        ]
        + ["/r:" + reference for reference in shipped]
        + [windows(work / name) for name in manifest["runtime"]]
        + [windows(generated)]
    )
    return generator, compiler


class Tools:  # pylint: disable=too-few-public-methods
    """The unpacked generator, compiled once per install with this Wine's Mono."""

    def __init__(self, wine, work, manifest):
        if wine is None:
            raise InstallError(
                "Install Wine Mono or set WINE before generating component projections."
            )
        self.wine, self.work = wine, work
        mono = mono_directory(wine)
        cecils = list((mono / "gac/Mono.Cecil").glob("0.11.*__*/Mono.Cecil.dll"))
        if len(cecils) != 1:
            raise InstallError(f"Cannot identify Mono.Cecil 0.11 in {mono}.")
        self.env = dict(os.environ, WINEDEBUG="-all", MVK_CONFIG_LOG_LEVEL="0")
        self.env.setdefault("WINEPREFIX", str(work / "wine-prefix"))
        for name in (
            "MONO_PATH",
            "MONO_ENV_OPTIONS",
            "WINE_MONO_AOT",
            "WINEDLLOVERRIDES",
        ):
            self.env.pop(name, None)
        self.compiler = [
            self.windows(mono / "4.5/mcs.exe"),
            "/nologo",
            "/noconfig",
            "/nostdlib+",
            "/warnaserror+",
            "/langversion:5",
            "/platform:x86",
        ] + [
            "/r:" + self.windows(mono / "4.8-api" / name)
            for name in (
                "mscorlib.dll",
                "System.dll",
                "System.Core.dll",
                "System.Xml.dll",
            )
        ]
        if not (work / "generator.exe").is_file():
            shutil.copyfile(cecils[0], work / "Mono.Cecil.dll")
            self.run(
                self.compiler
                + [
                    "/out:" + self.windows(work / "generator.exe"),
                    "/r:" + self.windows(work / "Mono.Cecil.dll"),
                ]
                + [self.windows(work / name) for name in manifest["generator"]]
            )

    def run(self, arguments):
        """Run a Wine command in work; its output, or ComponentToolFailure."""
        try:
            # A Wine service can inherit a stdout pipe past the tool's exit.
            # A file lets us wait for the tool itself and retain its diagnostics.
            with (
                tempfile.TemporaryFile(
                    mode="w+", encoding="utf-8", errors="replace"
                ) as log,
                tempfile.TemporaryFile(
                    mode="w+", encoding="utf-8", errors="replace"
                ) as diagnostics,
            ):
                result = subprocess.run(
                    [str(self.wine), *arguments],
                    cwd=self.work,
                    env=self.env,
                    stdout=log,
                    stderr=diagnostics,
                    timeout=180,
                    check=False,
                )
                log.seek(0)
                text = log.read()
                diagnostics.seek(0)
                errors = diagnostics.read()
        except (OSError, subprocess.TimeoutExpired) as error:
            raise InstallError(
                f"Component projection command failed: {error}"
            ) from error
        if result.returncode:
            raise ComponentToolFailure(text + errors, result.returncode)
        return text.strip()

    def windows(self, path):
        """The Wine path of a host path."""
        return self.run(["winepath", "-w", str(path)])

    def generator(self, *arguments):
        """Run the compiled generator."""
        return self.run([self.windows(self.work / "generator.exe"), *arguments])


def generate_projections(metadata, output, wine, work, manifest) -> set:
    """Compile the unpacked tooling in work, then project each component into output."""
    tools = Tools(wine, work, manifest)
    depends = dict(dependency_order(metadata))

    def project(source):
        references = [
            output / (other.stem + ".dll")
            for other in depends[source]
            if (output / (other.stem + ".dll")).is_file()
        ]
        generate, build = component_commands(
            tools.windows, work, source, manifest, references
        )
        tools.run(generate)
        tools.run(
            tools.compiler
            + ["/out:" + tools.windows(output / (source.stem + ".dll"))]
            + build
        )

    return project_each(list(depends), output, project)


def discover_managed_components(game: Path) -> List[Path]:
    """The .winmd of each C# component CLRHost.dll serves: its classes' namespace."""
    root = game.resolve()
    try:
        manifest = ElementTree.parse(game / "AppxManifest.xml")
    except (OSError, ElementTree.ParseError) as error:
        raise InstallError(f"Cannot read component manifest: {error}") from error
    found = {}
    for server in manifest.iter():
        if local_name(server) != "InProcessServer":
            continue
        paths = [e.text or "" for e in server if local_name(e) == "Path"]
        if (
            len(paths) != 1
            or PureWindowsPath(paths[0]).name.casefold() != "clrhost.dll"
        ):
            continue
        for activatable in server:
            if local_name(activatable) != "ActivatableClass":
                continue
            parts = activatable.get("ActivatableClassId", "").split(".")
            # Windows looks up the longest namespace with a .winmd beside the game.
            for length in range(len(parts) - 1, 0, -1):
                name = ".".join(parts[:length]) + ".winmd"
                if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9.]*", name):
                    break
                metadata = package_path(root, (name,))
                if metadata is not None and metadata.is_file():
                    found[metadata.stem.casefold()] = metadata
                    break
    return sorted(found.values())


def convert_managed_components(metadata, output, tools) -> set:
    """Convert each C# component into the assembly Mono loads; skip, by name, failures."""

    def convert(source):
        tools.generator(
            "--managed-winmd",
            tools.windows(source),
            tools.windows(output / (source.stem + ".dll")),
        )

    return project_each(metadata, output, convert)


def unity_engine(game: Path) -> Optional[Path]:
    """The package's managed UnityEngine.dll, if it ships one."""
    source = package_path(game.resolve(), ("UnityEngine.dll",))
    if source is None or not source.is_file() or not pe_info(source).managed:
        return None
    return source


def normalize_unity_type_map(source: Path, tools) -> Optional[tuple]:
    """A Mono copy of Unity 5's UnityEngine.dll type table, as (path, identity)."""
    target = tools.work / "unity-type-map" / "UnityEngine.dll"
    target.parent.mkdir(exist_ok=True)
    try:
        text = tools.generator(
            "--normalize-unity-type-map",
            tools.windows(source),
            tools.windows(target),
        )
    except ComponentToolFailure as error:
        print(
            "Warning: UnityEngine.dll keeps its WinRT type table; "
            f"the game may fail to start under Mono: {error.reason}"
        )
        return None
    identity = next(
        (
            line[len("NORMALIZED:") :].strip()
            for line in text.splitlines()
            if line.startswith("NORMALIZED:")
        ),
        None,
    )
    if not target.is_file() or not identity:
        return None
    return target, identity


def file_sha256(path: Path) -> str:
    """The lowercase SHA-256 of a file, as the host compares them."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def publish_runtime_override(source: Path, destination: Path, override) -> None:
    """Stage UnityEngine.dll's Mono copy and record it beside other overrides."""
    path, identity = override
    manifest = destination / "runtime-overrides.xml"
    try:
        document = (
            ElementTree.parse(manifest)
            if manifest.is_file()
            else ElementTree.ElementTree(ElementTree.Element("RuntimeOverrides"))
        )
    except ElementTree.ParseError as error:
        raise InstallError(f"Cannot read {manifest}: {error}") from error
    root = document.getroot()
    if root.tag != "RuntimeOverrides":
        raise InstallError(f"Invalid runtime override manifest: {manifest}")
    for entry in root.findall("Assembly"):
        if entry.get("Name") == "UnityEngine.dll":
            root.remove(entry)
    folder = destination / "runtime-overrides"
    folder.mkdir(exist_ok=True)
    replace_file(path, folder / "UnityEngine.dll")
    ElementTree.SubElement(
        root,
        "Assembly",
        Name="UnityEngine.dll",
        Identity=identity,
        SourceSha256=file_sha256(source),
        Sha256=file_sha256(folder / "UnityEngine.dll"),
    )
    staged = manifest.with_suffix(".xml.tmp")
    document.write(staged, encoding="utf-8", xml_declaration=True)
    os.replace(staged, manifest)


def staged_record(destination: Path) -> dict:
    """Digests of the runtime assemblies a previous install staged."""
    try:
        return json.loads((destination / STAGED_RECORD).read_text())
    except (OSError, ValueError):
        return {}


def runtime_assemblies(work: Path) -> tuple:
    """The prebuilt assemblies staged beside the game: those these tools ship."""
    return RUNTIME_ASSEMBLIES + (
        (XAML_FACADE,) if (work / XAML_FACADE).is_file() else ()
    )


def record_staged(destination: Path, work: Path) -> None:
    """Remember what this install staged, so a reinstall may replace it."""
    digests = {
        name: hashlib.sha256((work / name).read_bytes()).hexdigest()
        for name in runtime_assemblies(work)
    }
    (destination / STAGED_RECORD).write_text(json.dumps(digests, sort_keys=True))


def stageable(game: Path, name: str, data: bytes, record: dict) -> None:
    """Refuse to replace a package file the installer did not stage itself."""
    existing = package_path(game.resolve(), (name,))
    if existing is None or not existing.is_file():
        return
    current = existing.read_bytes()
    if current != data and hashlib.sha256(current).hexdigest() != record.get(name):
        raise InstallError(f"Prebuilt {name} conflicts with package file {existing}.")


def prepare_mono_copies(game: Path, staged: Path, toolchain, expected: set):
    """Convert C# components into staged and normalize Unity 5's type table.

    Adds the converted assemblies to expected; returns the UnityEngine.dll
    override as (source, (copy, identity)), or None.
    """
    managed = discover_managed_components(game)
    unity = unity_engine(game)
    if not managed and not unity:
        return None
    tools = Tools(*toolchain)
    names = {source.stem + ".dll" for source in managed}
    if names & expected:
        raise InstallError(
            "A C# component shares its name with a native component: "
            + ", ".join(sorted(names & expected))
        )
    expected |= names - convert_managed_components(managed, staged, tools)
    override = normalize_unity_type_map(unity, tools) if unity else None
    return (unity, override) if override else None


def install_managed_runtime(
    game: Path,
    wine: Optional[Path],
    tag: Optional[str] = None,
    build: Optional[Path] = None,
) -> None:
    """Stage the release's prebuilt WinRT assemblies, then project package components.

    Everything is generated before anything is published; package files stay untouched.
    """
    destination = game / "appx-projections"
    if destination.is_symlink():
        raise InstallError(
            f"Component projection directory must not be a symlink: {destination}"
        )
    with (
        tempfile.TemporaryDirectory(prefix="appx-component-tools-") as tools,
        tempfile.TemporaryDirectory(prefix="appx-projections-", dir=game) as temporary,
    ):
        work, staged = Path(tools), Path(temporary)
        manifest = unpack_tools(tool_archive(tag, build), work)
        if manifest["schema"] < 3:
            raise InstallError(
                "These projection tools are too old for managed games: they ship no "
                "prebuilt Windows.dll. Install with a newer appx-portable release."
            )
        for name in runtime_assemblies(work):
            stageable(
                game, name, (work / name).read_bytes(), staged_record(destination)
            )
        metadata = discover_components(game)
        skipped = (
            generate_projections(metadata, staged, wine, work, manifest)
            if metadata
            else set()
        )
        expected = {source.stem + ".dll" for source in metadata} - skipped
        override = prepare_mono_copies(game, staged, (wine, work, manifest), expected)
        if {p.name for p in staged.iterdir()} != expected:
            raise InstallError(
                "Component projection tool did not produce the expected assemblies."
            )
        destination.mkdir(exist_ok=True)
        for name in sorted(expected) + [INTEROP_ASSEMBLY]:
            replace_file(
                staged / name if name in expected else work / name, destination / name
            )
        if override:
            publish_runtime_override(override[0], destination, override[1])
        for name in runtime_assemblies(work):
            replace_file(work / name, game / name)
        record_staged(destination, work)
