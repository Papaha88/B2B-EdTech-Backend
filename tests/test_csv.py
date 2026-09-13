"""Unit tests for CSV parsing."""

from __future__ import annotations

from app.users.service import parse_csv_content


class TestCsvParsing:
    def test_valid_rows(self) -> None:
        content = (
            b"email,first_name,last_name,position,department\n"
            b"a@b.com,Ann,Lee,Dev,Eng\n"
            b"c@d.com,Carl,Mo,,\n"
        )
        valid, errors, row_numbers = parse_csv_content(content)
        assert len(valid) == 2
        assert errors == []
        assert valid[0]["position"] == "Dev"
        assert valid[1]["position"] is None
        assert row_numbers["a@b.com"] == 2
        assert row_numbers["c@d.com"] == 3

    def test_invalid_headers(self) -> None:
        from app.api.errors import ValidationError

        try:
            parse_csv_content(b"email,name\na@b.com,Ann")
            raise AssertionError("should have raised")
        except ValidationError:
            pass

    def test_missing_required_fields(self) -> None:
        content = b"email,first_name,last_name,position,department\n,Ann,Lee,,\n"
        valid, errors, _ = parse_csv_content(content)
        assert valid == []
        assert len(errors) == 1
        assert errors[0]["error_code"] == "REQUIRED_FIELD_MISSING"
        assert errors[0]["row_number"] == 2

    def test_invalid_email(self) -> None:
        content = b"email,first_name,last_name,position,department\nnotanemail,Ann,Lee,,\n"
        valid, errors, _ = parse_csv_content(content)
        assert valid == []
        assert errors[0]["error_code"] == "INVALID_EMAIL"

    def test_duplicate_in_file(self) -> None:
        content = (
            b"email,first_name,last_name,position,department\n"
            b"a@b.com,Ann,Lee,,\n"
            b"a@b.com,Ann2,Lee2,,\n"
        )
        valid, errors, _ = parse_csv_content(content)
        assert len(valid) == 1
        assert any(e["error_code"] == "DUPLICATE_IN_FILE" for e in errors)

    def test_row_errors_do_not_hide_valid_rows(self) -> None:
        content = (
            b"email,first_name,last_name,position,department\n"
            b"bad,Ann,Lee,,\n"
            b"good@b.com,Carl,Mo,,\n"
        )
        valid, errors, _ = parse_csv_content(content)
        assert len(valid) == 1
        assert len(errors) == 1

    def test_row_with_multiple_errors_is_one_bad_row(self) -> None:
        # A row missing several required fields produces several field-level
        # error records but refers to a single row number
        content = b"email,first_name,last_name,position,department\n,,,Dev,Eng\n"
        valid, errors, _ = parse_csv_content(content)
        assert valid == []
        assert len(errors) == 3
        assert len({e["row_number"] for e in errors}) == 1
