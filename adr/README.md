# Architecture Decision Records

Each record captures what was chosen, the alternatives considered, and why.

| ADR                                                             | Title                                                          |
| --------------------------------------------------------------- | -------------------------------------------------------------- |
| [ADR-001](001-clean-room-reimplementation-of-voluptuous.md)     | Clean-room reimplementation of voluptuous                      |
| [ADR-002](002-mit-license.md)                                   | MIT license                                                    |
| [ADR-003](003-astro-starlight-for-documentation.md)             | Astro Starlight for documentation                              |
| [ADR-004](004-single-validation-engine.md)                      | A single validation engine (no codegen, revised by ADR-011)    |
| [ADR-005](005-pure-python-no-required-dependencies.md)          | Pure Python, no required runtime dependencies                  |
| [ADR-006](006-python-support-floor.md)                          | Python support floor (requires-python >=3.12)                  |
| [ADR-007](007-self-validation-protocol.md)                      | A self-validation protocol for types                           |
| [ADR-008](008-type-to-validator-registry.md)                    | A type-to-validator registry for schema builders (reversed)    |
| [ADR-009](009-call-time-validation-context.md)                  | Call-time validation context                                   |
| [ADR-011](011-opt-in-compiled-schema.md)                        | An adaptive compiled schema variant (codegen)                  |
| [ADR-012](012-trusted-construction-without-validation.md)       | Trusted construction without validation                        |
| [ADR-013](013-markers-on-annotated-fields.md)                   | A field-metadata spec for Annotated dataclass/TypedDict fields |
| [ADR-014](014-annotation-driven-argument-decorator.md)          | An annotation-driven argument-validation decorator             |
| [ADR-015](015-structured-errors-and-localization.md)            | Structured errors, human-first messages, and localization      |
| [ADR-016](016-remove-serde-loaders-and-dumpers.md)              | Remove the serde loaders and dumpers                           |
| [ADR-017](017-numeric-tower-for-float.md)                       | Honor the numeric tower for a bare `float`                     |
| [ADR-018](018-generic-schema-result.md)                         | A `Schema` generic in its result, by annotation only           |
| [ADR-019](019-callables-describe-themselves-to-the-encoders.md) | Callables describe themselves to the encoders                  |
| [ADR-020](020-all-is-a-pipeline-in-the-encoders.md)             | `All` is a pipeline in the encoders                            |
