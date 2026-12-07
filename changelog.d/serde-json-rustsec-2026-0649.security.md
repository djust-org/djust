- **`serde_json` 1.0.154 → 1.0.157 for RUSTSEC-2026-0649 and RUSTSEC-2026-0650;
  yanked `pin-project-lite` 0.2.17 → 0.2.19.** RUSTSEC-2026-0649: deserializing a
  `RawValue` from a `Map` skipped JSON validation. `pin-project-lite` comes in
  through `tracing`. `Cargo.lock` only: the workspace already requires
  `serde_json = "1.0"`, so no `Cargo.toml` changes, and `cargo audit` is clean.
