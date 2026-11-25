"""Real-container Docker integration test for LiveKit SIP Trunking (PSTN/SIP emulation).

Runs real ``valkey/valkey:9.2-alpine``, ``livekit/livekit-server:v1.13.11``, and
``livekit/sip:v1.25.0`` containers alongside a live Voiceplane Gateway and a pure-Python
RFC 3261 SIP UAC/UAS over real UDP sockets to verify:

1. LiveKit SIP control plane APIs (inbound trunks, outbound trunks, dispatch rules, cleanup).
2. Inbound SIP INVITE -> ``livekit/sip`` -> LiveKit Room -> real HS256-JWT-signed LiveKit
   webhook -> Voiceplane ``/v1/public/webhooks/livekit`` -> warm pod activation + durable
   DB-backed ``session.started`` outbound webhook delivery.
3. Outbound SIP dialout (``POST /v1/agents/{name}/dialout`` with ``livekit_sip``) ->
   real SIP INVITE received & answered by local SIP UAS -> cold transfer
   (``POST /v1/sessions/{id}/transfer``) -> real SIP REFER received by local SIP UAS.

Opt-in via ``VOICEPLANE_DOCKER_TESTS=1`` (or ``make test-docker``).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from voiceplane_common.crd import VoiceAgentSpec

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get("VOICEPLANE_DOCKER_TESTS") != "1"
        or shutil.which("docker") is None
        or subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        != 0,
        reason="Set VOICEPLANE_DOCKER_TESTS=1 with a running Docker daemon to run Docker tests",
    ),
]


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _free_tcp_udp_port() -> int:
    for _ in range(50):
        port = _free_tcp_port()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
                u.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
    raise RuntimeError("Could not allocate a free TCP+UDP port")


def _docker_rm(*names: str) -> None:
    for name in names:
        subprocess.run(
            ["docker", "rm", "-f", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def _docker_logs(name: str, tail: int = 80) -> str:
    res = subprocess.run(
        ["docker", "logs", "--tail", str(tail), name],
        capture_output=True,
        text=True,
        check=False,
    )
    return (res.stdout + "\n" + res.stderr).strip()


async def _wait_tcp_open(host: str, port: int, timeout_s: float = 45.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        try:
            _, writer = await asyncio.open_connection(host, port)
            writer.close()
            await writer.wait_closed()
            return
        except OSError:
            await asyncio.sleep(0.25)
    raise TimeoutError(f"Timed out waiting for {host}:{port}")


async def _wait_http_ready(url: str, timeout_s: float = 45.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    async with httpx.AsyncClient(timeout=2.0) as client:
        while asyncio.get_running_loop().time() < deadline:
            try:
                resp = await client.get(url)
                if resp.status_code < 500:
                    return
            except Exception:
                pass
            await asyncio.sleep(0.25)
    raise TimeoutError(f"Timed out waiting for HTTP {url}")


# ---------------------------------------------------------------------------
# Minimal RFC 3261 / RFC 3515 SIP UAC + UAS over real UDP
# ---------------------------------------------------------------------------


def _parse_sip_message(raw: bytes) -> tuple[str, dict[str, str], list[str], str]:
    text = raw.decode("utf-8", errors="replace")
    head, _, body = text.partition("\r\n\r\n")
    lines = head.split("\r\n")
    start_line = lines[0] if lines else ""
    headers: dict[str, str] = {}
    vias: list[str] = []
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        kl = k.strip().lower()
        val = v.strip()
        if kl in ("via", "v"):
            vias.append(val)
            headers.setdefault("via", val)
        else:
            headers.setdefault(kl, val)
    return start_line, headers, vias, body


def _make_pcmu_sdp(ip: str, rtp_port: int) -> str:
    return (
        "v=0\r\n"
        f"o=- 1001 1001 IN IP4 {ip}\r\n"
        "s=VoiceplaneDockerSipTest\r\n"
        f"c=IN IP4 {ip}\r\n"
        "t=0 0\r\n"
        f"m=audio {rtp_port} RTP/AVP 0 101\r\n"
        "a=rtpmap:0 PCMU/8000\r\n"
        "a=rtpmap:101 telephone-event/8000\r\n"
        "a=fmtp:101 0-16\r\n"
        "a=sendrecv\r\n"
    )


def _extract_contact_uri(contact: str | None, fallback: str) -> str:
    if not contact:
        return fallback
    m = re.search(r"<(sips?:[^>]+)>", contact, re.IGNORECASE)
    if m:
        return m.group(1)
    return contact.split(";", 1)[0].strip() or fallback


@dataclass
class _SipEvent:
    method_or_status: str
    start_line: str
    headers: dict[str, str]
    body: str
    addr: tuple[str, int]


@dataclass
class _LocalSipEndpoint(asyncio.DatagramProtocol):
    """Real UDP RFC 3261 SIP endpoint acting as both UAC (inbound) and UAS (outbound+REFER)."""

    local_ip: str
    local_port: int
    rtp_port: int
    transport: asyncio.DatagramTransport | None = None
    events: list[_SipEvent] = field(default_factory=list)
    _waiters: list[asyncio.Event] = field(default_factory=list)
    _dialogs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def _notify_waiters(self) -> None:
        for ev in self._waiters:
            ev.set()

    def send_raw(self, msg: str, addr: tuple[str, int]) -> None:
        assert self.transport is not None
        self.transport.sendto(msg.encode("utf-8"), addr)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not data.strip():
            return
        start_line, headers, vias, body = _parse_sip_message(data)
        parts = start_line.split()
        if not parts:
            return
        token = parts[1] if parts[0].startswith("SIP/2.0") and len(parts) > 1 else parts[0]
        ev = _SipEvent(
            method_or_status=token,
            start_line=start_line,
            headers=headers,
            body=body,
            addr=addr,
        )
        self.events.append(ev)
        self._notify_waiters()

        # UAS behavior for incoming SIP requests from LiveKit SIP
        if not parts[0].startswith("SIP/2.0"):
            method = parts[0].upper()
            call_id = headers.get("call-id", "")
            via_block = "".join(f"Via: {v}\r\n" for v in vias)
            from_hdr = headers.get("from", "")
            to_hdr = headers.get("to", "")
            cseq_hdr = headers.get("cseq", f"1 {method}")
            contact_hdr = f"<sip:uas@{self.local_ip}:{self.local_port}>"

            if method == "INVITE":
                if ";tag=" not in to_hdr.lower():
                    to_hdr = f"{to_hdr};tag=uas-{secrets.token_hex(4)}"
                self._dialogs[call_id] = {
                    "local_to": to_hdr,
                    "remote_from": from_hdr,
                    "remote_contact": _extract_contact_uri(
                        headers.get("contact"), f"sip:livekit@{addr[0]}:{addr[1]}"
                    ),
                    "remote_addr": addr,
                }
                ringing = (
                    "SIP/2.0 180 Ringing\r\n"
                    f"{via_block}"
                    f"From: {from_hdr}\r\n"
                    f"To: {to_hdr}\r\n"
                    f"Call-ID: {call_id}\r\n"
                    f"CSeq: {cseq_hdr}\r\n"
                    f"Contact: {contact_hdr}\r\n"
                    "Content-Length: 0\r\n\r\n"
                )
                self.send_raw(ringing, addr)
                sdp = _make_pcmu_sdp(self.local_ip, self.rtp_port)
                ok = (
                    "SIP/2.0 200 OK\r\n"
                    f"{via_block}"
                    f"From: {from_hdr}\r\n"
                    f"To: {to_hdr}\r\n"
                    f"Call-ID: {call_id}\r\n"
                    f"CSeq: {cseq_hdr}\r\n"
                    f"Contact: {contact_hdr}\r\n"
                    "Content-Type: application/sdp\r\n"
                    f"Content-Length: {len(sdp.encode('utf-8'))}\r\n\r\n"
                    f"{sdp}"
                )
                self.send_raw(ok, addr)
            elif method == "REFER":
                accepted = (
                    "SIP/2.0 202 Accepted\r\n"
                    f"{via_block}"
                    f"From: {from_hdr}\r\n"
                    f"To: {to_hdr}\r\n"
                    f"Call-ID: {call_id}\r\n"
                    f"CSeq: {cseq_hdr}\r\n"
                    f"Contact: {contact_hdr}\r\n"
                    "Content-Length: 0\r\n\r\n"
                )
                self.send_raw(accepted, addr)
                # RFC 3515: notify transferor that the blind transfer succeeded (200 OK sipfrag)
                dlg = self._dialogs.get(call_id, {})
                target_uri = dlg.get("remote_contact", f"sip:livekit@{addr[0]}:{addr[1]}")
                sipfrag = "SIP/2.0 200 OK\r\n"
                notify = (
                    f"NOTIFY {target_uri} SIP/2.0\r\n"
                    f"Via: SIP/2.0/UDP {self.local_ip}:{self.local_port};"
                    f"branch=z9hG4bK-{secrets.token_hex(6)};rport\r\n"
                    "Max-Forwards: 70\r\n"
                    f"From: {to_hdr}\r\n"
                    f"To: {from_hdr}\r\n"
                    f"Call-ID: {call_id}\r\n"
                    "CSeq: 2 NOTIFY\r\n"
                    f"Contact: {contact_hdr}\r\n"
                    "Event: refer\r\n"
                    "Subscription-State: terminated;reason=noresource\r\n"
                    "Content-Type: message/sipfrag;version=2.0\r\n"
                    f"Content-Length: {len(sipfrag.encode('utf-8'))}\r\n\r\n"
                    f"{sipfrag}"
                )
                self.send_raw(notify, addr)
            elif method in ("BYE", "OPTIONS", "CANCEL"):
                ok = (
                    "SIP/2.0 200 OK\r\n"
                    f"{via_block}"
                    f"From: {from_hdr}\r\n"
                    f"To: {to_hdr}\r\n"
                    f"Call-ID: {call_id}\r\n"
                    f"CSeq: {cseq_hdr}\r\n"
                    "Content-Length: 0\r\n\r\n"
                )
                self.send_raw(ok, addr)

    async def wait_for(
        self, predicate: Any, *, timeout_s: float = 15.0
    ) -> _SipEvent:
        deadline = asyncio.get_running_loop().time() + timeout_s
        ev = asyncio.Event()
        self._waiters.append(ev)
        try:
            while True:
                for item in self.events:
                    if predicate(item):
                        return item
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    seen = [(e.method_or_status, e.start_line) for e in self.events]
                    raise TimeoutError(f"Timed out waiting for SIP event; seen={seen}")
                ev.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(ev.wait(), timeout=min(0.5, remaining))
        finally:
            self._waiters.remove(ev)

    async def start_inbound_call(
        self,
        *,
        sip_host: str,
        sip_port: int,
        from_number: str,
        to_number: str,
    ) -> dict[str, Any]:
        """Send INVITE and wait for 180 Ringing or 200 OK from LiveKit SIP.

        LiveKit SIP sends ``180 Ringing`` immediately after matching the trunk + dispatch rule
        and joining the room (staying in ringing until an AI agent subscribes to the SIP audio
        track, or sending ``200 OK`` immediately if already subscribed).
        """
        call_id = f"vp-in-{secrets.token_hex(8)}@{self.local_ip}"
        from_tag = f"uac-{secrets.token_hex(4)}"
        branch = f"z9hG4bK-{secrets.token_hex(6)}"
        req_uri = f"sip:{to_number}@{sip_host}:{sip_port}"
        sdp = _make_pcmu_sdp(self.local_ip, self.rtp_port)
        invite = (
            f"INVITE {req_uri} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP {self.local_ip}:{self.local_port};branch={branch};rport\r\n"
            "Max-Forwards: 70\r\n"
            f"From: <sip:{from_number}@{self.local_ip}>;tag={from_tag}\r\n"
            f"To: <sip:{to_number}@{sip_host}:{sip_port}>\r\n"
            f"Call-ID: {call_id}\r\n"
            "CSeq: 1 INVITE\r\n"
            f"Contact: <sip:{from_number}@{self.local_ip}:{self.local_port}>\r\n"
            "Content-Type: application/sdp\r\n"
            f"Content-Length: {len(sdp.encode('utf-8'))}\r\n\r\n"
            f"{sdp}"
        )
        self.send_raw(invite, (sip_host, sip_port))

        resp = await self.wait_for(
            lambda e: e.headers.get("call-id") == call_id
            and e.method_or_status.isdigit()
            and int(e.method_or_status) >= 180,
            timeout_s=15.0,
        )
        assert resp.method_or_status in ("180", "183", "200"), (
            f"Inbound INVITE rejected: {resp.start_line} headers={resp.headers}"
        )
        to_hdr = resp.headers["to"]
        remote_contact = _extract_contact_uri(resp.headers.get("contact"), req_uri)
        answered = resp.method_or_status == "200"
        if answered:
            ack = (
                f"ACK {remote_contact} SIP/2.0\r\n"
                f"Via: SIP/2.0/UDP {self.local_ip}:{self.local_port};"
                f"branch=z9hG4bK-{secrets.token_hex(6)};rport\r\n"
                "Max-Forwards: 70\r\n"
                f"From: <sip:{from_number}@{self.local_ip}>;tag={from_tag}\r\n"
                f"To: {to_hdr}\r\n"
                f"Call-ID: {call_id}\r\n"
                "CSeq: 1 ACK\r\n"
                "Content-Length: 0\r\n\r\n"
            )
            self.send_raw(ack, (sip_host, sip_port))
        return {
            "call_id": call_id,
            "req_uri": req_uri,
            "invite_branch": branch,
            "from_hdr": f"<sip:{from_number}@{self.local_ip}>;tag={from_tag}",
            "to_hdr": to_hdr,
            "remote_contact": remote_contact,
            "addr": (sip_host, sip_port),
            "status": resp.method_or_status,
            "answered": answered,
        }

    def hangup(self, dialog: dict[str, Any]) -> None:
        if dialog.get("answered"):
            msg = (
                f"BYE {dialog['remote_contact']} SIP/2.0\r\n"
                f"Via: SIP/2.0/UDP {self.local_ip}:{self.local_port};"
                f"branch=z9hG4bK-{secrets.token_hex(6)};rport\r\n"
                "Max-Forwards: 70\r\n"
                f"From: {dialog['from_hdr']}\r\n"
                f"To: {dialog['to_hdr']}\r\n"
                f"Call-ID: {dialog['call_id']}\r\n"
                "CSeq: 2 BYE\r\n"
                "Content-Length: 0\r\n\r\n"
            )
        else:
            # RFC 3261 CANCEL matches original INVITE Via branch + Request-URI
            msg = (
                f"CANCEL {dialog['req_uri']} SIP/2.0\r\n"
                f"Via: SIP/2.0/UDP {self.local_ip}:{self.local_port};"
                f"branch={dialog['invite_branch']};rport\r\n"
                "Max-Forwards: 70\r\n"
                f"From: {dialog['from_hdr']}\r\n"
                f"To: {dialog['to_hdr']}\r\n"
                f"Call-ID: {dialog['call_id']}\r\n"
                "CSeq: 1 CANCEL\r\n"
                "Content-Length: 0\r\n\r\n"
            )
        self.send_raw(msg, dialog["addr"])


class _LocalSipTcpUas:
    """RFC 3261 / RFC 3515 SIP-over-TCP UAS (carrier/PBX emulator) for outbound INVITE & REFER."""

    def __init__(self, port: int, rtp_port: int) -> None:
        self.port = port
        self.rtp_port = rtp_port
        self.events: list[_SipEvent] = []
        self._waiters: list[asyncio.Event] = []
        self._dialogs: dict[str, dict[str, Any]] = {}
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_conn, "0.0.0.0", self.port)

    async def close(self) -> None:
        for w in list(self._writers):
            w.close()
        if self._server is not None:
            self._server.close()
            with suppress(TimeoutError):
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)

    def _notify_waiters(self) -> None:
        for ev in self._waiters:
            ev.set()

    async def wait_for(self, predicate: Any, *, timeout_s: float = 15.0) -> _SipEvent:
        deadline = asyncio.get_running_loop().time() + timeout_s
        ev = asyncio.Event()
        self._waiters.append(ev)
        try:
            while True:
                for item in self.events:
                    if predicate(item):
                        return item
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    seen = [(e.method_or_status, e.start_line) for e in self.events]
                    raise TimeoutError(f"Timed out waiting for TCP SIP event; seen={seen}")
                ev.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(ev.wait(), timeout=min(0.5, remaining))
        finally:
            self._waiters.remove(ev)

    async def _handle_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writers.add(writer)
        peer = writer.get_extra_info("peername") or ("127.0.0.1", 0)
        try:
            while True:
                try:
                    head_bytes = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, ConnectionError):
                    break
                start_line, headers, vias, _ = _parse_sip_message(head_bytes)
                cl = int(headers.get("content-length", headers.get("l", "0")) or "0")
                raw_body = await reader.readexactly(cl) if cl else b""
                body = raw_body.decode("utf-8", errors="replace")
                parts = start_line.split()
                if not parts:
                    continue
                token = parts[1] if parts[0].startswith("SIP/2.0") and len(parts) > 1 else parts[0]
                self.events.append(
                    _SipEvent(
                        method_or_status=token,
                        start_line=start_line,
                        headers=headers,
                        body=body,
                        addr=(str(peer[0]), int(peer[1])),
                    )
                )
                self._notify_waiters()

                if parts[0].startswith("SIP/2.0"):
                    continue
                method = parts[0].upper()
                call_id = headers.get("call-id", "")
                via_block = "".join(f"Via: {v}\r\n" for v in vias)
                from_hdr = headers.get("from", "")
                to_hdr = headers.get("to", "")
                cseq_hdr = headers.get("cseq", f"1 {method}")
                contact_hdr = f"<sip:uas@host.docker.internal:{self.port};transport=tcp>"

                if method == "INVITE":
                    if ";tag=" not in to_hdr.lower():
                        to_hdr = f"{to_hdr};tag=uas-{secrets.token_hex(4)}"
                    self._dialogs[call_id] = {
                        "remote_contact": _extract_contact_uri(
                            headers.get("contact"), f"sip:livekit@{peer[0]}:{peer[1]}"
                        ),
                    }
                    ringing = (
                        "SIP/2.0 180 Ringing\r\n"
                        f"{via_block}"
                        f"From: {from_hdr}\r\n"
                        f"To: {to_hdr}\r\n"
                        f"Call-ID: {call_id}\r\n"
                        f"CSeq: {cseq_hdr}\r\n"
                        f"Contact: {contact_hdr}\r\n"
                        "Content-Length: 0\r\n\r\n"
                    )
                    sdp = _make_pcmu_sdp("127.0.0.1", self.rtp_port)
                    ok = (
                        "SIP/2.0 200 OK\r\n"
                        f"{via_block}"
                        f"From: {from_hdr}\r\n"
                        f"To: {to_hdr}\r\n"
                        f"Call-ID: {call_id}\r\n"
                        f"CSeq: {cseq_hdr}\r\n"
                        f"Contact: {contact_hdr}\r\n"
                        "Content-Type: application/sdp\r\n"
                        f"Content-Length: {len(sdp.encode('utf-8'))}\r\n\r\n"
                        f"{sdp}"
                    )
                    writer.write(ringing.encode("utf-8") + ok.encode("utf-8"))
                    await writer.drain()
                elif method == "REFER":
                    accepted = (
                        "SIP/2.0 202 Accepted\r\n"
                        f"{via_block}"
                        f"From: {from_hdr}\r\n"
                        f"To: {to_hdr}\r\n"
                        f"Call-ID: {call_id}\r\n"
                        f"CSeq: {cseq_hdr}\r\n"
                        f"Contact: {contact_hdr}\r\n"
                        "Content-Length: 0\r\n\r\n"
                    )
                    dlg = self._dialogs.get(call_id, {})
                    target_uri = dlg.get("remote_contact", f"sip:livekit@{peer[0]}:{peer[1]}")
                    sipfrag = "SIP/2.0 200 OK\r\n"
                    notify = (
                        f"NOTIFY {target_uri} SIP/2.0\r\n"
                        f"Via: SIP/2.0/TCP host.docker.internal:{self.port};"
                        f"branch=z9hG4bK-{secrets.token_hex(6)}\r\n"
                        "Max-Forwards: 70\r\n"
                        f"From: {to_hdr}\r\n"
                        f"To: {from_hdr}\r\n"
                        f"Call-ID: {call_id}\r\n"
                        "CSeq: 2 NOTIFY\r\n"
                        f"Contact: {contact_hdr}\r\n"
                        "Event: refer\r\n"
                        "Subscription-State: terminated;reason=noresource\r\n"
                        "Content-Type: message/sipfrag;version=2.0\r\n"
                        f"Content-Length: {len(sipfrag.encode('utf-8'))}\r\n\r\n"
                        f"{sipfrag}"
                    )
                    writer.write(accepted.encode("utf-8") + notify.encode("utf-8"))
                    await writer.drain()
                elif method in ("BYE", "OPTIONS", "CANCEL"):
                    ok = (
                        "SIP/2.0 200 OK\r\n"
                        f"{via_block}"
                        f"From: {from_hdr}\r\n"
                        f"To: {to_hdr}\r\n"
                        f"Call-ID: {call_id}\r\n"
                        f"CSeq: {cseq_hdr}\r\n"
                        "Content-Length: 0\r\n\r\n"
                    )
                    writer.write(ok.encode("utf-8"))
                    await writer.drain()
        finally:
            self._writers.discard(writer)
            writer.close()


# ---------------------------------------------------------------------------
# End-to-End LiveKit SIP Docker Integration Test
# ---------------------------------------------------------------------------


async def test_docker_livekit_sip_inbound_outbound_and_transfer(
    gateway_app, k8s, register_warm_pod, live_server
) -> None:
    lk_http_port = _free_tcp_port()
    sip_port = _free_tcp_udp_port()
    gw_port = _free_tcp_port()
    runner_port = _free_tcp_port()
    uac_port = _free_udp_port()
    uac_rtp_port = _free_udp_port()
    uas_port = _free_tcp_port()
    uas_rtp_port = _free_udp_port()

    lk_key = "vp_sip_test_key"
    lk_secret = "vp_sip_test_secret_at_least_32_characters_long!!"
    gw_base = f"http://127.0.0.1:{gw_port}"

    net_name = f"vp-it-sipnet-{sip_port}"
    c_valkey = f"vp-it-valkey-{sip_port}"
    c_lk = f"vp-it-lk-{sip_port}"
    c_sip = f"vp-it-lksip-{sip_port}"
    _docker_rm(c_sip, c_lk, c_valkey)
    subprocess.run(
        ["docker", "network", "rm", net_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    tmpdir = Path(tempfile.mkdtemp(prefix="vp-sip-"))
    lk_cfg_path = tmpdir / "livekit.yaml"
    lk_cfg_path.write_text(
        f"""
port: 7880
bind_addresses:
  - "0.0.0.0"
rtc:
  tcp_port: 7881
  port_range_start: 50000
  port_range_end: 50020
  use_external_ip: false
keys:
  {lk_key}: {lk_secret}
redis:
  address: "valkey:6379"
webhook:
  api_key: "{lk_key}"
  urls:
    - "http://host.docker.internal:{gw_port}/v1/public/webhooks/livekit"
logging:
  level: info
""",
        encoding="utf-8",
    )
    os.chmod(lk_cfg_path, 0o644)

    sip_cfg_body = f"""
api_key: "{lk_key}"
api_secret: "{lk_secret}"
ws_url: "ws://livekit:7880"
redis:
  address: "valkey:6379"
sip_port: 5060
rtp_port: 10000-10020
use_external_ip: false
logging:
  level: info
"""

    # Lightweight fake runner + durable webhook sink on runner_port
    activations: list[dict[str, Any]] = []
    webhook_events: list[tuple[dict[str, str], bytes, dict[str, Any]]] = []
    runner_app = FastAPI()

    @runner_app.post("/activate")
    async def runner_activate(request: Request) -> dict[str, Any]:
        body = await request.json()
        activations.append(body)
        return {"activated": True, "sessionId": body.get("sessionId")}

    @runner_app.post("/stop")
    async def runner_stop() -> dict[str, bool]:
        return {"stopped": True}

    @runner_app.post("/webhook-sink")
    async def webhook_sink(request: Request) -> dict[str, bool]:
        raw = await request.body()
        hdrs = {k.lower(): v for k, v in request.headers.items()}
        webhook_events.append((hdrs, raw, await request.json()))
        return {"ok": True}

    live_server(runner_app, port=runner_port)

    uac_transport: asyncio.DatagramTransport | None = None
    uas_tcp = _LocalSipTcpUas(uas_port, uas_rtp_port)

    try:
        subprocess.run(
            ["docker", "network", "create", net_name],
            check=True,
            stdout=subprocess.DEVNULL,
        )

        # Start Valkey, LiveKit Server, and LiveKit SIP on an isolated Docker bridge network
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_valkey,
                "--network",
                net_name,
                "--network-alias",
                "valkey",
                "valkey/valkey:9.2-alpine",
                "valkey-server",
                "--save",
                "",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )

        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_lk,
                "--network",
                net_name,
                "--network-alias",
                "livekit",
                "--add-host=host.docker.internal:host-gateway",
                "-p",
                f"127.0.0.1:{lk_http_port}:7880",
                "-v",
                f"{lk_cfg_path}:/etc/livekit/livekit.yaml:ro",
                "livekit/livekit-server:v1.13.11",
                "--config",
                "/etc/livekit/livekit.yaml",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        await _wait_http_ready(f"http://127.0.0.1:{lk_http_port}/", timeout_s=30.0)

        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_sip,
                "--network",
                net_name,
                "--network-alias",
                "livekit-sip",
                "--add-host=host.docker.internal:host-gateway",
                "-p",
                f"127.0.0.1:{sip_port}:5060/udp",
                "-p",
                f"127.0.0.1:{sip_port}:5060/tcp",
                "-e",
                f"SIP_CONFIG_BODY={sip_cfg_body}",
                "livekit/sip:v1.25.0",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        await _wait_tcp_open("127.0.0.1", sip_port, timeout_s=30.0)
        # Brief settle so livekit/sip finishes psrpc registration in Valkey
        await asyncio.sleep(1.0)

        # Configure Voiceplane Gateway bound on 0.0.0.0 so LiveKit container reaches webhook URL
        app = gateway_app(
            auth_mode="enforced",
            cookie_secure=False,
            jwt_secret="sip-jwt-secret-32-chars-minimum-ok!!",
            session_token_secret="sip-sess-secret-32-chars-minimum-ok!",
            internal_auth_secret="sip-internal-secret-32-chars-min-ok!",
            gateway_public_url=gw_base,
            gateway_internal_url=gw_base,
            allowed_internal_hosts="127.0.0.1,localhost",
            livekit_enabled=True,
            livekit_url=f"ws://127.0.0.1:{lk_http_port}",
            livekit_internal_url=f"ws://127.0.0.1:{lk_http_port}",
            livekit_api_key=lk_key,
            livekit_api_secret=lk_secret,
            webhook_worker_enabled=True,
            webhook_poll_interval_seconds=0.1,
            admin_email="admin@voiceplane.local",
            admin_password="StrongAdminPassword123!",
        )
        live_server(app, port=gw_port, host="0.0.0.0")

        # Register agent + two warm pods (one for inbound SIP, one for outbound dialout)
        ns = "voiceplane-agents"
        agent = await k8s.upsert_agent(
            "sip-bot",
            VoiceAgentSpec(image="voiceplane/example-livekit-agent:dev"),
            namespace=ns,
        )
        await register_warm_pod(
            ns, "sip-bot", agent.revision, "sip-bot-pod-1",
            pod_ip="127.0.0.1", runner_port=runner_port, current=True,
        )
        await register_warm_pod(
            ns, "sip-bot", agent.revision, "sip-bot-pod-2",
            pod_ip="127.0.0.1", runner_port=runner_port, current=False,
        )

        # Bind real UDP SIP UAC (inbound caller) & TCP SIP UAS (carrier/PBX reachable from Docker)
        loop = asyncio.get_running_loop()
        uac_transport, uac_proto = await loop.create_datagram_endpoint(
            lambda: _LocalSipEndpoint("127.0.0.1", uac_port, uac_rtp_port),
            local_addr=("0.0.0.0", uac_port),
        )
        await uas_tcp.start()

        async with httpx.AsyncClient(base_url=gw_base, timeout=20.0) as client:
            login_r = await client.post(
                "/auth/login",
                json={"email": "admin@voiceplane.local", "password": "StrongAdminPassword123!"},
            )
            assert login_r.status_code == 200, login_r.text
            jwt_tok = login_r.cookies["voiceplane_session"]
            hdrs = {"Authorization": f"Bearer {jwt_tok}"}

            # Create durable outbound webhook to verify session.started delivery too
            wh_r = await client.post(
                "/v1/webhooks",
                json={
                    "name": "sip-events",
                    "url": f"http://127.0.0.1:{runner_port}/webhook-sink",
                    "events": ["session.started"],
                    "namespace": ns,
                },
                headers=hdrs,
            )
            assert wh_r.status_code == 200, wh_r.text
            wh_secret = wh_r.json()["secret"]

            # 1. Provision real LiveKit SIP Inbound Trunk, Dispatch Rule, and Outbound Trunk
            in_r = await client.post(
                "/v1/sip/trunks",
                json={
                    "name": "docker-inbound",
                    "numbers": ["+15551234567"],
                    "namespace": ns,
                },
                headers=hdrs,
            )
            assert in_r.status_code == 200, (
                f"Create inbound trunk failed: {in_r.text}\nLK logs: {_docker_logs(c_lk)}"
            )
            in_trunk_id = in_r.json()["sip_trunk_id"]
            assert in_trunk_id

            rule_r = await client.post(
                "/v1/sip/dispatch-rules",
                json={
                    "name": "docker-dispatch-sip-bot",
                    "roomPrefix": "sip-demo-",
                    "trunkIds": [in_trunk_id],
                    "agentName": "sip-bot",
                    "namespace": ns,
                },
                headers=hdrs,
            )
            assert rule_r.status_code == 200, rule_r.text
            rule_id = rule_r.json()["sip_dispatch_rule_id"]
            assert rule_id

            out_r = await client.post(
                "/v1/sip/outbound-trunks",
                json={
                    "name": "docker-outbound-uas",
                    "address": f"host.docker.internal:{uas_port}",
                    "numbers": ["+15550001111"],
                    "transport": "tcp",
                    "namespace": ns,
                },
                headers=hdrs,
            )
            assert out_r.status_code == 200, out_r.text
            out_trunk_id = out_r.json()["sip_trunk_id"]
            assert out_trunk_id

            # Verify tenant-scoped listing against real LiveKit SIP state
            assert any(
                t["sip_trunk_id"] == in_trunk_id
                for t in (await client.get("/v1/sip/trunks", headers=hdrs)).json()
            )
            assert any(
                t["sip_trunk_id"] == out_trunk_id
                for t in (await client.get("/v1/sip/outbound-trunks", headers=hdrs)).json()
            )
            assert any(
                r["sip_dispatch_rule_id"] == rule_id
                for r in (await client.get("/v1/sip/dispatch-rules", headers=hdrs)).json()
            )

            # 2. REAL INBOUND SIP CALL -> LiveKit SIP -> LiveKit Webhook -> Voiceplane Pod Dispatch
            try:
                inbound_dialog = await uac_proto.start_inbound_call(
                    sip_host="127.0.0.1",
                    sip_port=sip_port,
                    from_number="+15559990000",
                    to_number="+15551234567",
                )
            except Exception as exc:
                raise AssertionError(
                    f"Inbound SIP call failed: {exc}\n"
                    f"activations={activations}\n"
                    f"LiveKit logs:\n{_docker_logs(c_lk)}\n"
                    f"SIP logs:\n{_docker_logs(c_sip)}"
                ) from exc
            assert inbound_dialog["status"] in ("180", "183", "200")

            # Wait for LiveKit's real HS256-JWT-signed participant_joined webhook to dispatch pod
            deadline = loop.time() + 15.0
            while len(activations) < 1 and loop.time() < deadline:
                await asyncio.sleep(0.1)
            assert len(activations) >= 1, (
                "Inbound SIP call never triggered runner /activate.\n"
                f"LiveKit logs:\n{_docker_logs(c_lk)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )
            in_act = activations[0]
            assert in_act["agentName"] == "sip-bot"
            assert in_act["roomName"].startswith("sip-demo-")
            assert in_act["callData"]["provider"] == "livekit_sip"
            assert in_act["callData"]["from_number"] == "+15559990000"
            assert in_act["callData"]["to_number"] == "+15551234567"
            assert in_act["callData"]["sipParticipantIdentity"] == "sip_+15559990000"
            assert str(in_act["callData"]["call_id"]).startswith("SCL_")

            # Verify our durable DB webhook worker delivered the signed session.started event
            wh_deadline = loop.time() + 5.0
            while len(webhook_events) < 1 and loop.time() < wh_deadline:
                await asyncio.sleep(0.05)
            assert len(webhook_events) >= 1, (
                "Durable webhook worker did not deliver session.started"
            )
            wh_hdrs, wh_raw, wh_body = webhook_events[0]
            assert wh_body["event"] == "session.started"
            assert wh_body["data"]["source"] == "livekit_sip"
            expected_sig = hmac.new(
                wh_secret.encode("utf-8"),
                wh_hdrs["x-voiceplane-webhook-timestamp"].encode("ascii") + b"." + wh_raw,
                hashlib.sha256,
            ).hexdigest()
            assert wh_hdrs["x-voiceplane-webhook-signature"] == f"sha256={expected_sig}"

            uac_proto.hangup(inbound_dialog)

            # 3. REAL OUTBOUND DIALOUT -> LiveKit SIP -> SIP UAS receives INVITE + 200 OK
            dial_r = await client.post(
                "/v1/agents/sip-bot/dialout",
                json={
                    "provider": "livekit_sip",
                    "toNumber": "+15559876543",
                    "fromNumber": "+15550001111",
                    "sipTrunkId": out_trunk_id,
                    "namespace": ns,
                },
                headers=hdrs,
            )
            assert dial_r.status_code == 200, (
                f"Outbound dialout failed ({dial_r.status_code}): {dial_r.text}\n"
                f"LiveKit logs:\n{_docker_logs(c_lk)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )
            dial_data = dial_r.json()
            outbound_session_id = dial_data["sessionId"]
            assert dial_data["provider"] == "livekit_sip"
            assert dial_data["roomName"]

            # Confirm our local SIP TCP UAS received a real INVITE and ACK for +15559876543
            inv_ev = await uas_tcp.wait_for(
                lambda e: e.method_or_status == "INVITE", timeout_s=15.0
            )
            assert "+15559876543" in inv_ev.headers.get("to", "")
            assert "+15550001111" in inv_ev.headers.get("from", "")
            await uas_tcp.wait_for(lambda e: e.method_or_status == "ACK", timeout_s=15.0)

            # 4. REAL COLD TRANSFER (SIP REFER) via Voiceplane /v1/sessions/{id}/transfer
            xfer_r = await client.post(
                f"/v1/sessions/{outbound_session_id}/transfer",
                json={"mode": "cold", "transferTo": "+15552223333"},
                headers=hdrs,
            )
            assert xfer_r.status_code == 200, (
                f"SIP cold transfer failed ({xfer_r.status_code}): {xfer_r.text}\n"
                f"LK logs:\n{_docker_logs(c_lk)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )
            refer_ev = await uas_tcp.wait_for(
                lambda e: e.method_or_status == "REFER", timeout_s=15.0
            )
            assert "+15552223333" in refer_ev.headers.get("refer-to", ""), (
                f"Unexpected Refer-To header: {refer_ev.headers}"
            )

            # 5. Clean up LiveKit SIP resources via Voiceplane APIs
            for path in (
                f"/v1/sip/dispatch-rules/{rule_id}",
                f"/v1/sip/trunks/{in_trunk_id}",
                f"/v1/sip/outbound-trunks/{out_trunk_id}",
            ):
                del_r = await client.delete(path, headers=hdrs)
                assert del_r.status_code == 200, del_r.text
    finally:
        if uac_transport is not None:
            uac_transport.close()
        await uas_tcp.close()
        _docker_rm(c_sip, c_lk, c_valkey)
        subprocess.run(
            ["docker", "network", "rm", net_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        shutil.rmtree(tmpdir, ignore_errors=True)
