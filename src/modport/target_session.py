"""Shared target runtime support; launch and evidence stay in the game adapter."""

import json


GRADLE_LAUNCHER_ENV = 'MODPORT_GRADLE_LAUNCHER'
GRADLE_HOME_ENV = 'MODPORT_GRADLE_USER_HOME'
GRADLE_INIT_SCRIPTS_ENV = 'MODPORT_GRADLE_INIT_SCRIPTS'
GRADLE_PYTHON_ENV = 'MODPORT_GRADLE_PYTHON'
GRADLE_JDK_PATHS_ENV = 'MODPORT_GRADLE_JDK_PATHS'
ARTIFACT_INIT_SCRIPT_ENV = 'MODPORT_ARTIFACT_INIT_SCRIPT'
BUILD_ROOT_ENV = 'MODPORT_BUILD_ROOT'
PROJECT_CACHE_ROOT_ENV = 'MODPORT_PROJECT_CACHE_ROOT'
BUILD_CACHE_ENV = 'MODPORT_GRADLE_BUILD_CACHE'
WORLD_RESET_ENV = 'MODPORT_WORLD_RESET'
FORCE_RERUN_ENV = 'MODPORT_GRADLE_FORCE_RERUN'
READONLY_WORKSPACE_ENV = 'MODPORT_READONLY_WORKSPACE'
GRADLE_PROTOCOL_ENV = frozenset({
    GRADLE_LAUNCHER_ENV, GRADLE_HOME_ENV, GRADLE_INIT_SCRIPTS_ENV,
    GRADLE_PYTHON_ENV, GRADLE_JDK_PATHS_ENV, ARTIFACT_INIT_SCRIPT_ENV,
    BUILD_ROOT_ENV, PROJECT_CACHE_ROOT_ENV, BUILD_CACHE_ENV,
    WORLD_RESET_ENV, FORCE_RERUN_ENV, READONLY_WORKSPACE_ENV,
})


def reject_nested_gradle_override(environment):
    if any(isinstance(key, str) and key.upper() in GRADLE_PROTOCOL_ENV
           for key in (environment or {})):
        raise ValueError('nested Gradle cache and launch paths are host-owned')


def nested_gradle_environment(gradle_home, launcher, init_scripts=(), *, python_executable='python3',
                              build_root=None, project_cache_root=None, build_cache=None,
                              world_reset=False, force_rerun=False, readonly_workspace=False):
    """Publish sandbox paths, never a credentialed host Gradle home."""
    environment = {
        GRADLE_HOME_ENV: str(gradle_home),
        GRADLE_LAUNCHER_ENV: str(launcher),
        GRADLE_INIT_SCRIPTS_ENV: json.dumps(list(dict.fromkeys(map(str, init_scripts)))),
        GRADLE_PYTHON_ENV: str(python_executable),
        WORLD_RESET_ENV: 'true' if world_reset else 'false',
        FORCE_RERUN_ENV: 'true' if force_rerun else 'false',
        READONLY_WORKSPACE_ENV: 'true' if readonly_workspace else 'false',
    }
    for key, value in ((BUILD_ROOT_ENV, build_root),
                       (PROJECT_CACHE_ROOT_ENV, project_cache_root),
                       (BUILD_CACHE_ENV, build_cache)):
        if value is not None:
            environment[key] = str(value)
    return environment


def add_shared_jdk_arguments(arguments, paths):
    prefix = '-Dorg.gradle.java.installations.paths='
    supplied = [part for value in arguments if value.startswith(prefix)
                for part in value[len(prefix):].split(',') if part]
    retained = [value for value in arguments if not value.startswith(prefix)]
    merged = list(dict.fromkeys([*paths, *supplied]))
    return [prefix + ','.join(merged), *retained] if merged else retained


_GRADLE_LAUNCHER = r'''"""Launch only inside the host credential-free sandbox.

Usage: python MODPORT_GRADLE_LAUNCHER -- /workspace/gradlew [Gradle arguments]
Host cache and build grants survive gameplay invocations. Worlds are preserved
unless the host explicitly requests a reset.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import re
from urllib.parse import quote


def is_nested_session(arguments):
    prefixes = tuple('-Pmodport.' + key + '=' for key in
        ('sessionBuildDirectory', 'sessionDirectory', 'sessionMode', 'sessionPhase'))
    return any(value.startswith(prefixes) for value in arguments)


def nested_scope(arguments):
    """Stable child cache ownership, independent of invocation directories."""
    tasks = []
    metadata = {'sessionMode': 'default', 'sessionPhase': 'default'}
    takes_value = {'-p', '--project-dir', '-c', '--settings-file', '-b', '--build-file',
                   '-I', '--init-script', '--project-cache-dir', '-g', '--gradle-user-home',
                   '--console', '--warning-mode', '--max-workers', '--priority',
                   '--tests', '--args', '-x', '--exclude-task', '--include-build'}
    position = 0
    while position < len(arguments):
        value = arguments[position]
        for key in metadata:
            prefix = '-Pmodport.' + key + '='
            if value.startswith(prefix):
                component = value[len(prefix):]
                if component in ('.', '..') or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}', component):
                    raise ValueError('invalid nested Gradle session metadata: ' + key)
                metadata[key] = component
        if value in takes_value:
            position += 2
            continue
        if not value.startswith('-') and re.fullmatch(r':?[A-Za-z_][A-Za-z0-9_:-]*', value):
            tasks.append(value)
        position += 1
    task = ','.join(sorted(set(tasks))) or 'default'
    kind = 'nested' if is_nested_session(arguments) else 'outer'
    return Path(kind) / quote(task, safe='') / quote(metadata['sessionMode'], safe='') / quote(metadata['sessionPhase'], safe='')


def windows_jvm_options(value):
    """Parse native JVM arguments without executing a command shell."""
    if not value.strip():
        return []
    import ctypes
    count = ctypes.c_int()
    parse = ctypes.windll.shell32.CommandLineToArgvW
    parse.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    parse.restype = ctypes.POINTER(ctypes.c_wchar_p)
    free = ctypes.windll.kernel32.LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    # The first token uses special executable-name parsing. Prefix a fixed
    # token so every caller-supplied value follows normal native argv rules.
    parsed = parse('modport-java ' + value, ctypes.byref(count))
    if not parsed:
        raise ctypes.WinError()
    try:
        return [parsed[index] for index in range(1, count.value)]
    finally:
        free(parsed)


def command(arguments, environment):
    wrapper, *arguments = arguments
    home = environment['MODPORT_GRADLE_USER_HOME']
    shared_storage = bool(environment.get('MODPORT_BUILD_ROOT') or environment.get('MODPORT_GRADLE_BUILD_CACHE'))
    scope = nested_scope(arguments) if shared_storage else None
    nested_session = is_nested_session(arguments)
    readonly_ws = environment.get('MODPORT_READONLY_WORKSPACE', 'false').casefold() == 'true'
    # A nested author cannot accidentally select another download cache with
    # a wrapper flag while using this host cache protocol.
    retained = []
    additional_jdks = []
    position = 0
    while position < len(arguments):
        value = arguments[position]
        if shared_storage and value in ('--no-build-cache', '--build-cache', '--rerun-tasks'):
            position += 1
            continue
        if shared_storage and environment.get('MODPORT_PROJECT_CACHE_ROOT'):
            if value == '--project-cache-dir':
                position += 2
                continue
            if value.startswith('--project-cache-dir='):
                position += 1
                continue
        if environment.get('MODPORT_BUILD_ROOT') and value.startswith('-Pmodport.sessionBuildDirectory='):
            position += 1
            continue
        if value in ('--gradle-user-home', '-g'):
            position += 2
            continue
        if value.startswith(('--gradle-user-home=', '-Dgradle.user.home=', '-g')):
            position += 1
            continue
        if environment.get('MODPORT_GRADLE_JDK_PATHS') and value.startswith(
                '-Dorg.gradle.java.installations.paths='):
            additional_jdks.extend(value.split('=', 1)[1].split(','))
            position += 1
            continue
        retained.append(value)
        position += 1
    scripts = json.loads(environment.get('MODPORT_GRADLE_INIT_SCRIPTS', '[]'))
    artifact = environment.get('MODPORT_ARTIFACT_INIT_SCRIPT')
    if artifact:
        scripts.append(artifact)
    supplied = set()
    for index, value in enumerate(retained):
        if value in ('-I', '--init-script') and index + 1 < len(retained):
            supplied.add(retained[index + 1])
        elif value.startswith('--init-script='):
            supplied.add(value.split('=', 1)[1])
        elif value.startswith('-I'):
            supplied.add(value[2:])
    options = ['--gradle-user-home', home]
    if shared_storage:
        options.append('--build-cache')
        if environment.get('MODPORT_GRADLE_FORCE_RERUN', 'false').casefold() == 'true':
            options.append('--rerun-tasks')
    for key, option in (('MODPORT_PROJECT_CACHE_ROOT', '--project-cache-dir'),
                        ('MODPORT_BUILD_ROOT', '-Pmodport.sessionBuildDirectory=')):
        if key == 'MODPORT_BUILD_ROOT' and not (nested_session or readonly_ws):
            continue
        if shared_storage and environment.get(key):
            directory = Path(environment[key]) / scope
            directory.mkdir(parents=True, exist_ok=True)
            if option.endswith('='):
                options.append(option + str(directory))
            else:
                options.extend([option, str(directory)])
    if readonly_ws and not any(v.startswith('-Pmodport.sessionBuildDirectory=') for v in options):
        fallback_dir = Path(tempfile.gettempdir()) / 'modport-session-build' / (scope if scope is not None else 'readonly')
        fallback_dir.mkdir(parents=True, exist_ok=True)
        options.append('-Pmodport.sessionBuildDirectory=' + str(fallback_dir))
    if environment.get('MODPORT_GRADLE_JDK_PATHS'):
        options.append('-Dorg.gradle.java.installations.paths=' +
            ','.join(dict.fromkeys([*environment['MODPORT_GRADLE_JDK_PATHS'].split(','),
                                   *(path for path in additional_jdks if path)])))
    for script in dict.fromkeys(scripts):
        if script not in supplied:
            options.extend(['--init-script', script])
    if os.name == 'nt':
        java = Path(environment['JAVA_HOME']) / 'bin' / 'java.exe'
        jar = Path(wrapper).parent / 'gradle' / 'wrapper' / 'gradle-wrapper.jar'
        jvm_options = []
        for name in ('DEFAULT_JVM_OPTS', 'JAVA_OPTS', 'GRADLE_OPTS'):
            jvm_options.extend(windows_jvm_options(environment.get(name, '')))
        temp = environment.get('MODPORT_SANDBOX_TEMP')
        if temp:
            if not Path(temp).is_dir():
                raise RuntimeError('AppContainer temporary directory missing: ' + temp)
            environment.update(TEMP=temp, TMP=temp)
            jvm_options.append('-Djava.io.tmpdir=' + temp)
        prefix = [str(java), *jvm_options, '-classpath', str(jar),
                  'org.gradle.wrapper.GradleWrapperMain']
    else:
        prefix = ['bash', wrapper]
    return [*prefix, *options, *retained]


def main():
    arguments = sys.argv[1:]
    if arguments[:1] == ['--']:
        arguments = arguments[1:]
    if not arguments:
        raise ValueError('nested Gradle launcher requires the project wrapper path')
    environment = dict(os.environ)
    environment['GRADLE_USER_HOME'] = environment['MODPORT_GRADLE_USER_HOME']
    arguments = command(arguments, environment)
    if os.name != 'nt':
        os.execvpe(arguments[0], arguments, environment)
    # Explicit handles are required for the nested Windows process with close_fds.
    return subprocess.call(arguments, env=environment, stdin=subprocess.DEVNULL,
        stdout=sys.stdout, stderr=sys.stderr, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


if __name__ == '__main__':
    raise SystemExit(main())
'''


_SHARED_GAME_SESSION = r'''package modport.harness;

import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.LinkedHashSet;

/**
 * One live game session for a compatible ordered group of target cases.
 * A version-specific adapter schedules actions on the game thread and owns
 * explicitly requested reset isolation. State is preserved by default.
 * JUnit wrappers call requirePassed(id) on the same instance;
 * subsequent wrappers reuse individual receipts instead of launching Gradle.
 * This class does not assert that a game ran: the host verifies separate XML
 * results and live operation-level evidence written by EvidenceWriter.
 */
public final class SharedGameSession<S> {
    public interface Adapter<S> {
        S start() throws Exception;
        void resetBefore(S session, String testId) throws Exception;
        void resetAfter(S session, String testId) throws Exception;
        void close(S session) throws Exception;
    }

    public interface Action<S> {
        Observation execute(S session) throws Exception;
    }

    public interface EvidenceWriter {
        // Write the case's real runtime record and log witness. A diagnostic
        // or a successful reset is never a substitute for runtime observations.
        void write(String testId, Observation observation) throws Exception;
    }

    public static final class Observation {
        public final Map<String, Boolean> assertions;
        public final Map<String, Object> runtime;
        public Observation(Map<String, Boolean> assertions, Map<String, Object> runtime) {
            if (assertions == null || assertions.isEmpty() || runtime == null || runtime.isEmpty()) {
                throw new IllegalArgumentException("assertions and live runtime observations are required");
            }
            this.assertions = Collections.unmodifiableMap(new LinkedHashMap<>(assertions));
            this.runtime = Collections.unmodifiableMap(new LinkedHashMap<>(runtime));
        }
    }

    public static final class Case<S> {
        public final String testId;
        public final Set<String> assertionIds;
        public final Action<S> action;
        public final boolean resetState;
        public Case(String testId, List<String> assertionIds, Action<S> action) {
            this(testId, assertionIds, action, false);
        }
        public Case(String testId, List<String> assertionIds, Action<S> action, boolean resetState) {
            if (testId == null || !testId.matches("[A-Za-z0-9_.:-]+") || action == null
                    || assertionIds == null || assertionIds.isEmpty()
                    || assertionIds.stream().anyMatch(id -> id == null || !id.matches("[A-Za-z0-9_.:-]+"))
                    || new LinkedHashSet<>(assertionIds).size() != assertionIds.size()) {
                throw new IllegalArgumentException("case ID, unique assertion IDs and action are required");
            }
            this.testId = testId;
            this.assertionIds = Collections.unmodifiableSet(new LinkedHashSet<>(assertionIds));
            this.action = action;
            this.resetState = resetState;
        }
    }

    public static final class Receipt {
        public final String testId;
        public final boolean passed;
        public final Throwable failure;
        public final Observation observation;
        private Receipt(String testId, Throwable failure, Observation observation) {
            this.testId = testId;
            this.passed = failure == null;
            this.failure = failure;
            this.observation = observation;
        }
    }

    private final Adapter<S> adapter;
    private final EvidenceWriter writer;
    private final List<Case<S>> cases;
    private final boolean resetPerCase;
    private final Map<String, Receipt> receipts = new LinkedHashMap<>();
    private boolean executed;

    public SharedGameSession(Adapter<S> adapter, EvidenceWriter writer, List<Case<S>> cases) {
        this(adapter, writer, cases, Boolean.parseBoolean(System.getenv("MODPORT_WORLD_RESET")));
    }

    public SharedGameSession(Adapter<S> adapter, EvidenceWriter writer, List<Case<S>> cases,
                             boolean resetPerCase) {
        if (adapter == null || writer == null || cases == null || cases.isEmpty()) {
            throw new IllegalArgumentException("adapter, evidence writer and cases are required");
        }
        Set<String> ids = new LinkedHashSet<>();
        for (Case<S> test : cases) {
            if (test == null || !ids.add(test.testId)) {
                throw new IllegalArgumentException("cases must have distinct test IDs");
            }
        }
        this.adapter = adapter;
        this.writer = writer;
        this.cases = Collections.unmodifiableList(new ArrayList<>(cases));
        this.resetPerCase = resetPerCase;
    }

    /** Run once; absent cases and reset/start/close failures can never pass. */
    public synchronized Map<String, Receipt> run() {
        if (executed) return Collections.unmodifiableMap(new LinkedHashMap<>(receipts));
        // Set this before callbacks to reject reentrant wrapper execution.
        executed = true;
        S session = null;
        Throwable unavailable = null;
        try {
            session = adapter.start();
            if (session == null) throw new IllegalStateException("adapter started no live session");
        } catch (Exception | AssertionError error) {
            unavailable = error;
        }
        for (Case<S> test : cases) {
            if (unavailable != null) {
                receipts.put(test.testId, new Receipt(test.testId, unavailable, null));
                continue;
            }
            Observation observation = null;
            Throwable failure = null;
            boolean entered = false;
            try {
                entered = true;
                if (resetPerCase || test.resetState) adapter.resetBefore(session, test.testId);
                observation = test.action.execute(session);
                if (observation == null || !observation.assertions.keySet().equals(test.assertionIds)) {
                    throw new AssertionError("missing or unexpected assertion results: " + test.testId);
                }
                if (observation.assertions.values().stream().anyMatch(value -> !Boolean.TRUE.equals(value))) {
                    throw new AssertionError("required assertion failed: " + test.testId);
                }
            } catch (Exception | AssertionError error) {
                failure = error;
            } finally {
                if (entered && (resetPerCase || test.resetState)) {
                    try {
                        adapter.resetAfter(session, test.testId);
                    } catch (Exception | AssertionError error) {
                        if (failure == null) failure = error;
                        else failure.addSuppressed(error);
                        // Failed isolation makes the rest of this group unsafe.
                        unavailable = error;
                    }
                }
            }
            if (failure == null) {
                try {
                    writer.write(test.testId, observation);
                } catch (Exception | AssertionError error) {
                    failure = error;
                }
            }
            receipts.put(test.testId, new Receipt(test.testId, failure, observation));
        }
        if (session != null) {
            try {
                adapter.close(session);
            } catch (Exception | AssertionError error) {
                // A leaked live session is failed cleanup, never successful
                // batch completion. Existing case evidence remains intact.
                for (Case<S> test : cases) {
                    Receipt prior = receipts.get(test.testId);
                    Throwable failure = prior.failure;
                    if (failure == null) failure = error;
                    else if (failure != error) failure.addSuppressed(error);
                    receipts.put(test.testId, new Receipt(test.testId, failure, prior.observation));
                }
            }
        }
        return Collections.unmodifiableMap(new LinkedHashMap<>(receipts));
    }

    /** Each exact JUnit test method calls this for its own case receipt. */
    public synchronized Receipt requirePassed(String testId) {
        boolean declared = cases.stream().anyMatch(test -> test.testId.equals(testId));
        if (!declared) throw new AssertionError("undeclared required case: " + testId);
        Receipt receipt = run().get(testId);
        if (receipt == null) throw new AssertionError("required case did not execute: " + testId);
        if (!receipt.passed) throw new AssertionError("required case failed: " + testId, receipt.failure);
        return receipt;
    }
}
'''


def target_session_support_files():
    """Files published by the host and mounted as read-only sandbox support."""
    return {'modport/harness/SharedGameSession.java': _SHARED_GAME_SESSION,
            'gradle-launch.py': _GRADLE_LAUNCHER}


def harness_support_directory(root, operation=None):
    """Resolve the host's frozen bundle without rewriting predecessor files."""
    import json
    from pathlib import Path
    root = Path(root).absolute()
    refs = getattr(operation, 'artifact_refs', {}) if operation is not None else {}
    selected = {key: ref for key, ref in refs.items() if key.startswith('harness_support:')}
    if not selected and (root / 'run.json').is_file():
        header = root / 'run.json'
        if header.resolve() != header:
            raise ValueError('unsafe support Run header')
        refs = json.loads(header.read_text(encoding='utf-8')).get('initial_refs', {})
        selected = {key: ref for key, ref in refs.items() if key.startswith('harness_support:')}
    directories = set()
    for key, ref in selected.items():
        relative = Path(key.removeprefix('harness_support:'))
        path = Path(ref['path'])
        if (relative.is_absolute() or '..' in relative.parts or not relative.parts
                or path.is_absolute() or '..' in path.parts
                or path.parts[-len(relative.parts):] != relative.parts):
            raise ValueError('unsafe frozen harness support reference')
        directory = root.joinpath(*path.parts[:-len(relative.parts)])
        if not directory.is_relative_to(root / 'artifacts') or directory.resolve() != directory:
            raise ValueError('unsafe frozen harness support directory')
        directories.add(directory)
    if len(directories) > 1:
        raise ValueError('frozen harness support references select different bundles')
    return next(iter(directories)) if directories else root / 'artifacts/harness-support'
