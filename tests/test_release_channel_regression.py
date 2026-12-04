import json
from types import SimpleNamespace

import pytest
from build import DropboxReleasePublisher, resolve_release_update_source, validate_packaged_update_channel

CHANNEL = 'https://example.com/releases/version.json'


def archive(monkeypatch, *, source=CHANNEL, version='1.2.7'):
    assets = {'assets\\app_version.json':{'version':version},'assets\\update_channel.json':{'source':source}}
    reader = SimpleNamespace(toc=assets,extract=lambda name:json.dumps(assets[name]).encode())
    monkeypatch.setattr('PyInstaller.archive.readers.CArchiveReader',lambda path:reader)


def test_local_only_build_keeps_existing_update_channel(tmp_path):
    path = tmp_path/'update_channel.json'
    path.write_text(json.dumps({'source':CHANNEL}),encoding='utf-8')
    assert resolve_release_update_source('',channel_path=path) == CHANNEL
    assert resolve_release_update_source('https://other.example/version.json',channel_path=path) == 'https://other.example/version.json'


def test_invalid_saved_channel_does_not_silently_disable_updates(tmp_path):
    path = tmp_path/'update_channel.json'
    path.write_text('{invalid',encoding='utf-8')
    with pytest.raises(ValueError):
        resolve_release_update_source('',channel_path=path)


def test_actual_embedded_metadata_matches_release_and_channel(tmp_path,monkeypatch):
    archive(monkeypatch)
    assert validate_packaged_update_channel(tmp_path/'app.exe',expected_version='v1.2.7',expected_source=CHANNEL,
                                             require_https=True) == {'version':'1.2.7','source':CHANNEL}


def test_empty_packaged_channel_stops_publication_before_upload(tmp_path,monkeypatch):
    archive(monkeypatch,source='')
    publisher = DropboxReleasePublisher('test-token')
    monkeypatch.setattr(publisher,'shared_link',lambda name:CHANNEL)
    calls = []
    monkeypatch.setattr(publisher,'upload_file',lambda *a:calls.append(a))
    with pytest.raises(RuntimeError,match='업데이트 채널 주소가 비어'):
        publisher.publish_release(tmp_path/'app.exe',version='1.2.7')
    assert calls == []


@pytest.mark.parametrize('source,version,message',[(CHANNEL,'1.2.6','내부 버전'),
    ('https://wrong.example/version.json','1.2.7','매니페스트와 다릅니다')])
def test_stale_or_wrong_packaged_metadata_is_rejected(tmp_path,monkeypatch,source,version,message):
    archive(monkeypatch,source=source,version=version)
    with pytest.raises(RuntimeError,match=message):
        validate_packaged_update_channel(tmp_path/'app.exe',expected_version='1.2.7',expected_source=CHANNEL,require_https=True)
