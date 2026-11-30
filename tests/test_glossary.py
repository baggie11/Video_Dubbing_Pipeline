from bodhan_dub.glossary import Glossary


def test_relevant_terms_preserve_transcript_order():
    glossary = Glossary(terms=["Zebra", "alpha", "Beta"])

    first = glossary.relevant_terms("ALPHA beta ZEBRA")
    second = glossary.relevant_terms("ALPHA beta ZEBRA")

    assert first == second == ["Zebra", "alpha", "Beta"]
