---
title: Home Assistant
description: How Home Assistant runs on Probatio, and how integration and library code written for voluptuous moves over.
---

Home Assistant Core has validated its configuration with Probatio since 2026.9.
Before that it ran on voluptuous, and its schemas are still written against
voluptuous's API: the `config_validation` helper is one of the largest bodies of
voluptuous-style schemas there is. Probatio mirrors that API, which is what made
the switch possible. This page is for the code around Core: custom integrations
and libraries whose schemas were written for voluptuous.

## The simple case: change the import

Home Assistant code does not import voluptuous names one by one. The idiom is
`import voluptuous as vol`, with every schema written against the `vol.`
namespace: `vol.Schema`, `vol.Required`, `vol.Optional`, `vol.All`. That idiom
makes the migration a one-line diff, with every `vol.` reference untouched:

```diff
-import voluptuous as vol
+import probatio as vol
```

The rest of the file does not change. This runs on Probatio as-is:

```python
import probatio as vol

CONFIG_SCHEMA = vol.Schema(
    {
        vol.Required("name"): str,
        vol.Optional("port", default=8123): int,
    }
)

CONFIG_SCHEMA({"name": "living-room"})  # {'name': 'living-room', 'port': 8123}
```

The names, signatures, and behavior match. `Required`, `Optional`, `All`, `Any`,
`Coerce`, `Range`, `In`, the markers, the error classes: same surface, fresh
implementation.

## The harder case: code that imports voluptuous internals

Not everything imports the public API. Some dependencies reach into voluptuous
_internals_. Home Assistant's `annotatedyaml`, for example, imports
`voluptuous.schema_builder._compile_scalar` directly. You cannot change the
import in code you do not own.

For that, Probatio ships `install_as_voluptuous`. Call it once at process
startup, before anything imports voluptuous:

<!-- verify: skip -->

```python
from probatio.compat import install_as_voluptuous

install_as_voluptuous()
```

Home Assistant itself does this at startup, so inside Home Assistant an
`import voluptuous` in a custom integration or one of its dependencies already
resolves to Probatio. Call it yourself only in a process you own, like a test
harness or a standalone tool.

It registers a small voluptuous-shaped shim, backed by Probatio, into
`sys.modules` under the `voluptuous` name, so every later `import voluptuous`
resolves to Probatio for the rest of the process. It is process-wide, so call it
from an application entry point, not from library code, and call it early: if a
real voluptuous was already imported, it is shadowed and a `RuntimeWarning` is
emitted, since references already taken to the real module will not update. The
[Compatibility](/getting-started/compatibility/) page covers exactly what it
registers and when to call it.

## It is tested against the real thing

This is not a paraphrase of compatibility. Before the switch, Probatio was
validated against Home Assistant's own `config_validation` test suite with
voluptuous swapped out through `install_as_voluptuous`. The only tests that
failed asserted the exact voluptuous-rendered error string, which Probatio
deliberately renders differently (a dotted path instead of `@ data[...]`, see
the [compatibility matrix](/reference/compatibility-matrix/)). Getting there
surfaced real compatibility gaps that isolated unit tests had missed, like
`Remove(key)` keeping a value that fails its schema, and the `error_type` tag on
a failed mapping value. Those are fixed.

Core's tests are now written against Probatio, and the suite passes against
this repository's code too, apart from a few cases Core itself marks as
expected failures. The harness in `compat/home_assistant/` reproduces the run
against a Home Assistant checkout (`just ha-proof`), and
`just home-assistant-differential` runs a wider slice of Core's tests against
the Probatio release Core pins and against the current code, side by side.

## Where to next

- [Migrating from voluptuous](/getting-started/migrating-from-voluptuous/): the
  general swap, beyond Home Assistant.
- [Validating a config file](/recipes/config-file/): a worked end-to-end example.
- [Error handling](/guides/error-handling/): paths, multiple errors, and readable
  messages.
