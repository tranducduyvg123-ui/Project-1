"""Chạy: python -m pytest test_pipeline.py (hoặc selftest trong app)."""
import pipeline as P

def test_voice_catalog_same_language():
    P.validate_voice_catalog()
    for lang in P.VOICES:
        for gender in ("female", "male"):
            for profile in P.VOICE_PROFILES:
                cand = P._voice_candidates(lang, gender, profile=profile)
                assert cand and all(v.startswith(P.VOICE_LOCALES[lang] + "-") for v in cand)
                assert all(P._voice_gender(lang, v) == gender for v in cand)

def test_unit_checks():
    assert "đạt" in P.run_unit_checks()
