"""Pre-submission completeness check for LaTeX manuscripts.

Parses a revision's uploaded ``.tex`` for the media files it references
(``\\ARJfigure`` / ``\\ARJlogo`` / ``\\ARJvideo`` / ``\\ARJaudio``) and whether
it expects a bibliography, then compares against the assets actually uploaded on
that revision. Used to warn authors (Step 3) and guard submission (Step 4) so an
incomplete package — the classic "I only uploaded the .tex" — is caught before
it reaches the editors instead of rendering with broken figures and bare cite
keys.

Filename matching mirrors the renderer (exact, then case-insensitive). Only the
primary media filename (the macro's first argument) is checked — captions,
labels and optional poster/transcript arguments are intentionally ignored to
avoid false positives.
"""
import re

# First {} argument of each media macro is the referenced filename; an optional
# [label] may precede it.
_FIG_RE = re.compile(r'\\ARJ(?:figure|logo)(?:\[[^\]]*\])?\s*\{([^}]*)\}')
_VID_RE = re.compile(r'\\ARJvideo(?:\[[^\]]*\])?\s*\{([^}]*)\}')
_AUD_RE = re.compile(r'\\ARJaudio(?:\[[^\]]*\])?\s*\{([^}]*)\}')
_BIB_RE = re.compile(r'\\(?:bibliography|addbibresource)\s*\{([^}]*)\}')
_CITE_RE = re.compile(r'\\(?:cite|citep|citet|citeauthor|citeyear|parencite|textcite|autocite)\b')


def referenced_media(tex_source):
    """Return the set of media filenames a manuscript references."""
    names = set()
    for rx in (_FIG_RE, _VID_RE, _AUD_RE):
        for m in rx.finditer(tex_source):
            fn = m.group(1).strip()
            if fn:
                names.add(fn)
    return names


def check_missing_assets(revision):
    """Return a report of referenced-but-missing files for a LaTeX revision.

    Keys:
      applicable   — True only for a LaTeX revision with a manuscript file
      missing_media — sorted filenames referenced in the .tex but not uploaded
      bib_expected — the manuscript cites sources / declares a bibliography
      bib_uploaded — a .bib asset is present
      missing_bib  — bib_expected and not bib_uploaded
      has_issues   — any missing media or missing bib
    """
    from .models import RevisionSource
    result = {
        'applicable': False, 'missing_media': [],
        'bib_expected': False, 'bib_uploaded': False,
        'missing_bib': False, 'has_issues': False,
    }
    if (revision is None
            or revision.source_type != RevisionSource.LATEX
            or not revision.manuscript_file):
        return result
    try:
        with revision.manuscript_file.open('rb') as f:
            tex = f.read().decode('utf-8', errors='replace')
    except Exception:
        return result

    result['applicable'] = True
    uploaded = {a.original_filename for a in revision.assets.all() if a.original_filename}
    uploaded_lower = {n.lower() for n in uploaded}

    refs = referenced_media(tex)
    result['missing_media'] = sorted(
        fn for fn in refs if fn not in uploaded and fn.lower() not in uploaded_lower)

    result['bib_expected'] = bool(_BIB_RE.search(tex) or _CITE_RE.search(tex))
    result['bib_uploaded'] = any(n.lower().endswith('.bib') for n in uploaded)
    result['missing_bib'] = result['bib_expected'] and not result['bib_uploaded']

    result['has_issues'] = bool(result['missing_media']) or result['missing_bib']
    return result
