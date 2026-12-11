"""Backfill one SubmissionAuthor (the submitter) onto every existing submission.

Multi-author support (Stage 1) adds the SubmissionAuthor byline list. Existing
submissions have none, so seed each with its submitting author as author #1,
marked corresponding and confirmed. New co-authors are added from the UI.
"""
from django.db import migrations
from django.utils import timezone


def backfill(apps, schema_editor):
    Submission = apps.get_model('submissions', 'Submission')
    SubmissionAuthor = apps.get_model('submissions', 'SubmissionAuthor')
    now = timezone.now()
    to_create = []
    for sub in Submission.objects.select_related('author').all():
        if sub.authorships.exists():
            continue
        author = sub.author
        full_name = (f'{author.first_name} {author.last_name}'.strip()
                     or author.email) if author else ''
        to_create.append(SubmissionAuthor(
            submission=sub,
            user=author,
            full_name=full_name,
            email=getattr(author, 'email', '') or '',
            orcid=getattr(author, 'orcid_id', '') or '',
            order=0,
            is_corresponding=True,
            confirmation_status='accepted',
            confirmed_at=now,
        ))
    if to_create:
        SubmissionAuthor.objects.bulk_create(to_create)


def unbackfill(apps, schema_editor):
    # Non-destructive reverse: drop only the auto-seeded submitter rows.
    SubmissionAuthor = apps.get_model('submissions', 'SubmissionAuthor')
    SubmissionAuthor.objects.filter(order=0, is_corresponding=True,
                                    confirmation_status='accepted').delete()


class Migration(migrations.Migration):

    dependencies = [
        ('submissions', '0008_submissionauthor'),
    ]

    operations = [
        migrations.RunPython(backfill, unbackfill),
    ]
