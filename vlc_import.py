#!/usr/bin/env python3
"""VLC Album Importer 2.2.1-rc8-v10 – a-Shell foreground, yt-dlp + Mutagen."""
import argparse
import os
import shutil
import hashlib
from urllib.error import HTTPError
from uuid import uuid4
import base64
import json
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urlencode
from urllib.request import Request, urlopen

VERSION = '2.2.1-rc8-v10'
UA = 'VLCAlbumImporter/'+VERSION+' (personal local music tagger)' + (' (' + os.environ['VLC_IMPORT_CONTACT'] + ')' if os.environ.get('VLC_IMPORT_CONTACT') else '')
MB = 'https://musicbrainz.org/ws/2/'
FORMATS = ('flac', 'wav', 'mp3')


def norm(s):
    s = unicodedata.normalize('NFKC', str(s or '')).casefold().replace('∈', 'e')
    return ''.join(c for c in s if c.isalnum())


def clean_title(s):
    s = str(s or '').strip()
    s = re.sub(r"([\[(](?:definitive|deluxe|extended|expanded)(?: edition)?)\s+full album([\])])$", r"\1\2", s, flags=re.I)
    pattern = r'\s*[\[(](?:full album(?: stream| visual experience)?(?:\s+\d{4})?|official (?:audio stream|audio|video|music video|visual(?:i[sz]er)?|lyric video|lyrics video|visual video)|lyrics?|visuali[sz]er|album stream(?:\s+\d{4})?|playlist)[\])]\s*$'
    while True:
        cleaned = re.sub(pattern, '', s, flags=re.I).strip()
        if cleaned == s: return s
        s = cleaned


def track_title(s, artist=''):
    s = re.sub(r'^\d{1,3}\.\s+', '', clean_title(s))
    parts = re.split(r'\s+[-–—]\s+', s, maxsplit=1)
    if len(parts) == 2 and artist:
        if norm(parts[0]) == norm(artist): s = clean_title(parts[1])
        elif norm(parts[1]) == norm(artist): s = clean_title(parts[0])
    return re.sub(r'^\d{1,3}\.\s+', '', s)


def title_keys(s, artist=''):
    s = track_title(s, artist)
    base = re.sub(r'\s+(?:[\[(]\s*)?(?:feat\.?|ft\.?|featuring)\s+.+$', '', s, flags=re.I).strip()
    return {norm(s), norm(base)} - {''}


def title_variant(s, artist=''):
    """Only known annotations, never generic parentheses or remix names."""
    s = track_title(s, artist)
    s = re.sub(r'\s*[\[(]\s*explicit\s*[\])]\s*', ' ', s, flags=re.I).strip()
    feat = re.search(r'\s+(?:[\[(]\s*)?(?:feat\.?|ft\.?|featuring)\s+(.+)$', s, flags=re.I)
    # A version qualifier after a guest credit is not part of the guest name.
    # Refuse relaxed matching rather than discard an unknown qualifier.
    if feat and (re.search(r'[\[(]',feat.group(1)) or re.search(r'\b(?:remix|live|acoustic|edit|version|instrumental|remaster(?:ed)?|sped up|slowed)\b',feat.group(1),re.I)):
        return '', '', ''
    guest = norm(feat.group(1)) if feat else ''
    if feat: s = s[:feat.start()].strip()
    label = re.search(r'\s*[\[(](interlude|original mix)[\])]\s*$', s, flags=re.I)
    kind = norm(label.group(1)) if label else ''
    if label: s = s[:label.start()].strip()
    return norm(s), guest, kind


def compatible_title(a, b, artist=''):
    ka, ga, va = title_variant(a, artist)
    kb, gb, vb = title_variant(b, artist)
    return bool(ka and ka == kb and (not ga or not gb or ga == gb)
                and (not va or not vb or va == vb))


def duplicate_ids(entries):
    groups = {}
    for i, e in enumerate(entries):
        if e.get('id'): groups.setdefault(e['id'], []).append(i)
    return {vid: positions for vid, positions in groups.items() if len(positions) > 1}


def duplicate_positions(entries):
    return {i for positions in duplicate_ids(entries).values() for i in positions}


def close_duration(entry, track, tolerance):
    try:
        return bool(float(entry.get('duration') or 0) > 0 and float(track.get('length') or 0) > 0
                    and abs(float(entry['duration'])-float(track['length'])/1000) <= tolerance)
    except (TypeError, ValueError):
        return False


def credit(obj):
    return ''.join((x.get('name') or x.get('artist', {}).get('name', '')) + x.get('joinphrase', '') for x in obj.get('artist-credit', []))


def fetch(url, limit=8_000_000):
    with urlopen(Request(url, headers={'User-Agent': UA}), timeout=12) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Antwort zu gross')
    return data


_last_mb = 0.0
_mb_genre_blocked_until = 0.0


def musicbrainz_enabled():
    return os.environ.get('VLC_IMPORT_MUSICBRAINZ','').strip()=='1'


def mb(path, **params):
    global _last_mb, _mb_genre_blocked_until
    time.sleep(max(0, 1.1 - (time.monotonic() - _last_mb)))
    _last_mb = time.monotonic()
    try:
        return json.loads(fetch(MB + path + '?' + urlencode({'fmt': 'json', **params})))
    except HTTPError as exc:
        if exc.code in (429,503): _mb_genre_blocked_until=time.monotonic()+120
        raise


def lucene(s):
    return '"' + str(s).replace('\\', '\\\\').replace('"', '\\"') + '"'


def safe(s):
    s = re.sub(r'[\x00-\x1f/\\:*?"<>|]', '_', str(s)).strip(' .')
    return s.encode('utf-8')[:120].decode('utf-8','ignore') or 'Playlist'


def canonical_url(value):
    u = urlparse(value.strip())
    if u.scheme != 'https' or u.hostname not in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be'}:
        raise ValueError('Nur HTTPS-YouTube-Links werden akzeptiert.')
    q = parse_qs(u.query)
    pid = q.get('list', [''])[0]
    if pid and re.fullmatch(r'[A-Za-z0-9_-]{1,120}', pid):
        return 'https://www.youtube.com/playlist?list=' + pid, pid
    raise ValueError('Bitte eine Playlist teilen, deren URL list= enthaelt.')


def album_key(title):
    return norm(re.sub(r"\b(definitive|deluxe|extended|expanded)\s+(?:edition|version)\b", r"\1", clean_title(title), flags=re.I))

def album_guess(title):
    title = clean_title(title)
    parts = re.split(r'\s+[-–—]\s+', title, maxsplit=1)
    return (parts[0], parts[1]) if len(parts) == 2 else ('', title)

def search_title(title, entries):
    if album_guess(title)[0]: return title
    from collections import Counter
    hints=[]; prefixes=[]
    for e in entries:
        a=e.get('artist')
        if not isinstance(a,str) or not a.strip():
            a=e.get('uploader') or e.get('channel') or ''
            a=re.sub(r'\s+-\s+Topic$', '', a) if isinstance(a,str) and a.endswith(' - Topic') else ''
        if a: hints.append(a.strip())
        parts=re.split(r'\s+[-–—]\s+',clean_title(e.get('title')),maxsplit=1)
        if len(parts)==2 and all(parts):
            prefixes.append(parts[1] if norm(parts[0])==norm(title) else parts[0])
    def consensus(values, minimum):
        if not values: return ''
        key,n=Counter(norm(x) for x in values).most_common(1)[0]
        if key and n>=minimum and n>=len(entries)*.6 and all(norm(x)==key for x in values):
            return next(x for x in values if norm(x)==key)
        return ''
    a=consensus(hints,2) or consensus(prefixes,3)
    if a and all(norm(x)==norm(a) for x in hints+prefixes):
        cleaned=clean_title(title)
        head, sep, tail=cleaned.partition(':')
        if sep and norm(head)==norm(a) and tail.strip(): cleaned=tail.strip()
        return a+' – '+cleaned
    return title



def edition_base(title):
    """Search family only. Do not equate remixes, live or remastered recordings."""
    return re.sub(r'\s*[\[(](?:deluxe|expanded|extended|definitive|anniversary)(?:\s+(?:edition|version))?[\])]\s*$', '', clean_title(title), flags=re.I).strip()


def presentation_title(value):
    """Strip known video-presentation labels only, not recording qualifiers."""
    value=str(value or '').strip()
    while True:
        cleaned=clean_title(value)
        cleaned=re.sub(r'\s*[\[(](?:official (?:audio|music|video) stream|official audio upload)[\])]\s*$', '', cleaned, flags=re.I).strip()
        cleaned=re.sub(r'\s*[\[(](?:(?:hd|4k|uhd|1080p|2160p) upgrade|official (?:hd|4k|uhd) (?:music )?video)[\])]\s*$', '', cleaned, flags=re.I).strip()
        cleaned=re.sub(r'\s+(?:[-–—]\s+)?(?:a visual accompaniment)\s*$', '', cleaned, flags=re.I).strip()
        cleaned=re.sub(r'\s*[\[(]storyboard film[\])]\s*$', '', cleaned, flags=re.I).strip()
        if cleaned==value: return cleaned
        value=cleaned


def contextual_title(value, artist='', album=''):
    """Display/grouping evidence: exact artist credit on either edge, optionally
    followed by the exact album name. Never use as strict recording evidence."""
    raw=presentation_title(value)
    def unquote(text):
        text=presentation_title(text).strip()
        for left,right in [('"','"'),('“','”'),('‘','’'),("'","'")]:
            if len(text)>2 and text.startswith(left) and text.endswith(right):
                return text[1:-1].strip()
        return text
    # The separator may have no whitespace (artist- "song"), or be doubled.
    # Only remove it if the entire edge is the known artist, never an arbitrary
    # hyphen inside a song or band name.
    if artist:
        a=re.escape(artist.strip())
        sep=r'\s*[-–—]+\s*'
        prefix=re.match(r'^'+a+sep+r'(.+)$',raw,re.I)
        suffix=re.match(r'^(.+?)'+sep+a+r'$',raw,re.I)
        if prefix: return unquote(prefix.group(1)),True
        if suffix: return unquote(suffix.group(1)),True
    parts=re.split(r'\s+[-–—]\s+',raw)
    def artist_segment(part):
        part=presentation_title(part)
        if artist and norm(part)==norm(artist): return True
        if not artist or not album: return False
        m=re.fullmatch(r'(.+?)\s*\((.+)\)\s*',part) or re.fullmatch(r'(.+?)\s*\[(.+)\]\s*',part)
        return bool(m and norm(m.group(1))==norm(artist) and album_key(m.group(2))==album_key(album))
    if len(parts)>1 and artist_segment(parts[0]):
        return unquote(' - '.join(parts[1:])), True
    if len(parts)>1 and artist_segment(parts[-1]):
        return unquote(' - '.join(parts[:-1])), True
    return unquote(raw),False


def display_source_title(title, artist='', album=''):
    """Remove source presentation labels, not audio-version qualifiers.

    This is for display and album-level evidence only, never strict matching.
    """
    title,_=contextual_title(title,artist,album)
    title=track_title(title,artist)
    if artist and album:
        parts=re.split(r'\s+[-–—]\s+',title)
        if len(parts)>1 and norm(parts[-1]) in {norm(album),norm(edition_base(album))}:
            title=' - '.join(parts[:-1]).strip()
    return title



def refine_source_display_title(title, artist, album, entry, entries):
    """Additional presentation-only cleanup. Never use for catalog matching.

    Require the original source title to corroborate a proposed change. Exact
    catalog titles and recording evidence are deliberately handled elsewhere.
    """
    if not isinstance(title, str) or not title.strip() or not artist or not album:
        return title
    if not isinstance(entry, dict) or not isinstance(entries, list):
        return title
    raw = str(entry.get('title') or '').strip()
    if not raw or not entry.get('id') or sum(e.get('id') == entry['id'] for e in entries) != 1:
        return title
    if entry.get('track'):  # structured source title is stronger than presentation text
        return title
    # Reviewed, identity-bound exceptional music-video presentation title.
    reviewed = "Radiohead ALL I NEED video for MTV's EXIT CAMPAIGN"
    if (entry['id'] == 'DV1hQSt2hSE' and norm(artist) == 'radiohead'
            and album_key(album) == album_key('In Rainbows')
            and raw == reviewed and title == reviewed):
        return 'All I Need'
    # Existing collaboration context may already prove a safer display than
    # the old stored provisional title. Reuse it for legacy titles as well as
    # new imports, but only with exact source correspondence and album evidence.
    if display_source_title(raw, artist, album) == title:
        context = collaboration_source_context(album, entries)
        if (context and norm(context[0]) == norm(artist)
                and album_key(context[1]) == album_key(album)):
            index = next(i for i, e in enumerate(entries) if e.get('id') == entry['id'])
            proposed = context[2][index]['title']
            if proposed and proposed != title:
                return proposed
    # Generic cases require an explicit artist prefix and exact correspondence
    # with the existing display pipeline. Do not edit unrelated manual titles.
    prefix = r'^' + re.escape(artist.strip()) + r'\s+[-–—]\s+'
    # A recording qualifier and a presentation label can share parentheses.
    # Keep the qualifier verbatim, removing only the exact terminal video label.
    # Require exact source/display agreement, or independently corroborated
    # collaboration context. Never use this for recording matching.
    mixed = (r'\((?P<qualifier>(?:remix|live|acoustic|instrumental|demo|reprise|remaster(?:ed)?|'
             r'extended mix|club mix|radio edit)\b[^()\[\]]*?)\s+[-–—]\s+'
             r'Official (?:Audio|Video|Music Video|Lyric Video|Lyrics Video|HD Video|4K Video|UHD Video|Audio Stream)\)')
    groups=list(re.finditer(mixed,title,re.I)); raw_groups=list(re.finditer(mixed,raw,re.I))
    if len(groups)==len(raw_groups)==1 and groups[0].group(0)==raw_groups[0].group(0):
        authorized=bool(re.match(prefix,raw,re.I) and display_source_title(raw,artist,album)==title)
        if not authorized:
            context=collaboration_source_context(album,entries)
            if context and norm(context[0])==norm(artist) and album_key(context[1])==album_key(album):
                index=next(i for i,e in enumerate(entries) if e.get('id')==entry['id'])
                authorized=bool(context[2][index]['title']==title and collaboration_display_title(raw,artist,album)==title)
        if authorized and title[:groups[0].start()].strip():
            proposed=title[:groups[0].start()]+'('+groups[0].group('qualifier').rstrip()+')'+title[groups[0].end():]
            return proposed
    if not re.match(prefix, raw, re.I) or display_source_title(raw, artist, album) != title:
        return title
    # The presentation label may precede the recording qualifier. Keep the
    # entire qualifier; do not strip clean/explicit or change recording matches.
    reverse_mixed = (r'\(Official (?:Audio|Video|Music Video|Lyric Video|Lyrics Video|HD Video|4K Video|UHD Video|Audio Stream)'
                     r'\s+[-–—]\s+(?P<qualifier>(?:clean version|explicit version|remix|live|acoustic|instrumental|demo|reprise|remaster(?:ed)?|extended mix|club mix|radio edit)\b[^()\[\]]*)\)')
    groups=list(re.finditer(reverse_mixed,title,re.I)); raw_groups=list(re.finditer(reverse_mixed,raw,re.I))
    if len(groups)==len(raw_groups)==1 and groups[0].group(0)==raw_groups[0].group(0) and title[:groups[0].start()].strip():
        g=groups[0]
        return title[:g.start()]+'('+g.group('qualifier').strip()+')'+title[g.end():]
    # Explicit video-presentation label immediately before a terminal guest
    # credit. Keep the entire guest credit and any recording qualifier.
    # This is display-only, with the same exact source/artist guards above.
    guest_label = (r'\s+\((?:Official (?:Audio|Video|Music Video|Lyric Video|Lyrics Video|'
                   r'HD Video|4K Video|UHD Video|Audio Stream))\)'
                   r'(?=\s+(?:feat\.?|ft\.?|featuring)\s+\S)')
    proposed = re.sub(guest_label, '', title, count=1, flags=re.I).strip()
    if proposed != title and proposed and re.search(guest_label, raw, re.I):
        return proposed
    # A redundant '(Audio) (Official Audio)' is unambiguous presentation
    # evidence. A lone '(Audio)' is not sufficient for this new rule.
    if re.search(r'\s+\(Audio\)\s+\(Official Audio\)\s*$', raw, re.I):
        proposed = re.sub(r'\s+\(Audio\)\s*$', '', title, flags=re.I).strip()
        return proposed or title
    # A repeated exact album suffix on separate, artist-prefixed source titles
    # is album-presentation evidence, not a recording-version designation.
    # Do not generalize to deluxe/edition aliases, or version-like album names.
    if re.search(r'\b(?:live|remix|mix|edit|version|demo|acoustic|instrumental|remaster(?:ed)?|reprise|deluxe|edition|session|mono|stereo|unplugged|sped|slowed|radio|extended|alternate|alternative|bonus|take)\b', album, re.I):
        return title
    suffix = r'\s+\(' + re.escape(album.strip()) + r'\)\s*$'
    if not re.search(suffix, title, re.I) or not re.search(suffix, raw, re.I):
        return title
    support = {e.get('id') for e in entries if e.get('id') and not e.get('track')
               and re.match(prefix, str(e.get('title') or ''), re.I)
               and re.search(suffix, str(e.get('title') or ''), re.I)}
    if len(support) < 3:
        return title
    proposed = re.sub(suffix, '', title, flags=re.I).strip()
    if not proposed or norm(proposed) == norm(album):
        return title
    return proposed


def finalize_display_title(tags, status, entries, i, *, catalog_plan=None,
                           catalog_display_title_assigned=False, soundtrack=None, manual_group=False):
    """The regular import's existing two-stage display-only rules, shared with read-only probes."""
    if status == 'provisional' and not catalog_plan and tags.get('albumartist') and norm(tags['albumartist'])!='variousartists' and i not in duplicate_positions(entries):
        tags['title']=display_source_title(tags.get('title'),tags['albumartist'],tags.get('album')) or tags['title']
    if (status == 'provisional' and not catalog_plan and not catalog_display_title_assigned
            and not soundtrack and not manual_group and tags.get('albumartist')
            and norm(tags['albumartist']) != 'variousartists' and i not in duplicate_positions(entries)):
        tags['title']=refine_source_display_title(tags.get('title'),tags['albumartist'],tags.get('album'),entries[i],entries)
    return tags


def source_credit_parts(value):
    """Explicit first-billed name and optional guests; do not split band names
    on ampersands or the word 'and'. Never use this for audio verification."""
    value=str(value or '').strip()
    m=re.fullmatch(r'(.+?)\s*\(\s*(?:feat\.?|ft\.?|featuring)\s+([^()]+)\)',value,flags=re.I)
    if m:
        lead,guests=source_credit_parts(m.group(1))
        return lead,', '.join(x for x in (guests,m.group(2).strip()) if x)
    parts=value.split(',',1)
    if len(parts)==2 and all(x.strip() for x in parts):
        return parts[0].strip(),parts[1].strip()
    return value,''


def collaboration_display_title(raw, artist, album, grouping=False):
    # Keep meaningful versions (live/remix/demo/etc.) and suffix guest credits.
    raw=display_source_title(raw,artist,album)
    parts=re.split(r'\s+[-–—]\s+',raw,maxsplit=1)
    guests=''
    if len(parts)==2:
        lead,guests=source_credit_parts(parts[0])
        if norm(lead)==norm(artist): raw=parts[1]
        else: guests=''
    # Presentation labels may occur before a guest credit; also handle the
    # common transposition in 'Offiical Audio'. This is display/grouping only.
    raw=re.sub(r'\s*[\[(](?:(?:official|offiical) (?:audio|video|music video)|audio)[\])]\s*', ' ',raw,flags=re.I).strip()
    raw=display_source_title(raw,artist,album)
    # For prefix-only collaborators preserve the original credit in the source
    # filename/cache; use an explicit neutral 'with' label for display.
    if guests and not grouping:
        credit_match=re.search(r'\b(?:feat\.?|ft\.?|featuring|with)\s+(.+)$',raw,re.I)
        already=norm(credit_match.group(1)) if credit_match else ''
        extra=[g.strip() for g in guests.split(',') if g.strip() and norm(g) not in already]
        if extra: raw += ' (with '+', '.join(extra)+')'
    return raw


def collaboration_source_context(title, entries):
    """Conservative album-only inference from repeated first-billed credits.

    Require three distinct solo anchors, a collaboration, at least 60% source
    coverage, and no contradictory first-billed or explicit artist. This avoids
    interpreting a compilation or guest-only appearances as a single artist.
    """
    from collections import Counter
    dup=duplicate_positions(entries)
    rows=[]
    for i,e in enumerate(entries):
        if i in dup: continue
        raw=display_source_title(e.get('title'))
        parts=re.split(r'\s+[-–—]\s+',raw,maxsplit=1)
        if len(parts)!=2 or not all(parts): continue
        lead,guests=source_credit_parts(parts[0])
        if lead and parts[1]: rows.append((lead,guests,parts[1]))
    solo=Counter(norm(a) for a,g,t in rows if not g)
    if not solo: return None
    key,_=solo.most_common(1)[0]
    if not key or any(norm(a)!=key for a,g,t in rows): return None
    anchors={norm(t) for a,g,t in rows if not g}-{''}
    supported={norm(t) for a,g,t in rows}-{''}
    if len(anchors)<3 or not any(g for a,g,t in rows) or len(supported)*5<len(entries)*3: return None
    if any(e.get('artist') and norm(source_credit_parts(e['artist'])[0])!=key for i,e in enumerate(entries) if i not in dup): return None
    # Prefer the common solo spelling over dotted aliases, preserving case.
    artist=Counter(a for a,g,t in rows if not g).most_common(1)[0][0]
    heading=clean_title(title)
    head,sep,tail=heading.partition(':')
    if sep and norm(head)==key and tail.strip(): heading=tail.strip()
    old_artist,album=album_guess(heading)
    if old_artist and norm(old_artist)!=key: return None
    if not album: return None
    display=[dict(e,title=collaboration_display_title(e.get('title'),artist,album),
                  _group_title=collaboration_display_title(e.get('title'),artist,album,grouping=True)) for e in entries]
    return artist,album,display


def simple_source_album_context(title, entries):
    """Independent, repeatable source evidence, not a catalog verification.

    Ignore only specifically recognized video presentation labels. Conflicting
    explicit artists and ambiguous separators prevent offline artist inference.
    """
    dup=duplicate_positions(entries)
    clean=[dict(e,title=display_source_title(e.get('title'))) for e in entries]
    valid=[e for i,e in enumerate(clean) if i not in dup and e.get('title')]
    if len(valid)<3: return None
    inferred=search_title(title,valid)
    artist,album=album_guess(inferred)
    if not artist or not album: return None
    # An album heading alone cannot supply the stronger new fallback evidence.
    keys=set()
    for e in valid:
        song,credited=contextual_title(e['title'],artist,album)
        parts=re.split(r'\s+[-–—]\s+',e['title'],maxsplit=1)
        if credited: keys.add(norm(song))
        elif len(parts)==2: return None
        elif norm(e.get('artist'))==norm(artist) or norm(e.get('uploader'))==norm(artist+' - Topic') or norm(e.get('channel'))==norm(artist+' - Topic'):
            keys.add(norm(e['title']))
        if e.get('artist') and norm(e['artist'])!=norm(artist): return None
    if len(keys-{''})<3 or len(keys-{''})*5<len(entries)*3: return None
    return artist,album,[dict(e,title=display_source_title(e.get('title'),artist,album)) for e in entries]


def sparse_source_album_context(title, entries):
    """Album-only fallback for mixed bare/prefixed track titles.

    Absence of a credit is neutral, not a conflicting vote. Require distinct
    nonduplicated anchors distributed across the sequence, no contradictory
    credits, and extra support when fewer than half the tracks name the artist.
    Never use this inference to verify an individual recording.
    """
    from collections import Counter
    heading=clean_title(title)
    if not heading or re.search(r'\b(?:playlist|compilation|various artists|mix|shuffle|greatest hits)\b',heading,re.I): return None
    n=len(entries); dup=duplicate_positions(entries)
    if n<6: return None
    rows=[]
    for i,e in enumerate(entries):
        if i in dup: continue
        raw=display_source_title(e.get('title'))
        parts=re.split(r'\s+[-–—]\s+',raw,maxsplit=1)
        if len(parts)==2 and all(parts):
            rows.append((i,parts[0],parts[1]))
    if not rows: return None
    # Full credits first: never mistake a comma-containing band for its first word.
    key=norm(rows[0][1])
    if not key or any(norm(a)!=key for i,a,t in rows): return None
    artist=Counter(a for i,a,t in rows).most_common(1)[0][0]
    if any(e.get('artist') and norm(e['artist'])!=key for i,e in enumerate(entries) if i not in dup): return None
    old_artist,album=album_guess(heading)
    if old_artist and norm(old_artist)!=key: return None
    if not album: return None
    if key in {'variousartists','unknown','unknownartist','playlist'}: return None
    clean=[dict(e,title=display_source_title(e.get('title'),artist,album)) for e in entries]
    # Count distinct songs rather than repeated titles or IDs. Require anchors
    # spread across the playlist, not a single block of a mixed compilation.
    distinct={norm(clean[i]['title']) for i,a,t in rows}-{''}
    thirds={min(2,3*i//n) for i,a,t in rows}
    if len(distinct)<5 or len(distinct)*3<n or len(thirds)<3: return None
    title_track=any(i not in dup and norm(e.get('title'))==norm(edition_base(album)) for i,e in enumerate(clean))
    topic_support=sum(1 for i,e in enumerate(entries) if i not in dup and (norm(e.get('artist'))==key or norm(e.get('channel'))==norm(artist+' - Topic') or norm(e.get('uploader'))==norm(artist+' - Topic')))
    if len(distinct)*2<n and not title_track and topic_support<3: return None
    return artist,album,clean


def structured_source_context(title, entries):
    """Independent album credits from distinct source videos, any playlist type."""
    if len(entries)<3 or duplicate_positions(entries): return None
    heading=clean_title(title)
    if re.search(r'\b(?:playlist|compilation|various artists|mix|shuffle)\b',heading,re.I): return None
    pairs={}; explicit=set()
    for i,e in enumerate(entries):
        music=e.get('_source_music') or {}
        if not isinstance(music,dict) or not music.get('album'): continue
        if music.get('album_artists') or (not music.get('album_artist') and music.get('artists')): return None
        a=music.get('album_artist') or music.get('artist'); b=music['album']
        if not isinstance(a,str) or not isinstance(b,str) or norm(a) in {'','variousartists','unknown','unknownartist'}: return None
        key=(norm(a),album_key(b)); pairs.setdefault(key,[]).append((i,a,b))
        if music.get('album_artist'): explicit.add(i)
    if len(pairs)!=1: return None
    rows=next(iter(pairs.values())); a,b=rows[0][1:]; h1,h2=album_guess(heading)
    if h1:
        if not ((norm(h1)==norm(a) and album_key(h2)==album_key(b)) or (norm(h2)==norm(a) and album_key(h1)==album_key(b))): return None
    elif album_key(h2)!=album_key(b): return None
    if len(rows)*2<len(entries) or (len(explicit)<2 and len(rows)<3): return None
    for e in entries:
        music=e.get('_source_music') or {}
        if e.get('artist') and norm(e['artist'])!=norm(a) and norm(music.get('album_artist'))!=norm(a): return None
        raw=e.get('title') or ''; _,credited=contextual_title(raw,a,b)
        if re.search(r'\s+[-–—]\s+',raw) and not credited and not music: return None
    return a,b,[dict(e,title=display_source_title(e.get('title'),a,b)) for e in entries]


def source_album_context(title, entries):
    structured=structured_source_context(title,entries)
    if structured: return structured
    direct=(simple_source_album_context(title,entries) or collaboration_source_context(title,entries)
            or sparse_source_album_context(title,entries))
    if direct: return direct
    a,b=album_guess(title)
    if a and b and norm(a)!=norm(b):
        return simple_source_album_context(b+' – '+a,entries)
    return None


def family_group_evidence(entries, display_entries, release):
    """Positional title-only evidence, separate from audio-version matching."""
    tracks=release_tracks(release); duplicates=duplicate_positions(entries)
    # Compare flattened catalog order (including a second disc of bonus tracks).
    tracks=sorted(tracks,key=lambda t:(int(t['disc']),int(t['number'])))
    artist=credit(release)
    evidence={i for i,(e,t) in enumerate(zip(display_entries,tracks))
              if i not in duplicates and compatible_title(e.get('_group_title',e.get('title')),t['title'],artist)}
    n=min(len(entries),len(tracks))
    if n<5 or len(evidence)<5 or len(evidence)*4<3*n or len(evidence)*3<2*len(entries): return set()
    return evidence


def edition_group_release(artist, album, entries, display_entries):
    """Fallback album-family lookup; keep strict original-source mapping.

    Only a complete catalog and independently strong ordered evidence may
    authorize a grouping. Never use presentation-stripped titles to verify audio.
    """
    def api(endpoint, **params):
        return json.loads(fetch('https://itunes.apple.com/'+endpoint+'?'+urlencode(params))).get('results',[])
    try:
        base=edition_base(album)
        rows=api('search',term=artist+' '+base,entity='album',country='DE',limit=30)
        albums={a['collectionId']:a for a in rows if a.get('collectionId') and norm(a.get('artistName'))==norm(artist)
                and norm(edition_base(a.get('collectionName')))==norm(base)}
        # Never choose arbitrarily among unexamined candidates.
        if len(albums)>8: return None,{}
        accepted=[]
        for cid,a in albums.items():
            media={}
            for t in api('lookup',id=cid,entity='song',country='DE'):
                if t.get('wrapperType')!='track' or t.get('kind')!='song' or t.get('collectionId')!=cid: continue
                media.setdefault(t.get('discNumber',1),[]).append({'title':t.get('trackName',''),'position':t.get('trackNumber',0),'length':t.get('trackTimeMillis'),'artist-credit':[{'name':t.get('artistName') or artist}]})
            r={'id':'itunes-'+str(cid),'title':a['collectionName'],'artist-credit':[{'name':artist}], 'date':(a.get('releaseDate') or '')[:10], 'media':[{'position':d,'tracks':sorted(ts,key=lambda t:t['position']),'track-count':len(ts)} for d,ts in sorted(media.items())], '_source':'itunes','_genres':normalize_genres(a.get('primaryGenreName')),'_artwork':a.get('artworkUrl100') or a.get('artworkUrl60') or ''}
            if not complete_catalog(r,a.get('trackCount')) or catalog_album_credit_conflict(entries,r): continue
            evidence=family_group_evidence(entries,display_entries,r)
            if not evidence: continue
            mapping=matches(entries,r)
            print('Albumfamilie:',r['title'],f'{len(evidence)} Titelhinweise; {len(mapping)} einzeln verifiziert')
            score=(album_key(r['title'])==album_key(album),len(evidence),-abs(len(release_tracks(r))-len(entries)))
            accepted.append((score,r,mapping))
        if not accepted: return None,{}
        accepted.sort(key=lambda x:x[0],reverse=True)
        score,r,mapping=accepted[0]
        if any(other[0]==score for other in accepted[1:]):
            print('Albumfamilie: gleichwertige Editionen; keine Katalogzuordnung.')
            return None,{}
        r['_playlist_group']=True
        r['_album_identity_only']=True
        if album_key(r['title'])!=album_key(album):
            # A different edition cannot supply verified edition-specific artwork.
            print('Albumfamilie: andere Edition; Playlistname und vorhandenes Cover bleiben erhalten.')
            r['_catalog_title']=r['title']; r['title']=album; r['_artwork']=''
            r['_edition_unconfirmed']=True
        print('Albumfamilie: Albumkuenstler zugeordnet; Playlist-Reihenfolge bleibt erhalten.')
        return r,mapping
    except Exception as exc: print('Albumfamilien-Suche nicht verfuegbar:',exc)
    return None,{}

def soundtrack_core(title):
    """Film title only when an explicit soundtrack label is present."""
    t = clean_title(title)
    t = re.sub(r'\s*[\[(](?:full|complete|expanded(?: edition)?|deluxe(?: edition)?|extended(?: edition)?)[\])]\s*$', '', t, flags=re.I)
    m = re.fullmatch(r'(.+?)\s*[\[(]?\s*(?:original motion picture soundtrack|original motion picture score|original soundtrack|original score|soundtrack|ost)\s*[\])]?', t, re.I)
    return m.group(1).strip(' -–—:') if m else ''


def soundtrack_context(title, entries):
    """Require repeated, independent composer suffixes with the same film prefix.

    Return metadata-only copies. Never alter source IDs, cache keys, or filenames.
    A bare 'by' in a song title alone is not artist evidence.
    """
    core = soundtrack_core(title)
    if not core: return None
    pattern = re.compile(r'^'+re.escape(core)+r'\s+(?:OST|soundtrack)\s*[:–—-]?\s+', re.I)
    evidence = []
    parsed = []
    duplicates = duplicate_positions(entries)
    for i,e in enumerate(entries):
        raw = clean_title(e.get('title'))
        hit = pattern.match(raw)
        suffix = re.search(r'\s+by\s+([^\n]+)$', raw, re.I) if hit else None
        if suffix and i not in duplicates:
            evidence.append((suffix.group(1).strip(), norm(raw[hit.end():suffix.start()])))
        parsed.append((hit,suffix,raw))
    if len(evidence)<3 or len({n for _,n in evidence if n})<3 or len(evidence)*5<len(entries)*3:
        return None
    artist=evidence[0][0]
    if not norm(artist) or any(norm(a)!=norm(artist) for a,_ in evidence): return None
    if any(e.get('artist') and norm(e['artist'])!=norm(artist) for e in entries): return None
    cleaned=[]
    for e,(hit,suffix,raw) in zip(entries,parsed):
        if hit:
            raw=raw[hit.end():suffix.start() if suffix and norm(suffix.group(1))==norm(artist) else len(raw)].strip()
            raw=re.sub(r'^\d{1,3}(?:[.)-]\s*|\s+)', '', raw)
            raw=re.sub(r'^bonus track\s*[:–—-]?\s+', '', raw, flags=re.I)
            raw=re.sub(r'(?<=\S)\(', ' (', raw)
        cleaned.append(dict(e,title=raw or e.get('title','')))
    return artist,core,cleaned


def soundtrack_release(artist, core, entries):
    """Conservative album identity across soundtrack editions; track matching stays strict."""
    def api(endpoint, **params):
        return json.loads(fetch('https://itunes.apple.com/'+endpoint+'?'+urlencode(params))).get('results',[])
    try:
        albums=api('search',term=artist+' '+core,entity='album',country='DE',limit=30)
        albums=[a for a in albums if norm(a.get('artistName'))==norm(artist)
                and norm(soundtrack_core(a.get('collectionName'))) == norm(core) and a.get('collectionId')]
        albums=list({a['collectionId']:a for a in albums}.values())
        if len(albums)>8: return None,{}
        accepted=[]
        for a in albums:
            rows=api('lookup',id=a['collectionId'],entity='song',country='DE')
            media={}
            for t in rows:
                if t.get('wrapperType')!='track' or t.get('kind')!='song' or t.get('collectionId')!=a['collectionId']: continue
                media.setdefault(t.get('discNumber',1),[]).append({'title':t.get('trackName',''),'position':t.get('trackNumber',0),'length':t.get('trackTimeMillis'),'artist-credit':[{'name':t.get('artistName') or artist}]})
            r={'id':'itunes-'+str(a['collectionId']),'title':a['collectionName'],'artist-credit':[{'name':a['artistName']}], 'date':(a.get('releaseDate') or '')[:10], 'media':[{'position':d,'tracks':sorted(ts,key=lambda t:t['position']),'track-count':len(ts)} for d,ts in sorted(media.items())], '_source':'itunes','_genres':normalize_genres(a.get('primaryGenreName')),'_artwork':a.get('artworkUrl100') or a.get('artworkUrl60') or ''}
            if catalog_album_credit_conflict(entries,r): continue
            tracks=release_tracks(r); mapping=matches(entries,r)
            ordered=sum(t['disc']=='1' and t['number']==str(i+1) for i,t in mapping.items())
            print('Soundtrack-Kandidat:',r['title'],f'{len(mapping)}/{len(entries)} Titel; {ordered} positionsgleich')
            # Require a complete catalog and a substantial independently matching sequence.
            if complete_catalog(r,a.get('trackCount')) and len(tracks)>=5 and len(mapping)>=max(5,(len(entries)+1)//2) and len(mapping)*4>=3*min(len(entries),len(tracks)) and ordered>=min(10,len(tracks)):
                accepted.append((r,mapping))
        if not accepted: return None,{}
        accepted.sort(key=lambda x:(-len(x[1]),abs(len(release_tracks(x[0]))-len(entries))))
        r,mapping=accepted[0]
        score=lambda x:(len(x[1]),abs(len(release_tracks(x[0]))-len(entries)))
        if any(score(x)==score(accepted[0]) and (album_key(x[0]['title'])!=album_key(r['title']) or x[1]!=mapping) for x in accepted[1:]):
            print('Soundtrack: mehrere gleichwertige Editionen.'); return None,{}
        r['_soundtrack_group']=True
        r['_album_identity_only']=True
        print('Soundtrack: Album und Komponist zugeordnet; Playlist-Reihenfolge bleibt erhalten.')
        return r,mapping
    except Exception as exc: print('Soundtrack-Katalog nicht verfuegbar:',exc)
    return None,{}


def release_tracks(release):
    tracks = []
    for medium in release.get('media', []):
        for track in medium.get('tracks', []):
            recording = track.get('recording', {})
            tracks.append({'title': track.get('title') or recording.get('title', ''),
                           'artist': credit(track) or credit(recording) or credit(release),
                           'number': str(track.get('position', len(tracks)+1)),
                           'disc': str(medium.get('position', 1)),
                           'total': str(medium.get('track-count') or len(medium.get('tracks', []))),
                           'length': track.get('length') or recording.get('length')})
    return tracks


def original_mix_key(s, artist=''):
    s = track_title(s, artist)
    base = re.sub(r'\s*[\[(]original mix[\])]\s*$', '', s, flags=re.I).strip()
    return norm(base), base != s


def matches(entries, release):
    """Unique title matches only; duplicate video IDs never verify a track."""
    tracks = release_tracks(release)
    artist = credit(release)
    duplicates = duplicate_positions(entries)
    proposals = {}
    for i, e in enumerate(entries):
        if not e or i in duplicates: continue
        # Prefer the source title over inferred track metadata when it describes
        # a different version. Exact matches need no optional annotation removal.
        source = e.get('title') or e.get('track')
        raw = track_title(source, artist)
        candidates = [j for j,t in enumerate(tracks)
                      if norm(raw) and norm(raw)==norm(track_title(t['title'], artist))]
        if not candidates:
            candidates = [j for j,t in enumerate(tracks)
                          if compatible_title(source,t['title'],artist) and close_duration(e,t,8)]
        if len(candidates) != 1: continue
        j = candidates[0]
        if e.get('duration') and tracks[j].get('length') and not close_duration(e,tracks[j],25): continue
        proposals[i] = j
    return {i: tracks[j] for i,j in proposals.items() if list(proposals.values()).count(j)==1}


def select_release(title, entries):
    """Never request terminal input; only accept strongly matched releases."""
    artist, album = album_guess(title)
    print('Album-Suche:', artist or '(unbekannt)', '–', album)
    try:
        query = 'release:' + lucene(album) + (' AND artist:' + lucene(artist) if artist else '')
        candidates = mb('release', query=query, limit=25).get('releases', [])
        exact = [x for x in candidates if norm(x.get('title')) == norm(album)
                 and (not artist or norm(credit(x)) == norm(artist)) and (x.get('status') or 'Official').casefold() == 'official']
        exact.sort(key=lambda x: (abs((x.get('track-count') or len(entries))-len(entries)), -(x.get('score') or 0)))
        accepted = []
        for x in exact[:5 if artist else 8]:
            try:
                r = mb('release/' + x['id'], inc='recordings+artist-credits+release-groups')
                if norm(r.get('title')) != norm(album) or (artist and norm(credit(r)) != norm(artist)) or not credit(r) or (r.get('status') or '').casefold() != 'official':
                    continue
                if catalog_album_credit_conflict(entries,r):
                    print('Album-Kandidat verworfen: widerspruechlicher Albumkuenstler.'); continue
                mapping = matches(entries, r)
                n = len(release_tracks(r))
                print('Album-Kandidat:', r['title'], r.get('id'), f'{len(mapping)}/{n} Titel passend')
                # Match every release track; a small number of playlist extras is allowed.
                if n and len(mapping) == n and n / len(entries) >= 0.8 and (artist or n >= 3):
                    accepted.append((r, mapping))
            except Exception as exc:
                print('MusicBrainz Detail nicht erreichbar:', exc)
                if isinstance(exc, HTTPError) and exc.code in (429, 503):
                    break
        if accepted:
            accepted.sort(key=lambda item: (-len(item[1]), not item[0].get('cover-art-archive', {}).get('front', False), item[0].get('date') or '9999'))
            r, mapping = accepted[0]
            def signature(item):
                return (norm(credit(item[0])), {i: tuple(t.get(k) for k in ('title','artist','number','disc','total')) for i,t in item[1].items()})
            if all(signature(item) == signature(accepted[0]) for item in accepted):
                print('Album eindeutig erkannt:', credit(r), '–', r['title'], f'({len(mapping)}/{len(entries)} passend)')
                r['_cover_alternatives'] = [item[0]['id'] for item in accepted[1:]]
                return r, mapping
            print('Mehrere unterschiedliche Albumeditionen gefunden.')
        else:
            print('Kein ausreichend sicherer Albumtreffer gefunden.')
    except (OSError, ValueError) as exc:
        print('MusicBrainz nicht erreichbar:', exc)
    print('MusicBrainz: kein verifizierter Treffer; pruefe Alternativen.')
    return None, {}


def image_info(data):
    """Read PNG/JPEG dimensions from image headers without extra dependencies."""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        if len(data)<33 or data[8:16]!=b'\x00\x00\x00\x0dIHDR': return None
        w=int.from_bytes(data[16:20],'big'); h=int.from_bytes(data[20:24],'big')
        return (w,h,'image/png') if w and h else None
    if not data.startswith(b'\xff\xd8'): return None
    pos=2
    sof={0xc0,0xc1,0xc2,0xc3,0xc5,0xc6,0xc7,0xc9,0xca,0xcb,0xcd,0xce,0xcf}
    while pos<len(data):
        if data[pos]!=0xff: return None
        while pos<len(data) and data[pos]==0xff: pos+=1
        if pos>=len(data): return None
        marker=data[pos]; pos+=1
        if marker in (0xd9,0xda,0x00): return None
        if marker==0x01 or 0xd0<=marker<=0xd7: continue
        if pos+2>len(data): return None
        size=int.from_bytes(data[pos:pos+2],'big')
        if size<2 or pos+size>len(data): return None
        if marker in sof:
            if size<8: return None
            h=int.from_bytes(data[pos+3:pos+5],'big'); w=int.from_bytes(data[pos+5:pos+7],'big')
            return (w,h,'image/jpeg') if w and h else None
        pos+=size
    return None


def square_cover(data):
    info=image_info(data)
    if info and info[0]==info[1]: return data,info[2]
    return None


class CatalogJPEG(tuple):
    """In-memory provenance marker for a validated near-square Apple JPEG."""


def near_square_jpeg(data):
    info=image_info(data)
    if not info or info[2]!='image/jpeg' or not data.endswith(b'\xff\xd9'):
        return None
    w,h,_=info
    if not (64<=min(w,h)<=max(w,h)<=4096 and len(data)<=8_000_000): return None
    if 100*abs(w-h)>2*max(w,h): return None
    return CatalogJPEG((data,info[2]))


def catalog_jpeg_allowed(release):
    if not release or release.get('_source')!='itunes' or release.get('_catalog_incomplete') or release.get('_edition_unconfirmed'):
        return False
    if not re.fullmatch(r'itunes-[0-9]+',str(release.get('id',''))): return False
    u=urlparse(release.get('_artwork') or '')
    if u.scheme!='https' or not (u.hostname or '').endswith('.mzstatic.com') or u.username or u.password: return False
    return complete_catalog(release,len(release_tracks(release)))


def cover_for(release):
    for kind, mid in [('release',release['id']), ('release-group', release.get('release-group',{}).get('id'))] + [('release', x) for x in release.get('_cover_alternatives', [])]:
        if not mid: continue
        try:
            data = fetch(f'https://coverartarchive.org/{kind}/{mid}/front-500')
            result=square_cover(data)
            if result: return result
            print('Cover verworfen: nicht quadratisch oder unbekanntes Bildformat.')
        except Exception as exc:
            print('Cover nicht verfuegbar:', exc)
    return None


def tag_file(path, tags, cover=None, cover_desc="Front Cover"):
    if cover:
        cover=square_cover(cover[0]) or (near_square_jpeg(cover[0]) if isinstance(cover,CatalogJPEG) else None)
        if not cover: print('Nicht quadratisches Cover nicht eingebettet; vorhandenes Bild bleibt erhalten.')
    if path.suffix.lower() == '.flac':
        from mutagen.flac import FLAC, Picture
        f = FLAC(path)
        f.update({k:v for k,v in tags.items() if v and k not in ('genre','subgenre')})
        if not f.get('genre') and normalize_genres(tags.get('genre')):
            f['genre']=normalize_genres(tags['genre'])
            if tags.get('subgenre') and not f.get('subgenre'): f['subgenre']=tags['subgenre']
        if cover:
            p = Picture(); p.type=3; p.desc=cover_desc; p.data,p.mime=cover
            p.width,p.height,_=image_info(p.data)
            # Preserve other picture types.
            other = [x for x in f.pictures if x.type != 3]
            f.clear_pictures()
            for x in other: f.add_picture(x)
            f.add_picture(p)
        f.save()
    else:
        from mutagen.mp3 import MP3
        from mutagen.wave import WAVE
        from mutagen.id3 import TIT2,TPE1,TPE2,TALB,TRCK,TPOS,TDRC,APIC,TXXX,TCON
        f = (MP3 if path.suffix.lower()=='.mp3' else WAVE)(path)
        if f.tags is None: f.add_tags()
        genres=normalize_genres(tags.get('genre'))
        if genres and not f.tags.get('TCON'):
            f.tags.setall('TCON',[TCON(encoding=3,text=[genres[0]])])
            if tags.get('subgenre') and not f.tags.get('TXXX:SUBGENRE'):
                f.tags.add(TXXX(encoding=3,desc='SUBGENRE',text=[tags['subgenre']]))
        for cls,key in [(TIT2,'title'),(TPE1,'artist'),(TPE2,'albumartist'),(TALB,'album'),(TDRC,'date')]:
            if tags.get(key): f.tags.setall(cls.__name__,[cls(encoding=3,text=[tags[key]])])
        if tags.get('vlc_import_status'):
            f.tags.delall('TXXX:VLC_IMPORT_STATUS')
            f.tags.add(TXXX(encoding=3,desc='VLC_IMPORT_STATUS',text=[tags['vlc_import_status']]))
        if tags.get('tracknumber'):
            n = tags['tracknumber'] + ('/'+tags['tracktotal'] if tags.get('tracktotal') else '')
            f.tags.setall('TRCK',[TRCK(encoding=3,text=[n])])
        if tags.get('discnumber'): f.tags.setall('TPOS',[TPOS(encoding=3,text=[tags['discnumber']])])
        if cover:
            data,mime=cover
            for key,frame in list(f.tags.items()):
                if isinstance(frame,APIC) and frame.type==3: del f.tags[key]
            f.tags.add(APIC(encoding=3,mime=mime,type=3,desc=cover_desc,data=data))
        f.save(v2_version=3)



# State lives in a-Shell's own Documents, not the VLC media library.
# No child process, input(), or iOS extension required.

def save_json(path, obj):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_json(path):
    if not path.exists(): return {}
    with path.open(encoding='utf-8') as f: return json.load(f)


def valid_audio(path, fmt, duration=None):
    try:
        from mutagen.flac import FLAC
        from mutagen.mp3 import MP3
        from mutagen.wave import WAVE
        if path.is_symlink() or not path.is_file() or path.suffix.lower() != '.'+fmt:
            return False
        a = {'flac':FLAC, 'mp3':MP3, 'wav':WAVE}[fmt](path)
        return (path.stat().st_size > 1024 and a.info.length > 0
                and (not duration or abs(a.info.length-float(duration)) <= max(3, float(duration)*.03)))
    except Exception:
        return False


def file_key(i, e):
    return f'{i+1:03d}:{e["id"]}'


def find_folder(root, title, pid, state):
    if state.get('folder'):
        name = state['folder']
        if Path(name).name != name or not name.endswith(' ['+pid+']'):
            raise ValueError('Ungueltiger gespeicherter Ordner')
        p = root / name
        if p.is_symlink(): raise ValueError('Symlink nicht erlaubt')
        if p.is_dir(): return p
    candidates = [p for p in root.iterdir() if p.is_dir() and not p.is_symlink() and p.name.endswith(' ['+pid+']')]
    if len(candidates) > 1: raise ValueError('Mehrere Ordner mit gleicher Playlist-ID; bitte manuell pruefen.')
    return candidates[0] if candidates else root / (safe(title)+' ['+pid+']')


def existing(folder, fmt, i, e, state, entries):
    vid = e['id']
    record = state.get('tracks',{}).get(file_key(i,e),{})
    name = record.get('file','')
    if name and Path(name).name == name:
        p = folder / name
        if not p.is_symlink() and p.suffix.lower()=='.'+fmt and p.stem.endswith(' ['+vid+']') and valid_audio(p,fmt,e.get('duration')): return p
    candidates = [p for p in folder.iterdir() if not p.is_symlink() and p.suffix.lower()=='.'+fmt and p.stem.endswith(' ['+vid+']') and valid_audio(p,fmt,e.get('duration'))]
    same = [p for p in candidates if p.name.startswith(f'{i+1:03d} - ')]
    if len(same)==1: return same[0]
    if len(same)>1 or (len(candidates)>1 and sum(x.get('id')==vid for x in entries)==1):
        raise ValueError('Mehrere lokale Dateien fuer '+vid+'; bitte manuell pruefen.')
    if len(candidates)==1 and sum(x.get('id')==vid for x in entries)==1: return candidates[0]
    return None


def profiles(preferred='auto'):
    # Different routes, not parallel requests. Fresh extraction per attempt.
    route = [('auto',None),('ipv4','0.0.0.0'),('ipv6','::')]
    route.sort(key=lambda p: p[0]!=preferred)
    return [(n, ip, 'bestaudio') for n,ip in route] + [(route[0][0]+'-aac',route[0][1],'bestaudio[ext=m4a]')]


class CompactLogger:
    def debug(self, msg): pass
    def warning(self, msg): print('  Hinweis:',msg,flush=True)
    def error(self, msg): pass  # download_one prints the exception once


def network_host(message):
    m=re.search(r"[A-Za-z0-9.-]+\.googlevideo\.com",message,re.I)
    return m.group(0).lower() if m else None


def network_failure(message):
    low=message.casefold()
    return any(x in low for x in ('timed out','timeout','failed to resolve','could not resolve','connection refused','network is unreachable','no route to host'))


def is_age_restriction(message):
    low=message.casefold()
    return any(x in low for x in ('sign in to confirm your age','age-restricted','age restricted','age verification required','verify your age'))


def audio_error_category(message):
    low=str(message).casefold()
    if is_age_restriction(low): return 'age_restricted'
    if any(x in low for x in ('no space left','disk full','permission denied','read-only file system','beschaedigte zieldatei','zieldatei vorhanden','lokal:','[errno 28]','[errno 13]','[errno 30]','[errno 5]')): return 'local_file'
    if any(x in low for x in ('http error 429','too many requests','not a bot','confirm you’re not a bot',"confirm you're not a bot",'sign in to confirm')): return 'service_blocked'
    if any(x in low for x in ('private video','video unavailable','copyright','members-only','not available in your country','http error 403')): return 'access_restricted'
    if network_failure(low): return 'network'
    if any(x in low for x in ('ffmpeg','postprocessing','post-processing','konvertierte datei')): return 'conversion'
    return 'unknown'


def stops_audio_batch(message):
    return audio_error_category(message) in {'service_blocked','local_file'}


def is_terminal_error(message):
    return audio_error_category(message) in {'age_restricted','access_restricted','service_blocked','local_file'}


def ydl_options(profile, stage, fmt, i, vid):
    name, ip, selector = profile
    prefix = f'{i+1:03d}-{vid}'
    opts = {'format':selector,'noplaylist':True,'outtmpl':str(stage).replace('%','%%')+'/'+prefix+'.%(ext)s',
            'postprocessors':[{'key':'FFmpegExtractAudio','preferredcodec':fmt,**({'preferredquality':'320'} if fmt=='mp3' else {})}],
            'overwrites':False,'ignoreerrors':False,'continuedl':True,
            'socket_timeout':20 if name.endswith('-retry') else 8,'retries':0,'fragment_retries':0,'extractor_retries':0,
            'quiet':True,'noprogress':True,'no_color':True,'logger':CompactLogger(),
            'file_access_retries':0}
    if ip: opts['source_address']=ip
    return opts


def publish(src, dest, fmt):
    # Stage in a-Shell; publish with an atomic rename within VLC.
    # Copy first because the two app containers may have distinct mount semantics.
    if dest.exists() or dest.is_symlink(): raise FileExistsError('Zieldatei vorhanden: '+dest.name)
    tmp = dest.parent / ('.import-'+uuid4().hex+'.tmp')
    try:
        with src.open('rb') as a, tmp.open('xb') as b:
            shutil.copyfileobj(a,b,1024*1024)
            b.flush(); os.fsync(b.fileno())
        if tmp.stat().st_size != src.stat().st_size: raise OSError('Kopiergroesse falsch')
        os.replace(tmp,dest)
        if not valid_audio(dest,fmt): raise ValueError('Zieldatei nicht lesbar')
    finally:
        if tmp.exists(): tmp.unlink()


def download_one(folder, stage, fmt, i, e, preferred, ydl_class, *, attempt_profiles=None, health=None, cookiefile=None):
    vid=e['id']; prefix=f'{i+1:03d}-{vid}'; errors=[]
    dest=folder/(f'{i+1:03d} - {safe(clean_title(e.get('title') or vid))} [{vid}].{fmt}')
    if dest.exists() or dest.is_symlink():
        if valid_audio(dest,fmt,e.get('duration')): return dest,preferred,errors
        raise FileExistsError('Beschaedigte Zieldatei vorhanden, nicht ueberschrieben: '+dest.name)
    for profile in (profiles(preferred) if attempt_profiles is None else attempt_profiles):
        name=profile[0]; work=stage/name; work.mkdir(parents=True,exist_ok=True)
        out=work/(prefix+'.'+fmt)
        print(f'  Versuch {name}: {profile[2]}',flush=True)
        started=time.monotonic()
        try:
            done=work/(prefix+'.done.json')
            if not (done.exists() and valid_audio(out,fmt,e.get('duration'))):
                # Invalid or uncommitted completed file in our private staging only; never remove VLC files.
                if done.exists(): done.unlink()
                if out.exists(): out.unlink()
                opts=ydl_options(profile,work,fmt,i,vid)
                if cookiefile is not None: opts['cookiefile']=str(cookiefile)
                if health is not None:
                    # Reject recently unreachable media hosts before the actual transfer.
                    # Never rewrite signed URLs. Alternate formats/routes are still re-extracted.
                    def choose(ctx):
                        candidates=[f for f in reversed(ctx.get('formats',[])) if f.get('acodec') not in (None,'none') and f.get('vcodec')=='none' and (not selector_aac or f.get('ext')=='m4a')]
                        if name.endswith('-retry'):
                            candidates.sort(key=lambda f: f.get('ext') != 'm4a')
                        for f in candidates:
                            host=urlparse(f.get('url') or '').hostname
                            if host and health['hosts'].get(host,0)>time.monotonic(): continue
                            print('  Audioformat:',f.get('format_id'),f.get('ext'),host,flush=True)
                            yield f
                            return
                        if candidates and name.endswith('-retry'):
                            print('  Audioformat (Host-Fallback):',candidates[0].get('format_id'),candidates[0].get('ext'),flush=True)
                            yield candidates[0]
                            return
                        raise ValueError('Kein Audioformat auf aktuell erreichbarem Medienhost gefunden (oder keine passende Quelle)')
                    route=name.split('-')[0]; selector_aac=profile[2]=='bestaudio[ext=m4a]'
                    opts['format']=choose
                started=time.monotonic()
                with ydl_class(opts) as y:
                    info=y.extract_info('https://www.youtube.com/watch?v='+vid,download=True)
                print(f'  Transfer/Extraktion: {time.monotonic()-started:.1f} s',flush=True)
                if not info or not valid_audio(out,fmt,e.get('duration')): raise ValueError('Keine lesbare konvertierte Datei mit plausibler Dauer')
                remember_source_music(e,info)
                save_json(done,{'id':vid,'format':fmt,'source_music':e.get('_source_music')})
            else:
                saved=load_json(done)
                if saved.get('id')==vid and isinstance(saved.get('source_music'),dict):
                    e['_source_music']=saved['source_music']
        except Exception as exc:
            msg=str(exc); errors.append(name+': '+msg); print(f'  Fehlgeschlagen ({time.monotonic()-started:.1f} s):',msg)
            if health is not None and network_failure(msg):
                host=network_host(msg)
                if host: health['hosts'][host]=time.monotonic()+60
                if name=='ipv6' and 'resolve' in msg.casefold(): health['ipv6_until']=time.monotonic()+180
            if is_terminal_error(msg): break
            continue
        # Publication failures are local errors, not reasons to retry network.
        title=clean_title(e.get('title') or vid)
        dest=folder/(f'{i+1:03d} - {safe(title)} [{vid}].{fmt}')
        if dest.exists() or dest.is_symlink():
            if valid_audio(dest,fmt,e.get('duration')): return dest, name.split('-')[0], errors
            raise FileExistsError('Beschaedigte Zieldatei vorhanden, nicht ueberschrieben: '+dest.name)
        publish(out,dest,fmt)
        # Only clean this track's private staging files after successful publication.
        for profile_dir in stage.iterdir():
            if profile_dir.is_dir() and not profile_dir.is_symlink():
                for stale in profile_dir.glob(prefix+'.*'):
                    if stale.is_file() and not stale.is_symlink():
                        try: stale.unlink()
                        except OSError as exc: print('Staging-Aufraeumen:',exc)
        return dest,name.split('-')[0],errors
    return None,preferred,errors


def artist_evidence_count(entries, artist, positions=None):
    """Distinct source-title artist credits, independently of catalog track verification."""
    names = set()
    duplicates = duplicate_positions(entries)
    for i,e in enumerate(entries):
        if i in duplicates: continue
        parts = re.split(r'\s+[-–—]\s+', clean_title(e.get('title')), maxsplit=1)
        if len(parts) != 2: continue
        if norm(parts[0]) == norm(artist):
            if positions is None or i in positions: names.add(norm(parts[1]))
        elif norm(parts[1]) == norm(artist):
            if positions is None or i in positions: names.add(norm(parts[0]))
        else: return 0
    return len(names - {''})


def independent_artist_evidence(entries, artist, ordered):
    return artist_evidence_count(entries, artist, ordered) >= 3


def ordered_title_evidence(entries, release):
    """Album-level evidence only, never proof of a particular audio version."""
    artist = credit(release)
    tracks = release_tracks(release)
    duplicates = duplicate_positions(entries)
    by_number = {t['number']:t for t in tracks if t['disc']=='1'}
    return {i for i,e in enumerate(entries) if i not in duplicates and str(i+1) in by_number
            and compatible_title(contextual_title(e.get('title') or e.get('track'),artist,release.get('title',''))[0],by_number[str(i+1)]['title'],artist)}


def strong_source_album_identity(entries, release, mapping):
    """Grouping only: strong catalog alignment plus independent artist credits.

    Source credits need not come from individually matched tracks. Duplicated
    IDs cannot supply evidence. Never turn this into track verification.
    """
    tracks = release_tracks(release)
    n = len(tracks)
    if n < 10 or n != len(entries) or len(release.get('media', [])) != 1 or not credit(release):
        return False
    if {t['number'] for t in tracks} != {str(i+1) for i in range(n)} or any(t['disc']!='1' or not t['title'] for t in tracks):
        return False
    if not all(t['number']==str(i+1) and t['disc']=='1' for i,t in mapping.items()):
        return False
    # Two thirds of the complete source sequence must independently match
    # the catalog (strict title/duration mapping), even if other titles differ.
    return len(mapping)>=10 and 3*len(mapping)>=2*n and artist_evidence_count(entries,credit(release))>=3


def partial_album_identity(entries, release, mapping):
    """Strong ordered evidence for album grouping, not unmatched track identity."""
    tracks = release_tracks(release)
    n = len(tracks)
    if not credit(release) or len(release.get('media', [])) != 1 or n != len(entries) or n < 10:
        return False
    if {t['number'] for t in tracks} != {str(i) for i in range(1,n+1)}:
        return False
    if not all(t['number']==str(i+1) and t['disc']=='1' for i,t in mapping.items()):
        return False
    if len(mapping) >= 10 and len(mapping)/n >= .75:
        return True
    if strong_source_album_identity(entries,release,mapping):
        return True
    # Do not lower the general threshold. A separate path requires independent
    # artist credits, >=10 ordered title matches, and >=60% strict track matches.
    ordered = ordered_title_evidence(entries,release)
    return (len(mapping)>=10 and len(mapping)/n>=.60 and len(ordered)>=10
            and independent_artist_evidence(entries,credit(release),ordered))


def complete_catalog(release, expected):
    tracks = release_tracks(release)
    if not tracks or len(tracks) != expected: return False
    slots = {(t['disc'],t['number']) for t in tracks}
    if len(slots) != len(tracks) or any(not t['title'] for t in tracks): return False
    for medium in release.get('media',[]):
        ts = medium.get('tracks',[])
        if {str(t.get('position')) for t in ts} != {str(i) for i in range(1,len(ts)+1)}: return False
    return True


def complete_contextual_album_identity(entries, release, mapping):
    """Full ordered title evidence plus independent source credits; album only.

    Does not relax strict audio matching, and never accepts a mixed or duplicate
    playlist merely because its heading matches an album name.
    """
    artist=credit(release); album=release.get('title',''); n=len(entries)
    if n<5 or not artist or len(release.get('media',[]))!=1 or duplicate_positions(entries): return False
    if not complete_catalog(release,n) or len(ordered_title_evidence(entries,release))!=n: return False
    if any(t['disc']!='1' or t['number']!=str(i+1) for i,t in mapping.items()): return False
    anchors=set()
    for i,e in enumerate(entries):
        raw=e.get('title') or e.get('track') or ''
        song,credited=contextual_title(raw,artist,album)
        if credited: anchors.add(norm(song))
        music=e.get('_source_music') or {}
        if isinstance(music,dict):
            if music.get('album') and album_key(music['album'])!=album_key(album): return False
            if music.get('album_artists') or (music.get('album_artist') and norm(music['album_artist'])!=norm(artist)): return False
        # A conflicting explicit track credit is not independent album evidence.
        # Permit a guest only when the source title or explicit album credit supports it.
        if e.get('artist') and norm(e['artist'])!=norm(artist):
            if not (isinstance(music,dict) and norm(music.get('album_artist'))==norm(artist)) and not re.search(r'\b(?:feat\.?|ft\.?|featuring)\s',raw,re.I): return False
    return len(anchors-{''})>=3



# Catalog-first evidence is intentionally separate from legacy audio matching.
# Only an entire terminal presentation phrase can be removed; unknown phrases
# may propose an album slot, never a verified recording.
_PRESENTATION_WORDS = frozenset('official audio music video stream only lyric lyrics with visualizer visualiser visual animated animation clip vertical hd hq 4k uhd 1080p 2160p track song upload premiere exclusive'.split())
_PRESENTATION_CORE = frozenset('official audio video stream lyric lyrics visualizer visualiser animation animated clip hd hq 4k uhd 1080p 2160p'.split())
_FOREIGN_PRESENTATION = frozenset(('video oficial','audio oficial','videoclip oficial','offizielles musikvideo','offizielles video','offizielles audio'))
_VERSION_HINT = re.compile(r'\b(?:live|remix|mix|edit|version|take|demo|rehearsal|instrumental|acoustic|unplugged|karaoke|cover|remaster(?:ed)?|performance|play[ -]?through|nightcore|sped|slowed|reverb|clean|explicit|feat\.?|ft\.?|featuring|interlude|bonus|session|concert|rerecorded|dub|orchestral|stripped)\b',re.I)

def presentation_phrase(value):
    value=' '.join(''.join(c for c in unicodedata.normalize('NFKD',value.casefold()) if not unicodedata.combining(c)).split())
    for _ in range(8):
        if len(value)>=2 and (value[0],value[-1]) in (('(',')'),('[',']')):
            value=value[1:-1].strip()
        else: break
    if value in _FOREIGN_PRESENTATION: return True
    words=set(re.findall(r'[a-z0-9]+',value))
    return bool(words and words <= _PRESENTATION_WORDS and words & _PRESENTATION_CORE and re.fullmatch(r'[a-z0-9\s/&+,_-]+',value))

def terminal_annotation(value):
    """Return a bounded terminal annotation, without eating internal titles."""
    value=value.strip()
    if value.endswith((')',']')):
        closing=value[-1]; opening={'(':')','[':']'}; stack=[]
        for i in range(len(value)-1,-1,-1):
            c=value[i]
            if c in ')]': stack.append(c)
            elif c in '([':
                if not stack or opening[c]!=stack.pop(): return None
                if not stack:
                    if i==0 or not value[:i].strip(): return None
                    return value[:i].strip(),value[i+1:-1].strip()
    m=re.fullmatch(r'(.+?)\s+(?:[-–—]|\|)\s+([^|]+)',value)
    if m: return m.group(1).strip(),m.group(2).strip()
    return None

def catalog_title_parse(value,artist=''):
    raw=unicodedata.normalize('NFKC',str(value or '')).strip()
    song=re.sub(r'^\d{1,3}\.\s+','',raw)
    anchored=False
    if artist:
        # Match the entire artist edge, not any arbitrary dash.
        for pattern in (r'^'+re.escape(artist)+r'\s*[-–—]+\s*(.+)$',r'^(.+?)\s*[-–—]+\s*'+re.escape(artist)+r'$'):
            hit=re.fullmatch(pattern,song,re.I)
            if hit: song=hit.group(1).strip(); anchored=True; break
    removed=[]
    for _ in range(8):
        a=terminal_annotation(song)
        if not a or not presentation_phrase(a[1]): break
        song=a[0]; removed.append(a[1])
    return {'raw':raw,'title':song,'artist_anchor':anchored,'presentation':removed,'terminal':terminal_annotation(song)}

def rc7_ordered_plan(entries, release):
    """Sparse source credits: require the entire unique exact ordered catalog.

    This cannot accept unrelated extras, missing or different version labels,
    unknown durations, conflicting credits, or duplicate source/catalog titles.
    A longer official video can support grouping, never strict recording tags.
    Only selected from an unambiguous exact-artist catalog candidate by callers.
    """
    n=len(entries); artist=credit(release); tracks=release_tracks(release)
    if (release.get('_source')!='itunes' or not artist or not 8<=n<=150
            or not complete_catalog(release,n) or duplicate_positions(entries)
            or any(not e.get('id') for e in entries) or catalog_album_credit_conflict(entries,release)):
        return None
    try:
        tracks=sorted(tracks,key=lambda t:(int(t['disc']),int(t['number'])))
        discs=sorted(int(m.get('position',1)) for m in release['media'])
        if discs!=list(range(1,len(discs)+1)): return None
    except (ValueError,TypeError,KeyError): return None
    keys=[norm(t['title']) for t in tracks]
    if not all(keys) or len(set(keys))!=n: return None
    strict={}; display={}; anchors=set()
    for i,(entry,track) in enumerate(zip(entries,tracks)):
        if not cover_credit_compatible(entry,track,release) or not close_duration(entry,track,25): return None
        music=entry.get('_source_music') or {}
        if not isinstance(music,dict): return None
        allowed={norm(artist),norm(track['artist'])}-{''}
        artists=music.get('artists') or []
        if artists and any(norm(a) not in allowed for a in artists) and norm(' & '.join(artists)) not in allowed: return None
        raw=entry.get('title') or entry.get('track') or ''
        parsed=catalog_title_parse(raw,artist)
        raw_song=re.sub(r'^'+re.escape(artist)+r'\s*[-–—]+\s*','',parsed['raw'],flags=re.I) if parsed['artist_anchor'] else parsed['raw']
        raw_song=re.sub(r'\s*[-–—]+\s*'+re.escape(artist)+r'$','',raw_song,flags=re.I) if parsed['artist_anchor'] else raw_song
        # A literal catalog title wins over removal of a presentation suffix.
        if norm(raw_song) in keys and norm(raw_song)!=keys[i]: return None
        if keys[i] not in {norm(raw_song),norm(parsed['title'])}: return None
        if music.get('track') and structured_catalog_anchor(entry,track,release) and norm(music['track'])!=keys[i]: return None
        if parsed['artist_anchor'] or structured_catalog_anchor(entry,track,release) or norm(entry.get('artist'))==norm(artist): anchors.add(i)
        display[i]=dict(track)
        if close_duration(entry,track,8): strict[i]=track
    if not 1<=len(anchors)<n or len(strict)*5<4*n: return None
    return {'mapping':strict,'display':display,'positions':set(range(n)),'strong':n}


def rc7_discography_candidates(api,artist,album,country):
    """Bounded exact artist/album discovery, shared evidence not cover-dependent.
    A capped or ambiguous artist/album result is not negative evidence.
    """
    rows=api('search',term=artist,media='music',entity='musicArtist',attribute='artistTerm',country=country,limit=20)
    if len(rows)>=20: return None
    ids={a.get('artistId') for a in rows if type(a.get('artistId')) is int and norm(a.get('artistName'))==norm(artist)}
    if len(ids)!=1: return None
    aid=next(iter(ids))
    rows=api('lookup',id=aid,entity='album',country=country,limit=200)
    if len(rows)>=200: return None
    albums={a['collectionId']:a for a in rows if type(a.get('collectionId')) is int and a.get('artistId')==aid and norm(a.get('artistName'))==norm(artist) and album_key(a.get('collectionName'))==album_key(album)}
    return albums if 1<=len(albums)<=3 else None


def rc7_context_plan(entries,release):
    """Independent album-level evidence with explicit provisional slots.

    Complete exact-edition catalog, repeated structured album evidence, ordered
    unique titles. A source artist array may include additional credited people
    only with a matching primary name, source album/title and channel. That
    evidence supports the album, not an assertion about all performers.
    Omitted version labels never become strict recording matches. A single
    explicitly labelled film can be kept as a playlist extra, not a catalog song.
    """
    n=len(entries); artist=credit(release); album=release.get('title','')
    if (release.get('_source')!='itunes' or release.get('_catalog_incomplete') or not artist
            or not 8<=n<=150 or not complete_catalog(release,n) or duplicate_positions(entries)
            or any(not e or not e.get('id') for e in entries) or catalog_album_credit_conflict(entries,release)):
        return None
    tracks=sorted(release_tracks(release),key=lambda t:(int(t['disc']),int(t['number'])))
    if sorted(int(m.get('position',1)) for m in release['media'])!=list(range(1,len(release['media'])+1)): return None
    def key(v):
        return norm(re.sub(r'\b(?:ft\.?|featuring|feat\.?)\s+', 'feat ',str(v or ''),flags=re.I))
    def clean(raw):
        parsed=catalog_title_parse(raw,artist)
        song=parsed['title']
        # Only known, balanced presentation phrases immediately before a
        # guest credit may be removed from inside the title.
        song=re.sub(r'\s*\(([^()]*)\)(?=\s+(?:ft\.?|feat\.?|featuring)\s)',lambda m:'' if presentation_phrase(m[1]) else m[0],song,flags=re.I)
        if len(song)>2 and song[0]==song[-1] and song[0] in ('"',"'"):song=song[1:-1]
        return song.strip(),parsed['artist_anchor']
    def base(title):
        # Composition evidence only; never strip arbitrary suffixes or remixes.
        out=title
        for _ in range(3):
            a=terminal_annotation(out)
            if not a or not re.fullmatch(r'(?:remaster(?:ed)?(?:\s+(?:19|20)\d{2})?|[a-z][a-z -]{0,40}\s+version|(?:feat\.?|ft\.?|featuring)\s+.+)',a[1],re.I):break
            out=a[0]
        return out
    keys=[key(t['title']) for t in tracks]
    if not all(keys) or len(set(keys))!=n:return None
    display={}; strict={}; structured=set(); extras=set(); tight=set(); per_disc={}
    for i,(e,t) in enumerate(zip(entries,tracks)):
        if not cover_credit_compatible(e,t,release):return None
        raw=e.get('title') or e.get('track') or ''; song,prefix=clean(raw); music=e.get('_source_music') or {}
        if not isinstance(music,dict):return None
        names=music.get('artists') or []; main=norm(artist); same_album=album_key(music.get('album'))==album_key(album) and bool(music.get('album'))
        src_track=music.get('track'); src_key=key(src_track)
        channel=any(norm(e.get(f))==main for f in ('channel','uploader'))
        exact=key(song)==keys[i] or (not prefix and key(raw)==keys[i])
        # Literal catalog title takes precedence, even if it looks decorated.
        if key(raw) in keys and key(raw)!=keys[i]:return None
        if names:
            if not isinstance(names,list) or main not in {norm(v) for v in names}:return None
            if any(norm(v) not in {main,norm(t['artist'])} for v in names):
                if not (same_album and channel and src_key and src_key==key(song)):return None
        if src_key and src_key!=key(song) and src_key!=keys[i]:return None
        anchor=bool(same_album and src_key and (norm(music.get('artist'))==main or main in {norm(v) for v in names}))
        if anchor:structured.add(i)
        per_disc.setdefault(t['disc'],[]).append(i)
        if exact:
            if not close_duration(e,t,120):return None
            if not close_duration(e,t,25) and not (prefix and channel):return None
            display[i]=dict(t)
            if close_duration(e,t,8):strict[i]=t
            if close_duration(e,t,3):tight.add(i)
            continue
        # Explicit source film is never the song at that position, regardless
        # of artist/album agreement. No canonical disc/track or genre for it.
        if (prefix and not music and re.search(r'\b(?:studio|short|documentary)\s+film\s*$',song,re.I)
                and not any(key(song)==k for k in keys) and not close_duration(e,t,25)
                and not extras and n>=12 and len(release['media'])>=2):
            extras.add(i);continue
        composition=key(base(t['title']))
        if not composition or key(song)!=composition or key(song) in keys or composition==keys[i]:return None
        if not ((anchor and close_duration(e,t,2)) or (prefix and close_duration(e,t,25))):return None
        rivals=[j for j,u in enumerate(tracks) if key(base(u['title']))==composition and close_duration(e,u,25)]
        if rivals!=[i]:return None
        # Do not silently add an unconfirmed mastering/version or guest label.
        display[i]=dict(t,title=song)
        if close_duration(e,t,3):tight.add(i)
    if len(structured)*2<n or len(strict)*3<2*n or len(tight)*4<3*n:return None
    if any(sum(i in tight for i in ix)*3<2*len(ix) for ix in per_disc.values()):return None
    if len(display)+len(extras)!=n:return None
    return {'mapping':strict,'display':display,'positions':set(display),'strong':len(strict),'extras':extras}


def rc7_context_candidate(entries,release,legacy):
    plan=rc7_context_plan(entries,release)
    if not plan:return None
    # Previously known matches must not map to a different catalog slot.
    tracks=sorted(release_tracks(release),key=lambda t:(int(t['disc']),int(t['number'])))
    if any(i not in plan['positions'] or t!=tracks[i] for i,t in legacy.items()):return None
    return plan


def catalog_first_plan(entries,release):
    """Exact ordered, uniquely named complete album; no heading-only match.
    Unknown/variant annotations may identify the composition, not the audio.
    No cross-edition or reordered fallback; legacy paths handle those cases.
    """
    if release.get('_rc7_context_group'): return rc7_context_plan(entries,release)
    if release.get('_rc7_ordered_group'): return rc7_ordered_plan(entries,release)
    n=len(entries); artist=credit(release); tracks=release_tracks(release)
    if not (release.get('_source')=='itunes' and artist and 5<=n<=150 and complete_catalog(release,n) and not duplicate_positions(entries) and all(e.get('id') for e in entries)): return None
    if catalog_album_credit_conflict(entries,release): return None
    try: tracks=sorted(tracks,key=lambda t:(int(t['disc']),int(t['number'])))
    except (ValueError,TypeError): return None
    keys=[norm(t['title']) for t in tracks]
    if len(set(keys))!=n or not all(keys): return None
    strict={}; display={}; strong=0; anchors=0
    for i,(e,t) in enumerate(zip(entries,tracks)):
        if not cover_credit_compatible(e,t,release): return None
        if not close_duration(e,t,25): return None
        parsed=catalog_title_parse(e.get('title') or e.get('track'),artist)
        title=parsed['title']; target=t['title']; exact=norm(title)==keys[i]
        music=e.get('_source_music') or {}
        structured=structured_catalog_anchor(e,t,release) and norm(music.get('track'))==keys[i]
        raw_song=parsed['raw']
        if parsed['artist_anchor']:
            raw_song=re.sub(r'^'+re.escape(artist)+r'\s*[-–—]+\s*','',parsed['raw'],flags=re.I)
            raw_song=re.sub(r'\s*[-–—]+\s*'+re.escape(artist)+r'$','',raw_song,flags=re.I)
        # Do not let a removed annotation shadow another actual catalog title.
        if norm(raw_song) in keys and norm(raw_song)!=keys[i]: return None
        exact=exact or norm(raw_song)==keys[i]
        if structured_catalog_anchor(e,t,release) and music.get('track') and not structured: return None
        anchor=parsed['artist_anchor'] or structured_catalog_anchor(e,t,release) or norm(e.get('artist'))==norm(artist)
        if not anchor: return None
        anchors+=1
        # Never discard an actual catalog title that contains a known suffix.
        raw_exact=norm(track_title(e.get('title') or e.get('track'),artist))==keys[i]
        exact=exact or raw_exact
        if exact:
            strong+=1; display[i]=dict(t)
            if close_duration(e,t,8): strict[i]=t
            continue
        tail=parsed['terminal']
        if not tail or norm(tail[0])!=keys[i] or norm(title) in keys: return None
        # Unknown suffix: preserve it in displayed title; only group album.
        # Even a structured track field cannot prove the audio version.
        # An independently supplied exact track title supports clean display
        # of an unknown upload annotation, not strict recording identity.
        display[i]=dict(t,title=target if structured and not _VERSION_HINT.search(tail[1]) else target+' ('+tail[1]+')')
    if anchors!=n or strong*4<3*n: return None
    return {'mapping':strict,'display':display,'positions':set(range(n)),'strong':strong}

def catalog_equivalent_editions(evaluated,entries):
    if len(evaluated)<2: return None
    plans=[]
    def fingerprint(r):
        return (r['title'],credit(r),r.get('date'),tuple(normalize_genres(r.get('_genres'))),r.get('_artwork'),release_tracks(r))
    first=min((r for r,_,_ in evaluated),key=lambda r:r['id'])
    for r,legacy,complete in evaluated:
        plan=catalog_first_plan(entries,r) if complete else None
        if not plan or fingerprint(r)!=fingerprint(first) or any(plan['mapping'].get(i)!=t for i,t in legacy.items()): return None
        plans.append(plan)
    ids=sorted({r['id'] for r,_,_ in evaluated})
    if len(ids)!=len(evaluated): return None
    r=dict(first,_catalog_first_group=True,_equivalent_catalog_ids=ids,_catalog_edition_ambiguous=True)
    return r,plans[0]['mapping']


def unanimous_apple_track_genre(rows,collection_id,expected):
    songs=[t for t in rows if t.get('wrapperType')=='track' and t.get('kind')=='song' and t.get('collectionId')==collection_id]
    if not expected or len(songs)!=expected: return []
    values=[normalize_genres(t.get('primaryGenreName')) for t in songs]
    return values[0] if values and len(values[0])==1 and all(v==values[0] for v in values) else []


def apple_release(title, entries, *, country='DE', evaluated_out=None):
    artist,album=album_guess(title)
    try:
        def api(endpoint, **params):
            return json.loads(fetch('https://itunes.apple.com/'+endpoint+'?'+urlencode(params))).get('results',[])
        albums=api('search',term=(artist+' '+album).strip(),entity='album',country=country,limit=15)
        search_count=len(albums)
        albums=[a for a in albums if (not artist or norm(a.get('artistName'))==norm(artist)) and a.get('artistName') and album_key(a.get('collectionName'))==album_key(album)]
        # Query-only retry: the plus is retained in the edition filter.
        if not albums and search_count < 15 and artist and album.rstrip().endswith('+'):
            base=album.rstrip()[:-1].rstrip()
            if base:
                rows=api('search',term=artist+' '+base,entity='album',country=country,limit=15)
                candidates=[a for a in rows if norm(a.get('artistName'))==norm(artist)
                    and str(a.get('collectionName') or '').rstrip().endswith('+')
                    and album_key(a.get('collectionName'))==album_key(album)]
                if len(rows)<15 and 1<=len(candidates)<=2:
                    albums=candidates; search_count=len(rows)
                    print('iTunes: Suchvariante ohne Pluszeichen; Edition mit Pluszeichen beibehalten.')
        albums.sort(key=lambda a:abs((a.get('trackCount') or 0)-len(entries)))
        accepted=[]; cover_candidates=[]; identity_candidates=[]; evaluated=[]
        print('iTunes: passende Albumnamen:',len(albums))
        for a in albums[:2 if artist else 5]:
            rows=api('lookup',id=a['collectionId'],entity='song',country=country)
            media={}
            for t in rows:
                if t.get('wrapperType')!='track' or t.get('kind')!='song' or t.get('collectionId')!=a['collectionId']: continue
                disc=t.get('discNumber',1)
                media.setdefault(disc,[]).append({'title':t.get('trackName',''),'position':t.get('trackNumber',0),'length':t.get('trackTimeMillis'), 'artist-credit':[{'name':t.get('artistName') or a['artistName']}]})
            r={'id':'itunes-'+str(a['collectionId']),'title':a['collectionName'],'artist-credit':[{'name':a['artistName']}], 'date':(a.get('releaseDate') or '')[:10], 'media':[{'position':d,'tracks':ts,'track-count':len(ts)} for d,ts in sorted(media.items())], '_source':'itunes', '_genres':normalize_genres(a.get('primaryGenreName')), '_artwork': a.get('artworkUrl100') or a.get('artworkUrl60') or ''}
            if catalog_album_credit_conflict(entries,r):
                evaluated.append((r,{},False)); print('iTunes-Kandidat verworfen: widerspruechlicher Albumkuenstler.'); continue
            n=len(release_tracks(r)); mapping=matches(entries,r)
            print('iTunes-Kandidat:',credit(r),'–',r['title'],f'{len(mapping)}/{n} Titel passend')
            complete=complete_catalog(r,a.get('trackCount'))
            if complete and not r['_genres']:
                r['_genres']=unanimous_apple_track_genre(rows,a['collectionId'],a.get('trackCount'))
                if r['_genres']: r['_genre_evidence']='unanimous_apple_tracks'
            evaluated.append((r,mapping,complete))
            strong=strong_source_album_identity(entries,r,mapping)
            partial=partial_album_identity(entries,r,mapping)
            print('  Album-Evidenz:', f'Katalog komplett={complete}; positionsbezogene Titel={len(ordered_title_evidence(entries,r))}; unabhaengige Kuenstlerhinweise={artist_evidence_count(entries,credit(r))}; starke Identitaet={strong}; Teilidentitaet={partial}')
            context=source_album_context(title,entries) if artist and complete and n==len(entries) else None
            decorated_identity=bool(context and norm(context[0])==norm(credit(r))
                                    and album_key(context[1])==album_key(r['title'])
                                    and len(r.get('media',[]))==1 and n>=5
                                    and len(ordered_title_evidence(entries,r))==n
                                    and sum(contextual_title(e.get('title'),artist,album)[1] for e in entries)>=3
                                    and not duplicate_positions(entries)
                                    and all(t['number']==str(i+1) and t['disc']=='1' for i,t in mapping.items()))
            if (complete and (partial or complete_contextual_album_identity(entries,r,mapping))) or strong or decorated_identity:
                if not complete: r['_catalog_incomplete']=True
                identity_candidates.append((r,mapping))
            if complete and artist and n==len(entries) and n>=5 and len(mapping)/n>=0.7 and all(t['number']==str(i+1) and t['disc']=='1' for i,t in mapping.items()) and r['_artwork']:
                cover_candidates.append((r,mapping))
            if complete and (len(mapping)==n and n/len(entries)>=.8 and (artist or n>=3) or artist and n==len(entries) and n>=10 and len(mapping)==n-1 and all(t['number']==str(i+1) and t['disc']=='1' for i,t in mapping.items())): accepted.append((r,mapping))
        if evaluated_out is not None and search_count<15 and len(evaluated)==len(albums):
            evaluated_out.extend(evaluated)
        if artist and search_count<15 and len(evaluated)==len(albums)>1:
            equivalent=catalog_equivalent_editions(evaluated,entries)
            if equivalent:
                print('Catalog-first: identische Katalogmetadaten mehrerer IDs; Edition offen.')
                return equivalent
        if not accepted and artist and search_count<15 and len(albums)==1 and len(evaluated)==1:
            r,legacy,complete=evaluated[0]
            plan=catalog_first_plan(entries,r) if complete else None
            if not plan and complete:
                contextual=rc7_context_candidate(entries,r,legacy)
                if contextual:
                    r.update(_catalog_first_group=True,_rc7_context_group=True)
                    print('RC7: unabhaengige Album- und Aufnahme-Evidenz bestaetigt.')
                    return r,contextual['mapping']
                candidate=rc7_ordered_plan(entries,r)
                if candidate and all(candidate['display'].get(i)==t for i,t in legacy.items()):
                    r.update(_catalog_first_group=True,_rc7_ordered_group=True)
                    print('RC7: vollstaendige geordnete Katalogevidenz mit sparsamen Kuenstlerhinweisen.')
                    return r,candidate['mapping']
            if plan and all(plan['mapping'].get(i)==t for i,t in legacy.items()):
                r['_catalog_first_group']=True
                print('Catalog-first: Albumgruppe durch vollstaendige Reihenfolge bestaetigt;',len(plan['mapping']),'Aufnahmen zugeordnet.')
                return r,plan['mapping']
        if not accepted and search_count<15 and len(albums)==1 and len(evaluated)==1:
            r,mapping,complete=evaluated[0]
            if complete and remaster_group_evidence(entries,r,mapping)[3]:
                r.update(_remaster_group=True,_postpilot_group=True,_album_identity_only=True)
                print('Remaster-Albumgruppe bestaetigt; abweichende Aufnahmeversionen bleiben vorlaeufig.')
                return r,mapping
        if len(accepted)>1:
            print('iTunes: mehrere bestaetigte Kandidaten; Editionsidentitaet offen.')
            return None,{}
        if accepted and all(x[1]==accepted[0][1] and norm(credit(x[0]))==norm(credit(accepted[0][0])) for x in accepted):
            print('Album via iTunes bestaetigt (nur Metadaten).'); return accepted[0]
        if not accepted and len(identity_candidates)==1 and len(evaluated)==len(albums):
            r,mapping=identity_candidates[0]
            # A same-name search hit with no song evidence is not a rival.
            # Rival title evidence remains ambiguous. Incomplete unrelated
            # catalogs are excluded only with independent artist evidence.
            rivals=[(other,ma,complete) for other,ma,complete in evaluated if other is not r]
            strong=strong_source_album_identity(entries,r,mapping)
            def excluded_rival(other, ma, complete):
                if ma or ordered_title_evidence(entries,other): return False
                if complete: return True
                # An incomplete, differently credited catalog with zero title
                # evidence cannot veto a strong, independently credited match.
                # A failed lookup still aborts the search, as before.
                return (strong and bool(release_tracks(other))
                        and norm(credit(other))!=norm(credit(r))
                        and artist_evidence_count(entries,credit(other))==0)
            if all(excluded_rival(other,ma,complete) for other,ma,complete in rivals):
                r['_album_identity_only']=True
                print('iTunes: Album und Albumkuenstler eindeutig; offene Titel bleiben vorlaeufig.'); return r,mapping
            print('iTunes: Albumidentitaet offen; konkurrierende oder unvollstaendige Kataloge.')
        elif not accepted:
            print('iTunes: Albumidentitaet offen; sichere Kandidaten:',len(identity_candidates),'ausgewertet:',len(evaluated),'Suchtreffer:',len(albums))
        if not accepted and len(albums)==1 and len(cover_candidates)==1:
            r,mapping=cover_candidates[0]; r['_cover_only']=True
            print('iTunes: Albumcover eindeutig; Trackverifizierung separat.'); return r,mapping
    except Exception as exc: print('iTunes-Metadaten nicht verfuegbar:',exc)
    return None,{}


def catalog_artist_hint(title, entries):
    """One consistent source name can guide a search, not authorize tagging."""
    known, album = album_guess(title)
    if known or not album or len(entries)<5 or duplicate_positions(entries): return ''
    if re.search(r'\b(?:playlist|compilation|various artists|mix|shuffle|greatest hits)\b',album,re.I): return ''
    hints={}
    for e in entries:
        raw=display_source_title(e.get('title'))
        parts=re.split(r'\s+[-–—]\s+',raw,maxsplit=1)
        candidates=[]
        if len(parts)==2 and all(parts): candidates.append(parts[0])
        for field in ('uploader','channel'):
            value=e.get(field)
            if isinstance(value,str) and value.endswith(' - Topic'): candidates.append(value[:-8])
        if isinstance(e.get('artist'),str): candidates.append(e['artist'])
        music=e.get('_source_music') or {}
        if isinstance(music,dict) and album_key(music.get('album'))==album_key(album):
            value=music.get('album_artist') or music.get('artist')
            if isinstance(value,str): candidates.append(value)
        for name in candidates:
            name=name.strip(); key=norm(name)
            if key and key not in {'variousartists','unknown','unknownartist','playlist'} and len(name)<=100:
                hints.setdefault(key,name)
    return next(iter(hints.values())) if len(hints)==1 else ''


def remember_source_music(entry, info):
    """Retain structured music evidence for the same video, including current
    yt-dlp plural fields. Never infer a solo name from a multi-artist array."""
    if not isinstance(info,dict) or info.get('id')!=entry.get('id'): return
    fields={k:info[k].strip() for k in ('album','album_artist','artist','track')
            if isinstance(info.get(k),str) and 0<len(info[k].strip())<=250}
    for singular,plural in (('artist','artists'),('album_artist','album_artists')):
        names=info.get(plural)
        if isinstance(names,(list,tuple)) and names:
            if all(isinstance(x,str) and 0<len(x.strip())<=250 for x in names):
                # Explicit arrays take precedence over deprecated scalar aliases.
                if len(names)==1: fields[singular]=names[0].strip()
                else:
                    fields.pop(singular,None)
                    fields[plural]=[x.strip() for x in names]
    if fields.get('album') and any(fields.get(k) for k in ('album_artist','artist','album_artists','artists')):
        entry['_source_music']=fields


def provisional_music_album_context(pid, title, entries):
    """Conservative album-only fallback when catalogs are unavailable/no-match.

    Limit to music album playlist IDs, distinct video IDs and non-mixed headings.
    Count independent tracks, not multiple fields from one video. A weak single
    prefix is never enough; explicit matching album credits or repeated consistent
    track credits can support a provisional display group, not a release claim.
    """
    if not pid.startswith('OLAK5uy_') or len(entries)<5 or duplicate_positions(entries): return None
    if any(not e.get('id') or not e.get('title') for e in entries): return None
    heading=clean_title(title)
    if not heading or re.search(r'\b(?:playlist|compilation|various artists|mix|shuffle|greatest hits)\b',heading,re.I): return None
    hinted,album=album_guess(heading)
    if not album: return None
    votes={}; names={}; explicit_album={}; songs={}
    def add(name,i,song,album_credit=False):
        if not isinstance(name,str) or not name.strip(): return True
        name=name.strip(); key=norm(name)
        if not key or key in {'variousartists','unknown','unknownartist','playlist'} or len(name)>100: return False
        names.setdefault(key,name); votes.setdefault(key,set()).add(i)
        songs.setdefault(key,set()).add(norm(song))
        if album_credit: explicit_album.setdefault(key,set()).add(i)
        return True
    for i,e in enumerate(entries):
        raw=display_source_title(e.get('title')); parts=re.split(r'\s+[-–—]\s+',raw,maxsplit=1)
        song=parts[1] if len(parts)==2 else raw
        music=e.get('_source_music') or {}
        same=isinstance(music,dict) and album_key(music.get('album'))==album_key(album)
        if isinstance(music,dict) and music.get('album') and not same: return None
        if same and music.get('album_artists'): return None
        ac=music.get('album_artist') if same else None
        if ac and not add(ac,i,song,True): return None
        # When explicit album artist exists, a distinct track artist may be a guest.
        for name in (e.get('artist'),music.get('artist') if same else None):
            if name and (not ac or norm(name)==norm(ac)) and not add(name,i,song): return None
        if same and music.get('artists') and not ac: return None
        for field in ('channel','uploader'):
            value=e.get(field)
            if isinstance(value,str) and value.endswith(' - Topic'):
                if not add(value[:-8],i,song): return None
        if len(parts)==2 and not add(parts[0],i,song): return None
    if len(votes)!=1: return None
    key=next(iter(votes)); artist=names[key]; positions=votes[key]
    if hinted and norm(hinted)!=key: return None
    # Three distinct songs and distributed evidence, or explicit album credit
    # from two different recordings. Neither marks an audio recording verified.
    if len(explicit_album.get(key,set()))<2 and (len(positions)<3 or len(songs[key]-{''})<3 or (max(positions)-min(positions))*2<len(entries)-1): return None
    display=[dict(e,title=display_source_title(e.get('title'),artist,album)) for e in entries]
    return artist,album,display


def sparse_catalog_release(title, entries):
    """Search with a weak hint, accept only strong independent catalog alignment.
    A second storefront is metadata-only, not an audio access workaround.
    """
    artist=catalog_artist_hint(title,entries)
    if not artist: return None,{}
    _,album=album_guess(title)
    print('Katalogsuche mit vorlaeufigem Kuenstlerhinweis:',artist,'–',album)
    for country in ('DE','US'):
        r,mapping=apple_release(artist+' – '+album,entries,country=country)
        if not r: continue
        n=len(entries); tracks=release_tracks(r)
        if (r.get('_rc7_ordered_group') or r.get('_rc7_context_group')) and norm(credit(r))==norm(artist) and album_key(r.get('title'))==album_key(album):
            plan=catalog_first_plan(entries,r)
            if plan and plan['mapping']==mapping: return r,mapping
        if (norm(credit(r))!=norm(artist) or album_key(r.get('title'))!=album_key(album)
            or len(tracks)!=n or len(r.get('media',[]))!=1 or r.get('_catalog_incomplete')
            or not complete_catalog(r,n) or (len(mapping)*4<3*n and not complete_contextual_album_identity(entries,r,mapping))
            or len(ordered_title_evidence(entries,r))*10<9*n
            or any(t['number']!=str(i+1) or t['disc']!='1' for i,t in mapping.items())):
            continue
        print('Kuenstlerhinweis durch Katalog-Trackliste bestaetigt:',credit(r),'–',r['title'])
        return r,mapping
    return None,{}


def exact_song_album_release(title, entries, *, country='DE'):
    """Find exact album IDs via bounded clean song queries, then verify the
    entire ordered catalogue. Never use a song hit itself as album proof."""
    artist, album = album_guess(title)
    if not artist or not album or len(entries)<3 or duplicate_positions(entries): return None,{}
    if any(not e.get('id') for e in entries): return None,{}
    def api(endpoint, **params):
        return json.loads(fetch('https://itunes.apple.com/'+endpoint+'?'+urlencode(params))).get('results',[])
    candidates={}; seen=set()
    try:
        for i in dict.fromkeys((0,1,2,len(entries)//2,len(entries)-1)):
            e=entries[i]; song=catalog_title_parse(e.get('title') or e.get('track'),artist)['title']
            if not song or norm(song) in seen: continue
            seen.add(norm(song))
            rows=api('search',term=artist+' '+song,media='music',entity='song',country=country,limit=50)
            for t in rows:
                cid=t.get('collectionId')
                if (type(cid) is not int or t.get('wrapperType')!='track' or t.get('kind')!='song'
                    or norm(t.get('artistName'))!=norm(artist) or album_key(t.get('collectionName'))!=album_key(album)
                    or norm(t.get('trackName'))!=norm(song)): continue
                if e.get('duration') and t.get('trackTimeMillis') and not close_duration(e,{'length':t['trackTimeMillis']},25): continue
                candidates[cid]=True
            if len(candidates)>4: return None,{}
        accepted=[]
        for cid in candidates:
            rows=api('lookup',id=cid,entity='song',country=country,limit=200)
            headers=[a for a in rows if a.get('wrapperType')=='collection' and a.get('collectionId')==cid]
            if len(headers)!=1: continue
            a=headers[0]
            if norm(a.get('artistName'))!=norm(artist) or album_key(a.get('collectionName'))!=album_key(album) or a.get('trackCount')!=len(entries): continue
            media={}
            for t in rows:
                if t.get('wrapperType')!='track' or t.get('kind')!='song' or t.get('collectionId')!=cid: continue
                d=t.get('discNumber',1); n=t.get('trackNumber')
                if type(d) is not int or d<1 or type(n) is not int or n<1: break
                media.setdefault(d,[]).append({'title':t.get('trackName',''),'position':n,'length':t.get('trackTimeMillis'),'artist-credit':[{'name':t.get('artistName') or a['artistName']}]})
            else:
                r={'id':'itunes-'+str(cid),'title':a['collectionName'],'artist-credit':[{'name':a['artistName']}], 'date':(a.get('releaseDate') or '')[:10], 'media':[{'position':d,'tracks':sorted(ts,key=lambda t:t['position']),'track-count':len(ts)} for d,ts in sorted(media.items())], '_source':'itunes','_genres':normalize_genres(a.get('primaryGenreName')),'_artwork':a.get('artworkUrl100') or a.get('artworkUrl60') or ''}
                if not complete_catalog(r,len(entries)) or catalog_album_credit_conflict(entries,r): continue
                tracks=release_tracks(r); mapping=matches(entries,r)
                if not r['_genres']:
                    r['_genres']=unanimous_apple_track_genre(rows,cid,a.get('trackCount'))
                    if r['_genres']: r['_genre_evidence']='unanimous_apple_tracks'
                plan=catalog_first_plan(entries,r)
                if plan and all(plan['mapping'].get(i)==t for i,t in mapping.items()):
                    r['_catalog_first_group']=True
                    accepted.append((r,plan['mapping']))
                elif len(mapping)==len(entries) and all(mapping.get(i)==t for i,t in enumerate(tracks)):
                    accepted.append((r,mapping))
        if len(accepted)==1 and len(candidates)==1:
            r,mapping=accepted[0]; print('Album via gezielter Song-Suche bestaetigt:',credit(r),'–',r['title'],f'{len(mapping)}/{len(entries)}'); return r,mapping
        print('Gezielte Song-Suche: keine eindeutige vollstaendige Trackliste;',len(candidates),'Kandidaten')
    except Exception as exc: print('Gezielte Song-Suche nicht verfuegbar:',exc)
    return None,{}


def discover_album(entries, hint=''):
    """Independent song search; require cross-song votes and ordered catalog agreement."""
    from collections import Counter
    if len(entries)<3: return None, {}
    def api(endpoint, **params):
        return json.loads(fetch('https://itunes.apple.com/'+endpoint+'?'+urlencode(params))).get('results',[])
    artist,_=album_guess(hint)
    votes=Counter(); candidates={}; seen=set()
    try:
        for i in dict.fromkeys((0,len(entries)//4,len(entries)//2,3*len(entries)//4,len(entries)-1)):
            e=entries[i]; raw=re.sub(r'^\d{1,3}\.\s+', '',clean_title(e.get('track') or e.get('title')))
            if not raw or norm(raw) in seen: continue
            seen.add(norm(raw))
            rows=api('search',term=raw,entity='song',country='DE',limit=50)
            ids=set()
            for t in rows:
                a=t.get('artistName',''); cid=t.get('collectionId')
                if not cid or not a or not t.get('collectionName') or (artist and norm(a)!=norm(artist)): continue
                if not (title_keys(raw,a)&title_keys(t.get('trackName'),a)): continue
                if e.get('duration') and t.get('trackTimeMillis') and abs(float(e['duration'])-t['trackTimeMillis']/1000)>25: continue
                ids.add(cid); candidates[cid]=t
            votes.update(ids)
        ranked=[cid for cid,n in votes.most_common() if n>=2]
        if len(ranked)>8: return None, {}
        accepted=[]
        for cid in ranked:
            rows=api('lookup',id=cid,entity='song',country='DE')
            a=next((t for t in rows if t.get('wrapperType')=='collection' and t.get('collectionId')==cid),None)
            if not a or not a.get('artistName') or not a.get('collectionName'): continue
            media={}
            for t in rows:
                if t.get('wrapperType')!='track' or t.get('kind')!='song' or t.get('collectionId')!=cid: continue
                media.setdefault(t.get('discNumber',1),[]).append({'title':t.get('trackName',''),'position':t.get('trackNumber',0),'length':t.get('trackTimeMillis'),'artist-credit':[{'name':t.get('artistName') or a['artistName']}]})
            r={'id':'itunes-'+str(cid),'title':a['collectionName'],'artist-credit':[{'name':a['artistName']}],'date':(a.get('releaseDate') or '')[:10],'media':[{'position':d,'tracks':sorted(ts,key=lambda t:t['position']),'track-count':len(ts)} for d,ts in sorted(media.items())],'_source':'itunes','_genres':normalize_genres(a.get('primaryGenreName')),'_artwork':a.get('artworkUrl100') or candidates[cid].get('artworkUrl100','')}
            if catalog_album_credit_conflict(entries,r): continue
            tracks=release_tracks(r); n=len(tracks); mapping=matches(entries,r)
            if n<3 or n!=a.get('trackCount') or len(mapping)!=n or n/len(entries)<.8: continue
            if any(mapping.get(i)!=t for i,t in enumerate(tracks)): continue
            accepted.append((r,mapping))
        if accepted:
            accepted.sort(key=lambda x:-len(x[1]))
            best=accepted[0]; peers=[x for x in accepted if len(x[1])==len(best[1])]
            if all(album_key(x[0]['title'])==album_key(best[0]['title']) and norm(credit(x[0]))==norm(credit(best[0])) and x[1]==best[1] for x in peers):
                print('Album anhand Songtiteln erkannt:',credit(best[0]),'–',best[0]['title']); return best
    except Exception as exc: print('Songbasierte Albumsuche nicht verfuegbar:',exc)
    return None, {}


def postpilot_search_hint(title, entries):
    """Search hints only, never a verdict or a provisional artist assignment."""
    from collections import Counter
    heading=clean_title(title)
    if re.search(r'\b(?:playlist|compilation|various artists|mix|shuffle|greatest hits)\b',heading,re.I):
        return '', '', False
    m=re.fullmatch(r'\[([^\[\]]+)\]\s+(.+)',heading)
    if m and all(x.strip() for x in m.groups()):
        return m.group(1).strip(),m.group(2).strip(),False
    core=soundtrack_core(heading)
    if core:
        return '',core,True
    a,b=album_guess(heading)
    if a: return a,b,False
    votes={}; names={}
    for i,e in enumerate(entries):
        if i in duplicate_positions(entries): continue
        raw=presentation_title(e.get('title'))
        parts=re.split(r'\s+[-–—]\s+',raw,maxsplit=1)
        if len(parts)==2 and all(parts):
            lead=source_credit_parts(parts[0])[0].strip()
            if lead and len(lead)<=100 and norm(lead) not in {'variousartists','unknown','unknownartist','playlist'}:
                k=norm(lead); names[k]=lead; votes.setdefault(k,set()).add(norm(parts[1]))
    ranked=sorted(((len(v-{''}),k) for k,v in votes.items()),reverse=True)
    if ranked and ranked[0][0]>=3 and ranked[0][0]*3>=len(entries) and (len(ranked)==1 or ranked[0][0]>=ranked[1][0]*2):
        return names[ranked[0][1]],heading,False
    return '',heading,False


def grouping_presentation(value):
    """Remove only terminal video labels; keep live/take/remix qualifiers.
    For album grouping and display, NOT strict recording verification."""
    raw=presentation_title(value)
    raw=re.sub(r'\s*[_|/]\s*(?:visuali[sz]er|(?:official\s+)?audio|(?:official\s+)?video)\s*([)\]])$',r'\1',raw,flags=re.I)
    return raw.strip()


def structured_catalog_anchor(entry,track,release):
    """Independent album/recording credit already present in the source cache."""
    music=entry.get('_source_music') or {}
    if not isinstance(music,dict) or not music.get('album'): return False
    if album_key(music['album'])!=album_key(release.get('title')): return False
    allowed={norm(credit(release)),norm(track.get('artist'))}-{''}
    if music.get('artist') and norm(music['artist']) in allowed: return True
    artists=music.get('artists') or []
    return bool(artists and norm(' & '.join(artists)) in allowed)


def contextual_catalog_pair(entry,track,release):
    """A catalog-grounded, version-preserving match for album grouping only."""
    artist=credit(release); album=release.get('title','')
    raw=grouping_presentation(entry.get('title') or entry.get('track'))
    target=grouping_presentation(track.get('title'))
    if not raw or not target or not cover_credit_compatible(entry,track,release): return False,False
    music=entry.get('_source_music') or {}
    if isinstance(music,dict) and music.get('artists'):
        allowed={norm(artist),norm(track.get('artist'))}
        if any(norm(v) not in allowed for v in music['artists']) and norm(' & '.join(music['artists'])) not in allowed: return False,False
    if entry.get('duration') and track.get('length') and not close_duration(entry,track,25): return False,False
    # A bare song title with an internal dash must be tried before artist parsing.
    def same(a,b):
        return norm(a)==norm(b) or cover_title_compatible(a,b,'',album)
    if same(raw,target): return True,structured_catalog_anchor(entry,track,release)
    song,anchored=contextual_title(raw,artist,album)
    if anchored and same(song,target): return True,True
    # An exact catalog track credit can identify a collaboration, without
    # splitting legitimate artist names containing ampersands.
    track_artist=track.get('artist') or ''
    if track_artist and norm(track_artist)!=norm(artist):
        song,credited=contextual_title(raw,track_artist,album)
        if credited and same(song,target): return True,structured_catalog_anchor(entry,track,release)
    # A presentation label can replace a year on a live-video title. The
    # resulting match is for the album group only, never for strict tags.
    source_live=re.fullmatch(r'(.+?\(live in [^()]+?)\s*\)',song if anchored else raw,re.I)
    target_live=re.fullmatch(r'(.+?\(live in [^()]+?)\s*[/_|,]\s*((?:19|20)\d{2})\s*\)',target,re.I)
    if (source_live and target_live and not re.search(r'\b(?:19|20)\d{2}\b',source_live[1])
            and norm(source_live[1])==norm(target_live[1]) and close_duration(entry,track,2)
            and re.search(r'visuali[sz]er',str(entry.get('title')),re.I)):
        return True,anchored
    # Composer prefixes are weaker evidence; accept only for the known exact
    # catalog title and never count a surname alone as an independent anchor.
    prefix,sep,song=raw.partition(':')
    if sep and same(song.strip(),target):
        if norm(prefix)==norm(artist): return True,True
        if len(artist.split())>=2 and norm(prefix)==norm(artist.split()[-1]): return True,False
    return False,False


def soundtrack_label_view(entries, release):
    """Remove a repeated explicit *album* prefix, not a performer name.
    Enabled only for a catalog soundtrack candidate whose film title agrees.
    """
    label=release.get('_soundtrack_label','')
    if not label or norm(soundtrack_core(label))!=norm(soundtrack_core(release.get('title'))): return entries
    cleaned=[]
    for e in entries:
        raw=clean_title(e.get('title'))
        parts=re.split(r'\s+[-–—]\s+',raw,maxsplit=1)
        if len(parts)!=2 or norm(parts[0])!=norm(label) or not parts[1]: return entries
        # A label is not an independent artist hint; retain real explicit credits.
        copy=dict(e,title=parts[1]); cleaned.append(copy)
    return cleaned


def postpilot_strict_mapping(entries,release):
    if release.get('_duplicate_heading'): return duplicate_edition_evidence(entries,release)[1]
    view=soundtrack_label_view(entries,release)
    return {i:t for i,t in matches(view,release).items() if cover_credit_compatible(entries[i],t,release)}


def postpilot_subset_evidence(entries,release,mapping):
    """A complete catalog with a trailing bonus item can establish the album
    group but not the missing item, nor a different video recording.
    Require independent source credits for music and full ordered duration
    evidence for a soundtrack. No missing middle slots, no duplicate IDs.
    """
    n=len(entries); tracks=release_tracks(release)
    if n<5 or len(tracks)!=n+1 or not complete_catalog(release,n+1) or len(release.get('media',[]))!=1 or duplicate_positions(entries) or catalog_album_credit_conflict(entries,release):
        return set(),set(),0,False
    view=soundtrack_label_view(entries,release)
    if release.get('_soundtrack_label'):
        ok=(view is not entries and n>=8 and all(i in mapping and mapping[i]['number']==str(i+1) and close_duration(view[i],mapping[i],2) for i in range(n)))
        return (set(range(n)),set(),n,True) if ok else (set(),set(),0,False)
    if not re.search(r'[\[(]bonus track[\])]',tracks[-1]['title'],re.I): return set(),set(),0,False
    anchors=set(); positions=set()
    for i,(e,t) in enumerate(zip(entries,tracks)):
        if not cover_credit_compatible(e,t,release): return set(),set(),0,False
        if structured_catalog_anchor(e,t,release): anchors.add(i)
        if i in mapping and mapping[i]['number']==str(i+1): positions.add(i);continue
        # Exact title on an explicitly labelled music video can support the
        # album group, but the duration mismatch still blocks strict tags.
        raw=str(e.get('title') or '')
        song,credited=contextual_title(raw,credit(release),release['title'])
        if credited and re.search(r'\(official (?:music )?video\)$',raw,re.I) and norm(song)==norm(t['title']):
            positions.add(i)
    ok=len(positions)==n and len(anchors)*2>=n and len(mapping)>=n-1
    return positions,anchors,len(positions),ok


def remaster_group_evidence(entries, release, mapping):
    """Ordered album grouping across remaster labels. Not mastering identity.

    Require a complete multidisc catalogue, unique version-preserving titles,
    source artist credits, and tight durations on >=80% of slots on every disc.
    No cross-edition/artist guessing or upgrades of strict recording matches.
    """
    n=len(entries); artist=credit(release); album=release.get('title','')
    empty=(set(),set(),0,False)
    if (release.get('_source')!='itunes' or release.get('_catalog_incomplete')
            or not artist or n<10 or len(release.get('media',[]))<2
            or not complete_catalog(release,n) or duplicate_positions(entries)
            or any(not e.get('id') for e in entries) or catalog_album_credit_conflict(entries,release)):
        return empty
    try:
        tracks=sorted(release_tracks(release),key=lambda t:(int(t['disc']),int(t['number'])))
        discs=sorted(int(m.get('position',1)) for m in release['media'])
    except (ValueError,TypeError,KeyError): return empty
    if discs!=list(range(1,len(discs)+1)): return empty
    # Keep meaningful parentheses and all version labels except a terminal,
    # explicitly named remaster annotation. Exchange and (Exchange) differ.
    def key(s):
        s=track_title(s,artist)
        s=re.sub(r'\s*[\[(]remaster(?:ed)?(?:\s+(?:19|20)\d{2})?[\])]\s*$','',s,flags=re.I)
        return ' '.join(unicodedata.normalize('NFKC',s).casefold().split())
    if not any(re.search(r'[\[(]remaster(?:ed)?(?:\s+(?:19|20)\d{2})?[\])]\s*$', t['title'],re.I) for t in tracks): return empty
    keys=[key(t['title']) for t in tracks]
    if not all(keys) or len(set(keys))!=n: return empty
    anchors=set(); near=set(); per_disc={}
    for i,(e,t) in enumerate(zip(entries,tracks)):
        raw=e.get('title') or e.get('track') or ''
        if key(raw)!=keys[i] or norm(t.get('artist'))!=norm(artist): return empty
        # All declared source album names must be the exact edition or its
        # undecorated family; explicit album-artist conflicts already vetoed.
        music=e.get('_source_music') or {}
        if not isinstance(music,dict): return empty
        a=music.get('album')
        if a and album_key(a) not in {album_key(album),album_key(edition_base(album))}: return empty
        allowed=norm(artist)
        if any(norm(v)!=allowed for v in (e.get('artist'),music.get('artist')) if v): return empty
        names=music.get('artists') or []
        if names and allowed not in {norm(v) for v in names}: return empty
        parts=re.split(r'\s+[-–—]\s+',clean_title(raw),maxsplit=1)
        pref=len(parts)==2 and any(norm(v)==allowed for v in parts)
        structured=bool(a and (norm(music.get('artist'))==allowed or allowed in {norm(v) for v in names}))
        if pref or structured: anchors.add(i)
        if not close_duration(e,t,3):
            # Unverified long/short version may support display grouping only
            # if independently credited by the source title or music fields.
            if i not in anchors or not close_duration(e,t,120): return empty
        else: near.add(i)
        per_disc.setdefault(t['disc'],[]).append(i)
    if len(anchors)<max(3,(n+1)//2) or len(near)*5<4*n: return empty
    if any(sum(i in near for i in ix)*5<4*len(ix) for ix in per_disc.values()): return empty
    if any(i not in near or t!=tracks[i] for i,t in mapping.items()): return empty
    return set(range(n)),anchors,n,True


def postpilot_group_evidence(entries,release,mapping):
    """Complete-catalog group evidence; never upgrades the strict mapping."""
    if release.get('_duplicate_heading'):
        pos,strict,ok=duplicate_edition_evidence(entries,release)
        return pos,set(),len(pos),ok
    if release.get('_remaster_group'): return remaster_group_evidence(entries,release,mapping)
    if release.get('_postpilot_subset'): return postpilot_subset_evidence(entries,release,mapping)
    entries=soundtrack_label_view(entries,release)
    n=len(entries); tracks=release_tracks(release)
    if n<5 or len(tracks)!=n or not complete_catalog(release,n) or duplicate_positions(entries) or any(not e.get('id') for e in entries):
        return set(),set(),0,False
    if catalog_album_credit_conflict(entries,release): return set(),set(),0,False
    try:
        tracks=sorted(tracks,key=lambda t:(int(t['disc']),int(t['number'])))
        discs=sorted(int(m.get('position',1)) for m in release.get('media',[]))
    except (ValueError,TypeError): return set(),set(),0,False
    if discs!=list(range(1,len(release.get('media',[]))+1)):
        return set(),set(),0,False
    candidates={}
    for i,e in enumerate(entries):
        hits=[]
        for j,t in enumerate(tracks):
            ok,anchor=contextual_catalog_pair(e,t,release)
            if ok: hits.append((j,anchor))
        if len(hits)==1: candidates[i]=hits[0]
    from collections import Counter
    counts=Counter(j for j,_ in candidates.values())
    pairs={i:(j,a) for i,(j,a) in candidates.items() if counts[j]==1}
    positions=set(pairs); anchors={i for i,(j,a) in pairs.items() if a}
    # Explicit contradictory track credits on an otherwise unmatched entry
    # veto grouping. Do not treat every internal dash as an artist credit.
    known={norm(credit(release))}|{norm(t.get('artist')) for t in tracks}
    for i,e in enumerate(entries):
        music=e.get('_source_music') or {}
        if not isinstance(music,dict): music={}
        if i not in positions and any(norm(v) not in known for v in (e.get('artist'),music.get('artist')) if v):
            return positions,anchors,0,False
    ordered=sum(i==j for i,(j,_) in pairs.items())
    # Full exact sequence is sufficient. Partial grouping requires repeated
    # independent credits and catalog-grounded title evidence, never a guess
    # from a heading alone. Reordered/multi-disc groups additionally require
    # substantial unchanged strict evidence. Only strict matches verify tracks.
    full=ordered==n
    strong=len(anchors)>=3 and len(positions)*5>=4*n and (
        ordered*5>=4*n or (len(mapping)*4>=3*n and len(release.get('media',[]))>1))
    return positions,anchors,ordered,bool(full or strong)


def anniversary_base(value):
    return re.sub(r'\s*\(\d{1,3}\s+year\s+edition\)\s*$', '', str(value or ''), flags=re.I).strip()


def duplicate_edition_evidence(entries, release):
    """Group a named anniversary edition despite one repeated final source ID.
    No duplicate entry receives a verified recording identity. The catalog
    final slot remains missing; source files are never deleted or substituted.
    """
    n=len(entries); artist=credit(release); heading=release.get('_duplicate_heading','')
    if n<10 or not artist or anniversary_base(heading)==heading or not complete_catalog(release,n): return set(),{},False
    duplicates=duplicate_ids(entries)
    if len(duplicates)!=1: return set(),{},False
    pair=next(iter(duplicates.values()))
    if len(pair)!=2 or pair[-1]!=n-1 or catalog_album_credit_conflict(entries,release): return set(),{},False
    if any(not e.get('id') for e in entries): return set(),{},False
    prefix,sep,tail=release['title'].partition(':')
    if not sep or norm(prefix) not in {norm(artist),norm(artist.split()[-1])} or album_key(tail)!=album_key(heading): return set(),{},False
    tracks=sorted(release_tracks(release),key=lambda t:(int(t['disc']),int(t['number'])))
    positions=set(); strict={}; anchors=0; tight=0; base=anniversary_base(heading)
    for i,(e,t) in enumerate(zip(entries,tracks)):
        if i==n-1: continue
        music=e.get('_source_music') or {}; raw=grouping_presentation(e.get('title'))
        if not isinstance(music,dict): return set(),{},False
        if music.get('album') and album_key(music['album']) not in {album_key(base),album_key(heading),album_key(release['title'])}: return set(),{},False
        allowed={norm(artist),norm(t.get('artist'))}
        explicit=[e.get('artist'),music.get('artist')]
        if any(norm(v) not in allowed for v in explicit if v): return set(),{},False
        credits=music.get('artists') or []
        if credits and norm(' & '.join(credits)) not in allowed: return set(),{},False
        title,anchor=contextual_title(raw,artist,heading)
        pre,colon,rest=title.partition(':')
        if colon and norm(pre) in {norm(artist),norm(artist.split()[-1])}: title=rest.strip()
        structured=bool(music.get('album') and (music.get('artist') or credits))
        # Only exact ordered titles, not a fuzzy match or stripped version.
        if norm(title)!=norm(t['title']): continue
        if anchor or structured: anchors+=1
        else: continue
        if not close_duration(e,t,8) and not re.search(r'\(official (?:music )?video\)$',str(e.get('title')),re.I): continue
        positions.add(i)
        if close_duration(e,t,8):
            tight+=1
            if i not in pair: strict[i]=t
    # Multiple source music credits plus a high fraction of ordered titles
    # and tight durations; never accept an arbitrary duplicate compilation.
    ok=(len(positions)*5>=4*n and tight*5>=3*n and anchors*5>=4*n and pair[0] in positions
        and norm(tracks[pair[0]]['title'])!=norm(tracks[-1]['title']))
    return (positions,strict,True) if ok else (set(),{},False)


def duplicate_edition_release(title,entries,*,country='DE'):
    if anniversary_base(title)==title or len(duplicate_ids(entries))!=1: return None,{}
    try:
        def api(endpoint,**params): return json.loads(fetch('https://itunes.apple.com/'+endpoint+'?'+urlencode(params))).get('results',[])
        rows=api('search',term=title,entity='album',country=country,limit=15)
        if len(rows)>=15: return None,{}
        candidates={}
        for a in rows:
            name=a.get('artistName',''); pre,sep,tail=a.get('collectionName','').partition(':')
            if name and sep and norm(pre) in {norm(name),norm(name.split()[-1])} and album_key(tail)==album_key(title) and a.get('trackCount')==len(entries) and type(a.get('collectionId')) is int:
                candidates[a['collectionId']]=a
        if len(candidates)!=1: return None,{}
        cid,a=next(iter(candidates.items())); rows=api('lookup',id=cid,entity='song',country=country,limit=200)
        media={}
        for t in rows:
            if t.get('wrapperType')!='track' or t.get('kind')!='song' or t.get('collectionId')!=cid: continue
            media.setdefault(t.get('discNumber',1),[]).append({'title':t.get('trackName',''),'position':t.get('trackNumber',0),'length':t.get('trackTimeMillis'),'artist-credit':[{'name':t.get('artistName') or a['artistName']}]})
        r={'id':'itunes-'+str(cid),'title':a['collectionName'],'artist-credit':[{'name':a['artistName']}],'date':(a.get('releaseDate') or '')[:10],'media':[{'position':d,'tracks':sorted(ts,key=lambda t:t['position']),'track-count':len(ts)} for d,ts in sorted(media.items())],'_source':'itunes','_genres':normalize_genres(a.get('primaryGenreName')),'_artwork':a.get('artworkUrl100') or a.get('artworkUrl60') or '', '_postpilot_group':True,'_album_identity_only':True,'_duplicate_heading':title}
        pos,mapping,ok=duplicate_edition_evidence(entries,r)
        if ok:
            print('Edition trotz doppelter Playlist-ID gruppiert; keine Duplikat-Verifizierung:',len(pos),'Kontexttitel;',len(mapping),'Katalogtitel')
            return r,mapping
    except Exception as exc: print('Editionssuche nicht verfuegbar:',exc)
    return None,{}


def postpilot_catalog_release(title,entries,*,country='DE'):
    """Bounded metadata-only recovery after the original resolvers fail."""
    if len(entries)<5 or len(entries)>150: return None,{}
    if duplicate_positions(entries): return duplicate_edition_release(title,entries,country=country)
    artist,album,film=postpilot_search_hint(title,entries)
    if not artist and not film: artist=catalog_artist_hint(title,entries)
    if not album: return None,{}
    def api(endpoint,**params):
        return json.loads(fetch('https://itunes.apple.com/'+endpoint+'?'+urlencode(params))).get('results',[])
    def title_ok(value):
        if artist and ':' in str(value):
            prefix,tail=value.split(':',1)
            if norm(prefix) in {norm(artist),norm(artist.split()[-1])}: value=tail.strip()
        if film: return norm(soundtrack_core(value))==norm(album)
        if album_key(value)==album_key(album): return True
        # An undecorated heading can discover a known edition suffix, but the
        # full ordered catalogue must prove that edition. Do not equate remixes.
        return album_key(edition_base(album))==album_key(album) and album_key(edition_base(value))==album_key(album)
    try:
        term=(artist+' '+album+(' soundtrack' if film else '')).strip()
        rows=api('search',term=term,media='music',entity='album',country=country,limit=30)
        albums={a['collectionId']:a for a in rows if type(a.get('collectionId')) is int and a.get('artistName') and title_ok(a.get('collectionName','')) and (not artist or norm(a['artistName'])==norm(artist))}
        print('Erweiterte Katalogsuche:',artist or '(unbekannt)','–',album,'; Kandidaten:',len(albums))
        if film and len(rows)>=30 and len(albums)==1:
            # Search cap is not negative evidence; re-query the candidate artist
            # and require a complete ordered track catalogue before grouping.
            hinted=next(iter(albums.values()))['artistName']
            rows=api('search',term=hinted+' '+album+' soundtrack',media='music',entity='album',country=country,limit=30)
            albums={a['collectionId']:a for a in rows if type(a.get('collectionId')) is int and norm(a.get('artistName'))==norm(hinted) and title_ok(a.get('collectionName',''))}
        discography_recovered=False
        if not albums and artist and not film and len(rows)<30:
            recovered=rc7_discography_candidates(api,artist,album,country)
            if recovered:
                albums=recovered
                discography_recovered=True
                print('RC7: Katalogkandidaten aus exakter Kuenstlerdiskografie:',len(albums))
        if not albums or len(albums)>8 or len(rows)>=30: return None,{}
        # If the source names an exact edition, do not treat a differently
        # named deluxe edition as the exact edition. Full alternate-edition
        # matching remains available when there is no exact-name candidate.
        exact={cid:a for cid,a in albums.items() if album_key(a.get('collectionName'))==album_key(album) and a.get('trackCount') in (len(entries),len(entries)+1,len(entries)+2)}
        if artist and exact and sum(structured_catalog_anchor(e,{'artist':artist},{'title':album,'artist-credit':[{'name':artist}]}) for e in entries)*2>=len(entries):
            albums=exact
        accepted=[]; rivals=[]
        for cid,a in albums.items():
            media={}
            rows=api('lookup',id=cid,entity='song',country=country,limit=200)
            for t in rows:
                if t.get('wrapperType')!='track' or t.get('kind')!='song' or t.get('collectionId')!=cid: continue
                media.setdefault(t.get('discNumber',1),[]).append({'title':t.get('trackName',''),'position':t.get('trackNumber',0),'length':t.get('trackTimeMillis'),'artist-credit':[{'name':t.get('artistName') or a['artistName']}]})
            r={'id':'itunes-'+str(cid),'title':a['collectionName'],'artist-credit':[{'name':a['artistName']}],'date':(a.get('releaseDate') or '')[:10],'media':[{'position':d,'tracks':sorted(ts,key=lambda t:t['position']),'track-count':len(ts)} for d,ts in sorted(media.items())],'_source':'itunes','_genres':normalize_genres(a.get('primaryGenreName')),'_artwork':a.get('artworkUrl100') or a.get('artworkUrl60') or ''}
            observed=len(release_tracks(r)); expected=a.get('trackCount')
            allrows=[t for t in rows if t.get('wrapperType')=='track' and t.get('collectionId')==cid]
            nonaudio=[t for t in allrows if t.get('kind')=='music-video']
            accounted_video=(type(expected) is int and len(allrows)==expected and len(nonaudio)==expected-observed
                and len(nonaudio)>0 and complete_catalog(r,observed) and len({(t.get('discNumber',1),t.get('trackNumber')) for t in allrows})==expected
                and len(r.get('media',[]))==1 and {t.get('trackNumber') for t in allrows}==set(range(1,expected+1)))
            if not complete_catalog(r,a.get('trackCount')) and not accounted_video:
                # A provider may advertise one additional non-returned item.
                # All returned song positions must be contiguous and all source
                # rows must independently agree with the artist/album. Keep
                # the incompleteness flag; never synthesize an omitted row.
                observed=len(release_tracks(r)); expected=a.get('trackCount')
                source_anchored = (artist and norm(artist)==norm(credit(r))
                    and sum(structured_catalog_anchor(e,{'artist':credit(r)},dict(r,title=album)) for e in entries)==len(entries))
                # Explicit soundtrack labels are not composer credits. A unique
                # film candidate can instead be supported by all returned songs,
                # exact slot order, and tightly matching positive durations.
                film_anchored = False
                if film and len(albums)==1 and len(entries)>=8 and len(r.get('media',[]))==1:
                    probe=dict(r,_postpilot_group=True,_soundtrack_label=title)
                    view=soundtrack_label_view(entries,probe)
                    strict=postpilot_strict_mapping(entries,probe)
                    film_anchored=(view is not entries and not catalog_album_credit_conflict(entries,probe)
                        and len(strict)==len(entries) and all(t['disc']=='1' and t['number']==str(i+1)
                            and close_duration(view[i],t,2) for i,t in strict.items()))
                if not (type(expected) is int and expected==observed+1 and observed==len(entries)
                        and complete_catalog(r,observed) and (source_anchored or film_anchored)):
                    print('Erweiterter Katalog unvollstaendig; Identitaet offen.'); return None,{}
                r['_catalog_incomplete']=True
                print('Kataloganzahl widerspruechlich; nur gelieferte Titel auswerten.')
            if not r.get('_catalog_incomplete') and complete_catalog(r,a.get('trackCount')) and not r['_genres']:
                r['_genres']=unanimous_apple_track_genre(rows,cid,a.get('trackCount'))
                if r['_genres']: r['_genre_evidence']='unanimous_apple_tracks'
            if discography_recovered:
                contextual=rc7_context_candidate(entries,r,{}) if not r.get('_catalog_incomplete') else None
                if contextual and len(albums)==1:
                    r.update(_catalog_first_group=True,_rc7_context_group=True)
                    print('RC7: unabhaengige Diskografie-Evidenz bestaetigt.')
                    return r,contextual['mapping']
                candidate=rc7_ordered_plan(entries,r) if not r.get('_catalog_incomplete') else None
                if candidate and len(albums)==1:
                    r.update(_catalog_first_group=True,_rc7_ordered_group=True,_album_identity_only=True)
                    print('RC7: vollstaendige Diskografie-Evidenz bestaetigt.')
                    return r,candidate['mapping']
                continue
            r['_postpilot_group']=True
            if film: r['_soundtrack_label']=title
            if len(release_tracks(r))==len(entries)+1 and not r.get('_catalog_incomplete'):
                r['_postpilot_subset']=True
            if catalog_album_credit_conflict(entries,r): continue
            mapping=postpilot_strict_mapping(entries,r)
            positions,anchors,ordered,ok=postpilot_group_evidence(entries,r,mapping)
            if not film and not r.get('_catalog_incomplete') and complete_catalog(r,a.get('trackCount')) and album_key(r['title'])==album_key(album):
                plan=catalog_first_plan(entries,r)
                if not plan and not ok and artist and len(albums)==1:
                    contextual=rc7_context_candidate(entries,r,mapping)
                    if contextual:
                        r.pop('_postpilot_group',None)
                        r.update(_catalog_first_group=True,_rc7_context_group=True)
                        return r,contextual['mapping']
                sparse=False
                if not plan and not ok and artist and len(albums)==1:
                    candidate=rc7_ordered_plan(entries,r)
                    if candidate and all(candidate['display'].get(i)==t for i,t in mapping.items()):
                        plan=candidate; sparse=True
                if plan and (sparse or all(plan['mapping'].get(i)==t for i,t in mapping.items())) and not ok:
                    if sparse: r['_rc7_ordered_group']=True
                    r.pop('_postpilot_group',None); r['_catalog_first_group']=True
                    mapping=plan['mapping']; positions=plan['positions']; ordered=len(positions); ok=True
            print('Erweiterte Album-Evidenz:',credit(r),'–',r['title'],f'{len(positions)}/{len(entries)} Kontexttitel; {ordered} Positionen; {len(anchors)} Kuenstleranker; {len(mapping)} strikt')
            family=not film and album_key(r['title'])!=album_key(album)
            if r.get('_catalog_incomplete') and (ordered!=len(entries) or len(mapping)!=len(entries)): return None,{}
            if ok and (not family or ordered==len(entries)):
                accepted.append((r,mapping,ordered==len(entries)))
            elif mapping or positions: rivals.append(r)
        # A complete different-length edition cannot be the exact full sequence.
        # Otherwise a competing catalogue with overlapping evidence vetoes.
        if len(accepted)!=1: return None,{}
        r,mapping,full=accepted[0]
        if any(not full or len(release_tracks(other))==len(entries) for other in rivals): return None,{}
        r['_album_identity_only']=True
        if not r.get('_catalog_first_group'): r['_postpilot_group']=True
        print('Erweiterte Albumidentitaet bestaetigt; nicht strikt zugeordnete Titel bleiben vorlaeufig.')
        return r,mapping
    except Exception as exc:
        print('Erweiterte Katalogsuche nicht verfuegbar:',exc)
        return None,{}



def channel_catalog_hint(pid, title, entries):
    """Search hint only: never assign artist or recording from uploader alone."""
    from collections import Counter
    if not pid.startswith('OLAK5uy_') or not 3<=len(entries)<=150 or duplicate_positions(entries): return None
    if any(not e.get('id') or not e.get('title') for e in entries): return None
    heading=clean_title(title)
    if re.search(r'\b(?:playlist|compilation|various artists|mix|shuffle|greatest hits)\b',heading,re.I): return None
    a,album=album_guess(heading)
    if a and norm(a) not in {'album','fullalbum'}: return None
    if not album: return None
    names={}; votes=Counter()
    for e in entries:
        u=e.get('uploader'); c=e.get('channel')
        if not isinstance(u,str) or not isinstance(c,str) or norm(u)!=norm(c): return None
        name=re.sub(r'\s+-\s+Topic$', '', c).strip(); key=norm(name)
        if not key or key in {'album','music','unknown','variousartists','playlist'} or len(name)>100: return None
        names.setdefault(key,name); votes[key]+=1
    key,count=votes.most_common(1)[0]
    if count*10<len(entries)*9: return None
    prefixes=[]
    for e in entries:
        raw=display_source_title(e.get('title')); parts=re.split(r'\s+[-–—]\s+',raw,maxsplit=1)
        if len(parts)==2 and all(parts): prefixes.append(parts[0])
    matching=[p for p in prefixes if norm(p)==key or norm(p)+'music'==key]
    # A channel suffix such as Music is only resolved with repeated title credits.
    artist=matching[0] if len(matching)>=3 and len({norm(p) for p in matching})==1 else names[key]
    if any(norm(p)!=norm(artist) for p in prefixes): return None
    if count!=len(entries):
        if len(matching)<3: return None
        if any(norm(re.sub(r'\s+-\s+Topic$', '', e['channel']))!=key and not e['channel'].endswith(' - Topic') for e in entries): return None
    if any(e.get('artist') and norm(e['artist'])!=norm(artist) for e in entries): return None
    return artist,album


def channel_consensus_provisional(artist,album,entries,evaluated):
    """All returned exact editions agree on a complete source sequence.

    This is artist/album display evidence only. No release, track mapping,
    artwork, genre, date or catalog ID is selected by this function.
    """
    if not 2<=len(evaluated)<=2 or len(entries)<3 or duplicate_positions(entries): return None
    if any(not e.get('id') or not e.get('title') or norm(e.get('channel'))!=norm(artist)
           or norm(e.get('uploader'))!=norm(artist) for e in entries): return None
    signatures=[]; ids=set(); n=len(entries)
    for r,m,complete in evaluated:
        if not complete or not r.get('id') or r['id'] in ids or norm(credit(r))!=norm(artist) or album_key(r.get('title'))!=album_key(album): return None
        if len(r.get('media',[]))!=1 or not complete_catalog(r,n) or catalog_album_credit_conflict(entries,r): return None
        ids.add(r['id']); tracks=sorted(release_tracks(r),key=lambda t:int(t['number']))
        if len(m)!=n: return None
        for i,(e,t) in enumerate(zip(entries,tracks)):
            if m.get(i)!=t or t['disc']!='1' or t['number']!=str(i+1) or not close_duration(e,t,8) or not cover_credit_compatible(e,t,r): return None
            if norm(e.get('track') or e.get('title'))!=norm(t['title']): return None
        signatures.append(tuple((t['title'],t['artist'],t['length']) for t in tracks))
    if signatures[0]!=signatures[1]: return None
    return artist,album,[dict(e,title=e.get('track') or e['title']) for e in entries]


def channel_live_heading_provisional(artist,album,entries):
    """Discover an explicitly live album heading without selecting an edition.
    Only complete, ordered exact audio evidence can support provisional grouping.
    An extra catalog item must be explicitly identified as a music video.
    """
    if not artist or len(entries)<3 or duplicate_positions(entries) or re.search(r'\(Live\)$',album,re.I): return None
    if any(not e.get('id') or not e.get('title') or norm(e.get('channel'))!=norm(artist)
           or norm(e.get('uploader'))!=norm(artist) or not re.search(r'\(Live\)\s*$',e['title'],re.I) for e in entries): return None
    n=len(entries); target=album+' (Live)'
    def api(endpoint,**params):
        return json.loads(fetch('https://itunes.apple.com/'+endpoint+'?'+urlencode(params))).get('results',[])
    try:
        rows=api('search',term=artist+' '+album,entity='album',country='DE',limit=50)
        if len(rows)>=50:
            rows=api('search',term=artist+' '+target,entity='album',country='DE',limit=100)
        candidates=[a for a in rows if type(a.get('collectionId')) is int and norm(a.get('artistName'))==norm(artist) and album_key(a.get('collectionName'))==album_key(target)]
        if len(rows)>=100 or len(candidates)!=1: return None
        a=candidates[0]; cid=a['collectionId']; expected=a.get('trackCount')
        if expected not in (n,n+1): return None
        rows=api('lookup',id=cid,entity='song',country='DE',limit=200)
        tracks=[t for t in rows if t.get('wrapperType')=='track' and t.get('collectionId')==cid]
        songs=[t for t in tracks if t.get('kind')=='song']
        videos=[t for t in tracks if t.get('kind')=='music-video']
        if len(tracks)!=expected or len(songs)!=n or len(videos)!=expected-n: return None
        if any(t.get('discNumber')!=1 or type(t.get('trackNumber')) is not int for t in tracks): return None
        if {t['trackNumber'] for t in tracks}!=set(range(1,expected+1)): return None
        if {t['trackNumber'] for t in songs}!=set(range(1,n+1)): return None
        if any(norm(t.get('artistName'))!=norm(artist) or album_key(t.get('collectionName'))!=album_key(target) for t in songs): return None
        r={'id':'itunes-'+str(cid),'title':a['collectionName'],'artist-credit':[{'name':a['artistName']}], 'media':[{'position':1,'track-count':n,'tracks':[{'title':t.get('trackName',''),'position':t['trackNumber'],'length':t.get('trackTimeMillis'),'artist-credit':[{'name':t['artistName']}]} for t in sorted(songs,key=lambda t:t['trackNumber'])]}]}
        if not complete_catalog(r,n) or catalog_album_credit_conflict(entries,r): return None
        strict=matches(entries,r)
        if len(strict)!=n: return None
        for i,e in enumerate(entries):
            t=strict[i]
            if t['disc']!='1' or t['number']!=str(i+1) or not close_duration(e,t,8) or not cover_credit_compatible(e,t,r): return None
            if norm(track_title(e.get('title'),artist))!=norm(track_title(t['title'],artist)): return None
        return artist,album,[dict(e,title=e.get('track') or e['title']) for e in entries]
    except Exception as exc:
        print('Live-Katalogsuche nicht verfuegbar:',exc)
        return None


def channel_catalog_recovery(pid,title,entries,*,provisional_out=None):
    """Only a complete, exact, ordered and duration-backed catalog may win.

    This is additive after existing resolvers fail. No provisional channel tags,
    synthetic catalog credits, or relaxed track/edition matching.
    """
    hint=channel_catalog_hint(pid,title,entries)
    if not hint: return None,{}
    artist,album=hint
    evaluated=[]
    r,m=apple_release(artist+' – '+album,entries,evaluated_out=evaluated)
    if provisional_out is not None and (not r or r.get('_catalog_edition_ambiguous')):
        context=channel_consensus_provisional(artist,album,entries,evaluated)
        if not context and not r:
            context=channel_live_heading_provisional(artist,album,entries)
        if context: provisional_out.append(context)
    if not r or norm(credit(r))!=norm(artist) or album_key(r.get('title'))!=album_key(album): return None,{}
    if any(r.get(k) for k in ('_cover_only','_catalog_incomplete','_edition_unconfirmed','_catalog_edition_ambiguous')): return None,{}
    n=len(entries)
    if not complete_catalog(r,n) or len(r.get('media',[]))!=1 or catalog_album_credit_conflict(entries,r): return None,{}
    strict=matches(entries,r)
    if len(strict)!=n or len(m)!=n or strict!=m: return None,{}
    for i,e in enumerate(entries):
        t=strict[i]
        if t['disc']!='1' or t['number']!=str(i+1) or not close_duration(e,t,8) or not cover_credit_compatible(e,t,r): return None,{}
        if norm(track_title(e.get('title'),artist))!=norm(track_title(t['title'],artist)): return None,{}
    return r,strict


def rc7_catalog_recovery(title, entries, release, mapping):
    """Shared final Apple resolver. A cover alone must not end the search.
    Existing confirmed identities and conflicting editions are never replaced.
    """
    if release and not release.get('_cover_only'):
        return release, mapping
    candidate, proposed = postpilot_catalog_release(title, entries)
    if not candidate:
        return release, mapping
    if release:
        if (candidate.get('id') != release.get('id') or norm(credit(candidate)) != norm(credit(release))
                or album_key(candidate.get('title')) != album_key(release.get('title'))
                or not candidate.get('_catalog_first_group')):
            return release, mapping
        plan = catalog_first_plan(entries, candidate)
        tracks = sorted(release_tracks(candidate), key=lambda t: (int(t['disc']), int(t['number'])))
        if not plan or any(i not in plan['positions'] or t != tracks[i] for i,t in mapping.items()):
            return release, mapping
        print('RC7: Cover-Kandidat durch unabhaengige Album-Evidenz bestaetigt.')
    return candidate, proposed


def normalize_genres(values):
    if isinstance(values,str): values=[values]
    if not isinstance(values,(list,tuple)): return []
    out=[]; seen=set()
    for v in values:
        if not isinstance(v,str): continue
        v=' '.join(v.split()); k=norm(v)
        if not k or len(v)>80 or k in {'music','musik','unknown','unknowngenre','various','variousartists','other'} or k in seen: continue
        out.append(v); seen.add(k)
        if len(out)==3: break
    return out


def release_genres(release,*,refresh=False):
    """Only a catalog-identified album supplies automatic genres."""
    if not release or any(release.get(k) for k in ('_cover_only','_edition_unconfirmed','_catalog_incomplete')): return []
    values=normalize_genres(release.get('_genres'))
    if values: return values
    # Only use actual provider genres. Never infer from title, artist or genre
    # of a different release. MusicBrainz genre votes must be positive.
    def mb_genres(obj):
        rows=[g for g in obj.get('genres',[]) if isinstance(g,dict) and type(g.get('count')) is int and g['count']>0]
        rows.sort(key=lambda g:(-g['count'],str(g.get('name',''))))
        return normalize_genres([g.get('name') for g in rows])
    values=mb_genres(release)
    if values: return values
    if not refresh: return []
    rid=release.get('id','')
    try:
        if release.get('_source')=='itunes' and re.fullmatch(r'itunes-\d+',rid):
            cid=int(rid.split('-')[1]); rows=json.loads(fetch('https://itunes.apple.com/lookup?'+urlencode({'id':cid,'country':'DE'}))).get('results',[])
            hits=[a for a in rows if a.get('collectionId')==cid and a.get('wrapperType')=='collection' and norm(a.get('artistName'))==norm(credit(release)) and album_key(a.get('collectionName'))==album_key(release.get('title')) and a.get('trackCount')==len(release_tracks(release))]
            return normalize_genres(hits[0].get('primaryGenreName')) if len(hits)==1 else []
        if musicbrainz_enabled() and re.fullmatch(r'[0-9a-fA-F-]{36}',rid):
            obj=mb('release/'+rid,inc='genres+artist-credits')
            if obj.get('id')==rid and album_key(obj.get('title'))==album_key(release.get('title')) and norm(credit(obj))==norm(credit(release)):
                return mb_genres(obj)
    except Exception as exc: print('Genre-Katalog nicht verfuegbar:',exc)
    return []


def album_genre_plan(release, entries, mapping):
    """Use album genre independently of catalogue completeness, but only
    for an accepted group with every returned song independently matched.
    Caller still limits the write to evidence-backed positions.
    """
    if not release or release.get('_cover_only') or release.get('_edition_unconfirmed'): return []
    if release.get('_catalog_incomplete'):
        if not (release.get('_postpilot_group') and release.get('_album_identity_only') and len(mapping)==len(entries)==len(release_tracks(release))
                and postpilot_group_evidence(entries,release,mapping)[3]): return []
        return normalize_genres(release.get('_genres'))
    return release_genres(release)


def enrich_album_genres(release, values):
    """Optional finer genres from a uniquely identified MusicBrainz release
    group. Never turn artist biography, title words or broad labels into guessed
    subgenres. Keep provider fallback if unavailable or ambiguous.
    """
    global _mb_genre_blocked_until
    broad={'electronic','alternative','dance','jazz','klassik','classical','pop','rock','hiphoprap','hiphop','soundtrack','soundtracks','rbsoul'}
    if not release or not values or not all(norm(v) in broad for v in values) or time.monotonic()<_mb_genre_blocked_until: return values
    title=release.get('title',''); artist=credit(release)
    if not title or not artist: return values
    # For verified editions, seek the release GROUP rather than guessing
    # genres from a different artist or an arbitrary similarly named album.
    if release.get('_duplicate_heading'): title=anniversary_base(release['_duplicate_heading'])
    title=edition_base(title)
    def same(g): return norm(credit(g))==norm(artist) and album_key(g.get('title'))==album_key(title) and g.get('primary-type')=='Album'
    try:
        rg=release.get('release-group') or {}; gid=rg.get('id')
        if not (gid and re.fullmatch(r'[0-9a-fA-F-]{36}',gid)):
            query='releasegroup:'+lucene(title)+' AND artist:'+lucene(artist)
            result=mb('release-group',query=query,limit=15)
            rows=result.get('release-groups',[])
            if len(rows)>=15 or result.get('count',len(rows))>len(rows): return values
            ids={g.get('id') for g in rows if same(g) and re.fullmatch(r'[0-9a-fA-F-]{36}',str(g.get('id','')))}
            if len(ids)!=1: return values
            gid=next(iter(ids))
        detail=mb('release-group/'+gid,inc='genres+artist-credits')
        if detail.get('id')!=gid or not same(detail): return values
        votes=[g for g in detail.get('genres',[]) if isinstance(g,dict) and type(g.get('count')) is int and g['count']>=2 and norm(g.get('name')) not in broad]
        votes.sort(key=lambda g:(-g['count'],str(g.get('name',''))))
        precise=normalize_genres([g.get('name') for g in votes])
        if not precise: return values
        # First value is useful on single-genre formats. Original broad
        # provider label remains as a secondary value if space permits.
        merged=normalize_genres(precise[:2]+values)
        print('Genre-Details: MusicBrainz Release-Gruppe',gid,';',', '.join(merged))
        return merged
    except Exception as exc:
        print('Genre-Details nicht verfuegbar; Kataloggenre erhalten:',exc)
        if isinstance(exc,HTTPError) and exc.code in (429,503): _mb_genre_blocked_until=time.monotonic()+120
        return values


WIKIDATA_API='https://www.wikidata.org/w/api.php'
GENRE_BROAD={'electronic','alternative','dance','jazz','klassik','classical','pop','rock','metal','hiphoprap','hiphop','soundtrack','soundtracks','rbsoul','world','country','folk','reggae','blues'}


def wikidata_enabled():
    # Enable automatic refinement of eligible newly tagged albums. Explicit
    # opt-out disables new requests, not reuse of an already accepted genre.
    return os.environ.get('VLC_IMPORT_WIKIDATA','1').strip()=='1'


def wd_request(**params):
    value=json.loads(fetch(WIKIDATA_API+'?'+urlencode(dict(format='json',**params)),limit=2_000_000))
    if not isinstance(value,dict) or 'error' in value: raise ValueError('Wikidata Antwort ungueltig')
    return value


def wd_values(entity,prop,referenced=False):
    rows=entity.get('claims',{}).get(prop,[])
    out=[]
    for row in rows:
        snak=row.get('mainsnak',{})
        if row.get('rank') not in ('normal','preferred') or snak.get('snaktype')!='value' or snak.get('property')!=prop: continue
        if referenced and not any(isinstance(r,dict) and r.get('snaks') for r in row.get('references',[])): continue
        v=snak.get('datavalue',{}).get('value')
        if isinstance(v,dict) and v.get('id'): v=v['id']
        if v is not None: out.append(v)
    return out


def wd_label(obj):
    return obj.get('labels',{}).get('en',{}).get('value','')


def genre_identity(release,base):
    if not release or release.get('_source')!='itunes' or any(release.get(k) for k in ('_cover_only','_edition_unconfirmed','_catalog_incomplete','_playlist_group','_catalog_edition_ambiguous')): return None
    rid=release.get('id',''); artist=credit(release); title=release.get('title',''); year=str(release.get('date',''))[:4]
    if not re.fullmatch(r'itunes-[0-9]+',rid) or not artist or not title or not re.fullmatch(r'[0-9]{4}',year) or not all(norm(v) in GENRE_BROAD for v in base): return None
    if not complete_catalog(release,len(release_tracks(release))) or not release_tracks(release): return None
    return {'id':rid,'artist':artist,'title':title,'year':year,'base':list(base)}


def wikidata_genres(release,base,*,playlist_id=None):
    ident=genre_identity(release,base)
    if not ident: return None
    try:
        aid=ident['id'].split('-')[1]
        search=wd_request(action='query',list='search',srsearch='haswbstatement:P2281='+aid,srnamespace=0,srlimit=5)
        q=search.get('query',{}); hits=q.get('search',[])
        route='apple_id'
        if (not search.get('continue') and type(q.get('searchinfo',{}).get('totalhits')) is int and q['searchinfo']['totalhits']==0 and q.get('search')==[]
                and isinstance(playlist_id,str) and re.fullmatch(r'OLAK5uy_[A-Za-z0-9_-]{33}',playlist_id)):
            search=wd_request(action='query',list='search',srsearch='haswbstatement:P4300='+playlist_id,srnamespace=0,srlimit=5)
            q=search.get('query',{}); hits=q.get('search',[])
            route='playlist_id'
        if search.get('continue') or q.get('searchinfo',{}).get('totalhits')!=1 or len(hits)!=1: return None
        item=hits[0].get('title','')
        if not re.fullmatch(r'Q[1-9][0-9]*',item): return None
        e=wd_request(action='wbgetentities',ids=item,props='claims|labels',languages='en').get('entities',{}).get(item,{})
        if e.get('id')!=item or norm(wd_label(e))!=norm(ident['title']) or not {'Q482994','Q169930'}.intersection(wd_values(e,'P31')): return None
        apple_ids=set(wd_values(e,'P2281'))
        if route=='apple_id' and apple_ids!={aid}: return None
        if route=='playlist_id' and (set(wd_values(e,'P4300'))!={playlist_id} or (apple_ids and apple_ids!={aid})): return None
        years={v['time'][1:5] for v in wd_values(e,'P577') if isinstance(v,dict) and re.fullmatch(r'\+[0-9]{4}-.*',v.get('time','')) and v.get('precision',0)>=9}
        if years!={ident['year']}: return None
        performers=set(wd_values(e,'P175')); gs=set(wd_values(e,'P136'))
        if len(performers)!=1 or len(gs)!=1 or gs!=set(wd_values(e,'P136',True)): return None
        ids=sorted(performers|gs)
        if not all(isinstance(x,str) and re.fullmatch(r'Q[1-9][0-9]*',x) for x in ids): return None
        labels=wd_request(action='wbgetentities',ids='|'.join(ids),props='labels',languages='en').get('entities',{})
        if any(labels.get(x,{}).get('id')!=x for x in ids): return None
        if norm(wd_label(labels[next(iter(performers))]))!=norm(ident['artist']): return None
        precise=normalize_genres([wd_label(labels[next(iter(gs))])])
        if len(precise)!=1 or (base and norm(precise[0]) in GENRE_BROAD): return None
        values=normalize_genres(precise+base)
        result={'identity':ident,'item':item,'genre_id':next(iter(gs)),'values':values,'source':'wikidata_referenced_claim'}
        if route=='playlist_id': result.update(source='wikidata_playlist_referenced_claim',playlist_id=playlist_id)
        return result
    except Exception as exc:
        print('Wikidata-Genre nicht verfuegbar:',type(exc).__name__)
        return None


def choose_wikidata_genres(release,base,state,old_genres,enabled,*,playlist_id=None):
    ident=genre_identity(release,base)
    if not ident: return base
    cached=state.get('wikidata_genre')
    if not isinstance(cached,dict) or cached.get('identity')!=ident or not (cached.get('source')=='wikidata_referenced_claim' or (cached.get('source')=='wikidata_playlist_referenced_claim' and playlist_id and cached.get('playlist_id')==playlist_id)): cached=None
    # Never recategorize already tagged albums automatically. Reuse an exact
    # cached decision only if all existing tags agree with its primary genre.
    existing_keys={norm(g) for tags in old_genres for g in tags if g}
    if cached:
        values=normalize_genres(cached.get('values'))
        if len(values)>=1 and values[1:]==normalize_genres(base) and (not base or norm(values[0]) not in GENRE_BROAD) and existing_keys<={norm(genre_fields(values)['genre'][0])}:
            return values
    if existing_keys or not enabled: return base
    found=wikidata_genres(release,base,playlist_id=playlist_id)
    if found:
        state['wikidata_genre']=found
        print('Wikidata-Genre:',', '.join(found['values']))
        return found['values']
    return base


def reviewed_genre_identity(release,base):
    """Bind reviewed evidence to an exact catalog, never to artist alone."""
    identity=genre_identity(release,base)
    if identity is None: return None
    tracks=release_tracks(release)
    if any(type(t['length']) is not int or t['length']<=0 for t in tracks): return None
    rows=[[t[k] for k in ('disc','number','title','artist','length')] for t in tracks]
    identity['track_sha256']=hashlib.sha256(json.dumps(rows,ensure_ascii=False,separators=(',',':')).encode('utf-8')).hexdigest()
    return identity


BUNDLED_REVIEWED_GENRE_JSON = b'{\n  "schema": 1,\n  "records": [\n    {\n      "identity": {\n        "id": "itunes-6815845773",\n        "artist": "The Afterimage",\n        "title": "Lumi\xc3\xa8re",\n        "year": "2015",\n        "base": [\n          "Rock"\n        ],\n        "track_sha256": "9a84628488c382b3b42b3d2bd6f22e35a64fb8a8cb870e4649b11c96ecfc8a3c"\n      },\n      "genres": [\n        "Metalcore",\n        "Progressive Metal"\n      ],\n      "sources": [\n        {\n          "url": "https://www.albumoftheyear.org/album/311895-the-afterimage-lumire.php",\n          "evidence": "Album-specific Metalcore and Progressive Metal, release date 2015-08-28, all eight track names in order."\n        },\n        {\n          "url": "https://www.tragicherorecords.co/theafterimage",\n          "evidence": "Original label identifies band with metalcore and progressive/djent music and specifically discusses Lumiere."\n        },\n        {\n          "url": "https://theafterimage.bandcamp.com/album/lumi-re",\n          "evidence": "Artist release page confirms eight ordered titles, corresponding durations, date and metal/hardcore/progressive tags."\n        }\n      ]\n    }\n  ]\n}\n'

def reviewed_genre_record(release,base,*,path=None):
    """Read an explicitly installed, locally reviewed data file. This is
    not an automatic web lookup and does not attest the contents of URLs.
    No filename/title/artist-only rule, no remote requests, no code execution.
    """
    identity=reviewed_genre_identity(release,base)
    if identity is None: return None
    default_path=path is None
    if default_path: path=Path(__file__).resolve().parent/'vlc_genre_evidence.json'
    try:
        if default_path and not path.exists() and not path.is_symlink():
            raw=BUNDLED_REVIEWED_GENRE_JSON
        else:
            if path.is_symlink() or not path.is_file() or path.stat().st_size>512_000: return None
            with path.open('rb') as f: raw=f.read(512_001)
        if len(raw)>512_000: return None
        obj=json.loads(raw)
        if not isinstance(obj,dict) or obj.get('schema')!=1 or not isinstance(obj.get('records'),list): return None
        hits=[r for r in obj['records'] if isinstance(r,dict) and r.get('identity')==identity]
        if len(hits)!=1: return None
        row=hits[0]; values=row.get('genres'); sources=row.get('sources')
        if not isinstance(values,list) or not 1<=len(values)<=2 or normalize_genres(values)!=values or norm(values[0]) in GENRE_BROAD: return None
        if not isinstance(sources,list) or not 2<=len(sources)<=8: return None
        hosts=set()
        for source in sources:
            if not isinstance(source,dict) or not isinstance(source.get('url'),str) or not isinstance(source.get('evidence'),str) or not source['evidence'].strip() or len(source['evidence'])>500: return None
            url=urlparse(source['url'])
            if url.scheme!='https' or not url.hostname or url.username or url.password: return None
            hosts.add(re.sub(r'^www\.', '', url.hostname))
        if len(hosts)<2: return None
        return {'identity':identity,'values':normalize_genres(values+base),'sources':sources,'source':'local_reviewed_catalog_evidence','registry_sha256':hashlib.sha256(raw).hexdigest()}
    except (OSError,ValueError,TypeError,AttributeError): return None


def choose_catalog_genres(release,base,state,old_genres,enabled,*,playlist_id=None):
    found=reviewed_genre_record(release,base)
    existing={norm(g) for tags in old_genres for g in tags if g}
    if found and existing<={norm(genre_fields(found['values'])['genre'][0])}:
        state['reviewed_genre']=found
        print('Genre-Details: lokal gepruefte Katalogevidenz;',', '.join(found['values']))
        return found['values']
    return choose_wikidata_genres(release,base,state,old_genres,enabled,playlist_id=playlist_id)


def genre_fields(values):
    """One visible genre for VLC, additional provider evidence in SUBGENRE.
    Normalize known spelling aliases, not guessed artist classifications.
    """
    aliases={'drumandbass':'Drum & Bass','drumbass':'Drum & Bass','dnb':'Drum & Bass',
             'hiphop':'Hip-Hop','hiphoprap':'Hip-Hop','classical':'Klassik','klassik':'Klassik',
             'soundtrack':'Soundtracks','soundtracks':'Soundtracks','numetal':'Nu Metal',
             'metalcore':'Metalcore','trapmetal':'Trap Metal','alternativerb':'Alternative R&B',
             'indie':'Indie','indierock':'Indie Rock','jazz':'Jazz','pop':'Pop','trap':'Trap',
             'electronic':'Electronic','dance':'Dance','alternative':'Alternative','rock':'Rock',
             'triphop':'Trip-Hop','darkambient':'Dark Ambient','mathrock':'Math Rock','ukgarage':'UK Garage','shoegaze':'Shoegaze','afrobeat':'Afrobeat','chamberpop':'Chamber Pop'}
    normalized=normalize_genres([aliases.get(norm(v),v.title() if v.islower() else v) for v in normalize_genres(values)])
    if not normalized: return {}
    fields={'genre':normalized[:1]}
    if len(normalized)>1: fields['subgenre']='; '.join(normalized[1:])
    return fields


def display_disc_plan(entries, release, mapping):
    """Infer DISPLAY positions only from a complete contiguous disc layout
    supported by strict, position-consistent anchors on every disc.
    No modification to mapping, recording identity or existing verified tags.
    """
    if not release or not release.get('_postpilot_group') or release.get('_catalog_incomplete') or len(release.get('media',[]))<2: return {}
    try:
        tracks=release_tracks(release); expected=[]; discs={}
        for t in tracks:
            d,k,total=(int(t[x]) for x in ('disc','number','total'))
            if min(d,k,total)<1 or k>total: return {}
            discs.setdefault(d,[]).append((k,total))
        if sorted(discs)!=list(range(1,len(discs)+1)): return {}
        for d,rows in sorted(discs.items()):
            n=len(rows)
            if rows!=[(k,n) for k in range(1,n+1)]: return {}
            expected.extend((str(d),str(k),str(n)) for k in range(1,n+1))
        if len(expected)!=len(entries): return {}
        anchored=set()
        for i,t in mapping.items():
            if not 0<=i<len(expected) or tuple(t[x] for x in ('disc','number','total'))!=expected[i]: return {}
            anchored.add(t['disc'])
        if anchored!={str(d) for d in discs} and not (release.get('_remaster_group') and remaster_group_evidence(entries,release,mapping)[3]): return {}
        return {i:dict(zip(('discnumber','tracknumber','tracktotal'),v)) for i,v in enumerate(expected) if i not in mapping}
    except (ValueError,TypeError,KeyError): return {}


def read_genres(path,fmt):
    try:
        from mutagen import File
        f=File(path,easy=False); t=f.tags
        if not t: return []
        if fmt=='flac': return list(t.get('genre') or [])
        frame=t.get('TCON')
        return list(frame.text) if frame else []
    except Exception: return []


def provisional_tags(title,entries,i,e):
    artist,album=album_guess(search_title(title,entries))
    raw=clean_title(e.get('title') or e.get('id'))
    def prefix(x):
        parts=re.split(r'\s+[-–—]\s+',clean_title(x.get('title')),maxsplit=1)
        return parts if len(parts)==2 else ('','')
    common=bool(artist and entries and all(not x.get('artist') or norm(x.get('artist'))==norm(artist) for x in entries) and all(not any(prefix(x)) or norm(artist) in {norm(v) for v in prefix(x)} for x in entries))
    p=prefix(e)
    performer=e.get('artist') or (artist if common else '')
    song=e.get('track') or (p[1] if performer and norm(p[0])==norm(performer) else p[0] if performer and norm(p[1])==norm(performer) else raw)
    return {'title':re.sub(r'^\d{1,3}\.\s+', '', clean_title(song)),'artist':performer,'albumartist':artist if common else 'Various Artists','album':album if common else clean_title(title),'vlc_import_status':'provisional','tracknumber':str(i+1),'tracktotal':str(len(entries))}


def fresh_provisional_tags(lookup_title, meta_entries, i, e, soundtrack, source_context):
    tags=provisional_tags(lookup_title,meta_entries,i,e)
    if soundtrack:
        composer,film,_=soundtrack
        tags.update(title=e.get('title') or tags['title'],albumartist=composer,artist=e.get('artist') or composer,album=film+' (Original Motion Picture Soundtrack)')
    elif source_context:
        inferred_artist,inferred_album,display_entries=source_context
        music=e.get('_source_music') or {}
        source_artist=''
        if isinstance(music,dict) and album_key(music.get('album'))==album_key(inferred_album):
            source_artist=music.get('artist') or ', '.join(music.get('artists') or [])
        performer=e.get('artist') or source_artist or inferred_artist
        if norm(performer) in {'variousartists','unknown','unknownartist'}: performer=inferred_artist
        tags.update(title=display_entries[i]['title'] or tags['title'],albumartist=inferred_artist,artist=performer,album=inferred_album)
    return tags


def album_provisional_tags(release, entries, i, e):
    artist = credit(release)
    performer = e.get('artist') or artist
    if norm(performer) == 'variousartists': performer = artist
    source = (e.get('title') or e.get('id')) if i in duplicate_positions(entries) else (e.get('track') or e.get('title') or e.get('id'))
    return {'title':track_title(contextual_title(source,artist,release['title'])[0] if i not in duplicate_positions(entries) else source,artist),
            'artist':performer,'albumartist':artist,'album':release['title'],
            'vlc_import_status':'provisional','tracknumber':str(i+1),'tracktotal':str(len(entries))}


def album_validation(entries, release, mapping, files):
    if release and release.get('_catalog_edition_ambiguous'): return False
    duplicates = duplicate_ids(entries)
    if duplicates:
        print('WARNUNG: doppelte Video-IDs; keine automatische Umbenennung oder Loeschung:')
        for vid,positions in duplicates.items():
            print('  '+vid+': '+', '.join(str(i+1)+' '+str(entries[i].get('title','')) for i in positions))
    if not release:
        print('Originalalbum: nicht verifiziert (Playlist ist kein Nachweis der Albumvollstaendigkeit).')
        return False
    tracks = release_tracks(release)
    verified = {(t['disc'],t['number']) for i,t in mapping.items() if i in files}
    missing = [t for t in tracks if (t['disc'],t['number']) not in verified]
    print(f'Originalalbum: {len(tracks)-len(missing)}/{len(tracks)} Katalogtitel lokal zugeordnet.')
    if missing:
        print('Katalogtitel nicht einzeln verifiziert:')
        for t in missing: print('  Disc '+t['disc']+' / '+t['number']+': '+t['title'])
    incomplete_catalog=bool(release.get('_catalog_incomplete'))
    if incomplete_catalog: print('Katalogumfang nicht bestaetigt; Albumidentitaet ist kein Vollstaendigkeitsnachweis.')
    soundtrack_order_mismatch=bool(release.get('_soundtrack_group') and (len(entries)!=len(tracks) or any(t['disc']!='1' or t['number']!=str(i+1) for i,t in mapping.items())))
    if soundtrack_order_mismatch: print('Soundtrack: Playlist-Reihenfolge/Edition weicht vom Katalog ab.')
    group_mismatch=bool(release.get('_playlist_group') and (release.get('_edition_unconfirmed') or len(entries)!=len(tracks) or any(t['disc']!='1' or t['number']!=str(i+1) for i,t in mapping.items())))
    if group_mismatch: print('Albumfamilie: Playlist-Reihenfolge/Edition weicht vom Katalog ab.')
    if duplicates or missing or incomplete_catalog or soundtrack_order_mismatch or group_mismatch:
        print('ALBUM NICHT VOLLSTAENDIG VERIFIZIERT; keine fehlenden Titel geraten.')
    return bool(tracks and not missing and not duplicates and not incomplete_catalog and not soundtrack_order_mismatch and not group_mismatch)


def provisional_disc(tags, release):
    # Only infer a disc when the identified release has exactly one medium.
    if release and len(release.get('media', [])) == 1:
        tracks = release_tracks(release)
        discs = {t['disc'] for t in tracks}
        if len(discs) == 1:
            tags.setdefault('discnumber', next(iter(discs)))
    return tags


def local_album_agrees(path,fmt,release):
    if not release: return False
    try:
        from mutagen import File
        t=File(path,easy=False).tags
        if not t: return False
        a=(t.get('albumartist') or [''])[0] if fmt=='flac' else str(t.get('TPE2') or '')
        b=(t.get('album') or [''])[0] if fmt=='flac' else str(t.get('TALB') or '')
        return bool(a and b and norm(a)==norm(credit(release)) and album_key(b)==album_key(release.get('title')))
    except Exception: return False


def confirmed_tags(path,fmt):
    # Preserve previously confirmed tags, including from importer 1.x, on outages.
    try:
        from mutagen import File
        f=File(path,easy=False); t=f.tags
        if not t: return False
        if fmt=='flac':
            album=(t.get('album') or [''])[0]
            status=(t.get('vlc_import_status') or [''])[0]
        else:
            album=str(t.get('TALB') or '')
            status=str(t.get('TXXX:VLC_IMPORT_STATUS') or '')
        return bool(album and status!='provisional' and not album.startswith('Playlist:'))
    except Exception: return False


def reviewed_metadata_protected(path, fmt, record):
    """Keep explicitly reviewed local FLAC metadata, including manual edits
    made afterwards. Never apply the marker to a newly downloaded file."""
    marker=record.get('rc6_review_update')
    if fmt!='flac' or not isinstance(marker,dict) or record.get('file')!=path.name:
        return False
    fields=marker.get('fields'); cover=marker.get('cover_sha256')
    if not isinstance(fields,list) or any(not isinstance(k,str) or k not in {'title','artist','albumartist','discnumber','genre','subgenre'} for k in fields): return False
    if not re.fullmatch(r'[0-9a-f]{64}',str(marker.get('plan_sha256',''))): return False
    if cover is not None and not re.fullmatch(r'[0-9a-f]{64}',str(cover)): return False
    return bool(fields or cover) and bool(record.get('tag_signature',{}).get('tags'))


def manual_tags_changed(path, fmt, record):
    old=record.get('tag_signature',{}).get('tags',{})
    if not old or record.get('stamp')==[path.stat().st_size,path.stat().st_mtime_ns]: return False
    try:
        from mutagen import File
        t=File(path,easy=False).tags
        if not t: return False
        for key, frame in [('artist','TPE1'),('albumartist','TPE2'),('title','TIT2'),('album','TALB')]:
            value=(t.get(key) or [''])[0] if fmt=='flac' else str(t.get(frame) or '')
            if value and value!=old.get(key,''): return True
    except Exception: return False
    return False


# In-memory only; scoped to one import. Do not retry an identical failed
# artwork URL in the separate storefront searches during the same run.
_cover_failed_urls = None


def cover_rejection(data):
    info=image_info(data)
    if info: return f'{info[2]}, {info[0]}x{info[1]}, {len(data)} Bytes'
    kind=('WebP' if data[:4]==b'RIFF' and data[8:12]==b'WEBP' else
          'AVIF/HEIF' if data[4:8]==b'ftyp' else
          'HTML/XML' if data.lstrip().startswith(b'<') else
          'PNG unlesbarer Header' if data.startswith(b'\x89PNG') else
          'JPEG unlesbarer Header' if data.startswith(b'\xff\xd8') else 'unbekannt')
    return f'{kind}, {len(data)} Bytes'


def cover_cache(cache, release):
    if not release or release.get('_edition_unconfirmed'): return None
    key=release['id']
    apple=release.get('_source')=='itunes'
    if not apple and not re.fullmatch(r'[0-9a-fA-F-]{36}',key): return None
    p=cache/(safe(key)+'.cover')
    allow_near=catalog_jpeg_allowed(release)
    def validate_art(data):
        return square_cover(data) or (near_square_jpeg(data) if allow_near else None)
    if p.exists():
        result=validate_art(p.read_bytes())
        if result: return result
    result=None
    if apple:
        url=(release.get('_artwork') or '').strip()
        if url:
            big=re.sub(r'/[0-9]+x[0-9]+(?:bb|sr)?\.(jpg|png)$',r'/1000x1000bb.\1',url)
            variants=[big,url]
            # An additional standard size is useful only for the actual Apple
            # image host and a recognized artwork size suffix.
            host=urlparse(url).hostname or ''
            if urlparse(url).scheme=='https' and host.endswith('.mzstatic.com'):
                variants.append(re.sub(r'/[0-9]+x[0-9]+(?:bb|sr)?\.(jpg|png)$',r'/600x600bb.\1',url))
            for candidate in dict.fromkeys(variants):
                if _cover_failed_urls is not None and candidate in _cover_failed_urls: continue
                try:
                    data=fetch(candidate)
                    result=validate_art(data)
                    if result:
                        if isinstance(result,CatalogJPEG): print('iTunes-Katalogcover akzeptiert (nahezu quadratisch):',cover_rejection(data))
                        break
                    print('iTunes-Cover verworfen:',cover_rejection(data))
                except Exception as exc: print('iTunes-Cover nicht verfuegbar:',type(exc).__name__,getattr(exc,'code',''))
                if _cover_failed_urls is not None: _cover_failed_urls.add(candidate)
    else: result=cover_for(release)
    if result:
        tmp=p.with_suffix('.tmp'); tmp.write_bytes(result[0]); os.replace(tmp,p)
    return result


def cover_title_compatible(a, b, artist='', album=''):
    """Artwork-only equivalence for explicitly numbered movements of this album.

    Roman/Arabic numbers and Part/Pt. labels vary between catalogs. Require
    the exact album prefix, equal movement number and compatible movement name;
    never change audio verification or discard live/remix qualifiers.
    """
    if compatible_title(a,b,artist): return True
    roman={v:i for i,v in enumerate(('I','II','III','IV','V','VI','VII','VIII','IX','X'),1)}
    def movement(s):
        match=re.fullmatch(r'(.+?)[,\s]+(?:pt\.?|part)\s+([IVXLCDM]+|[0-9]+)\s*[:–—-]\s*(.+)',str(s or '').strip(),re.I)
        if not match or not album or album_key(match[1])!=album_key(album): return None
        number=int(match[2]) if match[2].isascii() and match[2].isdigit() and len(match[2])<=3 else roman.get(match[2].upper())
        return (number,match[3]) if number else None
    x,y=movement(a),movement(b)
    return bool(x and y and x[0]==y[0] and compatible_title(x[1],y[1],artist))


def alternate_edition_cover_positions(entries, release):
    """All source titles must align uniquely in catalog order.

    At most two additional catalog tracks; never changes numbering or verifies
    an audio recording. Only usable as explicitly labelled related artwork.
    """
    tracks=release_tracks(release)
    n=len(entries)
    if n<5 or not 1<=len(tracks)-n<=2 or len(release.get('media',[]))!=1 or duplicate_positions(entries):
        return set()
    artist=credit(release); album=release.get('title','')
    if not artist or not album: return set()
    tracks=sorted(tracks,key=lambda t:int(t['number']))
    if [t['number'] for t in tracks]!=[str(i+1) for i in range(len(tracks))]: return set()
    source=[contextual_title(e.get('title') or e.get('track'),artist,album)[0] for e in entries]
    candidates=[]
    for title in source:
        hits=[j for j,t in enumerate(tracks) if cover_title_compatible(title,t['title'],artist,album)]
        if len(hits)!=1: return set()
        candidates.append(hits[0])
    if candidates!=sorted(set(candidates)): return set()
    return set(range(n))


RELATED_COVER_DESC='Related album edition - exact artwork not verified'


def album_credit_compatible(entry, release):
    """Explicit album credits, not track performers, identify the album artist."""
    artist=norm(credit(release)); music=entry.get('_source_music') or {}
    if not isinstance(music,dict): music={}
    for value in (entry.get('album_artist'), music.get('album_artist')):
        if value and norm(value)!=artist: return False
    for values in (entry.get('album_artists'),music.get('album_artists')):
        if values and {norm(v) for v in values}!={artist}: return False
    return True


def catalog_album_credit_conflict(entries, release):
    return any(not album_credit_compatible(e,release) for e in entries)


def cover_credit_compatible(entry, track, release, *, group=False):
    """Explicit album credits veto conflicts. Track credits may name guests
    if the catalog itself names them; absent credits are not contradictions."""
    artist=norm(credit(release)); music=entry.get('_source_music') or {}
    if not isinstance(music,dict): music={}
    if not album_credit_compatible(entry,release): return False
    if music.get('album') and album_key(music['album'])!=album_key(release.get('title')):
        source_album=music['album']; catalog_album=release.get('title','')
        same_family=group and release.get('_playlist_group') and album_key(edition_base(source_album))==album_key(edition_base(catalog_album))
        film=soundtrack_core(catalog_album) if group and release.get('_soundtrack_group') else ''
        same_film=film and norm(soundtrack_core(source_album) or source_album)==norm(film)
        if release.get('_postpilot_group'):
            core=soundtrack_core(catalog_album)
            same_film=same_film or bool(core and norm(soundtrack_core(source_album) or source_album)==norm(core))
            same_family=same_family or album_key(edition_base(source_album))==album_key(edition_base(catalog_album))
        if not (same_family or same_film): return False
    allowed={artist,norm(track.get('artist'))}-{''}
    for value in (entry.get('artist'),music.get('artist')):
        if value and norm(value) not in allowed:
            core=soundtrack_core(release.get('title','')) if release.get('_postpilot_group') else ''
            if not (core and norm(soundtrack_core(value))==norm(core)): return False
    return True


def cover_positions(entries, release, *, require_full=False):
    """Pure cover eligibility policy: no I/O, no recording verification."""
    if not release or release.get('_edition_unconfirmed') or release.get('_catalog_incomplete') or duplicate_positions(entries): return set(),False
    tracks=release_tracks(release); n=len(tracks); count=len(entries)
    media=release.get('media',[])
    if n<3 or not complete_catalog(release,n): return set(),False
    try:
        discs=sorted(int(m.get('position',1)) for m in media)
        if discs!=list(range(1,len(media)+1)): return set(),False
        tracks=sorted(tracks,key=lambda t:(int(t['disc']),int(t['number'])))
    except (ValueError,TypeError): return set(),False
    # Cross-disc related edition alignment is deliberately not inferred.
    if n>count:
        positions=alternate_edition_cover_positions(entries,release) if not require_full and len(media)==1 else set()
        if positions:
            artist=credit(release); album=release.get('title','')
            for i in positions:
                title=contextual_title(entries[i].get('title') or entries[i].get('track'),artist,album)[0]
                hits=[t for t in tracks if cover_title_compatible(title,t['title'],artist,album)]
                if len(hits)!=1 or not cover_credit_compatible(entries[i],hits[0],release): return set(),False
        return positions,bool(positions)
    artist=credit(release); album=release.get('title','')
    ordered={i for i,(entry,track) in enumerate(zip(entries,tracks))
             if cover_title_compatible(contextual_title(entry.get('title') or entry.get('track'),artist,album)[0],track['title'],artist,album)
             and cover_credit_compatible(entry,track,release)}
    if len(ordered)<3 or len(ordered)*5<4*max(n,count): return set(),False
    if require_full and not n==count==len(ordered): return set(),False
    return ordered,False


def primary_cover_positions(entries, release, mapping, file_positions):
    """Apply the same credit veto to the legacy cover path. Group releases
    retain their separate grouping policies but share the explicit credit veto."""
    if not release: return set(),False
    if release.get('_catalog_first_group'):
        plan=catalog_first_plan(entries,release)
        return (plan['positions'],False) if plan else (set(),False)
    if release.get('_postpilot_group'):
        positions,_,_,ok=postpilot_group_evidence(entries,release,mapping)
        return (positions|set(mapping),bool(release.get('_catalog_incomplete') or release.get('_postpilot_subset'))) if ok else (set(),False)
    positions,related=cover_positions(entries,release)
    positions.update(mapping)
    group=release.get('_soundtrack_group') or release.get('_playlist_group')
    n=len(release_tracks(release))
    if group or ((release.get('_cover_only') or release.get('_album_identity_only')) and len(entries)==n) or (n and len(mapping)==n and len(mapping)/len(entries)>=.8):
        positions.update(file_positions)
    tracks=release_tracks(release); artist=credit(release); album=release.get('title','')
    def compatible(i):
        track=mapping.get(i)
        if track is None:
            title=contextual_title(entries[i].get('title') or entries[i].get('track'),artist,album)[0]
            hits=[t for t in tracks if cover_title_compatible(title,t['title'],artist,album)]
            track=hits[0] if len(hits)==1 else {'artist':artist}
        return cover_credit_compatible(entries[i],track,release,group=bool(group))
    positions={i for i in positions if compatible(i)}
    return positions,related


def catalog_cover_fallback(cache, artist, album, entries, *, require_full=False, edition_info=None):
    """Independent artwork lookup by artist discography, not audio verification.

    Require exact artist/edition, a complete catalog and a unique ordered title
    alignment. Only matching playlist positions are eligible for the artwork.
    Bounded to two storefronts; never request audio or use authentication.
    """
    if not artist or not album or len(entries)<3 or duplicate_positions(entries):
        return None, set()
    if re.search(r'\b(?:playlist|compilation|various artists|mix|shuffle)\b', album, re.I):
        return None, set()
    def api(endpoint, **params):
        return json.loads(fetch('https://itunes.apple.com/'+endpoint+'?'+urlencode(params))).get('results',[])
    def valid_artwork(url):
        u=urlparse(url or '')
        return u.scheme=='https' and bool(u.hostname) and (u.hostname.endswith('.mzstatic.com') or u.hostname.endswith('.itunes.apple.com'))
    print('Separate Cover-Suche:',artist,'–',album)
    related=[]; related_ambiguous=False
    for country in ('DE','US'):
        try:
            def filter_albums(rows):
                return {a['collectionId']:a for a in rows if type(a.get('collectionId')) is int
                        and norm(a.get('artistName'))==norm(artist)
                        and album_key(a.get('collectionName'))==album_key(album)
                        and valid_artwork(a.get('artworkUrl100') or a.get('artworkUrl60'))}
            albums=filter_albums(api('search',term=artist+' '+album,media='music',entity='album',country=country,limit=30))
            # Artist IDs are discovery hints, not identity verdicts. If the
            # direct search supplies candidates, do not repeat it by discography.
            if not albums:
                artists=api('search',term=artist,media='music',entity='musicArtist',attribute='artistTerm',country=country,limit=20)
                ids={a.get('artistId') for a in artists if norm(a.get('artistName'))==norm(artist) and type(a.get('artistId')) is int}
                print('  Cover-Kuenstlersuche',country,':',len(ids),'Namens-IDs')
                if not 1<=len(ids)<=4: continue
                for aid in sorted(ids):
                    rows=api('lookup',id=aid,entity='album',country=country,limit=200)
                    albums.update(filter_albums([a for a in rows if a.get('artistId')==aid]))
            # Refuse ambiguous results rather than silently truncating candidates.
            print('  Cover-Albumsuche',country,':',len(albums),'passende Alben')
            if not albums or len(albums)>3: continue
            eligible=[]; related_here=[]
            for cid,a in albums.items():
                rows=api('lookup',id=cid,entity='song',country=country,limit=200)
                media={}
                for t in rows:
                    if t.get('wrapperType')!='track' or t.get('kind')!='song' or t.get('collectionId')!=cid: continue
                    media.setdefault(t.get('discNumber',1),[]).append({'title':t.get('trackName',''),'position':t.get('trackNumber',0),'length':t.get('trackTimeMillis'),'artist-credit':[{'name':t.get('artistName') or artist}]})
                r={'id':'itunes-'+str(cid),'title':a['collectionName'],'artist-credit':[{'name':a['artistName']}], 'media':[{'position':d,'tracks':ts,'track-count':len(ts)} for d,ts in sorted(media.items())], '_source':'itunes','_genres':normalize_genres(a.get('primaryGenreName')),'_artwork':a.get('artworkUrl100') or a.get('artworkUrl60')}
                n=len(release_tracks(r))
                if n<3 or not complete_catalog(r,a.get('trackCount')):
                    print('  Cover-Kandidat verworfen: unvollstaendige Katalog-Trackliste.',n,'/',a.get('trackCount')); continue
                positions,is_related=cover_positions(entries,r,require_full=require_full)
                print('  Cover-Kandidat:',r['title'],f'{len(positions)}/{len(entries)} geeignete Titel; Katalog {n} Titel')
                if positions:
                    (related_here if is_related else eligible).append((r,positions))
            print('  Cover-Tracklisten',country,':',len(eligible),'geeignete Kandidaten')
            if len(eligible)>1 or len(related_here)>1: related_ambiguous=True
            if len(related_here)==1: related.extend(related_here)
            if len(eligible)!=1: continue
            r,ordered=eligible[0]
            cover=cover_cache(cache,r)
            if cover:
                print('Cover separat bestaetigt (Kuenstlerdiskografie):',credit(r),'–',r['title'],f'{len(ordered)}/{len(entries)} Titel in Reihenfolge; keine Trackverifizierung.')
                return cover,ordered
        except Exception as exc:
            print('Separate Cover-Suche nicht verfuegbar:',exc)
    # Never choose between different related releases on a guess. Different
    # storefront IDs may refer to the same track sequence and artwork URL.
    def signature(r):
        return (tuple(norm(t['title']) for t in sorted(release_tracks(r),key=lambda t:int(t['number']))),r['_artwork'])
    if related and not related_ambiguous and len({signature(r) for r,_ in related})==1:
        r,positions=related[0]
        cover=cover_cache(cache,r)
        if cover:
            if edition_info is not None: edition_info['related']=True
            print('Cover einer verwandten Albumedition:',credit(r),'–',r['title'],f'{len(positions)} Titel in Folge; exaktes Editionscover nicht bestaetigt.')
            return cover,positions
    elif related:
        print('Cover verwandter Editionen mehrdeutig; kein Bild uebernommen.')
    return None,set()


def has_front_cover(path, fmt):
    try:
        if fmt=='flac':
            from mutagen.flac import FLAC
            return any(p.type==3 for p in FLAC(path).pictures)
        from mutagen import File
        from mutagen.id3 import APIC
        f=File(path,easy=False)
        return bool(f.tags and any(isinstance(v,APIC) and v.type==3 for v in f.tags.values()))
    except Exception: return False


def needs_catalog_cover(path, fmt):
    """Existing importer previews are eligible for a real cover upgrade."""
    try:
        if fmt=='flac':
            from mutagen.flac import FLAC
            pictures=[p for p in FLAC(path).pictures if p.type==3]
        else:
            from mutagen import File
            from mutagen.id3 import APIC
            f=File(path,easy=False)
            pictures=[p for p in (f.tags or {}).values() if isinstance(p,APIC) and p.type==3]
        return not pictures or all(p.desc in {'Playlist preview - not official album cover',RELATED_COVER_DESC} for p in pictures)
    except Exception: return False


def preview_cover(cache, state):
    # Only square playlist artwork; never crop, stretch or call it official.
    candidates=state.get('thumbnails',[])
    best=None
    for u in candidates[:2]:
        parsed=urlparse(u)
        if parsed.scheme!='https' or parsed.hostname not in {'i.ytimg.com','img.youtube.com','i9.ytimg.com'}: continue
        key=hashlib.sha256(u.encode()).hexdigest()[:20]
        p=cache/('preview-'+key+'.cover')
        try:
            data=p.read_bytes() if p.exists() else fetch(u,2_000_000)
            result=square_cover(data)
            if not result:
                print('Playlist-Vorschaubild verworfen: nicht quadratisch oder unbekanntes Bildformat.')
                continue
            if not p.exists(): p.write_bytes(data)
            if best is None or image_info(data)[0]>image_info(best[0])[0]: best=result
        except Exception as exc: print('Playlist-Vorschaubild nicht verfuegbar:',exc)
    return best

def audio_payload_digest(path, fmt):
    """Hash native audio payload, excluding only documented tag containers.
    Unsupported layouts fail closed; never use decoded duration as a hash.
    """
    with path.open('rb') as f:
        size=os.fstat(f.fileno()).st_size
        spans=[]
        if fmt=='flac':
            if f.read(4)!=b'fLaC': raise ValueError('Kein natives FLAC')
            first=True
            while True:
                h=f.read(4)
                if len(h)!=4: raise ValueError('FLAC-Metadaten unvollstaendig')
                n=int.from_bytes(h[1:],'big')
                if first and (h[0]&127!=0 or n!=34): raise ValueError('FLAC STREAMINFO fehlt')
                if first: spans.append((f.tell(),n))
                first=False
                if f.tell()+n>=size: raise ValueError('FLAC-Audioframes fehlen')
                f.seek(n,1)
                if h[0]&128: break
            spans.append((f.tell(),size-f.tell()))
        elif fmt=='wav':
            h=f.read(12)
            if len(h)!=12 or h[:4]!=b'RIFF' or h[8:]!=b'WAVE' or int.from_bytes(h[4:8],'little')+8!=size:
                raise ValueError('Nicht unterstuetztes WAV-Layout')
            data_count=fmt_count=0
            while f.tell()<size:
                h=f.read(8)
                if len(h)!=8: raise ValueError('WAV-Chunk unvollstaendig')
                n=int.from_bytes(h[4:],'little'); start=f.tell()
                if start+n+(n%2)>size: raise ValueError('WAV-Chunk ausserhalb Datei')
                if h[:4] in (b'fmt ',b'data'):
                    spans.append((start,n)); data_count+=h[:4]==b'data'; fmt_count+=h[:4]==b'fmt '
                f.seek(start+n+(n%2))
            if data_count!=1 or fmt_count!=1: raise ValueError('Mehrdeutige WAV-Audiodaten')
        elif fmt=='mp3':
            h=f.read(10); start=0; end=size
            if h[:3]==b'ID3':
                if len(h)!=10 or h[3] not in (2,3,4) or any(b&128 for b in h[6:10]) or h[5]&16:
                    raise ValueError('Nicht unterstuetztes ID3-Layout')
                start=10+sum(b<<(7*(3-i)) for i,b in enumerate(h[6:10]))
            if size>=128:
                f.seek(size-128)
                if f.read(3)==b'TAG': end-=128
            spans=[(start,end-start)]
        else: raise ValueError('Unbekanntes Audioformat')
        digest=hashlib.sha256()
        for start,n in spans:
            if n<=0 or start+n>size: raise ValueError('Keine gueltigen Audiodaten')
            digest.update(n.to_bytes(8,'big')); f.seek(start)
            while n:
                chunk=f.read(min(n,1024*1024))
                if not chunk: raise ValueError('Audio unvollstaendig')
                digest.update(chunk); n-=len(chunk)
        return digest.hexdigest()


def tag_atomic(path, tags, cover, fmt, cover_desc="Front Cover"):
    # Same-volume hidden work directory: exactly one audio copy, no second
    # transfer from the app sandbox into VLC. A stale lock fails closed.
    path=Path(path)
    if path.is_symlink() or not path.is_file() or path.suffix.lower()!='.'+fmt:
        raise ValueError('Ungueltige Tag-Zieldatei')
    if path.parent.resolve()!=path.parent.absolute(): raise ValueError('Tag-Zielpfad enthaelt Symlink')
    cache=Path(__file__).resolve().parent/'.vlc-import-cache'
    if cache.is_symlink(): raise ValueError('Cache-Symlink nicht erlaubt')
    cache.mkdir(parents=True,exist_ok=True)
    lock=cache/'tag-write-lock'; lock.mkdir()
    work=path.parent/'.vlc-tag-work'; owned=False; tmp=work/('audio.'+fmt)
    try:
        before=path.stat(); stamp=lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        if before.st_nlink!=1: raise ValueError('Tag-Ziel hat mehrere Hardlinks')
        if shutil.disk_usage(path.parent).free<before.st_size+32*1024*1024:
            raise OSError('Nicht genug Speicher fuer eine sichere Arbeitskopie')
        digest=audio_payload_digest(path,fmt)
        work.mkdir(mode=0o700); owned=True
        with path.open('rb') as a,tmp.open('xb') as b:
            shutil.copyfileobj(a,b,1024*1024); b.flush(); os.fsync(b.fileno())
        if tmp.stat().st_size!=before.st_size: raise OSError('Kopiergroesse falsch')
        tag_file(tmp,tags,cover,cover_desc)
        if not valid_audio(tmp,fmt) or audio_payload_digest(tmp,fmt)!=digest:
            raise ValueError('Audio-Pruefsumme nach Tagging abweichend')
        with tmp.open('r+b') as f: os.fsync(f.fileno())
        if path.is_symlink() or stamp(path.stat())!=stamp(before):
            raise ValueError('Original waehrend Tagging geaendert')
        os.replace(tmp,path)
    finally:
        try:
            if owned:
                if tmp.exists(): tmp.unlink()
                work.rmdir()
        finally: lock.rmdir()


def diagnostic_order(pending):
    return [i for i in pending if i != 0] + [i for i in pending if i == 0]


def album_metadata_positions(entries, release, mapping):
    positions=set(mapping)
    if not release or any(release.get(k) for k in ('_cover_only','_edition_unconfirmed')): return set()
    if release.get('_playlist_group'): return positions
    if release.get('_catalog_incomplete') and not album_genre_plan(release,entries,mapping): return set()
    if release.get('_catalog_first_group'):
        plan=catalog_first_plan(entries,release)
        return plan['positions'] if plan else set()
    if release.get('_postpilot_group'):
        positions.update(postpilot_group_evidence(entries,release,mapping)[0])
    # Album-level genre is not recording-level verification. Extend only to
    # a complete, uniquely ordered, credit-compatible exact-edition sequence.
    if release.get('_album_identity_only') and not release.get('_postpilot_group'):
        n=len(entries)
        ordered,related=cover_positions(entries,release,require_full=True)
        if (n>=5 and len(mapping)*5>=3*n and ordered==set(range(n)) and not related
                and len(release.get('media',[]))==1
                and all(t['disc']=='1' and t['number']==str(i+1) for i,t in mapping.items())
                and (partial_album_identity(entries,release,mapping) or complete_contextual_album_identity(entries,release,mapping))):
            positions.update(ordered)
    return positions


def album_sort_layout(entries, release, mapping):
    """Complete ordered catalog layout, independently of recording status.

    Never infer a disc from one matched song, an artwork-only catalog, an
    unconfirmed edition or a group containing non-catalog extras.
    """
    if not release or any(release.get(k) for k in ('_cover_only','_edition_unconfirmed','_catalog_incomplete','_catalog_edition_ambiguous','_playlist_group','_soundtrack_group')): return {}
    n=len(entries)
    if not n or duplicate_positions(entries) or any(not e or not e.get('id') for e in entries) or not complete_catalog(release,n): return {}
    try:
        tracks=sorted(release_tracks(release),key=lambda t:(int(t['disc']),int(t['number'])))
        discs={}
        for t in tracks: discs.setdefault(int(t['disc']),[]).append((int(t['number']),int(t['total'])))
        if sorted(discs)!=list(range(1,len(discs)+1)): return {}
        if any(rows!=[(i,len(rows)) for i in range(1,len(rows)+1)] for rows in discs.values()): return {}
        if any(i<0 or i>=n or t!=tracks[i] for i,t in mapping.items()): return {}
        if release.get('_catalog_first_group'):
            plan=catalog_first_plan(entries,release)
            if not plan or plan.get('extras') or plan['positions']!=set(range(n)) or plan['mapping']!=mapping: return {}
            if any(tuple(plan['display'][i][k] for k in ('disc','number','total'))!=tuple(t[k] for k in ('disc','number','total')) for i,t in enumerate(tracks)): return {}
        elif set(mapping)!=set(range(n)):
            if album_metadata_positions(entries,release,mapping)!=set(range(n)): return {}
            if len(discs)>1 and not display_disc_plan(entries,release,mapping): return {}
        return {i:{'discnumber':t['disc'],'tracknumber':t['number'],'tracktotal':t['total']} for i,t in enumerate(tracks)}
    except (ValueError,TypeError,KeyError,IndexError): return {}


def album_sort_missing(layout, rows, release):
    """Plan missing disc fields only, after validating *every* local slot.
    No overwrites of an explicit disc, track, title, genre or recording verdict.
    """
    if not layout or set(rows)!=set(layout): return {}
    proposed={}
    for i,expected in layout.items():
        row=rows[i]
        if not row.get('trusted'): return {}
        tags=row['tags']
        if len(tags.get('albumartist',[]))!=1 or norm(tags['albumartist'][0])!=norm(credit(release)): return {}
        if len(tags.get('album',[]))!=1 or album_key(tags['album'][0])!=album_key(release.get('title')): return {}
        if tags.get('tracknumber')!=[expected['tracknumber']]: return {}
        if tags.get('tracktotal') and tags['tracktotal']!=[expected['tracktotal']]: return {}
        disc=tags.get('discnumber',[])
        if disc and disc!=[expected['discnumber']]: return {}
        if not disc: proposed[i]=expected['discnumber']
    return proposed


def album_genre_positions(entries,release,mapping):
    if not release or not album_genre_plan(release,entries,mapping): return set(mapping)
    return album_metadata_positions(entries,release,mapping)


def run(fmt,url,metadata_only=False,album_artist=None,album_title=None,cookiefile=None,*,preserve_verified=False):
    global _cover_failed_urls
    prior=_cover_failed_urls
    _cover_failed_urls=set()
    try:
        return _run(fmt,url,metadata_only,album_artist,album_title,cookiefile,preserve_verified=preserve_verified)
    finally: _cover_failed_urls=prior


class PlaylistChanged(ValueError):
    pass


def guard_playlist_snapshot(previous, current):
    # Ordered IDs, including unavailable slots and duplicates, are evidence.
    if previous and [e.get('id') for e in previous]!=[e.get('id') for e in current]:
        raise PlaylistChanged('Playlist-Reihenfolge oder IDs geaendert; bisheriger Cache erhalten. Manuelle Pruefung erforderlich.')


def _run(fmt,url,metadata_only=False,album_artist=None,album_title=None,cookiefile=None,*,preserve_verified=False):
    if (album_artist is not None or album_title is not None) and (not metadata_only or not album_artist or not album_artist.strip() or (album_title is not None and not album_title.strip())):
        raise ValueError('Manuelle Albumzuordnung nur mit --metadata-only und --album-artist; Albumname optional.')
    from yt_dlp import YoutubeDL
    url,pid=canonical_url(url)
    root=Path.cwd().resolve()
    if root==Path.home().resolve() or root==Path(__file__).resolve().parent:
        raise ValueError('Bitte zuerst jump VLC ausfuehren.')
    if cookiefile is not None:
        cookiefile=Path(cookiefile).expanduser().resolve()
        if cookiefile == root or root in cookiefile.parents:
            raise ValueError('Cookie-Datei muss ausserhalb des VLC-Ordners liegen.')
        if not cookiefile.is_file(): raise ValueError('Cookie-Datei nicht gefunden.')
        with cookiefile.open('rb') as f:
            if f.readline(256).strip() not in (b'# Netscape HTTP Cookie File',b'# HTTP Cookie File'):
                raise ValueError('Cookie-Datei muss im Netscape-Format vorliegen.')
    cache=Path(__file__).resolve().parent/'.vlc-import-cache'/pid/fmt
    cache.mkdir(parents=True,exist_ok=True)
    statepath=cache/'state.json'; state=load_json(statepath)
    state.setdefault('tracks',{})
    if preserve_verified and (not metadata_only or not state.get('entries')):
        raise ValueError('Bibliothekswartung benoetigt vorhandene lokale Playlist-Daten.')
    if album_artist is not None and not state.get('entries'):
        raise ValueError('Manuelle Albumzuordnung benoetigt eine bereits lokal gespeicherte Playlist.')
    if state.get('root') and state['root']!=str(root):
        raise ValueError('VLC-Pfad hat sich geaendert. Bitte Zielordner bzw. Bookmark pruefen.')
    state['root']=str(root)
    print('VLC Album Importer',VERSION,'\nZielordner:',root,flush=True)
    try:
        if metadata_only and state.get('entries'): raise RuntimeError('Metadatenmodus: lokale Playlist verwenden')
        playlist_opts={'extract_flat':'in_playlist','skip_download':True,'ignoreerrors':False,'socket_timeout':8,'retries':0,'extractor_retries':0,'quiet':True,'noprogress':True,'logger':CompactLogger()}
        if cookiefile is not None: playlist_opts['cookiefile']=str(cookiefile)
        with YoutubeDL(playlist_opts) as y:
            info=y.extract_info(url,download=False)
        raw_entries=info.get('entries') or []
        entries=[{k:e.get(k) for k in ('id','title','track','artist','duration','uploader','channel') if e.get(k) is not None} if isinstance(e,dict) else {} for e in raw_entries]
        if not entries: raise ValueError('Keine Playlist-Eintraege gefunden')
        guard_playlist_snapshot(state.get('entries',[]),entries)
        previous={e.get('id'):e.get('_source_music') for e in state.get('entries',[]) if e.get('id') and e.get('_source_music')}
        for e,raw in zip(entries,raw_entries):
            if e.get('id') in previous: e['_source_music']=previous[e['id']]
            remember_source_music(e,raw)
        title=info.get('title') or 'Playlist'
        thumbs=[x.get('url') for x in (info.get('thumbnails') or []) if isinstance(x,dict) and isinstance(x.get('url'),str)]
        if isinstance(info.get('thumbnail'),str): thumbs.append(info['thumbnail'])
        state.update(title=title,entries=entries,thumbnails=list(dict.fromkeys(reversed(thumbs))))
    except PlaylistChanged:
        raise
    except Exception as exc:
        if not state.get('entries'): raise
        print('Playlist nicht abrufbar; verwende letzten gespeicherten Stand:',exc)
        entries=state['entries']; title=state['title']
    # Treat invalid IDs as missing; never use arbitrary URLs from playlist metadata.
    entries=[e if re.fullmatch(r'[A-Za-z0-9_-]{11}',str(e.get('id',''))) else {} for e in entries]
    folder=find_folder(root,title,pid,state); folder.mkdir(exist_ok=True)
    state['folder']=folder.name; save_json(statepath,state)
    print(f'Playlist: {title} ({len(entries)} Eintraege)')
    preferred=state.get('preferred','auto'); files={}; failures=[]; pending=[]
    health={'hosts':{},'ipv6_until':0}
    for i,e in enumerate(entries):
        if not e: failures.append(f'{i+1}: Eintrag nicht verfuegbar'); continue
        key=file_key(i,e); record=state['tracks'].setdefault(key,{})
        p=existing(folder,fmt,i,e,state,entries)
        if p:
            files[i]=p; record.update(file=p.name,download='ok'); print(f'[{i+1}/{len(entries)}] Lokal: {p.name}')
        else:
            record['download']='missing'; pending.append(i)
            if not metadata_only: record['errors']=[]
    save_json(statepath,state)
    # First pass: one attempt per track. Second pass: alternate route(s), bounded.
    deferred=[]; stop=False
    def attempt(i, plan):
        nonlocal preferred,stop
        e=entries[i]; record=state['tracks'][file_key(i,e)]
        print(f'[{i+1}/{len(entries)}] {e.get("title",e["id"])}',flush=True)
        try:
            p,route,errors=download_one(folder,cache/'staging',fmt,i,e,preferred,YoutubeDL,attempt_profiles=plan,health=health,**({'cookiefile':cookiefile} if cookiefile is not None else {}))
            record.setdefault('errors',[]).extend(errors)
            if any(stops_audio_batch(err) for err in errors):
                stop=True
            elif not p and any(is_age_restriction(err) for err in errors):
                print('  Altersbeschraenkung: Titel uebersprungen; weitere Titel werden versucht.')
            if p:
                # A replacement audio file must receive new tags, not inherit a prior review lock.
                for stale in ('rc6_review_update','tag_signature','tag_status','stamp'):
                    record.pop(stale,None)
                preferred=route; state['preferred']=route; files[i]=p; record.update(file=p.name,download='ok'); print('  Lokal:',p.name)
            else: record['download']='missing'
            return p
        except Exception as exc:
            record.setdefault('errors',[]).append('Lokal: '+str(exc)); record['download']='missing'; print('Lokaler Fehler:',exc); stop=True
            return None
        finally: save_json(statepath,state)
    if not metadata_only:
        print('Durchlauf 1: ein Versuch je fehlendem Titel.')
        order=pending
        for i in order:
            if stop: break
            first=next(p for p in profiles(preferred) if p[0] in ('auto','ipv4'))
            if not attempt(i,[first]): deferred.append((i,first[0]))
        if deferred and not stop:
            print('Durchlauf 2: alternative Verbindung fuer offene Titel.')
            for i,first in deferred:
                if stop: break
                record=state['tracks'][file_key(i,entries[i])]
                if any(is_terminal_error(x) for x in record.get('errors',[])):
                    print(f'[{i+1}/{len(entries)}] Wiederholung ausgelassen: endgueltiger Zugriffs-/Dateifehler.')
                    continue
                alternate='ipv4' if first=='auto' else 'auto'
                plan=[(p[0]+'-retry',p[1],p[2]) for p in profiles(alternate) if p[0]==alternate]
                # IPv6 failed repeatedly on the observed mobile network; do not force it by default.
                if not attempt(i,plan) and not stop and any(network_failure(x) for x in record.get('errors',[])) and not any(is_terminal_error(x) for x in record.get('errors',[])):
                    print('  Zusatzversuch: alternatives AAC-Audioformat.')
                    attempt(i,[(alternate+'-aac-retry',plan[0][1],'bestaudio[ext=m4a]')])
    for i in pending:
        if i not in files: failures.append(f'{i+1}: {entries[i].get("title",entries[i]["id"])}')
    # Metadata failures never prevent the download phase or erase existing good tags.
    release=None; mapping={}
    manual_group=album_artist is not None
    soundtrack=None if manual_group else soundtrack_context(title,entries)
    source_context=None if soundtrack else source_album_context(title,entries)
    if manual_group:
        manual_album=album_title.strip() if album_title else (source_context[1] if source_context else clean_title(title))
        manual_artist=album_artist.strip()
        source_context=(manual_artist,manual_album,[dict(e,title=display_source_title(e.get('title'),manual_artist,manual_album)) for e in entries])
        state['manual_album']={'artist':manual_artist,'album':manual_album}
        print('Manuelle Albumzuordnung: keine Katalogverifizierung.')
    elif not soundtrack and state.get('manual_album'):
        saved=state['manual_album']; a=saved.get('artist'); b=saved.get('album')
        if a and b: source_context=(a,b,[dict(e,title=display_source_title(e.get('title'),a,b)) for e in entries])
    # Keep a previously catalog-confirmed reversed heading bound to the exact
    # playlist snapshot. A transient catalog outage must not undo the tags.
    heading_snapshot={'title':title,'entries':[[e.get('id'),e.get('title')] for e in entries]}
    orientation=state.get('heading_orientation')
    if not manual_group and not soundtrack and not source_context and isinstance(orientation,dict) and orientation.get('snapshot')==heading_snapshot:
        a,b=album_guess(title)
        if a and b and orientation.get('artist')==b and orientation.get('album')==a:
            source_context=(b,a,[dict(e,title=display_source_title(e.get('title'),b,a)) for e in entries])
            print('Bestaetigte Playlist-Reihenfolge aus Cache erhalten.')
    if source_context: print('Album-Quellhinweis:',source_context[0],'–',source_context[1])
    meta_entries=entries
    if soundtrack:
        composer,film,meta_entries=soundtrack
        print('Soundtrack-Quellhinweis:',composer,'–',film)
        release,mapping=soundtrack_release(composer,film,meta_entries)
    cached=state.get('release')
    if cached and not release and not manual_group and not catalog_album_credit_conflict(entries,cached):
        m=matches(meta_entries,cached); n=len(release_tracks(cached))
        if cached.get('_postpilot_group'):
            m=postpilot_strict_mapping(meta_entries,cached)
        plan=catalog_first_plan(meta_entries,cached) if cached.get('_catalog_first_group') else None
        if plan and not soundtrack:
            release,mapping=cached,plan['mapping']
        elif cached.get('_catalog_first_group'):
            pass
        elif soundtrack and cached.get('_soundtrack_group') and norm(credit(cached))==norm(composer) and norm(soundtrack_core(cached.get('title')))==norm(film) and len(m)>=max(5,(len(entries)+1)//2):
            release,mapping=cached,m
            print('Soundtrack: gespeicherte Albumidentitaet erhalten.')
        elif source_context and cached.get('_playlist_group') and norm(credit(cached))==norm(source_context[0]) and family_group_evidence(entries,source_context[2],cached):
            release,mapping=cached,m
            print('Albumfamilie: gespeicherte Albumidentitaet erhalten.')
        elif cached.get('_postpilot_group') and postpilot_group_evidence(meta_entries,cached,m)[3]:
            release,mapping=cached,m
            print('Erweiterte Albumidentitaet aus Cache erhalten.')
        elif n and len(m)==n and n/len(entries)>=.8: release,mapping=cached,m
        elif cached.get('_album_identity_only') and (complete_contextual_album_identity(meta_entries,cached,m) or partial_album_identity(meta_entries,cached,m) or
                (source_context and norm(source_context[0])==norm(credit(cached)) and album_key(source_context[1])==album_key(cached.get('title'))
                 and not cached.get('_catalog_incomplete') and len(cached.get('media',[]))==1 and complete_catalog(cached,len(entries))
                 and len(ordered_title_evidence(entries,cached))==len(entries))):
            release,mapping=cached,m
    lookup_title=(composer+' – '+film+' (Original Motion Picture Soundtrack)') if soundtrack else (source_context[0]+' – '+source_context[1] if source_context else search_title(title,entries))
    if not manual_group and not soundtrack and (not release or release.get('_album_identity_only')):
        r,m=apple_release(lookup_title,entries)
        if r and (not release or (norm(credit(r))==norm(credit(release))
                and album_key(r['title'])==album_key(release['title']) and set(mapping)<=set(m))):
            release,mapping=r,m
        if not release:
            release,mapping=exact_song_album_release(lookup_title,entries)
        if not release:
            release,mapping=sparse_catalog_release(lookup_title,entries)
            if not release: release,mapping=discover_album(entries,lookup_title)
        if not release and musicbrainz_enabled():
            release,mapping=select_release(lookup_title,entries)
    if not manual_group and not soundtrack and (not release or release.get('_cover_only')):
        release,mapping=rc7_catalog_recovery(title,entries,release,mapping)
    channel_provisional=[]
    if not manual_group and not soundtrack and not release and not source_context:
        release,mapping=channel_catalog_recovery(pid,title,entries,provisional_out=channel_provisional)
        if release: lookup_title=credit(release)+' – '+release['title']
        elif norm(album_guess(title)[0]) in {'album','fullalbum'} and channel_catalog_hint(pid,title,entries):
            lookup_title=album_guess(title)[1]
    if not manual_group and not release and source_context:
        release,mapping=edition_group_release(source_context[0],source_context[1],entries,source_context[2])
    # Catalog failure must not discard independent artist evidence. This fallback
    # supplies display tags only; do not make further requests or fabricate a release.
    if not manual_group and not soundtrack and not release and not source_context:
        source_context=provisional_music_album_context(pid,title,entries)
        if not source_context and channel_provisional: source_context=channel_provisional[0]
        if source_context:
            print('Katalog nicht bestaetigt; vorlaeufige Quellzuordnung:',source_context[0],'–',source_context[1])
    # User playlist headings may be Album – Artist rather than Artist – Album.
    # Never reverse a confirmed identity or a consistent independent source group.
    reverse_heading=None
    if not manual_group and not soundtrack and not release and not source_context and len(entries)>=3 and not duplicate_positions(entries):
        first,second=album_guess(title)
        la,lb=album_guess(lookup_title)
        if first and second and norm(first)!=norm(second) and norm(first)==norm(la) and album_key(second)==album_key(lb):
            reverse_heading=(second,first)
            print('Alternative Playlist-Reihenfolge pruefen:',second,'–',first)
            for country in ('DE','US'):
                r,m=apple_release(second+' – '+first,entries,country=country)
                if (r and norm(credit(r))==norm(second) and album_key(r.get('title'))==album_key(first)
                        and not r.get('_catalog_incomplete') and len(r.get('media',[]))==1
                        and complete_catalog(r,len(entries)) and len(ordered_title_evidence(entries,r))==len(entries)):
                    release,mapping=r,m
                    lookup_title=second+' – '+first
                    state['heading_orientation']={'snapshot':heading_snapshot,'artist':second,'album':first}
                    save_json(statepath,state)
                    print('Alternative Playlist-Reihenfolge durch vollstaendige Trackliste bestaetigt.')
                    break
    if release and not soundtrack and not release.get('_playlist_group') and release.get('_source')=='itunes' and not release.get('_artwork'):
        refreshed, refreshed_mapping=apple_release(lookup_title,entries)
        if refreshed and refreshed.get('id')==release.get('id') and refreshed_mapping==mapping:
            release=refreshed
    genres=[]
    if release:
        genres=album_genre_plan(release,meta_entries,mapping)
        # Existing cached releases may predate genre support. Refresh only if
        # an actually mapped file is missing its genre.
        evidence_positions=album_metadata_positions(meta_entries,release,mapping)
        if not genres and not release.get('_catalog_edition_ambiguous') and any(not read_genres(p,fmt) for i,p in files.items() if i in evidence_positions):
            genres=release_genres(release,refresh=True)
        if musicbrainz_enabled() and genres and any(not read_genres(p,fmt) for i,p in files.items() if i in mapping):
            genres=enrich_album_genres(release,genres)
        if genres: release['_genres']=genres
        if files and evidence_positions==set(range(len(entries))):
            genres=choose_catalog_genres(release,genres,state,[read_genres(p,fmt) for p in files.values()],wikidata_enabled(),playlist_id=pid)
        state['release']=release; save_json(statepath,state)
    cover=cover_cache(cache,release)
    primary_positions,primary_related=primary_cover_positions(meta_entries,release,mapping,files) if release and cover else (set(),False)
    fallback_cover, fallback_positions = None, set()
    fallback_edition={}
    if not manual_group and not soundtrack and files and any((not cover or i not in primary_positions) and needs_catalog_cover(p,fmt) for i,p in files.items()) and not (release and (release.get('_edition_unconfirmed') or release.get('_playlist_group'))):
        if release:
            ca,cb=credit(release),release['title']
        elif source_context:
            ca,cb=source_context[:2]
        else:
            ca,cb=album_guess(lookup_title)
            ca=ca or catalog_artist_hint(lookup_title,entries)
        fallback_cover,fallback_positions=catalog_cover_fallback(cache,ca,cb,entries,edition_info=fallback_edition)
        if not fallback_cover and reverse_heading and not release:
            ra,rb=reverse_heading
            candidate,positions=catalog_cover_fallback(cache,ra,rb,entries,require_full=True)
            if candidate and positions==set(range(len(entries))):
                fallback_cover,fallback_positions=candidate,positions
                lookup_title=ra+' – '+rb
                source_context=(ra,rb,[dict(e,title=display_source_title(e.get('title'),ra,rb)) for e in entries])
                state['heading_orientation']={'snapshot':heading_snapshot,'artist':ra,'album':rb}
                save_json(statepath,state)
                print('Alternative Playlist-Reihenfolge durch vollstaendige Cover-Trackliste bestaetigt; Tags vorlaeufig.')
            elif candidate:
                print('Alternative Playlist-Reihenfolge nicht vollstaendig bestaetigt; keine Zuordnung.')
    preview=preview_cover(cache,state) if not manual_group and files and any((not cover or i not in primary_positions) and (not fallback_cover or i not in fallback_positions) and not has_front_cover(p,fmt) for i,p in files.items()) else None
    if preview: print('Nur quadratisches Playlist-Vorschaubild verfuegbar (kein bestaetigtes Albumcover).')
    tagged=0; tag_errors=[]; pending_meta=[]; extras=[]
    genre_positions=album_metadata_positions(meta_entries,release,mapping) if genres else set(mapping)
    display_order=display_disc_plan(meta_entries,release,mapping)
    catalog_plan=catalog_first_plan(meta_entries,release) if release and release.get('_catalog_first_group') else None
    playlist_disc='1'
    if catalog_plan and catalog_plan.get('extras') and fmt=='flac':
        # Respect an already reviewed source-order layout without disc tags.
        # Conflicting protected layouts require review, never a partial rewrite.
        from mutagen.flac import FLAC
        try:
            protected=set(); disc_values=set(); all_discs={}
            for i,p in files.items():
                rec=state['tracks'][file_key(i,entries[i])]; f=FLAC(p)
                d=tuple(f.get('discnumber',[])); all_discs[i]=d
                if reviewed_metadata_protected(p,fmt,rec) or manual_tags_changed(p,fmt,rec) or (preserve_verified and rec.get('tag_status')!='provisional' and confirmed_tags(p,fmt)):
                    protected.add(i); disc_values.add(d)
                    if f.get('tracknumber')!=[str(i+1)] or f.get('tracktotal')!=[str(len(entries))] or d not in ((),('1',)):
                        raise ValueError('Geschuetzte Playlist-Reihenfolge weicht ab')
            if len(disc_values)>1: raise ValueError('Geschuetzte Discnummern uneinheitlich')
            if disc_values=={()}:
                if any(d for i,d in all_discs.items() if i not in protected): raise ValueError('Vorhandene Discnummer erfordert Pruefung')
                playlist_disc=''
        except Exception as exc:
            playlist_disc=None; tag_errors.append('Playlist-Sortierung: '+str(exc))
    for i,p in files.items():
        e=meta_entries[i]; record=state['tracks'][file_key(i,entries[i])]
        catalog_display_title_assigned=False
        if playlist_disc is None:
            pending_meta.append(p.name); continue
        if not manual_group and reviewed_metadata_protected(p,fmt,record):
            if record.get('tag_status')=='provisional': pending_meta.append(p.name)
            print('  Gepruefte Bibliotheksmetadaten erhalten:',p.name); tagged+=1; continue
        if manual_tags_changed(p,fmt,record):
            print('  Manuell geaenderte Tags erhalten:',p.name); continue
        if preserve_verified and record.get('tag_status')!='provisional' and confirmed_tags(p,fmt):
            tags={}; status='preserved'
            if not release or not local_album_agrees(p,fmt,release):
                pending_meta.append(p.name)
                print('  Bestehende bestaetigte Tags unveraendert:',p.name)
                continue
        elif release and i in mapping:
            t=mapping[i]; tags={'title':t['title'],'artist':t['artist'],'albumartist':credit(release),'album':release['title'],'tracknumber':t['number'],'tracktotal':t['total'],'discnumber':t['disc'],'date':release.get('date',''),'vlc_import_status':'verified'}; status='verified'
        elif release and release.get('_postpilot_group') and record.get('tag_status')!='provisional' and confirmed_tags(p,fmt):
            tags={}; status='preserved'; pending_meta.append(p.name)
        elif release:
            extras.append(p.name)
            tags=album_provisional_tags(release,meta_entries,i,e); status='provisional'; pending_meta.append(p.name)
            if source_context and norm(credit(release))==norm(source_context[0]) and i not in duplicate_positions(entries):
                tags['title']=source_context[2][i]['title'] or tags['title']
            if release.get('_postpilot_group') and not release.get('_remaster_group') and i in genre_positions:
                hits=[t for t in release_tracks(release) if contextual_catalog_pair(e,t,release)[0]]
                if len(hits)==1 and not re.search(r'visuali[sz]er',str(e.get('title')),re.I):
                    t=hits[0]; tags.update(title=t['title'],artist=t['artist'],tracknumber=t['number'],tracktotal=t['total'],discnumber=t['disc'])
                    catalog_display_title_assigned=True
        elif record.get('tag_status')!='provisional' and confirmed_tags(p,fmt):
            print('  Vorhandene Album-Tags erhalten:',p.name); pending_meta.append(p.name)
            tags={}; status='preserved'
        else:
            tags=fresh_provisional_tags(lookup_title,meta_entries,i,e,soundtrack,source_context); status='provisional'; pending_meta.append(p.name)
        if catalog_plan and status=='provisional' and i in catalog_plan['display']:
            t=catalog_plan['display'][i]
            tags.update(title=t['title'],artist=t['artist'],albumartist=credit(release),album=release['title'],tracknumber=t['number'],tracktotal=t['total'],discnumber=t['disc'],date=release.get('date',''))
        if genres and i in genre_positions and (status!='preserved' or local_album_agrees(p,fmt,release)):
            old_genres=read_genres(p,fmt)
            if not old_genres:
                tags.update(genre_fields(genres))
            elif record.get('tag_signature',{}).get('tags',{}).get('genre')==old_genres:
                tags['genre']=old_genres
                # The secondary genre was already written by this importer.
                # Preserve the signature on byte-identical input; do not
                # rewrite existing audio merely to drop a signature field.
                prior=record.get('tag_signature',{}).get('tags',{})
                if record.get('stamp')==[p.stat().st_size,p.stat().st_mtime_ns] and prior.get('subgenre'):
                    tags['subgenre']=prior['subgenre']
        finalize_display_title(tags, status, entries, i, catalog_plan=catalog_plan,
                               catalog_display_title_assigned=catalog_display_title_assigned,
                               soundtrack=soundtrack, manual_group=manual_group)
        if status == 'provisional':
            provisional_disc(tags, release)
            if not catalog_plan and i in display_order: tags.update(display_order[i])
        # For a context-confirmed playlist with non-catalog extras, use a
        # single virtual display disc in source order. Catalog recording
        # evidence and original release disc layout remain unchanged.
        if catalog_plan and catalog_plan.get('extras') and status!='preserved':
            tags.update(tracknumber=str(i+1),tracktotal=str(len(entries)))
            if playlist_disc: tags['discnumber']=playlist_disc
            else: tags.pop('discnumber',None)
        if (soundtrack and (not release or release.get('_soundtrack_group'))) or (release and release.get('_playlist_group')):
            tags.update(tracknumber=str(i+1),tracktotal=str(len(entries)),discnumber='1')
        if release and len(release.get('media',[]))==1 and len(mapping)==len(release_tracks(release)) and len(mapping)<len(entries) and set(mapping)==set(range(len(mapping))) and all(t['number']==str(j+1) for j,t in mapping.items()):
            tags['tracktotal']=str(len(entries))
        try:
            # Skip if the identical tag payload was already applied to the same file.
            chosen=cover if i in primary_positions and (status!='preserved' or local_album_agrees(p,fmt,release)) else None
            if preserve_verified and chosen and not needs_catalog_cover(p,fmt): chosen=None
            desc=RELATED_COVER_DESC if chosen and primary_related else 'Front Cover'
            if not chosen and fallback_cover and i in fallback_positions and needs_catalog_cover(p,fmt) and (not preserve_verified or status!='preserved' or local_album_agrees(p,fmt,release)):
                chosen=fallback_cover
                if fallback_edition.get('related'): desc=RELATED_COVER_DESC
            if not chosen and preview and not has_front_cover(p,fmt) and (not preserve_verified or status!='preserved'):
                chosen=preview; desc='Playlist preview - not official album cover'
            if status=='preserved' and not tags.get('genre') and (not chosen or not needs_catalog_cover(p,fmt)):
                continue
            sig={'tags':tags,'cover':hashlib.sha256(chosen[0]).hexdigest() if chosen else None,'source':release.get('id') if release else None}
            if chosen: sig['cover_desc']=desc
            if status=='preserved': sig['tags']={**record.get('tag_signature',{}).get('tags',{}),**tags}
            stamp=[p.stat().st_size,p.stat().st_mtime_ns]
            if not chosen and has_front_cover(p,fmt) and record.get('stamp')==stamp:
                old_sig=record.get('tag_signature',{})
                sig['cover']=old_sig.get('cover')
                if 'cover_desc' in old_sig: sig['cover_desc']=old_sig['cover_desc']
            if record.get('tag_signature')!=sig or record.get('stamp')!=stamp:
                tag_atomic(p,tags,chosen,fmt,desc)
            record.update(tag_status=record.get('tag_status','preserved') if status=='preserved' else status,tag_signature=sig,stamp=[p.stat().st_size,p.stat().st_mtime_ns]); tagged+=1
            print('Tags OK:',p.name)
        except Exception as exc: tag_errors.append(f'{p.name}: {exc}')
        save_json(statepath,state)
    # Reconcile a complete coherent group after per-track updates. Reviewed
    # files may receive a missing display disc only; no other reviewed field
    # or existing explicit position is changed. An unresolved album is skipped.
    sort_reconciled=0
    if fmt=='flac' and not manual_group and not tag_errors and len(files)==len(entries):
        layout=album_sort_layout(meta_entries,release,mapping)
        if layout:
            from mutagen.flac import FLAC
            rows={}
            try:
                for i,p in files.items():
                    rec=state['tracks'][file_key(i,entries[i])]; st=p.stat(); stamp=[st.st_size,st.st_mtime_ns]
                    f=FLAC(p); rows[i]={'tags':{k.lower():list(v) for k,v in (f.tags or {}).items()},'trusted':rec.get('file')==p.name and rec.get('stamp')==stamp and bool(rec.get('tag_signature',{}).get('tags')) and not p.is_symlink()}
                corrections=album_sort_missing(layout,rows,release)
                for i,disc in corrections.items():
                    p=files[i]; rec=state['tracks'][file_key(i,entries[i])]
                    if rec.get('stamp')!=[p.stat().st_size,p.stat().st_mtime_ns]: raise ValueError('Sortierziel wurde geaendert')
                    tag_atomic(p,{'discnumber':disc},None,fmt)
                    rec['tag_signature']['tags']['discnumber']=disc
                    rec['stamp']=[p.stat().st_size,p.stat().st_mtime_ns]
                    if reviewed_metadata_protected(p,fmt,rec):
                        marker=rec['rc6_review_update']; marker['fields']=list(dict.fromkeys(marker['fields']+['discnumber']))
                    save_json(statepath,state); sort_reconciled+=1
                if sort_reconciled: print('Albumweite Disc-Sortierung ergaenzt:',sort_reconciled)
            except Exception as exc: tag_errors.append('Album-Sortierung: '+str(exc))
    print(f'\nAUDIO: {len(files)}/{len(entries)} lokal. Tags: {tagged}.')
    print('Album:',release['title'] if release else ('vorlaeufige Quellzuordnung: '+source_context[0]+' – '+source_context[1] if source_context else 'vorlaeufige Playlist-Gruppierung'))
    print('Cover:', ('Cover verwandter Edition verfuegbar; exaktes Editionscover ausstehend' if primary_related else 'offizielle Bildquelle verfuegbar') if cover else (('Cover verwandter Edition verfuegbar; exaktes Editionscover ausstehend' if fallback_edition.get('related') else 'separate offizielle Bildquelle verfuegbar; nur passende Titel') if fallback_cover else ('offizielles Cover ausstehend; quadratisches Playlist-Vorschaubild verfuegbar' if preview else 'offizielles Cover ausstehend')))
    print('Dateien mit eingebettetem Cover:',sum(has_front_cover(p,fmt) for p in files.values()),'/',len(files))
    for label,items in [('Fehlende Titel',failures),('Metadaten ausstehend',pending_meta),('Nicht einzeln verifiziert',extras),('Tag-Fehler',tag_errors)]:
        if items: print(label+':\n  '+'\n  '.join(items))
    album_complete=album_validation(entries,release,mapping,files)
    state['last_summary']={'version':VERSION,'audio_local':len(files),'playlist_count':len(entries),'catalog_verified':album_complete,'catalog_title_matches':len(mapping),'genre_source_values':genres,'files_with_genre':sum(bool(read_genres(p,fmt)) for p in files.values()),'missing':failures,'pending_metadata':pending_meta,'tag_errors':tag_errors,'sort_reconciled':sort_reconciled}
    save_json(statepath,state)
    summary=state['last_summary']
    missing_details=[]
    for i,e in enumerate(entries):
        if i in files: continue
        if not e: category='unavailable_entry'
        else:
            record=state['tracks'].get(file_key(i,e),{})
            categories=[audio_error_category(x) for x in record.get('errors',[])]
            category=next((x for x in reversed(categories) if x in {'age_restricted','access_restricted','service_blocked','local_file'}),categories[-1] if categories else ('batch_stopped' if stop else 'not_attempted'))
        missing_details.append({'position':i+1,'category':category})
        print('Audiofehler Titel',i+1,':',category)
    summary['missing_details']=missing_details
    summary['files_with_cover']=sum(has_front_cover(p,fmt) for p in files.values())
    summary['album_group_identified']=bool(release and not release.get('_cover_only') and not release.get('_edition_unconfirmed'))
    summary['audio_complete']=len(files)==len(entries) and not failures
    summary['metadata_complete']=bool(album_complete and len(files)==len(entries) and not tag_errors and not pending_meta and summary['files_with_cover']==len(files) and summary['files_with_genre']==len(files) and cover and not primary_related)
    summary['result']='PASS' if summary['metadata_complete'] and summary['audio_complete'] else 'PARTIAL'
    save_json(statepath,state)
    print('Genres:',summary['files_with_genre'],'/',len(files),'Dateien; Quellenwerte:',', '.join(genres) or '(offen)')
    print('Importstatus:',summary['result'],'(Audio und Metadaten getrennt; Exitcode bleibt kompatibel)')
    print('Ordner:',folder.name)
    if fmt=='wav': print('Hinweis: VLC-WAV-Tags/Cover sind nicht auf iOS verifiziert.')
    if failures or tag_errors: print('TEILERFOLG: Fehlerkategorien pruefen; vorhandene Dateien bleiben erhalten.'); return 1
    if not summary['metadata_complete']: print('PLAYLIST-AUDIO KOMPLETT; Originalalbum/Metadaten/Cover ggf. noch offen.')
    else: print('AUDIO KOMPLETT; Originalalbum zugeordnet.')
    return 0


# Logs live outside VLC. The terminal is still written verbatim; the persisted
# copy is bounded and redacts URLs, credentials and absolute local paths.
DIAGNOSTIC_LIMIT=128*1024
DIAGNOSTIC_KEEP=100


def diagnostic_redact(line):
    if re.search(r'(?i)\b(?:cookie(?:file|s)?|authorization|bearer|password|access[_ -]?token|api[_ -]?key|session[_ -]?id)\b',line):
        return '[sensibler Diagnoseeintrag ausgelassen]'
    line=re.sub(r'(?i)https?://[^\s<>"\']+','[URL]',line)
    line=re.sub(r'(?<!\w)/(?:private|var|Users|home|tmp|mnt)/[^\s<>"\']+','[lokaler Pfad]',line)
    return line[:2048]


class DiagnosticTee:
    def __init__(self,terminal,log):
        self.terminal=terminal; self.log=log; self.pending=''; self.written=0; self.truncated=False
    def _line(self,line):
        if self.truncated: return
        raw=(diagnostic_redact(line)+'\n').encode('utf-8','replace')
        if self.written+len(raw)>DIAGNOSTIC_LIMIT-64:
            raw=b'[Diagnosegroessenlimit erreicht]\n'; self.truncated=True
        try:
            self.log.write(raw); self.log.flush(); self.written+=len(raw)
        except OSError: self.truncated=True
    def write(self,value):
        n=self.terminal.write(value)
        if not self.truncated:
            parts=(self.pending+value).split('\n'); self.pending=parts.pop()[:4096]
            for line in parts: self._line(line)
        return n
    def flush(self):
        self.terminal.flush()
        try: self.log.flush()
        except OSError: pass
    def finish(self):
        if self.pending: self._line(self.pending); self.pending=''
        self.flush()
        try: os.fsync(self.log.fileno())
        except OSError: pass
    def isatty(self): return self.terminal.isatty()
    def __getattr__(self,name): return getattr(self.terminal,name)
    @property
    def encoding(self): return getattr(self.terminal,'encoding','utf-8')


def run_with_diagnostics(*args,**kwargs):
    import contextlib
    root=Path(__file__).resolve().parent/'.vlc-import-cache'/'diagnostics'
    try:
        root.mkdir(parents=True,exist_ok=True)
        path=root/(time.strftime('%Y%m%d-%H%M%S')+'-'+uuid4().hex[:8]+'.log')
        log=path.open('xb')
    except OSError as exc:
        print('Diagnose-Datei nicht verfuegbar:',type(exc).__name__)
        return run(*args,**kwargs)
    try:
        # Bound only our own timestamped diagnostic files; never user audio.
        paths=sorted((p for p in root.glob('*.log') if not p.is_symlink() and re.fullmatch(r'\d{8}-\d{6}-[0-9a-f]{8}\.log',p.name)),key=lambda p:p.name,reverse=True)
        for stale in paths[DIAGNOSTIC_KEEP:]:
            try: stale.unlink()
            except OSError: pass
        tee=DiagnosticTee(sys.stdout,log)
        with contextlib.redirect_stdout(tee):
            print('Diagnose:',path.name)
            try:
                result=run(*args,**kwargs); print('Import-Exit:',result); return result
            except BaseException as exc:
                print('Import abgebrochen:',type(exc).__name__,str(exc)); raise
            finally: tee.finish()
    finally: log.close()


def library_jobs(root,cache):
    """Only explicitly bound existing local album state, never arbitrary media."""
    jobs=[]; skipped=0
    if cache.is_symlink(): raise ValueError('Cache-Symlink nicht erlaubt')
    for p in sorted(cache.glob('*/*/state.json')):
        pid=p.parent.parent.name; fmt=p.parent.name
        if p.is_symlink() or p.parent.is_symlink() or p.parent.parent.is_symlink() or fmt not in FORMATS or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}',pid):
            skipped+=1; continue
        state=load_json(p)
        name=state.get('folder',''); entries=state.get('entries')
        if (state.get('root')!=str(root) or not isinstance(name,str) or Path(name).name!=name or not name.endswith(' ['+pid+']') or not isinstance(entries,list) or not entries or not all(isinstance(e,dict) for e in entries)):
            skipped+=1; continue
        folder=root/name
        if folder.is_symlink() or not folder.is_dir(): skipped+=1; continue
        jobs.append((pid,fmt,state.get('title') or name,len(entries)))
    return jobs,skipped


def scan_library(root,cache):
    """Inventory only: no network, file copies, retagging or cache writes."""
    from mutagen import File
    from mutagen.id3 import APIC
    root=Path(root).resolve(); cache=Path(cache)
    if not cache.is_dir() or cache.is_symlink(): raise ValueError('Import-Cache fehlt oder ist nicht eindeutig')
    albums=[]; issues=[]; bindings={}
    for sp in sorted(cache.glob('*/*/state.json')):
        pid,fmt=sp.parent.parent.name,sp.parent.name
        try:
            if any(p.is_symlink() for p in (sp,sp.parent,sp.parent.parent)) or fmt not in FORMATS or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}',pid): raise ValueError('unsafe cache')
            s=load_json(sp); name=s.get('folder'); entries=s.get('entries')
            if s.get('root')!=str(root) or not isinstance(name,str) or Path(name).name!=name or not name.endswith(' ['+pid+']') or not isinstance(entries,list) or not entries or not all(isinstance(e,dict) for e in entries): raise ValueError('invalid binding')
            folder=root/name
            if folder.is_symlink() or not folder.is_dir(): raise ValueError('missing folder')
            release=s.get('release') or {}; local=[]; missing=[]; errors=[]
            for i,e in enumerate(entries):
                if not re.fullmatch(r'[A-Za-z0-9_-]{11}',str(e.get('id',''))): errors.append({'position':i+1,'reason':'invalid source ID'}); continue
                try: p=existing(folder,fmt,i,e,s,entries)
                except Exception as exc: errors.append({'position':i+1,'reason':type(exc).__name__}); continue
                if p is None: missing.append(i+1); continue
                rel=str(p.relative_to(root)); local.append({'position':i+1,'file':rel})
                record=(s.get('tracks') or {}).get(file_key(i,e)) or {}
                bindings.setdefault(rel,[]).append({'playlist_id':pid,'format':fmt,'position':i+1,'prior_tags':(record.get('tag_signature') or {}).get('tags',{}),'prior_stamp':record.get('stamp')})
            albums.append({'playlist_id':pid,'format':fmt,'folder':name,'title':s.get('title'),'source_entries':[{k:e[k] for k in ('id','title','track','artist','duration','_source_music') if k in e} for e in entries], 'cached_catalog':{'id':release.get('id'),'title':release.get('title'),'artist':credit(release),'date':release.get('date'),'genres':release_genres(release),'flags':[k for k in ('_cover_only','_edition_unconfirmed','_catalog_incomplete','_album_identity_only','_catalog_first_group','_catalog_edition_ambiguous') if release.get(k)],'tracks':release_tracks(release)},'local':local,'missing_positions':missing,'errors':errors})
        except Exception as exc: issues.append({'playlist_id':pid,'format':fmt,'reason':type(exc).__name__})
    if not albums: raise ValueError('Keine gueltige VLC-Cache-Bindung; zuerst jump VLC')
    files=[]; walk_errors=[]; skipped_links=0
    def onerror(exc): walk_errors.append(type(exc).__name__)
    for parent,dirs,names in os.walk(root,followlinks=False,onerror=onerror):
        parent=Path(parent)
        skipped_links+=sum((parent/d).is_symlink() for d in dirs)
        dirs[:]=sorted(d for d in dirs if not (parent/d).is_symlink())
        for name in sorted(names):
            p=parent/name; fmt=p.suffix.lower().lstrip('.')
            if fmt not in FORMATS: continue
            if p.is_symlink(): skipped_links+=1; continue
            if not p.is_file(): continue
            rel=str(p.relative_to(root)); bound=bindings.get(rel,[]); row={'file':rel,'format':fmt,'bindings':[{k:v for k,v in b.items() if k not in ('prior_tags','prior_stamp')} for b in bound]}
            try:
                before=p.stat(); f=File(p,easy=False)
                if f is None or not getattr(f.info,'length',0)>0: raise ValueError('unreadable audio')
                tags=f.tags or {}; fields={'title':'TIT2','artist':'TPE1','albumartist':'TPE2','album':'TALB','genre':'TCON','subgenre':'TXXX:SUBGENRE','tracknumber':'TRCK','discnumber':'TPOS','date':'TDRC','vlc_import_status':'TXXX:VLC_IMPORT_STATUS'}
                values={k:[str(v) for v in (tags.get(k,[]) if fmt=='flac' else getattr(tags.get(frame),'text',[]) or [])] for k,frame in fields.items()}
                pictures=[v for v in (f.pictures if fmt=='flac' else tags.values()) if (fmt=='flac' or isinstance(v,APIC)) and v.type==3]
                cover=[{'description':v.desc,'sha256':hashlib.sha256(v.data).hexdigest(),'bytes':len(v.data)} for v in pictures]
                after=p.stat(); stamp=[after.st_size,after.st_mtime_ns]
                if [before.st_size,before.st_mtime_ns]!=stamp: raise ValueError('file changed during scan')
                row.update(tags=values,cover=cover,bytes=after.st_size,stamp=stamp,duration=f.info.length,missing_fields=[k for k in ('title','artist','albumartist','album','genre','tracknumber') if not any(values[k])],cover_needs_review=not pictures or all(v.desc in {'Playlist preview - not official album cover',RELATED_COVER_DESC} for v in pictures))
                row['prior_tag_differences']=[k for k in ('title','artist','albumartist','album','genre') if len(bound)==1 and bound[0]['prior_tags'].get(k) and values[k]!=(bound[0]['prior_tags'][k] if isinstance(bound[0]['prior_tags'][k],list) else [bound[0]['prior_tags'][k]])]
            except Exception as exc: row['error']=type(exc).__name__
            files.append(row)
    report={'version':VERSION,'scope':'local read-only inventory; no catalog network, audio copies, tag or cache writes','status':'COMPLETE_WITH_LIMITATIONS' if issues or walk_errors or skipped_links or any(a['errors'] for a in albums) or any('error' in f or len(f['bindings'])!=1 for f in files) else 'COMPLETE','albums':albums,'files':files,'skipped_cache_entries':issues,'walk_errors':walk_errors,'skipped_symlinks':skipped_links,'summary':{'album_format_groups':len(albums),'audio_files':len(files),'readable':sum('error' not in f for f in files),'unbound':sum(not f['bindings'] for f in files),'multiple_bindings':sum(len(f['bindings'])>1 for f in files),'missing_genre':sum('genre' in f.get('missing_fields',[]) for f in files),'cover_needs_review':sum(bool(f.get('cover_needs_review')) for f in files),'largest_bytes':max((f.get('bytes',0) for f in files),default=0),'free_bytes':shutil.disk_usage(root).free},'audio_downloads':0,'tag_writes':0}
    return report



def audit_display_titles(scan):
    """Compare stored display titles with additive rules; no mutation/network.

    Unbound, verified, manually divergent or ambiguous items are not changed.
    A proposal is not permission to modify a file; reviewed-tag/cache guards
    must be rechecked before any later repair.
    """
    groups={(a['playlist_id'],a['format']):a for a in scan['albums']}
    proposed=[]; unchanged=0; skipped={}; protected={}; examined=0
    def skip(reason): skipped[reason]=skipped.get(reason,0)+1
    for f in scan['files']:
        if f.get('error'): skip('unreadable'); continue
        bindings=f.get('bindings',[])
        if len(bindings)!=1: skip('unbound_or_ambiguous'); continue
        b=bindings[0]; a=groups.get((b['playlist_id'],b['format']))
        tags=f.get('tags',{})
        if not a or not all(len(tags.get(k,[]))==1 and tags[k][0] for k in ('title','albumartist','album')):
            skip('missing_identity'); continue
        entries=a['source_entries']; i=b['position']-1
        if not 0<=i<len(entries) or not any(row['position']==i+1 and row['file']==f['file'] for row in a['local']):
            skip('invalid_position'); continue
        examined+=1
        old=tags['title'][0]; artist=tags['albumartist'][0]; album=tags['album'][0]
        reason = ('not_provisional' if tags.get('vlc_import_status')!=['provisional'] else
                  'prior_tag_differences' if f.get('prior_tag_differences') else
                  'various_artists' if norm(artist)=='variousartists' else
                  'cached_catalog' if a.get('cached_catalog',{}).get('id') else None)
        if reason:
            protected[reason]=protected.get(reason,0)+1
            unchanged+=1; continue
        new=refine_source_display_title(old,artist,album,entries[i],entries)
        if new!=old:
            proposed.append({'artist':artist,'album':album,'position':i+1,'before':old,'after':new})
        else: unchanged+=1
    return {'version':VERSION,'status':'AUDIT_COMPLETE_WITH_LIMITATIONS' if skipped or scan.get('status')!='COMPLETE' else 'AUDIT_COMPLETE',
            'inventory_status':scan.get('status'),'audio_files':len(scan['files']),'album_groups':len(scan['albums']),
            'examined_bound_files':examined,'unchanged':unchanged,'proposed_count':len(proposed),'skipped':skipped,
            'proposed':proposed,'protected':protected,'refinement_eligible_count':examined-sum(protected.values()),'audio_downloads':0,'tag_writes':0,'cache_writes':0}


def write_title_report(app, filename, report):
    """Unique sibling temp, strict JSON, flush/fsync, readback, atomic replace."""
    out=app/filename
    tmp=app/('.'+filename+'.'+uuid4().hex+'.tmp')
    # Compare serialized bytes; tuple/list and numeric key representations are normalized by JSON.
    raw=(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode('utf-8')
    json.loads(raw)
    try:
        with tmp.open('xb') as f:
            f.write(raw); f.flush(); os.fsync(f.fileno())
        if tmp.read_bytes()!=raw: raise OSError('JSON temporary file readback mismatch')
        json.loads(tmp.read_bytes())
        os.replace(tmp,out)
        if out.read_bytes()!=raw: raise OSError('JSON final file readback mismatch')
        json.loads(out.read_bytes())
        return out
    finally:
        if tmp.exists(): tmp.unlink()


def title_validation_scan(app,root):
    if root==app or root==Path.home().resolve() or root in app.parents: raise ValueError('Zuerst jump VLC ausfuehren')
    cache=app/'.vlc-import-cache'
    if not cache.is_dir() or cache.is_symlink(): raise ValueError('Cache fehlt oder ist unsicher')
    if (cache/'tag-write-lock').exists(): raise ValueError('Andere Metadatenwartung aktiv')
    scan=scan_library(root,cache)
    if (cache/'tag-write-lock').exists(): raise ValueError('Andere Metadatenwartung aktiv')
    return scan


def title_validation_report(app, filename, report):
    try:
        out=write_title_report(app,filename,report)
    except Exception as exc:
        print('REPORT_WRITE_FAILED:',type(exc).__name__,str(exc),flush=True)
        return 2
    print('STATUS:',report['status'],flush=True)
    if report.get('error'): print('FEHLER:',report['error'],flush=True)
    print('JSON:',out.name,'('+str(out.stat().st_size)+' Bytes)',flush=True)
    return 0 if report['status'] in {'AUDIT_COMPLETE','AUDIT_COMPLETE_WITH_LIMITATIONS','TITLE_VALIDATION_PASS','TITLE_VALIDATION_PASS_WITH_LIMITATIONS'} else 2


def audit_display_titles_report():
    app=Path(__file__).resolve().parent; root=Path.cwd().resolve()
    report={'version':VERSION,'status':'BLOCKED','audio_downloads':0,'tag_writes':0,'cache_writes':0}
    try:
        report['source_sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        report.update(audit_display_titles(title_validation_scan(app,root)))
    except (Exception,KeyboardInterrupt) as exc: report['error']=type(exc).__name__+': '+str(exc)
    return title_validation_report(app,'vlc-rc8-v10-title-audit.json',report)



def repair_approved_titles(app, root, approval, apply=False):
    """Apply an explicitly reviewed audit, FLAC TITLE only, no network/cache writes."""
    from mutagen.flac import FLAC
    report={'version':VERSION,'status':'BLOCKED','scope':'approved FLAC TITLE changes only','audio_downloads':0,'tag_writes':0,'cache_writes':0,'applied':[]}
    lock=None; owned=False; work=[]; staged=[]
    def stamp(p):
        s=p.stat(); return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_nlink)
    def others(f):
        return ({k:tuple(v) for k,v in (f.tags or {}).items() if k.lower()!='title'},
                [(p.type,p.mime,p.desc,p.width,p.height,p.depth,p.colors,hashlib.sha256(p.data).hexdigest()) for p in f.pictures])
    def require(ok,message):
        if not ok: raise ValueError(message)
    try:
        require(root!=app and root!=Path.home().resolve() and root not in app.parents,'Zuerst jump VLC ausfuehren')
        cache=app/'.vlc-import-cache'; require(cache.is_dir() and not cache.is_symlink(),'Unsafe cache')
        require(approval.is_file() and not approval.is_symlink(),'Missing/unsafe approval report')
        raw=approval.read_bytes(); approved=json.loads(raw); report['approval_sha256']=hashlib.sha256(raw).hexdigest()
        source_hash=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        report['source_sha256']=source_hash
        require(approved.get('version')==VERSION and approved.get('source_sha256')==source_hash,'Unexpected approved source; create a fresh audit with this importer')
        require(all(approved.get(k)==0 for k in ('audio_downloads','tag_writes','cache_writes')),'Approval is not read-only')
        if 'library_audit' in approved:
            require(approved.get('status') in {'TITLE_VALIDATION_PASS','TITLE_VALIDATION_PASS_WITH_LIMITATIONS','TITLE_VALIDATION_REVIEW_REQUIRED'},'Incomplete validation report')
            prior=approved['library_audit']
        else:
            prior=approved
        require(prior.get('version')==VERSION and prior.get('status') in {'AUDIT_COMPLETE','AUDIT_COMPLETE_WITH_LIMITATIONS'},'Incomplete title audit')
        wanted=prior['proposed']; require(isinstance(wanted,list) and 0<len(wanted)<=100 and len(wanted)==prior['proposed_count'],'Invalid approved plan')
        lock=cache/'tag-write-lock'; lock.mkdir(); owned=True
        scan=scan_library(root,cache); audit=audit_display_titles(scan)
        require(not scan['walk_errors'] and not scan['skipped_symlinks'] and all('error' not in f for f in scan['files']),'Incomplete file inventory')
        require(all(audit[k]==prior[k] for k in ('audio_files','album_groups','examined_bound_files','proposed_count','proposed','skipped','protected','refinement_eligible_count')),'Live audit differs from approved plan')
        report['planned']=wanted; report['inventory_count']=len(scan['files'])
        files={f['file']:f for f in scan['files']}; before={rel:stamp(root/rel) for rel in files}
        require(all([s[2],s[3]]==files[rel]['stamp'] for rel,s in before.items()),'File changed since audit')
        targets=set(); groups={(a['playlist_id'],a['format']):a for a in scan['albums']}
        for item in wanted:
            candidates=[f for f in files.values() if len(f['bindings'])==1 and f['bindings'][0]['position']==item['position'] and all(f['tags'].get(k)==[item[v]] for k,v in (('title','before'),('albumartist','artist'),('album','album')))]
            require(len(candidates)==1,'Ambiguous approved target'); f=candidates[0]; rel=f['file']; p=root/rel; b=f['bindings'][0]
            require(f['format']=='flac' and rel not in targets and p.resolve()==p and p.is_file() and before[rel][-1]==1,'Unsafe or unsupported target')
            a=groups[(b['playlist_id'],b['format'])]; i=b['position']-1; entry=a['source_entries'][i]
            sp=cache/b['playlist_id']/b['format']/'state.json'; require(sp.resolve()==sp,'Unsafe state path'); state=load_json(sp); record=(state.get('tracks') or {}).get(file_key(i,entry)) or {}
            require(record.get('file')==p.name and not reviewed_metadata_protected(p,'flac',record) and not manual_tags_changed(p,'flac',record),'Protected or unbound title')
            require(f['tags'].get('vlc_import_status')==['provisional'] and not f.get('prior_tag_differences') and not a.get('cached_catalog',{}).get('id') and refine_source_display_title(item['before'],item['artist'],item['album'],entry,a['source_entries'])==item['after'],'Title evidence no longer valid')
            targets.add(rel); staged.append((rel,p,item,sp,hashlib.sha256(sp.read_bytes()).hexdigest()))
        report['target_count']=len(targets); report['non_target_count']=len(files)-len(targets)
        if not apply:
            report['status']='PREFLIGHT_PASS'; return report
        require(shutil.disk_usage(root).free>sum(before[rel][2] for rel in targets)+32*1024*1024,'Insufficient staging space')
        prepared=[]
        for rel,p,item,sp,statehash in staged:
            require(stamp(p)==before[rel],'Target changed before staging')
            digest=audio_payload_digest(p,'flac'); f=FLAC(p); non_title=others(f)
            require(f.tags.get('title')==[item['before']],'Title changed before staging')
            folder=p.parent/('.vlc-title-work-'+uuid4().hex); folder.mkdir(mode=0o700); work.append(folder); tmp=folder/'audio.flac'
            shutil.copy2(p,tmp); f=FLAC(tmp); f['title']=[item['after']]; f.save()
            with tmp.open('r+b') as handle: os.fsync(handle.fileno())
            checked=FLAC(tmp); require(valid_audio(tmp,'flac') and checked.tags.get('title')==[item['after']] and others(checked)==non_title and audio_payload_digest(tmp,'flac')==digest,'Staged audio or non-title tags differ')
            prepared.append((rel,p,item,sp,statehash,tmp,digest,non_title))
        require(all(stamp(root/rel)==s for rel,s in before.items()),'Library changed during staging')
        require(all(hashlib.sha256(sp.read_bytes()).hexdigest()==h for _,_,_,sp,h,_,_,_ in prepared),'Cache changed during staging')
        report['status']='PREPARED'; write_title_report(app,'vlc-rc8-v10-title-repair.json',report)
        for rel,p,item,sp,h,tmp,digest,non_title in prepared:
            require(stamp(p)==before[rel] and hashlib.sha256(sp.read_bytes()).hexdigest()==h,'Target or cache changed before commit')
            os.replace(tmp,p); report['tag_writes']+=1
            report['applied'].append({**item,'file':rel,'audio_sha256':digest,'verified':False})
            checked=FLAC(p); require(checked.tags.get('title')==[item['after']] and others(checked)==non_title and audio_payload_digest(p,'flac')==digest,'Post-write verification failed')
            report['applied'][-1]['verified']=True
            write_title_report(app,'vlc-rc8-v10-title-repair.json',report)
        require(all(stamp(root/rel)==s for rel,s in before.items() if rel not in targets),'Non-target file changed')
        for folder in work: folder.rmdir()
        work.clear()
        post=scan_library(root,cache); report['post_audit']=audit_display_titles(post)
        require(post['summary']['audio_files']==len(files) and set(f['file'] for f in post['files'])==set(files) and post['summary']['readable']==len(files) and report['post_audit']['proposed_count']==0,'Unexpected post-repair inventory')
        report['audio_integrity_verified']=len(prepared); report['non_target_files_verified']=len(files)-len(targets)
        report['status']='TITLE_REPAIR_PASS'
    except (Exception,KeyboardInterrupt) as exc:
        report['status']='PARTIAL_OR_FAILED' if report['tag_writes'] else 'BLOCKED'; report['error']=type(exc).__name__+': '+str(exc)
    finally:
        for folder in work:
            try:
                tmp=folder/'audio.flac'
                if tmp.exists(): tmp.unlink()
                folder.rmdir()
            except Exception as exc: report.setdefault('cleanup_errors',[]).append(str(exc))
        if owned:
            try: lock.rmdir()
            except Exception as exc: report.setdefault('cleanup_errors',[]).append(str(exc))
        if report.get('cleanup_errors'): report['status']='PARTIAL_OR_FAILED'
    return report


def approved_title_repair_report(approval,apply=False):
    app=Path(__file__).resolve().parent; root=Path.cwd().resolve()
    report=repair_approved_titles(app,root,approval,apply)
    try:
        out=write_title_report(app,'vlc-rc8-v10-title-repair.json',report)
    except Exception as exc:
        print('REPORT_WRITE_FAILED:',type(exc).__name__,str(exc),flush=True); return 2
    print('STATUS:',report['status'],flush=True)
    if report.get('error'): print('FEHLER:',report['error'],flush=True)
    print('JSON:',out.name,'('+str(out.stat().st_size)+' Bytes)',flush=True)
    return 0 if report['status'] in {'PREFLIGHT_PASS','TITLE_REPAIR_PASS'} else 2


def fresh_playlist_title_probe(url, scan):
    """Read playlist metadata only. Exercise the regular fresh provisional title path
    and compare it with independent catalog evidence. No import/cache/audio operations."""
    from yt_dlp import YoutubeDL
    url,pid=canonical_url(url)
    row={'playlist_id':pid,'url':url,'status':'REVIEW_REQUIRED','tracks':[]}
    if any(a['playlist_id']==pid for a in scan['albums']):
        row.update(status='ALREADY_IN_LIBRARY'); return row
    opts={'extract_flat':'in_playlist','skip_download':True,'ignoreerrors':False,'socket_timeout':8,'retries':0,'extractor_retries':0,'quiet':True,'noprogress':True,'logger':CompactLogger(),'cachedir':False,'playlistend':151}
    with YoutubeDL(opts) as y: info=y.extract_info(url,download=False)
    if not isinstance(info,dict): raise ValueError('Keine Playlist-Metadaten')
    raw=list(info.get('entries') or [])
    if not 1<=len(raw)<=150: raise ValueError('Playlistumfang ausserhalb 1..150')
    entries=[]
    for r in raw:
        e={k:r[k] for k in ('id','title','track','artist','duration','uploader','channel') if r.get(k) is not None} if isinstance(r,dict) else {}
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}',str(e.get('id',''))): e={}
        if e: remember_source_music(e,r)
        entries.append(e)
    title=info.get('title') or 'Playlist'
    row['playlist_title']=title; row['entry_count']=len(entries)
    soundtrack=soundtrack_context(title,entries)
    source_context=None if soundtrack else source_album_context(title,entries)
    meta_entries=soundtrack[2] if soundtrack else entries
    hint=(soundtrack[0]+' – '+soundtrack[1]+' (Original Motion Picture Soundtrack)') if soundtrack else (source_context[0]+' – '+source_context[1] if source_context else search_title(title,entries))
    # Catalog lookup is independent of the additional display-only rule.
    release,mapping=soundtrack_release(soundtrack[0],soundtrack[1],meta_entries) if soundtrack else apple_release(hint,entries)
    if not soundtrack and not release: release,mapping=exact_song_album_release(hint,entries)
    if not soundtrack and (not release or release.get('_cover_only')): release,mapping=rc7_catalog_recovery(title,entries,release,mapping)
    channel_provisional=[]
    if not soundtrack and not release and not source_context:
        row['channel_catalog_hint']=channel_catalog_hint(pid,title,entries)
        release,mapping=channel_catalog_recovery(pid,title,entries,provisional_out=channel_provisional)
        row['channel_catalog_recovered']=bool(release)
        if release: hint=credit(release)+' – '+release['title']
        elif row['channel_catalog_hint'] and norm(album_guess(title)[0]) in {'album','fullalbum'}: hint=album_guess(title)[1]
    fallback_context=source_context or (None if soundtrack else provisional_music_album_context(pid,title,entries))
    if not fallback_context and not release and channel_provisional:
        fallback_context=channel_provisional[0]
        row['channel_consensus_provisional']=True
        row['channel_provisional_scope']='album grouping only; no edition or recording verified'
    # Check artist/album as well as playlist ID against local tags; editions of
    # the same local album do not count as external examples.
    if release: identity=(credit(release),release['title'])
    elif fallback_context: identity=fallback_context[:2]
    else:
        identity=album_guess(hint)
        if norm(identity[0]) in {'album','fullalbum'}: identity=('',identity[1])
    row['identity']={'artist':identity[0],'album':identity[1]}
    row['source_identity_evidence']=[{'position':i+1,**{k:e[k] for k in ('id','title','artist','track','duration','uploader','channel','_source_music') if k in e}} for i,e in enumerate(entries)]
    if not all(identity): row.update(status='IDENTITY_UNRESOLVED'); return row
    def album_identity(a,b): return norm(a),album_key(edition_base(b))
    local=set()
    for f in scan['files']:
        t=f.get('tags',{}); a=t.get('albumartist') or []; b=t.get('album') or []
        if len(a)==len(b)==1: local.add(album_identity(a[0],b[0]))
    if album_identity(*identity) in local: row.update(status='ALREADY_IN_LIBRARY'); return row
    row['catalog_id']=(release or {}).get('id')
    row['catalog_mapping_count']=len(mapping)
    # Only strictly mapped or approved ordered display positions provide a comparison.
    plan=catalog_first_plan(meta_entries,release) if release and release.get('_catalog_first_group') else None
    for i,e in enumerate(meta_entries):
        if not e.get('id'):
            row['tracks'].append({'position':i+1,'status':'UNAVAILABLE'}); continue
        # Outage path: exercise the exact production provisional tag constructor
        # and finalizer with no release, regardless of whether the catalog worked.
        ft=fresh_provisional_tags(hint,meta_entries,i,e,soundtrack,fallback_context)
        before=display_source_title(ft.get('title'),ft.get('albumartist'),ft.get('album')) if ft.get('albumartist') and norm(ft['albumartist'])!='variousartists' and i not in duplicate_positions(entries) else ft.get('title')
        ft=finalize_display_title(ft,'provisional',entries,i,soundtrack=soundtrack)
        strict=mapping.get(i); ordered=(plan or {}).get('display',{}).get(i)
        expected=(strict or ordered or {}).get('title')
        # A catalog-assigned title takes precedence, just as on regular import.
        if strict or ordered:
            ct={'title':expected,'albumartist':credit(release),'album':release['title']}
            ct=finalize_display_title(ct,'verified' if strict else 'provisional',entries,i,catalog_plan=plan,soundtrack=soundtrack)
        elif release:
            ct=album_provisional_tags(release,meta_entries,i,e)
            if source_context and norm(credit(release))==norm(source_context[0]) and i not in duplicate_positions(entries): ct['title']=source_context[2][i]['title'] or ct['title']
            ct=finalize_display_title(ct,'provisional',entries,i,catalog_plan=plan,soundtrack=soundtrack)
        else: ct=ft
        row['tracks'].append({'position':i+1,'source_title':entries[i].get('title'),'legacy_source_display':before,
            'candidate_source_display':ft.get('title'),'source_albumartist':ft.get('albumartist'),
            'source_album':ft.get('album'),'source_structured_track':entries[i].get('track'),
            'catalog_display':ct.get('title'),'expected_catalog_display':expected,
            'evidence':'strict' if strict else 'ordered_display' if ordered else 'unresolved',
            'source_changed':before!=ft.get('title'),
            'source_matches_catalog':bool(expected and norm(ft.get('title'))==norm(expected)),
            'status':'MATCH' if expected and ct.get('title')==expected else 'REVIEW_REQUIRED'})
    row['compared_count']=sum(t.get('status')=='MATCH' for t in row['tracks'])
    row['source_changes']=sum(bool(t.get('source_changed')) for t in row['tracks'])
    row['source_differences']=sum(t.get('expected_catalog_display') is not None and not t.get('source_matches_catalog') for t in row['tracks'])
    row['source_changes_unverified']=sum(bool(t.get('source_changed')) and t.get('expected_catalog_display') is None for t in row['tracks'])
    row['source_change_conflicts']=sum(bool(t.get('source_changed')) and t.get('expected_catalog_display') is not None and not t.get('source_matches_catalog') for t in row['tracks'])
    row['status']='CATALOG_COMPARISON_PASS' if row['compared_count']==len(entries) and not row['source_change_conflicts'] else 'REVIEW_REQUIRED'
    return row


def traced_playlist_title_probe(url,scan):
    """Capture bounded iTunes evidence in the existing read-only report."""
    global fetch
    original=fetch; calls=[]; omitted=0
    def observed(address,*args,**kwargs):
        nonlocal omitted
        u=urlparse(address)
        if u.hostname!='itunes.apple.com' or u.path not in ('/search','/lookup'):
            return original(address,*args,**kwargs)
        if len(calls)>=40:
            omitted+=1
            return original(address,*args,**kwargs)
        params=parse_qs(u.query)
        event={'endpoint':u.path,'parameters':{k:params[k] for k in ('term','id','entity','country','limit','media','attribute') if k in params}}
        calls.append(event)
        try:
            raw=original(address,*args,**kwargs)
        except Exception as exc:
            event.update(error=type(exc).__name__+': '+str(exc),http_status=getattr(exc,'code',None)); raise
        try:
            payload=json.loads(raw); rows=payload.get('results',[])
            fields=('wrapperType','kind','artistName','artistId','collectionName','collectionId','trackCount','trackName','trackNumber','discNumber','trackTimeMillis','trackId')
            event.update(result_count=len(rows),results=[{k:r[k] for k in fields if k in r} for r in rows[:200] if isinstance(r,dict)],truncated=len(rows)>200)
        except Exception as exc:
            event['capture_error']=type(exc).__name__
        return raw
    try:
        fetch=observed
        try: row=fresh_playlist_title_probe(url,scan)
        except Exception as exc: row={'url':url,'status':'PROBE_FAILED','error':type(exc).__name__+': '+str(exc)}
    finally: fetch=original
    row['itunes_requests']=calls
    row['itunes_requests_omitted']=omitted
    return row


def validate_display_titles_report(urls):
    app=Path(__file__).resolve().parent; root=Path.cwd().resolve()
    report={'version':VERSION,'status':'BLOCKED','scope':'read-only library audit and fresh playlist metadata title comparison; no audio downloads or tag/cache writes','audio_downloads':0,'tag_writes':0,'cache_writes':0,'external_albums':[]}
    try:
        report['source_sha256']=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        scan=title_validation_scan(app,root)
        report['library_audit']=audit_display_titles(scan)
        report['inventory_summary']=scan['summary']
        report['inventory_errors']={'walk':scan['walk_errors'],'symlinks':scan['skipped_symlinks'],'cache':scan['skipped_cache_entries'],'album':[a['errors'] for a in scan['albums'] if a['errors']]}
        seen=set()
        for url in urls:
            try:
                canonical,pid=canonical_url(url)
                if pid in seen: raise ValueError('Doppelte Test-Playlist')
                seen.add(pid)
                print('Metadatenprobe:',pid,flush=True)
                row=traced_playlist_title_probe(canonical,scan)
            except Exception as exc: row={'url':url,'status':'PROBE_FAILED','error':type(exc).__name__+': '+str(exc)}
            report['external_albums'].append(row)
        audit=report['library_audit']
        errors=report['inventory_errors']
        library_ok=(bool(audit['audio_files']) and audit['proposed_count']==0 and not errors['walk'] and not errors['symlinks'] and not errors['album'] and not any(f.get('error') for f in scan['files']) and set(audit['skipped'])<={'unbound_or_ambiguous'})
        fresh_ok=len(report['external_albums'])>=2 and all(r['status']=='CATALOG_COMPARISON_PASS' for r in report['external_albums'])
        report['status']='TITLE_VALIDATION_PASS_WITH_LIMITATIONS' if library_ok and fresh_ok and (audit['skipped'] or errors['cache'] or any(r['source_differences'] for r in report['external_albums'])) else 'TITLE_VALIDATION_PASS' if library_ok and fresh_ok else 'TITLE_VALIDATION_REVIEW_REQUIRED'
    except (Exception,KeyboardInterrupt) as exc: report['error']=type(exc).__name__+': '+str(exc)
    return title_validation_report(app,'vlc-rc8-v10-title-validation.json',report)


def scan_library_report():
    app=Path(__file__).resolve().parent; root=Path.cwd().resolve()
    if root==app or root==Path.home().resolve() or root in app.parents: raise ValueError('Zuerst jump VLC ausfuehren')
    report=scan_library(root,app/'.vlc-import-cache')
    out=app/('vlc-rc6-library-scan-'+uuid4().hex[:8]+'.json')
    with out.open('x',encoding='utf-8') as f: json.dump(report,f,ensure_ascii=False,indent=2)
    print(json.dumps({'status':report['status'],'summary':report['summary'],'report':out.name,'audio_downloads':0,'tag_writes':0},ensure_ascii=False))
    return 0


def library_catalog_jobs(scan):
    """Prepare search hints only; current tags are not identity evidence."""
    if not isinstance(scan,dict) or not isinstance(scan.get('albums'),list) or not isinstance(scan.get('files'),list):
        raise ValueError('Ungueltiger Bibliotheksscan')
    groups={}; album_groups={}; seen=set()
    for a in scan['albums']:
        folder=a['folder']
        if not isinstance(folder,str) or Path(folder).name!=folder: raise ValueError('Ungueltiger Albumordner')
        album_groups.setdefault(folder,[]).append(a)
    for f in scan['files']:
        rel=f['file']; parts=Path(rel).parts
        if len(parts)<2 or Path(rel).is_absolute() or '..' in parts or rel in seen:
            raise ValueError('Ungueltige oder doppelte Dateireferenz')
        seen.add(rel); groups.setdefault(parts[0],[]).append(f)
    jobs=[]
    for folder,files in sorted(groups.items()):
        aa={tuple(f.get('tags',{}).get('albumartist',[])) for f in files}
        ab={tuple(f.get('tags',{}).get('album',[])) for f in files}
        hints=[next(iter(v))[0] if len(v)==1 and len(next(iter(v)))==1 else '' for v in (aa,ab)]
        artist,album=hints
        ready=bool(artist.strip() and album.strip() and all('error' not in f for f in files))
        bound=album_groups.get(folder,[]); extras=[]
        for a in bound:
            source=a['source_entries']
            for i,e in enumerate(source):
                # Explicit full-album wording plus long source duration: only a
                # review marker, never a deletion or a recording match.
                if re.search(r'\b(?:full|complete|entire)\s+album(?:\s+stream)?\b',str(e.get('title','')),re.I) and isinstance(e.get('duration'),(int,float)) and e['duration']>=900:
                    extras.append({'playlist_id':a['playlist_id'],'format':a['format'],'position':i+1,'reason':'full_album_stream_review'})
        jobs.append({'folder':folder,'files':len(files),'artist_hint':artist,'album_hint':album,
                     'bound_groups':[{'playlist_id':a['playlist_id'],'format':a['format']} for a in bound],
                     'unbound_files':sum(not f.get('bindings') for f in files),'review_positions':extras,
                     'status':'READY' if ready else 'HINTS_OPEN'})
    if len(jobs)>500: raise ValueError('Zu viele Albumordner fuer einen Lauf')
    return jobs


def capture_catalog_job(job, request):
    """One album query, max two lookups, US search only on no DE match.
    No selection or tag application. Truncation and conflicts stay visible.
    """
    result={'job':job,'requests':[],'status':'HINTS_OPEN'}
    if job['status']!='READY': return result
    artist,album=job['artist_hint'],job['album_hint']
    def api(endpoint,**params):
        url='https://itunes.apple.com/'+endpoint+'?'+urlencode(params)
        row={'url':url}; result['requests'].append(row)
        try:
            payload=request(url)
            if not isinstance(payload,dict) or not isinstance(payload.get('results'),list) or not all(isinstance(x,dict) for x in payload['results']):
                raise ValueError('Ungueltige Katalogantwort')
            row['response']=payload; return payload['results']
        except Exception as exc:
            row['error']=type(exc).__name__
            if isinstance(exc,HTTPError): row['http_status']=exc.code
            raise
    try:
        for country in ('DE','US'):
            rows=api('search',term=artist+' '+album,entity='album',country=country,limit=15)
            ids=sorted({a['collectionId'] for a in rows if type(a.get('collectionId')) is int and norm(a.get('artistName'))==norm(artist) and album_key(a.get('collectionName'))==album_key(album)})
            if len(rows)>=15 or len(ids)>2:
                result['status']='AMBIGUOUS_OR_TRUNCATED'; return result
            if not ids: continue
            for cid in ids: api('lookup',id=cid,entity='song',country=country,limit=200)
            result['status']='CAPTURED'; return result
        result['status']='NO_EXACT_CATALOG'
    except Exception:
        result['status']='REQUEST_FAILED'
    return result


def capture_library_catalog(scan_name):
    """Resumable metadata-only capture, no live album/audio/cache writes."""
    app=Path(__file__).resolve().parent
    if not re.fullmatch(r'vlc-rc6-library-scan-[0-9a-f]{8}\.json',scan_name): raise ValueError('Scan-Dateiname ungueltig')
    source=app/scan_name
    if source.is_symlink() or source.stat().st_size>16_000_000: raise ValueError('Scan-Datei ungueltig')
    raw=source.read_bytes(); digest=hashlib.sha256(raw).hexdigest(); scan=json.loads(raw); jobs=library_catalog_jobs(scan)
    out=app/('vlc-rc6-catalog-capture-'+digest[:12]+'.json')
    report={'version':VERSION,'scan_sha256':digest,'scan_name':scan_name,'scope':'read-only catalog capture; no audio, tag or cache writes','jobs':jobs,'results':[],'audio_downloads':0,'tag_writes':0}
    if out.exists() or out.is_symlink():
        if out.is_symlink() or out.stat().st_size>64_000_000: raise ValueError('Katalogbericht ungueltig')
        old=load_json(out)
        if old.get('scan_sha256')!=digest or old.get('jobs')!=jobs or old.get('version')!=VERSION or not isinstance(old.get('results'),list) or len(old['results'])>len(jobs) or any(r.get('job')!=j for r,j in zip(old['results'],jobs)):
            raise ValueError('Katalogbericht passt nicht zum Scan')
        report=old
        # Retry only a terminal transient failure on explicit rerun.
        if report['results'] and report['results'][-1].get('status')=='REQUEST_FAILED': report['results'].pop()
    last=None; requests=0
    def request(url):
        nonlocal last,requests
        if last is not None: time.sleep(max(0,3.2-(time.monotonic()-last)))
        last=time.monotonic(); requests+=1
        return json.loads(fetch(url,limit=2_000_000))
    for job in jobs[len(report['results']):]:
        result=capture_catalog_job(job,request); report['results'].append(result)
        report['status']='IN_PROGRESS'; save_json(out,report)
        print(f"[{len(report['results'])}/{len(jobs)}] {job['artist_hint']} – {job['album_hint']}: {result['status']}",flush=True)
        if result['status']=='REQUEST_FAILED': break
    report['status']='COMPLETE_WITH_REVIEW' if len(report['results'])==len(jobs) and all(r['status']!='REQUEST_FAILED' for r in report['results']) else 'INCOMPLETE_RESUMABLE'
    save_json(out,report)
    print(json.dumps({'status':report['status'],'groups':len(jobs),'processed':len(report['results']),'requests_this_run':requests,'report':out.name,'audio_downloads':0,'tag_writes':0},ensure_ascii=False))
    return 0 if report['status']=='COMPLETE_WITH_REVIEW' else 2


def repair_library(apply=False):
    root=Path.cwd().resolve(); app=Path(__file__).resolve().parent
    if root==Path.home().resolve() or root==app: raise ValueError('Bitte zuerst jump VLC ausfuehren.')
    jobs,skipped=library_jobs(root,app/'.vlc-import-cache')
    print('Bibliothekswartung:',len(jobs),'lokal gebundene Alben/Formate;',skipped,'Cache-Eintraege ausgelassen.')
    for i,(_,fmt,title,n) in enumerate(jobs,1): print(f'[{i}/{len(jobs)}] {title} ({fmt}, {n} Playlist-Titel)')
    if not apply:
        print('VORSCHAU: keine Dateien veraendert. --repair-library --apply startet Metadaten-/Genre-Wartung ohne Audio-Download.'); return 0
    errors=0
    for pid,fmt,title,n in jobs:
        print('Wartung:',title,fmt)
        try:
            code=run_with_diagnostics(fmt,'https://www.youtube.com/playlist?list='+pid,True,preserve_verified=True)
            if code: errors+=1
        except Exception as exc:
            errors+=1; print('Wartung fehlgeschlagen:',type(exc).__name__,str(exc))
    print('Bibliothekswartung beendet:',len(jobs)-errors,'ohne Importfehler,',errors,'mit offenen Audio-/Tag-Fehlern. Metadaten und Genre-Status je Diagnose pruefen.')
    return int(bool(errors))


def probe_song_catalog(playlist_id, fmt='flac'):
    if not re.fullmatch(r'[A-Za-z0-9_-]{10,100}', playlist_id): raise ValueError('Ungueltige Playlist-ID')
    app=Path(__file__).resolve().parent
    state=json.loads((app/'.vlc-import-cache'/playlist_id/fmt/'state.json').read_text())
    entries=state['entries']; title=state['title']; context=source_album_context(title,entries)
    hint=context[0]+' – '+context[1] if context else search_title(title,entries)
    requests=[]; original=globals()['fetch']
    def capture(url,*args,**kwargs):
        row={'url':url}; requests.append(row)
        try:
            data=original(url,*args,**kwargs); row['response']=json.loads(data); return data
        except Exception as exc: row['error']=str(exc); raise
    globals()['fetch']=capture
    try: release,mapping=exact_song_album_release(hint,entries)
    finally: globals()['fetch']=original
    report={'scope':'read-only Apple metadata probe; no audio or cache changes','version':VERSION,'title':title,'entries':entries,'requests':requests,'release':release,'mapping':mapping,'status':'PASS' if release and len(mapping)==len(entries) else 'OPEN'}
    out=app/('vlc-rc2-song-probe-'+uuid4().hex[:8]+'.json'); out.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print('PROBE',report['status'],len(mapping),'/',len(entries),'Genre:',(release or {}).get('_genres'),'Report:',out.name)
    return 0 if report['status']=='PASS' else 2


def probe_album_catalog(playlist_id,fmt='flac'):
    if not re.fullmatch(r'[A-Za-z0-9_-]{10,100}',playlist_id): raise ValueError('Ungueltige Playlist-ID')
    app=Path(__file__).resolve().parent
    state=json.loads((app/'.vlc-import-cache'/playlist_id/fmt/'state.json').read_text())
    title=state['title']; entries=state['entries']
    if not isinstance(entries,list) or not 1<=len(entries)<=150: raise ValueError('Playlistumfang ungueltig')
    context=source_album_context(title,entries)
    artist,album=context[:2] if context else album_guess(title)
    if not artist or not album: raise ValueError('Album und Kuenstler nicht eindeutig benannt')
    requests=[]; truncated=False
    def api(endpoint,**params):
        url='https://itunes.apple.com/'+endpoint+'?'+urlencode(params)
        row={'url':url}; requests.append(row)
        try:
            response=json.loads(fetch(url,limit=2_000_000))
            if not isinstance(response,dict) or not isinstance(response.get('results'),list): raise ValueError('Ungueltige Katalogantwort')
            row['response']=response; return response['results']
        except Exception as exc:
            row['error']=type(exc).__name__; return []
    for country in ('DE','US'):
        rows=api('search',term=artist+' '+album,entity='album',country=country,limit=15)
        ids=sorted({a['collectionId'] for a in rows if type(a.get('collectionId')) is int and norm(a.get('artistName'))==norm(artist) and album_key(a.get('collectionName'))==album_key(album)})
        if len(rows)>=15 or len(ids)>2: truncated=True
        for cid in ids[:2]: api('lookup',id=cid,entity='song',country=country,limit=200)
    # Keep only matching-related fields; no cache paths, authentication or raw errors.
    fields=('id','title','track','artist','duration','_source_music')
    report={'scope':'read-only Apple album catalog capture; no audio or cache changes','version':VERSION,'playlist_id':playlist_id,'format':fmt,'title':title,'artist':artist,'album':album,'entries':[{k:e[k] for k in fields if k in e} for e in entries],'requests':requests,'truncated':truncated,'audio_downloads':0,'tag_writes':0}
    report['status']='INCOMPLETE' if truncated or any('error' in r for r in requests) else 'CAPTURED'
    out=app/('vlc-album-catalog-probe-'+uuid4().hex[:8]+'.json')
    with out.open('x') as f: json.dump(report,f,ensure_ascii=False,indent=2)
    print(json.dumps({'status':report['status'],'album':album,'entries':len(entries),'requests':len(requests),'audio_downloads':0,'tag_writes':0,'report':out.name},ensure_ascii=False))
    return 0 if report['status']=='CAPTURED' else 2


def probe_genre_catalog(playlist_id,fmt='flac'):
    """Live read-only proposal for an already cached album. Never retag it."""
    if not re.fullmatch(r'[A-Za-z0-9_-]{10,100}',playlist_id): raise ValueError('Ungueltige Playlist-ID')
    app=Path(__file__).resolve().parent
    state=json.loads((app/'.vlc-import-cache'/playlist_id/fmt/'state.json').read_text())
    release=state.get('release'); entries=state.get('entries',[])
    plan=catalog_first_plan(entries,release) if release and release.get('_catalog_first_group') else None
    mapping=plan['mapping'] if plan else matches(entries,release) if release else {}
    base=album_genre_plan(release,entries,mapping)
    eligible=bool(entries and album_metadata_positions(entries,release,mapping)==set(range(len(entries))) and genre_identity(release,base))
    if not eligible and entries:
        title=state.get('title',''); context=source_album_context(title,entries)
        hint=context[0]+' – '+context[1] if context else search_title(title,entries)
        release,mapping=apple_release(hint,entries)
        release,mapping=rc7_catalog_recovery(title,entries,release,mapping)
        base=album_genre_plan(release,entries,mapping)
        eligible=bool(release and album_metadata_positions(entries,release,mapping)==set(range(len(entries))) and genre_identity(release,base))
    reviewed=reviewed_genre_record(release,base) if eligible else None
    found=wikidata_genres(release,base,playlist_id=playlist_id) if eligible and not reviewed and wikidata_enabled() else None
    result={'version':VERSION,'mode':'READ_ONLY','default_enabled':wikidata_enabled(),
            'eligible':eligible,'album':(release or {}).get('title'),'artist':credit(release) if release else '',
            'apple_genres':base,'album_metadata_positions':len(album_metadata_positions(entries,release,mapping)),
            'playlist_entries':len(entries),'catalog_id':(release or {}).get('id'),
            'proposed_tags':genre_fields(reviewed['values'] if reviewed else found['values'] if found else base),
            'wikidata_item':found['item'] if found else None,'genre_id':found['genre_id'] if found else None,
            'status':'REVIEWED_EVIDENCE_FOUND' if reviewed else 'REFINEMENT_FOUND' if found else 'APPLE_FALLBACK' if base else 'NO_GENRE_EVIDENCE','audio_downloads':0,'tag_writes':0}
    print(json.dumps(result,ensure_ascii=False))
    return 0 if base and album_metadata_positions(entries,release,mapping) else 2


def main():
    parser=argparse.ArgumentParser(description='VLC Album Importer '+VERSION)
    parser.add_argument('--capture-library-catalog',help='Katalogantworten fuer bestehenden Bibliotheksscan lesend erfassen')
    parser.add_argument('--scan-library',action='store_true',help='Alle lokalen Audiodateien lesend inventarisieren, JSON in Documents')
    parser.add_argument('--repair-titles',type=Path,help='Bestaetigten Titelplan derselben Importerversion anwenden; ohne --apply nur Vorschau')
    parser.add_argument('--audit-titles',action='store_true',help='Neue Titelvorschlaege fuer lokale Bibliothek, JSON in Documents, nur lesend')
    parser.add_argument('--validate-titles',nargs='+',metavar='PLAYLIST_URL',help='Lokaler Titel-Audit und mindestens zwei neue Playlists nur per Metadaten pruefen, JSON in Documents')
    parser.add_argument('--probe-album-catalog',help='Apple Albumkatalog lesend erfassen, JSON in Documents')
    parser.add_argument('--probe-genre-catalog',help='Genre-Vorschlag fuer lokale Playlist-ID, ohne Schreibzugriffe')
    parser.add_argument('--probe-song-catalog',help='Nur Apple-Katalog fuer lokale Playlist-ID pruefen, JSON in Documents')
    parser.add_argument('--metadata-only',action='store_true',help='Nur vorhandene Dateien taggen, kein Audio herunterladen')
    parser.add_argument('--album-artist',help='Manueller Albumkuenstler fuer vorlaeufige lokale Tags (nur --metadata-only)')
    parser.add_argument('--album-title',help='Optionaler manueller Albumname (nur mit --album-artist)')
    parser.add_argument('--cookies',type=Path,help='Optionale lokale Netscape-Cookie-Datei fuer autorisierte Anmeldung; niemals teilen')
    parser.add_argument('--repair-library',action='store_true',help='Lokale Cache-Alben auflisten; keine Downloads')
    parser.add_argument('--apply',action='store_true',help='Bibliothekswartung explizit anwenden')
    parser.add_argument('format',choices=FORMATS,nargs='?')
    parser.add_argument('url',nargs='?',help='Playlist URL oder Base64-kodierte URL')
    args=parser.parse_args()
    if args.repair_titles is not None:
        if args.audit_titles or args.validate_titles is not None or args.capture_library_catalog or args.scan_library or args.probe_album_catalog or args.probe_song_catalog or args.probe_genre_catalog or args.format or args.url or args.repair_library or args.metadata_only or args.album_artist or args.album_title or args.cookies: parser.error('Titelreparatur ist ein separater Modus')
        return approved_title_repair_report(args.repair_titles,args.apply)
    if args.validate_titles is not None:
        if args.audit_titles or args.capture_library_catalog or args.scan_library or args.probe_album_catalog or args.probe_song_catalog or args.probe_genre_catalog or args.format or args.url or args.repair_library or args.apply or args.metadata_only or args.album_artist or args.album_title or args.cookies: parser.error('Titelvalidierung ist ein separater Modus')
        if not 2<=len(args.validate_titles)<=8: parser.error('Zwei bis acht Test-Playlists erforderlich')
        return validate_display_titles_report(args.validate_titles)
    if args.audit_titles:
        if args.capture_library_catalog or args.scan_library or args.probe_album_catalog or args.probe_song_catalog or args.probe_genre_catalog or args.format or args.url or args.repair_library or args.apply or args.metadata_only or args.album_artist or args.album_title or args.cookies: parser.error('Titel-Audit ist ein separater Modus')
        return audit_display_titles_report()
    if args.capture_library_catalog:
        if args.scan_library or args.probe_album_catalog or args.probe_song_catalog or args.probe_genre_catalog or args.format or args.url or args.repair_library or args.apply or args.metadata_only or args.album_artist or args.album_title or args.cookies: parser.error('Katalogcapture ist ein separater Modus')
        return capture_library_catalog(args.capture_library_catalog)
    if args.scan_library:
        if args.probe_album_catalog or args.probe_song_catalog or args.probe_genre_catalog or args.format or args.url or args.repair_library or args.apply or args.metadata_only or args.album_artist or args.album_title or args.cookies: parser.error('Scan ist ein separater Modus')
        return scan_library_report()
    if args.probe_album_catalog:
        if args.probe_song_catalog or args.probe_genre_catalog or args.format or args.url or args.repair_library or args.apply or args.metadata_only or args.album_artist or args.album_title or args.cookies: parser.error('Probe ist ein separater Modus')
        return probe_album_catalog(args.probe_album_catalog)
    if args.probe_genre_catalog:
        if args.probe_song_catalog or args.format or args.url or args.repair_library or args.apply or args.metadata_only or args.album_artist or args.album_title or args.cookies: parser.error('Probe ist ein separater Modus')
        return probe_genre_catalog(args.probe_genre_catalog)
    if args.probe_song_catalog:
        if args.format or args.url or args.repair_library or args.apply or args.metadata_only or args.album_artist or args.album_title or args.cookies: parser.error('Probe ist ein separater Modus')
        return probe_song_catalog(args.probe_song_catalog)
    if args.repair_library:
        if args.format or args.url or args.cookies or args.metadata_only or args.album_artist or args.album_title: parser.error('--repair-library ist ein separater Modus')
        return repair_library(args.apply)
    if args.apply or not args.format or not args.url: parser.error('Format und URL erforderlich; --apply nur mit --repair-library')
    url=args.url
    if not url.startswith('https://'): url=base64.b64decode(url,validate=True).decode('utf-8')
    return run_with_diagnostics(args.format,url,args.metadata_only,args.album_artist,args.album_title,args.cookies)

if __name__=='__main__':
    try: sys.exit(main())
    except KeyboardInterrupt:
        print('\nAbgebrochen. Bereits gespeicherte Dateien bleiben erhalten.'); sys.exit(130)
    except Exception as exc:
        print('FEHLER:',exc); sys.exit(1)
