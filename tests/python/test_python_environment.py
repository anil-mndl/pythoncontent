from pythoncontent.config import load_environment


def test_loads_only_python_environment_and_preserves_exports(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('PYTHONCONTENT_API_KEY',raising=False)
    monkeypatch.delenv('LEGACY_ONLY_TEST',raising=False)
    (tmp_path/'.env').write_text('LEGACY_ONLY_TEST=should-not-load\nPYTHONCONTENT_API_KEY=legacy-test-key\n')
    load_environment()
    import os
    assert 'LEGACY_ONLY_TEST' not in os.environ
    assert 'PYTHONCONTENT_API_KEY' not in os.environ
    (tmp_path/'.env.pythoncontent').write_text('PYTHONCONTENT_API_KEY=python-test-key\n')
    load_environment()
    assert os.environ['PYTHONCONTENT_API_KEY']=='python-test-key'
    monkeypatch.setenv('PYTHONCONTENT_API_KEY','exported-test-key')
    load_environment()
    assert os.environ['PYTHONCONTENT_API_KEY']=='exported-test-key'
