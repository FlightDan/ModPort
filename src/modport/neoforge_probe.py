"""Generic NeoForge server and client probe templates, runners, and log parsers."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from typing import Any

from .client_harness import (
    CLIENT_STAGES,
    client_harness_support_files,
    collect_client_diagnostics,
    parse_environment_report,
)
from .platform_files import atomic_write
from .platform_matrix import is_mc_26_or_modern_identifier_era, neoforge_uses_neoforge_mods_toml, normalize_loader
from .probe_contract import PROBE_MARKER_PREFIX, PROBE_MOD_ID, expected_probe_files
from .workspace import project_relative


PROBE_MODS_TOML = """modLoader="javafml"
loaderVersion="[1,)"
license="MIT"

[[mods]]
modId="modport_probe"
version="1.0.0"
displayName="ModPort Generic Probe"
description='''
Host-owned generic startup and registry hard-gate probe for NeoForge.
'''
"""

PROBE_SERVER_JAVA = r"""package modport.probe;

import io.netty.buffer.ByteBuf;
import io.netty.buffer.Unpooled;
import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Modifier;
import java.lang.reflect.RecordComponent;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.UUID;

import net.minecraft.core.BlockPos;
import net.minecraft.core.GlobalPos;
import net.minecraft.core.Registry;
import net.minecraft.core.RegistryAccess;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.network.ConnectionProtocol;
import net.minecraft.network.RegistryFriendlyByteBuf;
import net.minecraft.network.codec.StreamCodec;
import net.minecraft.network.protocol.PacketFlow;
import net.minecraft.network.protocol.common.custom.CustomPacketPayload;
import net.minecraft.resources.Identifier;
import net.minecraft.server.MinecraftServer;
import net.minecraft.util.ProblemReporter;
import net.minecraft.world.item.CreativeModeTab;
import net.minecraft.world.item.Item;
import net.minecraft.world.item.ItemStack;
import net.minecraft.world.item.Items;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.Block;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.EntityBlock;
import net.minecraft.world.level.block.entity.BlockEntity;
import net.minecraft.world.level.block.entity.BlockEntityType;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.level.storage.TagValueInput;
import net.minecraft.world.phys.Vec3;
import net.neoforged.fml.ModList;
import net.neoforged.fml.common.Mod;
import net.neoforged.neoforge.common.NeoForge;
import net.neoforged.neoforge.event.server.ServerStartedEvent;
import net.neoforged.neoforge.network.connection.ConnectionType;
import net.neoforged.neoforge.network.handling.IPayloadHandler;
import net.neoforged.neoforge.network.registration.NetworkRegistry;
import net.neoforged.neoforge.network.registration.PayloadRegistration;
import net.neoforged.neoforgespi.language.IModFileInfo;
import net.neoforged.neoforgespi.language.ModFileScanData;

@Mod("modport_probe")
public final class ModPortProbeMod {
    public static final String PROBE_MOD_ID = "modport_probe";
    static final String CAPTURED_NONCE = consumeNonceProperty();
    private boolean handled;

    private static String consumeNonceProperty() {
        String value = System.getProperty("modport.probe.nonce", "");
        try {
            System.clearProperty("modport.probe.nonce");
        } catch (Throwable ignored) {
        }
        return value;
    }

    private static final class ProbeNetworkInspector extends NetworkRegistry {
        static Map<ConnectionProtocol, Map<Identifier, PayloadRegistration<?>>> registrations() {
            return PAYLOAD_REGISTRATIONS;
        }

        static Map<ConnectionProtocol, Map<Identifier, IPayloadHandler<?>>> serverboundHandlers() {
            return SERVERBOUND_HANDLERS;
        }
    }

    public ModPortProbeMod() {
        String side = System.getProperty("modport.probe.side", "");
        if ("server".equals(side)) {
            NeoForge.EVENT_BUS.addListener(this::onServerStarted);
        }
    }

    private void onServerStarted(ServerStartedEvent event) {
        if (handled) {
            return;
        }
        handled = true;
        MinecraftServer server = event.getServer();
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = CAPTURED_NONCE;
        Set<String> expectedMods = splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        List<Map<String, String>> errors = new ArrayList<>();
        Map<String, Integer> exercisedCounts = new LinkedHashMap<>();

        try {
            probeModList(expectedMods, loadedMods, missingMods);
            Map<String, List<String>> runtimeRegistries = collectRuntimeRegistries(expectedMods);
            int[] beRoundTrips = new int[1];
            int blocksTested = probeBlocks(server, expectedMods, errors, beRoundTrips);
            int entityBlocksTested = probeBlockEntities(server, expectedMods, errors);
            int itemsTested = probeItems(expectedMods, errors);
            int tabsTested = probeCreativeTabs(expectedMods, errors);
            exercisedCounts.put("blocks", blocksTested);
            exercisedCounts.put("block_entities", entityBlocksTested);
            exercisedCounts.put("block_entity_roundtrips", beRoundTrips[0]);
            exercisedCounts.put("items", itemsTested);
            exercisedCounts.put("creative_tabs", tabsTested);
            probeNetworkPayloads(server, expectedMods, exercisedCounts, errors);
            try {
                server.saveEverything(true, true, true);
            } catch (Throwable exc) {
                addError(errors, "server", "saveEverything", "save", exc);
            }
            boolean ok = missingMods.isEmpty() && errors.isEmpty();
            emitReport("server", executionId, nonce, ok, false, loadedMods, missingMods,
                    runtimeRegistries, exercisedCounts, errors);
        } catch (Throwable fatal) {
            addError(errors, "server", PROBE_MOD_ID, "probe", fatal);
            emitReport("server", executionId, nonce, false, false, loadedMods, missingMods,
                    Map.of(), exercisedCounts, errors);
        } finally {
            server.halt(false);
        }
    }

    static Set<String> splitExpectedMods(String raw) {
        Set<String> result = new LinkedHashSet<>();
        if (raw == null || raw.isBlank()) {
            return result;
        }
        for (String token : raw.split(",")) {
            String trimmed = token.trim();
            if (!trimmed.isEmpty() && !PROBE_MOD_ID.equals(trimmed)) {
                result.add(trimmed);
            }
        }
        return result;
    }

    static void probeModList(Set<String> expectedMods, List<String> loadedMods, List<String> missingMods) {
        ModList modList = ModList.get();
        for (String modId : expectedMods) {
            if (modList.isLoaded(modId)) {
                loadedMods.add(modId);
            } else {
                missingMods.add(modId);
            }
        }
    }

    static boolean matchesNamespaces(String namespace, Set<String> expectedMods) {
        if (PROBE_MOD_ID.equals(namespace) || "minecraft".equals(namespace) || "neoforge".equals(namespace)) {
            return false;
        }
        return expectedMods.isEmpty() || expectedMods.contains(namespace);
    }

    static Map<String, List<String>> collectRuntimeRegistries(Set<String> expectedMods) {
        Map<String, List<String>> out = new LinkedHashMap<>();
        out.put("block", collectIds(BuiltInRegistries.BLOCK, expectedMods));
        out.put("item", collectIds(BuiltInRegistries.ITEM, expectedMods));
        out.put("block_entity_type", collectIds(BuiltInRegistries.BLOCK_ENTITY_TYPE, expectedMods));
        out.put("entity_type", collectIds(BuiltInRegistries.ENTITY_TYPE, expectedMods));
        out.put("menu", collectIds(BuiltInRegistries.MENU, expectedMods));
        out.put("creative_mode_tab", collectIds(BuiltInRegistries.CREATIVE_MODE_TAB, expectedMods));
        out.put("recipe_type", collectIds(BuiltInRegistries.RECIPE_TYPE, expectedMods));
        out.put("recipe_serializer", collectIds(BuiltInRegistries.RECIPE_SERIALIZER, expectedMods));
        out.put("data_component_type", collectIds(BuiltInRegistries.DATA_COMPONENT_TYPE, expectedMods));
        out.put("sound_event", collectIds(BuiltInRegistries.SOUND_EVENT, expectedMods));
        out.put("fluid", collectIds(BuiltInRegistries.FLUID, expectedMods));
        return out;
    }

    private static <T> List<String> collectIds(Registry<T> registry, Set<String> expectedMods) {
        List<String> ids = new ArrayList<>();
        for (T entry : registry) {
            var key = registry.getKey(entry);
            if (key != null && matchesNamespaces(key.getNamespace(), expectedMods)) {
                ids.add(key.toString());
            }
        }
        ids.sort(String::compareTo);
        return ids;
    }

    static boolean hasValidBlockEntityType(BlockState state) {
        for (BlockEntityType<?> type : BuiltInRegistries.BLOCK_ENTITY_TYPE) {
            if (type.isValid(state)) {
                return true;
            }
        }
        return false;
    }

    private static int probeBlocks(
        MinecraftServer server,
        Set<String> expectedMods,
        List<Map<String, String>> errors,
        int[] beRoundTrips
    ) {
        var level = server.overworld();
        level.getChunk(0, 0);
        BlockPos pos = new BlockPos(8, 120, 8);
        int count = 0;
        for (Block block : BuiltInRegistries.BLOCK) {
            var key = BuiltInRegistries.BLOCK.getKey(block);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) {
                continue;
            }
            count++;
            try {
                BlockState state = block.defaultBlockState();
                block.getDescriptionId();
                if (block instanceof EntityBlock && !hasValidBlockEntityType(state)) {
                    continue;
                }
                level.setBlock(pos, state, 3);
                if (block instanceof EntityBlock) {
                    BlockEntity be = level.getBlockEntity(pos);
                    if (be == null) {
                        addError(errors, "block_entity", key.toString(), "create",
                                new IllegalStateException("EntityBlock returned null BlockEntity"));
                    } else {
                        beRoundTrips[0]++;
                        verifyBlockEntityPersistenceAndSync(server, pos, state, be, key.toString(), errors);
                    }
                }
            } catch (Throwable exc) {
                addError(errors, "block", key.toString(), "place", exc);
            } finally {
                try {
                    level.removeBlockEntity(pos);
                } catch (Throwable ignored) {
                }
                try {
                    level.setBlock(pos, Blocks.AIR.defaultBlockState(), 3);
                } catch (Throwable ignored) {
                }
            }
        }
        return count;
    }

    private static void verifyBlockEntityPersistenceAndSync(
        MinecraftServer server,
        BlockPos pos,
        BlockState state,
        BlockEntity be,
        String key,
        List<Map<String, String>> errors
    ) {
        var registryAccess = server.registryAccess();
        try {
            CompoundTag saved1 = be.saveWithFullMetadata(registryAccess);
            if (saved1 == null || saved1.isEmpty()) {
                addError(errors, "block_entity", key, "save_metadata",
                        new IllegalStateException("saveWithFullMetadata returned null or empty CompoundTag"));
            } else {
                BlockEntity reloaded = BlockEntity.loadStatic(pos, state, saved1, registryAccess);
                if (reloaded == null) {
                    addError(errors, "block_entity", key, "load_static",
                            new IllegalStateException("BlockEntity.loadStatic returned null for saved metadata"));
                } else {
                    CompoundTag saved2 = reloaded.saveWithFullMetadata(registryAccess);
                    if (!saved1.equals(saved2)) {
                        addError(errors, "block_entity", key, "save_load_roundtrip",
                                new IllegalStateException("BlockEntity metadata differed after loadStatic round-trip"));
                    }
                }
            }
        } catch (Throwable exc) {
            addError(errors, "block_entity", key, "save_load_roundtrip", exc);
        }

        try {
            CompoundTag updateTag = be.getUpdateTag(registryAccess);
            if (updateTag == null) {
                addError(errors, "block_entity", key, "update_tag",
                        new IllegalStateException("getUpdateTag returned null"));
            } else if (!updateTag.isEmpty()) {
                BlockEntity syncTarget = be.getType().create(pos, state);
                if (syncTarget != null) {
                    syncTarget.handleUpdateTag(TagValueInput.create(ProblemReporter.DISCARDING, registryAccess, updateTag));
                }
            }
        } catch (Throwable exc) {
            addError(errors, "block_entity", key, "handle_update_tag", exc);
        }

        try {
            be.getUpdatePacket();
        } catch (Throwable exc) {
            addError(errors, "block_entity", key, "update_packet", exc);
        }
    }

    private static int probeBlockEntities(MinecraftServer server, Set<String> expectedMods, List<Map<String, String>> errors) {
        int count = 0;
        for (BlockEntityType<?> type : BuiltInRegistries.BLOCK_ENTITY_TYPE) {
            var key = BuiltInRegistries.BLOCK_ENTITY_TYPE.getKey(type);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) {
                continue;
            }
            count++;
            boolean hasAnyValidBlock = false;
            for (Block block : BuiltInRegistries.BLOCK) {
                if (type.isValid(block.defaultBlockState())) {
                    hasAnyValidBlock = true;
                    break;
                }
            }
            if (!hasAnyValidBlock) {
                addError(errors, "block_entity_type", key.toString(), "valid_blocks",
                        new IllegalStateException("BlockEntityType has no valid registered Block"));
            }
        }
        return count;
    }

    static int probeItems(Set<String> expectedMods, List<Map<String, String>> errors) {
        int count = 0;
        for (Item item : BuiltInRegistries.ITEM) {
            var key = BuiltInRegistries.ITEM.getKey(item);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) {
                continue;
            }
            count++;
            try {
                ItemStack stack = new ItemStack(item);
                if (stack.isEmpty()) {
                    addError(errors, "item", key.toString(), "instantiate",
                            new IllegalStateException("new ItemStack returned empty stack"));
                    continue;
                }
                item.getDescriptionId();
                stack.getComponents();
                stack.getHoverName().getString();
            } catch (Throwable exc) {
                addError(errors, "item", key.toString(), "instantiate", exc);
            }
        }
        return count;
    }

    static int probeCreativeTabs(Set<String> expectedMods, List<Map<String, String>> errors) {
        int count = 0;
        for (CreativeModeTab tab : BuiltInRegistries.CREATIVE_MODE_TAB) {
            var key = BuiltInRegistries.CREATIVE_MODE_TAB.getKey(tab);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) {
                continue;
            }
            count++;
            try {
                tab.getDisplayName().getString();
                tab.getIconItem();
            } catch (Throwable exc) {
                addError(errors, "creative_mode_tab", key.toString(), "inspect", exc);
            }
        }
        return count;
    }

    static int probeItemsTitleSafe(Set<String> expectedMods, List<Map<String, String>> errors) {
        int count = 0;
        for (Item item : BuiltInRegistries.ITEM) {
            var key = BuiltInRegistries.ITEM.getKey(item);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) {
                continue;
            }
            count++;
            try {
                if (!item.builtInRegistryHolder().isBound()) {
                    addError(errors, "item", key.toString(), "title_inspect",
                            new IllegalStateException("Item holder is not bound"));
                    continue;
                }
                item.getDescriptionId();
            } catch (Throwable exc) {
                addError(errors, "item", key.toString(), "title_inspect", exc);
            }
        }
        return count;
    }

    static int probeCreativeTabsTitleSafe(Set<String> expectedMods, List<Map<String, String>> errors) {
        int count = 0;
        for (CreativeModeTab tab : BuiltInRegistries.CREATIVE_MODE_TAB) {
            var key = BuiltInRegistries.CREATIVE_MODE_TAB.getKey(tab);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) {
                continue;
            }
            count++;
            try {
                tab.getDisplayName().getString();
            } catch (Throwable exc) {
                addError(errors, "creative_mode_tab", key.toString(), "title_inspect", exc);
            }
        }
        return count;
    }

    static void probeNetworkPayloads(
        MinecraftServer server,
        Set<String> expectedMods,
        Map<String, Integer> exercisedCounts,
        List<Map<String, String>> errors
    ) {
        Set<Identifier> uniquePayloads = new LinkedHashSet<>();
        Map<Identifier, PayloadRegistration<?>> regById = new LinkedHashMap<>();
        Map<ConnectionProtocol, Map<Identifier, PayloadRegistration<?>>> regsByProto = ProbeNetworkInspector.registrations();
        Map<ConnectionProtocol, Map<Identifier, IPayloadHandler<?>>> sbHandlers = ProbeNetworkInspector.serverboundHandlers();

        if (regsByProto != null) {
            for (Map.Entry<ConnectionProtocol, Map<Identifier, PayloadRegistration<?>>> protoEntry : regsByProto.entrySet()) {
                ConnectionProtocol protocol = protoEntry.getKey();
                Map<Identifier, PayloadRegistration<?>> entries = protoEntry.getValue();
                if (entries == null) {
                    continue;
                }
                Map<Identifier, IPayloadHandler<?>> protoSb = sbHandlers == null
                        ? Map.of()
                        : sbHandlers.getOrDefault(protocol, Map.of());
                for (Map.Entry<Identifier, PayloadRegistration<?>> entry : entries.entrySet()) {
                    Identifier id = entry.getKey();
                    PayloadRegistration<?> reg = entry.getValue();
                    if (id == null || !matchesNamespaces(id.getNamespace(), expectedMods)) {
                        continue;
                    }
                    uniquePayloads.add(id);
                    regById.putIfAbsent(id, reg);
                    if (reg == null) {
                        addError(errors, "network_payload", id.toString(), "registration",
                                new IllegalStateException("Null PayloadRegistration"));
                        continue;
                    }
                    if (reg.type() == null || !id.equals(reg.type().id())) {
                        addError(errors, "network_payload", id.toString(), "registration_type",
                                new IllegalStateException("PayloadRegistration type mismatches channel id"));
                    }
                    if (reg.codec() == null) {
                        addError(errors, "network_payload", id.toString(), "registration_codec",
                                new IllegalStateException("PayloadRegistration has null StreamCodec"));
                    }
                    if (reg.protocols() == null || reg.protocols().isEmpty()) {
                        addError(errors, "network_payload", id.toString(), "registration_protocols",
                                new IllegalStateException("PayloadRegistration declares no ConnectionProtocol"));
                    }
                    if (reg.version() == null || reg.version().isBlank()) {
                        addError(errors, "network_payload", id.toString(), "registration_version",
                                new IllegalStateException("PayloadRegistration has blank protocol version"));
                    }
                    if (reg.matchesFlow(PacketFlow.SERVERBOUND) && protoSb.get(id) == null) {
                        addError(errors, "network_payload", id.toString(), "serverbound_handler",
                                new IllegalStateException("Serverbound payload lacks registered IPayloadHandler"));
                    }
                }
            }
        }

        int roundTrips = 0;
        Set<String> visitedClasses = new LinkedHashSet<>();
        ClassLoader loader = Thread.currentThread().getContextClassLoader();
        for (String modId : expectedMods) {
            IModFileInfo fileInfo = ModList.get().getModFileById(modId);
            if (fileInfo == null || fileInfo.getFile() == null) {
                continue;
            }
            ModFileScanData scan = fileInfo.getFile().getScanResult();
            if (scan == null) {
                continue;
            }
            for (ModFileScanData.ClassData cd : scan.getClasses()) {
                boolean implementsPayload = false;
                for (var iface : cd.interfaces()) {
                    if ("net/minecraft/network/protocol/common/custom/CustomPacketPayload".equals(iface.getInternalName())) {
                        implementsPayload = true;
                        break;
                    }
                }
                if (!implementsPayload) {
                    continue;
                }
                String className = cd.clazz().getClassName();
                if (!visitedClasses.add(className) || className.contains(".client.")) {
                    continue;
                }
                Class<?> payloadCls;
                try {
                    payloadCls = Class.forName(className, false, loader);
                } catch (Throwable exc) {
                    addError(errors, "network_payload", className, "load_payload_class", exc);
                    continue;
                }
                CustomPacketPayload sample = trySynthesizePayload(payloadCls, 0);
                if (sample == null) {
                    continue;
                }
                CustomPacketPayload.Type<?> payloadType = sample.type();
                if (payloadType == null || payloadType.id() == null) {
                    continue;
                }
                PayloadRegistration<?> reg = regById.get(payloadType.id());
                if (reg == null || reg.codec() == null) {
                    continue;
                }
                roundTrips++;
                roundTripPayload(reg, sample, server.registryAccess(), errors);
            }
        }

        exercisedCounts.put("network_payloads", uniquePayloads.size());
        exercisedCounts.put("network_codec_roundtrips", roundTrips);
    }

    @SuppressWarnings({"unchecked", "rawtypes"})
    private static void roundTripPayload(
        PayloadRegistration<?> reg,
        CustomPacketPayload sample,
        RegistryAccess registryAccess,
        List<Map<String, String>> errors
    ) {
        String idStr = sample.type().id().toString();
        ByteBuf raw1 = Unpooled.buffer();
        ByteBuf raw2 = Unpooled.buffer();
        try {
            StreamCodec codec = (StreamCodec) reg.codec();
            RegistryFriendlyByteBuf buf1 = new RegistryFriendlyByteBuf(raw1, registryAccess, ConnectionType.NEOFORGE);
            codec.encode(buf1, sample);
            byte[] bytes1 = new byte[buf1.readableBytes()];
            buf1.getBytes(buf1.readerIndex(), bytes1);
            Object decodedObj = codec.decode(buf1);
            if (!(decodedObj instanceof CustomPacketPayload decoded)) {
                addError(errors, "network_payload", idStr, "stream_codec_roundtrip",
                        new IllegalStateException("StreamCodec.decode did not return CustomPacketPayload"));
                return;
            }
            if (!sample.type().equals(decoded.type())) {
                addError(errors, "network_payload", idStr, "stream_codec_roundtrip",
                        new IllegalStateException("Decoded payload type mismatch: " + decoded.type()));
                return;
            }
            if (buf1.readableBytes() != 0) {
                addError(errors, "network_payload", idStr, "stream_codec_roundtrip",
                        new IllegalStateException("StreamCodec.decode left " + buf1.readableBytes() + " unread bytes"));
                return;
            }
            RegistryFriendlyByteBuf buf2 = new RegistryFriendlyByteBuf(raw2, registryAccess, ConnectionType.NEOFORGE);
            codec.encode(buf2, decoded);
            byte[] bytes2 = new byte[buf2.readableBytes()];
            buf2.getBytes(buf2.readerIndex(), bytes2);
            if (!Arrays.equals(bytes1, bytes2)) {
                addError(errors, "network_payload", idStr, "stream_codec_roundtrip",
                        new IllegalStateException("Re-encoded StreamCodec bytes differ from original bytes"));
            }
        } catch (Throwable exc) {
            addError(errors, "network_payload", idStr, "stream_codec_roundtrip", exc);
        } finally {
            raw1.release();
            raw2.release();
        }
    }

    private static CustomPacketPayload trySynthesizePayload(Class<?> cls, int depth) {
        if (cls == null || cls.isInterface() || Modifier.isAbstract(cls.getModifiers())
                || !CustomPacketPayload.class.isAssignableFrom(cls)) {
            return null;
        }
        for (Field f : cls.getDeclaredFields()) {
            int mods = f.getModifiers();
            if (Modifier.isStatic(mods) && Modifier.isFinal(mods) && CustomPacketPayload.class.isAssignableFrom(f.getType())) {
                try {
                    f.setAccessible(true);
                    Object val = f.get(null);
                    if (val instanceof CustomPacketPayload p) {
                        return p;
                    }
                } catch (Throwable ignored) {
                }
            }
        }
        try {
            Constructor<?> zeroArg = cls.getDeclaredConstructor();
            zeroArg.setAccessible(true);
            Object val = zeroArg.newInstance();
            if (val instanceof CustomPacketPayload p) {
                return p;
            }
        } catch (Throwable ignored) {
        }
        Object rec = trySynthesizeRecord(cls, depth);
        return rec instanceof CustomPacketPayload p ? p : null;
    }

    private static Object trySynthesizeRecord(Class<?> cls, int depth) {
        if (!cls.isRecord() || depth > 3) {
            return null;
        }
        try {
            RecordComponent[] comps = cls.getRecordComponents();
            Class<?>[] paramTypes = new Class<?>[comps.length];
            Object[] args = new Object[comps.length];
            for (int i = 0; i < comps.length; i++) {
                paramTypes[i] = comps[i].getType();
                Object arg = synthesizeValue(paramTypes[i], depth + 1);
                if (arg == UNSYNTHESIZABLE) {
                    return null;
                }
                args[i] = arg;
            }
            Constructor<?> ctor = cls.getDeclaredConstructor(paramTypes);
            ctor.setAccessible(true);
            return ctor.newInstance(args);
        } catch (Throwable ignored) {
            return null;
        }
    }

    private static final Object UNSYNTHESIZABLE = new Object();

    private static Object synthesizeValue(Class<?> type, int depth) {
        if (type == boolean.class || type == Boolean.class) return Boolean.FALSE;
        if (type == byte.class || type == Byte.class) return (byte) 0;
        if (type == short.class || type == Short.class) return (short) 0;
        if (type == int.class || type == Integer.class) return 0;
        if (type == long.class || type == Long.class) return 0L;
        if (type == float.class || type == Float.class) return 0.0f;
        if (type == double.class || type == Double.class) return 0.0d;
        if (type == String.class) return "probe";
        if (type == UUID.class) return new UUID(0L, 1L);
        if (type == BlockPos.class) return new BlockPos(1, 64, 2);
        if (type == GlobalPos.class) return GlobalPos.of(Level.OVERWORLD, new BlockPos(1, 64, 2));
        if (type == Vec3.class) return Vec3.ZERO;
        if (type == Identifier.class) return Identifier.fromNamespaceAndPath("minecraft", "stone");
        if (type == Optional.class) return Optional.empty();
        if (type == List.class) return List.of();
        if (type == Set.class) return Set.of();
        if (type == Map.class) return Map.of();
        if (type == CompoundTag.class) return new CompoundTag();
        if (type == ItemStack.class) return new ItemStack(Items.STONE);
        if (type == byte[].class) return new byte[0];
        if (type == int[].class) return new int[0];
        if (type == long[].class) return new long[0];
        if (type.isEnum()) {
            Object[] constants = type.getEnumConstants();
            return constants != null && constants.length > 0 ? constants[0] : UNSYNTHESIZABLE;
        }
        if (type.isRecord() && depth <= 3) {
            Object rec = trySynthesizeRecord(type, depth);
            return rec != null ? rec : UNSYNTHESIZABLE;
        }
        return UNSYNTHESIZABLE;
    }

    static void addError(List<Map<String, String>> errors, String registry, String id, String phase, Throwable exc) {
        Map<String, String> row = new LinkedHashMap<>();
        row.put("registry", registry == null ? "" : registry);
        row.put("id", id == null ? "" : id);
        row.put("phase", phase == null ? "" : phase);
        row.put("exception", exc == null ? "" : exc.getClass().getName());
        String msg = exc == null || exc.getMessage() == null ? "" : exc.getMessage();
        row.put("message", msg.length() > 512 ? msg.substring(0, 512) : msg);
        errors.add(row);
    }

    static void emitReport(
        String side,
        String executionId,
        String nonce,
        boolean passed,
        boolean reachedTitle,
        List<String> loadedMods,
        List<String> missingMods,
        Map<String, List<String>> runtimeRegistries,
        Map<String, Integer> exercisedCounts,
        List<Map<String, String>> errors
    ) {
        StringBuilder sb = new StringBuilder();
        sb.append("MODPORT_NEOFORGE_PROBE {");
        sb.append("\"schema_version\":1");
        sb.append(",\"kind\":\"neoforge_probe_report\"");
        sb.append(",\"side\":").append(q(side));
        sb.append(",\"execution_id\":").append(q(executionId));
        sb.append(",\"nonce\":").append(q(nonce));
        sb.append(",\"status\":").append(q(passed ? "passed" : "failed"));
        sb.append(",\"reached_title\":").append(reachedTitle);
        sb.append(",\"acceptance_evidence\":false");
        sb.append(",\"loaded_mods\":").append(jsonStringList(loadedMods));
        sb.append(",\"missing_mods\":").append(jsonStringList(missingMods));
        sb.append(",\"runtime_registries\":{");
        boolean firstReg = true;
        for (Map.Entry<String, List<String>> entry : runtimeRegistries.entrySet()) {
            if (!firstReg) sb.append(',');
            firstReg = false;
            sb.append(q(entry.getKey())).append(':').append(jsonStringList(entry.getValue()));
        }
        sb.append('}');
        sb.append(",\"exercised_counts\":{");
        boolean firstCount = true;
        for (Map.Entry<String, Integer> entry : exercisedCounts.entrySet()) {
            if (!firstCount) sb.append(',');
            firstCount = false;
            sb.append(q(entry.getKey())).append(':').append(entry.getValue());
        }
        sb.append('}');
        sb.append(",\"errors\":[");
        for (int i = 0; i < errors.size(); i++) {
            if (i > 0) sb.append(',');
            Map<String, String> err = errors.get(i);
            sb.append('{');
            boolean firstField = true;
            for (Map.Entry<String, String> field : err.entrySet()) {
                if (!firstField) sb.append(',');
                firstField = false;
                sb.append(q(field.getKey())).append(':').append(q(field.getValue()));
            }
            sb.append('}');
        }
        sb.append(']');
        sb.append('}');
        byte[] reportBytes = (sb.toString() + "\n").getBytes(java.nio.charset.StandardCharsets.UTF_8);
        synchronized (System.out) {
            System.out.flush();
            System.out.write(reportBytes, 0, reportBytes.length);
            System.out.flush();
        }
    }

    static String jsonStringList(List<String> values) {
        StringBuilder sb = new StringBuilder("[");
        for (int i = 0; i < values.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append(q(values.get(i)));
        }
        return sb.append(']').toString();
    }

    static String q(String value) {
        if (value == null) value = "";
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (c == '"' || c == '\\') {
                sb.append('\\').append(c);
            } else if (c < 32) {
                sb.append(String.format("\\u%04x", (int) c));
            } else {
                sb.append(c);
            }
        }
        return sb.append('"').toString();
    }
}
"""

PROBE_CLIENT_JAVA = r"""package modport.probe;

import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.IdentityHashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;

import modport.harness.ClientDiagnostics;
import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.GuiGraphicsExtractor;
import net.minecraft.client.gui.components.AbstractStringWidget;
import net.minecraft.client.gui.components.AbstractWidget;
import net.minecraft.client.gui.components.Renderable;
import net.minecraft.client.gui.components.events.GuiEventListener;
import net.minecraft.client.gui.layouts.LayoutElement;
import net.minecraft.client.gui.navigation.FocusNavigationEvent;
import net.minecraft.client.gui.screens.AccessibilityOnboardingScreen;
import net.minecraft.client.gui.screens.MenuScreens;
import net.minecraft.client.gui.screens.Screen;
import net.minecraft.client.gui.screens.TitleScreen;
import net.minecraft.client.gui.screens.inventory.AbstractContainerScreen;
import net.minecraft.client.renderer.state.gui.GuiRenderState;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.network.chat.Component;
import net.minecraft.world.entity.EntityEquipment;
import net.minecraft.world.entity.player.Inventory;
import net.minecraft.world.inventory.AbstractContainerMenu;
import net.minecraft.world.inventory.MenuType;
import net.minecraft.world.inventory.Slot;
import net.neoforged.api.distmarker.Dist;
import net.neoforged.fml.common.Mod;
import net.neoforged.neoforge.client.event.ClientTickEvent;
import net.neoforged.neoforge.common.NeoForge;

@Mod(value = "modport_probe", dist = Dist.CLIENT)
public final class ModPortProbeClient {
    static final String CAPTURED_NONCE = ModPortProbeMod.CAPTURED_NONCE;
    private ClientDiagnostics diagnostics;
    private boolean onboardingClosed;
    private int onboardingTicks;
    private int titleTicks;
    private boolean finished;

    public ModPortProbeClient() {
        String side = System.getProperty("modport.probe.side", "");
        if ("client".equals(side)) {
            NeoForge.EVENT_BUS.addListener(this::onClientTick);
        }
    }

    private ClientDiagnostics ensureDiagnostics() {
        if (diagnostics == null) {
            String execId = System.getProperty("modport.probe.executionId", "probe-client");
            Map<String, Long> deadlines = new HashMap<>();
            deadlines.put("startup", 60_000L);
            deadlines.put("resource_loading", 120_000L);
            deadlines.put("onboarding", 30_000L);
            deadlines.put("title", 30_000L);
            deadlines.put("world_creation", 30_000L);
            deadlines.put("world_ready", 30_000L);
            deadlines.put("characterization", 30_000L);
            deadlines.put("resource_reload", 30_000L);
            deadlines.put("finished", 30_000L);
            diagnostics = new ClientDiagnostics(execId, System.out, 180_000L, deadlines);
        }
        return diagnostics;
    }

    private void onClientTick(ClientTickEvent.Post event) {
        if (finished) {
            return;
        }
        Minecraft mc = Minecraft.getInstance();
        ClientDiagnostics diag = ensureDiagnostics();
        Screen curScreen = currentScreen(mc);
        Object curOverlay = currentOverlay(mc);
        String screen = curScreen == null ? "" : curScreen.getClass().getName();
        String overlay = curOverlay == null ? "" : curOverlay.getClass().getName();
        boolean hasWorld = mc.level != null;
        boolean hasPlayer = mc.player != null;

        if (curOverlay != null) {
            diag.enter("resource_loading");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) {
                finishFailed(mc, "client_resource_loading_timeout", "resource overlay exceeded deadline");
            }
            return;
        }

        if (curScreen instanceof AccessibilityOnboardingScreen onboarding) {
            diag.enter("onboarding");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) {
                finishFailed(mc, "client_onboarding_timeout", "onboarding screen exceeded deadline");
                return;
            }
            if (!onboardingClosed) {
                onboardingClosed = true;
                onboarding.onClose();
            } else {
                onboardingTicks++;
                if (onboardingTicks > 80) {
                    showScreen(mc, new TitleScreen());
                }
            }
            return;
        }

        if (curScreen instanceof TitleScreen) {
            diag.enter("title");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) {
                finishFailed(mc, "client_title_timeout", "title screen settle exceeded deadline");
                return;
            }
            titleTicks++;
            if (titleTicks >= 5) {
                runTitleProbe(mc, diag, screen, overlay, hasWorld, hasPlayer);
            }
            return;
        }

        if (curScreen != null) {
            diag.fail("unexpected_startup_screen", "unexpected client screen: " + screen, screen, overlay, hasWorld, hasPlayer);
            finishFailed(mc, "unexpected_startup_screen", "unexpected client screen: " + screen);
            return;
        }

        diag.observe(screen, overlay, hasWorld, hasPlayer);
        if (diag.stopped()) {
            finishFailed(mc, "client_startup_timeout", "client did not reach TitleScreen before timeout");
        }
    }

    private void runTitleProbe(
        Minecraft mc,
        ClientDiagnostics diag,
        String screen,
        String overlay,
        boolean hasWorld,
        boolean hasPlayer
    ) {
        finished = true;
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = ModPortProbeMod.CAPTURED_NONCE;
        Set<String> expectedMods = ModPortProbeMod.splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        List<Map<String, String>> errors = new ArrayList<>();
        Map<String, Integer> exercisedCounts = new LinkedHashMap<>();

        diag.enter("characterization");
        try {
            ModPortProbeMod.probeModList(expectedMods, loadedMods, missingMods);
            int itemsTested = ModPortProbeMod.probeItemsTitleSafe(expectedMods, errors);
            int tabsTested = ModPortProbeMod.probeCreativeTabsTitleSafe(expectedMods, errors);
            exercisedCounts.put("items", itemsTested);
            exercisedCounts.put("creative_tabs", tabsTested);
            probeMenusAndScreens(mc, expectedMods, exercisedCounts, errors);
            Map<String, List<String>> runtimeRegistries = ModPortProbeMod.collectRuntimeRegistries(expectedMods);
            diag.completedTest("neoforge_client_probe");
            diag.enter("finished");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            boolean ok = missingMods.isEmpty() && errors.isEmpty() && !diag.stopped();
            ModPortProbeMod.emitReport("client", executionId, nonce, ok, true, loadedMods, missingMods,
                    runtimeRegistries, exercisedCounts, errors);
        } catch (Throwable fatal) {
            ModPortProbeMod.addError(errors, "client", ModPortProbeMod.PROBE_MOD_ID, "title_probe", fatal);
            ModPortProbeMod.emitReport("client", executionId, nonce, false, true, loadedMods, missingMods,
                    Map.of(), exercisedCounts, errors);
        } finally {
            mc.stop();
        }
    }

    private static void probeMenusAndScreens(
        Minecraft mc,
        Set<String> expectedMods,
        Map<String, Integer> exercisedCounts,
        List<Map<String, String>> errors
    ) {
        int menusChecked = 0;
        int screensLaidOut = 0;
        int[][] resolutions = new int[][] {{427, 240}, {960, 540}};

        for (MenuType<?> menuType : BuiltInRegistries.MENU) {
            var key = BuiltInRegistries.MENU.getKey(menuType);
            if (key == null || !ModPortProbeMod.matchesNamespaces(key.getNamespace(), expectedMods)) {
                continue;
            }
            menusChecked++;
            Inventory dummyInv = new Inventory(null, new EntityEquipment());
            Screen screen = createScreenForMenuType(mc, menuType, dummyInv, Component.literal(key.toString()),
                    key.toString(), errors);
            if (screen == null) {
                continue;
            }
            try {
                for (int r = 0; r < resolutions.length; r++) {
                    int w = resolutions[r][0];
                    int h = resolutions[r][1];
                    if (r == 0) {
                        screen.init(w, h);
                    } else {
                        screen.resize(w, h);
                    }
                    verifyScreenLayoutAndRender(mc, screen, key.toString(), w, h, errors);
                }
                screensLaidOut++;
            } catch (Throwable exc) {
                if (!(mc.player == null && isMissingPlayerContext(exc))) {
                    ModPortProbeMod.addError(errors, "menu_screen", key.toString(), "layout_probe", exc);
                }
            } finally {
                try {
                    screen.removed();
                } catch (Throwable ignored) {
                }
            }
        }

        exercisedCounts.put("menus", menusChecked);
        exercisedCounts.put("screens_laid_out", screensLaidOut);
    }

    private static <M extends AbstractContainerMenu> Screen createScreenForMenuType(
        Minecraft mc,
        MenuType<M> menuType,
        Inventory inv,
        Component title,
        String menuId,
        List<Map<String, String>> errors
    ) {
        MenuScreens.ScreenConstructor<?, ?> factory;
        try {
            factory = lookupScreenConstructor(menuType);
        } catch (Throwable exc) {
            ModPortProbeMod.addError(errors, "menu", menuId, "screen_binding", exc);
            return null;
        }
        if (factory == null) {
            ModPortProbeMod.addError(errors, "menu", menuId, "screen_binding",
                    new IllegalStateException("MenuType has no registered MenuScreens ScreenConstructor"));
            return null;
        }
        M menu;
        try {
            menu = menuType.create(1, inv);
            if (menu == null) {
                ModPortProbeMod.addError(errors, "menu", menuId, "menu_instantiate",
                        new IllegalStateException("MenuType.create returned null"));
                return null;
            }
        } catch (UnsupportedOperationException needsNetworkData) {
            return null;
        } catch (Throwable exc) {
            if (mc.player == null && isMissingPlayerContext(exc)) {
                return null;
            }
            ModPortProbeMod.addError(errors, "menu", menuId, "menu_instantiate", exc);
            return null;
        }
        try {
            return invokeScreenConstructor(factory, menu, inv, title);
        } catch (Throwable exc) {
            if (mc.player == null && isMissingPlayerContext(exc)) {
                return null;
            }
            ModPortProbeMod.addError(errors, "menu_screen", menuId, "screen_instantiate", exc);
            return null;
        }
    }

    // MenuScreens exposes Optional getScreenFactory through 26.3 and a public nullable getConstructor from 26.4.
    private static MenuScreens.ScreenConstructor<?, ?> lookupScreenConstructor(MenuType<?> menuType) throws Throwable {
        Object found;
        try {
            found = invokeStatic(MenuScreens.class, "getScreenFactory", menuType);
            found = found instanceof java.util.Optional<?> opt ? opt.orElse(null) : found;
        } catch (NoSuchMethodException absent) {
            found = invokeStatic(MenuScreens.class, "getConstructor", menuType);
        }
        return found instanceof MenuScreens.ScreenConstructor<?, ?> ctor ? ctor : null;
    }

    private static Object invokeStatic(Class<?> owner, String name, MenuType<?> arg) throws Throwable {
        Method method = owner.getMethod(name, MenuType.class);
        try {
            return method.invoke(null, arg);
        } catch (java.lang.reflect.InvocationTargetException wrapped) {
            throw wrapped.getCause();
        }
    }

    private static boolean isWidgetVisible(AbstractWidget wgt) {
        try {
            return (Boolean) AbstractWidget.class.getMethod("isVisible").invoke(wgt);
        } catch (NoSuchMethodException absent) {
        } catch (Throwable ignored) {
            return true;
        }
        try {
            Field f = AbstractWidget.class.getDeclaredField("visible");
            f.setAccessible(true);
            return f.getBoolean(wgt);
        } catch (Throwable ignored) {
            return true;
        }
    }

    // Screen.extractRenderState takes (graphics, mouseX, mouseY, partialTick) through 26.3 and (graphics) from 26.4.
    private static void extractScreenRenderState(Screen screen, GuiGraphicsExtractor extractor, int mouseX, int mouseY)
            throws Throwable {
        try {
            Method method;
            Object[] args;
            try {
                method = Screen.class.getMethod("extractRenderState", GuiGraphicsExtractor.class, int.class, int.class, float.class);
                args = new Object[] {extractor, mouseX, mouseY, 0.0F};
            } catch (NoSuchMethodException absent) {
                method = Screen.class.getMethod("extractRenderState", GuiGraphicsExtractor.class);
                args = new Object[] {extractor};
            }
            method.invoke(screen, args);
        } catch (java.lang.reflect.InvocationTargetException wrapped) {
            throw wrapped.getCause();
        }
    }

    @SuppressWarnings({"unchecked", "rawtypes"})
    private static Screen invokeScreenConstructor(
        MenuScreens.ScreenConstructor ctor,
        AbstractContainerMenu menu,
        Inventory inv,
        Component title
    ) {
        return ctor.create(menu, inv, title);
    }

    private static void verifyScreenLayoutAndRender(
        Minecraft mc,
        Screen screen,
        String menuId,
        int w,
        int h,
        List<Map<String, String>> errors
    ) {
        Set<AbstractWidget> widgets = Collections.newSetFromMap(new IdentityHashMap<>());
        for (GuiEventListener listener : screen.children()) {
            collectWidget(listener, widgets);
        }
        for (Renderable renderable : screen.renderables) {
            collectWidget(renderable, widgets);
        }

        List<AbstractWidget> interactive = new ArrayList<>();
        for (AbstractWidget wgt : widgets) {
            if (!isWidgetVisible(wgt)) {
                continue;
            }
            int wx = wgt.getX();
            int wy = wgt.getY();
            int ww = wgt.getWidth();
            int wh = wgt.getHeight();
            if (ww <= 0 || wh <= 0 || wx < 0 || wy < 0 || wx + ww > w || wy + wh > h) {
                ModPortProbeMod.addError(errors, "menu_screen", menuId, "widget_bounds",
                        new IllegalStateException("Widget " + wgt.getClass().getSimpleName()
                                + " out of bounds [" + wx + "," + wy + "," + ww + "x" + wh + "] in " + w + "x" + h));
            }
            if (!(wgt instanceof AbstractStringWidget)) {
                interactive.add(wgt);
            }
        }

        for (int i = 0; i < interactive.size(); i++) {
            AbstractWidget a = interactive.get(i);
            for (int j = i + 1; j < interactive.size(); j++) {
                AbstractWidget b = interactive.get(j);
                int ix = Math.min(a.getX() + a.getWidth(), b.getX() + b.getWidth()) - Math.max(a.getX(), b.getX());
                int iy = Math.min(a.getY() + a.getHeight(), b.getY() + b.getHeight()) - Math.max(a.getY(), b.getY());
                if (ix > 0 && iy > 0) {
                    ModPortProbeMod.addError(errors, "menu_screen", menuId, "widget_overlap",
                            new IllegalStateException("Overlapping interactive widgets in " + w + "x" + h + ": "
                                    + a.getClass().getSimpleName() + " and " + b.getClass().getSimpleName()));
                }
            }
        }

        if (screen instanceof AbstractContainerScreen<?> acs) {
            List<Slot> activeSlots = new ArrayList<>();
            int guiLeft = containerGuiCoord(acs, "getGuiLeft", "leftPos");
            int guiTop = containerGuiCoord(acs, "getGuiTop", "topPos");
            for (Slot slot : acs.getMenu().slots) {
                if (!slot.isActive()) {
                    continue;
                }
                activeSlots.add(slot);
                int sx = guiLeft + slot.x;
                int sy = guiTop + slot.y;
                if (sx < 0 || sy < 0 || sx + 16 > w || sy + 16 > h) {
                    ModPortProbeMod.addError(errors, "menu_screen", menuId, "slot_bounds",
                            new IllegalStateException("Slot index " + slot.index
                                    + " out of bounds [" + sx + "," + sy + "] in " + w + "x" + h));
                }
            }
            for (int i = 0; i < activeSlots.size(); i++) {
                Slot a = activeSlots.get(i);
                for (int j = i + 1; j < activeSlots.size(); j++) {
                    Slot b = activeSlots.get(j);
                    if (Math.abs(a.x - b.x) < 16 && Math.abs(a.y - b.y) < 16) {
                        ModPortProbeMod.addError(errors, "menu_screen", menuId, "slot_overlap",
                                new IllegalStateException("Overlapping active slots " + a.index + " and " + b.index));
                    }
                }
            }
        }

        try {
            var focusPath = screen.nextFocusPath(new FocusNavigationEvent.TabNavigation(true));
            if (focusPath != null) {
                screen.clearFocus();
            }
        } catch (Throwable exc) {
            ModPortProbeMod.addError(errors, "menu_screen", menuId, "focus_navigation", exc);
        }

        try {
            GuiGraphicsExtractor extractor = new GuiGraphicsExtractor(mc, new GuiRenderState(), w / 2, h / 2);
            extractScreenRenderState(screen, extractor, w / 2, h / 2);
        } catch (Throwable exc) {
            if (!(mc.player == null && isMissingPlayerContext(exc))) {
                ModPortProbeMod.addError(errors, "menu_screen", menuId, "render_smoke", exc);
            }
        }
    }

    private static Screen currentScreen(Minecraft mc) {
        if (mc == null) {
            return null;
        }
        try {
            Object val = mc.getClass().getField("screen").get(mc);
            return val instanceof Screen s ? s : null;
        } catch (NoSuchFieldException ignored) {
        } catch (Throwable ignored) {
            return null;
        }
        try {
            Object gui = mc.getClass().getField("gui").get(mc);
            if (gui != null) {
                Object val = gui.getClass().getMethod("screen").invoke(gui);
                return val instanceof Screen s ? s : null;
            }
        } catch (Throwable ignored) {
        }
        return null;
    }

    private static Object currentOverlay(Minecraft mc) {
        if (mc == null) {
            return null;
        }
        try {
            return mc.getClass().getMethod("getOverlay").invoke(mc);
        } catch (NoSuchMethodException ignored) {
        } catch (Throwable ignored) {
            return null;
        }
        try {
            Object gui = mc.getClass().getField("gui").get(mc);
            if (gui != null) {
                return gui.getClass().getMethod("overlay").invoke(gui);
            }
        } catch (Throwable ignored) {
        }
        return null;
    }

    private static void showScreen(Minecraft mc, Screen next) {
        if (mc == null) {
            return;
        }
        try {
            mc.getClass().getMethod("setScreen", Screen.class).invoke(mc, next);
            return;
        } catch (NoSuchMethodException ignored) {
        } catch (Throwable ignored) {
            return;
        }
        try {
            Object gui = mc.getClass().getField("gui").get(mc);
            if (gui != null) {
                gui.getClass().getMethod("setScreen", Screen.class).invoke(gui, next);
            }
        } catch (Throwable ignored) {
        }
    }

    private static int containerGuiCoord(AbstractContainerScreen<?> acs, String getterName, String fieldName) {
        try {
            Object val = acs.getClass().getMethod(getterName).invoke(acs);
            if (val instanceof Number n) {
                return n.intValue();
            }
        } catch (NoSuchMethodException ignored) {
        } catch (Throwable ignored) {
            return 0;
        }
        try {
            Field f = AbstractContainerScreen.class.getDeclaredField(fieldName);
            f.setAccessible(true);
            return f.getInt(acs);
        } catch (Throwable ignored) {
            return 0;
        }
    }

    private static void collectWidget(Object obj, Set<AbstractWidget> out) {
        if (obj instanceof AbstractWidget aw) {
            out.add(aw);
            return;
        }
        if (obj instanceof LayoutElement le) {
            le.visitWidgets(out::add);
        }
    }

    private static boolean isMissingPlayerContext(Throwable exc) {
        for (Throwable cur = exc; cur != null; cur = cur.getCause()) {
            if (cur instanceof NullPointerException) {
                String msg = cur.getMessage();
                if (msg != null) {
                    String lower = msg.toLowerCase(Locale.ROOT);
                    if (lower.contains(".player") || lower.contains("\"player\"")
                            || lower.contains(".level") || lower.contains("\"level\"")
                            || lower.contains("connection") || lower.contains("gamemode")) {
                        return true;
                    }
                }
            }
        }
        return false;
    }

    private void finishFailed(Minecraft mc, String code, String message) {
        finished = true;
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = ModPortProbeMod.CAPTURED_NONCE;
        Set<String> expectedMods = ModPortProbeMod.splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        try {
            ModPortProbeMod.probeModList(expectedMods, loadedMods, missingMods);
        } catch (Throwable ignored) {
        }
        List<Map<String, String>> errors = new ArrayList<>();
        ModPortProbeMod.addError(errors, "client", ModPortProbeMod.PROBE_MOD_ID, code,
                new IllegalStateException(message));
        ModPortProbeMod.emitReport("client", executionId, nonce, false, false, loadedMods, missingMods,
                Map.of(), Map.of(), errors);
        mc.stop();
    }
}
"""

_RESOURCE_ERROR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("datapack_load_failure", re.compile(r"Failed to load datapack|Couldn't parse data file|Failed to reload data packs", re.IGNORECASE)),
    ("recipe_parse_error", re.compile(r"Parsing error loading recipe", re.IGNORECASE)),
    ("loot_table_parse_error", re.compile(r"Parsing error loading loot table", re.IGNORECASE)),
    ("advancement_parse_error", re.compile(r"Parsing error loading advancement", re.IGNORECASE)),
    ("tag_missing_reference", re.compile(r"Couldn't load tag .* missing references", re.IGNORECASE)),
    ("model_load_error", re.compile(r"Unable to load model|Missing model for", re.IGNORECASE)),
    ("missing_sound_event", re.compile(r"Missing sound for event|Missing SoundEvent", re.IGNORECASE)),
    (
        "fatal_uncaught_exception",
        re.compile(
            r"Uncaught exception in thread|Crash report saved to|ModLoadingException"
            r"|Failed to create mod instance|Critical injection failure|^\s*Caused by:\s+\S+",
            re.IGNORECASE,
        ),
    ),
)


PROBE_SERVER_JAVA_LEGACY_NEOFORGE = r"""package modport.probe;

import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import net.minecraft.core.BlockPos;
import net.minecraft.core.Registry;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.server.MinecraftServer;
import net.minecraft.world.item.CreativeModeTab;
import net.minecraft.world.item.Item;
import net.minecraft.world.item.ItemStack;
import net.minecraft.world.level.block.Block;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.EntityBlock;
import net.minecraft.world.level.block.entity.BlockEntity;
import net.minecraft.world.level.block.entity.BlockEntityType;
import net.minecraft.world.level.block.state.BlockState;
import net.neoforged.fml.ModList;
import net.neoforged.fml.common.Mod;
import net.neoforged.neoforge.common.NeoForge;
import net.neoforged.neoforge.event.server.ServerStartedEvent;

@Mod("modport_probe")
public final class ModPortProbeMod {
    public static final String PROBE_MOD_ID = "modport_probe";
    static final String CAPTURED_NONCE = consumeNonceProperty();
    private boolean handled;

    private static String consumeNonceProperty() {
        String value = System.getProperty("modport.probe.nonce", "");
        try {
            System.clearProperty("modport.probe.nonce");
        } catch (Throwable ignored) {
        }
        return value;
    }

    public ModPortProbeMod() {
        String side = System.getProperty("modport.probe.side", "");
        if ("server".equals(side)) {
            NeoForge.EVENT_BUS.addListener(this::onServerStarted);
        }
    }

    private void onServerStarted(ServerStartedEvent event) {
        if (handled) return;
        handled = true;
        MinecraftServer server = event.getServer();
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = CAPTURED_NONCE;
        Set<String> expectedMods = splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        List<Map<String, String>> errors = new ArrayList<>();
        Map<String, Integer> exercisedCounts = new LinkedHashMap<>();

        try {
            probeModList(expectedMods, loadedMods, missingMods);
            Map<String, List<String>> runtimeRegistries = collectRuntimeRegistries(expectedMods);
            int[] beRoundTrips = new int[1];
            exercisedCounts.put("blocks", probeBlocks(server, expectedMods, errors, beRoundTrips));
            exercisedCounts.put("block_entities", probeBlockEntities(expectedMods, errors));
            exercisedCounts.put("block_entity_roundtrips", beRoundTrips[0]);
            exercisedCounts.put("items", probeItems(expectedMods, errors));
            exercisedCounts.put("creative_tabs", probeCreativeTabs(expectedMods, errors));
            try {
                server.saveEverything(true, true, true);
            } catch (Throwable exc) {
                addError(errors, "server", "saveEverything", "save", exc);
            }
            boolean ok = missingMods.isEmpty() && errors.isEmpty();
            emitReport("server", executionId, nonce, ok, false, loadedMods, missingMods,
                    runtimeRegistries, exercisedCounts, errors);
        } catch (Throwable fatal) {
            addError(errors, "server", PROBE_MOD_ID, "probe", fatal);
            emitReport("server", executionId, nonce, false, false, loadedMods, missingMods,
                    Collections.emptyMap(), exercisedCounts, errors);
        } finally {
            server.halt(false);
        }
    }

    static Set<String> splitExpectedMods(String raw) {
        Set<String> result = new LinkedHashSet<>();
        if (raw == null || raw.isBlank()) return result;
        for (String token : raw.split(",")) {
            String trimmed = token.trim();
            if (!trimmed.isEmpty() && !PROBE_MOD_ID.equals(trimmed)) result.add(trimmed);
        }
        return result;
    }

    static void probeModList(Set<String> expectedMods, List<String> loadedMods, List<String> missingMods) {
        ModList modList = ModList.get();
        for (String modId : expectedMods) {
            if (modList.isLoaded(modId)) loadedMods.add(modId);
            else missingMods.add(modId);
        }
    }

    static boolean matchesNamespaces(String namespace, Set<String> expectedMods) {
        if (PROBE_MOD_ID.equals(namespace) || "minecraft".equals(namespace) || "neoforge".equals(namespace)) {
            return false;
        }
        return expectedMods.isEmpty() || expectedMods.contains(namespace);
    }

    @SuppressWarnings("unchecked")
    static Map<String, List<String>> collectRuntimeRegistries(Set<String> expectedMods) {
        Map<String, List<String>> out = new LinkedHashMap<>();
        out.put("block", collectIds(BuiltInRegistries.BLOCK, expectedMods));
        out.put("item", collectIds(BuiltInRegistries.ITEM, expectedMods));
        out.put("block_entity_type", collectIds(BuiltInRegistries.BLOCK_ENTITY_TYPE, expectedMods));
        out.put("entity_type", collectIds(BuiltInRegistries.ENTITY_TYPE, expectedMods));
        out.put("menu", collectIds(BuiltInRegistries.MENU, expectedMods));
        out.put("creative_mode_tab", collectIds(BuiltInRegistries.CREATIVE_MODE_TAB, expectedMods));
        out.put("recipe_type", collectIds(BuiltInRegistries.RECIPE_TYPE, expectedMods));
        out.put("recipe_serializer", collectIds(BuiltInRegistries.RECIPE_SERIALIZER, expectedMods));
        try {
            Object dreg = BuiltInRegistries.class.getField("DATA_COMPONENT_TYPE").get(null);
            if (dreg instanceof Registry) out.put("data_component_type", collectIds((Registry<Object>) dreg, expectedMods));
        } catch (Throwable ignored) {}
        out.put("sound_event", collectIds(BuiltInRegistries.SOUND_EVENT, expectedMods));
        out.put("fluid", collectIds(BuiltInRegistries.FLUID, expectedMods));
        return out;
    }

    private static <T> List<String> collectIds(Registry<T> registry, Set<String> expectedMods) {
        List<String> ids = new ArrayList<>();
        for (T entry : registry) {
            Object key = registry.getKey(entry);
            if (key != null) {
                String full = key.toString();
                int idx = full.indexOf(':');
                String ns = idx > 0 ? full.substring(0, idx) : "minecraft";
                if (matchesNamespaces(ns, expectedMods)) ids.add(full);
            }
        }
        Collections.sort(ids);
        return ids;
    }

    private static int probeBlocks(MinecraftServer server, Set<String> expectedMods, List<Map<String, String>> errors, int[] beRoundTrips) {
        var level = server.overworld();
        level.getChunk(0, 0);
        BlockPos pos = new BlockPos(8, 120, 8);
        int count = 0;
        for (Block block : BuiltInRegistries.BLOCK) {
            var key = BuiltInRegistries.BLOCK.getKey(block);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) continue;
            count++;
            try {
                BlockState state = block.defaultBlockState();
                block.getDescriptionId();
                boolean hasValidBe = false;
                if (block instanceof EntityBlock) {
                    for (BlockEntityType<?> t : BuiltInRegistries.BLOCK_ENTITY_TYPE) {
                        if (t.isValid(state)) { hasValidBe = true; break; }
                    }
                    if (!hasValidBe) continue;
                }
                level.setBlock(pos, state, 3);
                if (block instanceof EntityBlock) {
                    BlockEntity be = level.getBlockEntity(pos);
                    if (be == null) {
                        addError(errors, "block_entity", key.toString(), "create",
                                new IllegalStateException("EntityBlock returned null BlockEntity"));
                    } else {
                        beRoundTrips[0]++;
                        try {
                            Object saved = invokeBeSave(be, server);
                            if (!(saved instanceof CompoundTag tag) || tag.isEmpty()) {
                                addError(errors, "block_entity", key.toString(), "save_metadata",
                                        new IllegalStateException("saveWithFullMetadata returned null or empty CompoundTag"));
                            }
                        } catch (Throwable exc) {
                            addError(errors, "block_entity", key.toString(), "save_metadata", exc);
                        }
                    }
                }
            } catch (Throwable exc) {
                addError(errors, "block", key.toString(), "place", exc);
            } finally {
                try { level.removeBlockEntity(pos); } catch (Throwable ignored) {}
                try { level.setBlock(pos, Blocks.AIR.defaultBlockState(), 3); } catch (Throwable ignored) {}
            }
        }
        return count;
    }

    private static Object invokeBeSave(BlockEntity be, MinecraftServer server) throws Exception {
        for (Method m : be.getClass().getMethods()) {
            if ("saveWithFullMetadata".equals(m.getName()) && m.getParameterCount() == 1) {
                return m.invoke(be, server.registryAccess());
            }
        }
        for (Method m : be.getClass().getMethods()) {
            if ("saveWithFullMetadata".equals(m.getName()) && m.getParameterCount() == 0) {
                return m.invoke(be);
            }
        }
        return null;
    }

    private static int probeBlockEntities(Set<String> expectedMods, List<Map<String, String>> errors) {
        int count = 0;
        for (BlockEntityType<?> type : BuiltInRegistries.BLOCK_ENTITY_TYPE) {
            var key = BuiltInRegistries.BLOCK_ENTITY_TYPE.getKey(type);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) continue;
            count++;
            boolean any = false;
            for (Block b : BuiltInRegistries.BLOCK) {
                if (type.isValid(b.defaultBlockState())) { any = true; break; }
            }
            if (!any) {
                addError(errors, "block_entity_type", key.toString(), "valid_blocks",
                        new IllegalStateException("BlockEntityType has no valid registered Block"));
            }
        }
        return count;
    }

    static int probeItems(Set<String> expectedMods, List<Map<String, String>> errors) {
        int count = 0;
        for (Item item : BuiltInRegistries.ITEM) {
            var key = BuiltInRegistries.ITEM.getKey(item);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) continue;
            count++;
            try {
                ItemStack stack = new ItemStack(item);
                if (stack.isEmpty()) {
                    addError(errors, "item", key.toString(), "instantiate",
                            new IllegalStateException("new ItemStack returned empty stack"));
                    continue;
                }
                item.getDescriptionId();
                stack.getHoverName().getString();
            } catch (Throwable exc) {
                addError(errors, "item", key.toString(), "instantiate", exc);
            }
        }
        return count;
    }

    static int probeCreativeTabs(Set<String> expectedMods, List<Map<String, String>> errors) {
        int count = 0;
        for (CreativeModeTab tab : BuiltInRegistries.CREATIVE_MODE_TAB) {
            var key = BuiltInRegistries.CREATIVE_MODE_TAB.getKey(tab);
            if (key == null || !matchesNamespaces(key.getNamespace(), expectedMods)) continue;
            count++;
            try {
                tab.getDisplayName().getString();
            } catch (Throwable exc) {
                addError(errors, "creative_mode_tab", key.toString(), "inspect", exc);
            }
        }
        return count;
    }

    static void addError(List<Map<String, String>> errors, String registry, String id, String phase, Throwable exc) {
        Map<String, String> row = new LinkedHashMap<>();
        row.put("registry", registry == null ? "" : registry);
        row.put("id", id == null ? "" : id);
        row.put("phase", phase == null ? "" : phase);
        row.put("exception", exc == null ? "" : exc.getClass().getName());
        String msg = exc == null || exc.getMessage() == null ? "" : exc.getMessage();
        row.put("message", msg.length() > 512 ? msg.substring(0, 512) : msg);
        errors.add(row);
    }

    static void emitReport(
        String side, String executionId, String nonce, boolean passed, boolean reachedTitle,
        List<String> loadedMods, List<String> missingMods, Map<String, List<String>> runtimeRegistries,
        Map<String, Integer> exercisedCounts, List<Map<String, String>> errors
    ) {
        StringBuilder sb = new StringBuilder();
        sb.append("MODPORT_NEOFORGE_PROBE {\"schema_version\":1,\"kind\":\"neoforge_probe_report\"");
        sb.append(",\"side\":").append(q(side)).append(",\"execution_id\":").append(q(executionId));
        sb.append(",\"nonce\":").append(q(nonce)).append(",\"status\":").append(q(passed ? "passed" : "failed"));
        sb.append(",\"reached_title\":").append(reachedTitle).append(",\"acceptance_evidence\":false");
        sb.append(",\"loaded_mods\":").append(jsonList(loadedMods)).append(",\"missing_mods\":").append(jsonList(missingMods));
        sb.append(",\"runtime_registries\":{");
        boolean fr = true;
        for (Map.Entry<String, List<String>> e : runtimeRegistries.entrySet()) {
            if (!fr) sb.append(',');
            fr = false;
            sb.append(q(e.getKey())).append(':').append(jsonList(e.getValue()));
        }
        sb.append("},\"exercised_counts\":{");
        boolean fc = true;
        for (Map.Entry<String, Integer> e : exercisedCounts.entrySet()) {
            if (!fc) sb.append(',');
            fc = false;
            sb.append(q(e.getKey())).append(':').append(e.getValue());
        }
        sb.append("},\"errors\":[");
        for (int i = 0; i < errors.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append('{');
            boolean ff = true;
            for (Map.Entry<String, String> fld : errors.get(i).entrySet()) {
                if (!ff) sb.append(',');
                ff = false;
                sb.append(q(fld.getKey())).append(':').append(q(fld.getValue()));
            }
            sb.append('}');
        }
        sb.append("]}");
        byte[] reportBytes = (sb.toString() + "\n").getBytes(java.nio.charset.StandardCharsets.UTF_8);
        synchronized (System.out) {
            System.out.flush();
            System.out.write(reportBytes, 0, reportBytes.length);
            System.out.flush();
        }
    }

    static String jsonList(List<String> values) {
        StringBuilder sb = new StringBuilder("[");
        for (int i = 0; i < values.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append(q(values.get(i)));
        }
        return sb.append(']').toString();
    }

    static String q(String value) {
        if (value == null) value = "";
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (c == '"' || c == '\\') sb.append('\\').append(c);
            else if (c < 32) sb.append(String.format("\\u%04x", (int) c));
            else sb.append(c);
        }
        return sb.append('"').toString();
    }
}
"""

PROBE_CLIENT_JAVA_LEGACY_NEOFORGE = r"""package modport.probe;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

import modport.harness.ClientDiagnostics;
import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.screens.AccessibilityOnboardingScreen;
import net.minecraft.client.gui.screens.TitleScreen;
import net.neoforged.api.distmarker.Dist;
import net.neoforged.fml.common.Mod;

@Mod(value = "modport_probe", dist = Dist.CLIENT)
public final class ModPortProbeClient {
    static final String CAPTURED_NONCE = ModPortProbeMod.CAPTURED_NONCE;
    private ClientDiagnostics diagnostics;
    private boolean onboardingClosed;
    private int onboardingTicks;
    private int titleTicks;
    private boolean finished;
    private ScheduledExecutorService poller;

    public ModPortProbeClient() {
        if ("client".equals(System.getProperty("modport.probe.side", ""))) {
            poller = Executors.newSingleThreadScheduledExecutor(r -> {
                Thread t = new Thread(r, "modport-client-probe");
                t.setDaemon(true);
                return t;
            });
            poller.scheduleAtFixedRate(() -> {
                Minecraft mc = Minecraft.getInstance();
                if (mc != null) mc.execute(() -> tick(mc));
            }, 500L, 250L, TimeUnit.MILLISECONDS);
        }
    }

    private ClientDiagnostics ensureDiagnostics() {
        if (diagnostics == null) {
            String execId = System.getProperty("modport.probe.executionId", "probe-client");
            Map<String, Long> deadlines = new HashMap<>();
            deadlines.put("startup", 60_000L);
            deadlines.put("resource_loading", 120_000L);
            deadlines.put("onboarding", 30_000L);
            deadlines.put("title", 30_000L);
            deadlines.put("world_creation", 30_000L);
            deadlines.put("world_ready", 30_000L);
            deadlines.put("characterization", 30_000L);
            deadlines.put("resource_reload", 30_000L);
            deadlines.put("finished", 30_000L);
            diagnostics = new ClientDiagnostics(execId, System.out, 180_000L, deadlines);
        }
        return diagnostics;
    }

    private void tick(Minecraft mc) {
        if (finished) return;
        ClientDiagnostics diag = ensureDiagnostics();
        String screen = mc.screen == null ? "" : mc.screen.getClass().getName();
        String overlay = mc.getOverlay() == null ? "" : mc.getOverlay().getClass().getName();
        boolean hasWorld = mc.level != null;
        boolean hasPlayer = mc.player != null;

        if (mc.getOverlay() != null) {
            diag.enter("resource_loading");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) finishFailed(mc, "client_resource_loading_timeout", "resource overlay exceeded deadline");
            return;
        }
        if (mc.screen instanceof AccessibilityOnboardingScreen onboarding) {
            diag.enter("onboarding");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) {
                finishFailed(mc, "client_onboarding_timeout", "onboarding exceeded deadline");
                return;
            }
            if (!onboardingClosed) {
                onboardingClosed = true;
                onboarding.onClose();
            } else if (++onboardingTicks > 40) {
                mc.setScreen(new TitleScreen());
            }
            return;
        }
        if (mc.screen instanceof TitleScreen) {
            diag.enter("title");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) {
                finishFailed(mc, "client_title_timeout", "title settle exceeded deadline");
                return;
            }
            if (++titleTicks >= 3) runTitleProbe(mc, diag, screen, overlay, hasWorld, hasPlayer);
            return;
        }
        if (mc.screen != null) {
            diag.fail("unexpected_startup_screen", "unexpected client screen: " + screen, screen, overlay, hasWorld, hasPlayer);
            finishFailed(mc, "unexpected_startup_screen", "unexpected client screen: " + screen);
            return;
        }
        diag.observe(screen, overlay, hasWorld, hasPlayer);
        if (diag.stopped()) finishFailed(mc, "client_startup_timeout", "client did not reach TitleScreen");
    }

    private void runTitleProbe(Minecraft mc, ClientDiagnostics diag, String screen, String overlay, boolean hasWorld, boolean hasPlayer) {
        finished = true;
        if (poller != null) poller.shutdownNow();
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = ModPortProbeMod.CAPTURED_NONCE;
        Set<String> expectedMods = ModPortProbeMod.splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        List<Map<String, String>> errors = new ArrayList<>();
        Map<String, Integer> exercisedCounts = new LinkedHashMap<>();
        diag.enter("characterization");
        try {
            ModPortProbeMod.probeModList(expectedMods, loadedMods, missingMods);
            exercisedCounts.put("items", ModPortProbeMod.probeItems(expectedMods, errors));
            exercisedCounts.put("creative_tabs", ModPortProbeMod.probeCreativeTabs(expectedMods, errors));
            Map<String, List<String>> runtimeRegistries = ModPortProbeMod.collectRuntimeRegistries(expectedMods);
            diag.completedTest("neoforge_client_probe");
            diag.enter("finished");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            boolean ok = missingMods.isEmpty() && errors.isEmpty() && !diag.stopped();
            ModPortProbeMod.emitReport("client", executionId, nonce, ok, true, loadedMods, missingMods,
                    runtimeRegistries, exercisedCounts, errors);
        } catch (Throwable fatal) {
            ModPortProbeMod.addError(errors, "client", ModPortProbeMod.PROBE_MOD_ID, "title_probe", fatal);
            ModPortProbeMod.emitReport("client", executionId, nonce, false, true, loadedMods, missingMods,
                    Collections.emptyMap(), exercisedCounts, errors);
        } finally {
            mc.stop();
        }
    }

    private void finishFailed(Minecraft mc, String code, String message) {
        finished = true;
        if (poller != null) poller.shutdownNow();
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = ModPortProbeMod.CAPTURED_NONCE;
        Set<String> expectedMods = ModPortProbeMod.splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        try { ModPortProbeMod.probeModList(expectedMods, loadedMods, missingMods); } catch (Throwable ignored) {}
        List<Map<String, String>> errors = new ArrayList<>();
        ModPortProbeMod.addError(errors, "client", ModPortProbeMod.PROBE_MOD_ID, code, new IllegalStateException(message));
        ModPortProbeMod.emitReport("client", executionId, nonce, false, false, loadedMods, missingMods,
                Collections.emptyMap(), Collections.emptyMap(), errors);
        mc.stop();
    }
}
"""

PROBE_FABRIC_MOD_JSON = """{
  "schemaVersion": 1,
  "id": "modport_probe",
  "version": "1.0.0",
  "name": "ModPort Generic Probe",
  "environment": "*",
  "entrypoints": {
    "main": ["modport.probe.ModPortProbeMod"],
    "client": ["modport.probe.ModPortProbeClient"]
  },
  "depends": {
    "fabricloader": ">=0.12.0"
  }
}
"""

PROBE_FABRIC_SERVER_JAVA = r"""package modport.probe;

import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

import net.fabricmc.api.ModInitializer;
import net.fabricmc.loader.api.FabricLoader;

public final class ModPortProbeMod implements ModInitializer {
    public static final String PROBE_MOD_ID = "modport_probe";
    static final String CAPTURED_NONCE = consumeNonceProperty();
    private boolean handled;
    private ScheduledExecutorService serverWatcher;

    private static String consumeNonceProperty() {
        String value = System.getProperty("modport.probe.nonce", "");
        try {
            System.clearProperty("modport.probe.nonce");
        } catch (Throwable ignored) {
        }
        return value;
    }

    @Override
    public void onInitialize() {
        if (!"server".equals(System.getProperty("modport.probe.side", ""))) {
            return;
        }
        serverWatcher = Executors.newSingleThreadScheduledExecutor(r -> {
            Thread t = new Thread(r, "modport-fabric-server-probe");
            t.setDaemon(true);
            return t;
        });
        serverWatcher.scheduleAtFixedRate(this::pollServerReady, 1500L, 1000L, TimeUnit.MILLISECONDS);
    }

    private void pollServerReady() {
        if (handled) return;
        for (Thread th : Thread.getAllStackTraces().keySet()) {
            if ("Server thread".equals(th.getName()) && th.isAlive()) {
                handled = true;
                if (serverWatcher != null) serverWatcher.shutdownNow();
                runServerReport();
                return;
            }
        }
    }

    private void runServerReport() {
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = CAPTURED_NONCE;
        Set<String> expectedMods = splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        List<Map<String, String>> errors = new ArrayList<>();
        Map<String, Integer> exercisedCounts = new LinkedHashMap<>();
        try {
            probeModList(expectedMods, loadedMods, missingMods);
            Map<String, List<String>> runtimeRegistries = collectRuntimeRegistries(expectedMods);
            exercisedCounts.put("blocks", runtimeRegistries.getOrDefault("block", Collections.emptyList()).size());
            exercisedCounts.put("items", runtimeRegistries.getOrDefault("item", Collections.emptyList()).size());
            exercisedCounts.put("creative_tabs", runtimeRegistries.getOrDefault("creative_mode_tab", Collections.emptyList()).size());
            boolean ok = missingMods.isEmpty() && errors.isEmpty();
            emitReport("server", executionId, nonce, ok, false, loadedMods, missingMods,
                    runtimeRegistries, exercisedCounts, errors);
        } catch (Throwable fatal) {
            addError(errors, "server", PROBE_MOD_ID, "probe", fatal);
            emitReport("server", executionId, nonce, false, false, loadedMods, missingMods,
                    Collections.emptyMap(), exercisedCounts, errors);
        } finally {
            System.exit(0);
        }
    }

    static Set<String> splitExpectedMods(String raw) {
        Set<String> result = new LinkedHashSet<>();
        if (raw == null || raw.trim().isEmpty()) return result;
        for (String token : raw.split(",")) {
            String trimmed = token.trim();
            if (!trimmed.isEmpty() && !PROBE_MOD_ID.equals(trimmed)) result.add(trimmed);
        }
        return result;
    }

    static void probeModList(Set<String> expectedMods, List<String> loadedMods, List<String> missingMods) {
        FabricLoader loader = FabricLoader.getInstance();
        for (String modId : expectedMods) {
            if (loader.isModLoaded(modId)) loadedMods.add(modId);
            else missingMods.add(modId);
        }
    }

    static boolean matchesNamespaces(String namespace, Set<String> expectedMods) {
        if (PROBE_MOD_ID.equals(namespace) || "minecraft".equals(namespace) || "fabric".equals(namespace) || namespace.startsWith("fabric-")) {
            return false;
        }
        return expectedMods.isEmpty() || expectedMods.contains(namespace);
    }

    static Map<String, List<String>> collectRuntimeRegistries(Set<String> expectedMods) {
        Map<String, List<String>> out = new LinkedHashMap<>();
        String[][] mappings = new String[][] {
            {"block", "BLOCK"},
            {"item", "ITEM"},
            {"block_entity_type", "BLOCK_ENTITY_TYPE"},
            {"entity_type", "ENTITY_TYPE"},
            {"menu", "MENU"},
            {"creative_mode_tab", "CREATIVE_MODE_TAB"},
            {"recipe_type", "RECIPE_TYPE"},
            {"recipe_serializer", "RECIPE_SERIALIZER"},
            {"sound_event", "SOUND_EVENT"},
            {"fluid", "FLUID"},
        };
        Class<?> regHolder = null;
        for (String clsName : new String[] {
            "net.minecraft.core.registries.BuiltInRegistries",
            "net.minecraft.core.Registry",
            "net.minecraft.util.registry.Registry",
        }) {
            try {
                regHolder = Class.forName(clsName);
                break;
            } catch (Throwable ignored) {}
        }
        for (String[] pair : mappings) {
            List<String> ids = new ArrayList<>();
            if (regHolder != null) {
                try {
                    Field f = regHolder.getField(pair[1]);
                    Object regObj = f.get(null);
                    if (regObj instanceof Iterable<?>) {
                        Method getKey = regObj.getClass().getMethod("getKey", Object.class);
                        for (Object entry : (Iterable<?>) regObj) {
                            Object key = getKey.invoke(regObj, entry);
                            if (key != null) {
                                String full = key.toString();
                                int idx = full.indexOf(':');
                                String ns = idx > 0 ? full.substring(0, idx) : "minecraft";
                                if (matchesNamespaces(ns, expectedMods)) ids.add(full);
                            }
                        }
                    }
                } catch (Throwable ignored) {}
            }
            Collections.sort(ids);
            out.put(pair[0], ids);
        }
        return out;
    }

    static void addError(List<Map<String, String>> errors, String registry, String id, String phase, Throwable exc) {
        Map<String, String> row = new LinkedHashMap<>();
        row.put("registry", registry == null ? "" : registry);
        row.put("id", id == null ? "" : id);
        row.put("phase", phase == null ? "" : phase);
        row.put("exception", exc == null ? "" : exc.getClass().getName());
        String msg = exc == null || exc.getMessage() == null ? "" : exc.getMessage();
        row.put("message", msg.length() > 512 ? msg.substring(0, 512) : msg);
        errors.add(row);
    }

    static void emitReport(
        String side, String executionId, String nonce, boolean passed, boolean reachedTitle,
        List<String> loadedMods, List<String> missingMods, Map<String, List<String>> runtimeRegistries,
        Map<String, Integer> exercisedCounts, List<Map<String, String>> errors
    ) {
        StringBuilder sb = new StringBuilder();
        sb.append("MODPORT_NEOFORGE_PROBE {\"schema_version\":1,\"kind\":\"neoforge_probe_report\"");
        sb.append(",\"side\":").append(q(side)).append(",\"execution_id\":").append(q(executionId));
        sb.append(",\"nonce\":").append(q(nonce)).append(",\"status\":").append(q(passed ? "passed" : "failed"));
        sb.append(",\"reached_title\":").append(reachedTitle).append(",\"acceptance_evidence\":false");
        sb.append(",\"loaded_mods\":").append(jsonList(loadedMods)).append(",\"missing_mods\":").append(jsonList(missingMods));
        sb.append(",\"runtime_registries\":{");
        boolean fr = true;
        for (Map.Entry<String, List<String>> e : runtimeRegistries.entrySet()) {
            if (!fr) sb.append(',');
            fr = false;
            sb.append(q(e.getKey())).append(':').append(jsonList(e.getValue()));
        }
        sb.append("},\"exercised_counts\":{");
        boolean fc = true;
        for (Map.Entry<String, Integer> e : exercisedCounts.entrySet()) {
            if (!fc) sb.append(',');
            fc = false;
            sb.append(q(e.getKey())).append(':').append(e.getValue());
        }
        sb.append("},\"errors\":[");
        for (int i = 0; i < errors.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append('{');
            boolean ff = true;
            for (Map.Entry<String, String> fld : errors.get(i).entrySet()) {
                if (!ff) sb.append(',');
                ff = false;
                sb.append(q(fld.getKey())).append(':').append(q(fld.getValue()));
            }
            sb.append('}');
        }
        sb.append("]}");
        byte[] reportBytes = (sb.toString() + "\n").getBytes(java.nio.charset.StandardCharsets.UTF_8);
        synchronized (System.out) {
            System.out.flush();
            System.out.write(reportBytes, 0, reportBytes.length);
            System.out.flush();
        }
    }

    static String jsonList(List<String> values) {
        StringBuilder sb = new StringBuilder("[");
        for (int i = 0; i < values.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append(q(values.get(i)));
        }
        return sb.append(']').toString();
    }

    static String q(String value) {
        if (value == null) value = "";
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (c == '"' || c == '\\') sb.append('\\').append(c);
            else if (c < 32) sb.append(String.format("\\u%04x", (int) c));
            else sb.append(c);
        }
        return sb.append('"').toString();
    }
}
"""

PROBE_FABRIC_CLIENT_JAVA = r"""package modport.probe;

import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

import modport.harness.ClientDiagnostics;
import net.fabricmc.api.ClientModInitializer;
import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.screens.AccessibilityOnboardingScreen;
import net.minecraft.client.gui.screens.Screen;
import net.minecraft.client.gui.screens.TitleScreen;

public final class ModPortProbeClient implements ClientModInitializer {
    static final String CAPTURED_NONCE = ModPortProbeMod.CAPTURED_NONCE;
    private ClientDiagnostics diagnostics;
    private boolean onboardingClosed;
    private int onboardingTicks;
    private int titleTicks;
    private boolean finished;
    private ScheduledExecutorService poller;

    @Override
    public void onInitializeClient() {
        if (!"client".equals(System.getProperty("modport.probe.side", ""))) {
            return;
        }
        poller = Executors.newSingleThreadScheduledExecutor(r -> {
            Thread t = new Thread(r, "modport-fabric-client-probe");
            t.setDaemon(true);
            return t;
        });
        poller.scheduleAtFixedRate(() -> {
            Minecraft mc = Minecraft.getInstance();
            if (mc != null) mc.execute(() -> tick(mc));
        }, 500L, 250L, TimeUnit.MILLISECONDS);
    }

    private ClientDiagnostics ensureDiagnostics() {
        if (diagnostics == null) {
            String execId = System.getProperty("modport.probe.executionId", "probe-client");
            Map<String, Long> deadlines = new HashMap<>();
            deadlines.put("startup", 60_000L);
            deadlines.put("resource_loading", 120_000L);
            deadlines.put("onboarding", 30_000L);
            deadlines.put("title", 30_000L);
            deadlines.put("world_creation", 30_000L);
            deadlines.put("world_ready", 30_000L);
            deadlines.put("characterization", 30_000L);
            deadlines.put("resource_reload", 30_000L);
            deadlines.put("finished", 30_000L);
            diagnostics = new ClientDiagnostics(execId, System.out, 180_000L, deadlines);
        }
        return diagnostics;
    }

    private void tick(Minecraft mc) {
        if (finished) return;
        ClientDiagnostics diag = ensureDiagnostics();
        Screen curScreen = currentScreen(mc);
        Object curOverlay = currentOverlay(mc);
        String screen = curScreen == null ? "" : curScreen.getClass().getName();
        String overlay = curOverlay == null ? "" : curOverlay.getClass().getName();
        boolean hasWorld = mc.level != null;
        boolean hasPlayer = mc.player != null;

        if (curOverlay != null) {
            diag.enter("resource_loading");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) finishFailed(mc, "client_resource_loading_timeout", "resource overlay exceeded deadline");
            return;
        }
        if (curScreen instanceof AccessibilityOnboardingScreen) {
            diag.enter("onboarding");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) {
                finishFailed(mc, "client_onboarding_timeout", "onboarding exceeded deadline");
                return;
            }
            if (!onboardingClosed) {
                onboardingClosed = true;
                ((AccessibilityOnboardingScreen) curScreen).onClose();
            } else if (++onboardingTicks > 40) {
                showScreen(mc, new TitleScreen());
            }
            return;
        }
        if (curScreen instanceof TitleScreen) {
            diag.enter("title");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) {
                finishFailed(mc, "client_title_timeout", "title settle exceeded deadline");
                return;
            }
            if (++titleTicks >= 3) runTitleProbe(mc, diag, screen, overlay, hasWorld, hasPlayer);
            return;
        }
        if (curScreen != null) {
            diag.fail("unexpected_startup_screen", "unexpected client screen: " + screen, screen, overlay, hasWorld, hasPlayer);
            finishFailed(mc, "unexpected_startup_screen", "unexpected client screen: " + screen);
            return;
        }
        diag.observe(screen, overlay, hasWorld, hasPlayer);
        if (diag.stopped()) finishFailed(mc, "client_startup_timeout", "client did not reach TitleScreen");
    }

    private static Screen currentScreen(Minecraft mc) {
        if (mc == null) return null;
        try {
            Object val = mc.getClass().getField("screen").get(mc);
            return val instanceof Screen ? (Screen) val : null;
        } catch (NoSuchFieldException ignored) {
        } catch (Throwable ignored) {
            return null;
        }
        try {
            Object gui = mc.getClass().getField("gui").get(mc);
            if (gui != null) {
                Object val = gui.getClass().getMethod("screen").invoke(gui);
                return val instanceof Screen ? (Screen) val : null;
            }
        } catch (Throwable ignored) {}
        return null;
    }

    private static Object currentOverlay(Minecraft mc) {
        if (mc == null) return null;
        try {
            return mc.getClass().getMethod("getOverlay").invoke(mc);
        } catch (NoSuchMethodException ignored) {
        } catch (Throwable ignored) {
            return null;
        }
        try {
            Object gui = mc.getClass().getField("gui").get(mc);
            if (gui != null) return gui.getClass().getMethod("overlay").invoke(gui);
        } catch (Throwable ignored) {}
        return null;
    }

    private static void showScreen(Minecraft mc, Screen next) {
        if (mc == null) return;
        try {
            mc.getClass().getMethod("setScreen", Screen.class).invoke(mc, next);
            return;
        } catch (NoSuchMethodException ignored) {
        } catch (Throwable ignored) {
            return;
        }
        try {
            Object gui = mc.getClass().getField("gui").get(mc);
            if (gui != null) gui.getClass().getMethod("setScreen", Screen.class).invoke(gui, next);
        } catch (Throwable ignored) {}
    }

    private void runTitleProbe(Minecraft mc, ClientDiagnostics diag, String screen, String overlay, boolean hasWorld, boolean hasPlayer) {
        finished = true;
        if (poller != null) poller.shutdownNow();
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = ModPortProbeMod.CAPTURED_NONCE;
        Set<String> expectedMods = ModPortProbeMod.splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        List<Map<String, String>> errors = new ArrayList<>();
        Map<String, Integer> exercisedCounts = new LinkedHashMap<>();
        diag.enter("characterization");
        try {
            ModPortProbeMod.probeModList(expectedMods, loadedMods, missingMods);
            Map<String, List<String>> runtimeRegistries = ModPortProbeMod.collectRuntimeRegistries(expectedMods);
            exercisedCounts.put("items", runtimeRegistries.getOrDefault("item", Collections.emptyList()).size());
            exercisedCounts.put("creative_tabs", runtimeRegistries.getOrDefault("creative_mode_tab", Collections.emptyList()).size());
            diag.completedTest("fabric_client_probe");
            diag.enter("finished");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            boolean ok = missingMods.isEmpty() && errors.isEmpty() && !diag.stopped();
            ModPortProbeMod.emitReport("client", executionId, nonce, ok, true, loadedMods, missingMods,
                    runtimeRegistries, exercisedCounts, errors);
        } catch (Throwable fatal) {
            ModPortProbeMod.addError(errors, "client", ModPortProbeMod.PROBE_MOD_ID, "title_probe", fatal);
            ModPortProbeMod.emitReport("client", executionId, nonce, false, true, loadedMods, missingMods,
                    Collections.emptyMap(), exercisedCounts, errors);
        } finally {
            mc.stop();
        }
    }

    private void finishFailed(Minecraft mc, String code, String message) {
        finished = true;
        if (poller != null) poller.shutdownNow();
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = ModPortProbeMod.CAPTURED_NONCE;
        Set<String> expectedMods = ModPortProbeMod.splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        try { ModPortProbeMod.probeModList(expectedMods, loadedMods, missingMods); } catch (Throwable ignored) {}
        List<Map<String, String>> errors = new ArrayList<>();
        ModPortProbeMod.addError(errors, "client", ModPortProbeMod.PROBE_MOD_ID, code, new IllegalStateException(message));
        ModPortProbeMod.emitReport("client", executionId, nonce, false, false, loadedMods, missingMods,
                Collections.emptyMap(), Collections.emptyMap(), errors);
        mc.stop();
    }
}
"""

PROBE_FORGE_MODS_TOML = """modLoader="javafml"
loaderVersion="[1,)"
license="MIT"

[[mods]]
modId="modport_probe"
version="1.0.0"
displayName="ModPort Generic Probe"
description='''
Host-owned generic startup and registry hard-gate probe for Forge.
'''
"""

PROBE_FORGE_SERVER_JAVA = r"""package modport.probe;

import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

import net.minecraftforge.fml.ModList;
import net.minecraftforge.fml.common.Mod;

@Mod("modport_probe")
public final class ModPortProbeMod {
    public static final String PROBE_MOD_ID = "modport_probe";
    static final String CAPTURED_NONCE = consumeNonceProperty();
    private boolean handled;
    private ScheduledExecutorService watcher;

    private static String consumeNonceProperty() {
        String value = System.getProperty("modport.probe.nonce", "");
        try {
            System.clearProperty("modport.probe.nonce");
        } catch (Throwable ignored) {
        }
        return value;
    }

    public ModPortProbeMod() {
        String side = System.getProperty("modport.probe.side", "");
        if ("server".equals(side)) {
            watcher = Executors.newSingleThreadScheduledExecutor(new java.util.concurrent.ThreadFactory() {
                @Override public Thread newThread(Runnable r) {
                    Thread t = new Thread(r, "modport-forge-server-probe");
                    t.setDaemon(true);
                    return t;
                }
            });
            watcher.scheduleAtFixedRate(new Runnable() {
                @Override public void run() { pollServerReady(); }
            }, 1500L, 1000L, TimeUnit.MILLISECONDS);
        }
    }

    private void pollServerReady() {
        if (handled) return;
        for (Thread th : Thread.getAllStackTraces().keySet()) {
            if ("Server thread".equals(th.getName()) && th.isAlive()) {
                handled = true;
                if (watcher != null) watcher.shutdownNow();
                runServerReport();
                return;
            }
        }
    }

    private void runServerReport() {
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = CAPTURED_NONCE;
        Set<String> expectedMods = splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        List<Map<String, String>> errors = new ArrayList<>();
        Map<String, Integer> exercisedCounts = new LinkedHashMap<>();
        try {
            probeModList(expectedMods, loadedMods, missingMods);
            Map<String, List<String>> runtimeRegistries = collectRuntimeRegistries(expectedMods);
            exercisedCounts.put("blocks", safeSize(runtimeRegistries, "block"));
            exercisedCounts.put("items", safeSize(runtimeRegistries, "item"));
            exercisedCounts.put("creative_tabs", safeSize(runtimeRegistries, "creative_mode_tab"));
            boolean ok = missingMods.isEmpty() && errors.isEmpty();
            emitReport("server", executionId, nonce, ok, false, loadedMods, missingMods,
                    runtimeRegistries, exercisedCounts, errors);
        } catch (Throwable fatal) {
            addError(errors, "server", PROBE_MOD_ID, "probe", fatal);
            emitReport("server", executionId, nonce, false, false, loadedMods, missingMods,
                    Collections.<String, List<String>>emptyMap(), exercisedCounts, errors);
        } finally {
            haltServerIfAvailable();
        }
    }

    private static int safeSize(Map<String, List<String>> map, String key) {
        List<String> vals = map.get(key);
        return vals == null ? 0 : vals.size();
    }

    private static void haltServerIfAvailable() {
        for (String clsName : new String[] {
            "net.minecraftforge.server.ServerLifecycleHooks",
            "net.minecraftforge.fml.server.ServerLifecycleHooks",
        }) {
            try {
                Class<?> c = Class.forName(clsName);
                Object srv = c.getMethod("getCurrentServer").invoke(null);
                if (srv != null) {
                    srv.getClass().getMethod("halt", boolean.class).invoke(srv, false);
                    return;
                }
            } catch (Throwable ignored) {}
        }
        System.exit(0);
    }

    static Set<String> splitExpectedMods(String raw) {
        Set<String> result = new LinkedHashSet<>();
        if (raw == null || raw.trim().isEmpty()) return result;
        for (String token : raw.split(",")) {
            String trimmed = token.trim();
            if (!trimmed.isEmpty() && !PROBE_MOD_ID.equals(trimmed)) result.add(trimmed);
        }
        return result;
    }

    static void probeModList(Set<String> expectedMods, List<String> loadedMods, List<String> missingMods) {
        ModList modList = ModList.get();
        for (String modId : expectedMods) {
            if (modList.isLoaded(modId)) loadedMods.add(modId);
            else missingMods.add(modId);
        }
    }

    static boolean matchesNamespaces(String namespace, Set<String> expectedMods) {
        if (PROBE_MOD_ID.equals(namespace) || "minecraft".equals(namespace) || "forge".equals(namespace)) {
            return false;
        }
        return expectedMods.isEmpty() || expectedMods.contains(namespace);
    }

    static Map<String, List<String>> collectRuntimeRegistries(Set<String> expectedMods) {
        Map<String, List<String>> out = new LinkedHashMap<>();
        String[][] mappings = new String[][] {
            {"block", "BLOCK"},
            {"item", "ITEM"},
            {"block_entity_type", "BLOCK_ENTITY_TYPE"},
            {"entity_type", "ENTITY_TYPE"},
            {"menu", "MENU"},
            {"creative_mode_tab", "CREATIVE_MODE_TAB"},
            {"recipe_type", "RECIPE_TYPE"},
            {"recipe_serializer", "RECIPE_SERIALIZER"},
            {"sound_event", "SOUND_EVENT"},
            {"fluid", "FLUID"},
        };
        Class<?> regHolder = null;
        for (String clsName : new String[] {
            "net.minecraft.core.registries.BuiltInRegistries",
            "net.minecraft.core.Registry",
            "net.minecraft.util.registry.Registry",
        }) {
            try {
                regHolder = Class.forName(clsName);
                break;
            } catch (Throwable ignored) {}
        }
        for (String[] pair : mappings) {
            List<String> ids = new ArrayList<>();
            if (regHolder != null) {
                try {
                    Field f = regHolder.getField(pair[1]);
                    Object regObj = f.get(null);
                    if (regObj instanceof Iterable<?>) {
                        Method getKey = regObj.getClass().getMethod("getKey", Object.class);
                        for (Object entry : (Iterable<?>) regObj) {
                            Object key = getKey.invoke(regObj, entry);
                            if (key != null) {
                                String full = key.toString();
                                int idx = full.indexOf(':');
                                String ns = idx > 0 ? full.substring(0, idx) : "minecraft";
                                if (matchesNamespaces(ns, expectedMods)) ids.add(full);
                            }
                        }
                    }
                } catch (Throwable ignored) {}
            }
            Collections.sort(ids);
            out.put(pair[0], ids);
        }
        return out;
    }

    static void addError(List<Map<String, String>> errors, String registry, String id, String phase, Throwable exc) {
        Map<String, String> row = new LinkedHashMap<>();
        row.put("registry", registry == null ? "" : registry);
        row.put("id", id == null ? "" : id);
        row.put("phase", phase == null ? "" : phase);
        row.put("exception", exc == null ? "" : exc.getClass().getName());
        String msg = exc == null || exc.getMessage() == null ? "" : exc.getMessage();
        row.put("message", msg.length() > 512 ? msg.substring(0, 512) : msg);
        errors.add(row);
    }

    static void emitReport(
        String side, String executionId, String nonce, boolean passed, boolean reachedTitle,
        List<String> loadedMods, List<String> missingMods, Map<String, List<String>> runtimeRegistries,
        Map<String, Integer> exercisedCounts, List<Map<String, String>> errors
    ) {
        StringBuilder sb = new StringBuilder();
        sb.append("MODPORT_NEOFORGE_PROBE {\"schema_version\":1,\"kind\":\"neoforge_probe_report\"");
        sb.append(",\"side\":").append(q(side)).append(",\"execution_id\":").append(q(executionId));
        sb.append(",\"nonce\":").append(q(nonce)).append(",\"status\":").append(q(passed ? "passed" : "failed"));
        sb.append(",\"reached_title\":").append(reachedTitle).append(",\"acceptance_evidence\":false");
        sb.append(",\"loaded_mods\":").append(jsonList(loadedMods)).append(",\"missing_mods\":").append(jsonList(missingMods));
        sb.append(",\"runtime_registries\":{");
        boolean fr = true;
        for (Map.Entry<String, List<String>> e : runtimeRegistries.entrySet()) {
            if (!fr) sb.append(',');
            fr = false;
            sb.append(q(e.getKey())).append(':').append(jsonList(e.getValue()));
        }
        sb.append("},\"exercised_counts\":{");
        boolean fc = true;
        for (Map.Entry<String, Integer> e : exercisedCounts.entrySet()) {
            if (!fc) sb.append(',');
            fc = false;
            sb.append(q(e.getKey())).append(':').append(e.getValue());
        }
        sb.append("},\"errors\":[");
        for (int i = 0; i < errors.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append('{');
            boolean ff = true;
            for (Map.Entry<String, String> fld : errors.get(i).entrySet()) {
                if (!ff) sb.append(',');
                ff = false;
                sb.append(q(fld.getKey())).append(':').append(q(fld.getValue()));
            }
            sb.append('}');
        }
        sb.append("]}");
        byte[] reportBytes = (sb.toString() + "\n").getBytes(java.nio.charset.StandardCharsets.UTF_8);
        synchronized (System.out) {
            System.out.flush();
            System.out.write(reportBytes, 0, reportBytes.length);
            System.out.flush();
        }
    }

    static String jsonList(List<String> values) {
        StringBuilder sb = new StringBuilder("[");
        for (int i = 0; i < values.size(); i++) {
            if (i > 0) sb.append(',');
            sb.append(q(values.get(i)));
        }
        return sb.append(']').toString();
    }

    static String q(String value) {
        if (value == null) value = "";
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (c == '"' || c == '\\') sb.append('\\').append(c);
            else if (c < 32) sb.append(String.format("\\u%04x", (int) c));
            else sb.append(c);
        }
        return sb.append('"').toString();
    }
}
"""

PROBE_FORGE_CLIENT_JAVA = r"""package modport.probe;

import java.lang.reflect.Field;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

import modport.harness.ClientDiagnostics;
import net.minecraft.client.Minecraft;
import net.minecraft.client.gui.screens.TitleScreen;

public final class ModPortProbeClient {
    static final String CAPTURED_NONCE = ModPortProbeMod.CAPTURED_NONCE;
    private static volatile ClientDiagnostics diagnostics;
    private static volatile int titleTicks;
    private static volatile boolean finished;
    private static ScheduledExecutorService poller;

    static {
        if ("client".equals(System.getProperty("modport.probe.side", ""))) {
            poller = Executors.newSingleThreadScheduledExecutor(new java.util.concurrent.ThreadFactory() {
                @Override public Thread newThread(Runnable r) {
                    Thread t = new Thread(r, "modport-forge-client-probe");
                    t.setDaemon(true);
                    return t;
                }
            });
            poller.scheduleAtFixedRate(new Runnable() {
                @Override public void run() {
                    try {
                        final Minecraft mc = Minecraft.getInstance();
                        if (mc != null) {
                            mc.execute(new Runnable() {
                                @Override public void run() { tick(mc); }
                            });
                        }
                    } catch (Throwable ignored) {}
                }
            }, 800L, 300L, TimeUnit.MILLISECONDS);
        }
    }

    private static ClientDiagnostics ensureDiagnostics() {
        if (diagnostics == null) {
            String execId = System.getProperty("modport.probe.executionId", "probe-client");
            Map<String, Long> deadlines = new HashMap<>();
            deadlines.put("startup", 60_000L);
            deadlines.put("resource_loading", 120_000L);
            deadlines.put("onboarding", 30_000L);
            deadlines.put("title", 30_000L);
            deadlines.put("world_creation", 30_000L);
            deadlines.put("world_ready", 30_000L);
            deadlines.put("characterization", 30_000L);
            deadlines.put("resource_reload", 30_000L);
            deadlines.put("finished", 30_000L);
            diagnostics = new ClientDiagnostics(execId, System.out, 180_000L, deadlines);
        }
        return diagnostics;
    }

    private static Object getScreen(Minecraft mc) {
        try { return mc.screen; } catch (Throwable ignored) {}
        try {
            Field f = Minecraft.class.getDeclaredField("currentScreen");
            f.setAccessible(true);
            return f.get(mc);
        } catch (Throwable ignored) { return null; }
    }

    private static void tick(Minecraft mc) {
        if (finished) return;
        ClientDiagnostics diag = ensureDiagnostics();
        Object scrObj = getScreen(mc);
        String screen = scrObj == null ? "" : scrObj.getClass().getName();
        String overlay = mc.getOverlay() == null ? "" : mc.getOverlay().getClass().getName();
        boolean hasWorld = mc.level != null;
        boolean hasPlayer = mc.player != null;

        if (mc.getOverlay() != null) {
            diag.enter("resource_loading");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) finishFailed(mc, "client_resource_loading_timeout", "resource overlay exceeded deadline");
            return;
        }
        if (scrObj instanceof TitleScreen) {
            diag.enter("title");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            if (diag.stopped()) {
                finishFailed(mc, "client_title_timeout", "title settle exceeded deadline");
                return;
            }
            if (++titleTicks >= 3) runTitleProbe(mc, diag, screen, overlay, hasWorld, hasPlayer);
            return;
        }
        diag.observe(screen, overlay, hasWorld, hasPlayer);
        if (diag.stopped()) finishFailed(mc, "client_startup_timeout", "client did not reach TitleScreen");
    }

    private static void runTitleProbe(Minecraft mc, ClientDiagnostics diag, String screen, String overlay, boolean hasWorld, boolean hasPlayer) {
        finished = true;
        if (poller != null) poller.shutdownNow();
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = ModPortProbeMod.CAPTURED_NONCE;
        Set<String> expectedMods = ModPortProbeMod.splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        List<Map<String, String>> errors = new ArrayList<>();
        Map<String, Integer> exercisedCounts = new LinkedHashMap<>();
        diag.enter("characterization");
        try {
            ModPortProbeMod.probeModList(expectedMods, loadedMods, missingMods);
            Map<String, List<String>> runtimeRegistries = ModPortProbeMod.collectRuntimeRegistries(expectedMods);
            List<String> items = runtimeRegistries.get("item");
            List<String> tabs = runtimeRegistries.get("creative_mode_tab");
            exercisedCounts.put("items", items == null ? 0 : items.size());
            exercisedCounts.put("creative_tabs", tabs == null ? 0 : tabs.size());
            diag.completedTest("forge_client_probe");
            diag.enter("finished");
            diag.observe(screen, overlay, hasWorld, hasPlayer);
            boolean ok = missingMods.isEmpty() && errors.isEmpty() && !diag.stopped();
            ModPortProbeMod.emitReport("client", executionId, nonce, ok, true, loadedMods, missingMods,
                    runtimeRegistries, exercisedCounts, errors);
        } catch (Throwable fatal) {
            ModPortProbeMod.addError(errors, "client", ModPortProbeMod.PROBE_MOD_ID, "title_probe", fatal);
            ModPortProbeMod.emitReport("client", executionId, nonce, false, true, loadedMods, missingMods,
                    Collections.<String, List<String>>emptyMap(), exercisedCounts, errors);
        } finally {
            mc.stop();
        }
    }

    private static void finishFailed(Minecraft mc, String code, String message) {
        finished = true;
        if (poller != null) poller.shutdownNow();
        String executionId = System.getProperty("modport.probe.executionId", "");
        String nonce = ModPortProbeMod.CAPTURED_NONCE;
        Set<String> expectedMods = ModPortProbeMod.splitExpectedMods(System.getProperty("modport.probe.expectedMods", ""));
        List<String> loadedMods = new ArrayList<>();
        List<String> missingMods = new ArrayList<>();
        try { ModPortProbeMod.probeModList(expectedMods, loadedMods, missingMods); } catch (Throwable ignored) {}
        List<Map<String, String>> errors = new ArrayList<>();
        ModPortProbeMod.addError(errors, "client", ModPortProbeMod.PROBE_MOD_ID, code, new IllegalStateException(message));
        ModPortProbeMod.emitReport("client", executionId, nonce, false, false, loadedMods, missingMods,
                Collections.<String, List<String>>emptyMap(), Collections.<String, Integer>emptyMap(), errors);
        mc.stop();
    }
}
"""


def _safe_execution_token(execution_id: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(execution_id or "probe")).strip(".-")
    return token[:64] or "probe"


def _sandbox_wiring_path(root: Path, relative_under_wiring: str) -> str:
    if os.name == "nt" or sys.platform == "darwin":
        return str((root / "artifacts" / "harness-wiring" / relative_under_wiring).resolve())
    return "/modport-wiring/" + relative_under_wiring.lstrip("/")


def _select_probe_templates(
    *,
    target_loader: str = "neoforge",
    target_minecraft: str | None = None,
) -> dict[str, str]:
    loader = normalize_loader(target_loader)
    if loader == "fabric":
        return {
            "src/modport/probe/ModPortProbeMod.java": PROBE_FABRIC_SERVER_JAVA,
            "src/modport/probe/ModPortProbeClient.java": PROBE_FABRIC_CLIENT_JAVA,
            "resources/fabric.mod.json": PROBE_FABRIC_MOD_JSON,
        }
    if loader == "forge":
        return {
            "src/modport/probe/ModPortProbeMod.java": PROBE_FORGE_SERVER_JAVA,
            "src/modport/probe/ModPortProbeClient.java": PROBE_FORGE_CLIENT_JAVA,
            "resources/META-INF/mods.toml": PROBE_FORGE_MODS_TOML,
        }
    nf_desc = (
        "resources/META-INF/neoforge.mods.toml"
        if neoforge_uses_neoforge_mods_toml(target_minecraft)
        else "resources/META-INF/mods.toml"
    )
    if is_mc_26_or_modern_identifier_era(target_minecraft):
        return {
            "src/modport/probe/ModPortProbeMod.java": PROBE_SERVER_JAVA,
            "src/modport/probe/ModPortProbeClient.java": PROBE_CLIENT_JAVA,
            nf_desc: PROBE_MODS_TOML,
        }
    return {
        "src/modport/probe/ModPortProbeMod.java": PROBE_SERVER_JAVA_LEGACY_NEOFORGE,
        "src/modport/probe/ModPortProbeClient.java": PROBE_CLIENT_JAVA_LEGACY_NEOFORGE,
        nf_desc: PROBE_MODS_TOML,
    }


def _load_locked_probe_files_if_present(
    root: Path,
    *,
    target_loader: str = "neoforge",
    target_minecraft: str | None = None,
) -> dict[str, str] | None:
    locked_dir = root / "artifacts" / "harness-wiring" / "locked-probe"
    if not locked_dir.is_dir() or locked_dir.is_symlink():
        return None
    resolved_locked = locked_dir.resolve()
    files: dict[str, str] = {}
    for rel in expected_probe_files(target_loader, target_minecraft):
        fp = locked_dir / rel
        if not fp.is_file() or fp.is_symlink() or not fp.resolve().is_relative_to(resolved_locked):
            return None
        try:
            files[rel] = fp.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
    return files


def stage_probe_support(
    root: Path,
    execution_id: str,
    *,
    target_loader: str = "neoforge",
    target_minecraft: str | None = None,
    probe_files: Mapping[str, str] | None = None,
    use_locked_probe: bool = True,
) -> dict[str, str]:
    """Stage host-owned or host-locked probe Java sources and descriptor into harness-wiring."""
    safe_id = _safe_execution_token(execution_id)
    wiring_root = root / "artifacts" / "harness-wiring"
    wiring_root.mkdir(parents=True, exist_ok=True)
    probe_dir = wiring_root / f"neoforge-probe-{safe_id}"
    if probe_dir.is_symlink() or (any(p.is_symlink() for p in probe_dir.rglob("*")) if probe_dir.exists() else False):
        raise ValueError("unsafe neoforge probe support directory")
    support_files = client_harness_support_files()
    if probe_files is not None:
        templates = {str(k): str(v) for k, v in probe_files.items()}
        probe_source = "explicit"
    elif use_locked_probe and (
        locked := _load_locked_probe_files_if_present(
            root, target_loader=target_loader, target_minecraft=target_minecraft
        )
    ) is not None:
        templates = locked
        probe_source = "locked"
    else:
        templates = _select_probe_templates(target_loader=target_loader, target_minecraft=target_minecraft)
        probe_source = "template"
    staged_files = {
        "src/modport/harness/ClientDiagnostics.java": support_files["modport/harness/ClientDiagnostics.java"],
        **templates,
    }
    for rel, content in staged_files.items():
        target = probe_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, content.encode("utf-8"))
    rel_dir = f"neoforge-probe-{safe_id}"
    return {
        "host_dir": str(probe_dir),
        "sandbox_dir": _sandbox_wiring_path(root, rel_dir),
        "sandbox_src_dir": _sandbox_wiring_path(root, rel_dir + "/src"),
        "sandbox_resources_dir": _sandbox_wiring_path(root, rel_dir + "/resources"),
        "probe_source": probe_source,
    }


def _stage_client_launch_support(root: Path, execution_id: str) -> str:
    safe_id = _safe_execution_token(execution_id)
    rel_dir = f"client-launch-{safe_id}"
    target_dir = root / "artifacts" / "harness-wiring" / rel_dir
    for rel, content in client_harness_support_files().items():
        target = target_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, content.encode("utf-8"))
    return _sandbox_wiring_path(root, rel_dir + "/launch.py")


def build_probe_init_script(
    *,
    side: str,
    execution_id: str,
    nonce: str,
    expected_mods: Sequence[str],
    sandbox_src_dir: str,
    sandbox_resources_dir: str,
    binary_classes_sandbox_path: str | None = None,
    target_loader: str = "neoforge",
    target_minecraft: str | None = None,
) -> str:
    """Return a Gradle init script that compiles the probe JAR and wires loader runs."""
    del target_minecraft
    loader = normalize_loader(target_loader)
    if side not in {"server", "client"}:
        raise ValueError(f"unsupported NeoForge probe side: {side!r}")
    expected_csv = ",".join(str(m).strip() for m in expected_mods if str(m).strip())
    groovy_literal = lambda s: "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"
    target_run_name = "runServer" if side == "server" else "runClient"

    binary_block = ""
    if binary_classes_sandbox_path:
        bpath = groovy_literal(binary_classes_sandbox_path)
        binary_block = f"""
    def binaryFiles = p.files({bpath})
    p.sourceSets.main.java.setSrcDirs([])
    p.sourceSets.test.java.setSrcDirs([])
    p.sourceSets.main.output.classesDirs.setFrom(binaryFiles)
    p.sourceSets.main.output.resourcesDir = p.file({bpath})
    p.tasks.matching {{ it.name in ['compileJava', 'compileKotlin', 'processResources'] }}.configureEach {{ t -> t.enabled = false }}
    p.tasks.withType(org.gradle.jvm.tasks.Jar).configureEach {{ t ->
        if (t.name != 'modportProbeJar') t.enabled = false
    }}
"""

    return f"""// Host-owned {loader} {side} probe wiring (do not edit in worktree).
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
        throw new GradleException('Runtime probe requires at least one Java project')
    }}
{binary_block}
    def probeClassesDir = p.layout.buildDirectory.dir('modport-probe/classes')
    def probeJarFile = p.layout.buildDirectory.file('modport-probe/modport-probe.jar')

    def compileProbe = p.tasks.register('compileModportProbeJava', org.gradle.api.tasks.compile.JavaCompile) {{ t ->
        t.dependsOn(p.tasks.named('compileJava'), p.tasks.named('processResources'))
        t.source = p.fileTree({groovy_literal(sandbox_src_dir)}){" { exclude '**/ModPortProbeClient.java' }" if side == "server" else ""}
        t.classpath = p.sourceSets.main.compileClasspath + p.sourceSets.main.output.classesDirs
        t.destinationDirectory.set(probeClassesDir)
        def javaExt = p.extensions.findByType(org.gradle.api.plugins.JavaPluginExtension)
        if (javaExt != null) {{
            t.javaCompiler.set(p.extensions.getByType(org.gradle.jvm.toolchain.JavaToolchainService).compilerFor(javaExt.toolchain))
        }}
        t.options.encoding = 'UTF-8'
    }}

    def probeJarTask = p.tasks.register('modportProbeJar', org.gradle.jvm.tasks.Jar) {{ t ->
        t.dependsOn(compileProbe)
        t.from(probeClassesDir)
        t.from({groovy_literal(sandbox_resources_dir)})
        t.destinationDirectory.set(p.layout.buildDirectory.dir('modport-probe'))
        t.archiveFileName.set('modport-probe.jar')
        t.outputs.upToDateWhen {{ false }}
    }}

    def activeProbeGameDirs = Collections.synchronizedList([])

    def cleanProbeTask = p.tasks.register('modportCleanProbeMods') {{ t ->
        t.doLast {{
            activeProbeGameDirs.each {{ dir ->
                def staged = new File(dir, 'mods/modport-probe.jar')
                if (staged.isFile()) staged.delete()
            }}
        }}
    }}

    def applyProbeProps = {{ runObj ->
        runObj.systemProperty('modport.probe.side', {groovy_literal(side)})
        runObj.systemProperty('modport.probe.executionId', {groovy_literal(execution_id)})
        runObj.systemProperty('modport.probe.nonce', {groovy_literal(nonce)})
        runObj.systemProperty('modport.probe.expectedMods', {groovy_literal(expected_csv)})
    }}

    def neoforge = p.extensions.findByName('neoForge')
    if (neoforge != null) {{
        neoforge.runs.configureEach {{ run ->
            applyProbeProps(run)
            if ({groovy_literal(side)} == 'server') {{
                try {{
                    def cur = run.programArguments.getOrElse([])
                    if (!cur.contains('--nogui') && !cur.contains('nogui')) run.programArgument('--nogui')
                }} catch (Throwable ignored) {{}}
            }}
        }}
    }}

    def loom = p.extensions.findByName('loom')
    if (loom != null) {{
        try {{
            loom.runs.configureEach {{ run ->
                try {{
                    if (run.metaClass.respondsTo(run, 'property', String, String)) {{
                        run.property('modport.probe.side', {groovy_literal(side)})
                        run.property('modport.probe.executionId', {groovy_literal(execution_id)})
                        run.property('modport.probe.nonce', {groovy_literal(nonce)})
                        run.property('modport.probe.expectedMods', {groovy_literal(expected_csv)})
                        run.property('fabric.addMods', probeJarFile.get().asFile.absolutePath)
                    }}
                    if ({groovy_literal(side)} == 'server' && run.metaClass.respondsTo(run, 'programArg', String)) {{
                        run.programArg('--nogui')
                    }}
                }} catch (Throwable ignored) {{}}
            }}
        }} catch (Throwable ignored) {{}}
    }}

    def mcExt = p.extensions.findByName('minecraft')
    if (mcExt != null && mcExt.hasProperty('runs')) {{
        try {{
            mcExt.runs.configureEach {{ run ->
                try {{
                    if (run.metaClass.respondsTo(run, 'property', String, String)) {{
                        run.property('modport.probe.side', {groovy_literal(side)})
                        run.property('modport.probe.executionId', {groovy_literal(execution_id)})
                        run.property('modport.probe.nonce', {groovy_literal(nonce)})
                        run.property('modport.probe.expectedMods', {groovy_literal(expected_csv)})
                    }}
                }} catch (Throwable ignored) {{}}
            }}
        }} catch (Throwable ignored) {{}}
    }}

    def legacyRuns = p.extensions.findByName('runs')
    if (legacyRuns != null) {{
        legacyRuns.configureEach {{ run -> applyProbeProps(run) }}
    }}

    p.tasks.matching {{ it.name == {groovy_literal(target_run_name)} }}.configureEach {{ t ->
        t.dependsOn(probeJarTask)
        t.finalizedBy(cleanProbeTask)
        if (t instanceof org.gradle.process.JavaForkOptions) {{
            t.systemProperty('modport.probe.side', {groovy_literal(side)})
            t.systemProperty('modport.probe.executionId', {groovy_literal(execution_id)})
            t.systemProperty('modport.probe.nonce', {groovy_literal(nonce)})
            t.systemProperty('modport.probe.expectedMods', {groovy_literal(expected_csv)})
            if (loom != null) {{
                t.systemProperty('fabric.addMods', probeJarFile.get().asFile.absolutePath)
            }}
        }}
        t.doFirst {{
            String hostRuntimeDir = System.getenv('MODPORT_TARGET_RUNTIME_DIR')
            File gameDir = null
            if (t.hasProperty('gameDirectory') && t.gameDirectory != null && t.gameDirectory.present) {{
                gameDir = t.gameDirectory.get().asFile
            }} else if (hostRuntimeDir != null && !hostRuntimeDir.trim().isEmpty()) {{
                gameDir = new File(hostRuntimeDir.trim(), 'games/' + java.net.URLEncoder.encode(t.name, 'UTF-8'))
                if (t.hasProperty('workingDir')) {{
                    t.workingDir = gameDir
                }}
            }} else if (t.hasProperty('workingDir') && t.workingDir != null) {{
                gameDir = t.workingDir
            }} else {{
                gameDir = p.file('run')
            }}
            if (hostRuntimeDir != null && !hostRuntimeDir.trim().isEmpty() && gameDir != null && gameDir.toPath().startsWith(p.projectDir.toPath())) {{
                gameDir = new File(hostRuntimeDir.trim(), 'games/' + java.net.URLEncoder.encode(t.name, 'UTF-8'))
                if (t.hasProperty('workingDir')) {{
                    t.workingDir = gameDir
                }}
            }}
            gameDir.mkdirs()
            activeProbeGameDirs.add(gameDir)
            if ({groovy_literal(side)} == 'server') {{
                new File(gameDir, 'eula.txt').setText('eula=true\\n', 'UTF-8')
            }}
            File modsDir = new File(gameDir, 'mods')
            modsDir.mkdirs()
            File srcJar = probeJarFile.get().asFile
            File dstJar = new File(modsDir, 'modport-probe.jar')
            java.nio.file.Files.copy(srcJar.toPath(), dstJar.toPath(), java.nio.file.StandardCopyOption.REPLACE_EXISTING)
        }}
    }}

    if (p != rootProject && rootProject.tasks.findByName({groovy_literal(target_run_name)}) == null) {{
        rootProject.tasks.register({groovy_literal(target_run_name)}) {{ rt ->
            rt.dependsOn(p.tasks.named({groovy_literal(target_run_name)}))
        }}
    }}
}}
"""


def parse_probe_report(
    log_text: str,
    *,
    side: str,
    execution_id: str,
    nonce: str,
) -> dict[str, Any]:
    """Extract and validate the identity-bound MODPORT_NEOFORGE_PROBE JSON line."""
    matched: dict[str, Any] | None = None
    for line in log_text.splitlines():
        idx = line.find(PROBE_MARKER_PREFIX)
        if idx < 0:
            continue
        if matched is not None:
            raise ValueError("multiple NeoForge probe report markers in process output")
        raw = line[idx + len(PROBE_MARKER_PREFIX) :].strip()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"malformed NeoForge probe report: {exc}") from exc
        if (
            not isinstance(payload, dict)
            or type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != 1
            or payload.get("kind") != "neoforge_probe_report"
            or payload.get("acceptance_evidence") is not False
        ):
            raise ValueError("invalid NeoForge probe report schema")
        if payload.get("side") != side:
            raise ValueError(f"unexpected NeoForge probe side: {payload.get('side')!r}")
        if payload.get("execution_id") != execution_id or payload.get("nonce") != nonce:
            raise ValueError("stale or mismatched NeoForge probe execution identity")
        matched = payload
    if matched is None:
        raise ValueError(f"NeoForge {side} probe report marker missing from process output")
    return matched


def scan_log_resource_errors(
    log_text: str,
    mod_ids: Sequence[str],
    *,
    fatal_only: bool = False,
) -> list[str]:
    """Scan NeoForge process output for fatal crashes or mod-owned resource load errors."""
    namespaces = {str(m).strip().lower() for m in mod_ids if str(m).strip()}
    findings: list[str] = []
    seen: set[str] = set()
    for line in log_text.splitlines():
        stripped = line.strip()
        if not stripped or PROBE_MARKER_PREFIX in stripped or "MODPORT_CLIENT_STATE " in stripped:
            continue
        for label, pattern in _RESOURCE_ERROR_PATTERNS:
            if fatal_only and label != "fatal_uncaught_exception":
                continue
            if not pattern.search(stripped):
                continue
            if label != "fatal_uncaught_exception" and namespaces:
                lower = stripped.lower()
                if not any(ns in lower for ns in namespaces) and "datapack" not in label:
                    continue
            entry = f"{label}: {stripped[:240]}"
            if entry not in seen:
                seen.add(entry)
                findings.append(entry)
            break
    return findings[:200]


def _default_mod_ids(explicit: Sequence[str] = (), manifest: Any = None) -> list[str]:
    ids = [str(m).strip() for m in explicit if str(m).strip()]
    if ids:
        return list(dict.fromkeys(ids))
    req = getattr(manifest, "request", None)
    mod_id = getattr(req, "mod_id", None) if req is not None else (manifest.get("mod_id") if isinstance(manifest, Mapping) else None)
    return [str(mod_id).strip()] if isinstance(mod_id, str) and mod_id.strip() else []


def _package_probe_suffix(package_index: int | None) -> str:
    return f"-package-{int(package_index)}" if package_index is not None else ""


def _run_probe_side(
    root: Path,
    workspace: Path,
    *,
    side: str,
    execution_id: str = "probe",
    manifest: Any = None,
    mod_ids: Sequence[str] = (),
    cache_name: str,
    binary_classes_dir: Path | None = None,
    run_gametest: bool = False,
    package_index: int | None = None,
    runtime_selection: Mapping[str, Any] | None = None,
    timeout_seconds: float = 1800.0,
    cancel_check: Any = None,
    probe_files: Mapping[str, str] | None = None,
    use_locked_probe: bool = True,
    extra_init_gradle: str = "",
    log_path_override: Path | None = None,
    write_workspace_summary: bool = True,
    fatal_only_log_scan: bool = False,
    discard_runtime_tx: bool = False,
) -> dict[str, Any]:
    from .build_environment import _exec, _locked_java_executable, _locked_java_home, _sandboxed_build_command

    if not (workspace / "gradlew").exists():
        return {
            "status": "failed",
            "error_code": "gradle_wrapper_missing",
            "detail": f"Gradle wrapper is missing for NeoForge {side} probe",
            "process_executed": False,
            "runtime_registries": {},
            "errors": ["Gradle wrapper is missing"],
        }

    expected = _default_mod_ids(mod_ids, manifest)
    target_loader = (
        getattr(manifest, "effective_target_loader", None)
        or (manifest.get("target_loader") if isinstance(manifest, Mapping) else None)
        or (getattr(getattr(manifest, "request", None), "target_loader", None))
        or "neoforge"
    )
    target_loader = normalize_loader(str(target_loader))
    target_mc = (
        getattr(manifest, "minecraft_version", None)
        or (manifest.get("minecraft_version") if isinstance(manifest, Mapping) else None)
        or getattr(getattr(manifest, "request", None), "target_minecraft", None)
    )
    nonce = secrets.token_hex(24)
    staged = stage_probe_support(
        root,
        execution_id,
        target_loader=target_loader,
        target_minecraft=target_mc,
        probe_files=probe_files,
        use_locked_probe=use_locked_probe,
    )
    launch_script = _stage_client_launch_support(root, execution_id) if side == "client" else None
    binary_sandbox = (str(binary_classes_dir.resolve()) if (os.name == "nt" or sys.platform == "darwin") else "/modport-artifact/classes") if binary_classes_dir is not None else None
    eff_root = Path(root).resolve()
    manifest_doc = (
        manifest.to_dict()
        if hasattr(manifest, "to_dict") and callable(manifest.to_dict)
        else (dict(manifest) if isinstance(manifest, Mapping) else None)
    )
    init_name = f"{_safe_execution_token(execution_id)}-{side}-probe.init.gradle"
    init_path = root / "artifacts" / "harness-wiring" / init_name
    init_arg = str(init_path.resolve()) if (os.name == "nt" or sys.platform == "darwin") else f"/modport-wiring/{init_name}"

    if side == "server":
        tasks = [":runServer", *((":runGameTestServer",) if run_gametest else ())]
    else:
        tasks = [":runClient"]
    gradle = ["bash", "/workspace/gradlew", "--no-daemon", "--no-configuration-cache", "--init-script", init_arg, *tasks]
    workload = ["python3", "-I", str(launch_script), "--timeout", str(min(900.0, float(timeout_seconds))), "--", *gradle] if side == "client" else gradle
    log_path = log_path_override if log_path_override is not None else (eff_root / "logs" / f"neoforge-{side}-probe{_package_probe_suffix(package_index)}.log")

    max_transport_attempts = 2
    summary: dict[str, Any] = {}
    for transport_attempt in range(max_transport_attempts):
        if transport_attempt > 0:
            nonce = secrets.token_hex(24)
        init_text = build_probe_init_script(
            side=side,
            execution_id=execution_id,
            nonce=nonce,
            expected_mods=expected,
            sandbox_src_dir=staged["sandbox_src_dir"],
            sandbox_resources_dir=staged["sandbox_resources_dir"],
            binary_classes_sandbox_path=binary_sandbox,
            target_loader=target_loader,
            target_minecraft=target_mc,
        )
        if extra_init_gradle:
            init_text = init_text + "\n" + extra_init_gradle
        atomic_write(init_path, init_text.encode("utf-8"))

        probe_opts: dict[str, Any] = {}
        if runtime_selection is not None:
            probe_opts["target_runtime_selection"] = dict(runtime_selection)
        if discard_runtime_tx:
            probe_opts["discard_runtime_tx"] = True
        else:
            probe_opts["probe_verification"] = {
                "side": side,
                "execution_id": execution_id,
                "nonce": nonce,
                "expected_mods": list(expected),
                "target_loader": target_loader,
                "target_minecraft": str(target_mc) if target_mc else None,
                "fatal_only_log_scan": bool(fatal_only_log_scan),
            }
        probe_operation = {
            "stage_id": "target_verify",
            "run_dir": str(eff_root),
            "command_id": execution_id,
            "payload": {"locked_manifest": manifest_doc} if manifest_doc is not None else {},
            "options": probe_opts,
        }
        timed_out = False
        try:
            java_home = _locked_java_executable(eff_root, manifest).parent.parent if getattr(manifest, "java_toolchain", None) else _locked_java_home(eff_root)
            args = _sandboxed_build_command(
                eff_root,
                workspace,
                workload,
                cache_name=cache_name,
                java_home=java_home,
                readonly_workspace=True,
                operation=probe_operation,
                timeout_seconds=float(timeout_seconds),
                environment={"MODPORT_EXECUTION_ID": execution_id},
                artifact_runtime_directory=(binary_classes_dir.parent if binary_classes_dir is not None else None),
                artifact_init_script=(init_path if binary_classes_dir is not None else None),
                runtime_selection=runtime_selection,
            )
            completed = _exec(
                args,
                cwd=eff_root,
                log=log_path,
                timeout=float(timeout_seconds),
                combine_output=False,
                cancel_check=cancel_check,
            )
        except TimeoutError:
            return {
                "status": "failed",
                "error_code": "budget_exhausted",
                "detail": f"run wall-clock budget exhausted during NeoForge {side} probe",
                "process_executed": False,
                "runtime_registries": {},
                "errors": ["budget_exhausted"],
            }
        except RuntimeError as exc:
            return {
                "status": "failed",
                "error_code": "build_sandbox_unavailable",
                "detail": str(exc),
                "process_executed": False,
                "runtime_registries": {},
                "errors": [str(exc)],
            }
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            out_str = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err_str = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            completed = subprocess.CompletedProcess(args, 124, out_str, err_str)

        is_final_attempt = transport_attempt + 1 >= max_transport_attempts
        summary = _summarize_probe_result(
            root=root,
            workspace=workspace,
            execution_id=execution_id,
            side=side,
            nonce=nonce,
            expected_mods=expected,
            completed=completed,
            timed_out=timed_out,
            log_path=log_path,
            include_client_diagnostics=(side == "client"),
            package_index=package_index,
            write_workspace_summary=write_workspace_summary and is_final_attempt,
            fatal_only_log_scan=fatal_only_log_scan,
        )
        should_retry_transport = (
            not is_final_attempt
            and not timed_out
            and completed.returncode == 0
            and not (callable(cancel_check) and cancel_check())
            and not summary.get("resource_errors")
            and PROBE_MARKER_PREFIX in (completed.stdout or "")
            and any(str(err).startswith("malformed NeoForge probe report:") for err in (summary.get("errors") or ()))
        )
        if not should_retry_transport:
            if write_workspace_summary and not is_final_attempt:
                out_file = workspace / ".modport" / "probes" / f"neoforge-{side}-probe{_package_probe_suffix(package_index)}.json"
                out_file.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(out_file, (json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
            return summary
    return summary


def run_server_probe(
    root: Path,
    workspace: Path,
    *,
    execution_id: str = "server-probe",
    manifest: Any = None,
    mod_ids: Sequence[str] = (),
    cache_name: str = "acceptance-probe-gradle-cache",
    binary_classes_dir: Path | None = None,
    run_gametest: bool = False,
    package_index: int | None = None,
    runtime_selection: Mapping[str, Any] | None = None,
    timeout_seconds: float = 1800.0,
    cancel_check: Any = None,
    probe_files: Mapping[str, str] | None = None,
    use_locked_probe: bool = True,
    extra_init_gradle: str = "",
    log_path_override: Path | None = None,
    write_workspace_summary: bool = True,
    fatal_only_log_scan: bool = False,
    discard_runtime_tx: bool = False,
) -> dict[str, Any]:
    """Run headless `runServer` with the generic NeoForge probe (+ optional runGameTestServer)."""
    return _run_probe_side(
        root,
        workspace,
        side="server",
        execution_id=execution_id,
        manifest=manifest,
        mod_ids=mod_ids,
        cache_name=cache_name,
        binary_classes_dir=binary_classes_dir,
        run_gametest=run_gametest,
        package_index=package_index,
        runtime_selection=runtime_selection,
        timeout_seconds=timeout_seconds,
        cancel_check=cancel_check,
        probe_files=probe_files,
        use_locked_probe=use_locked_probe,
        extra_init_gradle=extra_init_gradle,
        log_path_override=log_path_override,
        write_workspace_summary=write_workspace_summary,
        fatal_only_log_scan=fatal_only_log_scan,
        discard_runtime_tx=discard_runtime_tx,
    )


def run_client_probe(
    root: Path,
    workspace: Path,
    *,
    execution_id: str = "client-probe",
    manifest: Any = None,
    mod_ids: Sequence[str] = (),
    cache_name: str = "acceptance-client-gradle-cache",
    binary_classes_dir: Path | None = None,
    package_index: int | None = None,
    runtime_selection: Mapping[str, Any] | None = None,
    timeout_seconds: float = 1800.0,
    cancel_check: Any = None,
    probe_files: Mapping[str, str] | None = None,
    use_locked_probe: bool = True,
    extra_init_gradle: str = "",
    log_path_override: Path | None = None,
    write_workspace_summary: bool = True,
    fatal_only_log_scan: bool = False,
    discard_runtime_tx: bool = False,
) -> dict[str, Any]:
    """Launch `runClient` under virtual Xvfb display hosting with the generic client probe."""
    return _run_probe_side(
        root,
        workspace,
        side="client",
        execution_id=execution_id,
        manifest=manifest,
        mod_ids=mod_ids,
        cache_name=cache_name,
        binary_classes_dir=binary_classes_dir,
        package_index=package_index,
        runtime_selection=runtime_selection,
        timeout_seconds=timeout_seconds,
        cancel_check=cancel_check,
        probe_files=probe_files,
        use_locked_probe=use_locked_probe,
        extra_init_gradle=extra_init_gradle,
        log_path_override=log_path_override,
        write_workspace_summary=write_workspace_summary,
        fatal_only_log_scan=fatal_only_log_scan,
        discard_runtime_tx=discard_runtime_tx,
    )


def _summarize_probe_result(
    *,
    root: Path,
    workspace: Path,
    execution_id: str,
    side: str,
    nonce: str,
    expected_mods: Sequence[str],
    completed: subprocess.CompletedProcess[str],
    timed_out: bool,
    log_path: Path,
    include_client_diagnostics: bool,
    package_index: int | None = None,
    write_workspace_summary: bool = True,
    fatal_only_log_scan: bool = False,
) -> dict[str, Any]:
    stdout_text = completed.stdout or ""
    stderr_text = getattr(completed, "stderr", None) or ""
    combined_log_text = f"{stdout_text}\n{stderr_text}" if stderr_text else stdout_text
    report_errors: list[str] = []
    parsed: dict[str, Any] | None = None
    try:
        parsed = parse_probe_report(stdout_text, side=side, execution_id=execution_id, nonce=nonce)
    except ValueError as exc:
        report_errors.append(str(exc))

    resource_errors = scan_log_resource_errors(combined_log_text, expected_mods, fatal_only=fatal_only_log_scan)
    env_diag = parse_environment_report(stdout_text, execution_id=execution_id) if include_client_diagnostics else None
    client_diag = collect_client_diagnostics(stdout_text, execution_id=execution_id) if include_client_diagnostics else None

    effective_missing_mods: list[str] = []
    if parsed is not None:
        loaded_set = {str(m).strip() for m in (parsed.get("loaded_mods") or ()) if str(m).strip()}
        reported_missing = [str(m).strip() for m in (parsed.get("missing_mods") or ()) if str(m).strip()]
        unreported_missing = [m for m in expected_mods if m not in loaded_set and m not in reported_missing]
        effective_missing_mods = [*reported_missing, *unreported_missing]
        if effective_missing_mods:
            report_errors.append(f"missing expected mods in ModList: {effective_missing_mods}")
        if parsed.get("errors"):
            for row in parsed["errors"]:
                if isinstance(row, Mapping):
                    report_errors.append(
                        f"{row.get('registry')}:{row.get('id')} ({row.get('phase')}): {row.get('exception')}: {row.get('message')}"
                    )
                elif row is not None and str(row).strip():
                    report_errors.append(str(row).strip())
        if parsed.get("status") != "passed" and not report_errors:
            report_errors.append(f"NeoForge {side} probe reported failed status")
        if side == "client" and not parsed.get("reached_title"):
            report_errors.append("NeoForge client probe did not reach TitleScreen")

    seen_stages: list[str] = []
    if side == "client" and isinstance(client_diag, Mapping):
        for rec in client_diag.get("records") or ():
            if isinstance(rec, Mapping):
                st = rec.get("stage")
                if isinstance(st, str) and st in CLIENT_STAGES and st not in seen_stages:
                    seen_stages.append(st)
        last_rec = client_diag.get("last_record")
        if isinstance(last_rec, Mapping):
            st = last_rec.get("stage")
            if isinstance(st, str) and st in CLIENT_STAGES and st not in seen_stages:
                seen_stages.append(st)

    if include_client_diagnostics:
        diag_status = client_diag.get("status") if isinstance(client_diag, Mapping) else "absent"
        diag_err_cnt = int(client_diag.get("error_count") or 0) if isinstance(client_diag, Mapping) else 0
        if diag_status == "error":
            last_err = (client_diag.get("last_error") if isinstance(client_diag, Mapping) else None) or {}
            report_errors.append(f"client diagnostic error: {last_err.get('error_code')} {last_err.get('detail')}")
        elif diag_status != "finished" or diag_err_cnt > 0:
            report_errors.append(
                f"client lifecycle diagnostics incomplete or invalid (status={diag_status!r}, error_count={diag_err_cnt})"
            )
        elif "title" not in seen_stages or "finished" not in seen_stages:
            report_errors.append(
                f"client lifecycle diagnostics missing title/finished stages (seen={seen_stages!r})"
            )

    all_errors = [*report_errors, *resource_errors]
    failed = bool(timed_out or completed.returncode or all_errors or parsed is None)
    default_code = f"neoforge_{side}_probe_timeout" if timed_out else f"neoforge_{side}_probe_failed"
    summary: dict[str, Any] = {
        "schema_version": 1,
        "kind": "neoforge_probe_summary",
        "side": side,
        "execution_id": execution_id,
        "nonce": nonce,
        "status": "failed" if failed else "passed",
        "error_code": default_code if failed else None,
        "exit_code": completed.returncode,
        "timed_out": timed_out,
        "process_executed": True,
        "expected_mods": list(expected_mods),
        "loaded_mods": list(parsed.get("loaded_mods", [])) if parsed else [],
        "missing_mods": effective_missing_mods if parsed else list(expected_mods),
        "runtime_registries": dict(parsed.get("runtime_registries", {})) if parsed else {},
        "exercised_counts": dict(parsed.get("exercised_counts", {})) if parsed else {},
        "errors": all_errors,
        "resource_errors": resource_errors,
        "log_path": project_relative(root, log_path).as_posix() if log_path.is_relative_to(root) else str(log_path),
        "acceptance_evidence": False,
    }
    if side == "client":
        summary["reached_title"] = bool(parsed.get("reached_title")) if parsed else False
        summary["client_stages_seen"] = seen_stages
        summary["client_environment"] = env_diag
        summary["client_diagnostics"] = client_diag

    if write_workspace_summary:
        out_file = workspace / ".modport" / "probes" / f"neoforge-{side}-probe{_package_probe_suffix(package_index)}.json"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(out_file, (json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
    return summary
