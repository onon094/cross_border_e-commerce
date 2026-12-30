from unittest.mock import MagicMock

import pytest

from ecommerce_agent_platform.infrastructure.erp import auth_client as auth


@pytest.mark.parametrize("old_up,new_up,selected", [
    (False, True, 8002), (False, False, 8001), (True, True, 8001),
])
def test_erp_local_proxy_selection(monkeypatch, old_up, new_up, selected):
    auth._use_system_loopback.cache_clear()
    env = {"https": "http://127.0.0.1:8001", "no": "localhost"}
    monkeypatch.setattr(auth.urllib.request, "getproxies", lambda: env)
    monkeypatch.setattr(auth.urllib.request, "getproxies_registry",
                        lambda: {"https": "http://127.0.0.1:8002"}, raising=False)

    def connect(addr, timeout):
        if not {8001: old_up, 8002: new_up}[addr[1]]:
            raise ConnectionRefusedError
        return MagicMock()

    monkeypatch.setattr(auth.socket, "create_connection", connect)
    proxies = auth._erp_proxy_handler().proxies
    assert proxies["https"].endswith(str(selected))
    assert proxies["no"] == "localhost"
    assert env["https"].endswith("8001")
    auth._use_system_loopback.cache_clear()
