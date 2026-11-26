#!/usr/bin/env python3
"""Check bulk config refresh without production data or network access."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shop_bot.modules import xui_api


def main() -> None:
    clients = [
        SimpleNamespace(
            email=f"user-{i}", id=f"uuid-{i}",
            flow="xtls-rprx-vision" if i % 2 else "",
        )
        for i in range(1000)
    ]
    inbound = SimpleNamespace(
        protocol="vless", settings=SimpleNamespace(clients=clients)
    )
    rows = [(c.email, c.id) for c in clients]

    def panel_link(api, inbound, host_url, email, client_identifier, remark):
        client = next(c for c in clients if c.email == email)
        return (
            f"vless://{client_identifier}@example.test:443?security=reality"
            f"&sni=new.example&pbk=new-key&sid=abcd&flow={client.flow}#server"
        )

    with patch.object(
        xui_api, "_connection_string_for_client", side_effect=panel_link
    ) as fetch:
        links = xui_api._connection_strings_for_client_rows(
            None, inbound, "https://example.test", "Germany-test", rows
        )
    assert fetch.call_count == 2, "HTTP work must scale with flow profiles"
    assert len(links) == len(clients)
    for client in clients:
        parsed = urlsplit(links[client.email])
        params = parse_qs(parsed.query, keep_blank_values=True)
        assert parsed.username == client.id, "another client UUID leaked into a link"
        assert params["flow"] == [client.flow]
        assert params["sni"] == ["new.example"]
        assert params["pbk"] == ["new-key"]
        assert params["sid"] == ["abcd"]

    # Unexpected panel identifiers must never be cloned across clients.
    with patch.object(
        xui_api, "_connection_string_for_client",
        return_value="vless://foreign@example.test:443",
    ) as fetch:
        xui_api._connection_strings_for_client_rows(
            None, inbound, "https://example.test", "Germany-test", rows[:4]
        )
    assert fetch.call_count == 6, "invalid templates must use individual links"

    host = {
        "host_url": "https://example.test", "host_username": "",
        "host_pass": "", "host_inbound_id": 1,
    }
    with patch.object(xui_api, "get_host", return_value=host), patch.object(
        xui_api, "login_to_host", return_value=(None, None)
    ):
        try:
            xui_api._get_connection_strings_for_host_sync("Germany-test")
        except RuntimeError:
            pass
        else:
            raise AssertionError("unavailable panel must report an error")
    print("OK: bulk SNI refresh, client isolation, flow profiles and panel errors")


if __name__ == "__main__":
    main()
