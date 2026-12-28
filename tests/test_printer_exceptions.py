"""Known exception coverage without confusing a detector error with runout."""

from sentinel.printer.exceptions import EXCEPTION_NAMES, exception_name


def test_known_cc2_codes_and_unknown_fallback():
    for code in [1265, 1266, 1267, 2002, 2003]:
        assert "Unknown" not in exception_name(code)
    assert "Runout" not in exception_name(1265)
    assert "Filament Detection Failed" in exception_name(1265)
    assert "Filter" in exception_name(109)
    assert "Cover Detached" in exception_name(707)
    assert exception_name(99999) == "Unknown printer error"
    assert len(EXCEPTION_NAMES) >= 60
