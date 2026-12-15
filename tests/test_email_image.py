"""The email picture is linked from the web, never embedded (the mail relay
drops embedded pictures), and an email never goes out with an empty box."""
import monitor

TAG = '<p>x</p><img src="cid:conditions" width="720" alt="a" style="b"><p>y</p>'


class Reply:
    def __init__(self, code):
        self.status_code = code


def test_picture_is_linked_when_hosted(monkeypatch):
    seen = {}

    def put(url, **kw):
        seen["url"], seen["kw"] = url, kw
        return Reply(201)

    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setattr(monitor.requests, "put", put)
    url = monitor.host_image(b"png-bytes")
    assert url.startswith("https://raw.githubusercontent.com/owner/repo/email-images/")
    assert url.endswith(".png")
    assert seen["url"].startswith("https://api.github.com/repos/owner/repo/contents/")
    assert seen["kw"]["json"]["branch"] == "email-images"
    assert "t0ken" not in url
    html = monitor.place_image(TAG, url)
    assert f'src="{url}"' in html and "cid:" not in html


def test_no_token_means_no_picture_and_no_empty_box(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert monitor.host_image(b"png-bytes") is None
    assert monitor.place_image(TAG, None) == "<p>x</p><p>y</p>"


def test_upload_failure_never_raises(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setattr(monitor.requests, "put", lambda *a, **k: Reply(403))
    assert monitor.host_image(b"png-bytes") is None

    def boom(*a, **k):
        raise RuntimeError("network down, token t0ken")

    logged = []
    monkeypatch.setattr(monitor.requests, "put", boom)
    monkeypatch.setattr(monitor, "log", logged.append)
    assert monitor.host_image(b"png-bytes") is None
    assert not any("t0ken" in line for line in logged)
