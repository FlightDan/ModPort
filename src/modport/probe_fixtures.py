"""Host-owned negative-control fixture mods for validating probe fault detection.

A candidate probe must fail and report planted faults when executed against
these host-owned fixture mods. The probe_adapter agent can never edit these
fixtures.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from typing import Any

from .platform_files import atomic_write
from .platform_matrix import normalize_loader, parse_mc_version_tuple
from .probe_contract import is_mc_26_neoforge_target


NEGCTRL_MOD_ID = "modport_negctrl"
MISSING_MOD_CONTROL_ID = "modport_nonexistent_control"

NEGCTRL_MODS_TOML = """modLoader="javafml"
loaderVersion="[1,)"
license="MIT"

[[mods]]
modId="modport_negctrl"
version="1.0.0"
displayName="ModPort Negative Control Fixture"
description='''
Host-owned negative-control fixture mod with intentional faults used to verify probe detection.
'''
"""

NEGCTRL_COMMON_JAVA = r"""package modport.negctrl;

import java.util.Set;

import net.minecraft.core.BlockPos;
import net.minecraft.core.registries.Registries;
import net.minecraft.network.chat.Component;
import net.minecraft.world.entity.player.Player;
import net.minecraft.world.flag.FeatureFlags;
import net.minecraft.world.inventory.AbstractContainerMenu;
import net.minecraft.world.inventory.MenuType;
import net.minecraft.world.item.Item;
import net.minecraft.world.item.ItemStack;
import net.minecraft.world.level.block.entity.BlockEntity;
import net.minecraft.world.level.block.entity.BlockEntityType;
import net.minecraft.world.level.block.state.BlockState;
import net.neoforged.bus.api.IEventBus;
import net.neoforged.fml.common.Mod;
import net.neoforged.neoforge.registries.DeferredHolder;
import net.neoforged.neoforge.registries.DeferredItem;
import net.neoforged.neoforge.registries.DeferredRegister;

@Mod(ModPortNegCtrlMod.MOD_ID)
public final class ModPortNegCtrlMod {
    public static final String MOD_ID = "modport_negctrl";

    public static final DeferredRegister.Items ITEMS = DeferredRegister.createItems(MOD_ID);
    public static final DeferredRegister<BlockEntityType<?>> BLOCK_ENTITIES =
            DeferredRegister.create(Registries.BLOCK_ENTITY_TYPE, MOD_ID);
    public static final DeferredRegister<MenuType<?>> MENUS =
            DeferredRegister.create(Registries.MENU, MOD_ID);

    public static final DeferredItem<Item> BROKEN_ITEM =
            ITEMS.registerItem("broken_item", BrokenHoverNameItem::new);

    public static final DeferredHolder<BlockEntityType<?>, BlockEntityType<OrphanBlockEntity>> ORPHAN_BE =
            BLOCK_ENTITIES.register(
                    "orphan_be",
                    () -> new BlockEntityType<>(OrphanBlockEntity::new, Set.of())
            );

    public static final DeferredHolder<MenuType<?>, MenuType<NegCtrlMenu>> UNBOUND_MENU =
            MENUS.register(
                    "unbound_menu",
                    () -> new MenuType<>((id, inv) -> new NegCtrlMenu(ModPortNegCtrlMod.UNBOUND_MENU.get(), id), FeatureFlags.DEFAULT_FLAGS)
            );

    public static final DeferredHolder<MenuType<?>, MenuType<NegCtrlMenu>> BROKEN_SCREEN_MENU =
            MENUS.register(
                    "broken_screen_menu",
                    () -> new MenuType<>((id, inv) -> new NegCtrlMenu(ModPortNegCtrlMod.BROKEN_SCREEN_MENU.get(), id), FeatureFlags.DEFAULT_FLAGS)
            );

    public ModPortNegCtrlMod(IEventBus modBus) {
        ITEMS.register(modBus);
        BLOCK_ENTITIES.register(modBus);
        MENUS.register(modBus);
    }

    public static final class BrokenHoverNameItem extends Item {
        public BrokenHoverNameItem(Item.Properties properties) {
            super(properties);
        }

        @Override
        public Component getName(ItemStack stack) {
            throw new IllegalStateException("negctrl_item_failure");
        }
    }

    public static final class OrphanBlockEntity extends BlockEntity {
        public OrphanBlockEntity(BlockPos pos, BlockState state) {
            super(ORPHAN_BE.get(), pos, state);
        }
    }

    public static final class NegCtrlMenu extends AbstractContainerMenu {
        public NegCtrlMenu(MenuType<?> type, int containerId) {
            super(type, containerId);
        }

        @Override
        public ItemStack quickMoveStack(Player player, int slotIndex) {
            return ItemStack.EMPTY;
        }

        @Override
        public boolean stillValid(Player player) {
            return true;
        }
    }
}
"""

NEGCTRL_CLIENT_JAVA_26_1_TO_26_3 = r"""package modport.negctrl;

import net.minecraft.client.gui.GuiGraphicsExtractor;
import net.minecraft.client.gui.components.Button;
import net.minecraft.client.gui.screens.Screen;
import net.minecraft.client.gui.screens.inventory.MenuAccess;
import net.minecraft.network.chat.Component;
import net.minecraft.world.entity.player.Inventory;
import net.neoforged.api.distmarker.Dist;
import net.neoforged.bus.api.IEventBus;
import net.neoforged.fml.common.Mod;
import net.neoforged.neoforge.client.event.RegisterMenuScreensEvent;

@Mod(value = ModPortNegCtrlMod.MOD_ID, dist = Dist.CLIENT)
public final class ModPortNegCtrlClient {
    public ModPortNegCtrlClient(IEventBus modBus) {
        modBus.addListener(this::onRegisterMenuScreens);
    }

    private void onRegisterMenuScreens(RegisterMenuScreensEvent event) {
        event.register(ModPortNegCtrlMod.BROKEN_SCREEN_MENU.get(), NegCtrlBrokenScreen::new);
    }

    public static final class NegCtrlBrokenScreen extends Screen implements MenuAccess<ModPortNegCtrlMod.NegCtrlMenu> {
        private final ModPortNegCtrlMod.NegCtrlMenu menu;

        public NegCtrlBrokenScreen(ModPortNegCtrlMod.NegCtrlMenu menu, Inventory inventory, Component title) {
            super(title);
            this.menu = menu;
        }

        @Override
        public ModPortNegCtrlMod.NegCtrlMenu getMenu() {
            return this.menu;
        }

        @Override
        protected void init() {
            super.init();
            this.addRenderableWidget(Button.builder(Component.literal("A"), b -> {}).bounds(10, 10, 80, 20).build());
            this.addRenderableWidget(Button.builder(Component.literal("B"), b -> {}).bounds(20, 15, 80, 20).build());
        }

        @Override
        public void extractRenderState(GuiGraphicsExtractor graphics, int mouseX, int mouseY, float partialTick) {
            throw new IllegalStateException("negctrl_render_failure");
        }
    }
}
"""

NEGCTRL_CLIENT_JAVA_26_4_PLUS = r"""package modport.negctrl;

import net.minecraft.client.gui.GuiGraphicsExtractor;
import net.minecraft.client.gui.components.Button;
import net.minecraft.client.gui.screens.Screen;
import net.minecraft.client.gui.screens.inventory.MenuAccess;
import net.minecraft.network.chat.Component;
import net.minecraft.world.entity.player.Inventory;
import net.neoforged.api.distmarker.Dist;
import net.neoforged.bus.api.IEventBus;
import net.neoforged.fml.common.Mod;
import net.neoforged.neoforge.client.registries.DependentDeferredRegister;

@Mod(value = ModPortNegCtrlMod.MOD_ID, dist = Dist.CLIENT)
public final class ModPortNegCtrlClient {
    private static final DependentDeferredRegister.MenuScreen MENU_SCREENS =
            DependentDeferredRegister.createMenuScreens(ModPortNegCtrlMod.MOD_ID);

    static {
        MENU_SCREENS.registerScreen(ModPortNegCtrlMod.BROKEN_SCREEN_MENU, NegCtrlBrokenScreen::new);
    }

    public ModPortNegCtrlClient(IEventBus modBus) {
        MENU_SCREENS.register(modBus);
    }

    public static final class NegCtrlBrokenScreen extends Screen implements MenuAccess<ModPortNegCtrlMod.NegCtrlMenu> {
        private final ModPortNegCtrlMod.NegCtrlMenu menu;

        public NegCtrlBrokenScreen(ModPortNegCtrlMod.NegCtrlMenu menu, Inventory inventory, Component title) {
            super(title);
            this.menu = menu;
        }

        @Override
        public ModPortNegCtrlMod.NegCtrlMenu getMenu() {
            return this.menu;
        }

        @Override
        protected void init() {
            super.init();
            this.addRenderableWidget(Button.builder(Component.literal("A"), b -> {}).bounds(10, 10, 80, 20).build());
            this.addRenderableWidget(Button.builder(Component.literal("B"), b -> {}).bounds(20, 15, 80, 20).build());
        }

        @Override
        public void extractRenderState(GuiGraphicsExtractor graphics) {
            throw new IllegalStateException("negctrl_render_failure");
        }
    }
}
"""


def _is_mc_26_4_or_newer(target_minecraft: str | None) -> bool:
    nums = parse_mc_version_tuple(target_minecraft)
    if not nums:
        return False
    if nums[0] > 26:
        return True
    return nums[0] == 26 and len(nums) >= 2 and nums[1] >= 4


def negative_control_fixture_files(
    *,
    target_loader: str = "neoforge",
    target_minecraft: str | None = None,
) -> dict[str, str] | None:
    """Return host-owned negative-control fixture mod files for supported targets, or None."""
    if not is_mc_26_neoforge_target(target_loader, target_minecraft):
        return None
    client_java = (
        NEGCTRL_CLIENT_JAVA_26_4_PLUS
        if _is_mc_26_4_or_newer(target_minecraft)
        else NEGCTRL_CLIENT_JAVA_26_1_TO_26_3
    )
    return {
        "src/modport/negctrl/ModPortNegCtrlMod.java": NEGCTRL_COMMON_JAVA,
        "src/modport/negctrl/ModPortNegCtrlClient.java": client_java,
        "resources/META-INF/neoforge.mods.toml": NEGCTRL_MODS_TOML,
    }


def _safe_token(value: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value or "negctrl")).strip(".-")
    return token[:64] or "negctrl"


def stage_negative_control_fixture(
    root: Path,
    execution_id: str,
    *,
    target_loader: str = "neoforge",
    target_minecraft: str | None = None,
) -> dict[str, str] | None:
    """Stage host-owned negative-control fixture sources under artifacts/harness-wiring."""
    files = negative_control_fixture_files(
        target_loader=target_loader,
        target_minecraft=target_minecraft,
    )
    if files is None:
        return None
    rel_dir = f"neoforge-negctrl-{_safe_token(execution_id)}"
    host_dir = root / "artifacts" / "harness-wiring" / rel_dir
    if host_dir.is_symlink():
        raise ValueError("unsafe negative-control fixture directory")
    for rel, content in files.items():
        target = host_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, content.encode("utf-8"))
    prefix = str(host_dir.resolve()) if (os.name == "nt" or sys.platform == "darwin") else f"/modport-wiring/{rel_dir}"
    return {
        "host_dir": str(host_dir),
        "sandbox_dir": prefix,
        "sandbox_src_dir": f"{prefix}/src",
        "sandbox_resources_dir": f"{prefix}/resources",
    }


def build_negctrl_init_fragment(
    *,
    side: str,
    sandbox_src_dir: str,
    sandbox_resources_dir: str,
    target_loader: str = "neoforge",
) -> str:
    """Build Gradle init-script fragment that compiles and loads modport_negctrl alongside the probe."""
    loader = normalize_loader(target_loader)
    if loader != "neoforge":
        return ""
    if side not in {"server", "client"}:
        raise ValueError(f"unsupported negative-control side: {side!r}")
    groovy_lit = lambda s: "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"
    target_run_name = "runServer" if side == "server" else "runClient"
    exclude_client = " { exclude '**/ModPortNegCtrlClient.java' }" if side == "server" else ""
    return f"""
gradle.projectsEvaluated {{
    def allOrdered = [rootProject] + rootProject.subprojects.toList().sort {{ it.path }}
    def p = allOrdered.find {{ proj ->
        proj.plugins.hasPlugin('java') && (
            proj.extensions.findByName('neoForge') != null ||
            proj.extensions.findByName('loom') != null ||
            proj.extensions.findByName('minecraft') != null ||
            proj.extensions.findByName('runs') != null
        )
    }} ?: allOrdered.find {{ it.plugins.hasPlugin('java') }}
    if (p == null) {{
        throw new GradleException('Negative-control fixture requires at least one Java project')
    }}

    def negctrlClassesDir = p.layout.buildDirectory.dir('modport-negctrl/classes')
    def negctrlJarFile = p.layout.buildDirectory.file('modport-negctrl/modport-negctrl.jar')

    def compileNegctrl = p.tasks.register('compileModportNegctrlJava', org.gradle.api.tasks.compile.JavaCompile) {{ t ->
        t.dependsOn(p.tasks.named('compileJava'), p.tasks.named('processResources'))
        t.source = p.fileTree({groovy_lit(sandbox_src_dir)}){exclude_client}
        t.classpath = p.sourceSets.main.compileClasspath + p.sourceSets.main.output.classesDirs
        t.destinationDirectory.set(negctrlClassesDir)
        def javaExt = p.extensions.findByType(org.gradle.api.plugins.JavaPluginExtension)
        if (javaExt != null) {{
            t.javaCompiler.set(p.extensions.getByType(org.gradle.jvm.toolchain.JavaToolchainService).compilerFor(javaExt.toolchain))
        }}
        t.options.encoding = 'UTF-8'
    }}

    def negctrlJarTask = p.tasks.register('modportNegctrlJar', org.gradle.jvm.tasks.Jar) {{ t ->
        t.dependsOn(compileNegctrl)
        t.from(negctrlClassesDir)
        t.from({groovy_lit(sandbox_resources_dir)})
        t.destinationDirectory.set(p.layout.buildDirectory.dir('modport-negctrl'))
        t.archiveFileName.set('modport-negctrl.jar')
        t.outputs.upToDateWhen {{ false }}
    }}

    def activeNegctrlGameDirs = Collections.synchronizedList([])

    def cleanNegctrlTask = p.tasks.register('modportCleanNegctrlMods') {{ t ->
        t.doLast {{
            activeNegctrlGameDirs.each {{ dir ->
                def staged = new File(dir, 'mods/modport-negctrl.jar')
                if (staged.isFile()) staged.delete()
            }}
        }}
    }}

    p.tasks.matching {{ it.name == {groovy_lit(target_run_name)} }}.configureEach {{ t ->
        t.dependsOn(negctrlJarTask)
        t.finalizedBy(cleanNegctrlTask)
        t.doFirst {{
            File gameDir = null
            if (t.hasProperty('gameDirectory') && t.gameDirectory != null && t.gameDirectory.present) {{
                gameDir = t.gameDirectory.get().asFile
            }} else if (t.hasProperty('workingDir') && t.workingDir != null) {{
                gameDir = t.workingDir
            }} else {{
                gameDir = p.file('run')
            }}
            gameDir.mkdirs()
            activeNegctrlGameDirs.add(gameDir)
            File modsDir = new File(gameDir, 'mods')
            modsDir.mkdirs()
            File srcJar = negctrlJarFile.get().asFile
            File dstJar = new File(modsDir, 'modport-negctrl.jar')
            java.nio.file.Files.copy(srcJar.toPath(), dstJar.toPath(), java.nio.file.StandardCopyOption.REPLACE_EXISTING)
        }}
    }}
}}
"""


def expected_negative_control_assertions(*, side: str) -> dict[str, Any]:
    """Return expected faults and minimum exercised counts for the host negative-control mod."""
    if side == "server":
        return {
            "expected_error_pairs": (
                ("block_entity_type", "valid_blocks"),
                ("item", "instantiate"),
            ),
            "min_exercised": {
                "block_entities": 1,
                "items": 1,
            },
        }
    return {
        "expected_error_pairs": (
            ("menu", "screen_binding"),
            ("menu_screen", "widget_overlap"),
            ("menu_screen", "render_smoke"),
        ),
        "min_exercised": {
            "menus": 2,
            "screens_laid_out": 1,
        },
    }
