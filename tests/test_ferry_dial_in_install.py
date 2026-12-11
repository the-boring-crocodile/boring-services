"""The installer owns the dial-in listener's address, as it owns the front ends' (Compose
owns addresses and ports); Ferry reads its entry with the same rule inside the container."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import boring_deploy
from deploy_context import deploy_context
from test_install import host, release, load  # noqa: F401

BIND = "172.16.46.2"
PORTS = list(range(18520, 18530))


def _ferry(host, monkeypatch, dial_in, fronts=2):
    directory = release(host, "mcp-ferry")
    install = load(directory, host, monkeypatch, exposure=False)
    # The normalized Compose service as `docker compose config` reports the template.
    monkeypatch.setattr(install, "_render_template", lambda ctx, text: ("ferry", {
        "networks": {"default": {"ipv4_address": BIND}},
        "ports": [{"target": port, "protocol": "tcp"} for port in PORTS]}))
    source = host / "site-config"
    (source / "services").mkdir()
    (source / "devices").mkdir()
    (source / "devices/anna.sha256").write_text("a" * 64 + "\n")
    backends = {}
    for index in range(fronts):
        name = f"b{index}"
        (source / f"services/{name}.json").write_text("{}")
        backends[name] = {"service": f"services/{name}.json", "upstream": {"device": "anna"}}
    data = {"backends": backends}
    if dial_in is not None:
        data["dial_in"] = dial_in
    (source / "config.json").write_text(json.dumps(data))
    ctx = deploy_context(home=host / "not-created", release=SimpleNamespace(
        component="boring-mcp-ferry", directory=directory))
    return install, ctx, {"config_dir": str(source)}


DEVICES = {"devices": {"anna": {"credential_file": "devices/anna.sha256"}}}


def test_dial_in_gets_the_next_port_after_the_front_ends(host, monkeypatch):
    install, ctx, settings = _ferry(host, monkeypatch, DEVICES)
    listeners = json.loads(install._ferry_listeners(ctx, settings, "@FERRY_LISTENERS@"))
    assert listeners == {
        "/run/config/services/b0.json": {"bind": BIND, "port": 18520},
        "/run/config/services/b1.json": {"bind": BIND, "port": 18521},
        "/run/config/config.json": {"bind": BIND, "port": 18522}}


def test_without_dial_in_the_listeners_are_unchanged(host, monkeypatch):
    install, ctx, settings = _ferry(host, monkeypatch, None, fronts=1)
    (host / "site-config/config.json").write_text(json.dumps({"backends": {"b0": {
        "service": "services/b0.json", "upstream": {"url": "http://backend.invalid/mcp"}}}}))
    listeners = json.loads(install._ferry_listeners(ctx, settings, "@FERRY_LISTENERS@"))
    assert listeners == {"/run/config/services/b0.json": {"bind": BIND, "port": 18520}}


def test_a_configured_dial_in_address_is_refused_by_the_installer(host, monkeypatch):
    install, ctx, settings = _ferry(host, monkeypatch, {"bind": "127.0.0.1", "port": 18529, **DEVICES})
    with pytest.raises(boring_deploy.Failure, match="installer assigns"):
        install._ferry_listeners(ctx, settings, "@FERRY_LISTENERS@")


def test_dial_in_needs_a_free_target_port(host, monkeypatch):
    install, ctx, settings = _ferry(host, monkeypatch, DEVICES, fronts=len(PORTS))
    with pytest.raises(boring_deploy.Failure, match="plus the dial-in listener"):
        install._ferry_listeners(ctx, settings, "@FERRY_LISTENERS@")
