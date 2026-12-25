"""Passkeys, with a device made of software."""

import base64
import hashlib
import json
import time

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from mailhub import passkeys
from mailhub.__main__ import reset_password
from test_web import PASSWORD, client, enable_totp, login, rt, settings, store  # noqa: F401 (fixtures)

BASE = "https://mail.example.com"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class Device:
    def __init__(self, id=b"key-1", origin=BASE, host="mail.example.com", verified=True):
        self.key, self.id, self.origin, self.host, self.verified, self.count = ec.generate_private_key(ec.SECP256R1()), id, origin, host, verified, 0

    def _client_data(self, kind, options):
        return json.dumps({"type": kind, "challenge": options["challenge"], "origin": self.origin, "crossOrigin": False}).encode()

    def _auth_data(self, more=0):
        self.count += 1
        return hashlib.sha256(self.host.encode()).digest() + bytes([1 | (4 if self.verified else 0) | more]) + self.count.to_bytes(4, "big")

    def create(self, options):
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        data = self._auth_data(0x40) + bytes(16) + len(self.id).to_bytes(2, "big") + self.id + cose
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key", "response": {
            "clientDataJSON": b64(self._client_data("webauthn.create", options)),
            "attestationObject": b64(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data}))}}

    def get(self, options):
        client_data, data = self._client_data("webauthn.get", options), self._auth_data()
        signature = self.key.sign(data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key", "response": {
            "clientDataJSON": b64(client_data), "authenticatorData": b64(data), "signature": b64(signature)}}


@pytest.fixture
def site(client):  # noqa: F811
    client.base_url = BASE
    return client


def begin(site, **kw):
    return site.post("/api/passkeys/begin", json={"current": PASSWORD, **kw})


def add(site, device, name="Phone"):
    return site.post("/api/passkeys/add", json={"credential": device.create(begin(site).json()["options"]), "name": name})


def options(site):
    return site.post("/api/login/passkey-options", json={}).json()["options"]


def sign_in(site, credential):
    site.cookies.clear()
    r = site.post("/api/login/passkey", json={"credential": credential})
    assert ("set-cookie" in r.headers) == (r.status_code == 200) == (site.get("/api/settings").status_code == 200)
    return r.status_code


def test_passkey(site, settings):  # noqa: F811
    assert options(site) is None, "nothing to offer yet"
    assert begin(site).status_code == 401
    login(site)
    assert begin(site, current="x").status_code == 400
    asked = begin(site).json()["options"]
    assert asked["rp"]["id"] == "mail.example.com" and asked["authenticatorSelection"]["userVerification"] == "required"
    device = Device()
    r = add(site, device, " My\n phone ")
    assert r.status_code == 200 and [k["name"] for k in r.json()["passkeys"]] == ["My phone"]
    assert "public_key" not in site.get("/api/settings").text
    assert add(site, device).status_code == 400, "the same one again"
    assert begin(site).json()["options"]["excludeCredentials"][0]["id"] == b64(b"key-1")

    asked = options(site)
    assert asked["rpId"] == "mail.example.com" and asked["userVerification"] == "required"
    answer = device.get(asked)
    assert sign_in(site, answer) == 200
    assert sign_in(site, answer) == 401, "an answer works once"
    assert settings.current.passkeys[0]["used_at"] and settings.current.passkeys[0]["count"] == device.count
    assert sign_in(site, device.get(options(site))) == 200

    kept = device.get(options(site))
    assert site.post("/api/passkeys/delete", json={"id": b64(b"key-1")}).json() == {"passkeys": []}
    assert sign_in(site, kept) == 401 and options(site) is None


@pytest.mark.parametrize("change", [
    {"origin": "https://evil.example"}, {"host": "evil.example"}, {"verified": False}, {"id": b"other"}, {"key": ec.generate_private_key(ec.SECP256R1())},
    {"count": 0},
])
def test_bad_answers(site, change):
    login(site)
    device = Device()
    assert add(site, device).status_code == 200
    vars(device).update(change)  # count: a copy of the device, behind the original
    assert sign_in(site, device.get(options(site))) == 401


@pytest.mark.parametrize("change", [{"origin": "https://evil.example"}, {"host": "evil.example"}, {"verified": False}])
def test_bad_new_passkeys(site, settings, change):  # noqa: F811
    login(site)
    assert add(site, Device(**change)).status_code == 400
    assert settings.current.passkeys == []


def test_challenges(site, settings, monkeypatch):  # noqa: F811
    login(site)
    device = Device()
    made = device.create(begin(site).json()["options"])
    assert site.post("/api/passkeys/add", json={"credential": device.create({"challenge": b64(b"x" * 56)})}).status_code == 400
    assert site.post("/api/passkeys/add", json={"credential": made}).status_code == 200
    # A challenge for signing in does not create a passkey, and the other way round.
    assert site.post("/api/passkeys/add", json={"credential": Device(b"key-2").create(options(site))}).status_code == 400
    assert sign_in(site, device.get(begin(site).json()["options"])) == 401
    late = device.get(options(site))
    now = time.time()
    monkeypatch.setattr(passkeys.time, "time", lambda: now + 301)
    assert sign_in(site, late) == 401


@pytest.mark.parametrize("credential", [None, 1, "x", [], {}, {"id": "a"}, {"id": b64(b"key-1")}, {"id": b64(b"key-1"), "response": {}},
                                        {"id": b64(b"key-1"), "response": {"clientDataJSON": "e30"}}])
def test_nonsense(site, credential):
    login(site)
    assert add(site, Device()).status_code == 200
    assert site.post("/api/passkeys/add", json={"credential": credential}).status_code == 400
    assert sign_in(site, credential) == 401


def test_only_at_its_own_address(site):
    login(site)
    device = Device()
    add(site, device)
    site.base_url = "https://other.example.com"
    assert options(site) is None
    for base in ("https://192.0.2.1", "http://mail.example.com", "http://127.0.0.1:8765"):
        site.base_url = base
        assert options(site) is None and sign_in(site, device.get({"challenge": "eA"})) == 401
        login(site)
        assert begin(site).status_code == 400


def test_passkey_replaces_both_steps(site, settings, capsys):  # noqa: F811
    secret, recovery = enable_totp(site)
    assert begin(site).status_code == 400, "adding one takes the second step too"
    asked = begin(site, code=recovery[0])
    device = Device()
    assert site.post("/api/passkeys/add", json={"credential": device.create(asked.json()["options"])}).status_code == 200
    assert sign_in(site, device.get(options(site))) == 200
    reset_password(settings, None)
    assert "通行密钥" in capsys.readouterr().out and settings.current.passkeys == [] and sign_in(site, device.get({"challenge": "eA"})) == 401
