import json
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from fixtures.slack.fake import NOW, FakeSlack, Mirror, person, ts

from indexer.connectors.slack_export import SlackExport


@pytest.fixture
def export(tmp_path):
    def day(*messages):
        return [{"type": "message", "user": "UASHA"} | m for m in messages]
    root = ts(NOW - timedelta(days=3))
    contents = {
        "users.json": [person("UASHA", "Asha"), person("UBEN", "Ben"),
                       person("UGUS", "Gus", is_restricted=True)],
        "channels.json": [{"id": "CPUB", "name": "payments", "members": ["UASHA", "UGUS"]},
                          {"id": "COLD", "name": "old", "members": []}],
        "groups.json": [{"id": "CPRIV", "name": "leads", "members": ["UASHA", "UBEN"]}],
        "dms.json": [{"id": "D1", "members": ["UASHA", "UBEN"]}],
        "payments/2026-11-28.json": day({"ts": root, "text": "hi <@UBEN> see <#CPRIV|leads>"},
                                        {"ts": ts(NOW, 7), "thread_ts": root, "text": "reply"},
                                        {"ts": "broken", "text": "bad"}),
        "payments/notes.json": day({"ts": root, "text": "not a day file"}),
        "old/2026-11-28.json": day({"ts": root, "text": "old news"}),
        "leads/2026-11-28.json": day({"ts": root, "text": "secret deal"}),
        "D1/2026-11-28.json": day({"ts": root, "text": "just us"}),
    }
    path = tmp_path / "export.zip"
    with zipfile.ZipFile(path, "w") as z:
        for name, value in contents.items():
            z.writestr(zipfile.ZipInfo(name, (2026, 11, 30, 10, 0, 0)), json.dumps(value))
    return path


def test_without_a_live_connection_only_public_channels_can_be_read(export):
    mirror, source = Mirror(), SlackExport(export)
    batches = mirror.run(source.batches())
    assert mirror.readers("CPUB") == {"UASHA", "UBEN", "UGUS"}
    assert mirror.readers("CPRIV") == mirror.readers("D1") == set()
    assert not mirror.containers["slack:channel:CPRIV"].acl.complete
    # The export's own date, so that the store hides it when that is too long ago.
    assert {b.observed_at for b in batches} == {datetime(2026, 11, 30, 10, tzinfo=UTC)}
    assert mirror.containers["slack:channel:CPUB"].acl.observed_at == source.exported_at


def test_messages_are_read_like_live_ones(export):
    mirror, source = Mirror(), SlackExport(export, base_url="https://acme.slack.com/")
    mirror.run(source.batches())
    pub = sorted((i for i in mirror.items.values() if i.container_id.endswith("CPUB")),
                 key=lambda i: i.created_at)
    assert [i.body for i in pub] == ["hi @Ben see <#CPRIV>", "reply"]
    assert pub[1].thread_id == pub[0].id and pub[0].url.startswith("https://acme.slack.com/archives/CPUB/p")
    assert source.skipped_messages == 1


def test_with_a_live_connection_todays_readers_decide(export):
    slack = FakeSlack()
    slack.channel("CPUB", "payments", ["UBOT", "UASHA"], private=True)      # made private since the export
    slack.channel("CPRIV", "leads", ["UBOT", "UBEN"], private=True)
    connector, mirror = slack.connector(), Mirror()
    source = SlackExport(export, live=connector)
    mirror.run(source.batches())
    assert mirror.readers("CPUB") == {"UASHA"} and mirror.readers("CPRIV") == {"UBEN"}
    assert source.skipped_channels == ["COLD", "D1"]
    assert "old news" not in mirror.bodies() and "just us" not in mirror.bodies()


def test_first_sync_after_an_import_removes_what_slack_no_longer_has(export):
    slack = FakeSlack()
    slack.channel("CPRIV", "leads", ["UBOT", "UBEN"], private=True)
    connector, mirror = slack.connector(), Mirror()
    mirror.run(SlackExport(export, live=connector).batches())
    assert mirror.bodies() == ["secret deal"]
    mirror.run(connector.sync(None, mirror.incarnation))
    assert mirror.bodies() == []


def test_an_unpacked_export_needs_its_date(export, tmp_path):
    folder = tmp_path / "unpacked"
    with zipfile.ZipFile(export) as z:
        z.extractall(folder)
    with pytest.raises(ValueError):
        SlackExport(folder)
    mirror = Mirror()
    mirror.run(SlackExport(folder, exported_at=NOW - timedelta(days=1)).batches())
    assert "secret deal" in mirror.bodies() and mirror.readers("CPRIV") == set()
