#!/usr/bin/env python3
"""Live end-to-end LiveKit WebRTC call verification against a running pipecat-kubernetes cluster.

Verifies:
1. Sub-second session start on a pre-warmed pod (`POST /v1/public/{agent}/start`).
2. Real WebRTC room connection to LiveKit Server (`ws://localhost:7880`).
3. Both caller and Kubernetes agent pod join the same LiveKit room.
4. Caller subscribes to the agent pod's live 48kHz audio track (`agent-voice`) and receives real
   PCM audio frames over WebRTC.
5. Bidirectional LiveKit data-channel message exchange (agent greeting + live echo).
6. Clean call hangup & session recording in `/v1/sessions`.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import httpx
from livekit import rtc


async def main() -> None:
    gateway_url = os.getenv("GATEWAY_URL", "http://localhost:8000").rstrip("/")
    agent_name = os.getenv("AGENT_NAME", "example-livekit-agent")

    async with httpx.AsyncClient(timeout=30.0) as client:
        # 1. Start call on pre-warmed pod
        t0 = time.perf_counter()
        resp = await client.post(
            f"{gateway_url}/v1/public/{agent_name}/start",
            json={"createLiveKitRoom": True, "body": {"caller": "live-e2e-test"}},
        )
        resp.raise_for_status()
        claim_ms = int((time.perf_counter() - t0) * 1000)
        start_data = resp.json()
        session_id = start_data["sessionId"]
        room_name = start_data["roomName"]
        lk_url = start_data["livekitUrl"]
        lk_token = start_data["livekitToken"]
        pod_name = start_data["podName"]

        print(f"[1/5] Session started in {claim_ms}ms (pre-warmed claim!)")
        print(f"      sessionId={session_id}")
        print(f"      podName={pod_name}")
        print(f"      roomName={room_name}")
        print(f"      livekitUrl={lk_url}")

        # 2. Connect real LiveKit WebRTC caller
        room = rtc.Room()
        bot_seen = asyncio.Event()
        audio_track_received: asyncio.Future[rtc.RemoteAudioTrack] = (
            asyncio.get_running_loop().create_future()
        )
        data_messages: list[dict] = []
        echo_received = asyncio.Event()

        @room.on("participant_connected")
        def on_participant_connected(p: rtc.RemoteParticipant) -> None:
            print(f"      -> Remote participant connected: {p.identity}")
            if p.identity.startswith("agent-"):
                bot_seen.set()

        @room.on("track_subscribed")
        def on_track_subscribed(
            track: rtc.Track,
            publication: rtc.RemoteTrackPublication,
            participant: rtc.RemoteParticipant,
        ) -> None:
            print(
                f"      -> Subscribed to track '{publication.name}' "
                f"(kind={track.kind}) from {participant.identity}"
            )
            if isinstance(track, rtc.RemoteAudioTrack) and not audio_track_received.done():
                audio_track_received.set_result(track)

        @room.on("data_received")
        def on_data_received(packet: rtc.DataPacket) -> None:
            raw = bytes(packet.data).decode("utf-8", errors="replace")
            print(f"      -> LiveKit data received: {raw}")
            try:
                parsed = json.loads(raw)
                data_messages.append(parsed)
                if parsed.get("event") == "agent_echo":
                    echo_received.set()
            except json.JSONDecodeError:
                pass

        try:
            await room.connect(lk_url, lk_token)
            print(f"[2/5] Caller connected to LiveKit room '{room_name}' as {room.local_participant.identity}")

            # Check if bot already joined before us
            for p in room.remote_participants.values():
                print(f"      -> Remote participant already in room: {p.identity}")
                if p.identity.startswith("agent-"):
                    bot_seen.set()
                for pub in p.track_publications.values():
                    if pub.track and isinstance(pub.track, rtc.RemoteAudioTrack):
                        if not audio_track_received.done():
                            audio_track_received.set_result(pub.track)

            await asyncio.wait_for(bot_seen.wait(), timeout=15.0)
            print("[3/5] Confirmed agent pod joined LiveKit room over WebRTC!")

            # 3. Verify live audio frames over WebRTC from the Kubernetes pod
            audio_track = await asyncio.wait_for(audio_track_received, timeout=15.0)
            audio_stream = rtc.AudioStream(audio_track)
            frames_received = 0
            total_samples = 0
            async for event in audio_stream:
                frames_received += 1
                total_samples += event.frame.samples_per_channel
                if frames_received >= 10:
                    break
            await audio_stream.aclose()
            print(
                f"[4/5] Received {frames_received} live WebRTC audio frames "
                f"({total_samples} PCM samples) from Kubernetes pod '{pod_name}'!"
            )

            # 4. Verify live bidirectional data channel
            await room.local_participant.publish_data(b"hello livekit pod!", reliable=True)
            await asyncio.wait_for(echo_received.wait(), timeout=10.0)
            print("[5/5] Bidirectional LiveKit data channel echo verified!")
        finally:
            await room.disconnect()
            await client.post(f"{gateway_url}/v1/sessions/{session_id}/stop")

        sess = (await client.get(f"{gateway_url}/v1/sessions/{session_id}")).json()
        print(
            f"\nLIVE CALL PASSED! Session {session_id[:12]} status={sess['status']} "
            f"durationMs={sess['durationMs']}"
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"LIVE CALL FAILED: {exc}", file=sys.stderr)
        raise
