"""Loader, Minecraft era, Gradle wrapper, and Java toolchain matrix helpers for ModPort 2.0.0."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re


SUPPORTED_SOURCE_LOADERS = frozenset({"forge", "neoforge", "fabric", "quilt"})
SUPPORTED_TARGET_LOADERS = frozenset({"neoforge", "fabric", "forge"})
SUPPORTED_JAVA_MAJORS = frozenset({"8", "11", "16", "17", "21", "25"})

_PROP_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*=\s*(.*?)\s*$")
_PLACEHOLDER_RE = re.compile(r"\$\{(?:project\.)?([A-Za-z0-9_.-]+)\}")
_JAVA_LANG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"JavaLanguageVersion\s*\.\s*of\s*\(\s*([^)]+?)\s*\)"),
    re.compile(r"jvmToolchain\s*\(\s*([^)]+?)\s*\)"),
    re.compile(r"options\.release(?:\.set)?\s*(?:=|\()\s*([^)\r\n]+)"),
    re.compile(r"(?:sourceCompatibility|targetCompatibility)\s*=\s*([^\r\n;]+)"),
    re.compile(r"JavaVersion\.VERSION_([0-9_]+)"),
    re.compile(r"JvmTarget\.JVM_([0-9_]+)"),
)


def normalize_loader(loader: str | None, *, default: str = "neoforge") -> str:
    """Normalize a loader identifier without dropping unknown non-empty values."""
    text = str(loader or "").strip().lower()
    return text or default


def parse_mc_version_tuple(mc: str | None) -> tuple[int, ...]:
    """Extract up to three leading numeric version components from a Minecraft version."""
    if not isinstance(mc, str) or not mc.strip():
        return ()
    return tuple(int(part) for part in re.findall(r"\d+", mc.strip())[:3])


def normalize_java_major(raw: str | int | None) -> str | None:
    """Normalize declarations such as '1.8', 'VERSION_1_8', 'JVM_21', or 25 to major string."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().strip("'\"")
    if not text:
        return None
    for prefix in ("JavaVersion.VERSION_", "VERSION_", "JvmTarget.JVM_", "JVM_"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    text = text.replace("_", ".")
    if text.startswith("1."):
        tail = text[2:].split(".", 1)[0]
        if tail.isdigit() and int(tail) >= 8:
            return str(int(tail))
    head = text.split(".", 1)[0]
    if head.isdigit() and int(head) >= 8:
        return str(int(head))
    return None


def is_mc_26_or_modern_identifier_era(mc: str | None) -> bool:
    """Return True when target MC uses the 26.x+ / late-1.21.6+ Identifier & GuiGraphicsExtractor APIs."""
    if not isinstance(mc, str) or not mc.strip():
        return True
    nums = parse_mc_version_tuple(mc)
    if not nums:
        return False
    if nums[0] >= 25:
        return True
    if nums[0] == 1 and len(nums) >= 2:
        if nums[1] >= 22:
            return True
        if nums[1] == 21 and len(nums) >= 3 and nums[2] >= 6:
            return True
    return False


def neoforge_uses_neoforge_mods_toml(mc: str | None) -> bool:
    """Return True when NeoForge for target MC uses META-INF/neoforge.mods.toml (NeoForge 20.5+ / MC 1.20.5+)."""
    if not isinstance(mc, str) or not mc.strip():
        return True
    nums = parse_mc_version_tuple(mc)
    if not nums:
        return True
    if nums[0] >= 25 or nums[0] > 1:
        return True
    if nums[0] == 1 and len(nums) >= 2:
        if nums[1] >= 21:
            return True
        if nums[1] == 20 and len(nums) >= 3 and nums[2] >= 5:
            return True
    return False


def infer_java_for_minecraft(mc: str | None) -> str:
    """Return the standard target Java major version for a Minecraft release."""
    nums = parse_mc_version_tuple(mc)
    if not nums or nums[0] >= 25:
        return "25"
    major = nums[0]
    minor = nums[1] if len(nums) >= 2 else 0
    patch = nums[2] if len(nums) >= 3 else 0
    if major > 1 or (major == 1 and (minor >= 21 or (minor == 20 and patch >= 5))):
        return "21"
    if major == 1 and minor >= 18:
        return "17"
    if major == 1 and minor == 17:
        return "16"
    return "8"


def infer_gradle_for_target(java_major: str | int, target_loader: str = "neoforge") -> str:
    """Select a Gradle distribution version compatible with the target Java and loader."""
    norm = int(normalize_java_major(java_major) or "21")
    loader = normalize_loader(target_loader)
    if norm >= 25:
        return "9.2.1"
    if norm >= 21:
        return "8.10.2"
    if norm >= 17:
        return "8.8"
    return "7.6.4" if loader == "forge" else "8.8"


def gradle_supports_bootstrap_java(gradle_version: str | None, java_major: int) -> bool:
    """Return True when the given JVM major can bootstrap the specified Gradle wrapper version."""
    nums = parse_mc_version_tuple(gradle_version)
    if not nums:
        return 17 <= java_major <= 25
    # Gradle compatibility matrix, "Support for running Gradle" column.
    minimum = {
        8: (2, 0), 9: (4, 3), 10: (4, 7), 11: (5, 0), 12: (5, 4),
        13: (6, 0), 14: (6, 3), 15: (6, 7), 16: (7, 0), 17: (7, 3),
        18: (7, 5), 19: (7, 6), 20: (8, 3), 21: (8, 5), 22: (8, 8),
        23: (8, 10), 24: (8, 14), 25: (9, 1), 26: (9, 4), 27: (9, 8),
    }
    version = (nums[0], nums[1] if len(nums) > 1 else 0)
    return (java_major in minimum and version >= minimum[java_major]
            and (version < (9, 0) or java_major >= 17))


def load_project_properties(project_root: Path) -> dict[str, str]:
    """Read key=value declarations from root and immediate subproject gradle.properties files."""
    props: dict[str, str] = {}
    candidates = [project_root / "gradle.properties"]
    if project_root.is_dir():
        for child in sorted(project_root.iterdir()):
            if child.is_dir() and not child.is_symlink() and not child.name.startswith("."):
                candidates.append(child / "gradle.properties")
    for cand in candidates:
        if not cand.is_file() or cand.is_symlink():
            continue
        for line in cand.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "!")):
                continue
            match = _PROP_RE.match(stripped)
            if match and match.group(1) not in props:
                props[match.group(1)] = match.group(2)
    return props


def _resolve_java_expr(expr: str, props: Mapping[str, str]) -> str | None:
    direct = normalize_java_major(expr)
    if direct is not None:
        return direct
    expanded = _PLACEHOLDER_RE.sub(lambda m: props.get(m.group(1), m.group(0)), expr)
    if expanded != expr:
        resolved = normalize_java_major(expanded)
        if resolved is not None:
            return resolved
    prop_call = re.search(r"findProperty\s*\(\s*['\"]([A-Za-z0-9_.-]+)['\"]\s*\)", expr)
    if prop_call and prop_call.group(1) in props:
        return normalize_java_major(props[prop_call.group(1)])
    prop_attr = re.search(r"(?:project\.)?([A-Za-z_][A-Za-z0-9_.-]*)\s*(?:\.\s*toInteger\(\))?$", expr.strip())
    if prop_attr and prop_attr.group(1) in props:
        return normalize_java_major(props[prop_attr.group(1)])
    return None


def extract_declared_java_version(project_root: Path, props: Mapping[str, str] | None = None) -> str | None:
    """Resolve the declared Java major version from build.gradle(.kts) and gradle.properties."""
    merged_props = dict(load_project_properties(project_root))
    if props:
        merged_props.update({str(k): str(v) for k, v in props.items()})

    build_files: list[Path] = []
    for name in ("build.gradle", "build.gradle.kts"):
        p = project_root / name
        if p.is_file() and not p.is_symlink():
            build_files.append(p)
    if project_root.is_dir():
        for child in sorted(project_root.iterdir()):
            if child.is_dir() and not child.is_symlink() and not child.name.startswith(".") and child.name not in {"build", "run", "runs", "gradle"}:
                for name in ("build.gradle", "build.gradle.kts"):
                    p = child / name
                    if p.is_file() and not p.is_symlink():
                        build_files.append(p)

    for bpath in build_files:
        text = bpath.read_text(encoding="utf-8", errors="replace")
        for pat in _JAVA_LANG_PATTERNS:
            for match in pat.finditer(text):
                resolved = _resolve_java_expr(match.group(1), merged_props)
                if resolved is not None:
                    return resolved

    for key in ("java_version", "javaVersion", "java", "jdk_version"):
        if key in merged_props:
            resolved = normalize_java_major(merged_props[key])
            if resolved is not None:
                return resolved
    return None


def _fabric_loom_plugin_version(mc: str, java_major: str) -> str:
    if int(normalize_java_major(java_major) or "21") >= 25 or is_mc_26_or_modern_identifier_era(mc):
        return "1.10-SNAPSHOT"
    nums = parse_mc_version_tuple(mc)
    if nums[:2] >= (1, 20):
        return "1.9-SNAPSHOT"
    return "1.6-SNAPSHOT"


def synthesize_target_mdk_skeleton(
    *,
    target_loader: str,
    minecraft_version: str,
    loader_version: str,
    java_version: str,
    gradle_version: str,
    mappings_version: str | None = None,
) -> dict[str, str]:
    """Build deterministic Gradle + descriptor skeleton files for Fabric, Forge, or NeoForge targets."""
    del mappings_version
    loader = normalize_loader(target_loader)
    java_ver = normalize_java_major(java_version) or infer_java_for_minecraft(minecraft_version)
    dist_url = f"https\\://services.gradle.org/distributions/gradle-{gradle_version}-bin.zip"
    wrapper_props = (
        "distributionBase=GRADLE_USER_HOME\n"
        "distributionPath=wrapper/dists\n"
        f"distributionUrl={dist_url}\n"
        "networkTimeout=10000\n"
        "validateDistributionUrl=true\n"
        "zipStoreBase=GRADLE_USER_HOME\n"
        "zipStorePath=wrapper/dists\n"
    )

    if loader == "fabric":
        loom_ver = _fabric_loom_plugin_version(minecraft_version, java_ver)
        settings = (
            "pluginManagement {\n"
            "    repositories {\n"
            "        maven { name = 'Fabric'; url = 'https://maven.fabricmc.net/' }\n"
            "        gradlePluginPortal()\n"
            "        mavenCentral()\n"
            "    }\n"
            "}\n"
            "plugins {\n"
            "    id 'org.gradle.toolchains.foojay-resolver-convention' version '0.9.0'\n"
            "}\n"
            "rootProject.name = project.findProperty('archives_base_name') ?: 'examplemod'\n"
        )
        props = (
            "org.gradle.jvmargs=-Xmx2G\n"
            f"minecraft_version={minecraft_version}\n"
            f"loader_version={loader_version}\n"
            "mod_id=examplemod\n"
            "mod_version=1.0.0\n"
            "maven_group=com.example.examplemod\n"
            "archives_base_name=examplemod\n"
            f"java_version={java_ver}\n"
        )
        build = (
            "plugins {\n"
            f"    id 'fabric-loom' version '{loom_ver}'\n"
            "    id 'maven-publish'\n"
            "}\n\n"
            "version = project.mod_version\n"
            "group = project.maven_group\n"
            "base { archivesName = project.archives_base_name }\n\n"
            "java {\n"
            f"    toolchain.languageVersion = JavaLanguageVersion.of({java_ver})\n"
            "}\n\n"
            "repositories {\n"
            "    maven { name = 'Fabric'; url = 'https://maven.fabricmc.net/' }\n"
            "    mavenCentral()\n"
            "}\n\n"
            "dependencies {\n"
            "    minecraft \"com.mojang:minecraft:${project.minecraft_version}\"\n"
            "    mappings loom.officialMojangMappings()\n"
            "    modImplementation \"net.fabricmc:fabric-loader:${project.loader_version}\"\n"
            "}\n\n"
            "tasks.withType(JavaCompile).configureEach {\n"
            "    it.options.encoding = 'UTF-8'\n"
            f"    it.options.release = {java_ver}\n"
            "}\n\n"
            "processResources {\n"
            "    def modIdProp = (project.findProperty('mod_id') ?: project.archives_base_name).toString()\n"
            "    inputs.property 'version', project.version\n"
            "    inputs.property 'mod_id', modIdProp\n"
            "    filesMatching('fabric.mod.json') {\n"
            "        expand(version: project.version, mod_id: modIdProp)\n"
            "    }\n"
            "}\n"
        )
        fabric_json = (
            "{\n"
            "  \"schemaVersion\": 1,\n"
            "  \"id\": \"${mod_id}\",\n"
            "  \"version\": \"${version}\",\n"
            "  \"name\": \"${mod_id}\",\n"
            "  \"environment\": \"*\",\n"
            "  \"depends\": {\n"
            f"    \"fabricloader\": \">={loader_version}\",\n"
            f"    \"minecraft\": \"{minecraft_version}\",\n"
            f"    \"java\": \">={java_ver}\"\n"
            "  }\n"
            "}\n"
        )
        return {
            "build.gradle": build,
            "settings.gradle": settings,
            "gradle.properties": props,
            "gradle/wrapper/gradle-wrapper.properties": wrapper_props,
            "src/main/resources/fabric.mod.json": fabric_json,
        }

    if loader == "forge":
        settings = (
            "pluginManagement {\n"
            "    repositories {\n"
            "        maven { name = 'MinecraftForge'; url = 'https://maven.minecraftforge.net/' }\n"
            "        gradlePluginPortal()\n"
            "        mavenCentral()\n"
            "    }\n"
            "}\n"
            "plugins {\n"
            "    id 'org.gradle.toolchains.foojay-resolver-convention' version '0.9.0'\n"
            "}\n"
            "rootProject.name = 'examplemod'\n"
        )
        props = (
            "org.gradle.jvmargs=-Xmx2G\n"
            f"minecraft_version={minecraft_version}\n"
            f"forge_version={loader_version}\n"
            "mod_id=examplemod\n"
            "mod_version=1.0.0\n"
            "mod_group_id=com.example.examplemod\n"
            "mod_license=MIT\n"
            f"java_version={java_ver}\n"
        )
        build = (
            "plugins {\n"
            "    id 'java-library'\n"
            "    id 'net.minecraftforge.gradle' version '[6.0,6.2)'\n"
            "}\n\n"
            "version = mod_version\n"
            "group = mod_group_id\n\n"
            "java.toolchain.languageVersion = JavaLanguageVersion.of(" + java_ver + ")\n\n"
            "minecraft {\n"
            "    mappings channel: 'official', version: minecraft_version\n"
            "    runs {\n"
            "        configureEach { workingDirectory project.file('run') }\n"
            "        client {}\n"
            "        server { args '--nogui' }\n"
            "    }\n"
            "}\n\n"
            "repositories {\n"
            "    maven { url = 'https://maven.minecraftforge.net/' }\n"
            "    mavenCentral()\n"
            "}\n\n"
            "dependencies {\n"
            "    minecraft \"net.minecraftforge:forge:${minecraft_version}-${forge_version}\"\n"
            "}\n\n"
            "tasks.withType(JavaCompile).configureEach {\n"
            "    options.encoding = 'UTF-8'\n"
            "}\n\n"
            "processResources {\n"
            "    def replaceProperties = [\n"
            "        minecraft_version: project.findProperty('minecraft_version') ?: '',\n"
            "        forge_version: project.findProperty('forge_version') ?: '',\n"
            "        mod_id: (project.findProperty('mod_id') ?: 'examplemod').toString(),\n"
            "        mod_version: (project.findProperty('mod_version') ?: project.version).toString(),\n"
            "        mod_license: (project.findProperty('mod_license') ?: 'MIT').toString(),\n"
            "    ]\n"
            "    inputs.properties replaceProperties\n"
            "    filesMatching(['META-INF/mods.toml', 'pack.mcmeta']) {\n"
            "        expand replaceProperties\n"
            "    }\n"
            "}\n"
        )
        mods_toml = (
            "modLoader=\"javafml\"\n"
            "loaderVersion=\"[1,)\"\n"
            "license=\"${mod_license}\"\n\n"
            "[[mods]]\n"
            "modId=\"${mod_id}\"\n"
            "version=\"${mod_version}\"\n"
            "displayName=\"${mod_id}\"\n"
        )
        return {
            "build.gradle": build,
            "settings.gradle": settings,
            "gradle.properties": props,
            "gradle/wrapper/gradle-wrapper.properties": wrapper_props,
            "src/main/resources/META-INF/mods.toml": mods_toml,
        }

    # NeoForge fallback skeleton (only used when unpinned remote MDK is unavailable)
    settings = (
        "pluginManagement {\n"
        "    repositories {\n"
        "        mavenLocal()\n"
        "        gradlePluginPortal()\n"
        "        maven { url = 'https://maven.neoforged.net/releases' }\n"
        "    }\n"
        "}\n"
        "plugins {\n"
        "    id 'org.gradle.toolchains.foojay-resolver-convention' version '0.9.0'\n"
        "}\n"
        "rootProject.name = 'examplemod'\n"
    )
    props = (
        "org.gradle.jvmargs=-Xmx2G\n"
        f"minecraft_version={minecraft_version}\n"
        f"neo_version={loader_version}\n"
        "mod_id=examplemod\n"
        "mod_name=ExampleMod\n"
        "mod_license=MIT\n"
        "mod_version=1.0.0\n"
        "mod_group_id=com.example.examplemod\n"
        "mod_authors=Example\n"
        "mod_description=Migrated mod\n"
    )
    nf_desc_rel = (
        "META-INF/neoforge.mods.toml"
        if neoforge_uses_neoforge_mods_toml(minecraft_version)
        else "META-INF/mods.toml"
    )
    build = (
        "plugins {\n"
        "    id 'java-library'\n"
        "    id 'net.neoforged.moddev' version '2.0.107'\n"
        "}\n\n"
        "version = mod_version\n"
        "group = mod_group_id\n"
        "base { archivesName = mod_id }\n\n"
        f"java.toolchain.languageVersion = JavaLanguageVersion.of({java_ver})\n\n"
        "neoForge {\n"
        "    version = project.neo_version\n"
        "    runs {\n"
        "        client { client() }\n"
        "        server { server(); programArgument '--nogui' }\n"
        "    }\n"
        "    mods { \"${mod_id}\" { sourceSet(sourceSets.main) } }\n"
        "}\n\n"
        "var generateModMetadata = tasks.register('generateModMetadata', ProcessResources) {\n"
        "    var replaceProperties = [\n"
        "        minecraft_version: minecraft_version,\n"
        "        neo_version: neo_version,\n"
        "        mod_id: mod_id,\n"
        "        mod_name: mod_name,\n"
        "        mod_license: mod_license,\n"
        "        mod_version: mod_version,\n"
        "        mod_authors: mod_authors,\n"
        "        mod_description: mod_description,\n"
        "    ]\n"
        "    inputs.properties replaceProperties\n"
        "    expand replaceProperties\n"
        "    from 'src/main/templates'\n"
        "    into 'build/generated/sources/modMetadata'\n"
        "}\n"
        "sourceSets.main.resources.srcDir generateModMetadata\n"
        "neoForge.ideSyncTask generateModMetadata\n\n"
        "tasks.withType(JavaCompile).configureEach {\n"
        "    options.encoding = 'UTF-8'\n"
        "}\n"
    )
    neoforge_toml = (
        "modLoader=\"javafml\"\n"
        "loaderVersion=\"[1,)\"\n"
        "license=\"${mod_license}\"\n\n"
        "[[mods]]\n"
        "modId=\"${mod_id}\"\n"
        "version=\"${mod_version}\"\n"
        "displayName=\"${mod_name}\"\n"
    )
    return {
        "build.gradle": build,
        "settings.gradle": settings,
        "gradle.properties": props,
        "gradle/wrapper/gradle-wrapper.properties": wrapper_props,
        f"src/main/templates/{nf_desc_rel}": neoforge_toml,
    }
