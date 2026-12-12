# ModPort Agent Rules (`workflow v1`)

- Keep every source mod ID, registry ID, 1.21+/26.x singular datapack path (`recipe/`, `loot_table/`, `tags/block/`), asset, and lang key; never stub/delete mechanics, fabricate checks, or add unsolicited SHA-1/SHA-256/checksum/fingerprint gates.
- NeoForge `META-INF/accesstransformer.cfg`: use exact bytecode descriptors (`public`, `protected`, `-f` e.g. `public-f` for `final`), dot class names (`$` for nested), and explicit field or JVM method signatures without wildcards.
- Reserve `action="abort"` or `action="escalate"` strictly for proved external blockers or operator-only intervention.
