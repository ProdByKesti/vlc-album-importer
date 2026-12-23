# VLC Album Importer

Local playlist/album import and catalog-first music tagging for VLC on iOS, using a-Shell and Python. No project-operated server or paid API key is required. The importer accesses external music metadata services and the selected source over the network.

**Current development build:** `2.2.1-rc8-v10` (release candidate). The Python source is byte-identical to the build installed and audited on the original iPhone. This is an independent project, not affiliated with VLC, Apple, YouTube or a-Shell.

## Downloads

- [Current Python importer](https://raw.githubusercontent.com/ProdByKesti/vlc-album-importer/main/vlc_import.py) — save as `vlc_import.py`; verify the checksum in `SHA256SUMS` from the same revision.
- [Published releases](https://github.com/ProdByKesti/vlc-album-importer/releases) — release notes and available assets.
- [Previous validated RC7 V2 source](https://github.com/ProdByKesti/vlc-album-importer/blob/1c54cc883071649a2f02b9a03eca8d8537dd4ee8/vlc_import.py) — rollback reference.

The Apple Shortcut is a separate `.shortcut` release asset, not part of GitHub's automatically generated source ZIP or TAR.GZ archives. The existing signed shortcut is available as [Album.Download.shortcut](https://github.com/ProdByKesti/vlc-album-importer/releases/download/v2.2.1-rc6/Album.Download.shortcut); use the manual setup below if needed.

## Features

- FLAC, WAV and MP3 output; ordered filenames and disc/track tags when supported by the evidence.
- Apple/iTunes catalog matching, with separate song, album, artwork and genre evidence; optional MusicBrainz and default Wikidata genre refinement.
- Clean official titles where matched, conservative treatment of recording variants and uncertain editions.
- Resumable local cache, existing-file checks, metadata-only operation and atomic tag updates with audio-integrity checks.
- Read-only inventory and diagnostic modes. Existing refined genres and reviewed metadata are protected by the relevant update paths.

## iPhone setup

Requirements: full [a-Shell](https://github.com/holzschu/a-shell), VLC for iOS, Python 3, yt-dlp, Mutagen, and working FFmpeg/FFprobe support. The exact upstream versions and JavaScript support available on a fresh phone can vary. See [yt-dlp dependencies](https://github.com/yt-dlp/yt-dlp#dependencies). A clean installation on a second device has not yet been validated.

1. Save `vlc_import.py` to **On My iPhone / a-Shell** (a-Shell's `~/Documents`).
2. In a-Shell, check the installed dependencies and script:
   ```sh
   python3 -c 'import yt_dlp, mutagen; print("Python imports OK")'
   ffmpeg -version
   ffprobe -version
   python3 ~/Documents/vlc_import.py --help
   ```
   If the Python dependencies are absent, install them with `python3 -m pip install yt-dlp mutagen`. This does not install every optional upstream YouTube runtime requirement.
3. Run `pickFolder`, select the intended VLC media folder, then create the bookmark `VLC` using `bookmark` (rename with `renamemark` if necessary). Verify the location with `jump VLC` and `pwd`. The importer writes into the current directory; check it before starting.
4. For a playlist that you are authorized to download, run the following in the foreground:
   ```sh
   jump VLC
   python3 ~/Documents/vlc_import.py flac 'https://www.youtube.com/playlist?list=YOUR_PLAYLIST_ID'
   ```
   Replace the placeholder with your actual playlist ID. Choose `wav` or `mp3` instead of `flac` if desired.

## Apple Shortcuts

The original shortcut, **Album Download**, has been inspected from its signed workflow export. It uses seven actions and does not embed an account, password, playlist URL or absolute personal directory path.

After completing the a-Shell setup above:

1. Share an authorized playlist URL from YouTube or YouTube Music to the shortcut.
2. Select WAV, FLAC or MP3.
3. The shortcut copies a two-line shell command to the clipboard and opens the full a-Shell app.
4. Paste the command into a-Shell to run it. Check that the `VLC` bookmark resolves to the intended folder before importing. Keep the app in the foreground.

The shortcut does **not** execute the command automatically. It uses Base64 to transport the shared URL without shell-quoting problems; Base64 is not encryption. It replaces the existing clipboard contents.

### Install from a release asset

1. Open the [RC6 release](https://github.com/ProdByKesti/vlc-album-importer/releases/tag/v2.2.1-rc6) on your iPhone and expand **Assets**.
2. If `Album Download.shortcut` is listed, download it and open it in the Shortcuts app.
3. Review its actions and add the shortcut. Complete the a-Shell and VLC setup above before using it.

The file must be exported by its creator with sharing set to **Anyone**. No iCloud sharing link is required. If iOS rejects the signature or the file is unavailable, use the manual instructions below. Installation on another iPhone has not yet been independently verified.

### Recreate the shortcut manually

Enable the share sheet for URLs in the shortcut settings, then add these actions in order:

1. **List:** `wav`, `flac`, `mp3`.
2. **Choose from List:** use the list above.
3. **Text:** insert the Shortcut Input variable.
4. **Base64 Encode:** encode the preceding text, with line breaks disabled.
5. **Text:** construct the following two lines, replacing the bracketed placeholders with the actual magic variables from steps 2 and 4.

   ```text
   jump VLC
   python3 ~/Documents/vlc_import.py [Chosen Item] [Base64 Encoded]
   ```

6. **Copy to Clipboard:** copy the text from step 5.
7. **Open App:** choose a-Shell (full version).

The manual setup and command-line instructions remain available independently of the signed export.

## Read-only diagnostics and metadata-only mode

From the intended VLC folder:

```sh
python3 ~/Documents/vlc_import.py --scan-library
python3 ~/Documents/vlc_import.py --probe-genre-catalog YOUR_CACHED_PLAYLIST_ID
python3 ~/Documents/vlc_import.py --metadata-only flac 'https://www.youtube.com/playlist?list=YOUR_PLAYLIST_ID'
```

The first command inventories the local library and writes a report to Documents; the second proposes genre evidence for a cached playlist. Neither changes music tags. The third may change metadata and fetch artwork, but does not redownload audio. Do not run imports or maintenance concurrently. Cache and diagnostic reports may contain personal filenames, paths and library details; do not publish them.

## Title maintenance (RC8)

From the intended VLC folder, run `python3 ~/Documents/vlc_import.py --audit-titles` to write a read-only title proposal report (`vlc-rc8-v10-title-audit.json`) in a-Shell Documents. Review the report before applying any changes. For an approved report produced by the same exact importer version, run:

```sh
python3 ~/Documents/vlc_import.py --repair-titles ~/Documents/vlc-rc8-v10-title-audit.json
python3 ~/Documents/vlc_import.py --repair-titles ~/Documents/vlc-rc8-v10-title-audit.json --apply
```

The first command is a preview; the second applies the approved FLAC TITLE changes only, after validating the source checksum, current inventory and proposal plan. The repair report is `vlc-rc8-v10-title-repair.json`. Keep a backup. Individual files are atomically replaced; an interrupted multi-file repair can be partial. Protected and ambiguous files are excluded. A zero-proposal audit is not proof that every display title is perfect.

Use `--validate-titles` followed by two to eight authorized playlist URLs for read-only external metadata comparisons and a local audit. No audio is downloaded in these modes. Diagnostic reports may contain personal filenames and catalog responses; do not publish them.

## Known limitations

- Not every album edition, source recording, cover or genre can be identified. Conservative fallback or a provisional status is intentional.
- Genre refinement is not a universal classifier: exact catalog evidence or reviewed records are required. The bundled reviewed genre record is album-specific, not an online genre service.
- Changing a cached playlist's sequence can require manual review. Unavailable, restricted or blocked entries may remain missing; access controls are not to be bypassed.
- Converting a lossy source to FLAC/WAV cannot restore lost audio quality.
- External services and iOS permissions can change. A successful import on one device is not a guarantee of success on all devices.
- The CLI currently uses German diagnostic messages.

Use the importer only for content you are authorized to download and store, and respect applicable law and service terms. Music, artwork, service responses and third-party software are not distributed with this project and are not licensed by this project.

## Validation

RC8 V10: 224 available historical regression tests and 12 local FLAC repair tests passed. On the original iPhone, the title maintenance work corrected 26 titles across two repair stages. The final nine-file repair verified unchanged audio payloads and 926 non-target files; the final audit reported zero remaining eligible proposals among 935 files, with 13 ambiguous files and 625 protected titles excluded from automatic refinement. The exact candidate was installed with a verified RC7 V2 rollback. External metadata comparisons remain incomplete: differing recording durations, ambiguous editions and catalog availability can prevent confirmation. Regular imports on the installed RC8 V10 build and independent second-device installation are not yet verified. No private diagnostic reports or music are included.

The RC7 V2 development checkpoint recorded 230 passing offline tests. Device validation included a read-only catalog/genre probe, guarded installation and two successful regular album imports reported by the original user. Eight public synthetic smoke checks also passed against the release build. The repository includes a small synthetic smoke-test subset, not the private historical fixtures or reports. It does not claim independent verification on other phones.

Run the included tests from the repository root:

```sh
python3 -m unittest discover -s tests -v
```

The expected SHA-256 of `vlc_import.py` is in `SHA256SUMS`.

## License

The original project code and documentation are licensed under the [MIT License](LICENSE). Upstream dependencies retain their own licenses. Third-party music, artwork and service data are not covered by this license.
