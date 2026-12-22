# VLC Album Importer

Local playlist/album import and catalog-first music tagging for VLC on iOS, using a-Shell and Python. No project-operated server or paid API key is required. The importer accesses external music metadata services and the selected source over the network.

**Current pre-release:** `2.2.1-rc6`. The Python file is byte-identical to the candidate validated on the original iPhone. This is an independent project, not affiliated with VLC, Apple, YouTube or a-Shell.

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

The existing shortcut passes a playlist URL (optionally Base64-encoded) and the format to the Python script in a-Shell. The intended target is `~/Documents/vlc_import.py`, after `jump VLC`. Long-running imports should run in the full a-Shell app, not the limited Shortcuts extension.

The signed shortcut export is **not included in this draft**. It must be supplied by its creator and inspected before publication. The command-line path works independently of the shortcut.

## Read-only diagnostics and metadata-only mode

From the intended VLC folder:

```sh
python3 ~/Documents/vlc_import.py --scan-library
python3 ~/Documents/vlc_import.py --probe-genre-catalog YOUR_CACHED_PLAYLIST_ID
python3 ~/Documents/vlc_import.py --metadata-only flac 'https://www.youtube.com/playlist?list=YOUR_PLAYLIST_ID'
```

The first command inventories the local library and writes a report to Documents; the second proposes genre evidence for a cached playlist. Neither changes music tags. The third may change metadata and fetch artwork, but does not redownload audio. Do not run imports or maintenance concurrently. Cache and diagnostic reports may contain personal filenames, paths and library details; do not publish them.

## Known limitations

- Not every album edition, source recording, cover or genre can be identified. Conservative fallback or a provisional status is intentional.
- Genre refinement is not a universal classifier: exact catalog evidence or reviewed records are required. The bundled reviewed genre record is album-specific, not an online genre service.
- Changing a cached playlist's sequence can require manual review. Unavailable, restricted or blocked entries may remain missing; access controls are not to be bypassed.
- Converting a lossy source to FLAC/WAV cannot restore lost audio quality.
- External services and iOS permissions can change. A successful import on one device is not a guarantee of success on all devices.
- The CLI currently uses German diagnostic messages.

Use the importer only for content you are authorized to download and store, and respect applicable law and service terms. Music, artwork, service responses and third-party software are not distributed with this draft and are not licensed by this project.

## Validation

The private RC6 development checkpoint recorded 200 passing offline software tests. Device validation included a read-only genre probe, an existing-library metadata update and a successful regular import reported by the original user. The public draft includes a small synthetic smoke-test subset, not the private historical fixtures or reports. It does not claim independent verification on other phones.

Run the included tests from the repository root:

```sh
python3 -m unittest discover -s tests -v
```

The expected SHA-256 of `vlc_import.py` is in `SHA256SUMS`.

## License

License selection is pending the repository owner's approval. MIT is proposed for the original project code only; upstream dependencies retain their own licenses. Do not treat this private draft as a licensed public release yet.
