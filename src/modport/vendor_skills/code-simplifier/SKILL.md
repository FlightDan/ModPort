---
name: code-simplifier
description: Keep target migration code clear while preserving behavior.
---

# ModPort Code Simplifier

Apache-2.0 adaptation (`LICENSE` / `NOTICE`) of Anthropic `code-simplifier`.

- Touch only migrated files; zero edits is valid.
- Preserve observable behavior and check mixins/reflection/datagen before removing symbols.
