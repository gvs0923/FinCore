from app.redaction import redact


class TestPan:
    def test_luhn_valid_pan_is_redacted(self):
        assert redact("card 4242424242424242 ok") == "card [REDACTED_PAN] ok"

    def test_pan_with_spaces_and_dashes(self):
        assert redact("4242 4242 4242 4242") == "[REDACTED_PAN]"
        assert redact("4242-4242-4242-4242") == "[REDACTED_PAN]"

    def test_non_luhn_digit_string_is_kept(self):
        # Same length, fails Luhn — must not be redacted (could be an amount or id).
        assert redact("ref 4242424242424241") == "ref 4242424242424241"

    def test_short_numbers_are_kept(self):
        assert redact("amount 1234567 cents") == "amount 1234567 cents"


class TestEmail:
    def test_email_is_redacted(self):
        assert redact("contact jane.doe+ops@example.co.uk") == "contact [REDACTED_EMAIL]"

    def test_partial_address_not_matched(self):
        assert redact("user@host") == "user@host"


class TestControlChars:
    def test_control_chars_stripped(self):
        assert redact("a\x00b\x07c\x7fd") == "abcd"

    def test_newlines_and_tabs_kept(self):
        assert redact("line1\nline2\tend") == "line1\nline2\tend"
