"""RED-first regression tests for v0.7 batch 3 extra round: E5 non-UTF-8 staged record diagnostic."""

from __future__ import annotations

import pytest

from octopus_kb_compound import cli, propose as p
from tests.test_phase2a_lineage import _activate_partial, _seed_wiki, world  # noqa: F401
from tests.test_v07_b3_s1_t1_proposals import (
    _allow_default_endpoint,
    _install_transport,
    _ops_only_append,
    _wrap_chat,
)


def test_e5_non_utf8_staged_record_gives_one_line_staging_unreadable_error(
    world, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]  # noqa: F811
) -> None:
    v, k, _ = world
    _seed_wiki(v)
    built, _, _ = _activate_partial(v, k)
    part = built["parts"][0]
    digest = part["part_digest"]

    stage = v / ".octopus-kb" / "staging"
    next(stage.glob(f"*/*/{digest}.json")).write_bytes(b'{"key":"\xe4')
    _allow_default_endpoint(monkeypatch)
    calls = _install_transport(monkeypatch, [_wrap_chat(_ops_only_append())])

    # 1. propose_from_part: raises ProposeRuntimeError('staging_unreadable'), no part write, no send.
    with pytest.raises(p.ProposeRuntimeError, match="staging_unreadable"):
        p.propose_from_part(part, v)
    assert calls == []
    assert not (v / ".octopus-kb" / "part-propose" / f"{digest}.md").exists()
    assert list((v / ".octopus-kb" / "proposals").glob("*.json")) == []

    # 2. Direct part file via propose_from_raw: raises ProposeRuntimeError('staging_unreadable'), no send.
    direct = v / ".octopus-kb" / "part-propose" / f"{digest}.md"
    direct.parent.mkdir(parents=True, exist_ok=True)
    direct.write_text(str(part.get("body") or "Body\n"), encoding="utf-8")
    with pytest.raises(p.ProposeRuntimeError, match="staging_unreadable"):
        p.propose_from_raw(direct, v)
    assert calls == []

    # 3. CLI propose on direct part file: one-line staging_unreadable on stderr, exit 1, no traceback.
    rc = cli.main(["propose", str(direct), "--vault", str(v)])
    captured = capsys.readouterr()
    assert rc == 1
    err_lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert "staging_unreadable" in err_lines[0]
    assert "Traceback" not in captured.err
    assert calls == []
