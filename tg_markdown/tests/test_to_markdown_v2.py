from tg_markdown import to_markdown_v2


def test_bold_commonmark_stays_bold():
    assert to_markdown_v2("**Ready!**") == "*Ready\\!*"


def test_snake_case_identifier_underscores_escaped():
    assert (
        to_markdown_v2("run scheduled_jobs_job appr_fa17")
        == "run scheduled\\_jobs\\_job appr\\_fa17"
    )


def test_broken_code_fence_degrades_safely():
    # unclosed fence must not raise and must not emit a dangling entity
    out = to_markdown_v2("half ```code\nno close")
    assert "```" not in out  # fence chars escaped, not left open


def test_unpaired_markers_escaped():
    assert to_markdown_v2("unpaired *a and _b") == "unpaired \\*a and \\_b"


def test_v2_specials_escaped():
    assert to_markdown_v2("a. b - c! (d) [e]") == "a\\. b \\- c\\! \\(d\\) \\[e\\]"


def test_empty_and_none_return_empty():
    assert to_markdown_v2("") == ""
    assert to_markdown_v2(None) == ""  # type: ignore[arg-type]
    assert to_markdown_v2(123) == ""  # type: ignore[arg-type]


def test_failsafe_on_library_error(monkeypatch):
    # force the underlying renderer to raise; expect a fully-escaped fallback, no exception
    monkeypatch.setattr(
        "tg_markdown._render",
        lambda s: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert to_markdown_v2("a_b.c") == "a\\_b\\.c"
