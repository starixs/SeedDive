"""Ordinary text takes the same checks without unnecessary shell decoding."""

from freefall.safety import gate


def test_plain_input_is_not_decoded_but_still_checked(monkeypatch):
    def unexpected(*args):
        raise AssertionError("no quoted or escaped shell text to read")

    monkeypatch.setattr(gate, "ansi_c_strings", unexpected)
    monkeypatch.setattr(gate, "ansi_c_strings_v1", unexpected)
    for text in ("", "Send the meeting notes", "普通文本 ✨\n", "word" * 500):
        assert gate.normalize_for_deny(text) == text
    # A plain command must still reach the existing deny rule.
    assert gate.DENY_TEXT.search(gate.normalize_for_deny("sudo ls"))


def test_special_tokens_keep_the_original_decoding():
    assert gate.normalize_for_deny("'notes'") == "notes"
    assert gate.normalize_for_deny('"notes"') == "notes"
    assert gate.normalize_for_deny("hello$IFS" + "world") == "hello world"
    assert gate.normalize_for_deny(r"note\s") == "notes"


def test_plain_dollars_still_apply_the_common_rewrites(monkeypatch):
    def unexpected(*args):
        raise AssertionError("no dollar-quoted string to decode")

    monkeypatch.setattr(gate, "ansi_c_strings", unexpected)
    monkeypatch.setattr(gate, "ansi_c_strings_v1", unexpected)
    for text, expected in (
        ("cost $25 or $30", "cost $25 or $30"),
        ("$name and 'notes'", "$name and notes"),
        ('"$tag" and "notes"', '"$tag" and notes'),
        ("hello$IFS" + "world", "hello world"),
        ("one\\\ntwo", "one two"),
        (r"one\two", "onetwo"),
    ):
        assert gate.normalize_for_deny(text) == expected


def test_dollar_quotes_keep_the_same_distinct_readings(monkeypatch):
    decode = gate.ansi_c_strings
    calls = []

    def record(text, quotes, cut, legacy):
        calls.append((quotes, cut, legacy))
        return decode(text, quotes, cut, legacy)

    monkeypatch.setattr(gate, "ansi_c_strings", record)
    for text, expected, count in (
        ("$'notes'", ["notes"], 3),
        ('$"notes"', ["$notes", "notes"], 3),
        (r"$'one\0two'", ["one", "one_two"], 6),
        ("$'one\0two'", ["$'one\0two'", "one", "one_two"], 6),
        (r"$'one\ttwo'", ["$'onettwo'", "one_two"], 6),
    ):
        calls.clear()
        assert gate.normalize_for_deny(text) == gate.READINGS_SEP.join(expected)
        assert len(calls) == count


def test_repeated_bodies_are_decoded_once_per_reading(monkeypatch):
    decode = gate._ansi_c_body
    calls = []

    def record(body, cut):
        calls.append((body, cut))
        return decode(body, cut)

    monkeypatch.setattr(gate, "_ansi_c_body", record)
    text = r"$'x\0y'$'\x41'$'x\0y'$'\0'$'\0'"
    for quotes, legacy in ((True, False), (True, True), (False, False)):
        for cut, expected in ((True, "xAx"), (False, "x_yAx_y__")):
            calls.clear()
            assert gate.ansi_c_strings(text, quotes, cut, legacy) == expected
            assert calls == [(r"x\0y", cut), (r"\x41", cut), (r"\0", cut)]


def test_unterminated_tail_is_preserved_after_a_repeated_body():
    text = r"$'x\'y'$'x\'y'$'x\'y"
    for quotes in (True, False):
        assert gate.ansi_c_strings(text, quotes) == r"x_yx_y$'x\'y"
