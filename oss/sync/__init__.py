"""Harness sync adapters. `capture` reads a harness's local state into normalised, redacted records;
`hydrate` writes memory.fact and convention records into another harness's native memory file.
Deterministic: no model calls, no network."""
SCHEMA_VERSION = 1
RECORD_TYPES = ("history.turn", "memory.fact", "setting", "decision", "convention")
