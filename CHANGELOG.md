# Changelog

## 2.2.1

- Improved catalog-first ordered evidence and bounded artist-discography discovery.
- Refined album identity, recording and edition checks, and genre evidence fallback.
- Corrected the genre-probe search path and improved handling of artwork and catalog evidence.
- Preserved the existing CLI and Shortcut interface, conservative access-restriction handling, and audio-integrity safeguards.
- Validated the exact RC7 V2 build with 230 offline tests, a read-only device probe, guarded installation and two user-reported regular album imports. Eight public smoke checks passed against the same source.

The published build retains the internal `2.2.1-rc7-v2` identifier so that its bytes remain identical to the validated candidate. Broader device and catalog coverage remain unverified. No private library data, music, artwork, cookies or diagnostic reports are distributed.

## 2.2.1-rc6

- Catalog-first ordered album matching and official title display, with separate recording-confidence checks.
- Conservative handling of ambiguous editions and recording variants.
- Album-level genre and artwork evidence, Wikidata refinement and a bundled identity-bound reviewed genre record.
- Protection of existing reviewed metadata and refined genres on relevant re-import paths.
- Single-file atomic metadata updates, audio-payload integrity checks, read-only library scans and catalog capture.
- Retains the existing command-line and Apple Shortcut interface.

Release candidate validated locally and on the original iPhone; broader installation compatibility and catalog coverage remain open. No music, artwork, authentication files or personal library data are included.
