from bodhan_dub.glossary import Glossary


def test_english_side_hint_order_is_stable():
    glossary = Glossary(terms=["Zebra", "alpha", "Beta"])

    first = glossary.english_side("ALPHA beta ZEBRA")
    second = glossary.english_side("ALPHA beta ZEBRA")

    assert first == second
    assert "alpha, Beta, Zebra" in first
