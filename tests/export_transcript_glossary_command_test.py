import json
from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from cast.management.commands import import_transcript_glossary as importer
from cast.models import TranscriptGlossaryTerm
from tests.factories import PodcastFactory
from tests.import_transcript_glossary_command_helpers import run


def export(identifier, **kwargs):
    output = StringIO()
    call_command("export_transcript_glossary", identifier, stdout=output, **kwargs)
    return output.getvalue()


@pytest.mark.django_db
@pytest.mark.parametrize("include_notes", [False, True])
def test_export_import_round_trip(podcast, site, user, tmp_path, include_notes):
    target = PodcastFactory(owner=user, title="Target", slug="target", parent=site.root_page)
    unrelated = TranscriptGlossaryTerm.objects.create(podcast=target, term="Other", notes="target only")
    for term, variants in [("Übermut", "Übahmut\nIbermut"), ("Föhn", "")]:
        TranscriptGlossaryTerm.objects.create(podcast=podcast, term=term, variants=variants, notes="intern")

    text = export(str(podcast.pk) if include_notes else podcast.slug, include_notes=include_notes)
    entries = [{"term": "Föhn", "variants": []}, {"term": "Übermut", "variants": ["Ibermut", "Übahmut"]}]
    if include_notes:
        for entry in entries:
            entry["notes"] = "intern"
    assert json.loads(text) == entries
    path = tmp_path / "glossary.json"
    path.write_text(text, encoding="utf-8")
    summary, errors = run(str(target.pk), str(path))
    assert "created=2 updated=0 unchanged=0 skipped=0" in summary and not errors
    assert list(
        target.transcript_glossary_terms.exclude(pk=unrelated.pk).values_list("term", "variants", "notes")
    ) == [
        ("Föhn", "", "intern" if include_notes else ""),
        ("Übermut", "Ibermut\nÜbahmut", "intern" if include_notes else ""),
    ]
    unrelated.refresh_from_db()
    assert unrelated.notes == "target only"
    assert export(podcast.slug, include_notes=include_notes) == text


@pytest.mark.django_db
def test_ambiguous_slug(podcast, user):
    PodcastFactory(owner=user, title="Twin", slug=podcast.slug, parent=podcast)
    with pytest.raises(CommandError, match="Several podcasts"):
        export(podcast.slug)
    assert export(str(podcast.pk)) == "[]\n"


@pytest.mark.django_db
def test_limits_include_json_framing(podcast, monkeypatch):
    TranscriptGlossaryTerm.objects.create(podcast=podcast, term="Größe")
    text = export(podcast.slug)
    output = StringIO()
    monkeypatch.setattr(importer, "MAX_INPUT_BYTES", len(text.encode()))
    assert export(podcast.slug) == text
    monkeypatch.setattr(importer, "MAX_INPUT_BYTES", len(text.encode()) - 1)
    with pytest.raises(CommandError, match="bytes"):
        call_command("export_transcript_glossary", podcast.slug, stdout=output)
    monkeypatch.setattr(importer, "MAX_ENTRIES", 0)
    with pytest.raises(CommandError, match="entries"):
        call_command("export_transcript_glossary", podcast.slug, stdout=output)
    assert output.getvalue() == ""


@pytest.mark.django_db
@pytest.mark.parametrize(
    "fields, reason",
    [
        ({"term": ""}, "Glossary term"),
        ({"term": " "}, "Glossary term"),
        ({"term": "Two  Words"}, "whitespace in its term"),
        ({"term": "Two", "notes": "Nul\x00"}, "in its notes"),
    ],
)
def test_refuse_unimportable_rows(podcast, fields, reason):
    TranscriptGlossaryTerm.objects.create(podcast=podcast, **fields)
    with pytest.raises(CommandError, match=reason):
        export(podcast.slug, include_notes=True)


@pytest.mark.django_db
def test_conflicting_source_terms_report_reason_before_output(podcast):
    TranscriptGlossaryTerm.objects.create(podcast=podcast, term="Alpaka", variants="Alpacca")
    TranscriptGlossaryTerm.objects.create(podcast=podcast, term="Alpacca")
    # The term "Alpacca" sorts first, so the variant on "Alpaka" fails validation.
    output = StringIO()
    with pytest.raises(CommandError, match='Glossary term .*: "Alpacca" is the term "Alpacca"'):
        call_command("export_transcript_glossary", podcast.slug, stdout=output)
    assert output.getvalue() == ""
