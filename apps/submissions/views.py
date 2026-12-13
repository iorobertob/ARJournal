from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.utils import timezone
from .models import (
    Submission, SubmissionRevision, SubmissionAsset, SubmissionStatus, RevisionSource,
)


@login_required
def dashboard(request):
    from apps.reviews.models import Review, ReviewStatus
    submissions = list(Submission.objects.filter(author=request.user).order_by('-created_at'))
    released_pks = set(
        Review.objects
        .filter(invitation__submission__in=submissions, status=ReviewStatus.RELEASED)
        .values_list('invitation__submission_id', flat=True)
    )
    for sub in submissions:
        sub.has_released_reviews = sub.pk in released_pks
    return render(request, 'author/dashboard.html', {'submissions': submissions})


@login_required
def new_submission_step1(request):
    """Step 1: Article type and basic metadata."""
    if request.method == 'POST':
        sub = Submission.objects.create(
            author=request.user,
            title=request.POST['title'],
            subtitle=request.POST.get('subtitle', ''),
            article_type=request.POST['article_type'],
            abstract=request.POST.get('abstract', ''),
            cover_letter=request.POST.get('cover_letter', ''),
        )
        kw = request.POST.get('keywords', '')
        sub.keywords = [k.strip() for k in kw.replace(';', ',').split(',') if k.strip()]
        sub.cover_caption = request.POST.get('cover_caption', '')
        if request.FILES.get('cover_image'):
            sub.cover_image = request.FILES['cover_image']
        sub.save()
        if request.FILES.get('cover_image'):
            _generate_cover_derivatives(sub)
        return redirect('submission_step2', pk=sub.pk)
    from apps.journal.models import ArticleType
    return render(request, 'author/submit_step1.html', {'article_types': ArticleType.choices})


@login_required
def edit_submission_metadata(request, pk):
    """Edit article details for an existing submission (available at any wizard step)."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    next_url = request.GET.get('next') or ''

    if request.method == 'POST':
        next_url = request.POST.get('next', '')
        sub.title = request.POST.get('title', sub.title).strip() or sub.title
        sub.subtitle = request.POST.get('subtitle', '').strip()
        sub.article_type = request.POST.get('article_type', sub.article_type)
        sub.abstract = request.POST.get('abstract', sub.abstract).strip()
        kw = request.POST.get('keywords', '')
        sub.keywords = [k.strip() for k in kw.replace(';', ',').split(',') if k.strip()]
        sub.cover_letter = request.POST.get('cover_letter', sub.cover_letter)
        sub.cover_caption = request.POST.get('cover_caption', sub.cover_caption)
        if request.FILES.get('cover_image'):
            sub.cover_image = request.FILES['cover_image']
        sub.save(update_fields=['title', 'subtitle', 'article_type', 'abstract', 'keywords',
                                'cover_letter', 'cover_image', 'cover_caption', 'updated_at'])
        if request.FILES.get('cover_image'):
            _generate_cover_derivatives(sub)
        if next_url:
            return redirect(next_url)
        return redirect('submission_step2', pk=sub.pk)

    from apps.journal.models import ArticleType
    return render(request, 'author/submit_step1.html', {
        'submission': sub,
        'article_types': ArticleType.choices,
        'next': next_url,
        'editing': True,
    })


@login_required
def new_submission_step2(request, pk):
    """Step 2: Choose authoring path (LaTeX upload or WYSIWYG editor)."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    if request.method == 'POST' and request.FILES.get('manuscript'):
        rev, created = SubmissionRevision.objects.get_or_create(
            submission=sub,
            version=1,
            defaults={
                'manuscript_file': request.FILES['manuscript'],
                'source_type': RevisionSource.LATEX,
            },
        )
        if not created:
            rev.manuscript_file = request.FILES['manuscript']
            rev.source_type = RevisionSource.LATEX
            rev.save(update_fields=['manuscript_file', 'source_type'])
        return redirect('submission_step3', pk=sub.pk, rev=rev.pk)
    return render(request, 'author/submit_step2.html', {'submission': sub})


@login_required
def new_submission_step3(request, pk, rev):
    """Step 3: Upload media assets (LaTeX path only — WYSIWYG skips to step 4)."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    revision = get_object_or_404(SubmissionRevision, pk=rev, submission=sub)

    if revision.source_type == RevisionSource.WYSIWYG:
        return redirect('submission_step4', pk=sub.pk, rev=revision.pk)

    if request.method == 'POST':
        for f in request.FILES.getlist('assets'):
            _upsert_asset(revision, f)
        if request.POST.get('done'):
            return redirect('submission_step4', pk=sub.pk, rev=revision.pk)
    assets = revision.assets.all()
    from .manuscript_check import check_missing_assets
    return render(request, 'author/submit_step3.html', {
        'submission': sub, 'revision': revision, 'assets': assets,
        'asset_check': check_missing_assets(revision),
    })


def _guess_kind(mime, filename=''):
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if ext in ('bib', 'tex', 'pdf', 'doc', 'docx', 'txt', 'csv', 'zip'):
        return 'supplementary'
    if mime.startswith('image/'):
        return 'image'
    if mime.startswith('video/'):
        return 'video'
    if mime.startswith('audio/'):
        return 'audio'
    return 'supplementary'


def _generate_cover_derivatives(sub):
    """Queue hero-sized responsive derivatives for a submission's cover image.

    Dispatched to the `transcode` queue so the WebP encoding + storage I/O never
    blocks the request (async in prod, eager/inline in dev). Best-effort — the
    original cover is always the fallback until derivatives land.
    """
    if not sub.cover_image:
        return
    try:
        from apps.production.views import _dispatch_task
        from apps.production.tasks import generate_submission_cover_derivatives
        _dispatch_task(generate_submission_cover_derivatives, sub.pk)
    except Exception:
        pass


def _upsert_asset(revision, f):
    """
    Create or replace a SubmissionAsset for an uploaded file.

    Size is read from the storage backend after the file is saved — this is
    more reliable than f.size, which some browsers/OS report as 0.
    """
    kind = _guess_kind(f.content_type, f.name)
    existing = revision.assets.filter(original_filename=f.name).first()
    if existing:
        existing.file = f
        existing.kind = kind
        existing.mime_type = f.content_type
        existing.save()
        asset = existing
    else:
        asset = SubmissionAsset.objects.create(
            revision=revision,
            kind=kind,
            file=f,
            original_filename=f.name,
            mime_type=f.content_type,
        )
    # Read size from storage after the file is fully written to disk.
    try:
        asset.size_bytes = asset.file.size
        asset.save(update_fields=['size_bytes'])
    except Exception:
        pass
    # Generate responsive derivatives + record dimensions for image assets.
    if asset.kind == 'image':
        try:
            from apps.submissions.imaging import generate_derivatives
            info = generate_derivatives(asset.file)
            if info:
                asset.role = info.get('role', '')
                asset.intrinsic_width = info.get('intrinsic_width')
                asset.intrinsic_height = info.get('intrinsic_height')
                asset.derivatives = info.get('derivatives', {})
                asset.save(update_fields=['role', 'intrinsic_width',
                                          'intrinsic_height', 'derivatives'])
        except Exception:
            pass
    # Transcode video/audio to protected HLS (async on the transcode queue).
    elif asset.kind in ('video', 'audio'):
        from django.conf import settings as _settings
        if getattr(_settings, 'MEDIA_STREAMING_ENABLED', True):
            try:
                # NB: SubmissionAsset is imported at module level. A local import
                # here would make it a function-local name for all of _upsert_asset
                # and break the image branch's SubmissionAsset.objects.create above
                # with UnboundLocalError.
                asset.hls_status = SubmissionAsset.HLS_PENDING
                asset.save(update_fields=['hls_status'])
                from apps.production.views import _dispatch_task
                from apps.production.tasks import transcode_asset
                _dispatch_task(transcode_asset, asset.pk)
            except Exception:
                pass
    return asset


def _copy_assets(src_revision, dst_revision):
    """Copy every asset from one revision to another so authors only re-upload
    what actually changed between versions.

    The underlying file is shared by storage path (no physical re-copy), and
    image/HLS derivative metadata is carried over so previously-processed media
    keeps rendering and streaming without re-transcoding. Returns a map of
    ``{source_asset_pk: new_asset}`` so callers can remap references that embed
    an asset's primary key (e.g. WYSIWYG figure/media blocks).
    """
    pk_map = {}
    for old_asset in src_revision.assets.all():
        new_asset = SubmissionAsset.objects.create(
            revision=dst_revision,
            kind=old_asset.kind,
            file=old_asset.file.name,
            original_filename=old_asset.original_filename,
            mime_type=old_asset.mime_type,
            caption=old_asset.caption,
            alt_text=old_asset.alt_text,
            rights_cleared=old_asset.rights_cleared,
            role=old_asset.role,
            intrinsic_width=old_asset.intrinsic_width,
            intrinsic_height=old_asset.intrinsic_height,
            derivatives=old_asset.derivatives,
            hls_status=old_asset.hls_status,
            hls_master=old_asset.hls_master,
            duration_seconds=old_asset.duration_seconds,
        )
        # Resolve size from storage (old records may have size_bytes=0).
        try:
            new_asset.size_bytes = new_asset.file.size
            new_asset.save(update_fields=['size_bytes'])
        except Exception:
            pass
        pk_map[old_asset.pk] = new_asset
    return pk_map


@login_required
def new_submission_step4(request, pk, rev):
    """Step 4: Declarations and submit."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    revision = get_object_or_404(SubmissionRevision, pk=rev, submission=sub)
    from .manuscript_check import check_missing_assets
    if request.method == 'POST':
        # Completeness guard: if the manuscript references files that were never
        # uploaded (figures / media / .bib), don't let the author submit an
        # incomplete package unknowingly. They can still proceed by explicitly
        # acknowledging — this warns, it doesn't trap.
        check = check_missing_assets(revision)
        if check['has_issues'] and not request.POST.get('acknowledge_missing'):
            # Echo the typed declarations back without persisting them.
            sub.funding_statement = request.POST.get('funding', sub.funding_statement)
            sub.conflict_of_interest = request.POST.get('conflict_of_interest', sub.conflict_of_interest)
            sub.ai_use_statement = request.POST.get('ai_use_statement', sub.ai_use_statement)
            messages.error(request,
                'Some files your manuscript references have not been uploaded. '
                'Please add them on the Media & References step, or tick the box below to submit without them.')
            return render(request, 'author/submit_step4.html', {
                'submission': sub, 'revision': revision, 'asset_check': check,
            })
        sub.funding_statement = request.POST.get('funding', sub.funding_statement)
        sub.conflict_of_interest = request.POST.get('conflict_of_interest', sub.conflict_of_interest)
        sub.ai_use_statement = request.POST.get('ai_use_statement', sub.ai_use_statement)
        sub.originality_confirmed = bool(request.POST.get('originality_confirmed'))
        sub.status = SubmissionStatus.SUBMITTED
        sub.submission_date = timezone.now()
        sub.save()
        revision.status = 'submitted'
        revision.submitted_at = timezone.now()
        revision.save()
        from apps.notifications.tasks import notify_submission_received, notify_editors_new_submission
        notify_submission_received(sub.pk)
        notify_editors_new_submission(sub.pk)
        messages.success(request, 'Submission received! You will receive a confirmation email.')
        return redirect('author_dashboard')
    return render(request, 'author/submit_step4.html', {
        'submission': sub, 'revision': revision,
        'asset_check': check_missing_assets(revision),
    })


@login_required
def submission_detail(request, pk):
    sub = get_object_or_404(Submission, pk=pk)
    if sub.author != request.user and not request.user.has_editorial_access():
        return render(request, '403.html', {'message': 'You do not have access to this submission.'}, status=403)
    revisions = sub.revisions.all()
    decisions = sub.editorial_decisions.order_by('round')
    from apps.reviews.models import Review, ReviewStatus
    released_reviews = (
        Review.objects
        .filter(invitation__submission=sub, status=ReviewStatus.RELEASED)
        .prefetch_related('annotations')
        .order_by('submitted_at')
    )
    return render(request, 'author/submission_detail.html', {
        'submission': sub,
        'revisions': revisions,
        'decisions': decisions,
        'can_resubmit': sub.status == SubmissionStatus.REVISION_REQUESTED,
        'returned_from_screening': sub.is_returned_to_author,
        'released_reviews': released_reviews,
    })


@login_required
def article_preview(request, pk):
    """Author-facing read-only preview: how the submission will look once published.

    Scoped to the submission's own author (editorial users may also view). It
    renders the same canonical document as the public article page — built on
    demand for BOTH uploaded .tex and WYSIWYG submissions — so authors can proof
    layout, citations and the auto-generated reference list before finalizing.

    Deliberately offers NO PDF or file download: an unapproved manuscript must
    never leave the platform as a shareable file. Login + ownership only.
    """
    submission = get_object_or_404(Submission, pk=pk)
    if submission.author != request.user and not request.user.has_editorial_access():
        return render(request, '403.html',
                      {'message': 'You do not have access to this submission.'}, status=403)

    revision = submission.get_current_revision()
    canonical_doc_obj = None
    preview_error = None
    if revision:
        try:
            canonical_doc_obj = revision.canonical_document
        except Exception:
            canonical_doc_obj = None
        if canonical_doc_obj is None:
            # Build the canonical document on demand (handles .tex and WYSIWYG).
            try:
                from apps.production.tasks import ingest_submission
                ingest_submission(revision.pk)
                revision.refresh_from_db()
                try:
                    canonical_doc_obj = revision.canonical_document
                except Exception:
                    canonical_doc_obj = None
            except Exception as e:
                preview_error = str(e)

    article_html = None
    toc = []
    if canonical_doc_obj:
        from apps.documents.renderers.html_renderer import render_html, build_toc
        try:
            article_html = render_html(canonical_doc_obj.data, revision=revision,
                                       reviewer_mode=False)
            toc = build_toc(canonical_doc_obj.data)
        except Exception as e:
            preview_error = preview_error or str(e)

    return render(request, 'author/article_preview.html', {
        'submission': submission,
        'revision': revision,
        'article_html': article_html,
        'toc': toc,
        'preview_error': preview_error,
    })


def _invite_coauthor(request, author):
    """Send (or resend) the authorship-confirmation email and mark the co-author
    PENDING. Non-fatal: a mail failure is surfaced as a warning and leaves the
    row in place, keeping author management non-blocking."""
    from .models import AuthorConfirmationStatus
    try:
        from apps.notifications.tasks import notify_coauthor_invitation
        notify_coauthor_invitation(author.pk)
        author.confirmation_status = AuthorConfirmationStatus.PENDING
        author.save(update_fields=['confirmation_status', 'updated_at'])
        return True
    except Exception:
        messages.warning(request,
            f'Could not send the invitation to {author.email} right now — '
            'use "Resend invitation" to try again later.')
        return False


@login_required
def manage_authors(request, pk):
    """Stage 1 of multi-author support: the submitter manages the byline list of
    co-authors (``SubmissionAuthor`` rows) on their own submission.

    Owner-only. A co-author can be linked to an existing account (matched by
    email) or stored as external details (name / email / affiliation / ORCID).
    The invite/accept confirmation flow is a later stage — here a linked account
    is marked PENDING and an external entry UNREGISTERED. The byline render,
    Crossref deposit and blind-review redaction that will consume this list also
    come later, so editing it does not yet change the public article.
    """
    from django.contrib.auth import get_user_model
    from .models import SubmissionAuthor, AuthorConfirmationStatus
    User = get_user_model()

    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    editable = (sub.status in {SubmissionStatus.DRAFT, SubmissionStatus.REVISION_REQUESTED}
                or sub.is_returned_to_author)

    # Guarantee the submitter is on the byline (migration backfills existing
    # submissions; this covers ones created afterwards or via other paths).
    if not sub.authorships.exists():
        SubmissionAuthor.objects.create(
            submission=sub, user=sub.author,
            full_name=sub.author.display_name, email=sub.author.email,
            order=0, is_corresponding=True,
            confirmation_status=AuthorConfirmationStatus.ACCEPTED,
            confirmed_at=timezone.now(),
        )

    if request.method == 'POST':
        if not editable:
            messages.error(request, 'The author list can only be edited while the submission is a draft or under revision.')
            return redirect('manage_authors', pk=sub.pk)
        action = request.POST.get('action', '')
        if action == 'add':
            full_name = request.POST.get('full_name', '').strip()
            email = request.POST.get('email', '').strip()
            affiliation = request.POST.get('affiliation', '').strip()
            orcid = request.POST.get('orcid', '').strip()
            if not (full_name or email):
                messages.error(request, 'Enter at least a name or an email for the co-author.')
            else:
                linked = User.objects.filter(email__iexact=email).first() if email else None
                existing_orders = list(sub.authorships.values_list('order', flat=True))
                next_order = (max(existing_orders) + 1) if existing_orders else 0
                new_author = SubmissionAuthor.objects.create(
                    submission=sub,
                    user=linked,
                    full_name=full_name or (linked.display_name if linked else ''),
                    email=email,
                    affiliation=affiliation,
                    orcid=orcid or (linked.orcid_id if linked else ''),
                    order=next_order,
                    confirmation_status=AuthorConfirmationStatus.UNREGISTERED,
                )
                label = full_name or email
                if email and _invite_coauthor(request, new_author):
                    messages.success(request, f'Added {label} and emailed them to confirm authorship.')
                elif email:
                    messages.success(request, f'Added {label}.')
                else:
                    messages.success(request, f'Added {label}. Add an email to invite them to confirm authorship.')
        elif action == 'remove':
            a = sub.authorships.filter(pk=request.POST.get('author_id')).first()
            if a and a.user_id == sub.author_id:
                messages.error(request, 'The submitting author cannot be removed from the byline.')
            elif a:
                a.delete()
                messages.success(request, 'Co-author removed.')
        elif action in ('move_up', 'move_down'):
            a_id = request.POST.get('author_id')
            ordered = list(sub.authorships.all())
            idx = next((i for i, x in enumerate(ordered) if str(x.pk) == str(a_id)), None)
            if idx is not None:
                target = idx - 1 if action == 'move_up' else idx + 1
                if 0 <= target < len(ordered):
                    ordered[idx], ordered[target] = ordered[target], ordered[idx]
                    for i, x in enumerate(ordered):
                        if x.order != i:
                            x.order = i
                            x.save(update_fields=['order', 'updated_at'])
        elif action == 'set_corresponding':
            a = sub.authorships.filter(pk=request.POST.get('author_id')).first()
            if a:
                sub.authorships.update(is_corresponding=False)
                a.is_corresponding = True
                a.save(update_fields=['is_corresponding', 'updated_at'])
        elif action == 'invite':
            a = sub.authorships.filter(pk=request.POST.get('author_id')).first()
            if a and a.email and _invite_coauthor(request, a):
                messages.success(request, f'Invitation sent to {a.email}.')
            elif a and not a.email:
                messages.error(request, 'Add an email for this co-author before inviting them.')
        return redirect('manage_authors', pk=sub.pk)

    return render(request, 'author/authors.html', {
        'submission': sub,
        'authors': sub.authorships.select_related('user').all(),
        'can_edit': editable,
    })


def confirm_coauthor(request, token):
    """Public, token-based authorship confirmation for a listed co-author.

    No login required — many co-authors have no account. Discloses only the
    article title and who listed them. Non-blocking: the accept/decline response
    is recorded but never gates the submission.
    """
    from .models import SubmissionAuthor, AuthorConfirmationStatus
    author = get_object_or_404(
        SubmissionAuthor.objects.select_related('submission', 'submission__author'),
        confirmation_token=token)

    if request.method == 'POST':
        decision = request.POST.get('decision')
        if decision in ('accept', 'decline'):
            author.confirmation_status = (AuthorConfirmationStatus.ACCEPTED if decision == 'accept'
                                          else AuthorConfirmationStatus.DECLINED)
            author.confirmed_at = timezone.now()
            author.save(update_fields=['confirmation_status', 'confirmed_at', 'updated_at'])
        return redirect('confirm_coauthor', token=token)

    sub = author.submission
    return render(request, 'author/confirm_coauthor.html', {
        'author': author,
        'submission': sub,
        'submitter': sub.author.display_name if sub.author_id else 'the submitting author',
    })


# ── Resubmission wizard ───────────────────────────────────────────────────────

_RESUBMITTABLE = {SubmissionStatus.REVISION_REQUESTED}


def _authored_in_editor(sub):
    """True when the manuscript's most recent revision was written in the WYSIWYG
    editor — such submissions are revised in the editor, not via a .tex upload."""
    latest = sub.revisions.order_by('-version').first()
    return bool(latest and latest.source_type == RevisionSource.WYSIWYG)


@login_required
def resubmit_step1(request, pk):
    """Resubmission step 1: upload revised manuscript + optional response letter."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    if sub.status not in _RESUBMITTABLE:
        messages.error(request, 'This submission is not currently open for revision.')
        return redirect('submission_detail', pk=pk)

    # Manuscripts written in the online editor are revised in the editor, not
    # by uploading a replacement .tex file.
    if _authored_in_editor(sub):
        return redirect('resubmit_wysiwyg_editor', pk=sub.pk)

    last_decision = sub.editorial_decisions.order_by('-round').first()

    if request.method == 'POST':
        if not request.FILES.get('manuscript'):
            messages.error(request, 'Please upload your revised manuscript (.tex).')
            return render(request, 'author/resubmit_step1.html', {
                'submission': sub, 'decision': last_decision,
            })
        current_version = sub.revisions.order_by('-version').first()
        next_version = (current_version.version if current_version else 0) + 1
        rev = SubmissionRevision.objects.create(
            submission=sub,
            version=next_version,
            manuscript_file=request.FILES['manuscript'],
            notes=request.POST.get('notes', ''),
            status='draft',
        )
        if request.FILES.get('response_letter'):
            rev.response_letter = request.FILES['response_letter']
            rev.save()
        kw = request.POST.get('keywords', '')
        updated_kw = [k.strip() for k in kw.replace(';', ',').split(',') if k.strip()]
        if updated_kw != (sub.keywords or []):
            sub.keywords = updated_kw
            sub.save(update_fields=['keywords'])
        # Copy assets from the previous revision so authors only re-upload what changed.
        if current_version:
            _copy_assets(current_version, rev)
        return redirect('resubmit_step2', pk=sub.pk, rev=rev.pk)

    return render(request, 'author/resubmit_step1.html', {
        'submission': sub,
        'decision': last_decision,
    })


@login_required
def resubmit_step2(request, pk, rev):
    """Resubmission step 2: upload media assets."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    revision = get_object_or_404(SubmissionRevision, pk=rev, submission=sub)
    if sub.status not in _RESUBMITTABLE:
        messages.error(request, 'This submission is not currently open for revision.')
        return redirect('submission_detail', pk=pk)

    if request.method == 'POST':
        for f in request.FILES.getlist('assets'):
            _upsert_asset(revision, f)
        if request.POST.get('done'):
            return redirect('resubmit_step3', pk=sub.pk, rev=revision.pk)

    assets = revision.assets.all()
    return render(request, 'author/resubmit_step2.html', {
        'submission': sub,
        'revision': revision,
        'assets': assets,
    })


@login_required
def resubmit_step3(request, pk, rev):
    """Resubmission step 3: confirm and submit the revision."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    revision = get_object_or_404(SubmissionRevision, pk=rev, submission=sub)
    if sub.status not in _RESUBMITTABLE:
        messages.error(request, 'This submission is not currently open for revision.')
        return redirect('submission_detail', pk=pk)

    if request.method == 'POST':
        sub.status = SubmissionStatus.REVISED
        sub.save()
        revision.status = 'submitted'
        revision.submitted_at = timezone.now()
        revision.save()
        from apps.notifications.tasks import notify_revision_submitted
        notify_revision_submitted(revision.pk)
        messages.success(request, 'Your revision has been submitted. The editorial team will be in touch.')
        return redirect('author_dashboard')

    return render(request, 'author/resubmit_step3.html', {
        'submission': sub,
        'revision': revision,
        'assets': revision.assets.all(),
    })


@login_required
def resubmit_after_screening(request, pk):
    """Single-step resubmission after a failed technical screening check."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    if not sub.is_returned_to_author:
        messages.error(request, 'This submission is not currently awaiting a correction.')
        return redirect('submission_detail', pk=pk)

    # Manuscripts written in the online editor are corrected in the editor.
    if _authored_in_editor(sub):
        return redirect('resubmit_wysiwyg_editor', pk=sub.pk)

    screening = sub.screening_checks.filter(result='return_to_author').order_by('-checked_at').first()

    if request.method == 'POST':
        if not request.FILES.get('manuscript'):
            messages.error(request, 'Please upload your corrected manuscript (.tex).')
            return render(request, 'author/resubmit_screening.html', {
                'submission': sub, 'screening': screening,
            })
        current_version = sub.revisions.order_by('-version').first()
        next_version = (current_version.version if current_version else 0) + 1
        rev = SubmissionRevision.objects.create(
            submission=sub,
            version=next_version,
            manuscript_file=request.FILES['manuscript'],
            notes=request.POST.get('notes', ''),
            status='submitted',
            submitted_at=timezone.now(),
        )
        # Copy assets from previous revision — author only needs to replace what changed
        if current_version:
            _copy_assets(current_version, rev)
        sub.status = SubmissionStatus.SUBMITTED
        sub.submission_date = timezone.now()
        sub.save()
        from apps.notifications.tasks import notify_screening_resubmission
        notify_screening_resubmission(rev.pk)
        messages.success(request, 'Corrected manuscript submitted. The editorial team will be in touch.')
        return redirect('author_dashboard')

    return render(request, 'author/resubmit_screening.html', {
        'submission': sub,
        'screening': screening,
    })


_NOT_DELETABLE = {SubmissionStatus.PUBLISHED, SubmissionStatus.IN_PRODUCTION}


@login_required
def delete_submission(request, pk):
    """Author self-service delete/withdraw for draft and unpublished submissions."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    if sub.status in _NOT_DELETABLE:
        messages.error(request, 'Published submissions cannot be deleted.')
        return redirect('submission_detail', pk=pk)

    is_draft = sub.status == SubmissionStatus.DRAFT

    if request.method == 'POST':
        if request.POST.get('confirm') != 'DELETE':
            messages.error(request, 'Type DELETE exactly to confirm.')
            return redirect('delete_submission', pk=pk)
        # Capture data before deletion so the notification task can use it.
        _title = sub.title
        _author_name = sub.author.display_name
        _author_email = sub.author.email
        sub.delete()
        if is_draft:
            messages.success(request, 'Draft deleted.')
        else:
            messages.success(request, 'Submission withdrawn and deleted.')
            from apps.notifications.tasks import notify_editors_submission_withdrawn
            notify_editors_submission_withdrawn(_title, _author_name, _author_email)
        return redirect('author_dashboard')

    return render(request, 'author/delete_submission.html', {
        'submission': sub,
        'is_draft': is_draft,
    })


@login_required
def delete_revision_asset(request, pk, rev, asset_pk):
    """Remove a single asset from a draft revision (POST only)."""
    sub = get_object_or_404(Submission, pk=pk, author=request.user)
    revision = get_object_or_404(SubmissionRevision, pk=rev, submission=sub, status='draft')
    asset = get_object_or_404(SubmissionAsset, pk=asset_pk, revision=revision)
    asset.delete()
    # Return to whichever step the user came from
    next_url = request.POST.get('next') or request.GET.get('next', '')
    if next_url:
        return redirect(next_url)
    # Fallback: initial step3 or resubmit step2 depending on revision version
    if revision.version == 1:
        return redirect('submission_step3', pk=sub.pk, rev=rev)
    return redirect('resubmit_step2', pk=sub.pk, rev=rev)
