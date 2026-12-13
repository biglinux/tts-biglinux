"""The voice list and the voice manager label a voice's gender the same way.

Expected genders come from each RHVoice voice's voice.info.
"""

import pytest

from services.voice_manager import guess_gender


@pytest.mark.parametrize(
    ("name", "gender"),
    [
        ("letícia", "female"),
        ("anna", "female"),
        ("tatiana", "female"),
        ("jas-ietka", "female"),
        ("evgeniy", "male"),
        ("mateo", "male"),
        ("umka", "female"),
        ("pt_BR-faber-medium", ""),
    ],
)
def test_voice_gender_from_name(name: str, gender: str) -> None:
    """Guards: regression: an unknown voice drawn as male in the voice list."""
    assert guess_gender(name) == gender
