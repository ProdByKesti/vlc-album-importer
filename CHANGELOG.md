# Changelog

## 2.2.1-rc8-v10 (release candidate)

- Refine presentation-only title suffixes and collaboration prefixes while preserving guest credits and recording qualifiers.
- Add read-only title audits, external playlist comparisons and bounded catalog diagnostics with automatic JSON reports.
- Add conservative album identity fallback without treating uncertain editions as verified recordings.
- Integrate approved-plan FLAC TITLE-only repair with same-version source binding, preflight checks, per-file atomic replacement and audio-integrity verification.
- Validated the exact installed candidate on the original iPhone: 26 title corrections across two stages, zero remaining eligible proposals, verified rollback. Local regression and repair tests passed (224 + 12). Catalog coverage and independent device validation remain limited; 13 ambiguous files and protected titles are not automatically repaired.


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
