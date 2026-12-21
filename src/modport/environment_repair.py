"""Evidence and finite host operations for a failed environment preparation."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path, PureWindowsPath
import re
from uuid import uuid4

from .atomic_resource import atomic_publish_file, read_bounded_bytes
from .producer_evidence import _redact_diagnostic
from .telemetry import _secrets, redact


class EnvironmentFailure(RuntimeError):
    """Only failures classified by the host are routed to environment repair."""


# First match wins. A nested cause takes precedence over a Gradle wrapper error.
_CAUSES = (
    ("sandbox_temp", r"java\.io\.tmpdir.*(?:doesn't exist|does not exist|invalid|not a directory|not writable)|AppContainer temporary directory missing"),
    ("sandbox", r"SandboxUnavailableError|CreateAppContainerProfile|AppContainer profile|bwrap:|sandbox (?:unavailable|cleanup|launch failed)|untrusted automatic init script"),
    ("permission", r"access(?: is)? denied|permission denied|AccessDeniedException|operation not permitted"),
    ("storage", r"no space left|disk (?:is )?full|out of disk space"),
    ("tls", r"SSLHandshakeException|PKIX path|certificate (?:verify|validation|has expired)"),
    ("network", r"UnknownHostException|ConnectException|ConnectError|ConnectTimeout|ReadTimeout|connection (?:reset|refused)|timed out|temporary failure in name resolution|(?:status code|HTTP) (?:429|5\d\d)"),
    ("jdk_missing", r"java_toolchain_unverified|cannot find a java installation|no matching (?:java )?toolchains?|no locally installed toolchains|toolchain download repositories|no java compiler|JAVA_HOME is set to an invalid"),
    ("jdk_incompatible", r"UnsupportedClassVersionError|unsupported class file major|requires (?:at least )?(?:JVM|Java) \d|requires (?:at least )?(?:JVM|Java) runtime|invalid source release|release version \d+ not supported|could not determine java version"),
    ("dependency", r"could not (?:resolve|download|find|GET |HEAD )|could not locate .*artifact|plugin .* was not found|no cached version"),
    ("configuration", r"configuration cache (?:failure|cannot|problem|error)|problems? (?:was|were) found storing the configuration cache|configuration-cache problems|parallel execution|unable to create native thread|worker daemon"),
    ("build_script", r"build file .* line:|a problem occurred evaluating|could not compile (?:build|settings) file|could not find method"),
)

ACTIONS = {
    "jdk_missing": ("private_jdk",),
    "jdk_incompatible": ("alternate_launcher", "private_jdk"),
    "network": ("offline_cache", "extend_http_timeout", "central_mirror"),
    "tls": ("offline_cache",),
    "dependency": ("refresh_dependencies", "central_mirror"),
    "configuration": ("conservative_gradle",),
}
REPAIR_ACTIONS = sorted({action for actions in ACTIONS.values() for action in actions})
GRADLE_OPTIONS = {
    "offline_cache": ("--offline",),
    "refresh_dependencies": ("--refresh-dependencies",),
    "extend_http_timeout": ("-Dorg.gradle.internal.http.connectionTimeout=60000",
                            "-Dorg.gradle.internal.http.socketTimeout=120000"),
    "conservative_gradle": ("--no-parallel", "--max-workers=1", "-Dorg.gradle.configuration-cache=false"),
}
# Only public Maven Central repositories are eligible. Do not redirect authenticated
# repositories or copy credentials to another origin.
CENTRAL_MIRROR_INIT = """
def centralMirror = { repo ->
    if (repo instanceof org.gradle.api.artifacts.repositories.MavenArtifactRepository &&
        repo.url.toString().replaceAll('/+$', '') == 'https://repo.maven.apache.org/maven2' &&
        repo.authentication.empty && repo.credentials.username == null && repo.credentials.password == null) {
        repo.setUrl('https://repo1.maven.org/maven2/')
    }
}
allprojects {
    repositories.all(centralMirror)
    buildscript.repositories.all(centralMirror)
}
"""


def classify(output: str) -> str:
    output = output[-262144:]
    for category, pattern in _CAUSES:
        if re.search(pattern, output, re.I):
            return category
    return "mdk_build" if output.strip() else "missing_output"


def public_excerpt(output: str) -> str:
    # Bound the input before further processing, but retain the actual Gradle cause.
    text = re.sub(r"\x1b\[[\d;]*m", "", output[-131072:])
    start = text.rfind("* What went wrong:")
    if start >= 0:
        text = text[start:].split("* Try:", 1)[0]
    elif "Caused by:" in text:
        text = text[text.rfind("Caused by:"):]
    else:
        text = text[-2400:]
    clean = _redact_diagnostic(redact(text, _secrets()), ".log").strip()
    return clean if len(clean) <= 2000 else clean[:1200] + "\n…\n" + clean[-780:]


def windows_daemon_failure(gradle_home: Path, version: str, workspace: Path, started_ns: int) -> str:
    """Recover only an unambiguous single-use build in this exact native workspace."""
    if not re.fullmatch(r"[0-9][0-9a-zA-Z.+-]{0,63}", version):
        return ""
    directory = gradle_home / "daemon" / version
    found = ""
    try:
        if not directory.is_dir() or directory.resolve() != directory.absolute():
            return ""
        for path in directory.glob("daemon-*.out.log"):
            if not re.fullmatch(r"daemon-\d+\.out\.log", path.name) or path.is_symlink():
                continue
            info = path.stat()
            if info.st_mtime_ns < started_ns or getattr(info, "st_birthtime_ns", started_ns) < started_ns:
                continue
            text = read_bounded_bytes(path, max_bytes=2 * 1024 * 1024).decode("utf-8", "replace")
            builds = set(re.findall(r"Build\{id=([0-9a-f-]+), currentDir=([^}\r\n]+)\}", text))
            if len(builds) != 1 or PureWindowsPath(next(iter(builds))[1]) != PureWindowsPath(workspace):
                continue
            if found or text.count("* What went wrong:") != 1:
                return ""
            found = public_excerpt(text)
    except (OSError, ValueError):
        return ""
    return found


@dataclass
class EnvironmentAttempt:
    root: Path
    actions: tuple[str, ...] = ()
    attempt_id: str = field(default_factory=lambda: uuid4().hex)
    versions: dict[str, str] = field(default_factory=dict)
    phase: str = "preparation"
    returncode: int | None = None
    output_source: str = "process"

    @property
    def log(self) -> Path:
        return self.root / "logs" / f"mdk-java-toolchain-{self.attempt_id}.log"

    def record(self, category: str, output: str = "") -> str:
        excerpt = public_excerpt(output)
        path = f"artifacts/diagnostics/environment-{self.attempt_id}.json"
        log = self.log if self.log.is_file() and not self.log.is_symlink() else None
        doc = dict(phase=self.phase, category=category, actions=self.actions, versions=self.versions,
                   output_source=self.output_source,
                   exit_code=self.returncode, excerpt=excerpt,
                   log=log.relative_to(self.root).as_posix() if log else None)
        atomic_publish_file(self.root / path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n", overwrite=False)
        if log:
            # Keep the compatibility path while preserving the per-attempt original.
            with log.open("rb") as stream:
                stream.seek(max(0, log.stat().st_size - 2 * 1024 * 1024))
                atomic_publish_file(log.with_name("mdk-java-toolchain.log"), stream.read().decode("utf-8", "replace"))
        versions = " ".join(f"{k}={v}" for k, v in self.versions.items())
        return (f"environment_{category}: {self.phase} exit={self.returncode} {versions} "
                f"evidence={path}\n{excerpt or 'No Gradle output captured'}")

    def failure(self, category: str, output: str) -> EnvironmentFailure:
        return EnvironmentFailure(self.record(category, output))
